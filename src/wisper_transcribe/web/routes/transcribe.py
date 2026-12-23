"""Transcribe route — file upload and job management."""
from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Annotated, Optional

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response, StreamingResponse

from ..jobs import COMPLETED, FAILED, JOB_LIVE, resume_slice
from . import get_local_capture_manager, get_queue as _get_queue, templates
from wisper_transcribe.campaign_manager import _validate_campaign_slug as _validate_campaign_slug_cm, load_campaigns
from wisper_transcribe.config import get_output_root
from wisper_transcribe.path_utils import validate_path_component
from wisper_transcribe.web._responses import error_redirect, invalid_input_response
from wisper_transcribe.web.temp_uploads import temp_prefix

router = APIRouter(prefix="/transcribe")


def _validate_job_id(job_id: str) -> str | None:
    return validate_path_component(job_id, "_guard")



#: Model sizes exposed as radio options in transcribe.html. A curated subset
#: of config.MODEL_SIZES — the template does not surface every Whisper size.
_FORM_MODEL_CHOICES = ("small", "medium", "large-v3-turbo")


@router.get("", response_class=HTMLResponse)
async def transcribe_form(request: Request) -> HTMLResponse:
    """Render the upload / options form."""
    from wisper_transcribe.config import load_config

    campaigns = load_campaigns()
    config = load_config()
    # Preselect the configured model, or the form default if the template
    # doesn't offer it.
    selected_model = config.get("model", "large-v3-turbo")
    if selected_model not in _FORM_MODEL_CHOICES:
        selected_model = "large-v3-turbo"
    return templates.TemplateResponse(
        request,
        "transcribe.html",
        {"request": request, "campaigns": campaigns, "selected_model": selected_model},
    )


