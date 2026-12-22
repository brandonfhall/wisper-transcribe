"""Connects a job's thread to its log and progress, and its GPU calls to the ML worker."""
from __future__ import annotations

from wisper_transcribe import progress
from wisper_transcribe.config import load_config
from wisper_transcribe.ml_worker import MLWorker

from .model import Job


class _JobReporter(progress.Reporter):
    """Sends the job thread's output to the job, and stops a cancelled job.

    Status lines also go to the server's terminal. ``list.append()`` is atomic
    under the GIL, so the event loop reads ``log_lines`` without a lock.
    """

    def __init__(self, job: "Job") -> None:
        self._job = job
        self._stream = _LineStream(self)

    def check(self) -> None:
        if self._job._cancel_event.is_set():
            raise InterruptedError("Job cancelled by user")

    def log(self, message: str) -> None:
        progress.echo(message)
        self.append(message)

    def append(self, message: str) -> None:
        if message.strip():
            self._job.append_log(message.strip())

    def bar(self, text: str) -> None:
        _set_job_progress(self._job, text)

    def stream(self) -> "_LineStream":  # type: ignore[override]
        return self._stream


class _LineStream:
    """Collects an LLM client's partial writes into whole job log lines."""

    def __init__(self, reporter: _JobReporter) -> None:
        self._reporter = reporter
        self._buf = ""

    def write(self, s: str) -> None:
        self._reporter.check()
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self._reporter.append(line)

    def flush(self) -> None:
        pass


def _set_job_progress(job: "Job", msg: str) -> None:
    """Set ``job.progress`` from a worker bar render (delegated jobs)."""
    stripped = msg.strip()
    if stripped:
        job.progress = stripped


def _ml_worker_enabled() -> bool:
    """True when config opts into the warm ML worker (default: yes).

    Read through this module's ``load_config`` so tests can patch one place.
    """
    return bool(load_config().get("ml_worker", True))


def delegation(job: Job, worker: MLWorker):
    """Return a ``delegating()`` context for *job*, or a no-op when off.

    On: the four GPU functions run in ``worker``'s warm child, ``on_log``
    is this thread's reporter,
    bars update ``job.progress``, and ``job._cancel_event`` kills the child.
    Off: ``nullcontext`` keeps today's in-process behaviour unchanged.
    """
    from contextlib import nullcontext

    if not _ml_worker_enabled():
        return nullcontext()
    from wisper_transcribe.ml_worker import delegating
    return delegating(
        worker,
        cancel_event=job._cancel_event,
        on_log=progress.log,
        on_bar=lambda msg: _set_job_progress(job, msg),
    )
