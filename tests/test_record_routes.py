"""Tests for /record and /recordings HTML routes + /api/record JSON API."""
from __future__ import annotations

import asyncio
import json
import wave
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from ._flac_mock import frames as combined_frames, install as install_flac_mock
from datetime import UTC


@pytest.fixture(autouse=True)
def _mock_flac_encode(monkeypatch):
    """No real ffmpeg: a real BotManager/LocalCaptureManager finalise encodes a
    combined track, so mock the FLAC encode/probe for every test in this file."""
    install_flac_mock(monkeypatch)


@pytest.fixture()
def client(tmp_path):
    """TestClient with server.json writing patched to tmp_path."""
    (tmp_path / "output").mkdir()  # the root get_output_root() resolves to
    with patch("wisper_transcribe.config.get_data_dir", return_value=tmp_path), \
         patch("wisper_transcribe.web.routes.record.get_data_dir", return_value=tmp_path):
        from wisper_transcribe.web.app import create_app
        test_app = create_app()
        with TestClient(test_app) as c:
            yield c, tmp_path


@pytest.fixture(autouse=True)
def _no_live_transcription(monkeypatch):
    """Starting a local session (via the route) submits a real
    JOB_LIVE job. The `client` fixture's app runs a REAL JobQueue background
    worker (started by app lifespan), which would pick that job up and try
    to load an actual Whisper model -- exactly what CLAUDE.md's "no GPU, no
    network, no real audio in tests" rule forbids, and it hangs the test
    besides. Every test in this file gets JOB_LIVE submission suppressed by
    default; tests/test_record_live_routes.py exercises the live-job wiring
    itself with `queue.submit_live`/`run_live_loop` explicitly mocked.
    """
    monkeypatch.setattr(
        "wisper_transcribe.web.routes.record._start_live_transcription", lambda *a, **kw: None
    )



def _stop(rec, data_dir) -> None:
    """Mark a seeded recording stopped: an active session can't be deleted."""
    from wisper_transcribe.recording_manager import update_recording_status
    update_recording_status(rec.id, "completed", data_dir)

def test_record_start_creates_recording(client):
    c, _ = client
    resp = c.post("/api/record/start", json={"voice_channel_id": "123", "guild_id": "G1"})
    assert resp.status_code == 201
    data = resp.json()
    assert "recording_id" in data or "id" in data
    assert data.get("status") == "recording"


def test_record_start_missing_voice_channel_returns_400(client):
    c, _ = client
    resp = c.post("/api/record/start", json={})
    assert resp.status_code == 400


def test_record_start_form_without_a_channel_says_so(client):
    """The Discord form's channel field is hidden behind the picker, so the
    browser can't require it: an empty channel shows missing_channel."""
    c, _ = client

    class _IdleBotManager:
        active_recording = None

    c.app.state.bot_manager = _IdleBotManager()
    resp = c.post("/record/start", data={"voice_channel_id": "", "guild_id": ""},
                  follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/record?error=missing_channel"



@pytest.mark.parametrize("status", ["recording", "degraded"])
def test_an_active_recording_is_never_deleted(client, status):
    """Capture still writes recordings/<id>/ during a session: every delete
    path refuses, and the row and the audio stay."""
    c, data_dir = client
    from wisper_transcribe.recording_manager import (
        create_recording, get_recording_dir, load_recordings, update_recording_status,
    )

    rec = create_recording("VC1", "G1", data_dir=data_dir)
    update_recording_status(rec.id, status, data_dir)
    rec_dir = get_recording_dir(rec.id, data_dir)
    rec_dir.mkdir(parents=True, exist_ok=True)

    single = c.post(f"/recordings/{rec.id}/delete", follow_redirects=False)
    assert single.headers["location"] == "/recordings?error=still_recording"
    c.post("/recordings/bulk-delete", data={"recording_ids": [rec.id]}, follow_redirects=False)
    api = c.post(f"/api/recordings/{rec.id}/delete?purge=true")
    assert api.status_code == 409

    assert load_recordings(data_dir).get(rec.id) is not None
    assert rec_dir.is_dir()

def test_record_stop_with_no_active_session_returns_400(client):
    c, _ = client
    resp = c.post("/api/record/stop")
    assert resp.status_code == 400


def test_record_status_idle_when_no_active_session(client):
    c, _ = client
    resp = c.get("/api/record/status")
    assert resp.status_code == 200
    assert resp.json() == {"active": False}


def test_record_status_reports_active_local_session(client):
    """Powers the global recording-status banner (base.html + app.js) --
    must reflect a session in progress on any page, not just /record."""
    c, data_dir = client
    fake_result = {
        "microphones": [{"id": "mic1", "name": "Mic"}],
        "loopbacks": [{"id": "loop1", "name": "Loop"}],
        "available": True,
    }
    mgr = _scripted_local_capture_manager(data_dir)
    c.app.state.local_capture_manager = mgr
    try:
        with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
            start = c.post("/api/record/start-local", json={"mic_id": "mic1", "system_id": "loop1"})
        rec_id = start.json()["id"]

        resp = c.get("/api/record/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["active"] is True
        assert data["id"] == rec_id
        assert data["source"] == "local"
        assert data["status"] == "recording"
    finally:
        mgr.stop_session()


def test_channels_no_token_returns_no_token_error(client):
    """GET /api/record/channels returns {error: no_token} when no bot token is set."""
    c, _ = client
    from unittest.mock import patch
    import os
    with patch("wisper_transcribe.web.routes.record.load_config", return_value={}), \
         patch.dict(os.environ, {}, clear=False) as env:
        env.pop("DISCORD_BOT_TOKEN", None)
        resp = c.get("/api/record/channels")
    assert resp.status_code == 200
    data = resp.json()
    assert data["error"] == "no_token"
    assert data["guilds"] == []


def test_channels_returns_voice_channels(client):
    """GET /api/record/channels returns guilds with voice channels only."""
    c, _ = client
    from unittest.mock import AsyncMock, MagicMock, patch
    import os

    guilds_resp = MagicMock()
    guilds_resp.status_code = 200
    guilds_resp.json.return_value = [{"id": "111111111111111111", "name": "D&D Server"}]
    guilds_resp.raise_for_status = MagicMock()

    channels_resp = MagicMock()
    channels_resp.status_code = 200
    channels_resp.json.return_value = [
        {"id": "222222222222222222", "name": "Voice General", "type": 2},
        {"id": "333333333333333333", "name": "#text-channel",  "type": 0},
    ]

    mock_client = AsyncMock()
    mock_client.get = AsyncMock(side_effect=[guilds_resp, channels_resp])
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("wisper_transcribe.web.routes.record.load_config",
               return_value={"discord_bot_token": "Bot.token"}), \
         patch.dict(os.environ, {}, clear=False) as env, \
         patch("httpx.AsyncClient", return_value=mock_client):
        env.pop("DISCORD_BOT_TOKEN", None)
        resp = c.get("/api/record/channels")

    assert resp.status_code == 200
    data = resp.json()
    assert "guilds" in data
    assert len(data["guilds"]) == 1
    assert data["guilds"][0]["name"] == "D&D Server"
    voice = data["guilds"][0]["voice_channels"]
    assert len(voice) == 1          # text channel filtered out
    assert voice[0]["name"] == "Voice General"


def test_channels_invalid_token_returns_error(client):
    """GET /api/record/channels returns {error: invalid_token} on 401 from Discord."""
    c, _ = client
    from unittest.mock import AsyncMock, MagicMock, patch
    import os

    mock_resp = MagicMock()
    mock_resp.status_code = 401

    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=mock_resp)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("wisper_transcribe.web.routes.record.load_config",
               return_value={"discord_bot_token": "bad-token"}), \
         patch.dict(os.environ, {}, clear=False) as env, \
         patch("httpx.AsyncClient", return_value=mock_client):
        env.pop("DISCORD_BOT_TOKEN", None)
        resp = c.get("/api/record/channels")

    assert resp.status_code == 200
    assert resp.json()["error"] == "invalid_token"
    assert resp.json()["guilds"] == []


def test_record_page_renders_channel_picker_and_fallback_inputs(client):
    """The Record page's Discord form renders the guild/voice-channel picker
    (filled from /api/record/channels by record_start.js) while keeping the raw-ID
    inputs the picker writes into, so the start route is unchanged even with
    no token configured (the picker's no-token path falls back to them)."""
    c, _ = client
    resp = c.get("/record")
    assert resp.status_code == 200
    # Picker container + selects.
    assert 'id="discord-picker"' in resp.text
    assert 'id="discord-guild-select"' in resp.text
    assert 'id="discord-channel-select"' in resp.text
    # Raw-ID fallback: the actual form fields, and the toggle.
    assert 'id="discord-manual-ids"' in resp.text
    assert 'id="discord-manual-toggle"' in resp.text
    assert 'name="guild_id"' in resp.text
    assert 'name="voice_channel_id"' in resp.text
    # Populated from the existing channels API.
    from ._page_scripts import PAGES_DIR
    assert "/static/pages/record_start.js" in resp.text
    assert "/api/record/channels" in (PAGES_DIR / "record_start.js").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Live local recording — device enumeration, start/stop-local,
# cross-manager (Discord vs local) mutual exclusion
# ---------------------------------------------------------------------------

def _scripted_local_capture_manager(tmp_path, n_ticks=0):
    """A LocalCaptureManager wired with a scripted, finite (no real audio
    devices, no soundcard import) capture_factory + instant ticker, for
    swapping onto `app.state.local_capture_manager` in tests."""
    from wisper_transcribe.web.local_capture import LocalCaptureManager

    def capture_factory(device_id, samplerate):
        return iter(())  # no blocks -- fine for lifecycle/route tests

    def ticker():
        return iter([None] * n_ticks)

    return LocalCaptureManager(data_dir=tmp_path, capture_factory=capture_factory, ticker=ticker)


def test_devices_endpoint_unavailable_when_soundcard_not_installed(client):
    import sys
    c, _ = client
    with patch.dict(sys.modules, {"soundcard": None}):
        resp = c.get("/api/record/devices")
    assert resp.status_code == 200
    assert resp.json() == {
        "microphones": [],
        "loopbacks": [],
        "available": False,
        "default_microphone_id": "",
        "default_loopback_id": "",
    }


def test_devices_endpoint_returns_enumerated_devices_when_available(client):
    c, _ = client
    fake_result = {
        "microphones": [{"id": "mic1", "name": "Built-in Microphone"}],
        "loopbacks": [{"id": "loop1", "name": "Speakers (loopback)"}],
        "available": True,
    }
    with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
        resp = c.get("/api/record/devices")
    assert resp.status_code == 200
    assert resp.json() == fake_result


def test_start_local_unavailable_when_soundcard_not_installed(client):
    import sys
    c, _ = client
    with patch.dict(sys.modules, {"soundcard": None}):
        resp = c.post("/api/record/start-local", json={"mic_id": "m", "system_id": "s"})
    assert resp.status_code == 503


def test_start_local_missing_ids_returns_400(client):
    c, _ = client
    fake_result = {"microphones": [], "loopbacks": [], "available": True}
    with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
        resp = c.post("/api/record/start-local", json={"mic_id": "", "system_id": "s"})
    assert resp.status_code == 400


def test_start_local_success_creates_local_recording(client):
    c, data_dir = client
    fake_result = {
        "microphones": [{"id": "mic1", "name": "Built-in Microphone"}],
        "loopbacks": [{"id": "loop1", "name": "Speakers (loopback)"}],
        "available": True,
    }
    mgr = _scripted_local_capture_manager(data_dir)
    c.app.state.local_capture_manager = mgr
    try:
        with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
            resp = c.post(
                "/api/record/start-local",
                json={"mic_id": "mic1", "system_id": "loop1", "campaign_slug": None},
            )
        assert resp.status_code == 201
        data = resp.json()
        assert data["status"] == "recording"
        assert data["source"] == "local"
        assert "devices" not in data
    finally:
        mgr.stop_session()


def test_start_local_json_api_accepts_and_trims_name(client):
    c, data_dir = client
    fake_result = {
        "microphones": [{"id": "mic1", "name": "Mic"}],
        "loopbacks": [{"id": "loop1", "name": "Loop"}],
        "available": True,
    }
    mgr = _scripted_local_capture_manager(data_dir)
    c.app.state.local_capture_manager = mgr
    try:
        with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
            resp = c.post(
                "/api/record/start-local",
                json={"mic_id": "mic1", "system_id": "loop1", "name": "  Session 14 — the ambush  "},
            )
        assert resp.status_code == 201
        assert resp.json()["name"] == "Session 14 — the ambush"
    finally:
        mgr.stop_session()


def test_start_local_json_api_blank_name_gets_the_dated_default(client):
    c, data_dir = client
    fake_result = {
        "microphones": [{"id": "mic1", "name": "Mic"}],
        "loopbacks": [{"id": "loop1", "name": "Loop"}],
        "available": True,
    }
    mgr = _scripted_local_capture_manager(data_dir)
    c.app.state.local_capture_manager = mgr
    try:
        with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
            resp = c.post(
                "/api/record/start-local",
                json={"mic_id": "mic1", "system_id": "loop1", "name": "   "},
            )
        assert resp.json()["name"].startswith("Recording 20")
    finally:
        mgr.stop_session()


def test_start_local_html_form_accepts_name(client):
    c, data_dir = client
    fake_result = {
        "microphones": [{"id": "mic1", "name": "Mic"}],
        "loopbacks": [{"id": "loop1", "name": "Loop"}],
        "available": True,
    }
    mgr = _scripted_local_capture_manager(data_dir)
    c.app.state.local_capture_manager = mgr
    try:
        with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
            c.post(
                "/record/start-local",
                data={"mic_id": "mic1", "system_id": "loop1", "name": "Game night"},
            )
        assert mgr.active_recording.name == "Game night"
    finally:
        mgr.stop_session()


def test_start_local_html_form_warns_when_queue_already_busy(client, monkeypatch):
    """When `_start_live_transcription` reports the (single-worker) queue was
    already busy, the route must redirect with a notice instead of silently
    dropping it -- an empty live pane for the whole session otherwise looks
    identical to a broken microphone.

    `_start_live_transcription` itself (real queue-busy detection) is
    covered directly in tests/test_record_live_routes.py; this test only
    checks the route's handling of its return value, so it stubs that
    function rather than fighting this file's autouse
    `_no_live_transcription` fixture (which exists to keep the real
    background worker from loading an actual Whisper model in these tests).
    """
    c, data_dir = client
    fake_result = {
        "microphones": [{"id": "mic1", "name": "Mic"}],
        "loopbacks": [{"id": "loop1", "name": "Loop"}],
        "available": True,
    }
    mgr = _scripted_local_capture_manager(data_dir)
    c.app.state.local_capture_manager = mgr
    monkeypatch.setattr(
        "wisper_transcribe.web.routes.record._start_live_transcription", lambda *a, **kw: True
    )
    try:
        with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
            resp = c.post(
                "/record/start-local",
                data={"mic_id": "mic1", "system_id": "loop1"},
                follow_redirects=False,
            )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/record?error=live_delayed"
    finally:
        mgr.stop_session()


def test_clean_session_name_caps_length():
    from wisper_transcribe.web.routes.record import _MAX_SESSION_NAME_LEN, _clean_session_name

    result = _clean_session_name("x" * 500)
    assert len(result) == _MAX_SESSION_NAME_LEN


def test_clean_session_name_blank_and_whitespace_only_is_none():
    from wisper_transcribe.web.routes.record import _clean_session_name

    assert _clean_session_name("") is None
    assert _clean_session_name("   ") is None


# ---------------------------------------------------------------------------
# POST /record/marker -- "Add marker" button, any active source
# ---------------------------------------------------------------------------

def test_record_marker_no_active_session_returns_400(client):
    c, _ = client
    resp = c.post("/record/marker")
    assert resp.status_code == 400


def test_record_marker_appends_to_active_local_session(client):
    c, data_dir = client
    fake_result = {
        "microphones": [{"id": "mic1", "name": "Mic"}],
        "loopbacks": [{"id": "loop1", "name": "Loop"}],
        "available": True,
    }
    mgr = _scripted_local_capture_manager(data_dir)
    c.app.state.local_capture_manager = mgr
    try:
        with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
            c.post("/api/record/start-local", json={"mic_id": "mic1", "system_id": "loop1"})

        resp = c.post("/record/marker")
        assert resp.status_code == 200
        assert resp.json()["elapsed_s"] >= 0.0

        from wisper_transcribe.recording_manager import load_recordings
        rec_id = mgr.active_recording.id
        loaded = load_recordings(data_dir)
        assert len(loaded[rec_id].markers) == 1
    finally:
        mgr.stop_session()


def test_record_marker_appends_to_active_discord_session(client):
    """Markers aren't local-only -- _current_active_recording resolves
    whichever manager has an active session, so a Discord recording gets
    the same behavior."""
    c, data_dir = client
    from wisper_transcribe.recording_manager import create_recording, load_recordings

    rec = create_recording("VC1", "G1", data_dir=data_dir, source="discord")

    class _FakeBotManager:
        active_recording = rec

    c.app.state.bot_manager = _FakeBotManager()

    resp = c.post("/record/marker")
    assert resp.status_code == 200
    loaded = load_recordings(data_dir)
    assert len(loaded[rec.id].markers) == 1


def test_record_marker_multiple_clicks_each_append(client):
    c, data_dir = client
    fake_result = {
        "microphones": [{"id": "mic1", "name": "Mic"}],
        "loopbacks": [{"id": "loop1", "name": "Loop"}],
        "available": True,
    }
    mgr = _scripted_local_capture_manager(data_dir)
    c.app.state.local_capture_manager = mgr
    try:
        with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
            c.post("/api/record/start-local", json={"mic_id": "mic1", "system_id": "loop1"})

        c.post("/record/marker")
        c.post("/record/marker")
        resp = c.post("/record/marker")
        assert resp.status_code == 200

        from wisper_transcribe.recording_manager import load_recordings
        rec_id = mgr.active_recording.id
        loaded = load_recordings(data_dir)
        assert len(loaded[rec_id].markers) == 3
    finally:
        mgr.stop_session()



def _ticker_markers(html: str) -> list:
    import html as html_mod
    import re

    m = re.search(r'id="live-ticker" data-markers="([^"]*)"', html)
    assert m is not None, "ticker has no data-markers attribute"
    return json.loads(html_mod.unescape(m.group(1)))


def test_record_page_hands_stored_markers_to_the_ticker(client):
    """A reload mid-session puts earlier markers back into the ticker. They
    are read from the database: append_marker never updates the manager's
    in-memory Recording, whose markers list stays empty."""
    c, data_dir = client
    from wisper_transcribe.recording_manager import create_recording

    rec = create_recording("VC1", "G1", data_dir=data_dir, source="discord")

    class _FakeBotManager:
        active_recording = rec

    c.app.state.bot_manager = _FakeBotManager()

    first = c.post("/record/marker").json()["elapsed_s"]
    second = c.post("/record/marker").json()["elapsed_s"]
    assert rec.markers == []

    resp = c.get("/record")
    assert resp.status_code == 200
    stored = _ticker_markers(resp.text)
    assert stored == [round(first, 2), round(second, 2)]
    assert stored[0] <= stored[1]


def test_record_page_ticker_markers_empty_without_markers(client):
    c, data_dir = client
    from wisper_transcribe.recording_manager import create_recording

    rec = create_recording("VC1", "G1", data_dir=data_dir, source="discord")

    class _FakeBotManager:
        active_recording = rec

    c.app.state.bot_manager = _FakeBotManager()

    resp = c.get("/record")
    assert resp.status_code == 200
    assert _ticker_markers(resp.text) == []

def test_stop_local_with_no_active_session_returns_400(client):
    c, data_dir = client
    c.app.state.local_capture_manager = _scripted_local_capture_manager(data_dir)
    resp = c.post("/api/record/stop-local")
    assert resp.status_code == 400


def test_stop_local_stops_active_session(client):
    c, data_dir = client
    fake_result = {
        "microphones": [{"id": "mic1", "name": "Mic"}],
        "loopbacks": [{"id": "loop1", "name": "Loop"}],
        "available": True,
    }
    mgr = _scripted_local_capture_manager(data_dir)
    c.app.state.local_capture_manager = mgr
    with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
        start_resp = c.post("/api/record/start-local", json={"mic_id": "mic1", "system_id": "loop1"})
    assert start_resp.status_code == 201

    stop_resp = c.post("/api/record/stop-local")
    assert stop_resp.status_code == 200
    data = stop_resp.json()
    assert data["status"] == "completed"


def test_start_local_unavailable_when_manager_not_wired(client):
    c, _ = client
    c.app.state.local_capture_manager = None
    resp = c.post("/api/record/start-local", json={"mic_id": "m", "system_id": "s"})
    assert resp.status_code == 503


def test_devices_endpoint_missing_id_field_returns_400(client):
    c, _ = client
    fake_result = {"microphones": [], "loopbacks": [], "available": True}
    with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
        resp = c.post("/api/record/start-local", json={})
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# POST /api/record/switch-device
# ---------------------------------------------------------------------------

def _switch_devices():
    return {
        "microphones": [{"id": "mic1", "name": "Mic"}, {"id": "mic2", "name": "USB Mic"}],
        "loopbacks": [{"id": "loop1", "name": "Loop"}, {"id": "loop2", "name": "Speakers B"}],
        "available": True,
    }


def test_switch_device_requires_an_active_local_session(client):
    c, data_dir = client
    c.app.state.local_capture_manager = _scripted_local_capture_manager(data_dir)
    with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=_switch_devices()):
        resp = c.post("/api/record/switch-device", json={"track": "mic", "device_id": "mic2"})
    assert resp.status_code == 400