@router.post("", response_class=HTMLResponse)
async def start_transcribe(
    request: Request,
    file: Annotated[UploadFile, File()],
    model_size: Annotated[str, Form()] = "large-v3-turbo",
    language: Annotated[Optional[str], Form()] = None,
    device: Annotated[str, Form()] = "auto",
    num_speakers: Annotated[Optional[str], Form()] = None,
    min_speakers: Annotated[Optional[str], Form()] = None,
    max_speakers: Annotated[Optional[str], Form()] = None,
    no_diarize: Annotated[bool, Form()] = False,
    compute_type: Annotated[str, Form()] = "auto",
    vad: Annotated[Optional[str], Form()] = None,
    include_timestamps: Annotated[Optional[bool], Form()] = None,
    initial_prompt: Annotated[Optional[str], Form()] = None,
    post_refine: Annotated[Optional[str], Form()] = None,
    post_summarize: Annotated[Optional[str], Form()] = None,
    campaign: Annotated[Optional[str], Form()] = None,
    vocab_file: Annotated[Optional[UploadFile], File()] = None,
    clash: Annotated[Optional[str], Form()] = None,
) -> RedirectResponse:
    """Accept an uploaded audio file, save it to a temp location, enqueue job.

    A transcript, or an audio file, with the same name in the target folder is
    never replaced silently: without ``clash=overwrite`` the upload is refused
    (``?error=name_exists``). ``clash=keep_both`` writes ``<name> (2)``. The
    page checks the name when a file is picked (``/transcribe/name-check``) and
    offers Overwrite, Keep both, or Cancel before anything is uploaded.
    """
    # Validate enums before any file I/O so a bad value never orphans a temp
    # upload. Never echo the value back.
    from wisper_transcribe.config import COMPUTE_TYPES, DEVICES, MODEL_SIZES
    if model_size not in MODEL_SIZES or device not in DEVICES or compute_type not in COMPUTE_TYPES:
        return error_redirect("/transcribe", "invalid_option")

    # Validate campaign slug if provided — use server-side object for redirect URL.
    safe_campaign: Optional[str] = None
    if campaign and campaign.strip():
        safe_campaign = _validate_campaign_slug_cm(campaign.strip())
        if safe_campaign is None:
            return error_redirect("/transcribe", "invalid_campaign")

    resolved = _resolve_campaign(safe_campaign)
    campaign_id = resolved[0] if resolved is not None else None

    # Resolve the target folder before saving the upload, so an unknown
    # campaign, a taken folder, or an absent output root refuses without
    # leaving a temp file. The path is resolved internally, never from the form.
    if campaign_id is not None:
        from wisper_transcribe import campaign_folders, campaign_paths
        try:
            out_path = campaign_folders.ensure_folder(campaign_id)
        except campaign_paths.FolderPendingError:
            return error_redirect("/transcribe", "rename_pending")
        except campaign_paths.FolderMissingError:
            return error_redirect("/transcribe", "folder_missing")
        except campaign_paths.FolderTakenError:
            return error_redirect("/transcribe", "folder_taken")
        except campaign_paths.RootUnavailableError:
            return error_redirect("/transcribe", "campaign_root_unavailable")
        except FileNotFoundError:
            return error_redirect("/transcribe", "output_unavailable")
    else:
        out_path = get_output_root()
        if not out_path.is_dir():
            return error_redirect("/transcribe", "output_unavailable")

    # Use the original filename stem as a hint so the output .md has a
    # meaningful name instead of a temp-file UUID.
    original_stem = _upload_stem(file.filename)
    found_clash = _name_clashes(file.filename, safe_campaign)
    queued = _get_queue(request).queued_stems(out_path)

    replace_existing = False
    if clash == "keep_both":
        from wisper_transcribe.transcript_store import next_free_stem

        original_stem = next_free_stem(out_path, original_stem, campaign_id, also_taken=queued)
    elif clash == "overwrite" and found_clash["overwrite_allowed"]:
        loc = found_clash["loc"]
        if loc is not None:
            # Reuse the existing session's row: write where its .md is, under
            # its current name, so no second .md appears.
            out_path = loc.dir
            original_stem = loc.stem
        replace_existing = True
    elif found_clash["clashes"] or _queued_clash(original_stem, queued, out_path):
        return error_redirect("/transcribe", "name_exists")

    # Save uploaded file to a persistent temp location (job must outlive request)
    suffix = Path(file.filename or "audio.mp3").suffix or ".mp3"
    tmp = tempfile.NamedTemporaryFile(
        delete=False, suffix=suffix, prefix=temp_prefix("upload")
    )
    try:
        # Stream to disk in 1 MiB chunks; uploads can be multi-GB.
        while chunk := await file.read(1 << 20):
            tmp.write(chunk)
    except OSError:
        tmp.close()
        Path(tmp.name).unlink(missing_ok=True)
        return error_redirect("/transcribe", "upload_failed")
    except BaseException:
        # Stopped partway: don't leave a partial multi-GB file in the temp
        # dir until the next restart's sweep.
        tmp.close()
        Path(tmp.name).unlink(missing_ok=True)
        raise
    finally:
        tmp.close()

    # Parse optional vocab file into hotwords list (same logic as CLI --vocab-file)
    hotwords: Optional[list[str]] = None
    if vocab_file and vocab_file.filename:
        raw = await vocab_file.read()
        lines = raw.decode("utf-8", errors="replace").splitlines()
        parsed = [ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("#")]
        if parsed:
            hotwords = parsed

    # Parse optional integer fields
    def _int_or_none(val: Optional[str]) -> Optional[int]:
        try:
            return int(val) if val else None
        except ValueError:
            return None

    vad_filter: Optional[bool] = None
    if vad == "on":
        vad_filter = True
    elif vad == "off":
        vad_filter = False

    queue = _get_queue(request)
    try:
        job = queue.submit(
            input_path=tmp.name,
            original_stem=original_stem,
            source_name=os.path.basename(file.filename or "") or (original_stem + suffix),
            model_size=model_size,
            # Pass "auto" through: process_file treats None as "use config".
            language=language,
            device=device,
            num_speakers=_int_or_none(num_speakers),
            min_speakers=_int_or_none(min_speakers),
            max_speakers=_int_or_none(max_speakers),
            no_diarize=no_diarize,
            compute_type=compute_type,
            vad_filter=vad_filter,
            include_timestamps=include_timestamps,
            initial_prompt=initial_prompt or None,
            output_dir=out_path,
            enroll_speakers=False,  # Web enrollment is post-job wizard
            post_refine=bool(post_refine),
            post_summarize=bool(post_summarize),
            campaign=safe_campaign,
            hotwords=hotwords,
            overwrite=replace_existing,
        )
    except Exception:
        # The job's history row couldn't be written, so it wasn't queued; the
        # temp upload is already deleted. A move must not miss this job.
        return error_redirect("/transcribe", "submit_failed")

    return RedirectResponse(url=f"/transcribe/jobs/{job.id}", status_code=303)


