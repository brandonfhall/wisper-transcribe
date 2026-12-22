"""Runs LLM jobs: refine, summarize, campaign journal, combined summary, and recap."""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from wisper_transcribe import file_registry, progress
from wisper_transcribe.atomic_files import atomic_write_text
from wisper_transcribe.config import load_config
from wisper_transcribe.llm.cancel import cancel_scope
from wisper_transcribe.transcript_store import save_summary, save_transcript

from .model import (
    COMPLETED,
    FAILED,
    JOB_CAMPAIGN_SUMMARY,
    JOB_REFINE,
    JOB_SUMMARIZE,
    NOTHING_FOLDED_ERROR,
    Job,
    _set_job_error,
)
from .reporter import _JobReporter

log = logging.getLogger(__name__)


def run_journal_job(job: Job) -> None:
    """Fold session summaries into a campaign's rolling journal.

    Runs in a thread.
    """
    from wisper_transcribe.config import load_config
    from wisper_transcribe.journal import (
        rebuild_campaign, refold_campaign, unjournalled_sessions, update_journal,
    )
    from wisper_transcribe.llm import get_client
    from wisper_transcribe.llm.errors import LLMUnavailableError
    from wisper_transcribe.speaker_manager import load_profiles

    slug = job.kwargs["slug"]
    session_stem = job.kwargs.get("session_stem")
    fold_all = bool(job.kwargs.get("fold_all", False))
    rebuild = bool(job.kwargs.get("rebuild", False))
    resummarize = bool(job.kwargs.get("resummarize", False))

    try:
        with progress.reporting(_JobReporter(job)), cancel_scope(job._cancel_event):
            cfg = load_config()
            client = get_client(cfg.get("llm_provider", "ollama"), config=cfg)
            job.append_log(f"LLM: {client.provider} / {client.model}")
            profiles = load_profiles()

            if rebuild:
                rebuild_fn = rebuild_campaign if resummarize else refold_campaign
                result = rebuild_fn(slug, client, profiles, on_progress=job.append_log)
                job.append_log(f"Summarized: {len(result.resummarized)}")
                if result.skipped:
                    job.append_log(f"Skipped: {len(result.skipped)}")
                    for stem, reason in result.skipped:
                        job.append_log(f"  {stem}: {reason}")
                if result.journal is not None:
                    job.output_path = str(result.journal.path)
                    job.append_log(
                        f"Journal written: {result.journal.path.name} "
                        f"({len(result.journal.journaled_sessions)} session(s) folded)"
                    )
                elif result.skipped:
                    # Every session failed: the old journal is untouched.
                    job.append_log("Nothing was folded; the journal is unchanged.")
                    job.status = FAILED
                    job.error = NOTHING_FOLDED_ERROR
                    return
                job.status = COMPLETED
                return

            if session_stem:
                targets = [session_stem]
            else:
                targets = unjournalled_sessions(slug)
                if not targets:
                    job.append_log("Journal already up to date — nothing to fold.")
                elif not fold_all:
                    targets = targets[:1]

            result = None
            for stem in targets:
                job.append_log(f"Folding in: {stem} ...")
                result = update_journal(slug, client, profiles, session_stem=stem)

            if result is not None:
                job.output_path = str(result.path)
                job.append_log(
                    f"Journal written: {result.path.name} "
                    f"({len(result.journaled_sessions)} session(s) folded)"
                )
            job.status = COMPLETED
    except InterruptedError:
        job.status = FAILED
        job.error = job.error or "Cancelled"
    except Exception as exc:
        if isinstance(exc, LLMUnavailableError):
            job.append_log(f"LLM unavailable: {exc}")
        job.status = FAILED
        _set_job_error(job, exc)
        raise
    finally:
        job.finished_at = datetime.now()


def run_digest_job(job: Job) -> None:
    """Generate a campaign combined summary or a "Previously on…" recap.

    Runs in a thread. On an LLM failure the job reports a generic error and
    nothing is written.
    """
    from wisper_transcribe.campaign_digest import (
        generate_combined_summary, generate_recap,
    )
    from wisper_transcribe.llm import get_client
    from wisper_transcribe.llm.errors import LLMResponseError, LLMUnavailableError
    from wisper_transcribe.speaker_manager import load_profiles

    slug = job.kwargs["slug"]
    kind = "combined summary" if job.job_type == JOB_CAMPAIGN_SUMMARY else "recap"

    try:
        with progress.reporting(_JobReporter(job)), cancel_scope(job._cancel_event):
            cfg = load_config()
            client = get_client(cfg.get("llm_provider", "ollama"), config=cfg)
            job.append_log(f"LLM: {client.provider} / {client.model}")
            profiles = load_profiles()
            try:
                if job.job_type == JOB_CAMPAIGN_SUMMARY:
                    result = generate_combined_summary(slug, client, profiles)
                else:
                    result = generate_recap(slug, client, profiles,
                                            sessions=job.kwargs.get("sessions", 1))
            except (LLMUnavailableError, LLMResponseError) as exc:
                job.append_log(f"Generation failed: {exc}")
                job.status = FAILED
                raise
            if result is None:
                job.append_log(
                    f"No summarized session in this campaign yet — nothing to write.")
                job.status = COMPLETED
                return
            job.output_path = str(result.path)
            verb = "Replaced" if result.replaced else "Wrote"
            job.append_log(
                f"{verb} {result.path.name} ({len(result.sessions)} session(s) covered)")
            job.status = COMPLETED
    except InterruptedError:
        job.status = FAILED
        job.error = job.error or "Cancelled"
    except Exception:
        job.status = FAILED
        raise
    finally:
        job.finished_at = datetime.now()


