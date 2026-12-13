"""Tests for Live local recording route wiring: JOB_LIVE
submission/teardown on local session start/stop, and the
GET /recordings/{id}/live SSE stream.

`_start_live_transcription`/`_stop_live_transcription` are tested directly
against a never-started `JobQueue()` (its background worker is only
spawned by `.start()`, which nothing here calls) -- no job this file
creates is ever picked up and run for real, so there's no risk of a test
trying to load an actual Whisper model. The SSE route tests inject a
`Job` directly into the real app's `job_queue._jobs` dict (bypassing
`submit_live`/the asyncio queue entirely) for the same reason.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from wisper_transcribe.web.jobs import JOB_LIVE, RUNNING, Job, JobQueue
from wisper_transcribe.web.live_transcribe import NOISE_FLOOR_RMS, LiveRingBuffer
from wisper_transcribe.web.routes.record import (
    _start_live_transcription,
    _stop_live_transcription,
    record_sse,
)


# ---------------------------------------------------------------------------
# _start_live_transcription / _stop_live_transcription (direct, no HTTP)
# ---------------------------------------------------------------------------

class _FakeAppState:
    def __init__(self, job_queue):
        self.job_queue = job_queue


class _FakeApp:
    def __init__(self, job_queue):
        self.state = _FakeAppState(job_queue)


class _FakeRequest:
    def __init__(self, job_queue):
        self.app = _FakeApp(job_queue)


class _FakeLocalCaptureManager:
    def __init__(self):
        self.live_sink = None

    def set_live_sink(self, sink):
        self.live_sink = sink


def _fake_recording(id_="rec-123", campaign_slug=None):
    rec = MagicMock()
    rec.id = id_
    rec.campaign_slug = campaign_slug
    return rec


def test_start_live_transcription_passes_campaign_and_mic_profile(tmp_path):
    """Live speaker names use the recording's campaign roster, minus "This is me"."""
    queue = JobQueue()
    request = _FakeRequest(queue)
    recording = _fake_recording(campaign_slug="test-table")

    with patch("wisper_transcribe.web.routes.record.load_config", return_value={}):
        _start_live_transcription(request, _FakeLocalCaptureManager(), recording, tmp_path,
                                  mic_profile_key="alice")

    job = queue.find_live_job_for_recording("rec-123")
    assert job.kwargs["campaign_slug"] == "test-table"
    assert job.kwargs["mic_profile_key"] == "alice"


def test_start_live_transcription_uses_configured_hotwords(tmp_path):
    queue = JobQueue()
    with patch("wisper_transcribe.web.routes.record.load_config",
               return_value={"hotwords": ["Kyra", "Golarion"]}):
        _start_live_transcription(_FakeRequest(queue), _FakeLocalCaptureManager(),
                                  _fake_recording(), tmp_path)
    assert queue.find_live_job_for_recording("rec-123").kwargs["hotwords"] == ["Kyra", "Golarion"]


def test_start_live_transcription_submits_job_and_wires_sink(tmp_path):
    queue = JobQueue()  # never .start()ed -- nothing drains its asyncio.Queue
    request = _FakeRequest(queue)
    lcm = _FakeLocalCaptureManager()
    recording = _fake_recording()

    fake_cfg = {"model": "tiny", "device": "cpu", "compute_type": "int8", "language": "en"}
    with patch("wisper_transcribe.web.routes.record.load_config", return_value=fake_cfg):
        _start_live_transcription(request, lcm, recording, tmp_path)

    job = queue.find_live_job_for_recording("rec-123")
    assert job is not None
    assert job.kwargs == {
        "model_size": "tiny", "device": "cpu", "compute_type": "int8", "language": "en",
        "mic_label": "You", "noise_floor": NOISE_FLOOR_RMS,
        "campaign_slug": None, "mic_profile_key": "", "hotwords": [],
    }
    assert job.live_output_path == str(tmp_path / "recordings" / "rec-123" / "live_transcript.md")
    assert lcm.live_sink == job.live_ring_buffer.push


def test_start_live_transcription_returns_false_when_queue_idle(tmp_path):
    queue = JobQueue()
    request = _FakeRequest(queue)
    lcm = _FakeLocalCaptureManager()
    recording = _fake_recording()

    with patch("wisper_transcribe.web.routes.record.load_config", return_value={}):
        result = _start_live_transcription(request, lcm, recording, tmp_path)

    assert result is False