def _upload_stem(filename: Optional[str]) -> str:
    """The transcript name an upload called ``filename`` gets.

    Splits on both separators: on POSIX a browser-supplied name can carry
    ``\\``, which would otherwise end up inside the stem. The name is NFC,
    trimmed, loses a leading dot, gets ``_`` appended when Windows treats it
    as a device name, and is cut to the new-name limit.
    """
    from wisper_transcribe.atomic_files import nfc
    from wisper_transcribe.campaign_paths import is_reserved

    last = re.split(r"[\\/]", filename or "upload")[-1]
    name = nfc(Path(last).stem or "upload").strip().lstrip(".")
    if is_reserved(name):
        name += "_"
    return name[:100].rstrip(". ") or "upload"


def _resolve_campaign(campaign_slug: Optional[str]) -> Optional[tuple[int, dict]]:
    """The ``(id, Campaign)`` for a slug, or None for the root.

    An unknown slug maps to the root, matching a recording whose campaign slug
    has no row.
    """
    slug = (campaign_slug or "").strip()
    if not slug:
        return None
    campaign = load_campaigns().get(slug)
    return None if campaign is None else (campaign.id, campaign)



def _queued_clash(stem: str, queued: set[str], directory: Path) -> bool:
    """Whether a queued job will write ``stem`` in ``directory`` (casefolded
    where that filesystem ignores case, as ``next_free_stem`` does)."""
    from wisper_transcribe import file_registry
    from wisper_transcribe.atomic_files import nfc

    fold = file_registry._fold(directory)
    key = file_registry._key(nfc(stem), fold)
    return any(file_registry._key(nfc(q), fold) == key for q in queued)

def _name_clashes(filename: Optional[str], campaign_slug: Optional[str] = None) -> dict:
    """What an upload named ``filename`` would collide with in its target folder.

    ``clashes`` holds ``"md"`` (a session of that name is in the campaign, or
    its ``.md`` is in the target folder), ``"flac"`` (``<stem>.flac`` exists and
    isn't that session's own audio), ``"missing"`` (a session of that name is
    registered but its file is gone), ``"reserved"`` (the name equals the
    campaign's journal name) and ``"folder_taken"`` (the campaign's folder
    exists but isn't wisper's). ``overwrite_allowed`` is false when only Keep
    both or Cancel make sense. ``md`` and ``flac`` are the clashing paths, for
    their modified times.
    """
    from wisper_transcribe import db
    from wisper_transcribe.campaign_paths import _fold, holds_only_wisper, journal_name
    from wisper_transcribe.config import get_output_root
    from wisper_transcribe.transcript_moves import _same_file
    from wisper_transcribe.transcript_locations import (
        expected_dir,
        find_by_stem,
        locate_path,
        safe_path,
    )

    stem = _upload_stem(filename)
    root = get_output_root()
    resolved = _resolve_campaign(campaign_slug)
    campaign_id = resolved[0] if resolved is not None else None
    expected = expected_dir(campaign_id)
    result: dict = {"clashes": [], "stem": stem, "md": None, "flac": None, "loc": None,
                    "overwrite_allowed": True}

    if campaign_id is not None:
        with db.connection() as conn:
            row = conn.execute(
                "SELECT folder, folder_claimed FROM campaigns WHERE id = ?", (campaign_id,)
            ).fetchone()
        claimed = bool(row["folder_claimed"]) if row is not None else False
        # Documents are named after campaigns.folder, which for a campaign
        # root is not the directory's name.
        folder = row["folder"] if row is not None else expected.name
        if (not claimed and expected.is_dir()
                and not holds_only_wisper(expected, folder)):
            result["clashes"].append("folder_taken")
            result["overwrite_allowed"] = False
            return result
        if _fold(Path(journal_name(folder)).stem) == _fold(stem):
            result["clashes"].append("reserved")
            result["overwrite_allowed"] = False
            return result

    md = safe_path(stem, ".md", expected)
    flac = safe_path(stem, ".flac", expected)
    found = find_by_stem(stem, campaign_id=campaign_id, output_dir=root)
    loc = next((l for l in found if not l.missing), found[0] if found else None)
    if loc is not None and not loc.missing:
        result["clashes"].append("md")
        result["md"] = loc.md
        result["loc"] = loc
    elif md is not None and md.is_file():
        result["clashes"].append("md")
        result["md"] = md
        result["loc"] = locate_path(md, output_dir=root)
    elif loc is not None and loc.missing:
        result["clashes"].append("missing")
        result["loc"] = loc

    if flac is not None and flac.is_file():
        own = result["loc"].companions.get(("audio", "")) if result["loc"] is not None else None
        if own is None or not _same_file(own, flac):
            result["clashes"].append("flac")
            result["flac"] = flac
    if "md" in result["clashes"] and result["loc"] is None:
        result["overwrite_allowed"] = False
    if "flac" in result["clashes"] and "md" not in result["clashes"]:
        result["overwrite_allowed"] = False
    return result


