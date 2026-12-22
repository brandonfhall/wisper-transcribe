"""The Job record, its states and types, and how a failure is reported on it."""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

log = logging.getLogger(__name__)

# Job status literals
PENDING = "pending"
RUNNING = "running"
COMPLETED = "completed"
FAILED = "failed"
# Job type literals
JOB_TRANSCRIPTION = "transcription"
JOB_REFINE = "refine"
JOB_SUMMARIZE = "summarize"
JOB_ENROLL = "enroll"
# Open-ended job that holds the single worker slot for a whole local capture
# session, transcribing chunks from LocalCaptureManager's live sink.
JOB_LIVE = "live"
JOB_CAMPAIGN_JOURNAL = "campaign_journal"
JOB_CAMPAIGN_SUMMARY = "campaign_summary"
JOB_CAMPAIGN_RECAP = "campaign_recap"
JOB_SPEAKER_RELABEL = "speaker_relabel"
_MAX_LIVE_LINES = 2000  # mirrors _MAX_LOG_LINES below -- bound a very long session's memory
# job.error renders into HTML and SSE, and exception text often contains
# filesystem paths, so every failure maps to one of these generic messages
# and the real exception is logged (see _set_job_error).
_GENERIC_JOB_ERRORS = {
    JOB_TRANSCRIPTION: "Transcription failed — see server logs",
    JOB_REFINE: "Post-processing failed — see server logs",
    JOB_SUMMARIZE: "Post-processing failed — see server logs",
    JOB_ENROLL: "Enrollment failed",
    JOB_SPEAKER_RELABEL: "Speaker re-match failed — see server logs",
    JOB_CAMPAIGN_JOURNAL: "Journal update failed — see server logs",
    JOB_CAMPAIGN_SUMMARY: "Summary generation failed — see server logs",
    JOB_CAMPAIGN_RECAP: "Recap generation failed — see server logs",
}
LLM_UNAVAILABLE_ERROR = "LLM provider unavailable — check its API key and that it's reachable"
LLM_RESPONSE_ERROR = "The LLM returned an unusable response — see the log"
NOTHING_FOLDED_ERROR = "No session could be folded — see the log"
# In-memory growth caps. Internal resource limits, not user config.
_MAX_RETAINED_JOBS = 50   # cap on retained COMPLETED/FAILED jobs (never PENDING/RUNNING)
_MAX_LOG_LINES = 1000     # cap on Job.log_lines, oldest lines dropped first


class TranscriptMissingError(RuntimeError):
    """The pipeline reported a transcript path, but no file is there."""


def _append_capped(items: list, item: Any, cap: int) -> int:
    """Append ``item``, trimming the oldest entries past ``cap``.

    Returns how many entries were dropped.
    """
    items.append(item)
    overflow = len(items) - cap
    if overflow > 0:
        del items[:overflow]
        return overflow
    return 0


def resume_slice(items: list, dropped: int, last_idx: int) -> tuple[list, int]:
    """Map an absolute produced-so-far index onto the entries still retained.

    Returns the retained slice from ``last_idx`` on and the new absolute index.
    Used by the SSE streams that resume against capped job lists; a client that
    fell more than ``cap`` behind resumes from the oldest retained entry.
    """
    retained_start = dropped
    new_items = items[max(last_idx, retained_start) - retained_start:]
    return new_items, retained_start + len(items)