def test_switch_device_rejects_an_unknown_device_id(client):
    c, data_dir = client
    mgr = _scripted_local_capture_manager(data_dir)
    c.app.state.local_capture_manager = mgr
    try:
        with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=_switch_devices()):
            c.post("/api/record/start-local", json={"mic_id": "mic1", "system_id": "loop1"})
            resp = c.post("/api/record/switch-device",
                          json={"track": "mic", "device_id": "not-a-device"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "unknown device"
    finally:
        mgr.stop_session()


def test_switch_device_rejects_an_invalid_track(client):
    c, data_dir = client
    mgr = _scripted_local_capture_manager(data_dir)
    c.app.state.local_capture_manager = mgr
    try:
        with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=_switch_devices()):
            c.post("/api/record/start-local", json={"mic_id": "mic1", "system_id": "loop1"})
            resp = c.post("/api/record/switch-device",
                          json={"track": "webcam", "device_id": "mic2"})
        assert resp.status_code == 400
    finally:
        mgr.stop_session()


def test_switch_device_rejects_a_discord_session(client):
    """A Discord session has no local tracks to switch."""
    c, data_dir = client
    from wisper_transcribe.recording_manager import create_recording

    rec = create_recording("VC1", "G1", data_dir=data_dir, source="discord")

    class _FakeBotManager:
        active_recording = rec

    c.app.state.bot_manager = _FakeBotManager()
    resp = c.post("/api/record/switch-device", json={"track": "mic", "device_id": "mic2"})
    # The local manager has no active session, so the route never matches.
    assert resp.status_code == 400
    assert resp.json()["detail"] == "no active local session"


def test_switch_device_switches_and_keeps_the_session_recording(client):
    c, data_dir = client
    mgr = _scripted_local_capture_manager(data_dir)
    c.app.state.local_capture_manager = mgr
    try:
        with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=_switch_devices()):
            c.post("/api/record/start-local", json={"mic_id": "mic1", "system_id": "loop1"})
            resp = c.post("/api/record/switch-device",
                          json={"track": "mic", "device_id": "mic2"})
        assert resp.status_code == 200
        assert resp.json()["status"] == "recording"
        assert mgr.current_device_ids()["mic"] == "mic2"
    finally:
        mgr.stop_session()



