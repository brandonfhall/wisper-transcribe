"""In-process job queue for transcription, LLM, enrollment, journal, and live jobs.

- Jobs live in memory (dict keyed by UUID) and never resume after a restart;
  ``job_history`` records every state change in the ``jobs`` table.
- One asyncio task drains a FIFO queue and runs each job in a thread via
  asyncio.to_thread(), so the event loop stays responsive.
- Exactly one job runs at a time: the transcriber/diarizer/embedding model
  globals are not thread-safe.
- Progress: a job runs inside ``progress.reporting(_JobReporter(job))``, which
  sends its thread's status lines, bars, and LLM status to the job for SSE and
  raises when the job is cancelled.
- Enroll jobs report progress through a plain callback into job.log_lines.
"""
from .model import (
    COMPLETED,
    FAILED,
    JOB_CAMPAIGN_JOURNAL,
    JOB_CAMPAIGN_RECAP,
    JOB_CAMPAIGN_SUMMARY,
    JOB_ENROLL,
    JOB_LIVE,
    JOB_REFINE,
    JOB_SPEAKER_RELABEL,
    JOB_SUMMARIZE,
    JOB_TRANSCRIPTION,
    Job,
    LLM_RESPONSE_ERROR,
    LLM_UNAVAILABLE_ERROR,
    NOTHING_FOLDED_ERROR,
    PENDING,
    RUNNING,
    resume_slice,
)
from .queue import JobQueue

__all__ = [
    "COMPLETED",
    "FAILED",
    "JOB_CAMPAIGN_JOURNAL",
    "JOB_CAMPAIGN_RECAP",
    "JOB_CAMPAIGN_SUMMARY",
    "JOB_ENROLL",
    "JOB_LIVE",
    "JOB_REFINE",
    "JOB_SPEAKER_RELABEL",
    "JOB_SUMMARIZE",
    "JOB_TRANSCRIPTION",
    "Job",
    "JobQueue",
    "LLM_RESPONSE_ERROR",
    "LLM_UNAVAILABLE_ERROR",
    "NOTHING_FOLDED_ERROR",
    "PENDING",
    "RUNNING",
    "resume_slice",
]
