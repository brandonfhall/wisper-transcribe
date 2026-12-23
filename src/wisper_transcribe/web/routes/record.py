"""Record routes: recording JSON API, Record page, recordings list/detail, transcribe hand-off.

Recording ids are path-guarded with the CodeQL four-step pattern. Endpoints
assume localhost or a trusted network (no auth).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
from datetime import datetime, UTC
from pathlib import Path
from typing import Annotated, Optional

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

from wisper_transcribe.campaign_manager import load_campaigns
from wisper_transcribe.vocabulary import hotwords_for
from wisper_transcribe.config import get_data_dir, load_config, save_config
from wisper_transcribe.models import Recording
from wisper_transcribe.recording_manager import (
    _validate_recording_id,
    append_marker,
    delete_recording,
    link_transcript,
    load_recording,
    load_recordings,
)
from wisper_transcribe.web._responses import (
    EarlyResponse,
    error_redirect,
    invalid_input_response,
)
from wisper_transcribe.web.discord_bot import DISCORD_ERRORS, SidecarError
from wisper_transcribe.web.jobs import resume_slice
from wisper_transcribe.web.local_capture import (
    ACTIVE_STATUSES,
    enumerate_devices,
)
from wisper_transcribe.web.routes import get_bot_manager, get_local_capture_manager, get_queue, templates

log = logging.getLogger(__name__)

router = APIRouter()


def _recording_to_dict(rec) -> dict:
    """Serialize a Recording for the JSON API.

    IDs, names, status, timestamps, and derived booleans only — never a
    filesystem path. ``has_audio``/``has_transcript`` tell callers whether
    ``transcribe`` can succeed.
    """
    return {
        "id": rec.id,
        "status": rec.status,
        "campaign_slug": rec.campaign_slug,
        "voice_channel_id": rec.voice_channel_id,
        "guild_id": rec.guild_id,
        "started_at": rec.started_at.isoformat() if rec.started_at else None,
        "ended_at": rec.ended_at.isoformat() if rec.ended_at else None,
        "discord_speakers": rec.discord_speakers,
        "segment_count": len(rec.segment_manifest),
        "unbound_speakers": list(rec.unbound_speakers),
        "job_id": rec.job_id,
        "notes": rec.notes,
        "has_audio": bool(rec.combined_path),
        "has_transcript": bool(rec.transcript_path),
        "source": rec.source,
        "name": rec.name,
        "markers": [{"elapsed_s": m.elapsed_s} for m in rec.markers],
    }


def _current_active_recording(request: Request):
    """Return the active Recording from either manager, or None.

    Checks ``.status in ACTIVE_STATUSES``: neither manager clears
    ``active_recording`` after a session ends.
    """
    for mgr in (get_bot_manager(request), get_local_capture_manager(request)):
        if mgr is None:
            continue
        rec = mgr.active_recording
        if rec is not None and rec.status in ACTIVE_STATUSES:
            return rec
    return None


def _other_session_active(request: Request, this_manager) -> bool:
    """True if a manager other than `this_manager` has an active session.

    Mutual exclusion: only one capture session (Discord or local) may run
    at a time across both managers.
    """
    for mgr in (get_bot_manager(request), get_local_capture_manager(request)):
        if mgr is None or mgr is this_manager:
            continue
        rec = mgr.active_recording
        if rec is not None and rec.status in ACTIVE_STATUSES:
            return True
    return False


# ---------------------------------------------------------------------------
# JSON API — bot control
# ---------------------------------------------------------------------------

@router.post("/api/record/start")
async def record_start(request: Request):
    """Start a recording session."""
    bm = get_bot_manager(request)
    if bm is None:
        return JSONResponse({"detail": "bot manager not available"}, status_code=503)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"detail": "invalid JSON body"}, status_code=400)

    voice_channel_id = body.get("voice_channel_id", "")
    if not voice_channel_id:
        return JSONResponse({"detail": "voice_channel_id is required"}, status_code=400)

    if _other_session_active(request, bm):
        return JSONResponse({"detail": "recording already in progress"}, status_code=409)

    try:
        recording = await bm.start_session(
            campaign_slug=body.get("campaign_slug"),
            voice_channel_id=str(voice_channel_id),
            guild_id=str(body.get("guild_id", "")),
        )
    except RuntimeError:
        return JSONResponse({"detail": "recording already in progress"}, status_code=409)
    except SidecarError as exc:
        return JSONResponse({"detail": DISCORD_ERRORS[exc.code]}, status_code=503)

    queue_busy = _start_discord_live_transcription(request, bm, recording, get_data_dir())
    payload = _recording_to_dict(recording)
    payload["live_transcript_delayed"] = queue_busy
    return JSONResponse(payload, status_code=201)


@router.post("/api/record/stop")
async def record_stop(request: Request):
    """Stop the active recording session."""
    bm = get_bot_manager(request)
    if bm is None:
        return JSONResponse({"detail": "bot manager not available"}, status_code=503)
    if bm.active_recording is None:
        return JSONResponse({"detail": "no active recording"}, status_code=400)

    recording = bm.active_recording
    await bm.stop_session()
    return JSONResponse(_recording_to_dict(recording))


@router.get("/api/record/status")
async def record_status(request: Request):
    """Active recording status for any source; backs the global banner.

    ``{"active": false}`` when idle, else ``_recording_to_dict()`` + ``"active": true``.
    """
    rec = _current_active_recording(request)
    if rec is None:
        return JSONResponse({"active": False})
    payload = _recording_to_dict(rec)
    payload["active"] = True
    return JSONResponse(payload)


# ---------------------------------------------------------------------------
# JSON API — local capture control
# ---------------------------------------------------------------------------

# What the Record page's "Who's on it" selects submit, one per input: detect
# voices, or "profile:<key>" to pin one person. Blank is the input's default
# ("You" for the mic, detect for system audio). The prefix keeps a profile
# whose key is "detect" distinct.
_DETECT = "detect"
_PROFILE_PREFIX = "profile:"


def _pinned_speaker(
    choice: str, profiles: dict, default: Optional[str]
) -> tuple[Optional[str], Optional[str]]:
    """Return ``(label, profile_key)`` for one input's choice.

    A None label means detect. A choice naming no enrolled profile gets
    ``default``.
    """
    if choice == _DETECT:
        return None, None
    if choice.startswith(_PROFILE_PREFIX):
        key = choice.removeprefix(_PROFILE_PREFIX)
        if key in profiles:
            return profiles[key].display_name, key
    return default, None


def _start_live_transcription(
    request: Request, lcm, recording, data_dir: Path,
    mic_speaker: str = "", system_speaker: str = "",
) -> bool:
    """Submit a JOB_LIVE job for a just-started local session and wire its sink.

    ``mic_speaker`` and ``system_speaker`` say who is on each input; see
    ``_pinned_speaker``.

    Best-effort: failures are logged and never fail the capture session.

    Returns True when another job already holds the queue, so the live preview
    won't start until it finishes; callers warn the user.
    """
    try:
        queue = get_queue(request)
        queue_busy = queue.active_count() > 0
        cfg = load_config()

        from wisper_transcribe.speaker_manager import load_profiles

        profiles = load_profiles()
        mic_label, mic_key = _pinned_speaker(mic_speaker, profiles, "You")
        system_label, system_key = _pinned_speaker(system_speaker, profiles, None)

        live_output_path = data_dir / "recordings" / recording.id / "live_transcript.md"
        job = queue.submit_live(
            recording_id=recording.id,
            output_path=str(live_output_path),
            model_size=cfg.get("model", "large-v3-turbo"),
            device=cfg.get("device", "auto"),
            compute_type=cfg.get("compute_type", "auto"),
            language=cfg.get("language", "en"),
            mic_label=mic_label,
            system_label=system_label,
            campaign_slug=recording.campaign_slug,
            pinned_profile_keys=[k for k in (mic_key, system_key) if k is not None],
            hotwords=hotwords_for(recording.campaign_slug, config=cfg),
            name=recording.name,
        )
        lcm.set_live_sink(job.live_ring_buffer.push)
        return queue_busy
    except Exception:
        log.warning(
            "Failed to start live transcription for recording %s", recording.id, exc_info=True
        )
        return False


def _start_discord_live_transcription(request: Request, bm, recording, data_dir: Path) -> bool:
    """Submit a JOB_LIVE job for a just-started Discord session and wire its sink.

    Lines are named by Discord user (``web/discord_live.py``): a user bound to
    a profile shows its display name, others "Speaker N". The bot ends the job
    when the session finalises, by Stop or on its own.

    Best-effort like the local version; returns True when another job holds
    the queue, so the preview starts late.
    """
    try:
        from wisper_transcribe.speaker_manager import load_profiles
        from wisper_transcribe.web.discord_live import DiscordLiveBuffer

        queue = get_queue(request)
        queue_busy = queue.active_count() > 0
        cfg = load_config()
        profiles = {"loaded": load_profiles()}

        def name_for(user_id: str):
            rec = bm.active_recording
            key = rec.discord_speakers.get(user_id) if rec is not None else None
            if not key:
                return None
            profile = profiles["loaded"].get(key)
            if profile is None:  # enrolled after the session started
                profiles["loaded"] = load_profiles()
                profile = profiles["loaded"].get(key)
            return profile.display_name if profile is not None else None

        live_output_path = data_dir / "recordings" / recording.id / "live_transcript.md"
        job = queue.submit_live(
            recording_id=recording.id,
            output_path=str(live_output_path),
            model_size=cfg.get("model", "large-v3-turbo"),
            device=cfg.get("device", "auto"),
            compute_type=cfg.get("compute_type", "auto"),
            language=cfg.get("language", "en"),
            campaign_slug=recording.campaign_slug,
            hotwords=hotwords_for(recording.campaign_slug, config=cfg),
            name=recording.name,
            ring_buffer=DiscordLiveBuffer(name_for),
        )
        bm.set_live_sink(job.live_ring_buffer, on_end=lambda: queue.stop_live(job.id))
        return queue_busy
    except Exception:
        log.warning(
            "Failed to start live transcription for recording %s", recording.id, exc_info=True
        )
        return False


def _stop_live_transcription(request: Request, lcm, recording_id: str) -> None:
    """Detach the live sink and signal the JOB_LIVE job (if any) to end."""
    try:
        lcm.set_live_sink(None)
    except Exception:
        pass
    try:
        queue = get_queue(request)
        job = queue.find_live_job_for_recording(recording_id)
        if job is not None:
            queue.stop_live(job.id)
    except Exception:
        log.warning(
            "Failed to stop live transcription job for recording %s", recording_id, exc_info=True
        )


def _remember_input_speakers(mic_speaker: str, system_speaker: str) -> None:
    """Remember who was on each input (including blank) as the next defaults."""
    cfg = load_config()
    chosen = {"default_mic_speaker": mic_speaker, "default_system_speaker": system_speaker}
    if any(cfg.get(key) != value for key, value in chosen.items()):
        save_config({**cfg, **chosen})


def _default_mic_speaker(cfg: dict) -> str:
    """The remembered mic choice, else the profile an older config stored
    under ``default_mic_profile_key``."""
    if "default_mic_speaker" in cfg:
        return cfg["default_mic_speaker"]
    key = cfg.get("default_mic_profile_key", "")
    return f"{_PROFILE_PREFIX}{key}" if key else ""


@router.get("/api/record/devices")
async def record_devices(request: Request):
    """Enumerate local mic and loopback devices for the picker.

    Always 200; ``available: false`` when ``soundcard`` is missing or fails.
    """
    return JSONResponse(enumerate_devices())


@router.post("/api/record/switch-device")
async def record_switch_device(request: Request):
    """Switch one track of the active local session to another device.

    ``track`` is ``mic`` or ``system``; ``device_id`` must be in this track's
    ``enumerate_devices()`` list. The session keeps recording: segments, the
    combined track, the live transcript, and the Recording all continue, with
    a short gap on the switched track. Errors are generic codes only.
    """
    lcm = get_local_capture_manager(request)
    if lcm is None:
        return JSONResponse({"detail": "local capture unavailable"}, status_code=503)
    rec = lcm.active_recording
    if rec is None or rec.status not in ACTIVE_STATUSES or rec.source != "local":
        return JSONResponse({"detail": "no active local session"}, status_code=400)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"detail": "invalid JSON body"}, status_code=400)

    track = str(body.get("track", ""))
    device_id = str(body.get("device_id", ""))
    if track not in ("mic", "system"):
        return JSONResponse({"detail": "invalid track"}, status_code=400)

    devices = enumerate_devices()
    if not devices["available"]:
        return JSONResponse({"detail": "local capture unavailable"}, status_code=503)
    allowed = devices["microphones"] if track == "mic" else devices["loopbacks"]
    if not any(d.get("id") == device_id for d in allowed):
        return JSONResponse({"detail": "unknown device"}, status_code=400)

    # Joins a capture thread with a timeout -- off the event loop.
    try:
        await asyncio.to_thread(lcm.switch_device, track, device_id)
    except (RuntimeError, ValueError):
        return JSONResponse({"detail": "switch failed"}, status_code=409)

    return JSONResponse(_recording_to_dict(rec))


# int16 RMS -- generous headroom above real speech levels observed in
# testing (~250-1440), just to keep a fat-fingered slider value sane.


@router.post("/api/record/live-noise-floor")
async def record_live_noise_floor(request: Request):
    """Live-update the noise floor of the active session's JOB_LIVE job
    (Record page slider), local or Discord. A Discord preview compares each
    user's frame loudness against it; a local one, each track's.

    Takes ``{"level": 0-100}`` on the gauges' scale (``live_transcribe``'s
    level scale); the job stores the matching int16 RMS.
    """
    active = _current_active_recording(request)
    if active is None:
        return JSONResponse({"detail": "no active session"}, status_code=400)

    try:
        body = await request.json()
        level = float(body.get("level"))
    except (TypeError, ValueError):
        return JSONResponse({"detail": "level must be a number"}, status_code=400)
    except Exception:
        return JSONResponse({"detail": "invalid JSON body"}, status_code=400)

    if not (0.0 <= level <= 100.0):  # also rejects NaN
        return JSONResponse({"detail": "level must be between 0 and 100"}, status_code=400)

    queue = get_queue(request)
    job = queue.find_live_job_for_recording(active.id)
    if job is None:
        return JSONResponse({"detail": "no active live transcription job"}, status_code=404)

    from wisper_transcribe.web.live_transcribe import rms_from_level

    queue.set_live_noise_floor(job.id, rms_from_level(level))
    return JSONResponse({"level": level})


@router.post("/record/marker")
async def record_marker(request: Request):
    """Add a marker to the active recording (any source).

    Called via ``fetch()`` so the page (and ticker scroll position) isn't
    reloaded; the client renders the marker into the ticker itself.
    """
    rec = _current_active_recording(request)
    if rec is None:
        return JSONResponse({"detail": "no active recording"}, status_code=400)

    marker = append_marker(rec.id, get_data_dir())
    return JSONResponse({"elapsed_s": marker.elapsed_s})


_MAX_SESSION_NAME_LEN = 200


def _clean_session_name(raw: str) -> Optional[str]:
    """Normalize a client-supplied session name: trimmed, capped length,
    blank collapses to None. Display-only -- never touches a file path
    (`Recording.id`, a server-generated uuid4, backs the on-disk directory),
    so no path-traversal-style sanitization is needed here."""
    cleaned = raw.strip()[:_MAX_SESSION_NAME_LEN]
    return cleaned or None


@router.post("/api/record/start-local")
async def record_start_local(request: Request):
    """Start a local mic + system-audio capture session."""
    lcm = get_local_capture_manager(request)
    if lcm is None:
        return JSONResponse({"detail": "local capture unavailable"}, status_code=503)

    devices = enumerate_devices()
    if not devices["available"]:
        return JSONResponse({"detail": "local capture unavailable"}, status_code=503)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"detail": "invalid JSON body"}, status_code=400)

    mic_id = str(body.get("mic_id", ""))
    system_id = str(body.get("system_id", ""))
    if not mic_id or not system_id:
        return JSONResponse({"detail": "mic_id and system_id are required"}, status_code=400)

    if _other_session_active(request, lcm):
        return JSONResponse({"detail": "recording already in progress"}, status_code=409)

    try:
        recording = lcm.start_session(
            body.get("campaign_slug"),
            mic_id,
            system_id,
            name=_clean_session_name(str(body.get("name", ""))),
        )
    except RuntimeError:
        return JSONResponse({"detail": "recording already in progress"}, status_code=409)

    mic_speaker = str(body.get("mic_speaker", ""))
    system_speaker = str(body.get("system_speaker", ""))
    _remember_input_speakers(mic_speaker, system_speaker)
    queue_busy = _start_live_transcription(
        request, lcm, recording, get_data_dir(),
        mic_speaker=mic_speaker, system_speaker=system_speaker,
    )
    payload = _recording_to_dict(recording)
    payload["live_transcript_delayed"] = queue_busy
    return JSONResponse(payload, status_code=201)


@router.post("/api/record/stop-local")
async def record_stop_local(request: Request):
    """Stop the active local capture session. Mirrors `/api/record/stop`."""
    lcm = get_local_capture_manager(request)
    if lcm is None:
        return JSONResponse({"detail": "local capture unavailable"}, status_code=503)
    if lcm.active_recording is None or lcm.active_recording.status not in ACTIVE_STATUSES:
        return JSONResponse({"detail": "no active recording"}, status_code=400)

    recording = lcm.active_recording
    # LocalCaptureManager.stop_session() joins threads -- blocking, so it
    # must run off the event loop (see the module docstring).
    await asyncio.to_thread(lcm.stop_session)
    _stop_live_transcription(request, lcm, recording.id)
    return JSONResponse(_recording_to_dict(recording))


_DISCORD_API = "https://discord.com/api/v10"
_VOICE_CHANNEL = 2  # Discord channel type for GUILD_VOICE


@router.get("/api/record/channels")
async def record_channels(request: Request):
    """List guilds and voice channels visible to the bot via Discord REST API."""
    import httpx

    token = os.environ.get("DISCORD_BOT_TOKEN", "")
    if not token:
        token = load_config().get("discord_bot_token", "")
    if not token:
        return JSONResponse({"error": "no_token", "guilds": []})

    headers = {"Authorization": f"Bot {token}"}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(f"{_DISCORD_API}/users/@me/guilds", headers=headers)
            if r.status_code == 401:
                return JSONResponse({"error": "invalid_token", "guilds": []})
            r.raise_for_status()
            guilds = r.json()[:20]  # cap to avoid rate-limit issues

            async def _fetch_voice(guild: dict) -> dict:
                try:
                    cr = await client.get(
                        f"{_DISCORD_API}/guilds/{guild['id']}/channels", headers=headers
                    )
                    voice = sorted(
                        [{"id": c["id"], "name": c["name"]}
                         for c in (cr.json() if cr.status_code == 200 else [])
                         if c.get("type") == _VOICE_CHANNEL],
                        key=lambda c: c["name"],
                    )
                except Exception:
                    voice = []
                return {"id": guild["id"], "name": guild["name"], "voice_channels": voice}

            results = await asyncio.gather(*[_fetch_voice(g) for g in guilds])
        return JSONResponse({"guilds": list(results)})
    except Exception:
        log.warning("Failed to fetch Discord channels from API", exc_info=True)
        return JSONResponse({"error": "fetch_failed", "guilds": []})


# ---------------------------------------------------------------------------
# JSON API — recordings CRUD
# ---------------------------------------------------------------------------
#
# Back `wisper record list/show/transcribe/delete`, reusing the HTML routes'
# manager calls and `_submit_recording_transcription()`. Errors are generic
# codes. `delete` purges files only with `?purge=true`: unlike the HTML
# routes it has no confirm() dialog.

@router.get("/api/recordings")
async def recordings_list(request: Request):
    """List all recordings, optionally filtered by `?campaign=<slug>`."""
    data_dir = get_data_dir()
    recordings = load_recordings(data_dir)

    campaign = request.query_params.get("campaign")
    values = list(recordings.values())
    if campaign:
        values = [r for r in values if r.campaign_slug == campaign]

    sorted_recordings = sorted(
        values,
        key=lambda r: r.started_at or datetime.min.replace(tzinfo=UTC),
        reverse=True,
    )
    return JSONResponse({"recordings": [_recording_to_dict(r) for r in sorted_recordings]})


def _recording_or_json_error(recording_id: str) -> Recording:
    """The recording, for a JSON route; otherwise a 400 or 404."""
    safe_id = _validate_recording_id(recording_id)
    if safe_id is None:
        raise EarlyResponse(JSONResponse({"error": "invalid_id"}, status_code=400))
    recording = load_recording(safe_id, get_data_dir())
    if recording is None:
        raise EarlyResponse(JSONResponse({"error": "not_found"}, status_code=404))
    return recording


def _recording_or_redirect(recording_id: str) -> Recording:
    """The recording, for a page; otherwise a 400, or back to the list."""
    safe_id = _validate_recording_id(recording_id)
    if safe_id is None:
        raise EarlyResponse(invalid_input_response("Invalid recording ID"))
    recording = load_recording(safe_id, get_data_dir())
    if recording is None:
        raise EarlyResponse(error_redirect("/recordings", "not_found"))
    return recording


@router.get("/api/recordings/{recording_id}")
async def recording_detail_api(recording_id: str, request: Request):
    return JSONResponse(_recording_to_dict(_recording_or_json_error(recording_id)))


@router.post("/api/recordings/{recording_id}/transcribe")
async def recording_transcribe(recording_id: str, request: Request):
    recording = _recording_or_json_error(recording_id)
    data_dir = get_data_dir()

    job, error = _submit_recording_transcription(recording, request, data_dir)
    if error is not None:
        # not_ready: recording hasn't finished / already transcribing/failed.
        # no_audio: recording has no combined_path to hand off.
        status_code = 409 if error == "not_ready" else 422
        return JSONResponse({"error": error}, status_code=status_code)

    return JSONResponse({"id": recording.id, "job_id": job.id, "status": "transcribing"}, status_code=202)


@router.post("/api/recordings/{recording_id}/recover")
async def recording_recover_api(recording_id: str):
    """Rebuild a crashed session's combined track from its segments (JSON)."""
    safe_id = _validate_recording_id(recording_id)
    if safe_id is None:
        return JSONResponse({"error": "invalid_id"}, status_code=400)
    from wisper_transcribe.recording_manager import recover_recording

    try:
        rec = await asyncio.to_thread(recover_recording, safe_id, get_data_dir())
    except KeyError:
        return JSONResponse({"error": "not_found"}, status_code=404)
    except ValueError:
        return JSONResponse({"error": "not_recoverable"}, status_code=409)
    return JSONResponse({"id": rec.id, "status": rec.status, "recovered": True})


