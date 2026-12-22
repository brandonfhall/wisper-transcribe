from __future__ import annotations

import datetime
import subprocess
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from tqdm import tqdm

from .audio_utils import SUPPORTED_EXTENSIONS, convert_to_wav, get_duration, validate_audio
from .config import (
    DEFAULT_SIMILARITY_THRESHOLD,
    check_ffmpeg,
    forced_alignment_enabled,
    get_device,
    get_hf_token,
    load_config,
)
from .formatter import to_markdown
from .models import TranscriptionSegment
from .time_utils import format_duration
from .transcriber import transcribe


_MAX_PLAYBACK_SECONDS = 10.0


def _score_note(assigned: str, best: Optional[tuple[str, float]]) -> str:
    """Log suffix: the match's score, or the closest profile for a miss."""
    if best is None:
        return ""
    closest, sim = best
    if closest == assigned:
        return f" ({sim:.2f})"
    return f" (closest: {closest} {sim:.2f})"


def _play_excerpt(wav_path: Path, start: float, end: float) -> None:
    """Play up to _MAX_PLAYBACK_SECONDS of a WAV excerpt using ffplay.

    ffplay ships with ffmpeg, which is already a hard dependency, making this
    reliable on Windows, macOS, and Linux without extra Python audio packages.
    Warns (but doesn't abort) if playback fails.
    """
    import click

    duration = min(end - start, _MAX_PLAYBACK_SECONDS)
    click.echo("  [playing audio excerpt...]")
    try:
        subprocess.run(
            [
                "ffplay",
                "-nodisp",
                "-autoexit",
                "-loglevel", "quiet",
                "-ss", str(start),
                "-t", str(duration),
                str(wav_path),
            ],
            check=True,
        )
    except FileNotFoundError:
        click.echo("  [ffplay not found — skipping audio playback]")
    except subprocess.CalledProcessError:
        click.echo("  [audio playback failed — skipping]")


# ---------------------------------------------------------------------------
# Module-level worker functions for ProcessPoolExecutor (must be picklable).
# Each runs in its own subprocess with isolated module-level globals (_model,
# _pipeline), so loading both models concurrently is safe.
# ---------------------------------------------------------------------------

def _patch_tqdm_for_queue(queue, channel: str) -> None:  # type: ignore[type-arg]
    """Patch tqdm in a subprocess to forward output to a multiprocessing Queue.

    Must be called before any ML library imports in the subprocess.

    Queue tuple format: (channel, msg_type, message)
      msg_type="log"  — tqdm.write() status messages; parent forwards via tqdm.write()
                        so they reach the debug log file if active.
      msg_type="bar"  — progress bar renders (last non-empty frame per update);
                        parent writes these directly to sys.stderr so they give
                        terminal progress without appearing in the log file.
    """
    import re as _re
    import tqdm as _tqdm_mod

    _ansi = _re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
    _orig_init = _tqdm_mod.tqdm.__init__

    def _write(msg: str, *a, **kw) -> None:
        if msg.strip():
            queue.put((channel, "log", msg.strip()))

    class _QueueFile:
        """Captures bar renders and forwards the last non-empty frame per update."""
        def write(self, s: str) -> None:
            clean = _ansi.sub('', s)
            # Each tqdm update may contain multiple \r-separated frames; take the last.
            parts = [p.strip() for p in clean.split('\r') if p.strip()]
            if parts:
                final_msg = parts[-1]
                # Strip trailing numeric/whitespace residue (e.g., "###5" -> "###")
                final_msg = _re.sub(r'[\s\d]+$', '', final_msg)
                queue.put((channel, "bar", final_msg))
        def flush(self) -> None:
            pass

    def _init(self, *a, **kw) -> None:  # type: ignore[misc]
        kw["file"] = _QueueFile()
        kw["dynamic_ncols"] = False
        kw["ncols"] = 80
        _orig_init(self, *a, **kw)

    _tqdm_mod.tqdm.write = _write  # type: ignore[method-assign]
    _tqdm_mod.tqdm.__init__ = _init  # type: ignore[method-assign]