def test_cross_manager_local_active_blocks_discord_start(client):
    """A live local session must 409 an attempt to start a Discord session,
    and vice versa (mutual exclusion across managers)."""
    c, data_dir = client
    fake_result = {
        "microphones": [{"id": "mic1", "name": "Mic"}],
        "loopbacks": [{"id": "loop1", "name": "Loop"}],
        "available": True,
    }
    mgr = _scripted_local_capture_manager(data_dir)
    c.app.state.local_capture_manager = mgr
    try:
        with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
            start_resp = c.post("/api/record/start-local", json={"mic_id": "mic1", "system_id": "loop1"})
        assert start_resp.status_code == 201

        resp = c.post("/api/record/start", json={"voice_channel_id": "123", "guild_id": "G1"})
        assert resp.status_code == 409
    finally:
        mgr.stop_session()


def test_cross_manager_discord_active_blocks_local_start(client):
    """A fake "already active" BotManager stands in for the real one here:
    the real BotManager.start_session() launches an async session loop that,
    with no Discord token configured in the test environment, races to
    mark the recording 'failed' almost immediately -- flaky as a setup
    precondition for a check that only cares about `.active_recording`."""
    from wisper_transcribe.recording_manager import create_recording

    c, data_dir = client
    fake_discord_rec = create_recording(voice_channel_id="123", guild_id="G1", data_dir=data_dir)

    class _FakeBotManager:
        active_recording = fake_discord_rec

    c.app.state.bot_manager = _FakeBotManager()

    fake_result = {
        "microphones": [{"id": "mic1", "name": "Mic"}],
        "loopbacks": [{"id": "loop1", "name": "Loop"}],
        "available": True,
    }
    mgr = _scripted_local_capture_manager(data_dir)
    c.app.state.local_capture_manager = mgr
    with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
        resp = c.post("/api/record/start-local", json={"mic_id": "mic1", "system_id": "loop1"})
    assert resp.status_code == 409


def test_current_active_recording_reports_active_local_session(client):
    """_current_active_recording() reports a live local session, not 'idle'.

    Exercised directly against the resolver rather than over a live
    `/record/sse` HTTP stream: that endpoint polls forever
    (`while True: ... await asyncio.sleep(1.0)`), and TestClient's
    synchronous streaming wrapper has no clean way to read "just the first
    event" without risking a hang.
    """
    from wisper_transcribe.web.routes.record import _current_active_recording

    c, data_dir = client
    fake_result = {
        "microphones": [{"id": "mic1", "name": "Mic"}],
        "loopbacks": [{"id": "loop1", "name": "Loop"}],
        "available": True,
    }
    mgr = _scripted_local_capture_manager(data_dir)
    c.app.state.local_capture_manager = mgr
    try:
        with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
            c.post("/api/record/start-local", json={"mic_id": "mic1", "system_id": "loop1"})

        class _FakeRequest:
            app = c.app

        rec = _current_active_recording(_FakeRequest())
        assert rec is not None
        assert rec.status == "recording"
        assert rec.source == "local"
    finally:
        mgr.stop_session()


def test_record_page_shows_local_active_session(client):
    c, data_dir = client
    fake_result = {
        "microphones": [{"id": "mic1", "name": "Mic"}],
        "loopbacks": [{"id": "loop1", "name": "Loop"}],
        "available": True,
    }
    mgr = _scripted_local_capture_manager(data_dir)
    c.app.state.local_capture_manager = mgr
    try:
        with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
            started = c.post("/api/record/start-local",
                             json={"mic_id": "mic1", "system_id": "loop1"}).json()
            resp = c.get("/record")
        assert resp.status_code == 200
        assert started["name"] in resp.text  # the dated default, not "Local capture" or the id
    finally:
        mgr.stop_session()


class _FakeBotManagerWithActiveRecording:
    def __init__(self, recording):
        self.active_recording = recording


def test_record_page_shows_switch_device_panel_for_local_session(client):
    """The active local-session panel offers a per-track device switch, with
    the track's current device pre-selected."""
    c, data_dir = client
    fake_result = _switch_devices()
    mgr = _scripted_local_capture_manager(data_dir)
    c.app.state.local_capture_manager = mgr
    try:
        with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
            c.post("/api/record/start-local", json={"mic_id": "mic1", "system_id": "loop1"})
            resp = c.get("/record")
        assert resp.status_code == 200
        assert 'id="switch-select-mic"' in resp.text
        assert 'id="switch-select-system"' in resp.text
        assert 'id="switch-device-btn"' in resp.text
        assert '<option value="mic1" selected>Mic</option>' in resp.text
        assert '<option value="loop1" selected>Loop</option>' in resp.text
    finally:
        mgr.stop_session()


def test_record_page_hides_switch_device_panel_for_discord_session(client):
    c, data_dir = client
    from wisper_transcribe.recording_manager import create_recording

    rec = create_recording("VC1", "G1", data_dir=data_dir, source="discord")
    c.app.state.bot_manager = _FakeBotManagerWithActiveRecording(rec)

    resp = c.get("/record")
    assert resp.status_code == 200
    assert 'id="switch-select-mic"' not in resp.text
    assert "Switch device" not in resp.text


def test_record_page_hides_speaker_meters_for_local_session(client):
    """A local session's `discord_speakers` dict is never populated (that's
    a Discord-bot-only auto-tag mechanism) -- the 'Voices · live' / 'At the
    table' section, and its 'Participants will appear as they join' promise,
    must not render at all for source == 'local', since it can never have
    anything to show."""
    c, data_dir = client
    fake_result = {
        "microphones": [{"id": "mic1", "name": "Mic"}],
        "loopbacks": [{"id": "loop1", "name": "Loop"}],
        "available": True,
    }
    mgr = _scripted_local_capture_manager(data_dir)
    c.app.state.local_capture_manager = mgr
    try:
        with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
            c.post("/api/record/start-local", json={"mic_id": "mic1", "system_id": "loop1"})
            resp = c.get("/record")
        assert resp.status_code == 200
        assert "At the table" not in resp.text
        assert "No speakers mapped yet" not in resp.text
    finally:
        mgr.stop_session()


def test_record_page_shows_speaker_meters_for_discord_session(client):
    c, data_dir = client
    from wisper_transcribe.recording_manager import create_recording

    rec = create_recording("VC1", "G1", data_dir=data_dir, source="discord")
    c.app.state.bot_manager = _FakeBotManagerWithActiveRecording(rec)

    resp = c.get("/record")
    assert resp.status_code == 200
    assert "At the table" in resp.text
    assert "No speakers mapped yet" in resp.text


def test_record_page_wires_live_ticker_to_recording_live_sse(client):
    """The 'Heard so far' ticker on /record subscribes to the same working
    SSE stream as the recording detail page, not the dead partial_transcript
    event that /record/sse never emits."""
    c, data_dir = client
    fake_result = {
        "microphones": [{"id": "mic1", "name": "Mic"}],
        "loopbacks": [{"id": "loop1", "name": "Loop"}],
        "available": True,
    }
    mgr = _scripted_local_capture_manager(data_dir)
    c.app.state.local_capture_manager = mgr
    try:
        with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
            start_resp = c.post("/api/record/start-local", json={"mic_id": "mic1", "system_id": "loop1"})
            recording_id = start_resp.json()["id"]
            resp = c.get("/record")
        assert resp.status_code == 200
        assert "partial_transcript" not in resp.text
        # extra_scripts nested inside `page` renders twice under extends,
        # opening two EventSource connections.
        assert resp.text.count('src="/static/pages/record_live.js') == 1
        assert resp.text.count(f'data-recording-id="{recording_id}"') == 1
    finally:
        mgr.stop_session()


def test_record_page_extra_scripts_absent_when_idle(client):
    """No active session -- extra_scripts must not render at all (not even
    once), since active_recording is None. Guards against the `{% if %}`
    living outside `{% block extra_scripts %}` in record.html, which Jinja
    ignores for extends-based rendering (the block would render
    unconditionally regardless of the outer if)."""
    c, _ = client
    resp = c.get("/record")
    assert resp.status_code == 200
    assert "record_live.js" not in resp.text


def test_record_page_hides_local_section_when_unavailable(client):
    """No Local card at all when soundcard isn't importable (the default
    in this test environment, but pinned explicitly for determinism)."""
    c, _ = client
    fake_result = {"microphones": [], "loopbacks": [], "available": False}
    with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
        resp = c.get("/record")
    assert resp.status_code == 200
    assert "Start local recording" not in resp.text


def test_record_page_shows_local_section_with_device_options(client):
    c, _ = client
    fake_result = {
        "microphones": [{"id": "mic1", "name": "Built-in Microphone"}],
        "loopbacks": [{"id": "loop1", "name": "Speakers (loopback)"}],
        "available": True,
    }
    with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
        resp = c.get("/record")
    assert resp.status_code == 200
    assert "Start local recording" in resp.text
    assert "Built-in Microphone" in resp.text
    assert "Speakers (loopback)" in resp.text


def test_record_page_preselects_default_mic_and_loopback_device(client):
    """The mic/system dropdowns pre-select the OS's current default devices,
    not just the first option in enumeration order."""
    c, _ = client
    fake_result = {
        "microphones": [
            {"id": "mic1", "name": "Built-in Microphone"},
            {"id": "mic2", "name": "USB Microphone"},
        ],
        "loopbacks": [
            {"id": "loop1", "name": "Speakers A (loopback)"},
            {"id": "loop2", "name": "Speakers B (loopback)"},
        ],
        "available": True,
        "default_microphone_id": "mic2",
        "default_loopback_id": "loop2",
    }
    with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result):
        resp = c.get("/record")
    assert '<option value="mic2" selected>USB Microphone</option>' in resp.text
    assert '<option value="mic1" >Built-in Microphone</option>' in resp.text
    assert '<option value="loop2" selected>Speakers B (loopback)</option>' in resp.text
    assert '<option value="loop1" >Speakers A (loopback)</option>' in resp.text


def test_record_page_hides_who_is_on_each_input_when_no_profiles(client):
    c, _ = client
    fake_result = {"microphones": [], "loopbacks": [], "available": True}
    with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_result), \
         patch("wisper_transcribe.speaker_manager.load_profiles", return_value={}):
        resp = c.get("/record")
    assert 'name="mic_speaker"' not in resp.text
    assert 'name="system_speaker"' not in resp.text


def test_record_page_offers_detect_or_a_person_for_each_input(client):
    from wisper_transcribe.models import SpeakerProfile

    c, data_dir = client
    fake_devices = {"microphones": [], "loopbacks": [], "available": True}
    fake_profile = SpeakerProfile(
        name="brandon", display_name="Brandon", role="player",
        embedding=None, enrolled_date="2026-01-01",
        enrollment_source="test",
    )
    with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_devices), \
         patch("wisper_transcribe.speaker_manager.load_profiles", return_value={"brandon": fake_profile}):
        resp = c.get("/record")
    assert 'name="mic_speaker"' in resp.text
    assert 'name="system_speaker"' in resp.text
    assert resp.text.count('<option value="detect" >Detect voices</option>') == 2
    assert resp.text.count('<option value="profile:brandon" >Brandon</option>') == 2


@pytest.mark.parametrize("cfg, brandon, detect", [
    ({"default_mic_speaker": "profile:brandon"}, 1, 0),
    ({"default_mic_speaker": "detect", "default_system_speaker": "profile:brandon"}, 1, 1),
    # An older config's key applies until a new choice is stored, even a blank one.
    ({"default_mic_profile_key": "brandon"}, 1, 0),
    ({"default_mic_profile_key": "brandon", "default_mic_speaker": ""}, 0, 0),
])
def test_record_page_preselects_who_was_on_each_input(client, cfg, brandon, detect):
    from tests._seed import make_profile

    c, _ = client
    fake_devices = {"microphones": [], "loopbacks": [], "available": True}
    with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_devices), \
         patch("wisper_transcribe.speaker_manager.load_profiles",
               return_value={"brandon": make_profile("brandon", "Brandon")}), \
         patch("wisper_transcribe.web.routes.record.load_config", return_value=cfg):
        resp = c.get("/record")
    assert resp.text.count('<option value="profile:brandon" selected>') == brandon
    assert resp.text.count('<option value="detect" selected>') == detect