@router.post("/recordings/{recording_id}/recover", response_class=HTMLResponse)
async def recording_recover_html(recording_id: str) -> RedirectResponse:
    """Recover button on the recording page (joins segments off the request thread)."""
    safe_id = _validate_recording_id(recording_id)
    if safe_id is None:
        return invalid_input_response("Invalid recording ID")
    from wisper_transcribe.recording_manager import recover_recording

    data_dir = get_data_dir()
    rec = load_recording(safe_id, data_dir)
    if rec is None:
        return RedirectResponse(url="/recordings", status_code=303)
    try:
        await asyncio.to_thread(recover_recording, rec.id, data_dir)
    except (KeyError, ValueError):
        # rec.id comes from the database, not the URL.
        return RedirectResponse(url=f"/recordings/{rec.id}?error=recover_failed", status_code=303)
    return RedirectResponse(url=f"/recordings/{rec.id}", status_code=303)


def _purge_recording_files(recording, data_dir: Path) -> None:
    """Delete a recording's files: ``recordings/<id>/`` and, if transcribed,
    the transcript and its sidecars (via ``transcripts.py``'s own helpers).

    Best-effort: runs just before ``delete_recording()`` removes the index
    entry, and a leftover file is better than a delete that does nothing.

    Refuses while the session is active: the capture writers still hold file
    handles in ``recordings/<id>/``.
    """
    if recording.status in ACTIVE_STATUSES:
        return

    from wisper_transcribe.transcript_store import delete_transcript

    rec_dir = data_dir / "recordings" / recording.id
    shutil.rmtree(rec_dir, ignore_errors=True)

    # A linked transcript is always wisper's, wherever its .md is.
    if recording.transcript_id is not None:
        delete_transcript(recording.transcript_id, data_dir=data_dir)