def test_start_live_transcription_returns_true_when_another_job_already_active(tmp_path):
    """If the single-worker queue is already occupied by another job -- e.g.
    a campaign journal rebuild -- when a local session starts, the caller
    needs to know so it can warn the user the live preview won't start
    right away, rather than leaving them looking at an empty pane."""
    queue = JobQueue()
    other = queue.submit("/tmp/other.mp3")
    other.status = RUNNING
    request = _FakeRequest(queue)
    lcm = _FakeLocalCaptureManager()
    recording = _fake_recording()

    with patch("wisper_transcribe.web.routes.record.load_config", return_value={}):
        result = _start_live_transcription(request, lcm, recording, tmp_path)

    assert result is True
    # The job still gets queued and wired -- it just won't run right away.
    job = queue.find_live_job_for_recording("rec-123")
    assert job is not None
    assert lcm.live_sink == job.live_ring_buffer.push


def test_start_live_transcription_resolves_profile_to_display_name(tmp_path):
    """'This is me': a valid mic_profile_key resolves to the
    enrolled profile's display_name for mic-dominant live lines."""
    from wisper_transcribe.models import SpeakerProfile

    queue = JobQueue()
    request = _FakeRequest(queue)
    lcm = _FakeLocalCaptureManager()
    recording = _fake_recording()

    fake_profile = SpeakerProfile(
        name="brandon", display_name="Brandon", role="player",
        embedding=None, enrolled_date="2026-01-01",
        enrollment_source="test",
    )
    with patch("wisper_transcribe.web.routes.record.load_config", return_value={}), \
         patch("wisper_transcribe.speaker_manager.load_profiles", return_value={"brandon": fake_profile}):
        _start_live_transcription(request, lcm, recording, tmp_path, mic_profile_key="brandon")

    job = queue.find_live_job_for_recording("rec-123")
    assert job.kwargs["mic_label"] == "Brandon"


def test_start_live_transcription_unknown_profile_key_falls_back_to_you(tmp_path):
    queue = JobQueue()
    request = _FakeRequest(queue)
    lcm = _FakeLocalCaptureManager()
    recording = _fake_recording()

    with patch("wisper_transcribe.web.routes.record.load_config", return_value={}), \
         patch("wisper_transcribe.speaker_manager.load_profiles", return_value={}):
        _start_live_transcription(request, lcm, recording, tmp_path, mic_profile_key="no-such-profile")

    job = queue.find_live_job_for_recording("rec-123")
    assert job.kwargs["mic_label"] == "You"


def test_start_live_transcription_blank_profile_key_skips_lookup(tmp_path):
    queue = JobQueue()
    request = _FakeRequest(queue)
    lcm = _FakeLocalCaptureManager()
    recording = _fake_recording()

    with patch("wisper_transcribe.web.routes.record.load_config", return_value={}), \
         patch("wisper_transcribe.speaker_manager.load_profiles") as mock_load:
        _start_live_transcription(request, lcm, recording, tmp_path, mic_profile_key="")

    mock_load.assert_not_called()
    job = queue.find_live_job_for_recording("rec-123")
    assert job.kwargs["mic_label"] == "You"


def test_start_live_transcription_failure_is_swallowed(tmp_path):
    """Best-effort -- must never fail the already-started capture session."""
    queue = JobQueue()
    request = _FakeRequest(queue)
    lcm = _FakeLocalCaptureManager()
    recording = _fake_recording()

    with patch("wisper_transcribe.web.routes.record.load_config", side_effect=RuntimeError("boom")):
        _start_live_transcription(request, lcm, recording, tmp_path)  # must not raise

    assert lcm.live_sink is None
    assert queue.find_live_job_for_recording("rec-123") is None


def test_stop_live_transcription_clears_sink_and_signals_job(tmp_path):
    queue = JobQueue()
    request = _FakeRequest(queue)
    lcm = _FakeLocalCaptureManager()
    recording = _fake_recording()

    with patch("wisper_transcribe.web.routes.record.load_config", return_value={}):
        _start_live_transcription(request, lcm, recording, tmp_path)
    job = queue.find_live_job_for_recording("rec-123")
    assert not job.live_stop_event.is_set()

    _stop_live_transcription(request, lcm, "rec-123")

    assert lcm.live_sink is None
    assert job.live_stop_event.is_set()


def test_stop_live_transcription_noop_when_no_job(tmp_path):
    queue = JobQueue()
    request = _FakeRequest(queue)
    lcm = _FakeLocalCaptureManager()
    _stop_live_transcription(request, lcm, "no-such-recording")  # must not raise
    assert lcm.live_sink is None