def test_start_local_remembers_who_is_on_each_input(client):
    """Both start routes store the choices as the next defaults."""
    c, data_dir = client
    fake_devices = {
        "microphones": [{"id": "mic1", "name": "Mic"}],
        "loopbacks": [{"id": "loop1", "name": "Loop"}],
        "available": True,
    }
    mgr = _scripted_local_capture_manager(data_dir)
    c.app.state.local_capture_manager = mgr
    try:
        with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_devices):
            resp = c.post(
                "/api/record/start-local",
                json={"mic_id": "mic1", "system_id": "loop1",
                      "mic_speaker": "detect", "system_speaker": "profile:brandon"},
            )
        assert resp.status_code == 201
    finally:
        mgr.stop_session()

    from wisper_transcribe.config import load_config
    cfg = load_config()
    assert cfg["default_mic_speaker"] == "detect"
    assert cfg["default_system_speaker"] == "profile:brandon"

    try:
        with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_devices):
            c.post("/record/start-local", data={
                "mic_id": "mic1", "system_id": "loop1",
                "mic_speaker": "profile:brandon", "system_speaker": "detect"})
    finally:
        mgr.stop_session()
    cfg = load_config()
    assert cfg["default_mic_speaker"] == "profile:brandon"
    assert cfg["default_system_speaker"] == "detect"


@pytest.mark.parametrize("path, body", [("/api/record/start-local", "json"), ("/record/start-local", "data")])
def test_start_local_passes_who_is_on_each_input_to_the_live_job(client, monkeypatch, path, body):
    c, data_dir = client
    fake_devices = {
        "microphones": [{"id": "mic1", "name": "Mic"}],
        "loopbacks": [{"id": "loop1", "name": "Loop"}],
        "available": True,
    }
    from unittest.mock import MagicMock

    start = MagicMock(return_value=False)
    monkeypatch.setattr("wisper_transcribe.web.routes.record._start_live_transcription", start)
    mgr = _scripted_local_capture_manager(data_dir)
    c.app.state.local_capture_manager = mgr
    try:
        with patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=fake_devices):
            c.post(path, **{body: {"mic_id": "mic1", "system_id": "loop1",
                                   "mic_speaker": "detect", "system_speaker": "profile:bob"}})
    finally:
        mgr.stop_session()
    assert start.call_args.kwargs == {"mic_speaker": "detect", "system_speaker": "profile:bob"}


def test_recordings_list_shows_local_badge(client):
    from wisper_transcribe.recording_manager import create_recording

    c, data_dir = client
    create_recording(
        voice_channel_id="", guild_id="", data_dir=data_dir, source="local",
    )
    resp = c.get("/recordings")
    assert resp.status_code == 200
    assert "LOCAL" in resp.text


def test_recording_detail_shows_local_badge_not_device_names(client):
    """The detail page marks a local session but no longer shows device names
    (schema v13)."""
    from wisper_transcribe.recording_manager import create_recording

    c, data_dir = client
    rec = create_recording(voice_channel_id="", guild_id="", data_dir=data_dir, source="local")
    resp = c.get(f"/recordings/{rec.id}")
    assert resp.status_code == 200
    assert "LOCAL" in resp.text
    assert "mic:" not in resp.text
    assert "sys:" not in resp.text


def test_recording_detail_shows_live_pane_for_active_local_session(client):
    from wisper_transcribe.recording_manager import create_recording

    c, data_dir = client
    rec = create_recording(voice_channel_id="", guild_id="", data_dir=data_dir, source="local")
    resp = c.get(f"/recordings/{rec.id}")
    assert resp.status_code == 200
    assert "live-transcript" in resp.text
    # extra_scripts nested inside `page` renders twice under extends,
    # opening two EventSource connections; script_dataset() needs exactly one tag.
    from ._page_scripts import script_dataset
    assert script_dataset(resp.text, "recording_detail.js") == {"recordingId": rec.id}


def test_recording_detail_hides_live_pane_when_completed(client):
    from wisper_transcribe.recording_manager import create_recording, update_recording_status

    c, data_dir = client
    rec = create_recording(voice_channel_id="", guild_id="", data_dir=data_dir, source="local")
    update_recording_status(rec.id, "completed", data_dir)
    resp = c.get(f"/recordings/{rec.id}")
    assert resp.status_code == 200
    assert "live-transcript" not in resp.text


def test_recording_detail_shows_live_pane_for_discord_source(client):
    """Discord sessions have a live preview too (web/discord_live.py)."""
    from wisper_transcribe.recording_manager import create_recording

    c, data_dir = client
    rec = create_recording(voice_channel_id="VC1", guild_id="G1", data_dir=data_dir)
    assert rec.source == "discord"
    resp = c.get(f"/recordings/{rec.id}")
    assert resp.status_code == 200
    assert "live-transcript" in resp.text


def test_recording_detail_invalid_id_returns_400(client):
    c, _ = client
    resp = c.get("/api/recordings/../evil")
    assert resp.status_code in (400, 404)


def test_recording_detail_null_byte_returns_400(client):
    from urllib.parse import quote
    c, _ = client
    resp = c.get(f"/api/recordings/{quote('some%00name')}")
    assert resp.status_code in (400, 404)


def test_server_json_written_on_lifespan_startup(tmp_path):
    with patch("wisper_transcribe.config.get_data_dir", return_value=tmp_path):
        import os
        os.environ["WISPER_BIND"] = "127.0.0.1:9999"
        from wisper_transcribe.web.app import create_app
        test_app = create_app()
        with TestClient(test_app):
            sj = tmp_path / "server.json"
            assert sj.exists(), "server.json should be written during lifespan startup"
            data = json.loads(sj.read_text())
            assert data["url"] == "http://127.0.0.1:9999"
    # cleanup env
    os.environ.pop("WISPER_BIND", None)


def test_server_json_deleted_on_lifespan_shutdown(tmp_path):
    with patch("wisper_transcribe.config.get_data_dir", return_value=tmp_path):
        from wisper_transcribe.web.app import create_app
        test_app = create_app()
        with TestClient(test_app):
            pass  # exits context manager = shutdown
        sj = tmp_path / "server.json"
        assert not sj.exists(), "server.json should be deleted after lifespan shutdown"


# ---------------------------------------------------------------------------
# HTML routes
# ---------------------------------------------------------------------------

def test_record_page_returns_200(client):
    c, _ = client
    resp = c.get("/record")
    assert resp.status_code == 200
    assert "Record" in resp.text


def test_recordings_list_returns_200_empty(client):
    c, _ = client
    resp = c.get("/recordings")
    assert resp.status_code == 200
    assert "Recordings" in resp.text
    assert "No recordings yet" in resp.text


def test_recordings_list_groups_by_campaign(client):
    c, tmp_path = client
    from wisper_transcribe.campaign_manager import create_campaign
    from wisper_transcribe.recording_manager import create_recording, update_recording_status
    create_campaign("Test Campaign", data_dir=tmp_path)
    rec = create_recording("VC1", "G1", campaign_slug="test-campaign", data_dir=tmp_path)
    update_recording_status(rec.id, "completed", data_dir=tmp_path)
    resp = c.get("/recordings")
    assert resp.status_code == 200
    assert "Test Campaign" in resp.text
    assert rec.id[:8] in resp.text


def test_recordings_list_handles_null_started_at(client):
    """Sorting used `r.started_at or r.started_at`, a no-op
    that raises TypeError (None vs datetime comparison) as soon as any
    recording has started_at=None, 500ing the whole /recordings page."""
    c, tmp_path = client
    import sqlite3
    from wisper_transcribe.recording_manager import create_recording, save_recording

    rec_with_time = create_recording("VC1", "G1", data_dir=tmp_path)
    rec_no_time = create_recording("VC2", "G1", data_dir=tmp_path)
    rec_no_time.started_at = None
    # The schema rejects a recording without a start time.
    with pytest.raises(sqlite3.IntegrityError):
        save_recording(rec_no_time, data_dir=tmp_path)

    resp = c.get("/recordings")
    assert resp.status_code == 200
    assert rec_with_time.name in resp.text


def test_recording_detail_returns_200(client):
    c, tmp_path = client
    from wisper_transcribe.recording_manager import create_recording
    rec = create_recording("VC1", "G1", data_dir=tmp_path)
    resp = c.get(f"/recordings/{rec.id}")
    assert resp.status_code == 200
    assert rec.id in resp.text


def test_recording_detail_shows_retranscribe_button_when_transcribed(client):
    """The Re-transcribe button appears when status is 'transcribed'."""
    c, tmp_path = client
    from wisper_transcribe.path_utils import get_output_dir
    from wisper_transcribe.recording_manager import link_transcript
    from ._seed import seed_recording

    rec = seed_recording(tmp_path)
    md = get_output_dir() / f"{rec.id}.md"
    md.write_text("x", encoding="utf-8")
    from wisper_transcribe import transcript_store
    tid = transcript_store.register(md, origin="job")
    link_transcript(rec.id, tid, tmp_path)   # "transcribed" = has a transcript
    resp = c.get(f"/recordings/{rec.id}")
    assert resp.status_code == 200
    assert "Re-transcribe" in resp.text


def test_recording_detail_no_retranscribe_button_when_completed(client):
    """The Re-transcribe button does NOT appear for a plain 'completed' recording."""
    c, tmp_path = client
    from wisper_transcribe.recording_manager import create_recording, save_recording
    rec = create_recording("VC1", "G1", data_dir=tmp_path)
    rec.status = "completed"
    save_recording(rec, tmp_path)
    resp = c.get(f"/recordings/{rec.id}")
    assert resp.status_code == 200
    assert "Re-transcribe" not in resp.text


def test_recording_detail_shows_duration(client):
    """The status strip shows elapsed duration between started_at and ended_at."""
    from datetime import timedelta
    from wisper_transcribe.recording_manager import create_recording, save_recording

    c, tmp_path = client
    rec = create_recording("VC1", "G1", data_dir=tmp_path)
    rec.status = "completed"
    rec.ended_at = rec.started_at.astimezone(UTC) + timedelta(minutes=1, seconds=57)
    save_recording(rec, tmp_path)
    resp = c.get(f"/recordings/{rec.id}")
    assert resp.status_code == 200
    assert "0:01:57" in resp.text


def test_recording_detail_duration_dash_when_not_ended(client):
    """No `ended_at` yet (still recording) shows a dash, not a bogus duration."""
    from wisper_transcribe.recording_manager import create_recording

    c, tmp_path = client
    rec = create_recording("VC1", "G1", data_dir=tmp_path)
    resp = c.get(f"/recordings/{rec.id}")
    assert resp.status_code == 200
    assert "Duration" in resp.text


def test_recording_detail_shows_markers(client):
    from wisper_transcribe.recording_manager import append_marker, create_recording

    c, tmp_path = client
    rec = create_recording("VC1", "G1", data_dir=tmp_path)
    append_marker(rec.id, tmp_path)

    resp = c.get(f"/recordings/{rec.id}")
    assert resp.status_code == 200
    assert "Flagged" in resp.text  # section-kicker, only rendered inside the {% if recording.markers %} block


def test_recording_detail_omits_markers_section_when_none(client):
    from wisper_transcribe.recording_manager import create_recording

    c, tmp_path = client
    rec = create_recording("VC1", "G1", data_dir=tmp_path)

    resp = c.get(f"/recordings/{rec.id}")
    assert resp.status_code == 200
    assert "Flagged" not in resp.text


# ---------------------------------------------------------------------------
# Persisted live-transcript draft on the recording detail page -- survives
# past the session ending (live_transcript.md is never cleaned up), shown
# until an actual Transcribe job sets transcript_path.
# ---------------------------------------------------------------------------

def _write_live_transcript(tmp_path, rec_id, body):
    live_dir = tmp_path / "recordings" / rec_id
    live_dir.mkdir(parents=True, exist_ok=True)
    (live_dir / "live_transcript.md").write_text(body, encoding="utf-8")


def test_recording_detail_shows_persisted_live_draft_after_stop(client):
    from wisper_transcribe.recording_manager import create_recording, save_recording

    c, tmp_path = client
    rec = create_recording("", "", data_dir=tmp_path, source="local")
    rec.status = "completed"
    save_recording(rec, tmp_path)
    _write_live_transcript(
        tmp_path, rec.id,
        "# Live transcript\n\n**You** *(1.0s)*: hello from disk\n\n**Other** *(3.0s)*: hi there\n\n",
    )

    resp = c.get(f"/recordings/{rec.id}")
    assert resp.status_code == 200
    assert "hello from disk" in resp.text
    assert "hi there" in resp.text
    assert "Saved" in resp.text  # section-kicker for the static-draft branch


