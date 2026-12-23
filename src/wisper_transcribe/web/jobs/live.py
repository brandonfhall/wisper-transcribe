"""Runs a live-transcription job for the length of a recording session."""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from pathlib import Path

from wisper_transcribe import file_registry

from .model import COMPLETED, Job

log = logging.getLogger(__name__)


def run_live_job(job: Job) -> None:
    """Run a live-transcription session until ``live_stop_event`` is set.

    Stopping is normal completion (COMPLETED), not cancellation. Each line
    goes to ``job.live_lines`` (for SSE) and ``live_transcript.md``; the
    post-session Transcribe pass remains the authoritative transcript.

    Per-chunk failures are handled inside ``run_live_loop()``. A setup
    failure fails the job but is not re-raised, so the page shows "session
    ended" rather than a traceback.
    """
    from wisper_transcribe.config import get_device
    from wisper_transcribe.web.live_speakers import build_labeler
    from wisper_transcribe.web.live_transcribe import NOISE_FLOOR_RMS, run_live_loop

    def _on_line(line) -> None:
        line_dict = line.to_dict()
        job.append_live_line(line_dict)
        if job.live_output_path:
            try:
                speaker = line_dict["speaker"]
                ts = line_dict["start_s"]
                with open(job.live_output_path, "a", encoding="utf-8") as f:
                    f.write(f"**{speaker}** *({ts:.1f}s)*: {line_dict['text']}\n\n")
            except OSError:
                log.warning("Failed to append live transcript line to %s", job.live_output_path)

    try:
        if job.live_output_path:
            Path(job.live_output_path).parent.mkdir(parents=True, exist_ok=True)
            if not Path(job.live_output_path).exists():
                Path(job.live_output_path).write_text(
                    "# Live transcript\n\n", encoding="utf-8"
                )

        # A Discord buffer names lines by user; voice matching is for local
        # inputs that aren't pinned to one person.
        attribute = getattr(job.live_ring_buffer, "attribute", None)
        mic_label = job.kwargs.get("mic_label", "You")
        system_label = job.kwargs.get("system_label")
        labeler = None
        if attribute is None and (mic_label is None or system_label is None):
            device = job.kwargs.get("device", "auto")
            labeler = build_labeler(
                job.kwargs.get("campaign_slug"),
                job.kwargs.get("pinned_profile_keys", []),
                get_device() if device == "auto" else device,
                on_warning=job.append_log,
            )

        run_live_loop(
            job.live_ring_buffer,
            job.live_stop_event,
            _on_line,
            model_size=job.kwargs.get("model_size", "base"),
            device=job.kwargs.get("device", "auto"),
            compute_type=job.kwargs.get("compute_type", "auto"),
            language=job.kwargs.get("language", "en"),
            mic_label=mic_label,
            system_label=system_label,
            get_noise_floor=lambda: job.kwargs.get("noise_floor", NOISE_FLOOR_RMS),
            on_warning=job.append_log,
            labeler=labeler,
            hotwords=job.kwargs.get("hotwords") or None,
            attribute=attribute,
        )
        job.status = COMPLETED
    except Exception:
        log.error("Live transcription job %s failed", job.id, exc_info=True)
        job.status = COMPLETED  # ended, not "failed" -- see docstring
    finally:
        job.finished_at = datetime.now()
        if job.live_output_path and Path(job.live_output_path).is_file():
            try:
                file_registry.add_if_owned(
                    Path(job.live_output_path), kind="live_draft",
                    owner=file_registry.Owner.for_recording(job.live_recording_id))
            except sqlite3.Error:
                log.warning("Could not register the live draft", exc_info=True)