# ---------------------------------------------------------------------------
# GET /recordings/{id}/live -- SSE
# ---------------------------------------------------------------------------

@pytest.fixture()
def client(tmp_path):
    with patch("wisper_transcribe.config.get_data_dir", return_value=tmp_path), \
         patch("wisper_transcribe.web.routes.record.get_data_dir", return_value=tmp_path):
        from wisper_transcribe.web.app import create_app
        test_app = create_app()
        with TestClient(test_app) as c:
            yield c, tmp_path


def _make_live_job(recording_id: str, lines: list) -> Job:
    job = Job(
        id="job-1", status=RUNNING, created_at=datetime.now(), input_path="", kwargs={},
        job_type=JOB_LIVE, live_recording_id=recording_id, live_ring_buffer=LiveRingBuffer(),
    )
    job.live_lines = lines
    return job


def test_recording_live_streams_committed_lines_then_ends(client):
    from wisper_transcribe.recording_manager import create_recording

    c, tmp_path = client
    rec = create_recording("", "", data_dir=tmp_path, source="local")
    job = _make_live_job(rec.id, [{"speaker": "You", "text": "hi there", "start_s": 0.0, "end_s": 1.0}])

    queue = c.app.state.job_queue
    with patch.object(queue, "find_live_job_for_recording", side_effect=[job, None]):
        with c.stream("GET", f"/recordings/{rec.id}/live") as resp:
            assert resp.status_code == 200
            body = "".join(resp.iter_text())

    assert "hi there" in body
    assert '"speaker": "You"' in body
    assert "event: end" in body


def test_recording_live_catches_final_lines_committed_right_before_completion(client):
    """A line committed in the same ~1s window as the job completing must
    not be silently dropped -- find_live_job_for_recording only matches
    PENDING/RUNNING, so it flips to None the instant the job finishes."""
    from wisper_transcribe.recording_manager import create_recording

    c, tmp_path = client
    rec = create_recording("", "", data_dir=tmp_path, source="local")
    job = _make_live_job(rec.id, [{"speaker": "You", "text": "first line", "start_s": 0.0, "end_s": 1.0}])

    call_count = {"n": 0}

    def fake_find(recording_id):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return job
        # Simulate the job committing one more line and completing in the
        # gap between this poll and the previous one.
        job.live_lines.append({"speaker": "You", "text": "final line", "start_s": 1.0, "end_s": 2.0})
        return None

    queue = c.app.state.job_queue
    with patch.object(queue, "find_live_job_for_recording", side_effect=fake_find):
        with c.stream("GET", f"/recordings/{rec.id}/live") as resp:
            body = "".join(resp.iter_text())

    assert "first line" in body
    assert "final line" in body
    assert "event: end" in body


def test_recording_live_translates_dropped_line_index(client):
    """job.live_lines_dropped (trimmed by append_live_line's _MAX_LIVE_LINES
    cap) doesn't break the slice math."""
    from wisper_transcribe.recording_manager import create_recording

    c, tmp_path = client
    rec = create_recording("", "", data_dir=tmp_path, source="local")
    job = _make_live_job(rec.id, [{"speaker": "Other", "text": "later line", "start_s": 5.0, "end_s": 6.0}])
    job.live_lines_dropped = 3

    queue = c.app.state.job_queue
    with patch.object(queue, "find_live_job_for_recording", side_effect=[job, None]):
        with c.stream("GET", f"/recordings/{rec.id}/live") as resp:
            body = "".join(resp.iter_text())

    assert "later line" in body
    assert "event: end" in body


def test_recording_live_snapshot_from_disk_when_no_active_job(client):
    from wisper_transcribe.recording_manager import create_recording

    c, tmp_path = client
    rec = create_recording("", "", data_dir=tmp_path, source="local")
    live_dir = tmp_path / "recordings" / rec.id
    live_dir.mkdir(parents=True, exist_ok=True)
    (live_dir / "live_transcript.md").write_text(
        "# Live transcript\n\n**You** *(1.0s)*: hello from disk\n\n", encoding="utf-8"
    )

    with c.stream("GET", f"/recordings/{rec.id}/live") as resp:
        assert resp.status_code == 200
        body = "".join(resp.iter_text())

    # The snapshot is a bare signal, not the file's content -- the
    # recording-detail page's own server-rendered fallback (once status
    # leaves recording/degraded) is what shows the draft itself.
    assert '"type": "snapshot"' in body
    assert "hello from disk" not in body
    assert "event: end" in body


