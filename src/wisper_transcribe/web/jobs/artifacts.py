"""Files a job makes or cleans up: the kept audio, speaker excerpts, sidecar, and uploads."""
from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Optional

from wisper_transcribe import file_registry
from wisper_transcribe.atomic_files import atomic_write_text

from .model import JOB_ENROLL, Job

log = logging.getLogger(__name__)

_EXCERPT_SECONDS = 12  # length of each speaker audio clip


def _write_enrollment_sidecar(job: "Job", output_path: Path) -> bool:
    """Store the job's diarization data with ``transcript_sidecar.write_sidecar``:
    speakers and the audio path in the database, segments in ``<stem>_diar.json``.

    Lets the enrollment wizard work after a restart. Failures are swallowed:
    the transcript is already written. Returns True only after the write
    succeeded.

    ``input_path`` is included only for a job that owns its audio copy: a
    recording's audio belongs to the recording, never to the transcript.
    """
    from pathlib import Path as _Path

    if not job.diarization_segments:
        return False

    try:
        out = _Path(output_path)
        sidecar = {
            "diarization_segments": [
                {"start": s.start, "end": s.end, "speaker": s.speaker}
                for s in job.diarization_segments
            ],
            # Authoritative raw label -> display name map; absent in old sidecars.
            "speaker_map": dict(job.speaker_map) if job.speaker_map else {},
        }
        if job.input_path and not job.recording_id:
            sidecar["input_path"] = str(_Path(job.input_path))
        if job.speaker_map:
            from wisper_transcribe.speaker_registry import SOURCE_AUTO
            sidecar["speaker_map_source"] = {label: SOURCE_AUTO for label in job.speaker_map}
        if job.speaker_embeddings:
            from wisper_transcribe.speaker_registry import embeddings_to_sidecar
            sidecar.update(embeddings_to_sidecar(job.speaker_embeddings))
        # Speakers + audio path to the DB, segments to <stem>_diar.json.
        from wisper_transcribe.transcript_sidecar import write_sidecar
        write_sidecar(out, sidecar)
        return True
    except Exception:
        log.warning("Could not store speaker data for %s", _Path(output_path).name, exc_info=True)
        return False


def _keep_audio(job: "Job", output_path: Path) -> None:
    """Encode the job's extracted WAV to ``<stem>.flac`` beside the transcript
    (in the data dir for a campaign with its own root: ``audio_target``).

    Sets ``job.input_path`` to the audio the transcript should keep: the new
    FLAC, else the transcript's existing registered audio, else ``""``. A
    ``<stem>.flac`` that belongs to another transcript is never replaced, and
    one wisper doesn't own is replaced only on Overwrite. A failed encode
    never costs the transcript the audio it already had.
    """
    from pathlib import Path as _Path

    from wisper_transcribe import transcript_locations, transcript_store
    from wisper_transcribe.audio_utils import encode_flac
    from wisper_transcribe.config import get_output_root

    md_path = _Path(output_path)
    output = get_output_root()
    stem = md_path.stem
    wav = _Path(job.input_path)
    target = transcript_store.audio_target(md_path, output_dir=output)

    owner = transcript_locations.owner_for_path(md_path)
    previous = (file_registry.file_for(owner, "audio", output_dir=output)
                if owner is not None else None)
    previous_path = previous.path if previous is not None and previous.path.is_file() else None

    keep_new = True
    if target is None:
        job.append_log("Kept no new audio: the transcript isn't registered yet")
        keep_new = False
    elif target.exists():
        own = previous is not None and transcript_store._same_file(previous.path, target)
        if not own and file_registry.is_registered(target, output_dir=output):
            job.append_log(f"Kept no new audio: {target.name} belongs to another transcript")
            keep_new = False
        elif not own and not job.kwargs.get("overwrite"):
            job.append_log(
                f"Kept no new audio: {target.name} already exists and belongs to something else"
            )
            keep_new = False

    if keep_new and target is not None:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            encode_flac(wav, target)
            job.input_path = str(target)
            return
        except Exception:
            log.warning("Could not encode the audio for %s", stem, exc_info=True)
            job.append_log("Warning: could not save the audio copy; the transcript is unaffected")

    if previous_path is not None:
        job.input_path = str(previous_path)
        job.append_log("Kept the previous audio")
    else:
        job.input_path = ""


def _delete_temp_upload(job: "Job") -> None:
    """Delete the job's temp upload folder after failure or cancellation.

    Acts only on a ``wisper_upload_*`` folder the job created, so recording
    audio and every other path are never touched.
    """
    import shutil
    from pathlib import Path as _Path

    if not job.upload_dir:
        return
    folder = _Path(job.upload_dir)
    if folder.name.startswith("wisper_upload_"):
        shutil.rmtree(folder, ignore_errors=True)


def _delete_enroll_source(job: "Job") -> None:
    """Delete a standalone enroll job's ``wisper_enrollsrc_*`` upload.

    For a job cancelled while pending: its runner, whose ``finally`` deletes
    the file, never runs. Acts only on that temp name, so a recording
    enroll's per-user audio is never touched.
    """
    from pathlib import Path as _Path

    if job.job_type != JOB_ENROLL or job.enroll_mode != "standalone" or not job.input_path:
        return
    src = _Path(job.input_path)
    if src.name.startswith("wisper_enrollsrc_"):
        src.unlink(missing_ok=True)