@router.post("/api/recordings/{recording_id}/delete")
async def recording_delete_api(recording_id: str, request: Request):
    """Delete a recording's index entry; ``?purge=true`` also deletes its files.

    Index-only by default because this endpoint has no confirmation step. The
    CLI passes ``purge=true`` after its own prompt.
    """
    recording = _recording_or_json_error(recording_id)
    data_dir = get_data_dir()

    if recording.status in ACTIVE_STATUSES:
        # The capture threads still write recordings/<id>/: deleting the row
        # would orphan the session's audio. Stop it first.
        return JSONResponse({"error": "active"}, status_code=409)

    purge = request.query_params.get("purge", "").lower() == "true"
    if purge:
        _purge_recording_files(recording, data_dir)
    delete_recording(recording.id, data_dir)
    return JSONResponse({"id": recording.id, "deleted": True, "purged": purge})


# ---------------------------------------------------------------------------
# HTML — control panel
# ---------------------------------------------------------------------------

def _recent_segments(recording, count: int = 5) -> list[dict]:
    """The newest segments of the running session, newest first."""
    rows = []
    for seg in reversed(recording.segment_manifest[-count:] if recording else []):
        try:
            size = seg.path.stat().st_size
        except OSError:
            size = 0
        rows.append({"index": seg.index, "stream": seg.stream, "size_bytes": size,
                     "status": "sealed" if seg.finalized else "open"})
    return rows


