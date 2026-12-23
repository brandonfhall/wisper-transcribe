"""Runs speaker jobs: the enrollment wizard, enrolling from audio or a recording, and relabel."""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from wisper_transcribe.ml_worker import MLWorker

from .model import COMPLETED, FAILED, Job, _set_job_error
from .reporter import delegation

log = logging.getLogger(__name__)


def run_relabel_job(job: Job, worker: MLWorker) -> None:
    """Re-match auto-named speakers across a campaign's transcripts."""
    from wisper_transcribe.config import get_device
    from wisper_transcribe.speaker_registry import relabel_campaign

    try:
        with delegation(job, worker):
            report = relabel_campaign(job.kwargs["slug"], device=get_device(),
                                      backfill=True, progress=job.append_log)
        changed = sum(len(t.renamed) for t in report.transcripts)
        job.append_log(f"Renamed {changed} speaker label(s) across {len(report.transcripts)} session(s)")
        if report.recurring:
            job.append_log(f"Unknown voices heard in more than one session: {report.recurring}")
        for t in report.transcripts:
            if t.skipped:
                job.append_log(f"  Skipped {t.stem}: {t.skipped}")
        job.status = COMPLETED
    except InterruptedError as exc:
        job.status = FAILED
        _set_job_error(job, exc)
    finally:
        job.finished_at = datetime.now()


def run_enroll_job(job: Job, worker: MLWorker) -> None:
    """Dispatch a JOB_ENROLL job to its mode-specific runner.

    Runners set a generic ``job.error`` and never re-raise: exception text
    can contain paths, and the job page renders it into HTML.

    The whole dispatch runs in a delegation when ``ml_worker`` is on, so
    the diarize/embedding calls run in the warm child and Stop terminates
    it. Each runner turns the resulting ``InterruptedError`` into Cancelled.
    """
    with delegation(job, worker):
        if job.enroll_mode == "standalone":
            _run_standalone_enroll(job)
            return
        if job.enroll_mode == "recording":
            _run_recording_enroll(job)
            return
        _run_wizard_enroll(job)


def _run_standalone_enroll(job: Job) -> None:
    """Run a standalone /speakers/enroll job.

    Deletes the ``wisper_enrollsrc_*`` upload and converted WAV in ``finally``.
    """
    from collections import defaultdict
    p = job.enroll_params
    tmp_path = Path(job.input_path)
    wav_path = tmp_path
    try:
        if not tmp_path.exists():
            job.status = FAILED
            job.error = "Source audio not available"
            return

        from wisper_transcribe.audio_utils import convert_to_wav
        from wisper_transcribe.config import get_device, get_hf_token, load_config
        from wisper_transcribe.diarizer import diarize
        from wisper_transcribe.speaker_manager import (
            enroll_speaker,
            extract_embedding,
            load_profiles,
            update_embedding,
        )

        config = load_config()
        device = get_device()
        hf_token = get_hf_token(config)

        job.append_log("Converting audio…")
        wav_path = convert_to_wav(tmp_path)

        job.append_log("Detecting speech…")
        diarization = diarize(wav_path, hf_token=hf_token, device=device)

        # Primary speaker = label with the most total speech time.
        speaker_time: dict[str, float] = defaultdict(float)
        for seg in diarization:
            speaker_time[seg.speaker] += seg.end - seg.start
        if not speaker_time:
            job.status = FAILED
            job.error = "No speech detected in the uploaded audio"
            return
        primary_label = max(speaker_time, key=lambda k: speaker_time[k])

        job.append_log(f"Extracting embedding for {p['display_name']}…")
        if p.get("update") and p["profile_key"] in load_profiles():
            new_emb = extract_embedding(wav_path, diarization, primary_label, device)
            update_embedding(p["profile_key"], new_emb)
        else:
            enroll_speaker(
                name=p["profile_key"],
                display_name=p["display_name"],
                role=p.get("role", ""),
                audio_path=wav_path,
                segments=diarization,
                speaker_label=primary_label,
                device=device,
                notes=p.get("notes", ""),
            )
        job.append_log("Speaker enrolled.")
        job.status = COMPLETED
    except InterruptedError as exc:
        job.status = FAILED
        _set_job_error(job, exc)
    except Exception as exc:
        log.error("Standalone enroll job %s failed", job.id, exc_info=exc)
        job.status = FAILED
        job.error = "Enrollment failed"
    finally:
        tmp_path.unlink(missing_ok=True)
        if wav_path != tmp_path:
            wav_path.unlink(missing_ok=True)
        job.finished_at = datetime.now()