def test_recording_detail_omits_draft_once_transcribed(client):
    """Once a real transcript exists, the draft must not still show --
    "only overwrite it if I do a full transcribe job" means the real
    transcript wins, not that both coexist."""
    from wisper_transcribe.recording_manager import create_recording, save_recording

    c, tmp_path = client
    rec = create_recording("", "", data_dir=tmp_path, source="local")
    rec.status = "transcribed"
    rec.transcript_path = tmp_path / "output" / f"{rec.id}.md"
    save_recording(rec, tmp_path)
    _write_live_transcript(tmp_path, rec.id, "# Live transcript\n\n**You** *(1.0s)*: hello from disk\n\n")

    resp = c.get(f"/recordings/{rec.id}")
    assert resp.status_code == 200
    assert "hello from disk" not in resp.text


def test_recording_detail_omits_draft_when_no_file_on_disk(client):
    from wisper_transcribe.recording_manager import create_recording, save_recording

    c, tmp_path = client
    rec = create_recording("", "", data_dir=tmp_path, source="local")
    rec.status = "completed"
    save_recording(rec, tmp_path)

    resp = c.get(f"/recordings/{rec.id}")
    assert resp.status_code == 200
    assert "Saved" not in resp.text


def test_recording_detail_shows_draft_for_discord_source(client):
    from wisper_transcribe.recording_manager import create_recording, save_recording

    c, tmp_path = client
    rec = create_recording("VC1", "G1", data_dir=tmp_path, source="discord")
    rec.status = "completed"
    save_recording(rec, tmp_path)
    _write_live_transcript(tmp_path, rec.id, "# Live transcript\n\n**You** *(1.0s)*: hello from disk\n\n")

    resp = c.get(f"/recordings/{rec.id}")
    assert resp.status_code == 200
    assert "hello from disk" in resp.text


def test_recording_detail_active_session_uses_live_pane_not_static_draft(client):
    """While still recording/degraded, the SSE-driven pane owns the view
    -- the static server-rendered draft must not also appear."""
    from wisper_transcribe.recording_manager import create_recording

    c, tmp_path = client
    rec = create_recording("", "", data_dir=tmp_path, source="local")  # status defaults to "recording"
    _write_live_transcript(tmp_path, rec.id, "# Live transcript\n\n**You** *(1.0s)*: hello from disk\n\n")

    resp = c.get(f"/recordings/{rec.id}")
    assert resp.status_code == 200
    assert "hello from disk" not in resp.text
    assert "Waiting for speech" in resp.text  # the SSE pane's placeholder


def test_recording_detail_unknown_id_redirects(client):
    c, _ = client
    import uuid
    unknown_id = str(uuid.uuid4())
    resp = c.get(f"/recordings/{unknown_id}", follow_redirects=False)
    assert resp.status_code == 303
    assert "/recordings" in resp.headers["location"]


def test_recording_delete_removes_entry(client):
    c, tmp_path = client
    from wisper_transcribe.recording_manager import create_recording, load_recordings
    rec = create_recording("VC1", "G1", data_dir=tmp_path)
    _stop(rec, tmp_path)
    resp = c.post(f"/recordings/{rec.id}/delete", follow_redirects=False)
    assert resp.status_code == 303
    assert load_recordings(tmp_path).get(rec.id) is None


def _make_transcribed_recording_with_files(tmp_path):
    """Build a "transcribed" local Recording with a full real-looking file
    footprint on disk: the recordings/<id>/ directory (audio) plus the
    output/ files a transcription job produces (.md, .summary.md, the
    _diar.json enrollment sidecar + the audio copy it references, and an
    excerpt clip). Used to verify delete actually purges all of it."""
    from wisper_transcribe.recording_manager import create_recording, save_recording

    rec = create_recording("", "", data_dir=tmp_path, source="local")
    rec.status = "transcribed"

    rec_dir = tmp_path / "recordings" / rec.id
    rec_dir.mkdir(parents=True, exist_ok=True)
    (rec_dir / "combined.wav").write_bytes(b"fake")
    (rec_dir / "metadata.json").write_text("{}", encoding="utf-8")

    out_dir = tmp_path / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / f"{rec.id}.md"
    md_path.write_text("# transcript", encoding="utf-8")
    from wisper_transcribe import transcript_store
    rec.transcript_id = transcript_store.register(md_path, origin="reconcile")
    summary_path = out_dir / f"{rec.id}.summary.md"
    summary_path.write_text("# summary", encoding="utf-8")
    audio_path = out_dir / f"{rec.id}.wav"
    audio_path.write_bytes(b"fake")
    diar_path = out_dir / f"{rec.id}_diar.json"
    diar_path.write_text(json.dumps({"input_path": str(audio_path)}), encoding="utf-8")
    excerpt_path = out_dir / f"{rec.id}_excerpt_1.mp3"
    excerpt_path.write_bytes(b"fake")

    rec.transcript_path = md_path
    save_recording(rec, tmp_path)

    return rec, {
        "rec_dir": rec_dir, "md_path": md_path, "summary_path": summary_path,
        "audio_path": audio_path, "diar_path": diar_path, "excerpt_path": excerpt_path,
    }


def test_purge_recording_files_refuses_active_session(client):
    """_purge_recording_files no-ops for an active session: the capture
    thread still holds file handles in recordings/<id>/."""
    from wisper_transcribe.web.routes.record import _purge_recording_files

    c, tmp_path = client
    rec, paths = _make_transcribed_recording_with_files(tmp_path)
    rec.status = "recording"

    _purge_recording_files(rec, tmp_path)

    assert paths["rec_dir"].exists()
    assert paths["md_path"].exists()


def test_recording_delete_purges_files_from_disk(client):
    """The delete route purges the recording's files — recordings/<id>/ and
    the transcript's output files — not just the index entry."""
    c, tmp_path = client
    rec, paths = _make_transcribed_recording_with_files(tmp_path)

    resp = c.post(f"/recordings/{rec.id}/delete", follow_redirects=False)
    assert resp.status_code == 303

    assert not paths["rec_dir"].exists()
    assert not paths["md_path"].exists()
    assert not paths["summary_path"].exists()
    assert not paths["audio_path"].exists()
    assert not paths["diar_path"].exists()
    assert not paths["excerpt_path"].exists()


def test_api_recording_delete_purges_files_from_disk(client):
    """The bare API defaults to index-only (no confirm() dialog sits in
    front of it) -- `?purge=true` is required to also delete files, and is
    what `wisper record delete` (CLI) passes explicitly."""
    c, tmp_path = client
    rec, paths = _make_transcribed_recording_with_files(tmp_path)

    resp = c.post(f"/api/recordings/{rec.id}/delete?purge=true")
    assert resp.status_code == 200
    assert resp.json() == {"id": rec.id, "deleted": True, "purged": True}

    assert not paths["rec_dir"].exists()
    assert not paths["md_path"].exists()


def test_api_recording_delete_defaults_to_index_only_without_purge_param(client):
    c, tmp_path = client
    rec, paths = _make_transcribed_recording_with_files(tmp_path)

    resp = c.post(f"/api/recordings/{rec.id}/delete")
    assert resp.status_code == 200
    assert resp.json()["purged"] is False

    assert paths["rec_dir"].exists()
    assert paths["md_path"].exists()