@router.get("/record", response_class=HTMLResponse)
async def record_page(request: Request) -> HTMLResponse:
    from wisper_transcribe.speaker_manager import load_profiles

    data_dir = get_data_dir()
    campaigns = load_campaigns(data_dir)
    cfg = load_config()
    active_recording = _current_active_recording(request)
    lcm = get_local_capture_manager(request)
    # Markers live only in the database (append_marker never touches the
    # managers' in-memory Recording), so read them fresh for the ticker.
    stored = load_recording(active_recording.id, data_dir) if active_recording else None
    active_markers = [round(m.elapsed_s, 2) for m in stored.markers] if stored else []
    # The slider starts where the running session's floor is, so a reload
    # mid-session doesn't show the default while the job uses another value.
    from wisper_transcribe.web.live_transcribe import NOISE_FLOOR_LEVEL, NOISE_FLOOR_RMS, level_from_rms

    noise_floor_level = NOISE_FLOOR_LEVEL
    if active_recording is not None:
        live_job = get_queue(request).find_live_job_for_recording(active_recording.id)
        if live_job is not None:
            noise_floor_level = level_from_rms(live_job.kwargs.get("noise_floor", NOISE_FLOOR_RMS))
    # A start that was refused, else why the last Discord session failed.
    discord_error = DISCORD_ERRORS.get(request.query_params.get("error", ""))
    bm = get_bot_manager(request)
    if discord_error is None and active_recording is None and bm is not None:
        discord_error = DISCORD_ERRORS.get(bm.last_error)
    return templates.TemplateResponse(
        request,
        "record.html",
        {
            "request": request,
            "campaigns": campaigns,
            "active_recording": active_recording,
            "active_markers": active_markers,
            "recent_segments": _recent_segments(stored),
            "discord_error": discord_error,
            "noise_floor_level": round(noise_floor_level),
            "discord_presets": cfg.get("discord_presets", []),
            "default_guild": cfg.get("discord_default_guild", ""),
            "default_channel": cfg.get("discord_default_channel", ""),
            "local_devices": enumerate_devices(),
            "current_device_ids": lcm.current_device_ids() if lcm is not None else {},
            "speaker_profiles": load_profiles(data_dir),
            "default_mic_speaker": _default_mic_speaker(cfg),
            "default_system_speaker": cfg.get("default_system_speaker", ""),
        },
    )


