"""Runs transcription jobs: extract, transcribe, keep the audio, chained LLM work."""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from collections.abc import Callable

from wisper_transcribe import progress
from wisper_transcribe.ml_worker import MLWorker
from wisper_transcribe.pipeline import process_file

from .artifacts import (
    _delete_temp_upload,
    _extract_speaker_excerpts,
    _keep_audio,
    _write_enrollment_sidecar,
)
from .llm import run_post_process
from .model import COMPLETED, FAILED, Job, TranscriptMissingError, _set_job_error
from .reporter import _JobReporter, delegation

log = logging.getLogger(__name__)


def run_transcription_job(job: Job, worker: MLWorker, *, on_complete: Callable[[Job], None],
                          on_error: Callable[[Job], None]) -> None:
    """Runs in a thread. ``on_complete`` is called just before the job is marked
    completed, ``on_error`` after it is marked failed."""
    try:
        with progress.reporting(_JobReporter(job)):
            _transcribe(job, worker, on_complete)
    except InterruptedError:
        job.status = FAILED
        job.error = job.error or "Cancelled"  # a shutdown has set its own
        _delete_temp_upload(job)
        on_error(job)
    except Exception as exc:
        job.status = FAILED
        _set_job_error(job, exc)
        _delete_temp_upload(job)
        on_error(job)
        raise
    finally:
        job.finished_at = datetime.now()


def _transcribe(job: Job, worker: MLWorker, on_complete: Callable[[Job], None]) -> None:
    """Extract, transcribe, keep the audio, and run any chained LLM work."""
    if job.is_web_upload and job.upload_dir:
        # Only the WAV is read from here on, so the upload (a video can
        # be gigabytes) goes as soon as it has been extracted.
        from wisper_transcribe.audio_utils import convert_to_wav
        upload = Path(job.input_path)
        wav = convert_to_wav(
            upload, out_path=Path(job.upload_dir) / "extracted" / "audio.wav")
        if Path(wav) != upload:
            try:
                upload.unlink()
                job.append_log("Extracted audio; deleted the uploaded file")
            except OSError:
                job.append_log("Extracted audio; could not delete the uploaded file")
        job.input_path = str(wav)

    _result_store: dict = {}
    with delegation(job, worker):
        output_path = process_file(Path(job.input_path), _result_store=_result_store,
                                   job_id=job.id, skip_existing=False, **job.kwargs)
    if not Path(output_path).is_file():
        from wisper_transcribe.config import get_output_root
        job.append_log(f"Transcripts folder: {job.kwargs.get('output_dir') or get_output_root()}")
        raise TranscriptMissingError(Path(output_path).name)
    job.diarization_segments = _result_store.get("diarization_segments", [])
    job.speaker_map = _result_store.get("speaker_map", {})
    job.speaker_embeddings = _result_store.get("speaker_embeddings", {})
    job.output_path = str(output_path)

    # Excerpts are cut from the extracted WAV (or a recording's combined track).
    _extract_speaker_excerpts(job, output_path,
                              aligned_segments=_result_store.get("aligned_segments", []),
                              diarization_segments=job.diarization_segments)

    if job.upload_dir:
        _keep_audio(job, Path(output_path))
    sidecar_written = _write_enrollment_sidecar(job, output_path)
    if job.upload_dir:
        from wisper_transcribe import transcript_store
        if job.diarization_segments and not sidecar_written and job.input_path:
            # The sidecar write failed after the encode: don't leave the
            # new FLAC unregistered.
            try:
                transcript_store.set_audio(Path(output_path), Path(job.input_path))
            except Exception:
                log.warning("Could not record the audio for %s", Path(output_path).name,
                            exc_info=True)
        elif not job.diarization_segments:
            try:
                transcript_store.set_audio(
                    Path(output_path), Path(job.input_path) if job.input_path else None)
            except Exception:
                log.warning("Could not record the audio for %s", Path(output_path).name,
                            exc_info=True)
        _delete_temp_upload(job)
        job.is_web_upload = False

    # Chain LLM post-processing if requested; defer COMPLETED until done
    if job.post_refine or job.post_summarize:
        run_post_process(job, Path(output_path))

    # Before COMPLETED, so anyone waiting on the status sees the
    # callback's effects (the recording hand-off links its transcript).
    on_complete(job)
    job.status = COMPLETED