def test_recording_live_no_job_no_file_ends_with_no_snapshot(client):
    from wisper_transcribe.recording_manager import create_recording

    c, tmp_path = client
    rec = create_recording("", "", data_dir=tmp_path, source="local")

    with c.stream("GET", f"/recordings/{rec.id}/live") as resp:
        body = "".join(resp.iter_text())

    assert "event: end" in body
    assert '"type": "snapshot"' not in body


# ---------------------------------------------------------------------------
# App lifespan shutdown must stop a live job's thread (not just cancel the
# asyncio task awaiting it) -- see JobQueue.stop_all_live()'s docstring.
# ---------------------------------------------------------------------------

def test_lifespan_shutdown_signals_active_live_job(tmp_path):
    """Owns its own TestClient context (rather than the shared `client`
    fixture) so the test controls exactly when lifespan shutdown runs."""
    with patch("wisper_transcribe.config.get_data_dir", return_value=tmp_path), \
         patch("wisper_transcribe.web.routes.record.get_data_dir", return_value=tmp_path):
        from wisper_transcribe.web.app import create_app
        test_app = create_app()

        job = _make_live_job("rec-shutdown-test", [])
        job.status = RUNNING

        with TestClient(test_app) as c:
            c.app.state.job_queue._jobs[job.id] = job
            assert not job.live_stop_event.is_set()
        # Exiting the `with` block above runs lifespan shutdown.

    assert job.live_stop_event.is_set()


# ---------------------------------------------------------------------------
# The generic dashboard "Stop job" button (POST /transcribe/jobs/{id}/cancel)
# must properly tear down a JOB_LIVE session, not just no-op via the normal
# _cancel_event mechanism (which run_live_loop never checks).
# ---------------------------------------------------------------------------

def test_generic_cancel_route_stops_live_job_and_clears_sink(client):
    c, data_dir = client
    job = _make_live_job("rec-cancel-test", [])
    job.status = RUNNING
    c.app.state.job_queue._jobs[job.id] = job
    c.app.state.local_capture_manager.set_live_sink(job.live_ring_buffer.push)

    resp = c.post(f"/transcribe/jobs/{job.id}/cancel", follow_redirects=False)

    assert resp.status_code == 303
    assert job.live_stop_event.is_set()
    assert c.app.state.local_capture_manager._live_sink is None
    # Not routed through the generic cancel path -- status stays whatever
    # run_live_loop itself would set (it isn't running here), not FAILED.
    assert job.status == RUNNING


def test_generic_cancel_route_stops_pending_live_job(client):
    """A still-queued (PENDING) live job is torn down and ends at once as
    Cancelled, like any pending job, rather than staying pending until the
    worker fails it as "never started"."""
    c, data_dir = client
    job = _make_live_job("rec-cancel-pending", [])
    job.status = "pending"
    c.app.state.job_queue._jobs[job.id] = job

    resp = c.post(f"/transcribe/jobs/{job.id}/cancel", follow_redirects=False)

    assert resp.status_code == 303
    assert job.live_stop_event.is_set()
    assert (job.status, job.error) == ("failed", "Cancelled")


def test_generic_cancel_route_unaffected_for_non_live_jobs(client):
    """Non-JOB_LIVE cancellation is untouched by this change."""
    from datetime import datetime

    from wisper_transcribe.web.jobs import PENDING, Job

    c, data_dir = client
    job = Job(id="txn-job", status=PENDING, created_at=datetime.now(), input_path="/tmp/a.mp3", kwargs={})
    c.app.state.job_queue._jobs[job.id] = job

    resp = c.post(f"/transcribe/jobs/{job.id}/cancel", follow_redirects=False)

    assert resp.status_code == 303
    assert job.status == "failed"
    assert job.error == "Cancelled"


# ---------------------------------------------------------------------------
# POST /api/record/live-noise-floor -- live slider updates a running
# JOB_LIVE job's noise floor without restarting the session.
# ---------------------------------------------------------------------------

class _FakeLCMWithActiveRecording:
    def __init__(self, recording):
        self.active_recording = recording


def test_live_noise_floor_no_active_session_returns_400(client):
    c, _ = client
    c.app.state.local_capture_manager = _FakeLCMWithActiveRecording(None)

    resp = c.post("/api/record/live-noise-floor", json={"level": 30})
    assert resp.status_code == 400