def test_recordings_bulk_delete_removes_multiple_and_purges_files(client):
    c, tmp_path = client
    from wisper_transcribe.recording_manager import load_recordings

    rec1, paths1 = _make_transcribed_recording_with_files(tmp_path)
    rec2, paths2 = _make_transcribed_recording_with_files(tmp_path)

    resp = c.post(
        "/recordings/bulk-delete",
        data={"recording_ids": [rec1.id, rec2.id]},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/recordings"

    loaded = load_recordings(tmp_path)
    assert rec1.id not in loaded
    assert rec2.id not in loaded
    assert not paths1["rec_dir"].exists()
    assert not paths2["rec_dir"].exists()
    assert not paths1["md_path"].exists()
    assert not paths2["md_path"].exists()


def test_recordings_bulk_delete_skips_invalid_and_unknown_ids(client):
    """A path-traversal-shaped id or an id for a recording that no longer
    exists must not abort the rest of the batch."""
    c, tmp_path = client
    import uuid

    from wisper_transcribe.recording_manager import create_recording, load_recordings, save_recording

    rec = create_recording("", "", data_dir=tmp_path, source="local")
    save_recording(rec, tmp_path)
    _stop(rec, tmp_path)

    resp = c.post(
        "/recordings/bulk-delete",
        data={"recording_ids": [rec.id, "../evil", str(uuid.uuid4())]},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert rec.id not in load_recordings(tmp_path)


def test_recordings_bulk_delete_empty_selection_is_noop(client):
    c, tmp_path = client
    from wisper_transcribe.recording_manager import create_recording, load_recordings, save_recording

    rec = create_recording("", "", data_dir=tmp_path, source="local")
    save_recording(rec, tmp_path)

    resp = c.post("/recordings/bulk-delete", data={}, follow_redirects=False)
    assert resp.status_code == 303
    assert rec.id in load_recordings(tmp_path)


def test_recordings_list_renders_bulk_select_checkboxes(client):
    from wisper_transcribe.recording_manager import create_recording, save_recording

    c, tmp_path = client
    rec = create_recording("", "", data_dir=tmp_path, source="local")
    rec.status = "completed"
    save_recording(rec, tmp_path)
    resp = c.get("/recordings")
    assert resp.status_code == 200
    assert 'class="recording-select"' in resp.text
    assert 'id="select-all-recordings"' in resp.text
    assert 'action="/recordings/bulk-delete"' in resp.text


def test_recording_live_streams_end_event_when_no_live_job(client):
    """GET /recordings/{id}/live is now a real SSE endpoint. A
    recording with no active JOB_LIVE session (never started local live
    transcription) just gets an immediate 'end' event and no snapshot
    (no live_transcript.md on disk) -- see tests/test_record_live_routes.py
    for the live-job-wired cases."""
    c, tmp_path = client
    from wisper_transcribe.recording_manager import create_recording
    rec = create_recording("VC1", "G1", data_dir=tmp_path)
    with c.stream("GET", f"/recordings/{rec.id}/live") as resp:
        assert resp.status_code == 200
        body = "".join(resp.iter_text())
    assert "event: end" in body


def test_recording_live_invalid_id_returns_400(client):
    c, _ = client
    resp = c.get("/recordings/../evil/live")
    assert resp.status_code in (400, 404)


# ---------------------------------------------------------------------------
# Enrollment routes
# ---------------------------------------------------------------------------

def test_enroll_unknown_speaker_enqueues_job(client):
    """POST /recordings/{id}/enroll enqueues a JOB_ENROLL job (mode
    "recording") with the validated parameters and redirects to the job
    page. The runner itself is tested in test_web_jobs.py."""
    from unittest.mock import patch

    from wisper_transcribe.recording_manager import create_recording, save_recording
    from wisper_transcribe.web.jobs import JOB_ENROLL

    c, tmp_path = client
    rec = create_recording("VC1", "G1", data_dir=tmp_path)
    rec.unbound_speakers = ["999999999999999999"]
    rec.discord_speakers["999999999999999999"] = ""
    save_recording(rec, tmp_path)
    (tmp_path / "recordings" / rec.id / "per-user" / "999999999999999999").mkdir(parents=True)

    # Neutralise the runner so the live worker (this fixture runs the app
    # lifespan) can't race the assertions below.
    with patch("wisper_transcribe.web.jobs.queue.run_enroll_job", lambda job, worker: None):
        resp = c.post(
            f"/recordings/{rec.id}/enroll",
            data={"discord_user_id": "999999999999999999", "profile_name": "Bob"},
            follow_redirects=False,
        )

        assert resp.status_code == 303
        location = resp.headers["location"]
        assert location.startswith("/transcribe/jobs/")

        queue = c.app.state.job_queue
        job_id = location.rsplit("/", 1)[-1]
        job = queue.get(job_id)
        assert job is not None
        assert job.job_type == JOB_ENROLL
        assert job.enroll_mode == "recording"
        assert job.enroll_params["recording_id"] == rec.id
        assert job.enroll_params["discord_uid"] == "999999999999999999"
        assert job.enroll_params["profile_key"] == "bob"
        assert job.enroll_params["per_user_dir"].endswith("999999999999999999")


def test_enroll_with_a_missing_per_user_dir_redirects_with_no_audio(client):
    """A trimmed or missing per-user track can't be enrolled from."""
    from unittest.mock import patch

    from wisper_transcribe.recording_manager import create_recording, save_recording
    from wisper_transcribe.web.jobs import JobQueue

    c, tmp_path = client
    rec = create_recording("VC1", "G1", data_dir=tmp_path)
    rec.unbound_speakers = ["999999999999999999"]
    rec.discord_speakers["999999999999999999"] = ""
    save_recording(rec, tmp_path)

    with patch.object(JobQueue, "submit_recording_enroll") as submit:
        resp = c.post(
            f"/recordings/{rec.id}/enroll",
            data={"discord_user_id": "999999999999999999", "profile_name": "Bob"},
            follow_redirects=False,
        )

    assert resp.status_code == 303
    assert resp.headers["location"] == f"/recordings/{rec.id}?error=no_audio"
    submit.assert_not_called()


def test_enroll_unknown_speaker_invalid_id_returns_400(client):
    """POST /recordings/{id}/enroll with a non-numeric discord_user_id returns 400."""
    from wisper_transcribe.recording_manager import create_recording

    c, tmp_path = client
    rec = create_recording("VC1", "G1", data_dir=tmp_path)
    resp = c.post(
        f"/recordings/{rec.id}/enroll",
        data={"discord_user_id": "not-a-snowflake", "profile_name": "Bob"},
    )
    assert resp.status_code == 400


def test_enroll_already_bound_speaker_returns_409(client):
    """POST /recordings/{id}/enroll for a user not in unbound_speakers returns 409."""
    from wisper_transcribe.recording_manager import create_recording

    c, tmp_path = client
    rec = create_recording("VC1", "G1", data_dir=tmp_path)
    # User never added to unbound_speakers
    resp = c.post(
        f"/recordings/{rec.id}/enroll",
        data={"discord_user_id": "999999999999999999", "profile_name": "Bob"},
    )
    assert resp.status_code == 409


# ---------------------------------------------------------------------------
# Transcribe hand-off
# ---------------------------------------------------------------------------


def _queue_fake_job(queue, fake_job):
    """Stand-in for JobQueue.submit that still registers the job, so the
    recording's derived status and job link see it."""
    def _submit(input_path, **kwargs):
        fake_job.recording_id = kwargs.get("recording_id")
        fake_job.job_type = "transcription"
        queue._jobs[fake_job.id] = fake_job
        from wisper_transcribe import job_history
        job_history.record(fake_job)
        return fake_job
    return _submit


def test_transcribe_recording_handoff(client):
    """POST /recordings/{id}/transcribe queues a transcription job and updates status."""
    from wisper_transcribe.recording_manager import (
        create_recording,
        load_recordings,
        save_recording,
    )

    c, tmp_path = client
    from wisper_transcribe.campaign_manager import create_campaign
    create_campaign("My Game", data_dir=tmp_path)
    rec = create_recording("VC1", "G1", campaign_slug="my-game", data_dir=tmp_path)

    # Simulate a completed recording with a combined.wav on disk
    combined = tmp_path / "recordings" / rec.id / "combined.wav"
    combined.parent.mkdir(parents=True, exist_ok=True)
    combined.write_bytes(b"fake wav data")
    rec.combined_path = combined
    rec.status = "completed"
    save_recording(rec, tmp_path)

    # Mock job_queue.submit to avoid real transcription on fake audio
    from wisper_transcribe.web.jobs import Job as JobCls
    import uuid as _uuid
    fake_job = JobCls(
        id=str(_uuid.uuid4()),
        status="pending",
        created_at=rec.started_at,
        input_path=str(tmp_path / "recordings" / rec.id / "combined.wav"),
        kwargs={},
        name=rec.id,
    )
    queue = c.app.state.job_queue
    with patch.object(queue, "submit", side_effect=_queue_fake_job(queue, fake_job)) as mock_submit:
        resp = c.post(f"/recordings/{rec.id}/transcribe", follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == f"/transcribe/jobs/{fake_job.id}"

    loaded = load_recordings(tmp_path)[rec.id]
    assert loaded.status == "transcribing"
    assert loaded.job_id is not None
    assert loaded.job_id == fake_job.id

    # The job reads combined.wav in place: nothing is copied into the output dir.
    assert not list((tmp_path / "output").glob("*.wav"))
    mock_submit.assert_called_once()
    assert mock_submit.call_args.args[0] == str(combined)
    # Unnamed at Start: named after its campaign and the date, never the id.
    local = rec.started_at.astimezone()
    assert mock_submit.call_args.kwargs["original_stem"] == f"My Game {local:%Y-%m-%d}"
    assert mock_submit.call_args.kwargs["source_name"] == rec.name
    assert combined.exists()


def _named_recording(tmp_path, name):
    from ._seed import seed_recording

    return seed_recording(tmp_path, name=name)


@pytest.mark.parametrize("name, stem", [
    ("Session 7", "Session 7"),
    ("Session 14 — the ambush", "Session 14 — the ambush"),
    ("Ep 3: Ambush/Fight?", "Ep 3- Ambush-Fight-"),
    ("  ..hidden  ", "hidden"),
    ("con", "con_"),
])
def test_recording_transcript_is_named_after_the_session(client, name, stem):
    """The first transcript of a recording takes the session name typed at
    Start (repaired into a valid file name), so the campaign thread shows it."""
    c, tmp_path = client
    rec = _named_recording(tmp_path, name)
    call = _hand_off(c, tmp_path, rec)
    assert call.kwargs["original_stem"] == stem
    assert call.kwargs["title"] == name


def test_recording_transcript_name_avoids_an_existing_session(client):
    from wisper_transcribe import transcript_store
    from wisper_transcribe.path_utils import get_output_dir

    c, tmp_path = client
    out = get_output_dir()
    out.mkdir(parents=True, exist_ok=True)
    other = out / "Session 7.md"
    other.write_text("someone else's session", encoding="utf-8")
    transcript_store.register(other, origin="job")
    rec = _named_recording(tmp_path, "Session 7")

    call = _hand_off(c, tmp_path, rec)
    assert call.kwargs["original_stem"] == "Session 7 (2)"
    # overwrite=True therefore can't clobber the other session.
    job = _run_handed_off_job(call, out)
    assert job.status == "completed"
    assert other.read_text(encoding="utf-8") == "someone else's session"


def test_recording_transcript_name_avoids_a_queued_job(client):
    c, tmp_path = client
    rec = _named_recording(tmp_path, "Session 7")
    with patch.object(c.app.state.job_queue, "queued_stems", return_value={"Session 7"}):
        call = _hand_off(c, tmp_path, rec)
    assert call.kwargs["original_stem"] == "Session 7 (2)"


def test_recording_transcript_name_with_nothing_usable_falls_back_to_the_date(client):
    c, tmp_path = client
    rec = _named_recording(tmp_path, " ... ")
    call = _hand_off(c, tmp_path, rec)
    assert call.kwargs["original_stem"].startswith("Recording ")


def _hand_off(c, tmp_path, rec):
    """POST the hand-off with submit mocked; returns (args, kwargs) it received."""
    from wisper_transcribe.web.jobs import Job as JobCls
    import uuid as _uuid

    fake_job = JobCls(
        id=str(_uuid.uuid4()), status="pending", created_at=rec.started_at,
        input_path=str(tmp_path / "recordings" / rec.id / "combined.wav"), kwargs={}, name=rec.id,
    )
    with patch.object(c.app.state.job_queue, "submit", return_value=fake_job) as mock_submit:
        c.post(f"/recordings/{rec.id}/transcribe", follow_redirects=False)
    mock_submit.assert_called_once()
    return mock_submit.call_args


def _run_handed_off_job(call, out_dir, *, fail=False):
    """Run the job a hand-off submitted on a fresh queue, with process_file
    mocked to write what the pipeline writes."""
    from wisper_transcribe import transcript_store
    from wisper_transcribe.web.jobs import JobQueue

    def _process(path, _result_store=None, job_id=None, **kwargs):
        if fail:
            raise RuntimeError("boom")
        md = out_dir / (kwargs["output_stem"] + ".md")
        md.write_text("# t", encoding="utf-8")
        transcript_store.register(md, origin="job")
        return md

    queue = JobQueue()
    job = queue.submit(*call.args, **call.kwargs)
    with patch("wisper_transcribe.web.jobs.transcription.process_file", side_effect=_process):
        try:
            queue._run_job(job)
        except RuntimeError:
            pass
    return job


def test_combined_wav_survives_a_finished_and_a_failed_job(client):
    """The hand-off job reads combined.wav in place; nothing it does deletes it."""
    from wisper_transcribe.path_utils import get_output_dir

    from ._seed import seed_recording

    c, tmp_path = client
    rec = seed_recording(tmp_path)
    call = _hand_off(c, tmp_path, rec)
    combined = rec.combined_path

    ok = _run_handed_off_job(call, get_output_dir())
    assert ok.status == "completed" and combined.exists()

    bad = _run_handed_off_job(call, get_output_dir(), fail=True)
    assert bad.status == "failed" and combined.exists()


def test_retranscribe_after_rename_replaces_the_renamed_transcript(client):
    """Re-transcribing writes to the transcript's current name, so there's
    still exactly one transcript for the recording and nothing under <id>."""
    from wisper_transcribe import transcript_store
    from wisper_transcribe.campaign_manager import (
        create_campaign, get_transcripts_for_campaign,
    )
    from wisper_transcribe.path_utils import get_output_dir
    from wisper_transcribe.recording_manager import link_transcript, load_recording

    from ._seed import assign_campaign, seed_recording

    c, tmp_path = client
    create_campaign("My Game", data_dir=tmp_path)
    rec = seed_recording(tmp_path)
    out = get_output_dir()
    out.mkdir(parents=True, exist_ok=True)
    renamed = out / "Session 14.md"
    renamed.write_text("old", encoding="utf-8")
    tid = transcript_store.register(renamed, origin="job")
    assign_campaign(tid, "my-game", data_dir=tmp_path)
    link_transcript(rec.id, tid, tmp_path)

    call = _hand_off(c, tmp_path, rec)
    assert call.kwargs["original_stem"] == "Session 14"
    assert call.kwargs["overwrite"] is True

    job = _run_handed_off_job(call, out)

    assert job.status == "completed"
    assert sorted(p.name for p in out.glob("*.md")) == ["Session 14.md"]
    assert load_recording(rec.id, tmp_path).transcript_path == renamed
    assert get_transcripts_for_campaign("my-game", data_dir=tmp_path) == ["Session 14"]


def test_transcribe_recording_passes_name_as_title(client):
    """The session name set at recording start becomes the transcript's
    title -- see pipeline.py's title= param, which overrides the default
    filename-derived title without touching the actual output filename."""
    from wisper_transcribe.recording_manager import create_recording, save_recording

    c, tmp_path = client
    rec = create_recording("VC1", "G1", data_dir=tmp_path, name="Session 14 — the ambush")
    combined = tmp_path / "recordings" / rec.id / "combined.wav"
    combined.parent.mkdir(parents=True, exist_ok=True)
    combined.write_bytes(b"fake wav data")
    rec.combined_path = combined
    rec.status = "completed"
    save_recording(rec, tmp_path)

    from wisper_transcribe.web.jobs import Job as JobCls
    import uuid as _uuid
    fake_job = JobCls(
        id=str(_uuid.uuid4()), status="pending", created_at=rec.started_at,
        input_path=str(tmp_path / "recordings" / rec.id / "combined.wav"), kwargs={}, name=rec.id,
    )
    with patch.object(c.app.state.job_queue, "submit", return_value=fake_job) as mock_submit:
        c.post(f"/recordings/{rec.id}/transcribe", follow_redirects=False)

    _, kwargs = mock_submit.call_args
    assert kwargs["title"] == "Session 14 — the ambush"
    # Re-transcribing replaces the recording's own <id>.md, never skips it.
    assert kwargs["overwrite"] is True


def test_transcribe_recording_unnamed_passes_its_default_name_as_title(client):
    """A recording started without a name was given the dated default, which
    becomes the transcript's title, as a typed name does."""
    from wisper_transcribe.recording_manager import create_recording, save_recording

    c, tmp_path = client
    rec = create_recording("VC1", "G1", data_dir=tmp_path)
    combined = tmp_path / "recordings" / rec.id / "combined.wav"
    combined.parent.mkdir(parents=True, exist_ok=True)
    combined.write_bytes(b"fake wav data")
    rec.combined_path = combined
    rec.status = "completed"
    save_recording(rec, tmp_path)

    from wisper_transcribe.web.jobs import Job as JobCls
    import uuid as _uuid
    fake_job = JobCls(
        id=str(_uuid.uuid4()), status="pending", created_at=rec.started_at,
        input_path=str(tmp_path / "recordings" / rec.id / "combined.wav"), kwargs={}, name=rec.id,
    )
    with patch.object(c.app.state.job_queue, "submit", return_value=fake_job) as mock_submit:
        c.post(f"/recordings/{rec.id}/transcribe", follow_redirects=False)

    _, kwargs = mock_submit.call_args
    assert kwargs["title"] == rec.name == f"Recording {rec.started_at.astimezone():%Y-%m-%d}"



def test_transcribing_recording_page_links_to_the_job(client):
    """Coming back to a transcribing recording still reaches the job's progress page."""
    from wisper_transcribe.web.jobs import Job as JobCls
    import uuid as _uuid

    from ._seed import seed_recording

    c, tmp_path = client
    rec = seed_recording(tmp_path)
    fake_job = JobCls(
        id=str(_uuid.uuid4()), status="pending", created_at=rec.started_at,
        input_path=str(tmp_path / "recordings" / rec.id / "combined.wav"), kwargs={}, name=rec.id,
    )
    queue = c.app.state.job_queue
    with patch.object(queue, "submit", side_effect=_queue_fake_job(queue, fake_job)):
        c.post(f"/recordings/{rec.id}/transcribe", follow_redirects=False)

    html = c.get(f"/recordings/{rec.id}").text
    assert f'href="/transcribe/jobs/{fake_job.id}"' in html
    assert "View progress" in html

def test_failed_transcription_leaves_recording_transcribable(client):
    """"transcribing" is derived from an active job, so a failed or cancelled
    job needs no status revert: the recording is transcribable again."""
    from wisper_transcribe.web.jobs import FAILED, Job as JobCls
    import uuid as _uuid

    from ._seed import seed_recording

    c, tmp_path = client
    rec = seed_recording(tmp_path)
    fake_job = JobCls(
        id=str(_uuid.uuid4()), status="pending", created_at=rec.started_at,
        input_path=str(tmp_path / "recordings" / rec.id / "combined.wav"), kwargs={}, name=rec.id,
    )
    queue = c.app.state.job_queue
    with patch.object(queue, "submit", side_effect=_queue_fake_job(queue, fake_job)):
        c.post(f"/recordings/{rec.id}/transcribe", follow_redirects=False)
    from wisper_transcribe.recording_manager import load_recordings
    assert load_recordings(tmp_path)[rec.id].status == "transcribing"

    fake_job.status = FAILED
    fake_job.error = "Transcription failed"
    from wisper_transcribe import job_history
    job_history.record(fake_job)
    loaded = load_recordings(tmp_path)[rec.id]
    assert loaded.status == "completed"
    assert loaded.job_id == fake_job.id   # the failed job stays linked for its log


def test_failed_retranscribe_keeps_the_existing_transcript(client):
    from wisper_transcribe.path_utils import get_output_dir
    from wisper_transcribe.recording_manager import link_transcript, load_recordings
    from wisper_transcribe.web.jobs import FAILED, Job as JobCls
    import uuid as _uuid

    from ._seed import seed_recording

    c, tmp_path = client
    rec = seed_recording(tmp_path)
    md = get_output_dir() / f"{rec.id}.md"
    md.write_text("x", encoding="utf-8")
    from wisper_transcribe import transcript_store
    link_transcript(rec.id, transcript_store.register(md, origin="job"), tmp_path)
    fake_job = JobCls(
        id=str(_uuid.uuid4()), status="pending", created_at=rec.started_at,
        input_path=str(tmp_path / "recordings" / rec.id / "combined.wav"), kwargs={}, name=rec.id,
    )
    queue = c.app.state.job_queue
    with patch.object(queue, "submit", side_effect=_queue_fake_job(queue, fake_job)):
        c.post(f"/recordings/{rec.id}/transcribe", follow_redirects=False)
    fake_job.status = FAILED
    fake_job.error = "Transcription failed"
    from wisper_transcribe import job_history
    job_history.record(fake_job)
    assert load_recordings(tmp_path)[rec.id].status == "transcribed"


def test_transcribe_recording_not_completed_rejects(client):
    """POST /recordings/{id}/transcribe rejects recordings not in completed status."""
    from wisper_transcribe.recording_manager import create_recording

    c, tmp_path = client
    rec = create_recording("VC1", "G1", data_dir=tmp_path)
    # Still in 'recording' status

    resp = c.post(f"/recordings/{rec.id}/transcribe", follow_redirects=False)
    assert resp.status_code == 303
    assert "error=not_ready" in resp.headers["location"]


def test_transcribe_recording_no_audio_rejects(client):
    """POST /recordings/{id}/transcribe rejects recordings with no combined_path."""
    from wisper_transcribe.recording_manager import create_recording, save_recording

    c, tmp_path = client
    rec = create_recording("VC1", "G1", data_dir=tmp_path)
    rec.status = "completed"
    rec.combined_path = None  # no audio
    save_recording(rec, tmp_path)

    resp = c.post(f"/recordings/{rec.id}/transcribe", follow_redirects=False)
    assert resp.status_code == 303
    assert "error=no_audio" in resp.headers["location"]


def test_transcribe_recording_submit_failure_reports_submit_failed(client):
    """When the job's history row can't be written, the hand-off reports
    submit_failed and queues nothing."""
    from wisper_transcribe import job_history
    from ._seed import seed_recording

    c, tmp_path = client
    rec = seed_recording(tmp_path, status="completed")

    def boom(job, data_dir=None):
        raise RuntimeError("database busy")

    with patch.object(job_history, "record_required", boom):
        resp = c.post(f"/recordings/{rec.id}/transcribe", follow_redirects=False)

    assert resp.status_code == 303
    assert "error=submit_failed" in resp.headers["location"]
    assert c.app.state.job_queue.active_count() == 0


def test_transcribe_recording_no_audio_regression_after_real_bot_session(client):
    """End to end: a real BotManager session (fake audio source, no JDA/socket) that
    captures a `__mixed__` combined track, then verifies the hand-off route
    accepts it."""
    from wisper_transcribe.recording_manager import load_recordings
    from wisper_transcribe.web.discord_bot import BotManager
    from wisper_transcribe.web.jobs import Job as JobCls
    from tests._discord_fakes import make_pcm_frame, scripted_source
    import uuid as _uuid

    c, tmp_path = client

    frames = [("__mixed__", make_pcm_frame())] * 5
    factory = scripted_source(frames)
    bm = BotManager(data_dir=tmp_path, audio_source_factory=factory)

    async def _run_session():
        bm.start()
        rec = await bm.start_session(None, "VC1", "G1")
        await asyncio.wait_for(bm._task, timeout=5)
        return rec

    rec = asyncio.run(_run_session())

    loaded = load_recordings(tmp_path)[rec.id]
    assert loaded.status == "completed"
    assert loaded.combined_path is not None, "combined_path should be populated"
    assert loaded.combined_path.exists()

    fake_job = JobCls(
        id=str(_uuid.uuid4()),
        status="pending",
        created_at=loaded.started_at,
        input_path=str(loaded.combined_path),
        kwargs={},
        name=rec.id,
    )
    with patch.object(c.app.state.job_queue, "submit", return_value=fake_job) as mock_submit:
        resp = c.post(f"/recordings/{rec.id}/transcribe", follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == f"/transcribe/jobs/{fake_job.id}"
    mock_submit.assert_called_once()

    assert mock_submit.call_args.args[0] == str(loaded.combined_path)
    assert not list((tmp_path / "output").glob("*.wav"))
    assert loaded.combined_path.name == "combined.flac"
    assert combined_frames(loaded.combined_path) > 0


def test_transcribe_recording_invalid_id_blocked(client):
    """POST /recordings/{id}/transcribe blocks traversal payloads."""
    c, _ = client
    resp = c.post("/recordings/../evil/transcribe", follow_redirects=False)
    assert resp.status_code in (400, 404)


# ---------------------------------------------------------------------------
# JSON API: /api/recordings (list/detail/transcribe/delete)
#
# These back `wisper record list/show/transcribe/delete` (cli.py); they used
# to be 501 stubs so every documented subcommand except start/stop always
# failed with "Server returned 501".
# ---------------------------------------------------------------------------

def test_api_recordings_list_empty(client):
    c, _ = client
    resp = c.get("/api/recordings")
    assert resp.status_code == 200
    assert resp.json() == {"recordings": []}


def test_api_recordings_list_returns_recordings(client):
    c, tmp_path = client
    from wisper_transcribe.campaign_manager import create_campaign
    from wisper_transcribe.recording_manager import create_recording

    create_campaign("My Game", data_dir=tmp_path)
    rec = create_recording("VC1", "G1", campaign_slug="my-game", data_dir=tmp_path)
    resp = c.get("/api/recordings")
    assert resp.status_code == 200
    data = resp.json()["recordings"]
    assert len(data) == 1
    assert data[0]["id"] == rec.id
    assert data[0]["campaign_slug"] == "my-game"
    assert data[0]["status"] == "recording"
    # No filesystem paths leaked.
    assert "combined_path" not in data[0]
    assert "per_user_dir" not in data[0]
    assert "transcript_path" not in data[0]


def test_api_recordings_list_filters_by_campaign(client):
    c, tmp_path = client
    from wisper_transcribe.campaign_manager import create_campaign
    from wisper_transcribe.recording_manager import create_recording

    create_campaign("Game A", data_dir=tmp_path)
    create_campaign("Game B", data_dir=tmp_path)
    rec1 = create_recording("VC1", "G1", campaign_slug="game-a", data_dir=tmp_path)
    create_recording("VC2", "G1", campaign_slug="game-b", data_dir=tmp_path)

    resp = c.get("/api/recordings", params={"campaign": "game-a"})
    assert resp.status_code == 200
    data = resp.json()["recordings"]
    assert len(data) == 1
    assert data[0]["id"] == rec1.id


def test_api_recording_detail_returns_200(client):
    c, tmp_path = client
    from wisper_transcribe.recording_manager import create_recording

    rec = create_recording("VC1", "G1", data_dir=tmp_path)
    resp = c.get(f"/api/recordings/{rec.id}")
    assert resp.status_code == 200
    data = resp.json()
    assert data["id"] == rec.id
    assert data["status"] == "recording"
    assert "combined_path" not in data


def test_api_recording_detail_unknown_id_returns_404(client):
    c, _ = client
    import uuid
    resp = c.get(f"/api/recordings/{uuid.uuid4()}")
    assert resp.status_code == 404
    assert resp.json() == {"error": "not_found"}


def test_api_recording_delete_removes_entry(client):
    c, tmp_path = client
    from wisper_transcribe.recording_manager import create_recording, load_recordings

    rec = create_recording("VC1", "G1", data_dir=tmp_path)
    _stop(rec, tmp_path)
    resp = c.post(f"/api/recordings/{rec.id}/delete")
    assert resp.status_code == 200
    assert resp.json() == {"id": rec.id, "deleted": True, "purged": False}
    assert load_recordings(tmp_path).get(rec.id) is None


def test_api_recording_delete_unknown_id_returns_404(client):
    c, _ = client
    import uuid
    resp = c.post(f"/api/recordings/{uuid.uuid4()}/delete")
    assert resp.status_code == 404
    assert resp.json() == {"error": "not_found"}


def test_recording_first_run_lands_in_the_campaign_folder(client):
    """A first transcription writes into the campaign's folder, named after the session."""
    from wisper_transcribe import campaign_folders
    from wisper_transcribe.campaign_manager import create_campaign

    from ._seed import seed_recording

    c, tmp_path = client
    campaign = create_campaign("My Game", data_dir=tmp_path)
    folder = campaign_folders.ensure_folder(campaign.id, data_dir=tmp_path)
    rec = seed_recording(tmp_path, campaign_slug="my-game", name="Session 7")

    call = _hand_off(c, tmp_path, rec)
    assert Path(call.kwargs["output_dir"]) == folder
    assert call.kwargs["original_stem"] == "Session 7"

    job = _run_handed_off_job(call, folder)
    assert job.status == "completed"
    assert (folder / "Session 7.md").is_file()
    assert not (folder / f"{rec.id}.md").exists()


def test_recording_retranscribe_writes_where_a_misplaced_md_is(client):
    """Re-transcribing a misplaced transcript writes where its .md actually is."""
    from wisper_transcribe import transcript_store
    from wisper_transcribe.campaign_manager import create_campaign
    from wisper_transcribe.path_utils import get_output_dir
    from wisper_transcribe.recording_manager import link_transcript

    from ._seed import assign_campaign, seed_recording

    c, tmp_path = client
    create_campaign("My Game", data_dir=tmp_path)
    rec = seed_recording(tmp_path)
    out = get_output_dir()
    out.mkdir(parents=True, exist_ok=True)
    misplaced = out / "Session 01.md"
    misplaced.write_text("old", encoding="utf-8")
    tid = transcript_store.register(misplaced, origin="job")
    assign_campaign(tid, "my-game", data_dir=tmp_path)
    link_transcript(rec.id, tid, tmp_path)

    call = _hand_off(c, tmp_path, rec)
    assert Path(call.kwargs["output_dir"]) == out
    assert call.kwargs["original_stem"] == "Session 01"

    job = _run_handed_off_job(call, out)
    assert job.status == "completed"
    assert misplaced.is_file()
    assert not (tmp_path / "output" / "My Game" / "Session 01.md").exists()


def test_recording_hand_off_folder_taken_redirects(client):
    """A campaign folder wisper doesn't own refuses the hand-off."""
    from wisper_transcribe.path_utils import get_output_dir

    from ._seed import seed_recording

    c, tmp_path = client
    from ._seed import seed_campaign

    seed_campaign("My Game", "my-game", data_dir=tmp_path)  # unclaimed
    out = get_output_dir()
    (out / "My Game").mkdir()
    (out / "My Game" / "notes.md").write_text("user's")
    rec = seed_recording(tmp_path, campaign_slug="my-game")

    resp = c.post(f"/recordings/{rec.id}/transcribe", follow_redirects=False)
    assert resp.status_code == 303
    assert "error=folder_taken" in resp.headers["location"]


def test_api_recording_transcribe_handoff(client):
    """POST /api/recordings/{id}/transcribe submits the same job the HTML
    hand-off route submits and returns the job id as JSON."""
    from wisper_transcribe.recording_manager import create_recording, load_recordings, save_recording
    from wisper_transcribe.web.jobs import Job as JobCls
    import uuid as _uuid

    c, tmp_path = client
    from wisper_transcribe.campaign_manager import create_campaign
    create_campaign("My Game", data_dir=tmp_path)
    rec = create_recording("VC1", "G1", campaign_slug="my-game", data_dir=tmp_path)

    combined = tmp_path / "recordings" / rec.id / "combined.wav"
    combined.parent.mkdir(parents=True, exist_ok=True)
    combined.write_bytes(b"fake wav data")
    rec.combined_path = combined
    rec.status = "completed"
    save_recording(rec, tmp_path)

    fake_job = JobCls(
        id=str(_uuid.uuid4()),
        status="pending",
        created_at=rec.started_at,
        input_path=str(tmp_path / "recordings" / rec.id / "combined.wav"),
        kwargs={},
        name=rec.id,
    )
    queue = c.app.state.job_queue
    with patch.object(queue, "submit", side_effect=_queue_fake_job(queue, fake_job)) as mock_submit:
        resp = c.post(f"/api/recordings/{rec.id}/transcribe")

    assert resp.status_code == 202
    data = resp.json()
    assert data["id"] == rec.id
    assert data["job_id"] == fake_job.id
    assert data["status"] == "transcribing"

    loaded = load_recordings(tmp_path)[rec.id]
    assert loaded.status == "transcribing"
    assert loaded.job_id == fake_job.id
    mock_submit.assert_called_once()


def test_transcribe_handoff_submits_combined_flac(client):
    """A recording whose only audio is combined.flac hands that path to the job."""
    from tests._seed import seed_recording
    from wisper_transcribe.web.jobs import Job as JobCls
    import uuid as _uuid

    c, tmp_path = client
    rec = seed_recording(tmp_path, as_flac=True)
    assert rec.combined_path is not None and rec.combined_path.name == "combined.flac"

    fake_job = JobCls(
        id=str(_uuid.uuid4()), status="pending", created_at=rec.started_at,
        input_path=str(rec.combined_path), kwargs={}, name=rec.id,
    )
    with patch.object(c.app.state.job_queue, "submit", return_value=fake_job) as mock_submit:
        resp = c.post(f"/api/recordings/{rec.id}/transcribe")

    assert resp.status_code == 202
    mock_submit.assert_called_once()
    assert mock_submit.call_args.args[0] == str(rec.combined_path)


def test_api_recording_transcribe_not_ready_returns_409(client):
    c, tmp_path = client
    from wisper_transcribe.recording_manager import create_recording

    rec = create_recording("VC1", "G1", data_dir=tmp_path)  # still "recording"
    resp = c.post(f"/api/recordings/{rec.id}/transcribe")
    assert resp.status_code == 409
    assert resp.json() == {"error": "not_ready"}


def test_api_recording_transcribe_no_audio_returns_422(client):
    c, tmp_path = client
    from wisper_transcribe.recording_manager import create_recording, save_recording

    rec = create_recording("VC1", "G1", data_dir=tmp_path)
    rec.status = "completed"
    rec.combined_path = None
    save_recording(rec, tmp_path)

    resp = c.post(f"/api/recordings/{rec.id}/transcribe")
    assert resp.status_code == 422
    assert resp.json() == {"error": "no_audio"}


def test_api_recording_transcribe_unknown_id_returns_404(client):
    c, _ = client
    import uuid
    resp = c.post(f"/api/recordings/{uuid.uuid4()}/transcribe")
    assert resp.status_code == 404
    assert resp.json() == {"error": "not_found"}


def test_recording_purge_removes_campaign_entry(client):
    """Purging a transcribed recording also unlinks its transcript from the campaign."""
    from wisper_transcribe.campaign_manager import (
        create_campaign, get_transcripts_for_campaign,
    )
    from ._seed import assign_campaign
    c, tmp_path = client
    rec, paths = _make_transcribed_recording_with_files(tmp_path)
    # campaign_manager resolves the data dir itself (WISPER_DATA_DIR, from conftest).
    camp = create_campaign("Purge Test")
    from wisper_transcribe.recording_manager import load_recording
    loaded = load_recording(rec.id, tmp_path)
    assign_campaign(loaded.transcript_id, camp.slug)

    c.post(f"/recordings/{rec.id}/delete", follow_redirects=False)

    assert get_transcripts_for_campaign(camp.slug) == []


def test_recover_button_and_route(client):
    import wave as _wave

    from wisper_transcribe.recording_manager import create_recording, load_recordings, reconcile_on_startup

    c, tmp_path = client
    rec = create_recording("VC1", "G1", data_dir=tmp_path)
    seg = tmp_path / "recordings" / rec.id / "combined" / "0000.wav"
    seg.parent.mkdir(parents=True, exist_ok=True)
    with _wave.open(str(seg), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 1600)
    reconcile_on_startup(tmp_path)

    page = c.get(f"/recordings/{rec.id}")
    assert 'data-testid="recover-offer"' in page.text

    resp = c.post(f"/recordings/{rec.id}/recover", follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == f"/recordings/{rec.id}"
    assert load_recordings(tmp_path)[rec.id].status == "completed"
    page = c.get(f"/recordings/{rec.id}")
    assert 'data-testid="recovered-note"' in page.text
    assert "Transcribe" in page.text

    resp = c.post(f"/api/recordings/{rec.id}/recover")     # nothing left to recover
    assert resp.status_code == 409 and resp.json() == {"error": "not_recoverable"}


@pytest.mark.parametrize("payload", ["../etc", "a b", "x\x00y", "id!@#"])
def test_recover_routes_reject_bad_ids(client, payload):
    from urllib.parse import quote

    c, _ = client
    resp = c.post(f"/recordings/{quote(payload, safe='')}/recover", follow_redirects=False)
    assert resp.status_code in (400, 404)
    resp = c.post(f"/api/recordings/{quote(payload, safe='')}/recover")
    assert resp.status_code in (400, 404)


def _trimmed_recording(tmp_path, *, transcribed=False):
    """A recording whose segments were deleted by a trim; only combined.wav remains."""
    from datetime import datetime

    from wisper_transcribe.recording_manager import (
        record_completed_wav_segment, trim_recording_audio,
    )

    from ._seed import seed_recording

    rec = seed_recording(tmp_path, with_audio=False)
    rec_dir = tmp_path / "recordings" / rec.id
    for i in range(2):
        seg = rec_dir / "combined" / f"{i:04d}.wav"
        seg.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(seg), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(b"\x00\x00" * 320)
        record_completed_wav_segment(rec.id, seg, datetime.now(UTC), finalized=True,
                                     data_dir=tmp_path)
    with wave.open(str(rec_dir / "combined.wav"), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 640)
    assert trim_recording_audio(rec.id, tmp_path) > 0
    assert not (rec_dir / "combined").exists()
    return rec


def test_trimmed_recording_page_renders(client):
    c, tmp_path = client
    rec = _trimmed_recording(tmp_path)
    resp = c.get(f"/recordings/{rec.id}")
    assert resp.status_code == 200


def test_trimmed_recording_still_submits_combined_wav(client):
    c, tmp_path = client
    rec = _trimmed_recording(tmp_path)
    call = _hand_off(c, tmp_path, rec)
    assert call.args[0] == str(tmp_path / "recordings" / rec.id / "combined.wav")


def test_trimmed_recording_retranscribe_submits_combined_wav(client):
    from wisper_transcribe import transcript_store
    from wisper_transcribe.path_utils import get_output_dir
    from wisper_transcribe.recording_manager import link_transcript

    c, tmp_path = client
    rec = _trimmed_recording(tmp_path)
    out = get_output_dir()
    out.mkdir(parents=True, exist_ok=True)
    md = out / "Session 3.md"
    md.write_text("old", encoding="utf-8")
    tid = transcript_store.register(md, origin="job")
    link_transcript(rec.id, tid, tmp_path)

    call = _hand_off(c, tmp_path, rec)

    assert call.args[0] == str(tmp_path / "recordings" / rec.id / "combined.wav")
    assert call.kwargs["overwrite"] is True


# ---------------------------------------------------------------------------
# Why Discord recording can't start or ended
# ---------------------------------------------------------------------------

def test_a_discord_start_that_cannot_work_says_why(client, monkeypatch):
    from wisper_transcribe.web.discord_bot import DISCORD_ERRORS, SidecarError

    c, _ = client
    monkeypatch.setattr("wisper_transcribe.web.discord_bot.sidecar_problem",
                        lambda: SidecarError("discord_no_java", "/private/path detail"))
    api = c.post("/api/record/start", json={"voice_channel_id": "1", "guild_id": "2"})
    assert api.status_code == 503
    assert api.json() == {"detail": DISCORD_ERRORS["discord_no_java"]}

    page = c.post("/record/start", data={"voice_channel_id": "1", "guild_id": "2"},
                  follow_redirects=False)
    assert page.headers["location"] == "/record?error=discord_no_java"
    assert "needs Java 25" in c.get(page.headers["location"]).text


def test_the_record_page_says_why_the_last_discord_session_failed(client):
    c, _ = client
    assert "rejected the bot token" not in c.get("/record").text
    c.app.state.bot_manager.last_error = "discord_bad_token"
    assert "rejected the bot token" in c.get("/record").text