def _transcribe_worker(wav_path: Path, _progress_queue=None, **kwargs) -> list[TranscriptionSegment]:
    """Subprocess entry point for transcription (parallel_stages mode)."""
    if _progress_queue is not None:
        _patch_tqdm_for_queue(_progress_queue, "transcribe")
    from .transcriber import transcribe as _transcribe
    return _transcribe(wav_path, **kwargs)


def _diarize_worker(wav_path: Path, _progress_queue=None, **kwargs) -> list:
    """Subprocess entry point for diarization (parallel_stages mode)."""
    # Suppress Lightning/pyannote noise before any ML import so there is
    # no gap in a freshly-spawned subprocess where warnings can leak.
    from ._noise_suppress import suppress_third_party_noise
    suppress_third_party_noise()
    if _progress_queue is not None:
        _patch_tqdm_for_queue(_progress_queue, "diarize")
    from .diarizer import diarize as _diarize
    return _diarize(wav_path, **kwargs)


def _run_parallel_transcribe_diarize(
    wav_path: Path,
    transcribe_kwargs: dict,
    diarize_kwargs: dict,
) -> tuple[list[TranscriptionSegment], list]:
    """Run transcription and diarization concurrently via ProcessPoolExecutor.

    Each subprocess gets its own copy of the module-level model globals
    (_model, _pipeline), so there are no thread-safety concerns. Progress
    from each subprocess is forwarded to the parent via a multiprocessing
    Queue and drained by a background thread that calls tqdm.write() with
    channel-prefixed messages so jobs._run_job captures them.

    Returns (transcription_segments, diarization_segments).
    """
    import multiprocessing
    import queue as _queue_mod
    import threading

    tqdm.write("  Running transcription and diarization concurrently")

    # On macOS (spawn start method) a plain multiprocessing.Queue cannot be
    # pickled and passed via ProcessPoolExecutor.submit().  A Manager-backed
    # queue is a proxy object that survives the pickle round-trip.
    with multiprocessing.Manager() as manager:
        mp_queue = manager.Queue()  # type: ignore[type-arg]
        _stop = threading.Event()

        # Track the last bar render per channel to suppress duplicate frames.
        _last_bar: dict[str, str] = {}

        def _drain() -> None:
            import sys
            while not _stop.is_set() or not mp_queue.empty():
                try:
                    channel, msg_type, msg = mp_queue.get(timeout=0.05)
                except _queue_mod.Empty:
                    continue
                except Exception:
                    break
                if msg_type == "log":
                    # Goes through tqdm.write → captured by debug log tee if active.
                    tqdm.write(msg)
                else:
                    # Bar render: write directly to stderr with \r so it updates
                    # in-place like a real tqdm bar.  Bypasses tqdm.write so it
                    # is NOT captured by the debug log tee (stays out of the file).
                    # Deduplicate to avoid redundant redraws.
                    if _last_bar.get(channel) != msg:
                        _last_bar[channel] = msg
                        sys.stderr.write(f"\r{msg}")
                        sys.stderr.flush()

        drain_thread = threading.Thread(target=_drain, daemon=True)
        drain_thread.start()
        try:
            with ProcessPoolExecutor(max_workers=2) as executor:
                trans_future = executor.submit(
                    _transcribe_worker, wav_path, _progress_queue=mp_queue, **transcribe_kwargs
                )
                diar_future = executor.submit(
                    _diarize_worker, wav_path, _progress_queue=mp_queue, **diarize_kwargs
                )
                segments = trans_future.result()
                diarization = diar_future.result()
        finally:
            _stop.set()
            drain_thread.join(timeout=2.0)
            # Move cursor to a fresh line after the last in-place bar render.
            if _last_bar:
                import sys
                sys.stderr.write("\n")
                sys.stderr.flush()

    return segments, diarization