def _longest_aligned_segment(aligned_segments: list, label: str) -> Optional[tuple]:
    """Return (start, duration, text) of the label's longest aligned segment, or None.

    Fallback excerpt window when no diarization turn is available. The longest
    block is far more likely to be the speaker than a short, often
    misattributed interjection.
    """
    best = None
    best_duration = -1.0
    for seg in aligned_segments:
        if getattr(seg, "speaker", None) != label:
            continue
        duration = float(seg.end) - float(seg.start)
        if duration > best_duration:
            best_duration = duration
            best = seg
    if best is None:
        return None
    return float(best.start), best_duration, (getattr(best, "text", "") or "").strip()


def _extract_speaker_excerpts(job: "Job", output_path: Path,
                              aligned_segments: list | None = None,
                              diarization_segments: list | None = None) -> None:
    """Save a short clip + text per raw speaker label for the enrollment wizard.

    The clip comes from the label's longest solo diarization turn (same
    selection as embedding extraction) and is clamped to
    ``min(_EXCERPT_SECONDS, turn length)``, so it never runs into another
    speaker's turn. The ``.txt`` holds every aligned word run overlapping the
    clip, in time order, so the text matches what is audible.

    A label with no usable diarization turn falls back to its longest aligned
    segment with the full window; one label's fallback never affects another.

    Files are ``<stem>_excerpt_<raw_label>.mp3``/``.txt`` in the transcript's
    companion folder (beside it, or in the data dir for a campaign root:
    ``transcript_store.companion_dir_for``). Failures are swallowed; playback
    is optional.
    """
    import re
    from pathlib import Path as _Path

    from wisper_transcribe.speaker_manager import _select_embedding_segments

    if not aligned_segments:
        return

    labels = sorted({
        getattr(seg, "speaker", None)
        for seg in aligned_segments
        if getattr(seg, "speaker", None) and getattr(seg, "speaker", None) != "UNKNOWN"
    })
    if not labels:
        return

    from wisper_transcribe.transcript_store import companion_dir_for
    try:
        found_dir = companion_dir_for(_Path(output_path))
    except Exception:
        found_dir = None
    if found_dir is None:
        return  # under a campaign root with no transcript row: never write into the vault
    out_dir = found_dir
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    stem = _Path(output_path).stem
    input_path = _Path(job.input_path)
    safe_names: list[str] = []

    for label in labels:
        turn = None
        if diarization_segments:
            try:
                turn = _select_embedding_segments(diarization_segments, label, max_count=1)[0]
            except ValueError:
                turn = None

        if turn is not None:
            start = float(turn.start)
            duration = min(_EXCERPT_SECONDS, float(turn.end) - float(turn.start))
            window_end = start + duration
            overlapping = sorted(
                (
                    seg for seg in aligned_segments
                    if getattr(seg, "speaker", None) == label
                    and float(seg.start) < window_end
                    and float(seg.end) > start
                ),
                key=lambda seg: seg.start,
            )
            text = " ".join(
                stripped for stripped in (
                    (getattr(seg, "text", "") or "").strip() for seg in overlapping
                ) if stripped
            )
        else:
            fallback = _longest_aligned_segment(aligned_segments, label)
            if fallback is None:
                continue
            start, _longest_duration, text = fallback
            duration = _EXCERPT_SECONDS

        safe_name = re.sub(r"[^\w\-]", "_", label)
        safe_names.append(safe_name)
        clip_path = out_dir / f"{stem}_excerpt_{safe_name}.mp3"
        try:
            subprocess.run(
                [
                    "ffmpeg", "-y",
                    "-ss", str(start),
                    "-t", str(duration),
                    "-i", str(input_path),
                    "-ac", "1",
                    "-ar", "22050",
                    "-b:a", "64k",
                    str(clip_path),
                ],
                check=True,
                capture_output=True,
            )
            job.speaker_excerpts[label] = str(clip_path)
        except Exception:
            pass

        # Persist the transcript snippet to disk so it survives server restarts.
        text_path = out_dir / f"{stem}_excerpt_{safe_name}.txt"
        try:
            atomic_write_text(text_path, text)
        except Exception:
            pass

    # Two labels that sanitise to one name wrote one file; the second add updates its row.
    from wisper_transcribe import db
    from wisper_transcribe.config import get_output_root
    from wisper_transcribe.transcript_locations import locate_path as _locate_path
    try:
        with db.transaction() as conn:
            loc = _locate_path(_Path(output_path), conn=conn)
            owner = file_registry.Owner("transcript", loc.id) if loc is not None else None
            for name in safe_names:
                for kind, suffix in (("excerpt", ".mp3"), ("excerpt_text", ".txt")):
                    path = out_dir / f"{stem}_excerpt_{name}{suffix}"
                    if path.is_file():
                        file_registry.add_if_owned(path, kind=kind, owner=owner, label=name,
                                                   conn=conn, output_dir=get_output_root())
    except Exception:
        log.warning("Could not register speaker excerpts for %s", stem, exc_info=True)