@dataclass
class Job:
    id: str
    status: str
    created_at: datetime
    input_path: str
    kwargs: dict[str, Any]
    # Human-readable name shown in the UI (defaults to input filename stem)
    name: str = ""
    # one of the JOB_* constants
    job_type: str = JOB_TRANSCRIPTION
    output_path: Optional[str] = None
    error: Optional[str] = None
    log_lines: list[str] = field(default_factory=list)
    # Lines trimmed from the front of log_lines; lets the SSE stream keep
    # absolute indices valid (see resume_slice).
    log_lines_dropped: int = 0
    progress: Optional[str] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    # Set after transcription completes when enroll flow is needed
    diarization_labels: list[str] = field(default_factory=list)
    # Full diarization segments retained for post-job enrollment (enroll_submit uses these)
    diarization_segments: list = field(default_factory=list)
    # Raw label -> display name map the formatter used; persisted to _diar.json.
    speaker_map: dict[str, str] = field(default_factory=dict)
    # Raw label -> voice embedding from matching; persisted to _diar.json.
    speaker_embeddings: dict = field(default_factory=dict)
    # speaker_label -> path to a short audio excerpt (for enrollment wizard)
    speaker_excerpts: dict[str, str] = field(default_factory=dict)
    # Threading event set by cancel() to signal the worker to abort
    _cancel_event: threading.Event = field(
        default_factory=threading.Event, repr=False, compare=False
    )
    # Post-processing flags: run refine/summarize after transcription
    post_refine: bool = False
    post_summarize: bool = False
    # For LLM jobs: path to the transcript being processed
    llm_transcript_path: Optional[str] = None
    # The transcript's row id, resolved from output_path or set at submit.
    transcript_id: Optional[int] = None
    # For summarize jobs: path to the generated .summary.md file
    summary_path: Optional[str] = None
    # True when input_path came from a wisper_upload_* temp file, judged from
    # the original basename at submit. Only these are ever extracted and deleted.
    is_web_upload: bool = False
    # The job's ``wisper_upload_<job-id>`` temp folder (the moved upload and
    # its extracted WAV); "" for any other input. In memory only.
    upload_dir: str = ""
    # Frozen at submit from the original input, so the Extract step doesn't
    # change when ``input_path`` does. None: derive from ``input_path``.
    needs_extraction_flag: Optional[bool] = None
    # Transcription of a recording's combined track: which recording. The
    # recording's "transcribing" status and job link are derived from this.
    recording_id: Optional[str] = None
    # JOB_ENROLL: transcript path. The runner re-reads its _diar.json sidecar
    # rather than carrying segments on the job.
    enroll_md_path: Optional[str] = None
    # JOB_ENROLL: validated rename groups (display_name -> [raw_label, ...]).
    enroll_groups: dict[str, list[str]] = field(default_factory=dict)
    # For JOB_ENROLL jobs: device to run embedding extraction on.
    enroll_device: str = "cpu"
    # JOB_ENROLL mode: "wizard" (post-transcription wizard), "standalone"
    # (/speakers/enroll upload), or "recording" (Discord per-user track).
    enroll_mode: str = "wizard"
    # Mode-specific string parameters for standalone/recording enroll jobs.
    enroll_params: dict[str, Any] = field(default_factory=dict)
    # JOB_LIVE: the Recording.id being transcribed. Looked up by scanning
    # jobs (find_live_job_for_recording) rather than stored on the Recording.
    live_recording_id: Optional[str] = None
    # Fed by LocalCaptureManager's tick thread via set_live_sink().
    live_ring_buffer: Any = None
    # Set by stop_live(). Ending a session is normal completion, distinct from
    # _cancel_event (which fails the job as "Cancelled").
    live_stop_event: threading.Event = field(
        default_factory=threading.Event, repr=False, compare=False
    )
    # recordings/<id>/live_transcript.md; SSE reads job.live_lines instead.
    live_output_path: Optional[str] = None
    # Committed lines so far, as plain dicts (LiveLine.to_dict()) so the SSE
    # route can json.dumps them directly -- see GET /recordings/{id}/live.
    live_lines: list[dict] = field(default_factory=list)
    live_lines_dropped: int = 0  # mirrors log_lines_dropped -- see append_live_line()

    def append_log(self, line: str) -> None:
        """Append a log line, trimming the oldest past _MAX_LOG_LINES.

        Drops are counted in ``log_lines_dropped`` so SSE indices stay valid.
        """
        self.log_lines_dropped += _append_capped(self.log_lines, line, _MAX_LOG_LINES)

    def append_live_line(self, line_dict: dict) -> None:
        """Append one committed live-transcript line (JOB_LIVE), trimming
        the oldest once _MAX_LIVE_LINES is exceeded -- same bounded-memory
        pattern as append_log()/_MAX_LOG_LINES, sized for a multi-hour
        session's line count rather than a transcription job's log chatter.
        """
        self.live_lines_dropped += _append_capped(self.live_lines, line_dict, _MAX_LIVE_LINES)

    @property
    def will_align(self) -> bool:
        """True when this transcription job runs forced word alignment.

        Mirrors process_file(): only with diarization (not ``no_diarize``, and
        a HuggingFace token available) and when ``forced_alignment`` resolves
        on for the device. Drives the job page's Align step.
        """
        if self.job_type != JOB_TRANSCRIPTION or self.kwargs.get("no_diarize"):
            return False
        import os
        from wisper_transcribe.config import forced_alignment_enabled, get_device, load_config

        config = load_config()
        if not (os.environ.get("HUGGINGFACE_TOKEN") or os.environ.get("HF_TOKEN")
                or config.get("hf_token")):
            return False
        device = self.kwargs.get("device") or "auto"
        if device == "auto":
            device = get_device()
        setting = self.kwargs.get("forced_alignment")
        if setting is None:
            setting = config.get("forced_alignment", "auto")
        return forced_alignment_enabled(setting, device)

    @property
    def needs_extraction(self) -> bool:
        """True when the input must be streamed through ffmpeg before transcription.

        Anything that isn't a `.wav` (mp3, m4a, m4b, flac, ogg, mp4, mkv, …)
        is converted to 16 kHz mono WAV via `_extract_first_audio_track`.
        WAVs are passthrough-checked and may also re-encode silently if their
        rate/channels are wrong — but the common case is no extraction.
        """
        if self.needs_extraction_flag is not None:
            return self.needs_extraction_flag
        from pathlib import Path as _Path
        return _Path(self.input_path or "").suffix.lower() != ".wav"


def _set_job_error(job: "Job", exc: BaseException) -> None:
    """Set a generic, path-free error on *job* and log the real exception.

    ``"Cancelled"`` is kept verbatim; the job-detail template checks for it.
    A cancel never replaces an error already set (shutdown sets INTERRUPTED
    before it cancels the job).
    """
    if isinstance(exc, InterruptedError):
        job.error = job.error or "Cancelled"
        return
    log.error("Job %s (%s) failed", job.id, job.job_type, exc_info=exc)
    from wisper_transcribe.llm.errors import LLMResponseError, LLMUnavailableError
    from wisper_transcribe.transcript_store import TranscriptExistsError
    if isinstance(exc, LLMUnavailableError):
        job.error = LLM_UNAVAILABLE_ERROR
        return
    if isinstance(exc, LLMResponseError):
        job.error = LLM_RESPONSE_ERROR
        return
    if isinstance(exc, TranscriptExistsError):
        job.error = "Transcript already exists"
        return
    if isinstance(exc, TranscriptMissingError):
        job.error = "Transcript file missing after write"
        return
    if isinstance(exc, FileNotFoundError):
        # Known input error — short, safe text with no path reflected.
        job.error = "Input file not found"
        return
    job.error = _GENERIC_JOB_ERRORS.get(job.job_type, "Job failed — see server logs")