def _interactive_enroll(
    wav_path: Path,
    aligned_segments: list,
    diarization: list,
    unique_speakers: list[str],
    device: str,
    play_audio: bool,
    similarity_threshold: float,
) -> tuple[dict[str, str], list[dict]]:
    """Run the interactive speaker enrollment wizard.

    Presents each detected speaker with a sample utterance, optional audio
    playback, and similarity-ranked existing profiles.  Returns
    ``(speaker_map, speaker_metadata)`` for use by the formatter.
    """
    from .speaker_manager import (
        _cosine_similarity, enroll_speaker, extract_embedding, load_profile_embedding,
        load_profiles, stale_profile_keys, update_embedding,
    )
    import numpy as np
    import click

    speaker_map: dict[str, str] = {}
    speaker_metadata: list[dict] = []

    existing_profiles = load_profiles()
    enrolled_embeddings: dict[str, np.ndarray] = {}
    for pname, prof in existing_profiles.items():
        emb = load_profile_embedding(prof)
        if emb is not None:
            enrolled_embeddings[pname] = emb
    # Old-model profiles are listed unscored; picking one re-enrolls it.
    stale_keys = stale_profile_keys(existing_profiles)

    # Cache each label's embedding (many forward passes) for reuse by the
    # EMA update and new-profile enrollment below.
    _embedding_cache: dict[str, np.ndarray] = {}

    def _get_embedding(label: str) -> np.ndarray:
        if label not in _embedding_cache:
            _embedding_cache[label] = extract_embedding(wav_path, diarization, label, device)
        return _embedding_cache[label]

    click.echo(f"\n  Found {len(unique_speakers)} speaker(s). Let's name them.")

    for i, label in enumerate(unique_speakers, 1):
        sample = next(
            (s for s in aligned_segments if s.speaker == label and s.text.strip()),
            None,
        )
        sample_ts = f"{int(sample.start // 60):02d}:{int(sample.start % 60):02d}" if sample else "??"
        sample_text = sample.text.strip() if sample else "(no sample)"
        click.echo(f"\n  Speaker {i} of {len(unique_speakers)} (heard at {sample_ts}):")
        click.echo(f'    "{sample_text[:80]}"')

        if play_audio and sample:
            _play_excerpt(wav_path, sample.start, sample.end)

        # Show existing speakers ranked by voice similarity
        ranked_names: list[str] = []
        if enrolled_embeddings or stale_keys:
            ranked: list[tuple[str, float]] = []
            try:
                query_emb = _get_embedding(label) if enrolled_embeddings else None
                for pname, emb in enrolled_embeddings.items():
                    ranked.append((pname, _cosine_similarity(query_emb, emb)))
                ranked.sort(key=lambda x: x[1], reverse=True)
            except Exception:
                ranked = [(pname, 0.0) for pname in sorted(enrolled_embeddings)]
            ranked += [(pname, 0.0) for pname in stale_keys]
            ranked_names = [pname for pname, _ in ranked]

            click.echo("  Existing speakers:")
            for idx, (pname, score) in enumerate(ranked, 1):
                p = existing_profiles[pname]
                role_str = f" ({p.role})" if p.role else ""
                score_str = f" — {score:.0%}" if score > 0 else ""
                match_str = " ★" if score >= similarity_threshold else ""
                click.echo(f"    {idx}. {p.display_name}{role_str}{score_str}{match_str}")
            click.echo("  Enter a number to select, or type a new name.")

        # Name prompt — supports 'r' replay and numeric selection
        name = _prompt_speaker_name(
            ranked_names, existing_profiles,
            play_audio, sample, wav_path,
        )

        # If user picked an existing profile, skip re-enrollment
        is_existing = name in {p.display_name for p in existing_profiles.values()}
        if is_existing:
            profile_key = next(k for k, p in existing_profiles.items() if p.display_name == name)
            role = existing_profiles[profile_key].role
            click.echo(f"  Using existing profile for {name}.")
            stale = profile_key in stale_keys
            if stale:
                click.echo("  Its voice profile predates the current model; re-enrolling from this episode.")
            if stale or click.confirm(
                f"  Add this episode's audio to improve future recognition of {name}?",
                default=False,
            ):
                try:
                    new_emb = _get_embedding(label)
                    update_embedding(profile_key, new_emb)
                    click.echo(f"  Updated voice profile for {name}.")
                except Exception as exc:
                    click.echo(f"  Could not update profile: {exc}")
        else:
            role = click.prompt("  Role (DM/Player/Guest, optional)", default="").strip()
            notes = click.prompt("  Notes (optional)", default="").strip()
            new_profile = enroll_speaker(
                name=name.lower().replace(" ", "_"),
                display_name=name,
                role=role,
                audio_path=wav_path,
                segments=diarization,
                speaker_label=label,
                device=device,
                data_dir=None,
                notes=notes,
                # Reuse the cached embedding; enroll_speaker() extracts one
                # itself when ranking never ran (no profiles yet).
                embedding=_embedding_cache.get(label),
            )
            # Refresh in-memory dicts so subsequent speakers in this file see
            # the new enrollment in the ranked candidates list.
            existing_profiles[new_profile.name] = new_profile
            emb = load_profile_embedding(new_profile)
            if emb is not None:
                enrolled_embeddings[new_profile.name] = emb

        speaker_map[label] = name
        speaker_metadata.append({"name": name, "role": role})

    click.echo(f"\n  Enrolled {len(unique_speakers)} speakers.")
    return speaker_map, speaker_metadata