def _run_recording_enroll(job: Job) -> None:
    """Enroll an unbound Discord speaker from a recording's per-user track.

    On success, removes the uid from ``unbound_speakers``, binds it in
    ``discord_speakers``, and adds/binds the profile in the recording's
    campaign. Those follow-ups are best-effort and never fail the job.
    """
    p = job.enroll_params
    try:
        from wisper_transcribe.config import get_data_dir
        from wisper_transcribe.speaker_manager import (
            enroll_speaker_from_audio_dir, load_profiles,
        )

        data_dir = get_data_dir()

        if p["profile_key"] in load_profiles(data_dir):
            job.append_log(f"Linking {p['display_name']} to the existing profile "
                           "and blending this track into its voiceprint…")
        else:
            job.append_log(f"Enrolling {p['display_name']} from recording audio…")
        enroll_speaker_from_audio_dir(
            name=p["profile_key"],
            display_name=p["display_name"],
            role="player",
            per_user_dir=Path(p["per_user_dir"]),
            data_dir=data_dir,
        )
    except InterruptedError as exc:
        job.status = FAILED
        _set_job_error(job, exc)
        job.finished_at = datetime.now()
        return
    except Exception as exc:
        log.error("Recording enroll job %s failed", job.id, exc_info=exc)
        job.status = FAILED
        job.error = "Enrollment failed"
        job.finished_at = datetime.now()
        return

    try:
        from wisper_transcribe.campaign_manager import (
            add_member,
            bind_discord_id,
            load_campaigns,
        )
        from wisper_transcribe.recording_manager import bind_recording_speaker, load_recording

        rec = load_recording(p["recording_id"], data_dir)
        if rec is not None:
            bind_recording_speaker(rec.id, p["discord_uid"], p["profile_key"], data_dir)

            if rec.campaign_slug:
                campaigns = load_campaigns(data_dir)
                if rec.campaign_slug in campaigns:
                    if p["profile_key"] not in campaigns[rec.campaign_slug].members:
                        add_member(rec.campaign_slug, p["profile_key"], data_dir=data_dir)
                    bind_discord_id(
                        rec.campaign_slug, p["profile_key"], p["discord_uid"],
                        data_dir=data_dir,
                    )
    except Exception:
        log.warning(
            "Failed to update recording state after enrollment", exc_info=True
        )

    try:
        from wisper_transcribe.recording_manager import trim_recording_audio

        trim_recording_audio(p["recording_id"], data_dir)
    except Exception:
        log.warning("Could not trim recording %s after enrollment", p["recording_id"],
                    exc_info=True)

    job.append_log("Speaker enrolled.")
    job.status = COMPLETED
    job.finished_at = datetime.now()


def _run_wizard_enroll(job: Job) -> None:
    """Run embedding extraction for a wizard submission.

    Same status transitions as ``run_llm_job`` without the re-raise; see
    ``run_enroll_job``.
    """
    from wisper_transcribe.web.enroll_shared import (
        _load_diar_sidecar,
        audio_available,
        enrollable_labels,
        stored_embeddings,
    )

    md_path = Path(job.enroll_md_path or job.output_path or "")
    diar = _load_diar_sidecar(md_path)
    all_labels = [lb for labels in job.enroll_groups.values() for lb in labels]
    if not diar or not enrollable_labels(diar, all_labels)[0]:
        job.status = FAILED
        job.error = "Source audio not available"
        job.finished_at = datetime.now()
        return

    input_path = Path(diar["input_path"]) if audio_available(diar) else None

    from wisper_transcribe.models import DiarizationSegment

    segments = [
        DiarizationSegment(start=s["start"], end=s["end"], speaker=s["speaker"])
        for s in diar.get("diarization_segments", [])
    ]
    # The transcript's current campaign, not the one it was transcribed for.
    from wisper_transcribe.transcript_locations import get_campaign_for_transcript
    from wisper_transcribe.transcript_locations import locate_path
    _loc = locate_path(md_path)
    campaign_slug = get_campaign_for_transcript(_loc.id) if _loc is not None else None

    def _progress(msg: str) -> None:
        job.append_log(msg)

    try:
        from wisper_transcribe.web.enroll_shared import enroll_profiles

        enroll_profiles(
            input_path=input_path,
            segments=segments,
            groups=job.enroll_groups,
            campaign_slug=campaign_slug,
            device=job.enroll_device,
            progress=_progress,
            stored=stored_embeddings(diar),
            md_path=md_path,
        )
        if campaign_slug:
            # Propagate the new names to the campaign's other sessions,
            # from stored embeddings only so the job stays fast.
            try:
                from wisper_transcribe.speaker_registry import relabel_campaign

                _progress("Updating other sessions in the campaign…")
                relabel_campaign(campaign_slug, device=job.enroll_device,
                                 backfill=False, progress=_progress)
            except InterruptedError:
                raise
            except Exception as exc:
                log.warning("campaign relabel after enroll failed: %s", exc)
        job.status = COMPLETED
    except InterruptedError as exc:
        job.status = FAILED
        _set_job_error(job, exc)
    except Exception:
        job.status = FAILED
        job.error = "Enrollment failed"
    finally:
        job.finished_at = datetime.now()
