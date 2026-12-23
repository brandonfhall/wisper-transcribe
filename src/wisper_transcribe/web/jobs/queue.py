"""The in-process queue that runs transcription, LLM, enrollment, journal, and live jobs."""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from collections.abc import Callable, Collection


from ..temp_uploads import temp_prefix
from .artifacts import _delete_enroll_source, _delete_temp_upload
from .enroll import run_enroll_job, run_relabel_job
from .live import run_live_job
from .llm import run_digest_job, run_journal_job, run_llm_job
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
    PENDING,
    RUNNING,
    _MAX_RETAINED_JOBS,
    _set_job_error,
)
from .transcription import run_transcription_job


def _record_history(job: Job, *, required: bool = False) -> None:
    """Write the job's current state to the ``jobs`` table.

    ``required=True`` re-raises (a submit whose row can't be written must not
    queue); the default swallows, so a status update never breaks the job.
    """
    from wisper_transcribe import job_history
    if required:
        job_history.record_required(job)
    else:
        job_history.record(job)


class JobQueue:
    """In-memory job queue backed by a single asyncio background worker."""

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._worker_task: Optional[asyncio.Task] = None  # type: ignore[type-arg]
        self._on_complete_callbacks: dict[str, Callable[[Job], None]] = {}
        self._on_error_callbacks: dict[str, Callable[[Job], None]] = {}
        # One warm spawned child for the four GPU functions. Lazily spawned on
        # the first delegated call; never spawned when ml_worker is off.
        from wisper_transcribe.ml_worker import MLWorker
        self._ml_worker = MLWorker()

    def _enqueue(self, job: Job) -> None:
        """Record the job in history, then track and queue it.

        The job types the busy guard reads (transcription, journal, digests,
        relabel) write their row first and re-raise: a job whose row can't be
        written must not be queued, or a move could miss it. The others keep the
        swallowing ``record``.
        """
        required = job.job_type in (
            JOB_TRANSCRIPTION, JOB_CAMPAIGN_JOURNAL, JOB_SPEAKER_RELABEL,
            JOB_CAMPAIGN_SUMMARY, JOB_CAMPAIGN_RECAP)
        _record_history(job, required=required)
        self._jobs[job.id] = job
        self._queue.put_nowait(job.id)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Start the background worker.  Call from FastAPI lifespan startup."""
        self._worker_task = asyncio.create_task(self._worker())

    async def stop(self) -> None:
        """Stop the background worker.  Call from FastAPI lifespan shutdown."""
        if self._worker_task:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
        # Never let the ML child outlive the server holding the GPU.
        await asyncio.to_thread(self._ml_worker.stop)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def submit(
        self,
        input_path: str,
        *,
        on_complete: Optional[Callable[[Job], None]] = None,
        on_error: Optional[Callable[[Job], None]] = None,
        **kwargs: Any,
    ) -> Job:
        """Enqueue a transcription job and return it.

        ``original_stem`` names the job and the transcript (it reaches
        ``process_file`` as ``output_stem``); a temp upload is moved into a
        ``wisper_upload_<tag>_<job-id>`` folder the job deletes when it ends.
        ``source_name`` is forwarded as the frontmatter ``source_file``.
        ``recording_id``, ``post_refine`` and ``post_summarize`` are stripped
        before forwarding; the last two chain LLM post-processing.

        ``on_complete`` / ``on_error`` run in the worker thread when the job
        completes or fails (including cancellation), so callers with external
        state (e.g. a Recording's status) can update it. ``on_complete`` runs
        before the job reads as completed.
        """
        import re
        import shutil

        job_id = str(uuid.uuid4())
        original_stem: str = re.split(r"[\\/]", kwargs.pop("original_stem", "") or "")[-1]
        recording_id: Optional[str] = kwargs.pop("recording_id", None)
        post_refine: bool = bool(kwargs.pop("post_refine", False))
        post_summarize: bool = bool(kwargs.pop("post_summarize", False))

        if not original_stem:
            original_stem = Path(input_path).stem
        if not kwargs.get("source_name"):
            kwargs.pop("source_name", None)

        # The transcript is named after the job, not after the input file.
        kwargs["output_stem"] = original_stem

        # Freeze the alignment setting at submit so the job page's Align step
        # and the run agree even if the config changes while queued.
        if kwargs.get("forced_alignment") is None:
            from wisper_transcribe.config import load_config
            kwargs["forced_alignment"] = load_config().get("forced_alignment", "auto")

        tmp_path = Path(input_path)
        is_web_upload = tmp_path.name.startswith("wisper_upload_")
        needs_extraction = tmp_path.suffix.lower() != ".wav"

        # An upload gets a folder of its own so the job can delete everything
        # it made, whatever the file ends up called.
        upload_dir = ""
        if is_web_upload and tmp_path.exists():
            folder = tmp_path.parent / f"{temp_prefix('upload')}{job_id}"
            folder.mkdir()
            try:
                moved = folder / (original_stem + tmp_path.suffix)
                try:
                    shutil.move(str(tmp_path), str(moved))
                except OSError:
                    # A name the filesystem refuses (e.g. a Windows-reserved one).
                    moved = folder / ("upload" + tmp_path.suffix)
                    shutil.move(str(tmp_path), str(moved))
            except OSError:
                shutil.rmtree(folder, ignore_errors=True)
                raise
            upload_dir = str(folder)
            input_path = str(moved)

        job = Job(
            id=job_id,
            status=PENDING,
            created_at=datetime.now(),
            input_path=input_path,
            kwargs=kwargs,
            name=original_stem,
            job_type=JOB_TRANSCRIPTION,
            post_refine=post_refine,
            post_summarize=post_summarize,
            is_web_upload=is_web_upload,
            upload_dir=upload_dir,
            needs_extraction_flag=needs_extraction,
            recording_id=recording_id,
        )
        if on_complete is not None:
            self._on_complete_callbacks[job.id] = on_complete
        if on_error is not None:
            self._on_error_callbacks[job.id] = on_error
        # Record the transcript the job will write, resolved from the output
        # dir at submit, so a pending re-transcribe or overwrite is found by
        # the busy guard and job history even before the file exists.
        output_dir = kwargs.get("output_dir")
        if output_dir:
            from wisper_transcribe.transcript_locations import locate_path
            loc = locate_path(Path(output_dir) / f"{original_stem}.md")
            if loc is not None:
                job.transcript_id = loc.id
        try:
            self._enqueue(job)
        except Exception:
            # The row could not be written, so the job must not be queued: drop
            # the temp upload it would have owned and let the caller report it.
            self._on_complete_callbacks.pop(job.id, None)
            self._on_error_callbacks.pop(job.id, None)
            _delete_temp_upload(job)
            raise
        return job

    def submit_llm(
        self,
        transcript_path: str,
        job_type: str,
        name: str = "",
    ) -> Job:
        """Enqueue a standalone refine or summarize LLM job."""
        display_name = name or Path(transcript_path).stem
        label = "Refine" if job_type == JOB_REFINE else "Summarize"
        job = Job(
            id=str(uuid.uuid4()),
            status=PENDING,
            created_at=datetime.now(),
            input_path=transcript_path,
            kwargs={},
            name=f"{label}: {display_name}",
            job_type=job_type,
            llm_transcript_path=transcript_path,
        )
        self._enqueue(job)
        return job

    def submit_enroll(
        self,
        md_path: str,
        transcript_name: str,
        groups: dict[str, list[str]],
        device: str = "cpu",
    ) -> Job:
        """Enqueue embedding extraction for a wizard submission.

        Renames were already applied in the route (``apply_renames()``).
        ``output_path`` is set now so "View transcript" works while the job runs.
        """
        job = Job(
            id=str(uuid.uuid4()),
            status=PENDING,
            created_at=datetime.now(),
            input_path=md_path,
            kwargs={},
            name=f"Enroll: {transcript_name}",
            job_type=JOB_ENROLL,
            output_path=md_path,
            enroll_md_path=md_path,
            enroll_groups=groups,
            enroll_device=device,
        )
        self._enqueue(job)
        return job

    def submit_standalone_enroll(
        self,
        upload_path: str,
        *,
        profile_key: str,
        display_name: str,
        role: str = "",
        notes: str = "",
        update: bool = False,
    ) -> Job:
        """Enqueue a standalone enrollment from an uploaded file.

        The ``wisper_enroll_*`` upload is renamed to ``wisper_enrollsrc_<tag>_<id>``
        now so the startup sweep's ``wisper_enroll_*`` glob never matches a file
        a pending job needs. ``_run_standalone_enroll`` deletes it in a ``finally``.
        """
        import shutil

        job_id = str(uuid.uuid4())
        src = Path(upload_path)
        if src.exists() and src.name.startswith("wisper_enroll_"):
            renamed = src.with_name(f"{temp_prefix('enrollsrc')}{job_id}{src.suffix}")
            shutil.move(str(src), str(renamed))
            src = renamed

        job = Job(
            id=job_id,
            status=PENDING,
            created_at=datetime.now(),
            input_path=str(src),
            kwargs={},
            name=f"Enroll: {display_name}",
            job_type=JOB_ENROLL,
            enroll_mode="standalone",
            enroll_params={
                "profile_key": profile_key,
                "display_name": display_name,
                "role": role,
                "notes": notes,
                "update": bool(update),
            },
        )
        self._enqueue(job)
        return job

    def submit_recording_enroll(
        self,
        *,
        recording_id: str,
        discord_uid: str,
        per_user_dir: str,
        profile_key: str,
        display_name: str,
    ) -> Job:
        """Enqueue enrollment of an unbound Discord speaker from their per-user track.

        The recording's audio is never deleted. On success the runner also binds
        the speaker in the recording and its campaign.
        """
        job = Job(
            id=str(uuid.uuid4()),
            status=PENDING,
            created_at=datetime.now(),
            input_path=per_user_dir,
            kwargs={},
            name=f"Enroll: {display_name}",
            job_type=JOB_ENROLL,
            enroll_mode="recording",
            enroll_params={
                "recording_id": recording_id,
                "discord_uid": discord_uid,
                "per_user_dir": per_user_dir,
                "profile_key": profile_key,
                "display_name": display_name,
            },
        )
        self._enqueue(job)
        return job

    def submit_live(
        self,
        recording_id: str,
        output_path: str,
        model_size: str = "base",
        device: str = "auto",
        compute_type: str = "auto",
        language: Optional[str] = "en",
        mic_label: Optional[str] = "You",
        system_label: Optional[str] = None,
        noise_floor: Optional[float] = None,
        campaign_slug: Optional[str] = None,
        pinned_profile_keys: Collection[str] = (),
        hotwords: Optional[list[str]] = None,
        name: Optional[str] = None,
        ring_buffer=None,
    ) -> Job:
        """Enqueue a JOB_LIVE job for a just-started local capture session.

        Runs until ``stop_live()``, holding the only worker slot for the whole
        session.

        ``mic_label`` and ``system_label`` pin that input's lines to one name;
        None detects the voice instead.
        ``campaign_slug`` scopes live speaker names to that campaign's roster;
        ``pinned_profile_keys`` (the people pinned to an input) are never
        offered as a detected voice. ``hotwords`` is the configured vocabulary, read
        once at session start. ``ring_buffer`` defaults to a local session's
        ``LiveRingBuffer``; a Discord session passes a ``DiscordLiveBuffer``,
        whose ``attribute()`` names lines by Discord user.
        ``noise_floor`` (default ``NOISE_FLOOR_RMS``) seeds
        ``job.kwargs["noise_floor"]``, which ``set_live_noise_floor()`` can change
        while the job runs; the loop re-reads it every chunk.

        The caller wires ``job.live_ring_buffer.push`` onto
        ``LocalCaptureManager.set_live_sink()``.
        """
        from wisper_transcribe.web.live_transcribe import NOISE_FLOOR_RMS, LiveRingBuffer

        # Model params ride on job.kwargs (already a plain dict field on
        # every Job) rather than adding five more dataclass fields.
        job = Job(
            id=str(uuid.uuid4()),
            status=PENDING,
            created_at=datetime.now(),
            input_path="",
            kwargs={
                "model_size": model_size, "device": device,
                "compute_type": compute_type, "language": language,
                "mic_label": mic_label, "system_label": system_label,
                "noise_floor": noise_floor if noise_floor is not None else NOISE_FLOOR_RMS,
                "campaign_slug": campaign_slug,
                "pinned_profile_keys": list(pinned_profile_keys),
                "hotwords": list(hotwords or []),
            },
            name=f"Live: {name or recording_id[:8]}",
            job_type=JOB_LIVE,
            live_recording_id=recording_id,
            live_ring_buffer=ring_buffer if ring_buffer is not None else LiveRingBuffer(),
            live_output_path=output_path,
        )
        self._enqueue(job)
        return job

    def submit_journal(
        self,
        slug: str,
        name: str = "",
        session_stem: Optional[str] = None,
        fold_all: bool = False,
        rebuild: bool = False,
        resummarize: bool = False,
    ) -> Job:
        """Enqueue a rolling-journal job for a campaign.

        ``rebuild=True`` resets the journal and re-folds every session's
        existing summary (one LLM call each; ``journal.refold_campaign``).
        With ``resummarize=True`` too, every session is re-summarized first
        (two calls each; ``journal.rebuild_campaign``). The route must get the
        user's confirmation first.
        """
        job = Job(
            id=str(uuid.uuid4()),
            status=PENDING,
            created_at=datetime.now(),
            input_path="",
            kwargs={"slug": slug, "session_stem": session_stem,
                    "fold_all": fold_all, "rebuild": rebuild,
                    "resummarize": resummarize},
            name=name or (f"Rebuild journal: {slug}" if rebuild else f"Journal: {slug}"),
            job_type=JOB_CAMPAIGN_JOURNAL,
        )
        self._enqueue(job)
        return job

    def submit_campaign_summary(self, slug: str, name: str = "") -> Job:
        """Enqueue a combined-summary job for a campaign."""
        job = Job(
            id=str(uuid.uuid4()),
            status=PENDING,
            created_at=datetime.now(),
            input_path="",
            kwargs={"slug": slug},
            name=name or f"Combined summary: {slug}",
            job_type=JOB_CAMPAIGN_SUMMARY,
        )
        self._enqueue(job)
        return job

    def submit_campaign_recap(self, slug: str, sessions: int = 1, name: str = "") -> Job:
        """Enqueue a "Previously on…" recap job for a campaign."""
        job = Job(
            id=str(uuid.uuid4()),
            status=PENDING,
            created_at=datetime.now(),
            input_path="",
            kwargs={"slug": slug, "sessions": int(sessions)},
            name=name or f"Recap: {slug}",
            job_type=JOB_CAMPAIGN_RECAP,
        )
        self._enqueue(job)
        return job

    def submit_relabel(self, slug: str, name: str = "") -> Job:
        """Enqueue a campaign-wide speaker re-match (``speaker_registry.relabel_campaign``)."""
        job = Job(
            id=str(uuid.uuid4()),
            status=PENDING,
            created_at=datetime.now(),
            input_path="",
            kwargs={"slug": slug},
            name=name or f"Re-match speakers: {slug}",
            job_type=JOB_SPEAKER_RELABEL,
        )
        self._enqueue(job)
        return job

    def set_live_noise_floor(self, job_id: str, noise_floor: float) -> bool:
        """Live-update a running JOB_LIVE job's noise floor. Returns False
        if the job doesn't exist (route layer turns that into a 404)."""
        job = self._jobs.get(job_id)
        if job is None:
            return False
        job.kwargs["noise_floor"] = noise_floor
        return True

    def queued_stems(self, output_dir) -> set[str]:
        """Names pending or running transcription jobs will write in ``output_dir``.

        The name check looks at disk and the database only, so two uploads of
        one name queued together would both pass and the second fail late
        with "Transcript already exists"; the upload route adds these.
        """
        import os

        want = os.path.normcase(os.path.abspath(str(output_dir)))
        return {
            j.kwargs["output_stem"]
            for j in self._jobs.values()
            if j.job_type == JOB_TRANSCRIPTION and j.status in (PENDING, RUNNING)
            and j.kwargs.get("output_stem") and j.kwargs.get("output_dir")
            and os.path.normcase(os.path.abspath(str(j.kwargs["output_dir"]))) == want
        }

    def find_live_job_for_recording(self, recording_id: str) -> Optional[Job]:
        """Return the (RUNNING or PENDING) JOB_LIVE job for a recording, if any."""
        for job in self._jobs.values():
            if (
                job.job_type == JOB_LIVE
                and job.live_recording_id == recording_id
                and job.status in (PENDING, RUNNING)
            ):
                return job
        return None

    def stop_live(self, job_id: str) -> None:
        """Signal a JOB_LIVE job's loop to end (normal termination, not a
        cancellation -- the job still completes as COMPLETED)."""
        job = self._jobs.get(job_id)
        if job is not None:
            job.live_stop_event.set()
    def get(self, job_id: str) -> Optional[Job]:
        return self._jobs.get(job_id)

    def list_all(self) -> list[Job]:
        # Newest first; ties (same created_at) break by insertion order.
        indexed = enumerate(self._jobs.values())
        return [
            job
            for _, job in sorted(indexed, key=lambda pair: (pair[1].created_at, pair[0]), reverse=True)
        ]

    def list_recent(self, limit: int = 20) -> list[Job]:
        return self.list_all()[:limit]

    def active_count(self) -> int:
        return sum(1 for j in self._jobs.values() if j.status in (PENDING, RUNNING))

    def stop_all_live(self) -> None:
        """Signal every active JOB_LIVE job to end.

        Call before ``job_queue.stop()``: cancelling the task awaiting
        ``asyncio.to_thread`` doesn't stop a thread that is already running, so
        an unsignalled live loop would block interpreter exit and keep its
        Whisper model loaded.
        """
        for job in self._jobs.values():
            if job.job_type == JOB_LIVE and job.status in (PENDING, RUNNING):
                job.live_stop_event.set()

    def cancel(self, job_id: str) -> bool:
        """Request cancellation of a pending or running job."""
        job = self._jobs.get(job_id)
        if job is None:
            return False
        if job.status == PENDING:
            job.status = FAILED
            job.error = "Cancelled"
            job.finished_at = datetime.now()
            _delete_temp_upload(job)
            _delete_enroll_source(job)
            _record_history(job)
            self._prune_finished_jobs()
            return True
        if job.status == RUNNING:
            job._cancel_event.set()
            return True
        return False

    def _prune_finished_jobs(self) -> None:
        """Keep at most _MAX_RETAINED_JOBS COMPLETED/FAILED jobs, dropping the oldest.

        PENDING/RUNNING jobs are never pruned.
        """
        terminal = [j for j in self._jobs.values() if j.status in (COMPLETED, FAILED)]
        if len(terminal) <= _MAX_RETAINED_JOBS:
            return
        terminal.sort(key=lambda j: j.created_at)
        excess = len(terminal) - _MAX_RETAINED_JOBS
        for job in terminal[:excess]:
            self._jobs.pop(job.id, None)
            self._on_complete_callbacks.pop(job.id, None)
            self._on_error_callbacks.pop(job.id, None)

    def _run_on_complete_callback(self, job: Job) -> None:
        cb = self._on_complete_callbacks.pop(job.id, None)
        if cb is not None:
            try:
                cb(job)
            except Exception:
                pass  # callback failure must not fail the job

    def _run_on_error_callback(self, job: Job) -> None:
        """Invoke and discard the job's ``on_error`` callback, if any.

        Also discards ``on_complete``, which can no longer fire. A callback
        failure never masks the job's own error.
        """
        self._on_complete_callbacks.pop(job.id, None)
        cb = self._on_error_callbacks.pop(job.id, None)
        if cb is not None:
            try:
                cb(job)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Background worker
    # ------------------------------------------------------------------

    async def _worker(self) -> None:
        while True:
            job_id = await self._queue.get()
            job = self._jobs.get(job_id)
            if job is None:
                self._queue.task_done()
                continue
            if job.status != PENDING:
                # Cancelled while queued; don't revive it.
                self._queue.task_done()
                continue
            if job.job_type == JOB_LIVE and job.live_stop_event.is_set():
                # The session ended while this job waited behind another. The
                # live loop would exit immediately and report an empty
                # COMPLETED run, so fail it explicitly instead.
                job.status = FAILED
                job.error = "Live transcript never started -- the job queue was busy for the whole session"
                job.finished_at = datetime.now()
                _record_history(job)
                self._prune_finished_jobs()
                self._queue.task_done()
                continue
            job.status = RUNNING
            job.started_at = datetime.now()
            await asyncio.to_thread(_record_history, job)
            try:
                await asyncio.to_thread(self._run_job, job)
            except asyncio.CancelledError:
                # Server shutdown (stop()). The job runs in a default-executor
                # thread, which the interpreter joins at exit, so the job is
                # interrupted, not done. Signal its cancel event first: an LLM
                # job in a cancel_scope then returns on its own instead of
                # blocking exit on an open stream.
                from wisper_transcribe.job_history import INTERRUPTED
                if job.finished_at is None:  # else its own result stands
                    job.status = FAILED
                    job.error = INTERRUPTED
                    job.finished_at = datetime.now()
                    _delete_temp_upload(job)
                job._cancel_event.set()
                # Kill the ML child so it doesn't keep the GPU busy until the
                # process exits.
                await asyncio.to_thread(self._ml_worker.stop)
                raise
            except Exception as exc:
                job.status = FAILED
                # Keep the runner's generic message; never use exception text.
                if not job.error:
                    _set_job_error(job, exc)
                job.finished_at = datetime.now()
            finally:
                # Runs exactly once per processed job, however it ended.
                if job.status in (PENDING, RUNNING):   # a runner that forgot its terminal state
                    job.status = COMPLETED if not job.error else FAILED
                if job.finished_at is None:
                    job.finished_at = datetime.now()
                await asyncio.to_thread(_record_history, job)
                self._prune_finished_jobs()
                self._queue.task_done()

    def _run_job(self, job: Job) -> None:
        """Dispatch to the appropriate worker based on job_type."""
        if job.job_type == JOB_CAMPAIGN_JOURNAL:
            run_journal_job(job)
        elif job.job_type in (JOB_CAMPAIGN_SUMMARY, JOB_CAMPAIGN_RECAP):
            run_digest_job(job)
        elif job.job_type == JOB_SPEAKER_RELABEL:
            run_relabel_job(job, self._ml_worker)
        elif job.job_type in (JOB_REFINE, JOB_SUMMARIZE):
            run_llm_job(job)
        elif job.job_type == JOB_ENROLL:
            run_enroll_job(job, self._ml_worker)
        elif job.job_type == JOB_LIVE:
            run_live_job(job)
        else:
            run_transcription_job(job, self._ml_worker,
                                  on_complete=self._run_on_complete_callback,
                                  on_error=self._run_on_error_callback)