def _prompt_speaker_name(
    ranked_names: list[str],
    existing_profiles: dict,
    play_audio: bool,
    sample,
    wav_path: Path,
) -> str:
    """Prompt the user to name a speaker, supporting replay and numeric selection."""
    import click

    while True:
        prompt_hint = " (or 'r' to replay)" if play_audio and sample else ""
        raw = click.prompt(f"  Who is this?{prompt_hint}").strip()
        if play_audio and sample and raw.lower() == "r":
            _play_excerpt(wav_path, sample.start, sample.end)
            continue
        if ranked_names and raw.isdigit():
            idx = int(raw) - 1
            if 0 <= idx < len(ranked_names):
                return existing_profiles[ranked_names[idx]].display_name
            else:
                click.echo(f"  Please enter a number between 1 and {len(ranked_names)}, or a name.")
                continue
        if raw:
            return raw


@dataclass(frozen=True)
class _RunSettings:
    """One run's settings, after config lookup and hardware detection."""

    model_size: str
    device: str
    language: Optional[str]
    include_timestamps: bool
    compute_type: str
    vad_filter: bool
    initial_prompt: Optional[str]
    hotwords: Optional[list[str]]
    num_speakers: Optional[int]
    min_speakers: Optional[int]
    max_speakers: Optional[int]
    use_mlx: str
    forced_alignment: str
    parallel_stages: bool
    similarity_threshold: float

    def transcribe_kwargs(self) -> dict:
        return dict(
            model_size=self.model_size,
            device=self.device,
            language=self.language,
            compute_type=self.compute_type,
            vad_filter=self.vad_filter,
            initial_prompt=self.initial_prompt,
            hotwords=self.hotwords,
            use_mlx=self.use_mlx,
        )

    def diarize_kwargs(self, hf_token: str) -> dict:
        return dict(
            hf_token=hf_token,
            device=self.device,
            num_speakers=self.num_speakers,
            min_speakers=self.min_speakers,
            max_speakers=self.max_speakers,
        )


def _resolve_settings(
    config: dict,
    *,
    model_size: Optional[str],
    device: str,
    language: Optional[str],
    include_timestamps: Optional[bool],
    no_diarize: bool,
    num_speakers: Optional[int],
    min_speakers: Optional[int],
    max_speakers: Optional[int],
    compute_type: str,
    vad_filter: Optional[bool],
    initial_prompt: Optional[str],
    hotwords: Optional[list[str]],
    campaign: Optional[str],
    forced_alignment: Optional[str],
) -> _RunSettings:
    """Fill the arguments left unset from config (see :func:`process_file`)."""
    if device == "auto":
        device = get_device()
    if model_size is None:
        model_size = config.get("model", "large-v3-turbo")
    if language is None:
        language = config.get("language", "en")
    if language == "auto":
        language = None
    if include_timestamps is None:
        include_timestamps = config.get("timestamps", True)
    if compute_type == "auto":
        compute_type = config.get("compute_type", "auto")
    if vad_filter is None:
        vad_filter = config.get("vad_filter", True)
    # The job's own terms, then the campaign's vocabulary and characters,
    # then the global list (vocabulary.hotwords_for).
    from .vocabulary import hotwords_for
    hotwords = hotwords_for(campaign, extra=hotwords, config=config) or None
    if hotwords:
        tqdm.write(f"  Vocabulary: {len(hotwords)} term(s)")
    if (
        not no_diarize
        and num_speakers is None
        and min_speakers is None
        and max_speakers is None
    ):
        min_speakers = config.get("min_speakers")
        max_speakers = config.get("max_speakers")
    if forced_alignment is None:
        forced_alignment = config.get("forced_alignment", "auto")

    return _RunSettings(
        model_size=model_size,
        device=device,
        language=language,
        include_timestamps=include_timestamps,
        compute_type=compute_type,
        vad_filter=vad_filter,
        initial_prompt=initial_prompt,
        hotwords=hotwords,
        num_speakers=num_speakers,
        min_speakers=min_speakers,
        max_speakers=max_speakers,
        use_mlx=config.get("use_mlx", "auto"),
        forced_alignment=forced_alignment,
        parallel_stages=config.get("parallel_stages", False),
        similarity_threshold=config.get("similarity_threshold", DEFAULT_SIMILARITY_THRESHOLD),
    )


