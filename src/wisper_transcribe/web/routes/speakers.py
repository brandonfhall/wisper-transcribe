"""Speakers route — manage enrolled speaker profiles."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Optional

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from . import get_queue as _get_queue, templates
from wisper_transcribe.path_utils import validate_path_component
from wisper_transcribe.speaker_manager import (
    load_profiles, profile_activity, profile_key_for, remove_profile, stale_profile_keys,
)
from wisper_transcribe.web._responses import error_redirect, invalid_input_response
from wisper_transcribe.web.temp_uploads import temp_prefix

router = APIRouter(prefix="/speakers")


def _clip_path(key: str) -> "Path":
    from wisper_transcribe.speaker_manager import reference_clip_path
    return reference_clip_path(key)


def _stored_key(key: str) -> Optional[str]:
    """The profile key equal to ``key``, as stored; None when there is none.
    Keys from older versions can hold quotes, dots, or slashes."""
    return next((k for k in load_profiles() if k == key), None)


def _waveform_bars(key: str, count: int = 64) -> list[int]:
    """Deterministic pseudo-random bar heights for a speaker's waveform decoration.

    Uses the profile key as a seed so each speaker gets a unique but stable shape.
    Heights are in percent (15–85) and follow a smooth envelope so adjacent bars
    don't jump wildly.
    """
    import hashlib
    seed = int(hashlib.md5(key.encode()).hexdigest()[:8], 16)
    bars: list[int] = []
    val = 50  # start mid-height
    for _ in range(count):
        seed = (seed * 1664525 + 1013904223) & 0xFFFFFFFF
        # Small random step ±15 so the shape flows rather than scatters
        step = ((seed >> 8) % 31) - 15
        val = max(15, min(85, val + step))
        bars.append(val)
    return bars


@router.get("", response_class=HTMLResponse)
async def speakers_list(request: Request) -> HTMLResponse:
    profiles = load_profiles()
    has_clip = {key: _clip_path(key).exists() for key in profiles}
    waveforms = {key: _waveform_bars(key) for key in profiles}
    return templates.TemplateResponse(
        request,
        "speakers.html",
        {"request": request, "profiles": profiles, "has_clip": has_clip,
         "waveforms": waveforms, "stale": set(stale_profile_keys(profiles)),
         "activity": profile_activity()},
    )


@router.get("/{key:path}/clip")
async def speaker_clip(request: Request, key: str) -> Response:
    """Serve the reference audio clip for a speaker profile."""
    safe_key = validate_path_component(key, "_speakers_key_guard")
    if safe_key is None:
        stored = _stored_key(key)
        if stored is None:
            return invalid_input_response("Invalid key")
        clip = _clip_path(stored)
        if not clip.is_file():
            return HTMLResponse(content="No clip available", status_code=404)
        return FileResponse(path=str(clip), media_type="audio/mpeg")

    from wisper_transcribe.speaker_manager import get_reference_clips_dir
    embeddings_dir = get_reference_clips_dir().resolve()
    base_dir = os.path.abspath(str(embeddings_dir))
    if not base_dir.endswith(os.sep):
        base_dir += os.sep
    target_path = os.path.abspath(os.path.join(str(embeddings_dir), f"{safe_key}.mp3"))
    if not target_path.startswith(base_dir):
        return invalid_input_response("Invalid key")
    clean_clip = Path(target_path)

    if not clean_clip.exists() or not clean_clip.is_file():
        return HTMLResponse(content="No clip available", status_code=404)
    return FileResponse(path=str(clean_clip), media_type="audio/mpeg")


@router.get("/enroll", response_class=HTMLResponse)
async def enroll_form(request: Request) -> HTMLResponse:
    """Standalone speaker enrollment form (not tied to a transcription job)."""
    return templates.TemplateResponse(
        request,
        "speaker_enroll_standalone.html",
        {"request": request},
    )


@router.post("/enroll", response_class=HTMLResponse)
async def enroll_submit(
    request: Request,
    name: Annotated[str, Form()],
    role: Annotated[str, Form()] = "",
    notes: Annotated[str, Form()] = "",
    audio: Annotated[UploadFile, File()] = None,
    segment: Annotated[Optional[str], Form()] = None,
    update: Annotated[bool, Form()] = False,
) -> RedirectResponse:
    """Enroll or update a speaker from an uploaded clip.

    Validates and saves the upload, then enqueues a standalone JOB_ENROLL job
    (which owns the temp file) and redirects to its job page.
    """
    import tempfile

    if not name or "\x00" in name:
        return error_redirect("/speakers/enroll", "invalid_name")
    profiles = load_profiles()
    profile_key = profile_key_for(name, profiles)
    if profile_key in profiles:
        safe_name = name  # Re-enroll: the stored key, whatever it holds.
    else:
        safe_name = os.path.basename(name)
        if safe_name != name or safe_name in {".", ".."}:
            return error_redirect("/speakers/enroll", "invalid_name")
        profile_key = validate_path_component(
            safe_name.lower().replace(" ", "_"), "_speakers_enroll_guard")
    if profile_key is None:
        return error_redirect("/speakers/enroll", "invalid_name")

    if audio is None:
        return error_redirect("/speakers/enroll", "no_audio")

    suffix = Path(audio.filename or "audio.mp3").suffix or ".mp3"
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix, prefix=temp_prefix("enroll"))
    tmp_path = Path(tmp.name)
    try:
        # Stream to disk in 1 MiB chunks; uploads can be large.
        while chunk := await audio.read(1 << 20):
            tmp.write(chunk)
    except OSError:
        tmp.close()
        tmp_path.unlink(missing_ok=True)
        return error_redirect("/speakers/enroll", "upload_failed")
    except BaseException:
        # Stopped partway: don't leave a partial file behind.
        tmp.close()
        tmp_path.unlink(missing_ok=True)
        raise
    finally:
        tmp.close()

    try:
        queue = _get_queue(request)
        job = queue.submit_standalone_enroll(
            str(tmp_path),
            profile_key=profile_key,
            display_name=safe_name,
            role=role,
            notes=notes,
            update=update,
        )
    except Exception:
        # Submission failed before the job took ownership of the file.
        tmp_path.unlink(missing_ok=True)
        return error_redirect("/speakers/enroll", "enroll_failed")

    # job.id is server-generated (uuid4) — no user-controlled data in the URL.
    return RedirectResponse(url=f"/transcribe/jobs/{job.id}", status_code=303)


@router.post("/{name:path}/remove", response_class=HTMLResponse)
async def remove_speaker(request: Request, name: str) -> RedirectResponse:
    # remove_profile() confines the clip path to the clips folder, so a key
    # like "joe_(dm)" works without the [\w-] guard the other routes use.
    try:
        remove_profile(name)
    except KeyError:
        pass  # already gone
    return RedirectResponse(url="/speakers", status_code=303)


@router.post("/{name:path}/rename", response_class=HTMLResponse)
async def rename_speaker(request: Request, name: str) -> RedirectResponse:
    """Rename an enrolled speaker via ``speaker_manager.rename_profile``.

    Same semantics as the CLI: rekeys the profile, moves its files, and
    updates campaign rosters. Failures redirect with a generic error code; the
    submitted name is never reflected.
    """
    form = await request.form()
    new_display = str(form.get("new_name", "")).strip()
    if not new_display:
        return RedirectResponse(url="/speakers", status_code=303)

    safe_key = validate_path_component(name, "_speakers_rename_guard") or _stored_key(name)
    if safe_key is None:
        return error_redirect("/speakers", "rename_failed")

    from wisper_transcribe.speaker_manager import rename_profile

    try:
        rename_profile(safe_key, new_display)
    except (KeyError, ValueError):
        return error_redirect("/speakers", "rename_failed")
    return RedirectResponse(url="/speakers", status_code=303)