@router.get("/name-check")
async def name_check(filename: str = "", campaign: str = "") -> Response:
    """Whether uploading ``filename`` would replace something.

    Returns ``{"exists", "campaign", "modified", "missing", "clashes",
    "overwrite_allowed"}``: ``clashes`` lists the codes (see
    :func:`_name_clashes`), ``exists`` is true when it isn't empty,
    ``overwrite_allowed`` says whether Overwrite is offered, and ``modified``
    is the clashing file's last-modified time (the ``.md``'s when both clash).
    The filename is never echoed back.
    """
    found = _name_clashes(filename, campaign)
    clashes = found["clashes"]
    campaign_name = None
    if "md" in clashes or "missing" in clashes:
        from wisper_transcribe.transcript_locations import get_campaign_for_transcript
        loc = found["loc"]
        slug = get_campaign_for_transcript(loc.id) if loc is not None else None
        named = load_campaigns().get(slug) if slug else None
        if named is None and campaign.strip():
            named = load_campaigns().get(campaign.strip())
        campaign_name = named.display_name if named else None
    clashing = found["md"] or found["flac"]
    modified = None
    if clashing is not None:
        try:
            modified = datetime.fromtimestamp(clashing.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        except OSError:
            modified = None
    return Response(
        content=json.dumps({
            "exists": bool(clashes),
            "campaign": campaign_name,
            "modified": modified,
            "missing": "missing" in clashes,
            "clashes": clashes,
            "overwrite_allowed": found["overwrite_allowed"],
        }),
        media_type="application/json",
    )


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(request: Request, job_id: str) -> Response:
    """Cancel a pending or running job."""
    safe_id = _validate_job_id(job_id)
    if safe_id is None:
        return invalid_input_response("Invalid job ID")

    queue = _get_queue(request)
    job = queue.get(safe_id)
    if job is not None and job.job_type == JOB_LIVE:
        # JOB_LIVE ignores _cancel_event; stop it the same way the Record
        # page does (clear the live sink, then stop_live). The recording
        # itself keeps running.
        from wisper_transcribe.web.routes.record import _stop_live_transcription

        lcm = get_local_capture_manager(request)
        if lcm is not None:
            _stop_live_transcription(request, lcm, job.live_recording_id or "")
        if job.status == "pending":
            # Never started: end it now as Cancelled, not later as "the queue
            # was busy for the whole session".
            queue.cancel(safe_id)
    else:
        queue.cancel(safe_id)
    # Use server-generated job.id (UUID) instead of safe_id so CodeQL's
    # py/url-redirection taint tracker sees no user-controlled data in the URL.
    job = queue.get(safe_id)
    if job is None:
        return RedirectResponse(url="/transcribe", status_code=303)
    return RedirectResponse(url=f"/transcribe/jobs/{job.id}", status_code=303)


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
async def job_detail(request: Request, job_id: str) -> HTMLResponse:
    """Job status page with SSE log streaming."""
    queue = _get_queue(request)
    job = queue.get(job_id)
    if job is None:
        # Not in memory (restart, or pruned past the 50-job cap): show what
        # job history kept. The id is only a lookup key, never echoed.
        from wisper_transcribe import job_history

        safe_id = _validate_job_id(job_id)
        record = job_history.get_job(safe_id) if safe_id else None
        if record is None:
            return HTMLResponse(content="Job not found", status_code=404)
        return templates.TemplateResponse(
            request, "job_history_detail.html", {"request": request, "record": record},
        )
    return templates.TemplateResponse(
        request,
        "job_detail.html",
        {"request": request, "job": _with_transcript_id(job)},
    )


def _with_transcript_id(job):
    """A job whose transcript row id isn't set yet (in memory): resolve it from
    ``output_path`` so the page's completion links use it. Never mutates the job
    for jobs without an output."""
    if job.transcript_id is None and job.output_path:
        from wisper_transcribe import transcript_locations

        loc = transcript_locations.locate_path(Path(job.output_path))
        if loc is not None:
            job.transcript_id = loc.id
    return job


@router.get("/jobs/{job_id}/stream")
async def job_stream(request: Request, job_id: str, after: int = 0) -> StreamingResponse:
    """Server-Sent Events stream: streams log lines and final status.

    ``after`` is how many log lines the page already rendered (absolute, so
    counting dropped ones); the stream starts there instead of repeating them.
    """
    queue = _get_queue(request)

    async def event_generator():
        last_line_idx = max(0, after)
        last_progress = None
        while True:
            if await request.is_disconnected():
                break
            job = queue.get(job_id)
            if job is None:
                yield "event: error\ndata: Job not found\n\n"
                return

            # Send new log lines; resume_slice maps the absolute index onto
            # the capped list.
            new_lines, last_line_idx = resume_slice(job.log_lines, job.log_lines_dropped, last_line_idx)
            for line in new_lines:
                data = json.dumps({"type": "log", "message": line})
                yield f"data: {data}\n\n"

            # Send overall progress update
            if job.progress and job.progress != last_progress:
                data = json.dumps({"type": "progress", "message": job.progress})
                yield f"data: {data}\n\n"
                last_progress = job.progress

            # Send status update
            data = json.dumps({"type": "status", "status": job.status})
            yield f"data: {data}\n\n"

            if job.status in (COMPLETED, FAILED):
                transcript_id = job.transcript_id
                if transcript_id is None and job.output_path:
                    from wisper_transcribe import transcript_locations

                    loc = transcript_locations.locate_path(Path(job.output_path))
                    transcript_id = loc.id if loc is not None else None
                final = json.dumps({
                    "type": "done",
                    "status": job.status,
                    "output_path": job.output_path,
                    "summary_path": job.summary_path,
                    "transcript_id": transcript_id,
                    "job_type": job.job_type,
                    # For campaign-journal jobs there is no transcript — the
                    # completion action links to the campaign journal instead.
                    "journal_slug": job.kwargs.get("slug"),
                    "error": job.error,
                })
                yield f"data: {final}\n\n"
                return

            await asyncio.sleep(1.0)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


def _follow_transcript(job) -> None:
    """Point a finished job at its transcript, which a move or rename since the
    job ended put somewhere else. Found by id: another session can have taken
    the old path."""
    from wisper_transcribe import db, transcript_locations

    if job is None or job.status != COMPLETED or not job.output_path:
        return
    transcript_id = job.transcript_id
    if transcript_id is None:
        with db.connection() as conn:
            row = conn.execute("SELECT transcript_id FROM jobs WHERE id = ?", (job.id,)).fetchone()
        transcript_id = row["transcript_id"] if row else None
    loc = transcript_locations.locate(transcript_id) if transcript_id is not None else None
    if loc is not None and loc.md.exists():
        job.output_path = str(loc.md)


@router.get("/jobs/{job_id}/enroll", response_class=HTMLResponse)
async def enroll_form(request: Request, job_id: str) -> Response:
    """Speaker enrollment wizard for a completed job."""
    safe_id = _validate_job_id(job_id)
    if safe_id is None:
        return invalid_input_response("Invalid job ID")

    queue = _get_queue(request)
    job = queue.get(safe_id)
    if job is None:
        return HTMLResponse(content="Job not found", status_code=404)
    if job.status != COMPLETED:
        return RedirectResponse(url=f"/transcribe/jobs/{job.id}", status_code=303)
    _follow_transcript(job)

    from wisper_transcribe.speaker_manager import load_profiles
    from wisper_transcribe.web.enroll_shared import (
        _load_diar_sidecar,
        enrollable_labels,
        resolve_current_names,
        template_current_names,
    )

    # Prefer the job's raw diarization labels (unchanged by renames); fall
    # back to frontmatter when diarization was skipped.
    speakers_in_transcript: list[str] = []
    current_names: dict[str, str] = {}
    if job.diarization_segments:
        seen_order: dict[str, float] = {}
        for seg in job.diarization_segments:
            if seg.speaker not in seen_order:
                seen_order[seg.speaker] = seg.start
        speakers_in_transcript = sorted(seen_order.keys(), key=lambda s: seen_order[s])
        # Current display name per raw label (sidecar speaker_map when
        # present), filtered so untouched inputs start empty.
        if job.output_path:
            out_path = Path(job.output_path)
            diar = _load_diar_sidecar(out_path)
            current_names = template_current_names(
                resolve_current_names(out_path, diar, job.diarization_segments)
            )
    elif job.output_path:
        try:
            import yaml
            content = Path(job.output_path).read_text(encoding="utf-8")
            parts = content.split("---")
            if len(parts) >= 3:
                fm = yaml.safe_load(parts[1])
                speakers_in_transcript = [
                    s.get("name", "") for s in (fm.get("speakers") or [])
                ]
        except Exception:
            pass

    profiles = load_profiles()

    # Warn before submit when some speakers can't be enrolled: they have no
    # saved embedding and the source audio is gone.
    wizard_diar = _load_diar_sidecar(Path(job.output_path)) if job.output_path else None
    audio_missing = bool(enrollable_labels(wizard_diar, speakers_in_transcript)[1])

    # Load persisted transcript text snippets for each speaker (written as
    # <stem>_excerpt_<speaker>.txt alongside the clip files).
    import re as _re
    speaker_excerpt_texts: dict[str, str] = {}
    if job.output_path:
        from wisper_transcribe.web.enroll_shared import clip_dir
        out_dir = clip_dir(Path(job.output_path))
        stem = Path(job.output_path).stem
        for speaker_name in speakers_in_transcript:
            safe_label = _re.sub(r"[^\w\-]", "_", speaker_name)
            txt_path = out_dir / f"{stem}_excerpt_{safe_label}.txt"
            if txt_path.exists():
                try:
                    speaker_excerpt_texts[speaker_name] = txt_path.read_text(encoding="utf-8").strip()
                except Exception:
                    pass

    return templates.TemplateResponse(
        request,
        "speaker_enroll.html",
        {
            "request": request,
            "job": job,
            "form_action": f"/transcribe/jobs/{job.id}/enroll",
            "back_url": f"/transcribe/jobs/{job.id}",
            "excerpt_base_url": f"/transcribe/jobs/{job.id}/excerpt",
            "display_name": job.name,
            "detected_speakers": speakers_in_transcript,
            "existing_profiles": profiles,
            "speaker_excerpts": job.speaker_excerpts,
            "speaker_excerpt_texts": speaker_excerpt_texts,
            "current_names": current_names,
            "audio_missing": audio_missing,
        },
    )


@router.get("/jobs/{job_id}/excerpt/{speaker_name}")
async def speaker_excerpt(request: Request, job_id: str, speaker_name: str) -> Response:
    """Serve a short audio clip for a detected speaker (used in enrollment wizard)."""
    if not speaker_name or "\x00" in speaker_name:
        return invalid_input_response("Invalid speaker name")
        
    safe_name = os.path.basename(speaker_name)
    if safe_name != speaker_name or safe_name in {".", ".."}:
        return invalid_input_response("Invalid speaker name")
    queue = _get_queue(request)
    job = queue.get(job_id)

    clip_path: Optional[str] = None
    if job is not None:
        clip_path = job.speaker_excerpts.get(speaker_name)

    # The in-memory clip path may be missing or stale. Fall back to disk, but
    # only within this job's own transcript stem: every transcript has a
    # SPEAKER_00, so a wider glob could serve another transcript's voice. If
    # the job is gone there is no stem to scope to, so 404; the
    # transcript-centric excerpt route serves clips after a restart.
    if job is not None and job.output_path and (not clip_path or not Path(clip_path).exists()):
        _follow_transcript(job)
        # Shared lookup + CodeQL guard (also used by the transcript wizard).
        from wisper_transcribe.web.enroll_shared import clip_dir, find_excerpt_clip

        found = find_excerpt_clip(
            clip_dir(Path(job.output_path)), Path(job.output_path).stem, [speaker_name]
        )
        if found is not None:
            clip_path = str(found)

    if not clip_path or not Path(clip_path).exists():
        return HTMLResponse(content="Excerpt not available", status_code=404)
    return FileResponse(path=clip_path, media_type="audio/mpeg")


@router.post("/jobs/{job_id}/enroll", response_class=HTMLResponse)
async def enroll_submit(request: Request, job_id: str) -> Response:
    """Apply speaker name assignments and regenerate the transcript."""
    safe_id = _validate_job_id(job_id)
    if safe_id is None:
        return invalid_input_response("Invalid job ID")

    queue = _get_queue(request)
    job = queue.get(safe_id)
    if job is None:
        return HTMLResponse(content="Job not found", status_code=404)
    if job.status != COMPLETED or not job.output_path:
        return RedirectResponse(url=f"/transcribe/jobs/{job.id}", status_code=303)
    _follow_transcript(job)

    form_data = await request.form()
    # Form fields: speaker_<label> = display_name
    renames: dict[str, str] = {}
    for key, value in form_data.items():
        if key.startswith("speaker_") and str(value).strip():
            old_name = key[len("speaker_"):]
            renames[old_name] = str(value).strip()

    transcript_name = Path(job.output_path).stem
    # A completed job's transcript is registered, so its row id resolves the
    # redirect. Without one, the job page still shows the result.
    from wisper_transcribe import transcript_locations

    loc = transcript_locations.locate_path(Path(job.output_path))
    if loc is None:
        return RedirectResponse(url=f"/transcribe/jobs/{job.id}", status_code=303)
    url = f"/transcripts/{loc.id}"

    if renames:
        # Rename now; embedding extraction runs as a JOB_ENROLL job.
        from wisper_transcribe.web.enroll_shared import apply_renames

        md_path = Path(job.output_path)
        rename_result = apply_renames(md_path, job.diarization_segments, renames)

        if rename_result.groups:
            from wisper_transcribe.web.enroll_shared import (
                _load_diar_sidecar,
                enrollable_labels,
            )

            diar = _load_diar_sidecar(md_path)
            submitted = [lb for labels in rename_result.groups.values() for lb in labels]
            enrollable, skipped = enrollable_labels(diar, submitted)
            notice = "?notice=enroll_audio_missing" if skipped else ""
            url += notice
            if any(all(lb in enrollable for lb in labels)
                   for labels in rename_result.groups.values()):
                device = job.kwargs.get("device", "cpu")
                if device == "auto":
                    from wisper_transcribe.config import get_device
                    device = get_device()

                enroll_job = queue.submit_enroll(
                    md_path=str(md_path),
                    transcript_name=transcript_name,
                    groups=rename_result.groups,
                    device=device,
                )
                return RedirectResponse(url=f"/transcribe/jobs/{enroll_job.id}{notice}", status_code=303)

    return RedirectResponse(url=url, status_code=303)