def _log_run_header(path: Path, out_path: Path, settings: _RunSettings) -> None:
    from .config import resolve_compute_type
    from .transcriber import _is_mlx_available

    resolved_ct = resolve_compute_type(settings.compute_type, settings.device)
    tqdm.write("")
    tqdm.write("─" * 60)
    tqdm.write(f"  Input  : {path}")
    tqdm.write(f"  Output : {out_path}")
    # Show MLX backend label when it will be used; otherwise show CTranslate2 compute type.
    if settings.device == "mps" and settings.use_mlx != "false" and _is_mlx_available():
        tqdm.write(f"  Model  : {settings.model_size} (mps, mlx)")
    else:
        tqdm.write(f"  Model  : {settings.model_size} ({settings.device}, {resolved_ct})")
    tqdm.write("─" * 60)


def _transcribe_and_diarize(
    wav_path: Path, settings: _RunSettings, hf_token: str,
) -> tuple[list[TranscriptionSegment], Optional[list]]:
    """Run both models on *wav_path*. Diarization is ``None`` without a token."""
    # parallel_stages is ignored while the four GPU calls are delegated to
    # ml_worker: the worker runs the stages one after another, and its pool
    # would start from the server (outside the warm worker) so Stop couldn't
    # kill it.
    from .ml_worker import active as _ml_active
    if settings.parallel_stages and hf_token and _ml_active() is None:
        return _run_parallel_transcribe_diarize(
            wav_path, settings.transcribe_kwargs(), settings.diarize_kwargs(hf_token)
        )

    segments = transcribe(wav_path, **settings.transcribe_kwargs())
    if not hf_token:
        return segments, None
    from .diarizer import diarize
    return segments, diarize(wav_path, **settings.diarize_kwargs(hf_token))


def _match_enrolled_speakers(
    wav_path: Path,
    diarization: list,
    unique_speakers: list[str],
    settings: _RunSettings,
    campaign: Optional[str],
    result_store: Optional[dict],
) -> tuple[dict[str, str], list[dict]]:
    """Name the detected speakers from the enrolled voice profiles.

    Returns ``(speaker_map, speaker_metadata)``; with no match at all, both use
    the raw diarization labels.
    """
    from .speaker_manager import load_profiles, match_speakers, stale_profile_keys

    profile_filter: Optional[set] = None
    if campaign:
        from .campaign_manager import get_campaign_profile_keys
        profile_filter = get_campaign_profile_keys(campaign)
        tqdm.write(f"  Campaign filter: {campaign} ({len(profile_filter)} member(s))")
    stale = stale_profile_keys({
        k: p for k, p in load_profiles().items()
        if profile_filter is None or k in profile_filter
    })
    if stale:
        tqdm.write(
            f"  Skipped {len(stale)} voice profile(s) from an older speaker model "
            f"({', '.join(stale)}); re-enroll them to match again."
        )
    match_scores: dict[str, tuple[str, float]] = {}
    # Only web jobs keep embeddings (in the sidecar, for the campaign relabel
    # pass); CLI runs skip the extra extraction.
    label_embeddings: Optional[dict] = {} if result_store is not None else None
    matches = match_speakers(
        audio_path=wav_path,
        diarization_segments=diarization,
        data_dir=None,
        device=settings.device,
        threshold=settings.similarity_threshold,
        profile_filter=profile_filter,
        allow_many_to_one=(settings.num_speakers is None),
        scores=match_scores,
        embeddings=label_embeddings,
    )
    if label_embeddings:
        result_store["speaker_embeddings"] = label_embeddings
    if not matches:
        # No profiles yet — use raw labels
        return ({s: s for s in unique_speakers},
                [{"name": label, "role": ""} for label in unique_speakers])

    tqdm.write("  Speaker matches:")
    for label, name in sorted(matches.items()):
        tqdm.write(f"    {label} → {name}{_score_note(name, match_scores.get(label))}")
    # Several labels can match one person: list each name once, in order.
    return matches, [{"name": name, "role": ""} for name in dict.fromkeys(matches.values())]