@router.get("/record/sse")
async def record_sse(request: Request) -> StreamingResponse:
    """SSE stream of live recording session status."""

    async def event_generator():
        while True:
            if await request.is_disconnected():
                break
            rec = _current_active_recording(request)
            if rec is None:
                payload = {"type": "status", "status": "idle"}
            else:
                payload = {
                    "type": "status",
                    "status": rec.status,
                    "recording_id": rec.id,
                    "source": rec.source,
                    "segment_count": len(rec.segment_manifest),
                    "speakers": list(rec.discord_speakers.keys()),
                    "started_at": rec.started_at.isoformat() if rec.started_at else None,
                }
                if rec.source == "local":
                    lcm = get_local_capture_manager(request)
                    if lcm is not None:
                        from wisper_transcribe.web.live_transcribe import level_from_rms

                        levels = lcm.get_and_reset_levels()
                        payload["mic_level"] = round(level_from_rms(levels["mic"]), 1)
                        payload["system_level"] = round(level_from_rms(levels["system"]), 1)
            yield f"data: {json.dumps(payload)}\n\n"
            await asyncio.sleep(1.0)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/record/start", response_class=HTMLResponse)
async def record_start_html(
    request: Request,
    # Defaulted: the field is hidden behind the channel picker, so it can't be
    # `required`, and an empty value must reach missing_channel, not a 422.
    voice_channel_id: Annotated[str, Form()] = "",
    guild_id: Annotated[str, Form()] = "",
    campaign_slug: Annotated[str, Form()] = "",
) -> RedirectResponse:
    """HTML form handler: start a session and redirect back to /record."""
    bm = get_bot_manager(request)
    if bm is None:
        return error_redirect("/record", "unavailable")
    if not voice_channel_id.strip():
        return error_redirect("/record", "missing_channel")
    if _other_session_active(request, bm):
        return error_redirect("/record", "already_active")

    try:
        recording = await bm.start_session(
            campaign_slug=campaign_slug.strip() or None,
            voice_channel_id=voice_channel_id.strip(),
            guild_id=guild_id.strip(),
        )
    except RuntimeError:
        return error_redirect("/record", "already_active")
    except SidecarError as exc:
        return error_redirect("/record", exc.code)

    if _start_discord_live_transcription(request, bm, recording, get_data_dir()):
        return RedirectResponse(url="/record?error=live_delayed", status_code=303)
    return RedirectResponse(url="/record", status_code=303)