def test_live_noise_floor_invalid_value_returns_400(client):
    c, data_dir = client
    from wisper_transcribe.recording_manager import create_recording

    rec = create_recording("", "", data_dir=data_dir, source="local")
    c.app.state.local_capture_manager = _FakeLCMWithActiveRecording(rec)

    for bad in ("not-a-number", -5, 100.5, "nan", None):
        resp = c.post("/api/record/live-noise-floor", json={"level": bad})
        assert resp.status_code == 400, bad


def test_live_noise_floor_no_active_job_returns_404(client):
    c, data_dir = client
    from wisper_transcribe.recording_manager import create_recording

    rec = create_recording("", "", data_dir=data_dir, source="local")
    c.app.state.local_capture_manager = _FakeLCMWithActiveRecording(rec)

    resp = c.post("/api/record/live-noise-floor", json={"level": 30})
    assert resp.status_code == 404


def test_live_noise_floor_updates_running_job(client):
    c, data_dir = client
    from wisper_transcribe.recording_manager import create_recording

    rec = create_recording("", "", data_dir=data_dir, source="local")
    c.app.state.local_capture_manager = _FakeLCMWithActiveRecording(rec)

    job = _make_live_job(rec.id, [])
    c.app.state.job_queue._jobs[job.id] = job

    from wisper_transcribe.web.live_transcribe import rms_from_level

    resp = c.post("/api/record/live-noise-floor", json={"level": 40})
    assert resp.status_code == 200
    assert resp.json()["level"] == 40
    assert job.kwargs["noise_floor"] == pytest.approx(rms_from_level(40))  # the job keeps RMS



def test_live_noise_floor_updates_a_discord_sessions_job(client):
    """The slider applies to a Discord session's live job too."""
    c, data_dir = client
    from wisper_transcribe.recording_manager import create_recording
    from wisper_transcribe.web.live_transcribe import rms_from_level

    rec = create_recording("", "", data_dir=data_dir, source="discord")
    rec.status = "recording"
    c.app.state.bot_manager = _FakeLCMWithActiveRecording(rec)
    c.app.state.local_capture_manager = _FakeLCMWithActiveRecording(None)

    job = _make_live_job(rec.id, [])
    c.app.state.job_queue._jobs[job.id] = job

    resp = c.post("/api/record/live-noise-floor", json={"level": 20})
    assert resp.status_code == 200
    assert job.kwargs["noise_floor"] == pytest.approx(rms_from_level(20))


def test_live_noise_floor_ignores_a_finished_session(client):
    c, data_dir = client
    from wisper_transcribe.recording_manager import create_recording

    rec = create_recording("", "", data_dir=data_dir, source="discord")
    rec.status = "completed"
    c.app.state.bot_manager = _FakeLCMWithActiveRecording(rec)
    c.app.state.local_capture_manager = _FakeLCMWithActiveRecording(None)

    resp = c.post("/api/record/live-noise-floor", json={"level": 20})
    assert resp.status_code == 400

_NO_DEVICES = {"mics": [], "loopbacks": [], "available": True}


def test_record_page_slider_starts_at_the_running_jobs_floor(client):
    """A reload mid-session shows the floor the live job is using, not the default."""
    c, data_dir = client
    from wisper_transcribe.recording_manager import create_recording
    from wisper_transcribe.web.live_transcribe import rms_from_level

    rec = create_recording("", "", data_dir=data_dir, source="local")
    job = _make_live_job(rec.id, [])
    job.kwargs["noise_floor"] = rms_from_level(55)
    c.app.state.job_queue._jobs[job.id] = job
    with patch("wisper_transcribe.web.routes.record._current_active_recording", return_value=rec), \
         patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=_NO_DEVICES):
        html = c.get("/record").text
    assert 'id="noise-floor-slider" min="0" max="100" step="1" value="55"' in html


def test_record_page_slider_defaults_before_the_live_job_exists(client):
    from wisper_transcribe.recording_manager import create_recording
    from wisper_transcribe.web.live_transcribe import NOISE_FLOOR_LEVEL

    c, data_dir = client
    rec = create_recording("", "", data_dir=data_dir, source="local")
    with patch("wisper_transcribe.web.routes.record._current_active_recording", return_value=rec), \
         patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=_NO_DEVICES):
        html = c.get("/record").text
    assert f'max="100" step="1" value="{round(NOISE_FLOOR_LEVEL)}"' in html