def _attribute_speakers(
    wav_path: Path,
    segments: list[TranscriptionSegment],
    diarization: list,
    settings: _RunSettings,
    *,
    campaign: Optional[str],
    enroll_speakers: bool,
    play_audio: bool,
    result_store: Optional[dict],
) -> tuple[list, dict[str, str], list[dict]]:
    """Give each segment a speaker, then name the speakers.

    Returns ``(aligned_segments, speaker_map, speaker_metadata)``.
    """
    from .aligner import align

    if result_store is not None:
        result_store["diarization_segments"] = list(diarization)
    if forced_alignment_enabled(settings.forced_alignment, settings.device):
        # Main process in both paths: needs only the WAV and segments.
        from .word_alignment import align_words
        segments, _ = align_words(wav_path, segments, settings.device, settings.language)
    aligned_segments = align(segments, diarization)
    if result_store is not None:
        result_store["aligned_segments"] = list(aligned_segments)

    first_heard: dict[str, float] = {}
    for seg in aligned_segments:
        if seg.speaker != "UNKNOWN":
            first_heard[seg.speaker] = min(seg.start, first_heard.get(seg.speaker, seg.start))
    unique_speakers = sorted(first_heard, key=first_heard.__getitem__)

    if enroll_speakers:
        speaker_map, speaker_metadata = _interactive_enroll(
            wav_path=wav_path,
            aligned_segments=aligned_segments,
            diarization=diarization,
            unique_speakers=unique_speakers,
            device=settings.device,
            play_audio=play_audio,
            similarity_threshold=settings.similarity_threshold,
        )
    else:
        speaker_map, speaker_metadata = _match_enrolled_speakers(
            wav_path, diarization, unique_speakers, settings, campaign, result_store)
    return aligned_segments, speaker_map, speaker_metadata


def _write_and_register(
    out_path: Path, content: str, *, overwrite: bool, campaign: Optional[str],
) -> None:
    """Write the transcript, then register it (the ``.md`` first, then the row).

    The folder it landed in decides its campaign; an output outside the
    transcripts folder is left untracked.
    """
    from .transcript_store import TranscriptExistsError, register
    from .atomic_files import atomic_write_text
    from .transcript_locations import dir_campaign
    if out_path.exists() and not overwrite:
        raise TranscriptExistsError(out_path.stem)  # appeared while we worked
    atomic_write_text(out_path, content)
    tqdm.write(f"  Wrote {out_path.name}")

    if dir_campaign(out_path.parent)[0]:
        register(out_path, origin="job")
    elif campaign:
        tqdm.write(
            f"  Note: {out_path.parent} isn't the transcripts folder; "
            "the transcript isn't tracked."
        )