@router.post("/record/stop", response_class=HTMLResponse)
async def record_stop_html(request: Request) -> RedirectResponse:
    """HTML form handler: stop the active session and redirect back to /record."""
    bm = get_bot_manager(request)
    if bm is None or bm.active_recording is None:
        return error_redirect("/record", "no_session")
    await bm.stop_session()
    return RedirectResponse(url="/record", status_code=303)


@router.post("/record/start-local", response_class=HTMLResponse)
async def record_start_local_html(
    request: Request,
    mic_id: Annotated[str, Form()],
    system_id: Annotated[str, Form()],
    campaign_slug: Annotated[str, Form()] = "",
    mic_speaker: Annotated[str, Form()] = "",
    system_speaker: Annotated[str, Form()] = "",
    name: Annotated[str, Form()] = "",
) -> RedirectResponse:
    """HTML form handler: start a local capture session and redirect back to /record."""
    lcm = get_local_capture_manager(request)
    if lcm is None:
        return error_redirect("/record", "unavailable")
    if not mic_id.strip() or not system_id.strip():
        return error_redirect("/record", "missing_device")

    devices = enumerate_devices()
    if not devices["available"]:
        return error_redirect("/record", "unavailable")
    if _other_session_active(request, lcm):
        return error_redirect("/record", "already_active")

    try:
        recording = lcm.start_session(
            campaign_slug.strip() or None,
            mic_id.strip(),
            system_id.strip(),
            name=_clean_session_name(name),
        )
    except RuntimeError:
        return error_redirect("/record", "already_active")

    _remember_input_speakers(mic_speaker, system_speaker)
    queue_busy = _start_live_transcription(
        request, lcm, recording, get_data_dir(),
        mic_speaker=mic_speaker, system_speaker=system_speaker,
    )
    if queue_busy:
        return RedirectResponse(url="/record?error=live_delayed", status_code=303)
    return RedirectResponse(url="/record", status_code=303)


@router.post("/record/stop-local", response_class=HTMLResponse)
async def record_stop_local_html(request: Request) -> RedirectResponse:
    """HTML form handler: stop the active local session and redirect back to /record."""
    lcm = get_local_capture_manager(request)
    if lcm is None or lcm.active_recording is None or lcm.active_recording.status not in ACTIVE_STATUSES:
        return error_redirect("/record", "no_session")
    recording_id = lcm.active_recording.id
    # LocalCaptureManager.stop_session() joins threads -- blocking, so it
    # must run off the event loop (see the module docstring).
    await asyncio.to_thread(lcm.stop_session)
    _stop_live_transcription(request, lcm, recording_id)
    return RedirectResponse(url="/record", status_code=303)


# ---------------------------------------------------------------------------
# HTML — recordings list + detail
# ---------------------------------------------------------------------------

@router.get("/recordings", response_class=HTMLResponse)
async def recordings_list_html(request: Request) -> HTMLResponse:
    data_dir = get_data_dir()
    recordings = load_recordings(data_dir)
    campaigns = load_campaigns(data_dir)
    sorted_recordings = sorted(
        recordings.values(),
        key=lambda r: r.started_at or datetime.min.replace(tzinfo=UTC),
        reverse=True,
    )
    return templates.TemplateResponse(
        request,
        "recordings.html",
        {
            "request": request,
            "recordings": sorted_recordings,
            "campaigns": campaigns,
        },
    )