def run_post_process(job: Job, transcript_path: Path) -> None:
    """Chain refine and/or summarize after a completed transcription job.

    Called from within run_transcription_job, still in the job thread.
    """
    try:
        with progress.reporting(_JobReporter(job)), cancel_scope(job._cancel_event):
            _do_llm_work(
                job=job,
                transcript_path=transcript_path,
                do_refine=job.post_refine,
                do_summarize=job.post_summarize,
                soft_fail=True,
            )
    except InterruptedError:
        # The transcript is already saved; Stop only ends the LLM step.
        job.append_log("Post-processing cancelled")
    except Exception as exc:
        # log_lines render in the UI too: keep this line generic.
        log.error("Post-processing for job %s failed", job.id, exc_info=exc)
        job.append_log("Post-processing failed — see server logs")


def run_llm_job(job: Job) -> None:
    """Run a standalone refine or summarize LLM job in a thread."""
    transcript_path = Path(job.llm_transcript_path or job.input_path)

    try:
        with progress.reporting(_JobReporter(job)), cancel_scope(job._cancel_event):
            _do_llm_work(
                job=job,
                transcript_path=transcript_path,
                do_refine=(job.job_type == JOB_REFINE),
                do_summarize=(job.job_type == JOB_SUMMARIZE),
            )
        job.status = COMPLETED
    except Exception as exc:
        job.status = FAILED
        _set_job_error(job, exc)
        raise
    finally:
        job.finished_at = datetime.now()


def _do_llm_work(
    job: Job,
    transcript_path: Path,
    do_refine: bool,
    do_summarize: bool,
    soft_fail: bool = False,
) -> None:
    """Core LLM logic shared by post-processing and standalone LLM jobs.

    A provider error (``LLMUnavailableError``, ``LLMResponseError``)
    propagates, so a standalone job fails. With ``soft_fail`` (chained
    after a transcription, whose transcript is already saved) it is
    logged and the step is skipped.
    """
    from wisper_transcribe.config import load_config
    from wisper_transcribe.llm import get_client
    from wisper_transcribe.llm.errors import LLMUnavailableError, LLMResponseError
    from wisper_transcribe.speaker_manager import load_profiles

    cfg = load_config()
    client = get_client(cfg.get("llm_provider", "ollama"), config=cfg)
    provider = getattr(client, "provider", "")
    model = getattr(client, "model", "")
    job.append_log(f"LLM: {provider} / {model}")

    profiles = load_profiles()
    md = transcript_path.read_text(encoding="utf-8")

    if do_refine:
        from wisper_transcribe.refine import refine_transcript
        from wisper_transcribe.vocabulary import refine_terms
        hotwords, character_names = refine_terms(transcript_path, profiles, cfg)
        job.append_log(f"Refining vocabulary in {transcript_path.name} ...")
        try:
            refined_md, edits, _unresolved = refine_transcript(
                md,
                client=client,
                hotwords=hotwords,
                character_names=character_names,
                profiles=profiles,
                tasks=["vocabulary"],
            )
        except (LLMUnavailableError, LLMResponseError) as exc:
            job.append_log(f"Refine failed: {exc}")
            if not soft_fail:
                raise
            refined_md, edits = md, []
        if edits and refined_md != md:
            from wisper_transcribe import transcript_locations
            from wisper_transcribe.transcript_store import backup_target
            backup = backup_target(transcript_path)
            atomic_write_text(backup, md)
            file_registry.add_if_owned(
                backup, kind="backup", owner=transcript_locations.owner_for_path(transcript_path))
            save_transcript(transcript_path, refined_md)
            job.append_log(
                f"Applied {len(edits)} edit(s). Backup: {backup.name}"
            )
            md = refined_md
        else:
            job.append_log("No vocabulary changes needed.")
        job.output_path = str(transcript_path)

    if do_summarize:
        from wisper_transcribe.summarize import (
            summarize_transcript,
            default_summary_path,
            render_markdown,
        )
        job.append_log(
            f"Generating campaign summary for {transcript_path.name} ..."
        )
        try:
            note = summarize_transcript(
                md,
                profiles,
                client,
                source_transcript=transcript_path.name,
            )
            out_path = default_summary_path(transcript_path)
            body = render_markdown(note, profiles=profiles)
            save_summary(out_path, body)
            job.append_log(f"Summary written: {out_path.name}")
            job.summary_path = str(out_path)
        except (LLMUnavailableError, LLMResponseError) as exc:
            job.append_log(f"Summarize failed: {exc}")
            if not soft_fail:
                raise
        job.output_path = str(transcript_path)