def process_file(
    path: Path,
    output_dir: Optional[Path] = None,
    model_size: Optional[str] = None,
    device: str = "auto",
    language: Optional[str] = None,
    include_timestamps: Optional[bool] = None,
    overwrite: bool = False,
    no_diarize: bool = False,
    num_speakers: Optional[int] = None,
    min_speakers: Optional[int] = None,
    max_speakers: Optional[int] = None,
    enroll_speakers: bool = False,
    play_audio: bool = False,
    compute_type: str = "auto",
    vad_filter: Optional[bool] = None,
    initial_prompt: Optional[str] = None,
    hotwords: Optional[list[str]] = None,
    campaign: Optional[str] = None,
    job_id: Optional[str] = None,
    title: Optional[str] = None,
    forced_alignment: Optional[str] = None,
    skip_existing: bool = True,
    output_stem: Optional[str] = None,
    source_name: Optional[str] = None,
    _result_store: Optional[dict] = None,
) -> Path:
    """Run the full pipeline on one audio file and return the output .md path.

    ``None`` means "use config, else the built-in default" for
    ``model_size``, ``language``, ``include_timestamps``, and ``vad_filter``.
    An explicit value always wins.

    ``language="auto"`` explicitly requests auto-detection; it is applied after
    the config lookup (config may also say "auto") and becomes ``None`` before
    ``transcribe()``.

    ``device="auto"`` / ``compute_type="auto"`` mean hardware detection and
    dtype resolution, not config lookup.

    ``title`` overrides the frontmatter title without changing the output
    filename, so free text never becomes a path.

    ``output_stem`` names the ``.md`` (and the default title) when the input's
    own name isn't the transcript's; ``source_name`` is the frontmatter
    ``source_file`` when the input is a derived file.

    With diarization on and no speaker-count arguments, config
    ``min_speakers``/``max_speakers`` constrain the diarizer.

    ``forced_alignment`` is ``"auto"``/``"true"``/``"false"`` (``None`` = config).
    It only applies when diarization runs, since word timing only matters for
    speaker attribution.

    An existing output is never replaced without ``overwrite``. With
    ``skip_existing`` (the CLI) it is skipped up front and its path returned;
    without it (web jobs) ``TranscriptExistsError`` is raised instead, so a
    job can't report success on a transcript it didn't write. The check runs
    again just before writing, since a long job can race another writer.
    """
    path = Path(path)
    config = load_config()
    settings = _resolve_settings(
        config,
        model_size=model_size,
        device=device,
        language=language,
        include_timestamps=include_timestamps,
        no_diarize=no_diarize,
        num_speakers=num_speakers,
        min_speakers=min_speakers,
        max_speakers=max_speakers,
        compute_type=compute_type,
        vad_filter=vad_filter,
        initial_prompt=initial_prompt,
        hotwords=hotwords,
        campaign=campaign,
        forced_alignment=forced_alignment,
    )

    check_ffmpeg()
    validate_audio(path)

    out_dir = Path(output_dir) if output_dir else path.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    out_stem = output_stem or path.stem
    out_path = out_dir / (out_stem + ".md")

    if out_path.exists() and not overwrite:
        from .transcript_store import TranscriptExistsError
        if not skip_existing:
            raise TranscriptExistsError(out_path.stem)
        tqdm.write(f"  Skipping {path.name} — already processed{_campaign_note(out_path)} "
                   "(use --overwrite to re-run)")
        return out_path

    _log_run_header(path, out_path, settings)
    wav_path = convert_to_wav(path)

    # Deleted in the finally below; the sidecar records the original input.
    try:
        # Resolved before any model runs: without a token there's no diarization.
        hf_token = "" if no_diarize else get_hf_token(config)
        segments, diarization = _transcribe_and_diarize(wav_path, settings, hf_token)
        duration = get_duration(wav_path)

        speaker_map: Optional[dict[str, str]] = None
        speaker_metadata: list[dict] = []
        if diarization is not None:
            segments, speaker_map, speaker_metadata = _attribute_speakers(
                wav_path, segments, diarization, settings,
                campaign=campaign,
                enroll_speakers=enroll_speakers,
                play_audio=play_audio,
                result_store=_result_store,
            )
        if _result_store is not None:
            # Persist the label -> name map the formatter uses, for the web
            # enrollment wizard.
            _result_store["speaker_map"] = dict(speaker_map) if speaker_map else {}

        metadata = {
            "title": title or out_stem.replace("_", " ").replace("-", " ").title(),
            "source_file": source_name or path.name,
            "date_processed": datetime.date.today().isoformat(),
            "duration": format_duration(duration),
            "speakers": speaker_metadata,
        }
        if job_id:
            metadata["job_id"] = job_id

        content = to_markdown(
            segments,
            speaker_map=speaker_map,
            metadata=metadata,
            include_timestamps=settings.include_timestamps,
        )
        _write_and_register(out_path, content, overwrite=overwrite, campaign=campaign)
        return out_path
    finally:
        if wav_path != path:
            wav_path.unlink(missing_ok=True)