@router.get("/recordings/{recording_id}/live")
async def recording_live(recording_id: str, request: Request):
    """SSE stream of committed live-transcript lines.

    Index-based resume against the capped ``job.live_lines`` (see
    ``resume_slice``). When no live job remains, sends a bare ``snapshot``
    event if ``live_transcript.md`` exists, then closes; the detail page
    renders the draft itself.
    """
    safe_id = _validate_recording_id(recording_id)
    if safe_id is None:
        return JSONResponse({"detail": "invalid recording id"}, status_code=400)

    queue = get_queue(request)
    data_dir = get_data_dir()

    async def event_generator():
        last_idx = 0
        last_job = None  # last job object seen -- see the None-branch below
        while True:
            if await request.is_disconnected():
                break

            job = queue.find_live_job_for_recording(safe_id)
            if job is None:
                # The job just finished; read it once more so a line committed
                # right before Stop still reaches the stream.
                if last_job is not None:
                    new_lines, last_idx = resume_slice(last_job.live_lines, last_job.live_lines_dropped, last_idx)
                    for line in new_lines:
                        yield f"data: {json.dumps({'type': 'line', **line})}\n\n"
                    last_job = None

                if last_idx == 0:
                    live_path = data_dir / "recordings" / safe_id / "live_transcript.md"
                    if live_path.exists():
                        yield f"data: {json.dumps({'type': 'snapshot'})}\n\n"
                yield "event: end\ndata: {}\n\n"
                return

            new_lines, last_idx = resume_slice(job.live_lines, job.live_lines_dropped, last_idx)
            for line in new_lines:
                yield f"data: {json.dumps({'type': 'line', **line})}\n\n"
            last_job = job

            await asyncio.sleep(1.0)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/recordings/{recording_id}", response_class=HTMLResponse)
async def recording_detail_html(recording_id: str, request: Request) -> HTMLResponse:
    recording = _recording_or_redirect(recording_id)
    data_dir = get_data_dir()

    campaigns = load_campaigns(data_dir)

    # Static live-transcript draft for a stopped session that hasn't been
    # transcribed yet. While recording, the SSE pane owns the view.
    live_draft_blocks = None
    if (
        recording.transcript_path is None
        and recording.status not in ("recording", "degraded")
    ):
        live_path = data_dir / "recordings" / recording.id / "live_transcript.md"
        if live_path.exists():
            from wisper_transcribe.formatter import parse_transcript_blocks

            live_draft_blocks = parse_transcript_blocks(live_path.read_text(encoding="utf-8"))

    return templates.TemplateResponse(
        request,
        "recording_detail.html",
        {
            "request": request,
            "recording": recording,
            "campaigns": campaigns,
            "live_draft_blocks": live_draft_blocks,
        },
    )


@router.post("/recordings/{recording_id}/delete", response_class=HTMLResponse)
async def recording_delete_html(recording_id: str, request: Request) -> RedirectResponse:
    safe_id = _validate_recording_id(recording_id)
    if safe_id is None:
        return invalid_input_response("Invalid recording ID")

    data_dir = get_data_dir()
    recording = load_recordings(data_dir).get(safe_id)
    if recording is not None and recording.status in ACTIVE_STATUSES:
        return error_redirect("/recordings", "still_recording")
    if recording is not None:
        _purge_recording_files(recording, data_dir)
    delete_recording(safe_id, data_dir)
    return RedirectResponse(url="/recordings", status_code=303)


@router.post("/recordings/bulk-delete", response_class=HTMLResponse)
async def recordings_bulk_delete_html(request: Request) -> RedirectResponse:
    """Delete multiple recordings (index entry + files on disk) in one
    request -- the Recordings page's bulk-select checkboxes."""
    form = await request.form()
    data_dir = get_data_dir()
    recordings = load_recordings(data_dir)
    for recording_id in form.getlist("recording_ids"):
        safe_id = _validate_recording_id(str(recording_id))
        if safe_id is None:
            continue
        recording = recordings.get(safe_id)
        if recording is None or recording.status in ACTIVE_STATUSES:
            continue  # an active session is never deleted; stop it first
        _purge_recording_files(recording, data_dir)
        delete_recording(safe_id, data_dir)
    return RedirectResponse(url="/recordings", status_code=303)


@router.post("/recordings/{recording_id}/enroll")
async def recording_enroll_html(
    recording_id: str,
    request: Request,
    discord_user_id: Annotated[str, Form()] = "",
    profile_name: Annotated[str, Form()] = "",
):
    """Enroll an unbound speaker from a recording into a wisper profile."""
    safe_id = _validate_recording_id(recording_id)
    if safe_id is None:
        return JSONResponse({"detail": "invalid recording id"}, status_code=400)

    # Validate discord_user_id: numeric snowflake 15-20 digits
    stripped_uid = discord_user_id.strip()
    if not stripped_uid or not re.match(r"^\d{15,20}$", stripped_uid):
        return JSONResponse({"detail": "invalid discord_user_id"}, status_code=400)

    # CodeQL path guard on stripped_uid before it enters any path construction
    _uid_guard_base = os.path.abspath("_uid_guard") + os.sep
    safe_uid = os.path.basename(os.path.abspath(os.path.join(_uid_guard_base, stripped_uid)))

    data_dir = get_data_dir()
    recordings = load_recordings(data_dir)
    recording = recordings.get(safe_id)
    if recording is None:
        return error_redirect("/recordings", "not_found")

    if safe_uid not in recording.unbound_speakers:
        return JSONResponse({"detail": "speaker not in unbound list"}, status_code=409)

    from wisper_transcribe.speaker_manager import load_profiles, profile_key_for

    profile_key = profile_key_for(profile_name.strip(), load_profiles()) if profile_name.strip() else ""
    if not profile_key:
        return RedirectResponse(
            url=f"/recordings/{recording.id}?error=enroll_failed", status_code=303
        )

    per_user_base = os.path.abspath(
        os.path.join(str(data_dir), "recordings", recording.id, "per-user")) + os.sep
    per_user_path = os.path.abspath(os.path.join(per_user_base, safe_uid))
    if not per_user_path.startswith(per_user_base):
        return JSONResponse({"detail": "invalid discord_user_id"}, status_code=400)
    per_user_dir = Path(per_user_path)
    if not os.path.isdir(per_user_path):
        return RedirectResponse(
            url=f"/recordings/{recording.id}?error=no_audio", status_code=303
        )

    # Enrollment runs as a JOB_ENROLL job; redirect via the server-generated
    # job.id.
    queue = request.app.state.job_queue
    job = queue.submit_recording_enroll(
        recording_id=recording.id,
        discord_uid=safe_uid,
        per_user_dir=str(per_user_dir),
        profile_key=profile_key,
        display_name=profile_name.strip(),
    )

    return RedirectResponse(url=f"/transcribe/jobs/{job.id}", status_code=303)