def test_record_page_shows_slider_but_no_track_meters_for_discord(client):
    from wisper_transcribe.recording_manager import create_recording

    c, data_dir = client
    rec = create_recording("", "", data_dir=data_dir, source="discord")
    rec.status = "recording"
    with patch("wisper_transcribe.web.routes.record._current_active_recording", return_value=rec), \
         patch("wisper_transcribe.web.routes.record.enumerate_devices", return_value=_NO_DEVICES):
        html = c.get("/record").text
    assert 'id="noise-floor-slider"' in html
    assert 'id="level-meter-mic"' not in html
    assert 'id="switch-device-btn"' not in html

# ---------------------------------------------------------------------------
# GET /record/sse -- level-gauge fields for a local session.
#
# `/record/sse` polls forever (`while True: ... await asyncio.sleep(1.0)`),
# so it's exercised by pulling exactly one chunk off its StreamingResponse's
# body_iterator directly (asyncio.run) rather than over a live TestClient
# HTTP stream, which has no clean way to read "just the first event" without
# risking a hang (see test_current_active_recording_reports_active_local_session
# in test_record_routes.py for the same convention).
# ---------------------------------------------------------------------------

class _FakeSSERequest:
    def __init__(self, app):
        self.app = app

    async def is_disconnected(self):
        return False


def _first_sse_payload(app) -> dict:
    async def _get():
        resp = await record_sse(_FakeSSERequest(app))
        chunk = await resp.body_iterator.__anext__()
        return chunk

    chunk = asyncio.run(_get())
    return json.loads(chunk.split("data: ", 1)[1].strip())


def test_record_sse_includes_level_gauge_for_local_session(client):
    c, data_dir = client
    from wisper_transcribe.recording_manager import create_recording

    rec = create_recording("", "", data_dir=data_dir, source="local")
    lcm = _FakeLCMWithActiveRecording(rec)
    lcm.get_and_reset_levels = lambda: {"mic": 32768 / 10, "system": 0.0}  # -20 dBFS; silence
    c.app.state.local_capture_manager = lcm

    payload = _first_sse_payload(c.app)
    assert payload["mic_level"] == pytest.approx(66.7, abs=0.05)
    assert payload["system_level"] == 0.0
    assert "mic_rms" not in payload


def test_record_sse_idle_status_omits_level_gauge_fields(client):
    c, _ = client
    c.app.state.local_capture_manager = _FakeLCMWithActiveRecording(None)

    payload = _first_sse_payload(c.app)
    assert payload["status"] == "idle"
    assert "mic_level" not in payload


# ---------------------------------------------------------------------------
# Discord sessions get a live preview too
# ---------------------------------------------------------------------------

class _FakeBotManager:
    def __init__(self, recording):
        self.active_recording = recording
        self.sink = None
        self.on_end = None

    def set_live_sink(self, sink, on_end=None):
        self.sink, self.on_end = sink, on_end


def test_discord_start_submits_a_live_job_with_a_discord_buffer(tmp_path):
    from wisper_transcribe.web.discord_live import DiscordLiveBuffer
    from wisper_transcribe.web.routes.record import _start_discord_live_transcription

    queue = JobQueue()
    recording = _fake_recording("rec-d", campaign_slug="test-table")
    recording.name = "Test Table 2026-01-01"
    recording.discord_speakers = {}
    bm = _FakeBotManager(recording)
    with patch("wisper_transcribe.web.routes.record.load_config", return_value={"hotwords": ["Kyra"]}):
        busy = _start_discord_live_transcription(_FakeRequest(queue), bm, recording, tmp_path)

    assert busy is False
    job = queue.find_live_job_for_recording("rec-d")
    assert isinstance(job.live_ring_buffer, DiscordLiveBuffer)
    assert bm.sink is job.live_ring_buffer
    assert job.kwargs["hotwords"] == ["Kyra"]
    assert job.name == "Live: Test Table 2026-01-01"
    bm.on_end()                       # the bot finalising ends the live job
    assert job.live_stop_event.is_set()


def test_discord_live_names_bound_users_by_profile(tmp_path):
    from wisper_transcribe.web.routes.record import _start_discord_live_transcription

    from ._seed import seed_profile
    seed_profile("alice", "Alice")
    queue = JobQueue()
    recording = _fake_recording("rec-d")
    recording.name = "x"
    recording.discord_speakers = {"111": "alice", "222": ""}
    bm = _FakeBotManager(recording)
    with patch("wisper_transcribe.web.routes.record.load_config", return_value={}):
        _start_discord_live_transcription(_FakeRequest(queue), bm, recording, tmp_path)
    buf = queue.find_live_job_for_recording("rec-d").live_ring_buffer
    assert buf.display_name("111") == "Alice"
    assert buf.display_name("222") == "Speaker 1"