def _campaign_note(out_path: Path) -> str:
    """`` (in campaign <slug>)`` for an existing transcript that belongs to one."""
    try:
        from .transcript_locations import get_campaign_for_transcript
        from .transcript_locations import locate_path
        loc = locate_path(out_path)
        slug = get_campaign_for_transcript(loc.id) if loc is not None else None
    except Exception:
        return ""
    return f" (in campaign {slug!r})" if slug else ""


def _folder_output_path(input_path: Path, output_dir: Optional[Path], folder: Path) -> Path:
    """Return the .md output path process_file would use for a folder member.

    Mirrors process_file's own ``out_dir / (path.stem + ".md")`` logic
    (output_dir if given, else the input's parent — which for folder
    processing is always ``folder`` since audio_files are direct children).
    """
    out_base = Path(output_dir) if output_dir else folder
    return out_base / (input_path.stem + ".md")


def process_folder(
    folder: Path,
    output_dir: Optional[Path] = None,
    verbose: bool = False,
    workers: int = 1,
    **kwargs,
) -> tuple[list[Path], list[Path], list[str]]:
    """Process all audio files in a folder.

    Returns ``(successful_paths, skipped_paths, error_messages)``. Files whose
    output already exists are skipped up front (unless ``overwrite``) and
    never submitted.

    ``workers > 1`` uses ProcessPoolExecutor, only when the device resolves to
    ``cpu``: GPU memory can't be shared across processes.
    """
    folder = Path(folder)
    audio_files = sorted(
        f for f in folder.iterdir() if f.suffix.lower() in SUPPORTED_EXTENSIONS
    )

    if not audio_files:
        return [], [], []

    # Resolve effective device and enforce CPU-only guard
    effective_device = kwargs.get("device", "auto")
    if effective_device == "auto":
        effective_device = get_device()
    if workers > 1 and effective_device != "cpu":
        tqdm.write(
            f"  WARNING: --workers={workers} is only supported on CPU. "
            f"GPU processing requires a single worker. Clamping to 1."
        )
        workers = 1

    # Interactive enrollment requires a TTY — incompatible with subprocesses
    if workers > 1 and kwargs.get("enroll_speakers", False):
        tqdm.write(
            "  WARNING: --enroll-speakers requires interactive input and cannot "
            "run in parallel workers. Clamping to 1."
        )
        workers = 1

    overwrite = kwargs.get("overwrite", False)
    to_process: list[Path] = []
    skipped: list[Path] = []
    for f in audio_files:
        out_path = _folder_output_path(f, output_dir, folder)
        if out_path.exists() and not overwrite:
            skipped.append(f)
        else:
            to_process.append(f)

    for f in skipped:
        tqdm.write(f"  Skipping {f.name} — already processed (use --overwrite to re-run)")

    successes: list[Path] = []
    errors: list[str] = []

    if not to_process:
        return successes, skipped, errors

    if workers > 1:
        progress = tqdm(
            total=len(to_process),
            desc="Folder Progress",
            unit="file",
            position=0,
            leave=True,
            bar_format="{desc}: {percentage:3.0f}%|{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}]",
            dynamic_ncols=True,
        )
        with ProcessPoolExecutor(max_workers=workers) as executor:
            future_to_file = {
                executor.submit(process_file, f, output_dir=output_dir, **kwargs): f
                for f in to_process
            }
            for future in as_completed(future_to_file):
                f = future_to_file[future]
                progress.set_description(f"Finished {f.name}")
                progress.update(1)
                try:
                    result = future.result()
                    successes.append(result)
                except Exception as exc:
                    errors.append(f"{f.name}: {exc}")
                    tqdm.write(f"  ERROR {f.name}: {exc}")
        progress.close()
    else:
        progress = tqdm(
            to_process,
            desc="Folder Progress",
            unit="file",
            position=0,
            leave=True,
            bar_format="{desc}: {percentage:3.0f}%|{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}]",
            dynamic_ncols=True,
        )

        for f in progress:
            progress.set_description(f"Processing {f.name}")
            try:
                result = process_file(f, output_dir=output_dir, **kwargs)
                successes.append(result)
            except Exception as exc:
                errors.append(f"{f.name}: {exc}")
                tqdm.write(f"  ERROR {f.name}: {exc}")

    return successes, skipped, errors