# ---------------------------------------------------------------------------
# HTML — transcribe hand-off
# ---------------------------------------------------------------------------


def _first_transcript_stem(recording, output_dir: Path, campaign_id, request: Request) -> str:
    """The name a recording's first transcript gets in ``output_dir``.

    The recording's name (repaired into a valid file name). A recording made
    before unnamed sessions got a default name, or one whose name repairs to
    nothing, uses ``default_recording_name()`` (campaign + local start date).
    Then the first free variant (``name (2)``, …) against existing sessions
    and names queued jobs will write, as an upload gets. Never the id.
    """
    from wisper_transcribe.recording_manager import default_recording_name
    from wisper_transcribe.transcript_store import next_free_stem, stem_from_title

    stem = stem_from_title(recording.name)
    if stem is None:
        stem = stem_from_title(default_recording_name(recording.campaign_slug, recording.started_at)) \
            or "Recording"
    queued = request.app.state.job_queue.queued_stems(output_dir)
    return next_free_stem(output_dir, stem, campaign_id, also_taken=queued)


def _submit_recording_transcription(recording, request: Request, data_dir: Path):
    """Validate a recording and submit its transcription job.

    Shared by the HTML and JSON transcribe routes. Returns ``(job, None)`` or
    ``(None, "not_ready" | "no_audio" | "folder_taken" | "output_unavailable")``.
    """
    if recording.status not in ("completed", "transcribed"):
        return None, "not_ready"

    if recording.combined_path is None or not recording.combined_path.exists():
        return None, "no_audio"

    from wisper_transcribe import campaign_folders, campaign_paths, db
    from wisper_transcribe.transcript_locations import locate

    if recording.transcript_id is not None:
        # A re-transcribe replaces the recording's transcript where its .md is,
        # under its current name (it may have been renamed).
        loc = locate(recording.transcript_id, data_dir=data_dir)
        if loc is None:
            return None, "not_ready"
        output_dir = loc.dir
        stem = loc.stem
    else:
        # A first run lands in the campaign folder, or in the root.
        campaign_id = None
        if recording.campaign_slug:
            with db.connection(data_dir) as conn:
                row = conn.execute("SELECT id FROM campaigns WHERE slug = ?",
                                   (recording.campaign_slug,)).fetchone()
            campaign_id = row[0] if row is not None else None
        if campaign_id is not None:
            try:
                output_dir = campaign_folders.ensure_folder(campaign_id, data_dir=data_dir)
            except campaign_paths.FolderTakenError:
                return None, "folder_taken"
            except campaign_paths.RootUnavailableError:
                return None, "campaign_root_unavailable"
            except FileNotFoundError:
                return None, "output_unavailable"
        else:
            from wisper_transcribe.config import get_output_root
            output_dir = get_output_root()
            if not output_dir.is_dir():
                return None, "output_unavailable"
        stem = _first_transcript_stem(recording, output_dir, campaign_id, request)

    # On success, link the transcript. Nothing to undo on failure: the
    # recording reads as "transcribing" only while this job is active.
    def _on_complete(job):
        if not job.output_path:
            return
        try:
            from wisper_transcribe.transcript_locations import locate_path
            loc = locate_path(Path(job.output_path))
            if loc is not None:
                link_transcript(recording.id, loc.id, data_dir)
        except Exception:
            log.warning("Failed to link transcript to recording %s", recording.id, exc_info=True)

    queue = request.app.state.job_queue
    try:
        job = queue.submit(
            str(recording.combined_path),
            original_stem=stem,
            source_name=recording.name or recording.id,
            recording_id=recording.id,
            output_dir=str(output_dir),
            # The campaign is the roster filter only; the folder decides assignment.
            campaign=recording.campaign_slug or "",
            title=recording.name,
            # The output is the recording's own transcript, so re-transcribing
            # replaces it (keeping its identity and campaign; a folded journal goes
            # stale). The page asks for confirmation first.
            overwrite=True,
            on_complete=_on_complete,
        )
    except Exception:
        # The job's history row couldn't be written, so it wasn't queued.
        return None, "submit_failed"
    return job, None


@router.post("/recordings/{recording_id}/transcribe", response_class=HTMLResponse)
async def recording_transcribe_html(recording_id: str, request: Request) -> RedirectResponse:
    """Hand off a completed recording to the transcription JobQueue and open
    the job's progress page, as an upload does. Redirects via ``job.id``
    (server-generated uuid4), never the request's recording id."""
    recording = _recording_or_redirect(recording_id)
    data_dir = get_data_dir()

    job, error = _submit_recording_transcription(recording, request, data_dir)
    if error is not None:
        return error_redirect(f"/recordings/{recording.id}", error)

    return RedirectResponse(url=f"/transcribe/jobs/{job.id}", status_code=303)
