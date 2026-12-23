"""Tests for web route handlers using FastAPI TestClient."""
from __future__ import annotations

import sys
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# App fixture
# ---------------------------------------------------------------------------


@pytest.fixture()
def app():
    """Fresh FastAPI app per test."""
    from wisper_transcribe.web.app import create_app
    return create_app()


@pytest.fixture()
def client(app):
    from fastapi.testclient import TestClient
    # The context manager runs the lifespan, including the startup upload
    # sweep; conftest gives each test its own temp dir for that reason.
    with TestClient(app, raise_server_exceptions=True) as c:
        yield c


@pytest.fixture(autouse=True)
def _output_root(tmp_path, monkeypatch):
    """Output root == per-test tmp_path (WISPER_OUTPUT_DIR)."""
    monkeypatch.setenv("WISPER_OUTPUT_DIR", str(tmp_path))
    return tmp_path


from . import _seed


def _reg(path, text: str = "", **kwargs) -> Path:
    """Write a transcript ``<stem>.md`` in the output root and register it.

    A companion (``.summary.md`` etc.) is written without a row.
    """
    from wisper_transcribe import transcript_store

    kwargs.setdefault("encoding", "utf-8")
    path = Path(path)
    path.write_text(text, **kwargs)
    if path.name.endswith(".md") and not path.name.endswith(".summary.md"):
        transcript_store.register(path, origin="reconcile")
    return path


def _tid(md: Path) -> int:
    """The database id of a registered transcript ``.md``."""
    from wisper_transcribe import transcript_locations

    loc = transcript_locations.locate_path(md)
    assert loc is not None, md
    return loc.id


@pytest.fixture(autouse=True)
def _output_root(tmp_path, monkeypatch):
    """The output root is the per-test ``tmp_path`` (``WISPER_OUTPUT_DIR``).

    Routes and ``transcript_store`` must agree on one root, so registration and
    the location API see the same files the test writes.
    """
    monkeypatch.setenv("WISPER_OUTPUT_DIR", str(tmp_path))
    return tmp_path


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Static-asset cache-busting -- keyed to file mtime, not app_version, so a
# dev-mode edit to app.js/tailwind.min.css busts the browser's cache
# immediately (no process restart happens for a static-file-only edit; a
# static app_version query string would otherwise be reused unchanged
# across every edit in a session).
# ---------------------------------------------------------------------------


def test_static_mtime_matches_real_file_mtime():
    from wisper_transcribe.web.routes import _STATIC_DIR, _static_mtime

    expected = str(int((_STATIC_DIR / "app.js").stat().st_mtime))
    assert _static_mtime("app.js") == expected


def test_static_mtime_falls_back_to_app_version_for_missing_file():
    from wisper_transcribe.web.routes import _app_version, _static_mtime

    assert _static_mtime("does-not-exist.js") == _app_version


def test_static_mtime_changes_when_file_is_touched(tmp_path, monkeypatch):
    from wisper_transcribe.web import routes as routes_module

    fake_static = tmp_path
    fake_file = fake_static / "app.js"
    fake_file.write_text("// v1", encoding="utf-8")
    monkeypatch.setattr(routes_module, "_STATIC_DIR", fake_static)

    first = routes_module._static_mtime("app.js")

    import os
    import time
    time.sleep(0.01)
    fake_file.write_text("// v2", encoding="utf-8")
    os.utime(fake_file, (time.time() + 5, time.time() + 5))

    second = routes_module._static_mtime("app.js")
    assert first != second


def test_dashboard_html_includes_mtime_cache_buster(client, tmp_path):
    from wisper_transcribe.web.routes import _static_mtime

    with patch("wisper_transcribe.speaker_manager.load_profiles", return_value={}), \
         patch("wisper_transcribe.web.routes.dashboard.load_config", return_value={}), \
         patch("wisper_transcribe.web.routes.dashboard.get_device", return_value="cpu"):
        resp = client.get("/")

    body = resp.text
    assert f"/static/app.js?v={_static_mtime('app.js')}" in body
    assert f"/static/tailwind.min.css?v={_static_mtime('tailwind.min.css')}" in body


def test_dashboard_returns_200(client, tmp_path):
    with patch("wisper_transcribe.speaker_manager.load_profiles", return_value={}), \
         patch("wisper_transcribe.web.routes.dashboard.load_config", return_value={}), \
         patch("wisper_transcribe.web.routes.dashboard.get_device", return_value="cpu"):
        resp = client.get("/")
    assert resp.status_code == 200
    assert b"wisper" in resp.content


def test_dashboard_shows_llm_provider_and_model(client, tmp_path, monkeypatch):
    """System card surfaces the configured LLM provider and resolved model name."""
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = {
        "llm_provider": "ollama",
        "llm_model": "llama3.1:8b",
        "llm_endpoint": "http://localhost:11434",
    }
    with patch("wisper_transcribe.speaker_manager.load_profiles", return_value={}), \
         patch("wisper_transcribe.web.routes.dashboard.load_config", return_value=cfg), \
         patch("wisper_transcribe.web.routes.dashboard.get_device", return_value="cpu"):
        resp = client.get("/")
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "LLM Provider" in body
    assert "ollama" in body
    assert "llama3.1:8b" in body
    # Local providers are always "Ready" — no key needed
    assert "Ready" in body


def test_dashboard_flags_cloud_provider_missing_key(client, tmp_path, monkeypatch):
    """A cloud provider with no env/config key shows the 'API key missing' hint."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = {
        "llm_provider": "anthropic",
        "llm_model": "",                 # blank → resolves to per-provider default
        "anthropic_api_key": "",
    }
    with patch("wisper_transcribe.speaker_manager.load_profiles", return_value={}), \
         patch("wisper_transcribe.web.routes.dashboard.load_config", return_value=cfg), \
         patch("wisper_transcribe.web.routes.dashboard.get_device", return_value="cpu"):
        resp = client.get("/")
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "anthropic" in body
    assert "API key missing" in body
    # Resolved default model is shown when llm_model is blank
    assert "claude-sonnet-5" in body


def test_dashboard_transcript_count_excludes_summaries(client, tmp_path, monkeypatch):
    """The dashboard's transcript count must exclude .summary.md sidecars,
    same as the Transcripts page — they are LLM-generated notes, not transcripts."""
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    monkeypatch.setenv("WISPER_OUTPUT_DIR", str(out_dir))
    _reg(out_dir / "session01.md", "# transcript")
    _reg(out_dir / "session01.summary.md", "# summary")
    _reg(out_dir / "session02.md", "# transcript 2")

    with patch("wisper_transcribe.speaker_manager.load_profiles", return_value={}), \
         patch("wisper_transcribe.web.routes.dashboard.load_config", return_value={}), \
         patch("wisper_transcribe.web.routes.dashboard.get_device", return_value="cpu"):
        resp = client.get("/")
    assert resp.status_code == 200
    body = resp.content.decode()
    # Two real transcripts, not three — the summary sidecar must not be counted.
    assert "2 transcripts in the archive" in body


def test_dashboard_jobs_partial_returns_200(client):
    resp = client.get("/jobs")
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Transcribe form
# ---------------------------------------------------------------------------


def test_transcribe_get_returns_200(client):
    resp = client.get("/transcribe")
    assert resp.status_code == 200
    assert b"audio" in resp.content.lower()


def test_transcribe_post_queues_job_and_redirects(client, tmp_path):
    """Posting a file to /transcribe creates a job and redirects to job detail."""
    audio_file = tmp_path / "test.mp3"
    audio_file.write_bytes(b"fake mp3")

    with open(audio_file, "rb") as f:
        resp = client.post(
            "/transcribe",
            files={"file": ("test.mp3", f, "audio/mpeg")},
            data={"model_size": "tiny", "language": "en", "device": "cpu"},
            follow_redirects=False,
        )

    assert resp.status_code == 303
    location = resp.headers["location"]
    assert location.startswith("/transcribe/jobs/")


def test_transcribe_post_submit_failure_deletes_the_upload(client, tmp_path, monkeypatch):
    """When the job's history row can't be written, the upload is refused with
    submit_failed and its temp folder is removed."""
    import tempfile
    from wisper_transcribe import job_history

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))

    def boom(job, data_dir=None):
        raise RuntimeError("database busy")

    monkeypatch.setattr(job_history, "record_required", boom)
    audio_file = tmp_path / "test.mp3"
    audio_file.write_bytes(b"fake mp3")

    with open(audio_file, "rb") as f:
        resp = client.post(
            "/transcribe",
            files={"file": ("test.mp3", f, "audio/mpeg")},
            data={"model_size": "tiny"},
            follow_redirects=False,
        )

    assert resp.status_code == 303
    assert resp.headers["location"] == "/transcribe?error=submit_failed"
    assert not any(p.name.startswith("wisper_upload_") for p in tmp_path.iterdir())


def test_transcribe_post_streams_large_upload_correctly(client, tmp_path):
    """Uploads are streamed to disk in 1 MiB chunks rather than
    buffered whole into memory. A payload spanning multiple chunks must
    still land on disk byte-for-byte before the job is submitted."""
    payload = b"A" * (1 << 20) + b"B" * (1 << 19)  # 1.5 MiB, crosses a chunk boundary

    captured: dict = {}

    class _FakeJob:
        id = "fake-job-id"

    def _fake_submit(input_path, **kwargs):
        captured["content"] = Path(input_path).read_bytes()
        return _FakeJob()

    with patch.object(client.app.state.job_queue, "submit", side_effect=_fake_submit):
        resp = client.post(
            "/transcribe",
            files={"file": ("test.mp3", payload, "audio/mpeg")},
            data={},
            follow_redirects=False,
        )

    assert resp.status_code == 303
    # Every early refusal is also a 303; the location names which one it was.
    assert resp.headers["location"] == "/transcribe/jobs/fake-job-id"
    assert captured.get("content") == payload


def test_job_stream_serves_lines_after_log_trimming(client, tmp_path):
    """Once Job.log_lines has been trimmed (log_lines_dropped > 0), the
    SSE stream must still serve the retained lines using the translated
    index instead of crashing or resending stale data."""
    from wisper_transcribe.web.jobs import Job, COMPLETED
    from datetime import datetime

    job = Job(
        id="trim-test-job",
        status=COMPLETED,
        created_at=datetime.now(),
        input_path=str(tmp_path / "audio.mp3"),
        kwargs={},
        finished_at=datetime.now(),
    )
    # Simulate a job that appended far more than _MAX_LOG_LINES: only the
    # tail is retained, and log_lines_dropped records how much was trimmed.
    job.log_lines = ["line 998", "line 999"]
    job.log_lines_dropped = 998

    client.app.state.job_queue._jobs[job.id] = job

    with client.stream("GET", f"/transcribe/jobs/{job.id}/stream") as resp:
        body = "".join(resp.iter_text())

    assert '"line 998"' in body
    assert '"line 999"' in body
    assert '"status": "completed"' in body


def test_job_page_stream_starts_after_rendered_lines(client, tmp_path):
    """The job page renders the log it has, so its stream starts after those
    lines."""
    from wisper_transcribe.web.jobs import Job, COMPLETED, RUNNING
    from datetime import datetime

    job = Job(id="after-test-job", status=RUNNING, created_at=datetime.now(),
              input_path=str(tmp_path / "audio.mp3"), kwargs={})
    job.log_lines = ["line 5", "line 6", "line 7"]
    job.log_lines_dropped = 5
    client.app.state.job_queue._jobs[job.id] = job

    page = client.get(f"/transcribe/jobs/{job.id}").text
    data = _job_page_data(page)
    assert (data["jobId"], data["logAfter"]) == (job.id, "8")

    job.status = COMPLETED  # so the streams below end

    with client.stream("GET", f"/transcribe/jobs/{job.id}/stream?after=7") as resp:
        body = "".join(resp.iter_text())
    assert '"line 7"' in body and '"line 6"' not in body
    with client.stream("GET", f"/transcribe/jobs/{job.id}/stream?after=8") as resp:
        body = "".join(resp.iter_text())
    assert '"type": "log"' not in body and '"status": "completed"' in body


def test_transcribe_post_empty_upload_still_queues(client, tmp_path):
    """An empty upload is still accepted at the route layer (the chunked
    read loop must not choke on an immediate EOF) -- validation of the
    resulting empty file happens downstream in the job itself."""
    resp = client.post(
        "/transcribe",
        files={"file": ("empty.mp3", b"", "audio/mpeg")},
        data={},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/transcribe/jobs/")


@pytest.mark.parametrize("field,bad_value", [
    ("model_size", "not-a-real-model"),
    ("device", "quantum"),
    ("compute_type", "bfloat9000"),
])
def test_transcribe_post_invalid_enum_redirects_with_generic_error(client, tmp_path, field, bad_value):
    """model_size/device/compute_type are validated against the same
    canonical enums the CLI uses. An invalid value redirects to /transcribe
    with a generic error code — never the raw value (CLAUDE.md: never echo
    user input into a redirect)."""
    audio_file = tmp_path / "test.mp3"
    audio_file.write_bytes(b"fake mp3")

    with open(audio_file, "rb") as f:
        resp = client.post(
            "/transcribe",
            files={"file": ("test.mp3", f, "audio/mpeg")},
            data={field: bad_value},
            follow_redirects=False,
        )

    assert resp.status_code == 303
    assert resp.headers["location"] == "/transcribe?error=invalid_option"
    assert bad_value not in resp.headers["location"]


@pytest.mark.parametrize("filename,mime", [
    ("session.mp4",  "video/mp4"),
    ("session.mkv",  "video/x-matroska"),
    ("session.mov",  "video/quicktime"),
    ("session.webm", "video/webm"),
])
def test_transcribe_post_accepts_video_upload(client, tmp_path, filename, mime):
    """Video files are accepted by the upload route and queued as jobs."""
    video_file = tmp_path / filename
    video_file.write_bytes(b"fake video")
    with open(video_file, "rb") as f:
        resp = client.post(
            "/transcribe",
            files={"file": (filename, f, mime)},
            data={},
            follow_redirects=False,
        )
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/transcribe/jobs/")


def test_transcribe_output_dir_field_is_ignored(client, tmp_path):
    """An output_dir form field is ignored and doesn't cause a 422."""
    audio_file = tmp_path / "test.mp3"
    audio_file.write_bytes(b"fake mp3")
    with open(audio_file, "rb") as f:
        resp = client.post(
            "/transcribe",
            files={"file": ("test.mp3", f, "audio/mpeg")},
            data={"output_dir": "/etc/passwd"},
            follow_redirects=False,
        )
    # Unknown form fields are silently ignored; job must queue normally
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/transcribe/jobs/")


def test_job_detail_returns_200(client, tmp_path):
    """Job detail page renders correctly for an existing job."""
    audio_file = tmp_path / "test.mp3"
    audio_file.write_bytes(b"fake")
    with open(audio_file, "rb") as f:
        post_resp = client.post(
            "/transcribe",
            files={"file": ("test.mp3", f, "audio/mpeg")},
            data={},
            follow_redirects=False,
        )
    job_url = post_resp.headers["location"]
    resp = client.get(job_url)
    assert resp.status_code == 200


def test_job_detail_unknown_returns_404(client):
    resp = client.get("/transcribe/jobs/nonexistent-id-xyz")
    assert resp.status_code == 404


def test_job_detail_nav_contains_config_link(client, tmp_path):
    """The Config nav link must be present on the job detail page ."""
    audio_file = tmp_path / "nav_test.mp3"
    audio_file.write_bytes(b"fake")
    with open(audio_file, "rb") as f:
        post_resp = client.post(
            "/transcribe",
            files={"file": ("nav_test.mp3", f, "audio/mpeg")},
            data={},
            follow_redirects=False,
        )
    job_url = post_resp.headers["location"]
    resp = client.get(job_url)
    assert resp.status_code == 200
    assert b'href="/config"' in resp.content


def test_cancel_job_redirects(client, tmp_path):
    """POST /transcribe/jobs/<id>/cancel marks job cancelled and redirects."""
    audio_file = tmp_path / "test.mp3"
    audio_file.write_bytes(b"fake")
    with open(audio_file, "rb") as f:
        post_resp = client.post(
            "/transcribe",
            files={"file": ("test.mp3", f, "audio/mpeg")},
            data={},
            follow_redirects=False,
        )
    job_url = post_resp.headers["location"]
    job_id = job_url.split("/")[-1]

    cancel_resp = client.post(f"/transcribe/jobs/{job_id}/cancel", follow_redirects=False)
    assert cancel_resp.status_code == 303
    assert cancel_resp.headers["location"] == job_url


# ---------------------------------------------------------------------------
# Transcripts
# ---------------------------------------------------------------------------


def test_transcripts_list_empty(client, tmp_path):
    with patch("wisper_transcribe.web.routes.transcripts.get_output_root", return_value=tmp_path), \
         patch("wisper_transcribe.web.routes.transcripts.get_data_dir", return_value=tmp_path):
        resp = client.get("/transcripts")
    assert resp.status_code == 200


def test_transcripts_list_shows_files(client, tmp_path):
    _reg(tmp_path / "session01.md", "---\ntitle: session01\n---\n\n**Alice**: Hello.")
    resp = client.get("/transcripts")
    assert resp.status_code == 200
    assert b"session01" in resp.content


# ---------------------------------------------------------------------------
# Recordings awaiting transcription (surfaced at the top of /transcripts) --
# status "completed" with audio on disk, never auto-queued for the full
# diarized pass; see _submit_recording_transcription's docstring.
# ---------------------------------------------------------------------------

def _seed_completed_recording(tmp_path, **overrides):
    from wisper_transcribe.recording_manager import create_recording, save_recording

    rec = create_recording(
        voice_channel_id="", guild_id="", data_dir=tmp_path, source="local",
        name=overrides.pop("name", None),
    )
    rec.status = "completed"
    audio = tmp_path / "recordings" / rec.id / "combined.wav"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b"RIFF....")
    rec.combined_path = audio
    for k, v in overrides.items():
        setattr(rec, k, v)
    save_recording(rec, tmp_path)
    return rec


def test_pending_recordings_includes_completed_with_audio(tmp_path):
    from wisper_transcribe.web.routes.transcripts import _pending_recordings

    rec = _seed_completed_recording(tmp_path, name="Session 14")
    pending, live_draft_ids = _pending_recordings(tmp_path)
    assert [r.id for r in pending] == [rec.id]
    assert live_draft_ids == set()


def test_pending_recordings_excludes_non_completed_statuses(tmp_path, monkeypatch):
    from wisper_transcribe.recording_manager import save_recording

    from wisper_transcribe.web.routes.transcripts import _pending_recordings

    from wisper_transcribe import recording_manager as rm
    from wisper_transcribe.path_utils import get_output_dir
    from wisper_transcribe import transcript_locations

    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    for status in ("recording", "failed", "degraded"):
        rec = _seed_completed_recording(tmp_path, name=f"rec-{status}")
        rec.status = status
        save_recording(rec, tmp_path)
    transcribed = _seed_completed_recording(tmp_path, name="rec-transcribed")
    md = _reg(get_output_dir() / f"{transcribed.id}.md", "x")
    rm.link_transcript(transcribed.id, transcript_locations.locate_path(md).id, tmp_path)
    busy = _seed_completed_recording(tmp_path, name="rec-transcribing")
    from ._seed import seed_job
    seed_job("22222222-2222-4222-8222-222222222222", status="running",
             recording_id=busy.id, data_dir=tmp_path)

    pending, _ = _pending_recordings(tmp_path)
    assert pending == []


def test_pending_recordings_excludes_completed_without_audio_file(tmp_path):
    from wisper_transcribe.recording_manager import create_recording

    from wisper_transcribe.web.routes.transcripts import _pending_recordings

    create_recording(voice_channel_id="", guild_id="", data_dir=tmp_path, source="local")
    # combined_path stays None -- capture ended with no audio at all
    pending, _ = _pending_recordings(tmp_path)
    assert pending == []


def test_pending_recordings_detects_live_draft(tmp_path):
    from wisper_transcribe.web.routes.transcripts import _pending_recordings

    rec = _seed_completed_recording(tmp_path)
    live_path = _reg(tmp_path / "recordings" / rec.id / "live_transcript.md", "# Live transcript\n", encoding="utf-8")

    pending, live_draft_ids = _pending_recordings(tmp_path)
    assert live_draft_ids == {rec.id}


def test_pending_recordings_sorted_newest_first(tmp_path):
    from datetime import datetime, timedelta, timezone

    from wisper_transcribe.recording_manager import save_recording
    from wisper_transcribe.web.routes.transcripts import _pending_recordings

    older = _seed_completed_recording(tmp_path, name="older")
    newer = _seed_completed_recording(tmp_path, name="newer")
    older.started_at = datetime.now(timezone.utc) - timedelta(hours=1)
    newer.started_at = datetime.now(timezone.utc)
    save_recording(older, tmp_path)
    save_recording(newer, tmp_path)

    pending, _ = _pending_recordings(tmp_path)
    assert [r.id for r in pending] == [newer.id, older.id]


def test_transcripts_page_shows_awaiting_transcription_section(client, tmp_path):
    rec = _seed_completed_recording(tmp_path, name="Session 14 — the ambush")
    with patch("wisper_transcribe.web.routes.transcripts.get_output_root", return_value=tmp_path), \
         patch("wisper_transcribe.web.routes.transcripts.get_data_dir", return_value=tmp_path):
        resp = client.get("/transcripts")
    assert resp.status_code == 200
    assert "Awaiting transcription" in resp.text
    assert "Session 14" in resp.text
    assert f"/recordings/{rec.id}/transcribe" in resp.text


def test_transcripts_page_omits_section_when_nothing_pending(client, tmp_path):
    with patch("wisper_transcribe.web.routes.transcripts.get_output_root", return_value=tmp_path), \
         patch("wisper_transcribe.web.routes.transcripts.get_data_dir", return_value=tmp_path):
        resp = client.get("/transcripts")
    assert "Awaiting transcription" not in resp.text


def test_transcript_detail_returns_200(client, tmp_path):
    md = _reg(tmp_path / "session01.md",
        "---\ntitle: Session 01\ndate_processed: '2026-04-07'\nduration: '1:00:00'\n"
        "speakers:\n  - name: Alice\n    role: DM\n---\n\n**Alice** *(00:00)*: Hello."
    )
    tid = _tid(md)
    resp = client.get(f"/transcripts/{tid}")
    assert resp.status_code == 200
    assert b"Session 01" in resp.content


def test_transcript_detail_not_found(client, tmp_path):
    resp = client.get("/transcripts/999999", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/transcripts?error=not_found"


def test_transcript_detail_invalid_name_rejected(client):
    # Path traversal attempts are rejected (400) or normalised away (404)
    resp = client.get("/transcripts/../../etc")
    assert resp.status_code in (400, 404, 422)


def test_transcript_detail_unicode_filename(client, tmp_path):
    """Filenames with spaces, em-dashes, and special chars should work (400 fix)."""
    stem = "Episode 2 \u2013 O Captain! My (Dead) Captain!"
    md = _reg(tmp_path / f"{stem}.md",
        "---\ntitle: Episode 2\nspeakers:\n  - name: Alice\n    role: DM\n---\n\n**Alice**: Hello.",
        encoding="utf-8",
    )
    tid = _tid(md)
    resp = client.get(f"/transcripts/{tid}")
    assert resp.status_code == 200
    assert b"Episode 2" in resp.content


def test_fix_speaker_unicode_filename_no_latin1_error(client, tmp_path):
    """POST /fix-speaker redirect must not raise UnicodeEncodeError for non-ASCII names."""
    stem = "Episode 2 \u2013 O Captain! My (Dead) Captain!"
    md = _reg(tmp_path / f"{stem}.md",
        "---\nspeakers:\n  - name: SPEAKER_00\n    role: ''\n---\n\n**SPEAKER_00**: Hello.",
        encoding="utf-8",
    )
    tid = _tid(md)
    resp = client.post(
        f"/transcripts/{tid}/fix-speaker",
        data={"old_name": "SPEAKER_00", "new_name": "Alice"},
        follow_redirects=False,
    )
    # Must not 500; redirect Location header must be ASCII-safe (percent-encoded)
    assert resp.status_code == 303
    location = resp.headers["location"]
    location.encode("latin-1")  # would raise if non-ASCII slipped through


def test_transcript_download(client, tmp_path):
    md = _reg(tmp_path / "session01.md", "# Session 01\n\n**Alice**: Hello.")
    tid = _tid(md)
    resp = client.get(f"/transcripts/{tid}/download")
    assert resp.status_code == 200
    assert b"Session 01" in resp.content


def test_delete_transcript(client, tmp_path):
    md = _reg(tmp_path / "session01.md", "# Session 01\n\n**Alice**: Hello.")
    tid = _tid(md)
    resp = client.post(f"/transcripts/{tid}/delete", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/transcripts"
    assert not md.exists()


def test_delete_transcript_unknown_id_redirects(client, tmp_path):
    resp = client.post("/transcripts/999999/delete", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/transcripts?error=not_found"


def test_fix_speaker_renames_in_transcript(client, tmp_path):
    md = _reg(tmp_path / "session01.md",
        "---\nspeakers:\n  - name: SPEAKER_00\n    role: ''\n---\n"
        "\n**SPEAKER_00** *(00:00)*: Hello."
    )
    tid = _tid(md)
    resp = client.post(
        f"/transcripts/{tid}/fix-speaker",
        data={"old_name": "SPEAKER_00", "new_name": "Alice"},
        follow_redirects=False,
    )
    assert resp.status_code in (303, 200)
    content = md.read_text()
    assert "Alice" in content
    assert "SPEAKER_00" not in content


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def test_config_get_returns_200(client):
    with patch("wisper_transcribe.web.routes.config.load_config", return_value={"model": "medium"}), \
         patch("wisper_transcribe.web.routes.config.get_config_path", return_value=Path("/tmp/config.toml")):
        resp = client.get("/config")
    assert resp.status_code == 200
    assert b"model" in resp.content


@pytest.mark.parametrize("platform,expected_label", [
    ("darwin", "Open in Finder"),
    ("win32", "Open in Explorer"),
    ("linux", "Show in Files"),
])
def test_config_get_uses_os_specific_open_label(client, platform, expected_label):
    """The data-dir button verb must match the host OS file manager."""
    with patch("wisper_transcribe.web.routes.config.load_config", return_value={}), \
         patch("wisper_transcribe.web.routes.config.get_config_path", return_value=Path("/tmp/config.toml")), \
         patch("wisper_transcribe.web.routes.config.sys.platform", platform):
        resp = client.get("/config")
    assert resp.status_code == 200
    assert expected_label.encode() in resp.content


def test_config_open_data_dir_get_is_rejected(client):
    """Open-data-dir spawns an OS process (state-changing), so the GET
    verb — triggerable cross-site via <img src=...> — must not be routed."""
    with patch("subprocess.Popen") as mock_popen:
        resp = client.get("/config/open-data-dir")
    assert resp.status_code == 405
    mock_popen.assert_not_called()


def test_config_open_data_dir_post_opens_file_manager(client, tmp_path):
    with patch("wisper_transcribe.config.get_data_dir", return_value=tmp_path), \
         patch("subprocess.Popen") as mock_popen:
        resp = client.post("/config/open-data-dir")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    mock_popen.assert_called_once()
    # The spawned command targets the data dir, nothing user-controlled.
    assert str(tmp_path) in mock_popen.call_args.args[0]


def test_config_post_saves_and_redirects(client):
    with patch("wisper_transcribe.web.routes.config.load_config", return_value={}), \
         patch("wisper_transcribe.web.routes.config.save_config") as mock_save:
        resp = client.post(
            "/config",
            data={"model": "large-v3", "device": "cpu"},
            follow_redirects=False,
        )
    assert resp.status_code == 303
    assert "saved=1" in resp.headers["location"]
    mock_save.assert_called_once()


def test_config_post_bool_field_unchecked(client):
    """Unchecked checkbox should save as False, not missing key."""
    captured = {}

    def fake_save(cfg):
        captured.update(cfg)

    with patch("wisper_transcribe.web.routes.config.load_config", return_value={"vad_filter": True}), \
         patch("wisper_transcribe.web.routes.config.save_config", side_effect=fake_save):
        # Submit form WITHOUT the vad_filter checkbox
        client.post("/config", data={"model": "medium"}, follow_redirects=False)

    assert captured.get("vad_filter") is False


def test_config_llm_fields_visible(client):
    """LLM provider select and model input appear on the config page."""
    with patch("wisper_transcribe.web.routes.config.load_config",
               return_value={"llm_provider": "ollama", "llm_model": ""}), \
         patch("wisper_transcribe.web.routes.config.get_config_path",
               return_value=Path("/tmp/config.toml")):
        resp = client.get("/config")
    assert resp.status_code == 200
    assert b"llm_provider" in resp.content
    assert b"llm_model" in resp.content
    assert b"llm_endpoint" in resp.content
    assert b"llm_temperature" in resp.content
    assert b"anthropic_api_key" in resp.content


def test_config_post_saves_llm_fields(client):
    """Saving LLM provider, model, endpoint, and temperature persists correctly."""
    captured = {}

    def fake_save(cfg):
        captured.update(cfg)

    with patch("wisper_transcribe.web.routes.config.load_config", return_value={}), \
         patch("wisper_transcribe.web.routes.config.save_config", side_effect=fake_save):
        client.post(
            "/config",
            data={
                "llm_provider": "anthropic",
                "llm_model": "claude-sonnet-4-6",
                "llm_endpoint": "http://localhost:11434",
                "llm_temperature": "0.3",
            },
            follow_redirects=False,
        )

    assert captured.get("llm_provider") == "anthropic"
    assert captured.get("llm_model") == "claude-sonnet-4-6"
    assert captured.get("llm_temperature") == 0.3


def test_config_post_saves_api_key_when_non_empty(client):
    """A non-empty API key is saved to config."""
    captured = {}

    def fake_save(cfg):
        captured.update(cfg)

    with patch("wisper_transcribe.web.routes.config.load_config", return_value={}), \
         patch("wisper_transcribe.web.routes.config.save_config", side_effect=fake_save):
        client.post(
            "/config",
            data={"anthropic_api_key": "sk-ant-test123"},
            follow_redirects=False,
        )

    assert captured.get("anthropic_api_key") == "sk-ant-test123"


def test_config_post_does_not_overwrite_api_key_with_empty(client):
    """An empty API key field must not overwrite an existing key."""
    captured = {}

    def fake_save(cfg):
        captured.update(cfg)

    existing = {"anthropic_api_key": "sk-ant-existing"}
    with patch("wisper_transcribe.web.routes.config.load_config", return_value=dict(existing)), \
         patch("wisper_transcribe.web.routes.config.save_config", side_effect=fake_save):
        # Submit with blank API key
        client.post(
            "/config",
            data={"anthropic_api_key": ""},
            follow_redirects=False,
        )

    assert captured.get("anthropic_api_key") == "sk-ant-existing"


def test_ollama_status_running_with_models(client):
    """Returns running=True and parsed model list when Ollama responds."""
    fake_body = {
        "models": [
            {"name": "gemma4:e4b", "size": 9_600_000_000},
            {"name": "qwen3.6:27b", "size": 17_000_000_000},
        ]
    }
    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = fake_body

    with patch("wisper_transcribe.web.routes.config.load_config",
               return_value={"llm_endpoint": "http://localhost:11434"}), \
         patch("httpx.get", return_value=fake_resp):
        resp = client.get("/config/ollama-status")

    assert resp.status_code == 200
    data = resp.json()
    assert data["running"] is True
    assert len(data["models"]) == 2
    assert data["models"][0]["name"] == "gemma4:e4b"
    assert "GB" in data["models"][0]["size"]


def test_ollama_status_not_reachable(client):
    """Returns running=False when Ollama cannot be reached."""
    import httpx as _httpx

    with patch("wisper_transcribe.web.routes.config.load_config", return_value={}), \
         patch("httpx.get", side_effect=_httpx.ConnectError("refused")):
        resp = client.get("/config/ollama-status")

    assert resp.status_code == 200
    data = resp.json()
    assert data["running"] is False
    assert data["models"] == []


def test_ollama_status_running_no_models(client):
    """Returns running=True with empty list when Ollama is up but has no models."""
    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = {"models": []}

    with patch("wisper_transcribe.web.routes.config.load_config", return_value={}), \
         patch("httpx.get", return_value=fake_resp):
        resp = client.get("/config/ollama-status")

    assert resp.status_code == 200
    data = resp.json()
    assert data["running"] is True
    assert data["models"] == []


def test_lmstudio_status_running_with_models(client):
    """Returns running=True and model list when LM Studio responds."""
    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = {"data": [{"id": "phi-3"}, {"id": "llama-3.2-1b"}]}

    with patch("wisper_transcribe.web.routes.config.load_config",
               return_value={"llm_endpoint": "http://localhost:1234"}), \
         patch("httpx.get", return_value=fake_resp):
        resp = client.get("/config/lmstudio-status")

    assert resp.status_code == 200
    data = resp.json()
    assert data["running"] is True
    assert len(data["models"]) == 2
    assert data["models"][0]["name"] == "phi-3"


def test_lmstudio_status_not_reachable(client):
    """Returns running=False when LM Studio server is not running."""
    import httpx as _httpx

    with patch("wisper_transcribe.web.routes.config.load_config", return_value={}), \
         patch("httpx.get", side_effect=_httpx.ConnectError("refused")):
        resp = client.get("/config/lmstudio-status")

    assert resp.status_code == 200
    data = resp.json()
    assert data["running"] is False
    assert data["models"] == []


def test_lmstudio_status_running_no_models(client):
    """Returns running=True with empty list when server is up but nothing loaded."""
    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = {"data": []}

    with patch("wisper_transcribe.web.routes.config.load_config", return_value={}), \
         patch("httpx.get", return_value=fake_resp):
        resp = client.get("/config/lmstudio-status")

    assert resp.status_code == 200
    data = resp.json()
    assert data["running"] is True
    assert data["models"] == []


def test_lmstudio_status_uses_saved_config_endpoint(client):
    """Status check uses the saved config endpoint, not a query parameter."""
    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = {"data": []}

    with patch("wisper_transcribe.web.routes.config.load_config",
               return_value={"llm_endpoint": "http://myhost:1234"}), \
         patch("httpx.get", return_value=fake_resp) as mock_get:
        client.get("/config/lmstudio-status")

    mock_get.assert_called_once_with("http://myhost:1234/v1/models", timeout=3.0)


def test_ollama_status_uses_saved_config_endpoint(client):
    """Status check uses the saved config endpoint, not a query parameter."""
    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = {"models": []}

    with patch("wisper_transcribe.web.routes.config.load_config",
               return_value={"llm_endpoint": "http://myhost:11435"}), \
         patch("httpx.get", return_value=fake_resp) as mock_get:
        client.get("/config/ollama-status")

    mock_get.assert_called_once_with("http://myhost:11435/api/tags", timeout=3.0)


def test_ollama_cloud_catalog_running(client):
    """Returns running=True with parsed cloud-catalog model list."""
    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = {
        "models": [
            {"name": "gpt-oss:120b", "size": 65_000_000_000},
            {"name": "glm-4.7", "size": 696_000_000_000},
        ]
    }
    with patch("httpx.get", return_value=fake_resp) as mock_get:
        resp = client.get("/config/ollama-cloud-catalog")

    assert resp.status_code == 200
    data = resp.json()
    assert data["running"] is True
    assert {m["name"] for m in data["models"]} == {"gpt-oss:120b", "glm-4.7"}
    assert "GB" in data["models"][0]["size"]
    mock_get.assert_called_once_with("https://ollama.com/api/tags", timeout=5.0)


def test_ollama_cloud_catalog_network_error(client):
    """Network failure returns running=False with a generic error message."""
    import httpx as _httpx

    with patch("httpx.get", side_effect=_httpx.ConnectError("refused")):
        resp = client.get("/config/ollama-cloud-catalog")

    data = resp.json()
    assert data["running"] is False
    assert data["models"] == []
    assert data["error"] == "Could not reach ollama.com · check your network"


def _make_fake_sdk_page(items):
    """Build a SyncPage-like object with .data = items."""
    page = MagicMock()
    page.data = items
    return page


def test_anthropic_models_no_key_returns_error(client):
    """No env, no config, no form key → running=False with hint."""
    with patch("wisper_transcribe.web.routes.config.get_llm_api_key", return_value=None):
        resp = client.post("/config/anthropic-models")
    assert resp.status_code == 200
    data = resp.json()
    assert data["running"] is False
    assert "API key required" in data["error"]


def test_anthropic_models_running_with_models(client):
    """Returns chat models with display_name surfaced as `size`."""
    fake_models = [
        MagicMock(id="claude-sonnet-4-6", display_name="Claude Sonnet 4.6"),
        MagicMock(id="claude-haiku-4-5", display_name="Claude Haiku 4.5"),
    ]
    fake_anthropic = MagicMock()
    fake_anthropic.Anthropic.return_value.models.list.return_value = _make_fake_sdk_page(fake_models)

    with patch("wisper_transcribe.web.routes.config.get_llm_api_key", return_value="sk-ant-test"), \
         patch.dict("sys.modules", {"anthropic": fake_anthropic}):
        resp = client.post("/config/anthropic-models")

    assert resp.status_code == 200
    data = resp.json()
    assert data["running"] is True
    assert {m["name"] for m in data["models"]} == {"claude-sonnet-4-6", "claude-haiku-4-5"}
    assert data["models"][0]["size"] in {"Claude Sonnet 4.6", "Claude Haiku 4.5"}


def test_anthropic_models_form_key_takes_precedence(client):
    """A non-empty api_key in the form body overrides env/config resolution."""
    fake_anthropic = MagicMock()
    fake_anthropic.Anthropic.return_value.models.list.return_value = _make_fake_sdk_page([])

    with patch("wisper_transcribe.web.routes.config.get_llm_api_key",
               return_value="should-not-be-used") as resolver, \
         patch.dict("sys.modules", {"anthropic": fake_anthropic}):
        resp = client.post("/config/anthropic-models", data={"api_key": "sk-ant-from-form"})

    assert resp.status_code == 200
    # SDK was called with the form-supplied key, not the resolver's value
    fake_anthropic.Anthropic.assert_called_once_with(api_key="sk-ant-from-form")
    # Resolver is never consulted when form supplies a key
    resolver.assert_not_called()


def test_anthropic_models_api_error_returns_running_false(client):
    """An exception from the SDK is reported as running=False with a generic message."""
    fake_anthropic = MagicMock()
    fake_anthropic.Anthropic.return_value.models.list.side_effect = RuntimeError("401")

    with patch("wisper_transcribe.web.routes.config.get_llm_api_key", return_value="bad-key"), \
         patch.dict("sys.modules", {"anthropic": fake_anthropic}):
        resp = client.post("/config/anthropic-models")

    data = resp.json()
    assert data["running"] is False
    assert "Anthropic API call failed" in data["error"]
    # Error message must not leak the underlying exception text (e.g. could include key fragments)
    assert "401" not in data["error"]


def test_openai_models_filters_to_chat_only(client):
    """Whisper, dall-e, embedding, and instruct variants are filtered out."""
    fake_models = [
        MagicMock(id="gpt-4o-mini"),
        MagicMock(id="gpt-4-turbo"),
        MagicMock(id="o3-mini"),
        MagicMock(id="o1"),
        MagicMock(id="chatgpt-4o-latest"),
        MagicMock(id="whisper-1"),               # excluded
        MagicMock(id="dall-e-3"),                # excluded
        MagicMock(id="text-embedding-3-large"),  # excluded
        MagicMock(id="gpt-3.5-turbo-instruct"),  # excluded (instruct)
        MagicMock(id="gpt-4o-audio-preview"),    # excluded (audio)
        MagicMock(id="omni-moderation-latest"),  # excluded (moderation)
        MagicMock(id="babbage-002"),             # excluded (babbage)
    ]
    fake_openai = MagicMock()
    fake_openai.OpenAI.return_value.models.list.return_value = _make_fake_sdk_page(fake_models)

    with patch("wisper_transcribe.web.routes.config.get_llm_api_key", return_value="sk-test"), \
         patch.dict("sys.modules", {"openai": fake_openai}):
        resp = client.post("/config/openai-models")

    data = resp.json()
    assert data["running"] is True
    names = {m["name"] for m in data["models"]}
    assert names == {"gpt-4o-mini", "gpt-4-turbo", "o3-mini", "o1", "chatgpt-4o-latest"}


def test_google_models_filters_to_gemini_chat(client):
    """Embedding, AQA, and Imagen variants are filtered out; 'models/' prefix is stripped."""
    fake_models = [
        MagicMock(name="m1"),
        MagicMock(name="m2"),
        MagicMock(name="m3"),
        MagicMock(name="m4"),
        MagicMock(name="m5"),
    ]
    # MagicMock interprets `name=` as the mock's display name, so set the attribute manually
    fake_models[0].name = "models/gemini-2.0-flash"
    fake_models[1].name = "models/gemini-1.5-pro"
    fake_models[2].name = "models/text-embedding-004"    # excluded
    fake_models[3].name = "models/aqa"                   # excluded
    fake_models[4].name = "models/imagen-3.0-generate"   # excluded

    fake_genai = MagicMock()
    fake_genai.Client.return_value.models.list.return_value = iter(fake_models)

    with patch("wisper_transcribe.web.routes.config.get_llm_api_key", return_value="AIza-test"), \
         patch.dict("sys.modules", {"google.genai": fake_genai, "google": MagicMock(genai=fake_genai)}):
        resp = client.post("/config/google-models")

    data = resp.json()
    assert data["running"] is True
    names = {m["name"] for m in data["models"]}
    assert names == {"gemini-2.0-flash", "gemini-1.5-pro"}


def test_openai_models_sdk_missing(client):
    """SDK not installed returns a helpful install hint."""
    import sys
    with patch("wisper_transcribe.web.routes.config.get_llm_api_key", return_value="sk-test"), \
         patch.dict(sys.modules, {"openai": None}):
        resp = client.post("/config/openai-models")
    data = resp.json()
    assert data["running"] is False
    assert "wisper-transcribe[llm-openai]" in data["error"]


def test_anthropic_models_api_key_not_in_url(client):
    """The key must never appear in a URL — POST endpoints only."""
    # Sanity: GET should 405
    resp = client.get("/config/anthropic-models")
    assert resp.status_code == 405


def test_anthropic_models_oversized_key_rejected(client):
    """A multi-kilobyte api_key in the form is ignored (falls back to env/config)."""
    fake_anthropic = MagicMock()
    fake_anthropic.Anthropic.return_value.models.list.return_value = _make_fake_sdk_page([])

    with patch("wisper_transcribe.web.routes.config.get_llm_api_key",
               return_value="sk-ant-config") as resolver, \
         patch.dict("sys.modules", {"anthropic": fake_anthropic}):
        resp = client.post("/config/anthropic-models",
                           data={"api_key": "x" * 5000})

    assert resp.status_code == 200
    # Oversized form key was rejected → resolver was consulted, returning the config value
    resolver.assert_called_once_with("anthropic")
    fake_anthropic.Anthropic.assert_called_once_with(api_key="sk-ant-config")


def test_preset_add_valid_saves_preset(client):
    """POST /config/presets/add with valid snowflake IDs appends a preset and redirects."""
    captured = {}

    def fake_save(cfg):
        captured.update(cfg)

    with patch("wisper_transcribe.web.routes.config.load_config",
               return_value={"discord_presets": []}), \
         patch("wisper_transcribe.web.routes.config.save_config", side_effect=fake_save):
        resp = client.post(
            "/config/presets/add",
            data={
                "name": "Weekly D&D",
                "guild_id": "123456789012345678",
                "channel_id": "876543210987654321",
            },
            follow_redirects=False,
        )

    assert resp.status_code == 303
    assert "preset_saved=1" in resp.headers["location"]
    presets = captured.get("discord_presets", [])
    assert any(p["name"] == "Weekly D&D" for p in presets)
    assert any(p["guild_id"] == "123456789012345678" for p in presets)


def test_preset_add_invalid_snowflake_rejected(client):
    """POST /config/presets/add rejects a non-numeric guild_id and does not save."""
    with patch("wisper_transcribe.web.routes.config.load_config", return_value={}), \
         patch("wisper_transcribe.web.routes.config.save_config") as mock_save:
        resp = client.post(
            "/config/presets/add",
            data={
                "name": "My Game",
                "guild_id": "not-a-snowflake",
                "channel_id": "123456789012345678",
            },
            follow_redirects=False,
        )

    assert resp.status_code == 303
    assert "preset_error=invalid" in resp.headers["location"]
    mock_save.assert_not_called()


def test_preset_add_missing_name_rejected(client):
    """POST /config/presets/add rejects an empty preset name and does not save."""
    with patch("wisper_transcribe.web.routes.config.load_config", return_value={}), \
         patch("wisper_transcribe.web.routes.config.save_config") as mock_save:
        resp = client.post(
            "/config/presets/add",
            data={
                "name": "",
                "guild_id": "123456789012345678",
                "channel_id": "876543210987654321",
            },
            follow_redirects=False,
        )

    assert resp.status_code == 303
    assert "preset_error=invalid" in resp.headers["location"]
    mock_save.assert_not_called()


# ---------------------------------------------------------------------------
# Startup orphan sweep
# ---------------------------------------------------------------------------


def test_cleanup_recording_trash_removes_only_trash_dirs(tmp_path, monkeypatch):
    """Startup removes recordings/<id>/.wisper-trash-* left by an interrupted
    trim and touches nothing else in the recording's folder."""
    from wisper_transcribe.web.app import _cleanup_recording_trash

    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    rec_dir = tmp_path / "recordings" / "11111111-1111-1111-1111-111111111111"
    (rec_dir / ".wisper-trash-0" / "111").mkdir(parents=True)
    (rec_dir / ".wisper-trash-0" / "111" / "0000.wav").write_bytes(b"x")
    (rec_dir / ".wisper-trash-3").mkdir()
    (rec_dir / "per-user" / "222").mkdir(parents=True)
    (rec_dir / "per-user" / "222" / "0000.wav").write_bytes(b"x")
    (rec_dir / "combined.wav").write_bytes(b"x")
    (rec_dir / "trash-not-prefixed").mkdir()

    _cleanup_recording_trash()

    assert sorted(p.name for p in rec_dir.iterdir()) == ["combined.wav", "per-user", "trash-not-prefixed"]
    assert (rec_dir / "per-user" / "222" / "0000.wav").exists()


def test_cleanup_orphaned_uploads_removes_all_prefixes(tmp_path, monkeypatch):
    """The startup sweep removes wisper_upload_* folders and files, and the
    wisper_enroll_*/wisper_enrollsrc_* temp files, and leaves other entries."""
    import tempfile

    from wisper_transcribe.web.app import _cleanup_orphaned_uploads
    from wisper_transcribe.web.temp_uploads import temp_prefix

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))

    upload_dir = tmp_path / f"{temp_prefix('upload')}job-1"
    (upload_dir / "extracted").mkdir(parents=True)
    (upload_dir / "extracted" / "audio.wav").write_bytes(b"x")
    (upload_dir / "Session.mp4").write_bytes(b"x")
    upload = tmp_path / f"{temp_prefix('upload')}abc123.mp3"
    enroll = tmp_path / f"{temp_prefix('enroll')}def456.wav"
    enrollsrc = tmp_path / f"{temp_prefix('enrollsrc')}ghi789.mp3"
    other = tmp_path / "unrelated.txt"
    other_dir = tmp_path / "unrelated_dir"
    other_dir.mkdir()
    for f in (upload, enroll, enrollsrc, other):
        f.write_bytes(b"x")

    _cleanup_orphaned_uploads()

    assert not upload_dir.exists()
    assert not upload.exists()
    assert not enroll.exists()
    assert not enrollsrc.exists()
    assert other.exists()
    assert other_dir.exists()


# ---------------------------------------------------------------------------
# Speakers
# ---------------------------------------------------------------------------


def test_speakers_list_returns_200(client):
    with patch("wisper_transcribe.web.routes.speakers.load_profiles", return_value={}):
        resp = client.get("/speakers")
    assert resp.status_code == 200


def test_speakers_list_flags_profiles_from_old_model(client, tmp_path):
    from wisper_transcribe.config import EMBEDDING_SPACE
    from wisper_transcribe.models import SpeakerProfile

    def _p(key, space):
        return SpeakerProfile(name=key, display_name=key.title(), role="",
                              embedding=None, enrolled_date="",
                              enrollment_source="", embedding_space=space)

    profiles = {"alice": _p("alice", EMBEDDING_SPACE), "bob": _p("bob", "")}
    with patch("wisper_transcribe.web.routes.speakers.load_profiles", return_value=profiles):
        resp = client.get("/speakers")
    assert resp.status_code == 200
    assert resp.text.count("NEEDS RE-ENROLL") == 1
    assert "1 profile(s) were enrolled with an older speaker model" in resp.text


def test_speakers_list_shows_sessions_and_last_heard(client):
    from ._seed import seed_profile

    seed_profile("alice", "Alice", enrolled_date="2026-01-02")
    with patch("wisper_transcribe.web.routes.speakers.profile_activity",
               return_value={"alice": (4, "2026-03-05T19:00:00Z")}):
        resp = client.get("/speakers")
    assert resp.status_code == 200
    assert 'data-testid="speaker-sessions">4<' in resp.text
    assert "2026-03-05" in resp.text and "2026-01-02" in resp.text
    assert "SIM" not in resp.text  # no stored data behind it


def test_speakers_enroll_form_returns_200(client):
    resp = client.get("/speakers/enroll")
    assert resp.status_code == 200


def test_speakers_enroll_submit_enqueues_standalone_job(app, client, tmp_path, monkeypatch):
    """The standalone enroll POST streams the upload to disk, hands it to a
    JOB_ENROLL job (mode "standalone"), and redirects to the job page. The
    upload is renamed to wisper_enrollsrc_<job-id> so the startup sweep can't
    delete a pending job's file."""
    import tempfile as _tempfile

    from wisper_transcribe.web.jobs import JobQueue

    # This test asserts submit-time state (job fields + renamed upload on
    # disk). The app's live background worker races us to the job — if it
    # wins, _run_standalone_enroll fails (no ffmpeg in CI) and its finally
    # deletes the upload before our assertions run (flaked on CI 3.14).
    # Neutralise the runner so the on-disk state is deterministic either way.
    monkeypatch.setattr("wisper_transcribe.web.jobs.queue.run_enroll_job", lambda job, worker: None)

    monkeypatch.setattr(_tempfile, "tempdir", str(tmp_path))
    try:
        resp = client.post(
            "/speakers/enroll",
            data={"name": "TestSpeaker", "role": "DM", "notes": "n"},
            files={"audio": ("clip.mp3", b"fake audio bytes", "audio/mpeg")},
            follow_redirects=False,
        )
    finally:
        monkeypatch.setattr(_tempfile, "tempdir", None)

    assert resp.status_code == 303
    location = resp.headers["location"]
    assert location.startswith("/transcribe/jobs/")

    queue = app.state.job_queue
    job_id = location.rsplit("/", 1)[-1]
    job = queue.get(job_id)
    assert job is not None
    assert job.job_type == "enroll"
    assert job.enroll_mode == "standalone"
    assert job.enroll_params["profile_key"] == "testspeaker"
    assert job.enroll_params["display_name"] == "TestSpeaker"
    assert job.enroll_params["role"] == "DM"
    assert job.enroll_params["notes"] == "n"

    # Upload renamed out of the wisper_enroll_* sweep glob, owned by the job.
    upload = Path(job.input_path)
    from wisper_transcribe.web.temp_uploads import temp_prefix
    assert upload.name == f"{temp_prefix('enrollsrc')}{job.id}.mp3"
    assert upload.exists()
    assert not list(tmp_path.glob("wisper_enroll_*"))
    upload.unlink()  # the (unstarted) job would normally delete it


def test_speakers_enroll_submit_cleans_up_temp_file_when_submit_fails(client, tmp_path, monkeypatch):
    """If the job hand-off itself fails, the route still deletes the
    temp upload (ownership never transferred) and redirects with a generic
    error code."""
    import tempfile as _tempfile
    from wisper_transcribe.web.jobs import JobQueue

    monkeypatch.setattr(_tempfile, "tempdir", str(tmp_path))
    try:
        with patch.object(
            JobQueue, "submit_standalone_enroll", side_effect=RuntimeError("boom")
        ):
            resp = client.post(
                "/speakers/enroll",
                data={"name": "TestSpeaker", "role": "", "notes": ""},
                files={"audio": ("clip.mp3", b"fake audio bytes", "audio/mpeg")},
                follow_redirects=False,
            )
    finally:
        monkeypatch.setattr(_tempfile, "tempdir", None)

    assert resp.status_code == 303
    assert "error=enroll_failed" in resp.headers["location"]
    assert "boom" not in resp.headers["location"]
    assert not list(tmp_path.iterdir())  # no orphaned upload left behind


def test_speakers_remove_redirects(client, tmp_path):
    # Removal goes through speaker_manager.remove_profile(), so test against
    # the real database rather than mocking the route module.
    from wisper_transcribe.speaker_manager import load_profiles as _load

    _seed_profile_store(tmp_path)

    with patch.dict("os.environ", {"WISPER_DATA_DIR": str(tmp_path)}):
        resp = client.post("/speakers/alice/remove", follow_redirects=False)

    assert resp.status_code == 303
    assert _load(data_dir=tmp_path) == {}


def test_speakers_remove_deletes_reference_clip(client, tmp_path):
    """The web removal route deletes the .mp3 reference clip, not just
    the profile row."""
    emb_dir = _seed_profile_store(tmp_path)
    mp3_path = emb_dir / "alice.mp3"
    assert mp3_path.exists()

    with patch.dict("os.environ", {"WISPER_DATA_DIR": str(tmp_path)}):
        resp = client.post("/speakers/alice/remove", follow_redirects=False)

    assert resp.status_code == 303
    assert not mp3_path.exists()


def _seed_profile_store(tmp_path, key="alice", display="Alice", with_clip=True):
    """Insert a real profile into tmp_path's wisper.db (tmp_path is the data
    dir), optionally with a reference clip, and return the clips dir."""
    from ._seed import seed_profile

    emb_dir = tmp_path / "profiles" / "embeddings"
    emb_dir.mkdir(parents=True, exist_ok=True)
    if with_clip:
        (emb_dir / f"{key}.mp3").write_bytes(b"fake mp3")
    seed_profile(key, display, role="DM", data_dir=tmp_path,
                 enrolled_date="2026-04-07", enrollment_source="test.mp3")
    return emb_dir


def test_speakers_rename_rekeys_profile_and_moves_files(client, tmp_path):
    """The web rename route adopts the CLI's rekey semantic — the
    profile key changes and the .mp3 clip moves with it."""
    from wisper_transcribe.speaker_manager import load_profiles as _load

    emb_dir = _seed_profile_store(tmp_path)

    with patch.dict("os.environ", {"WISPER_DATA_DIR": str(tmp_path)}):
        resp = client.post(
            "/speakers/alice/rename",
            data={"new_name": "Alicia"},
            follow_redirects=False,
        )

    assert resp.status_code == 303
    assert resp.headers["location"] == "/speakers"
    profiles = _load(data_dir=tmp_path)
    assert "alice" not in profiles
    assert "alicia" in profiles
    assert profiles["alicia"].display_name == "Alicia"
    assert profiles["alicia"].embedding is not None
    assert (emb_dir / "alicia.mp3").exists()
    assert not (emb_dir / "alice.mp3").exists()


def test_speakers_rename_updates_campaign_membership(client, tmp_path):
    """A web rename rekeys campaign rosters too — membership (including
    the Discord ID binding) follows the profile instead of dangling."""
    from wisper_transcribe.campaign_manager import (
        add_member, bind_discord_id, create_campaign, load_campaigns,
    )

    _seed_profile_store(tmp_path)

    with patch.dict("os.environ", {"WISPER_DATA_DIR": str(tmp_path)}):
        campaign = create_campaign("Test Campaign", data_dir=tmp_path)
        add_member(campaign.slug, "alice", role="player", data_dir=tmp_path)
        bind_discord_id(campaign.slug, "alice", "123456789012345678", data_dir=tmp_path)

        resp = client.post(
            "/speakers/alice/rename",
            data={"new_name": "Alicia"},
            follow_redirects=False,
        )

        campaigns = load_campaigns(data_dir=tmp_path)

    assert resp.status_code == 303
    members = campaigns[campaign.slug].members
    assert "alice" not in members
    assert "alicia" in members
    assert members["alicia"].role == "player"
    assert members["alicia"].discord_user_id == "123456789012345678"
    assert members["alicia"].profile_key == "alicia"


def test_speakers_rename_collision_redirects_generic_error(client, tmp_path):
    """Renaming onto an existing key fails with a generic error code —
    the CLI's collision guard, without reflecting the submitted name."""
    from wisper_transcribe.models import SpeakerProfile
    from wisper_transcribe.speaker_manager import load_profiles as _load
    from tests._seed import save_profiles as _save

    emb_dir = _seed_profile_store(tmp_path)
    profiles = _load(data_dir=tmp_path)
    profiles["bob"] = SpeakerProfile(
        name="bob", display_name="Bob", role="",
        embedding=None,
        enrolled_date="2026-04-07", enrollment_source="t.mp3",
    )
    _save(profiles, data_dir=tmp_path)

    with patch.dict("os.environ", {"WISPER_DATA_DIR": str(tmp_path)}):
        resp = client.post(
            "/speakers/alice/rename",
            data={"new_name": "Bob"},
            follow_redirects=False,
        )

    assert resp.status_code == 303
    assert resp.headers["location"] == "/speakers?error=rename_failed"
    profiles = _load(data_dir=tmp_path)
    assert "alice" in profiles  # unchanged


def test_speakers_rename_invalid_key_redirects_generic_error(client, tmp_path):
    """A new name whose derived key fails the path-component guard is
    refused with a generic error code — never reflected into the redirect."""
    _seed_profile_store(tmp_path)

    with patch.dict("os.environ", {"WISPER_DATA_DIR": str(tmp_path)}):
        resp = client.post(
            "/speakers/alice/rename",
            data={"new_name": "evil/../../name"},
            follow_redirects=False,
        )

    assert resp.status_code == 303
    assert resp.headers["location"] == "/speakers?error=rename_failed"
    assert "evil" not in resp.headers["location"]


def test_speakers_rename_display_case_only_keeps_key(client, tmp_path):
    """Renaming to a name that derives the same key updates display_name
    without moving files or breaking the profile key."""
    from wisper_transcribe.speaker_manager import load_profiles as _load

    emb_dir = _seed_profile_store(tmp_path, display="alice")

    with patch.dict("os.environ", {"WISPER_DATA_DIR": str(tmp_path)}):
        resp = client.post(
            "/speakers/alice/rename",
            data={"new_name": "Alice"},
            follow_redirects=False,
        )

    assert resp.status_code == 303
    profiles = _load(data_dir=tmp_path)
    assert "alice" in profiles
    assert profiles["alice"].display_name == "Alice"
    assert (emb_dir / "alice.mp3").exists()


# ---------------------------------------------------------------------------
# LLM post-processing routes (refine / summarize / summary view)
# ---------------------------------------------------------------------------

_TRANSCRIPT_MD = (
    "---\ntitle: Session 01\ndate_processed: '2026-04-07'\n"
    "speakers:\n  - name: Alice\n    role: DM\n---\n\n"
    "**Alice** *(00:00)*: Hello, world."
)

_SUMMARY_MD = (
    "---\ntype: session-summary\nsource: \"session01.md\"\n"
    "generated_at: '2026-04-07T12:00:00'\nprovider: ollama\n"
    "model: \"llama3.1:8b\"\nrefined: false\n---\n\n"
    "# Session 01\n\n## Summary\n\nThe party gathered.\n"
)


def test_transcripts_list_excludes_summary_files(client, tmp_path):
    """Summary sidecars must not appear as independent cards in the transcript list."""
    _reg(tmp_path / "session01.md", _TRANSCRIPT_MD.replace("Session 01", "session01"))
    _reg(tmp_path / "session01.summary.md", _SUMMARY_MD)
    resp = client.get("/transcripts")
    assert resp.status_code == 200
    # The main transcript card should appear once
    assert resp.content.count(b"session01") >= 1
    # The summary card should NOT appear as a separate entry
    # (the summary is shown as an icon within the transcript card, not its own card)
    html = resp.content.decode()
    assert "session01.summary" not in html or html.count("session01.summary") <= 2  # href only


def test_transcript_detail_shows_summary_link(client, tmp_path):
    """When a .summary.md sidecar exists, the detail page shows the Campaign Notes panel."""
    md = _reg(tmp_path / "session01.md", _TRANSCRIPT_MD)
    _reg(tmp_path / "session01.summary.md", _SUMMARY_MD)
    tid = _tid(md)
    resp = client.get(f"/transcripts/{tid}")
    assert resp.status_code == 200
    assert b"Campaign Notes" in resp.content


def test_transcript_detail_no_summary_link_when_absent(client, tmp_path):
    """Without a sidecar the Campaign Notes panel must not appear."""
    md = _reg(tmp_path / "session01.md", _TRANSCRIPT_MD)
    tid = _tid(md)
    resp = client.get(f"/transcripts/{tid}")
    assert resp.status_code == 200
    assert b"Campaign Notes available" not in resp.content


@pytest.mark.filterwarnings("ignore:fix_vocabulary:UserWarning")
def test_post_refine_queues_job_and_redirects(client, tmp_path):
    """POST /transcripts/<id>/refine submits an LLM job and redirects."""
    md = _reg(tmp_path / "session01.md", _TRANSCRIPT_MD)
    tid = _tid(md)
    resp = client.post(f"/transcripts/{tid}/refine", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/transcribe/jobs/")


@pytest.mark.filterwarnings("ignore:fix_vocabulary:UserWarning")
def test_post_summarize_queues_job_and_redirects(client, tmp_path):
    """POST /transcripts/<id>/summarize submits an LLM job and redirects."""
    md = _reg(tmp_path / "session01.md", _TRANSCRIPT_MD)
    tid = _tid(md)
    resp = client.post(f"/transcripts/{tid}/summarize", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/transcribe/jobs/")


def test_post_refine_unknown_transcript_redirects(client, tmp_path):
    resp = client.post("/transcripts/999999/refine", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/transcripts?error=not_found"


def test_summary_detail_renders(client, tmp_path):
    """GET /transcripts/<id>/summary renders the summary markdown."""
    md = _reg(tmp_path / "session01.md", _TRANSCRIPT_MD)
    _reg(tmp_path / "session01.summary.md", _SUMMARY_MD)
    tid = _tid(md)
    resp = client.get(f"/transcripts/{tid}/summary")
    assert resp.status_code == 200
    assert b"Session 01" in resp.content
    assert b"Transcript" in resp.content  # back-link


def test_summary_detail_not_found(client, tmp_path):
    md = _reg(tmp_path / "session01.md", _TRANSCRIPT_MD)
    tid = _tid(md)
    resp = client.get(f"/transcripts/{tid}/summary")
    assert resp.status_code == 404


def test_summary_download(client, tmp_path):
    """GET /transcripts/<id>/summary/download serves the .summary.md file."""
    md = _reg(tmp_path / "session01.md", _TRANSCRIPT_MD)
    _reg(tmp_path / "session01.summary.md", _SUMMARY_MD)
    tid = _tid(md)
    resp = client.get(f"/transcripts/{tid}/summary/download")
    assert resp.status_code == 200
    assert b"session-summary" in resp.content


def test_delete_transcript_also_removes_summary(client, tmp_path):
    """Deleting a transcript removes the .summary.md sidecar too."""
    md = _reg(tmp_path / "session01.md", _TRANSCRIPT_MD)
    tid = _tid(md)
    sm = tmp_path / "session01.summary.md"
    sm.write_text(_SUMMARY_MD)
    resp = client.post(f"/transcripts/{tid}/delete", follow_redirects=False)
    assert resp.status_code == 303
    assert not md.exists()
    assert not sm.exists()


def test_delete_transcript_also_removes_diar_sidecar_and_audio(client, tmp_path):
    """(g) Deleting a transcript must also remove the _diar.json sidecar
    and the durable audio copy it references -- that audio exists only to
    back the (now-deleted) transcript's enrollment wizard, so leaving it
    behind would be a permanent leak."""
    import json

    md = _reg(tmp_path / "session01.md", _TRANSCRIPT_MD)
    tid = _tid(md)
    audio = tmp_path / "session01.mp3"
    audio.write_bytes(b"fake-audio")
    diar = tmp_path / "session01_diar.json"
    diar.write_text(json.dumps({
        "input_path": str(audio),
        "campaign": None,
        "diarization_segments": [{"start": 0.0, "end": 1.0, "speaker": "SPEAKER_00"}],
    }), encoding="utf-8")

    resp = client.post(f"/transcripts/{tid}/delete", follow_redirects=False)

    assert resp.status_code == 303
    assert not md.exists()
    assert not audio.exists()
    assert not diar.exists()


def test_delete_transcript_also_removes_excerpt_clips(client, tmp_path):
    """Deleting a transcript removes its <stem>_excerpt_*.mp3/.txt
    speaker-preview clips."""
    md = _reg(tmp_path / "session01.md", _TRANSCRIPT_MD)
    tid = _tid(md)
    clip_mp3 = tmp_path / "session01_excerpt_SPEAKER_00.mp3"
    clip_txt = tmp_path / "session01_excerpt_SPEAKER_00.txt"
    clip_mp3.write_bytes(b"fake mp3")
    clip_txt.write_text("Hello there")
    # A different transcript's excerpt with a similar prefix must survive.
    unrelated = tmp_path / "session01x_excerpt_SPEAKER_00.mp3"
    unrelated.write_bytes(b"unrelated")

    resp = client.post(f"/transcripts/{tid}/delete", follow_redirects=False)

    assert resp.status_code == 303
    assert not md.exists()
    assert not clip_mp3.exists()
    assert not clip_txt.exists()
    assert unrelated.exists()
    unrelated.unlink()


@pytest.mark.skipif(sys.platform == "win32", reason="'*' is not a legal filename character on Windows")
def test_delete_transcript_glob_metacharacter_stem_does_not_leak_other_clips(client, tmp_path):
    """A stem containing glob metacharacters ('mix*') must not delete another transcript's excerpt clips."""
    victim_stem = "mix*"
    victim_md = _reg(tmp_path / f"{victim_stem}.md", _TRANSCRIPT_MD)
    tid = _tid(victim_md)

    bystander_clip = tmp_path / "mix2_excerpt_SPEAKER_00.mp3"
    bystander_clip.write_bytes(b"unrelated transcript's clip")

    resp = client.post(f"/transcripts/{tid}/delete", follow_redirects=False)

    assert resp.status_code == 303
    assert not victim_md.exists()
    assert bystander_clip.exists()
    bystander_clip.unlink()


def test_delete_transcript_never_deletes_audio_outside_output_dir(client, tmp_path):
    """A legacy sidecar pointing at a path outside the output dir (e.g. a
    tempdir path) must never be deleted by the transcript-delete
    route -- only durable copies that actually live in the output dir."""
    import json

    md = _reg(tmp_path / "session01.md", _TRANSCRIPT_MD)
    tid = _tid(md)
    outside_dir = tmp_path.parent / "outside_audio_dir"
    outside_dir.mkdir(exist_ok=True)
    outside_audio = outside_dir / "session01.mp3"
    outside_audio.write_bytes(b"fake-audio")
    diar = tmp_path / "session01_diar.json"
    diar.write_text(json.dumps({
        "input_path": str(outside_audio),
        "campaign": None,
        "diarization_segments": [{"start": 0.0, "end": 1.0, "speaker": "SPEAKER_00"}],
    }), encoding="utf-8")

    resp = client.post(f"/transcripts/{tid}/delete", follow_redirects=False)

    assert resp.status_code == 303
    assert not md.exists()
    assert not diar.exists()
    assert outside_audio.exists()
    outside_audio.unlink()
    outside_dir.rmdir()


def test_transcribe_post_processing_flags_set_on_job(client, tmp_path):
    """Toggle checkboxes send 'on'; the job must have post_refine/post_summarize=True."""
    audio_file = tmp_path / "test.mp3"
    audio_file.write_bytes(b"fake mp3")
    with open(audio_file, "rb") as f:
        resp = client.post(
            "/transcribe",
            files={"file": ("test.mp3", f, "audio/mpeg")},
            # Browsers send "on" for checked checkboxes, not "1"
            data={"post_refine": "on", "post_summarize": "on"},
            follow_redirects=False,
        )
    assert resp.status_code == 303
    loc = resp.headers["location"]
    assert loc.startswith("/transcribe/jobs/")
    job_id = loc.split("/")[-1]
    job = client.app.state.job_queue.get(job_id)
    assert job is not None
    assert job.post_refine is True
    assert job.post_summarize is True


def test_transcribe_post_no_diarize_round_trips_to_queue(client, tmp_path, monkeypatch):
    """The Speakers `Off` cell submits no_diarize=on; the job kwarg must be True."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.web.jobs import Job
    import uuid

    fake_job = MagicMock(spec=Job)
    fake_job.id = str(uuid.uuid4())

    with patch("wisper_transcribe.web.routes.transcribe.get_output_root", return_value=tmp_path), \
         patch.object(client.app.state.job_queue, "submit", return_value=fake_job) as mock_submit:
        resp = client.post(
            "/transcribe",
            files={"file": ("audiobook.m4b", b"fake audio", "audio/mp4")},
            data={"no_diarize": "on", "num_speakers": ""},
            follow_redirects=False,
        )

    assert resp.status_code == 303
    call_kwargs = mock_submit.call_args.kwargs
    assert call_kwargs.get("no_diarize") is True
    assert call_kwargs.get("num_speakers") is None


def test_transcribe_post_default_no_diarize_is_false(client, tmp_path, monkeypatch):
    """Without the `Off` cell selected, no_diarize defaults to False."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.web.jobs import Job
    import uuid

    fake_job = MagicMock(spec=Job)
    fake_job.id = str(uuid.uuid4())

    with patch("wisper_transcribe.web.routes.transcribe.get_output_root", return_value=tmp_path), \
         patch.object(client.app.state.job_queue, "submit", return_value=fake_job) as mock_submit:
        resp = client.post(
            "/transcribe",
            files={"file": ("session.mp3", b"fake audio", "audio/mpeg")},
            follow_redirects=False,
        )

    assert resp.status_code == 303
    call_kwargs = mock_submit.call_args.kwargs
    assert call_kwargs.get("no_diarize") is False


def test_transcribe_post_with_vocab_file_sets_hotwords(client, tmp_path, monkeypatch):
    """Uploading a .txt vocab file parses and passes hotwords to the job queue."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.web.jobs import Job
    import uuid

    fake_job = MagicMock(spec=Job)
    fake_job.id = str(uuid.uuid4())

    vocab_content = b"# comment line\nAragorn\nGandalf\n\n  Frodo  \n"

    with patch("wisper_transcribe.web.routes.transcribe.get_output_root", return_value=tmp_path), \
         patch.object(client.app.state.job_queue, "submit", return_value=fake_job) as mock_submit:
        resp = client.post(
            "/transcribe",
            files={
                "file": ("session.mp3", b"fake audio", "audio/mpeg"),
                "vocab_file": ("vocab.txt", vocab_content, "text/plain"),
            },
            follow_redirects=False,
        )

    assert resp.status_code == 303
    call_kwargs = mock_submit.call_args.kwargs
    assert call_kwargs.get("hotwords") == ["Aragorn", "Gandalf", "Frodo"]


def test_transcribe_post_no_vocab_file_hotwords_is_none(client, tmp_path, monkeypatch):
    """Without a vocab file, hotwords is None (falls back to config defaults)."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.web.jobs import Job
    import uuid

    fake_job = MagicMock(spec=Job)
    fake_job.id = str(uuid.uuid4())

    with patch("wisper_transcribe.web.routes.transcribe.get_output_root", return_value=tmp_path), \
         patch.object(client.app.state.job_queue, "submit", return_value=fake_job) as mock_submit:
        resp = client.post(
            "/transcribe",
            files={"file": ("session.mp3", b"fake", "audio/mpeg")},
            follow_redirects=False,
        )

    assert resp.status_code == 303
    call_kwargs = mock_submit.call_args.kwargs
    assert call_kwargs.get("hotwords") is None


def test_speakers_rename_empty_name_no_change(client, tmp_path):
    # An empty new_name short-circuits before the route ever calls
    # speaker_manager.rename_profile(), so no profiles.json write happens --
    # verified against the real store.
    from wisper_transcribe.speaker_manager import load_profiles as _load

    _seed_profile_store(tmp_path)

    with patch.dict("os.environ", {"WISPER_DATA_DIR": str(tmp_path)}):
        resp = client.post(
            "/speakers/alice/rename",
            data={"new_name": ""},
            follow_redirects=False,
        )

    assert resp.status_code == 303
    assert _load(data_dir=tmp_path)["alice"].display_name == "Alice"  # unchanged


# ---------------------------------------------------------------------------
# Campaigns routes
# ---------------------------------------------------------------------------

def test_campaigns_index_empty(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    with patch("wisper_transcribe.web.routes.campaigns.load_campaigns", return_value={}), \
         patch("wisper_transcribe.web.routes.campaigns.load_profiles", return_value={}):
        resp = client.get("/campaigns")
    assert resp.status_code == 200
    assert "No campaigns" in resp.text


def test_campaigns_create_and_redirect(client, tmp_path, monkeypatch):
    """POST /campaigns creates a campaign and redirects via the server-generated slug."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.models import Campaign
    created_campaign = Campaign(slug="dnd-mondays", display_name="D&D Mondays",
                                created="2026-04-28", members={})

    with patch("wisper_transcribe.web.routes.campaigns.create_campaign",
               return_value=created_campaign) as mock_create:
        resp = client.post(
            "/campaigns",
            data={"display_name": "D&D Mondays"},
            follow_redirects=False,
        )

    assert resp.status_code == 303
    location = resp.headers.get("location", "")
    # Location must be the server-generated slug, not arbitrary user input
    assert "/campaigns/dnd-mondays" in location
    mock_create.assert_called_once_with("D&D Mondays")


def test_campaigns_create_empty_name_rejected(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    resp = client.post(
        "/campaigns",
        data={"display_name": "  "},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "error=invalid_name" in resp.headers.get("location", "")


@pytest.mark.parametrize("code,expected", [
    ("slug_taken", "campaign_exists"),
    ("taken", "campaign_exists"),
    ("folder_exists", "folder_taken"),
    ("invalid", "invalid_name"),
])
def test_campaigns_create_maps_campaign_errors(client, tmp_path, monkeypatch, code, expected):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import CampaignError

    with patch("wisper_transcribe.web.routes.campaigns.create_campaign",
               side_effect=CampaignError(code)):
        resp = client.post("/campaigns", data={"display_name": "Game"},
                           follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == f"/campaigns?error={expected}"


def test_campaigns_create_claims_the_folder(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    resp = client.post("/campaigns", data={"display_name": "My Game"},
                       follow_redirects=False)
    assert resp.status_code == 303
    from wisper_transcribe.config import get_output_root
    assert (get_output_root() / "My Game").is_dir()


def test_campaign_detail_shows_rebuild_button_with_transcripts(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import create_campaign

    create_campaign("My Game", data_dir=tmp_path)
    _seed.move_to_campaign("s1", "my-game")

    resp = client.get("/campaigns/my-game")
    assert resp.status_code == 200
    assert "Rebuild journal" in resp.text
    assert 'value="rebuild"' in resp.text


def test_campaign_detail_reorder_arrows_hidden_at_boundaries(client, tmp_path, monkeypatch):
    """First row has no 'move up' arrow, last row has no 'move down' arrow."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import create_campaign

    create_campaign("My Game", data_dir=tmp_path)
    for stem in ("s1", "s2", "s3"):
        _seed.move_to_campaign(stem, "my-game", data_dir=tmp_path)

    resp = client.get("/campaigns/my-game")
    assert resp.status_code == 200
    # Exactly 2 "up" forms (s2, s3) and 2 "down" forms (s1, s2) out of 3 rows.
    assert resp.text.count('name="direction" value="up"') == 2
    assert resp.text.count('name="direction" value="down"') == 2


def test_campaign_detail_hides_rebuild_button_with_no_transcripts(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import create_campaign

    create_campaign("My Game", data_dir=tmp_path)

    resp = client.get("/campaigns/my-game")
    assert resp.status_code == 200
    assert "Rebuild journal" not in resp.text


def test_campaign_detail_unknown_slug(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    with patch("wisper_transcribe.web.routes.campaigns.load_campaigns", return_value={}):
        resp = client.get("/campaigns/does-not-exist", follow_redirects=False)
    # Redirect with error, not a traceback
    assert resp.status_code == 303
    assert "error=not_found" in resp.headers.get("location", "")


def test_campaign_add_member_persists(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.models import SpeakerProfile, Campaign, CampaignMember
    import numpy as np

    # Create real campaign + profile
    (tmp_path / "profiles" / "embeddings").mkdir(parents=True)
    from wisper_transcribe.campaign_manager import create_campaign
    from tests._seed import save_profiles
    create_campaign("Test Game", data_dir=tmp_path)
    save_profiles(
        {"alice": SpeakerProfile(
            name="alice", display_name="Alice", role="",
            embedding=np.ones(4, dtype=np.float32) / 2, enrolled_date="2026-04-28",
            enrollment_source="test.mp3",
        )},
        data_dir=tmp_path,
    )

    resp = client.post(
        "/campaigns/test-game/members",
        data={"profile_key": "alice", "role": "DM", "character": ""},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "/campaigns/test-game" in resp.headers.get("location", "")

    from wisper_transcribe.campaign_manager import load_campaigns
    loaded = load_campaigns(tmp_path)
    assert "alice" in loaded["test-game"].members
    assert loaded["test-game"].members["alice"].role == "DM"



def test_every_template_form_posts_to_a_registered_route(app):
    """A form whose action has no route fails only when someone clicks it, and
    route tests that post to the route directly can't see it. Jinja
    expressions become ``1``, which fits both ``{slug}`` and ``{id:int}``
    parameters; an action that is wholly an expression is skipped."""
    import re
    from pathlib import Path

    from starlette.routing import Match

    import wisper_transcribe.web as web_pkg

    templates = Path(web_pkg.__file__).parent / "templates"
    missing, checked = [], 0
    for tpl in sorted(templates.glob("*.html")):
        for attrs in re.findall(r"<form\b([^>]*)>", tpl.read_text(encoding="utf-8"), re.S):
            action = re.search(r'action="([^"]*)"', attrs)
            if action is None:
                continue
            method = re.search(r'method="([^"]*)"', attrs)
            method = method.group(1).upper() if method else "GET"
            url = re.sub(r"\{\{.*?\}\}", "1", action.group(1)).split("?")[0]
            if not url.startswith("/"):
                continue
            checked += 1
            scope = {"type": "http", "path": url, "method": method}
            if not any(r.matches(scope)[0] == Match.FULL for r in app.routes):
                missing.append(f"{tpl.name}: {method} {action.group(1)}")
    assert checked > 30
    assert missing == []



# Redirect target -> the template its GET renders, for the error-code check.
_ERROR_PAGES = [
    (r"^/campaigns/X/journal$", "campaign_journal.html"),
    (r"^/campaigns(/X)?$", "campaigns.html"),
    (r"^/recordings/X$", "recording_detail.html"),
    (r"^/recordings$", "recordings.html"),
    (r"^/record$", "record.html"),
    (r"^/transcripts/X$", "transcript_detail.html"),
    (r"^/transcripts$", "transcripts.html"),
    (r"^/speakers/enroll$", "speaker_enroll_standalone.html"),
    (r"^/speakers$", "speakers.html"),
    (r"^/transcribe$", "transcribe.html"),
    (r"^/config$", "config.html"),
]


def test_every_redirect_error_code_is_shown_on_its_page():
    """A route that redirects with ``?error=<code>`` to a page that never
    mentions the code fails silently: the page just reloads. Each code must
    appear in the target template, unless that template prints any code it
    doesn't know (``{{ request.query_params.get('error') }}``)."""
    import re
    from pathlib import Path

    import wisper_transcribe.web as web_pkg

    web = Path(web_pkg.__file__).parent
    pairs = set()
    for route_file in (web / "routes").glob("*.py"):
        src = route_file.read_text(encoding="utf-8")
        for m in re.finditer(r'error_redirect\(\s*f?"([^"]+)"\s*,\s*"([a-z_]+)"', src):
            pairs.add((m.group(1), m.group(2), route_file.name))
        for m in re.finditer(r'url=f?"([^"?]+)\?error=([a-z_]+)', src):
            pairs.add((m.group(1), m.group(2), route_file.name))
    assert len(pairs) > 30

    unshown = []
    for base, code, route_file in sorted(pairs):
        shape = re.sub(r"\{[^}]*\}", "X", base)
        template = next((t for pat, t in _ERROR_PAGES if re.match(pat, shape)), None)
        if template is None:
            continue
        text = (web / "templates" / template).read_text(encoding="utf-8")
        prints_any = re.search(r"\{\{\s*request\.query_params\.get\(['\"]error['\"]\)\s*\}\}", text)
        if code not in text and not prints_any:
            unshown.append(f"{route_file}: {base}?error={code} ({template})")
    assert unshown == []


@pytest.mark.parametrize("url, message", [
    ("/record?error=missing_channel", "Choose a Discord server and voice channel"),
    ("/recordings?error=not_found", "That recording can't be found."),
    ("/transcripts?error=not_found", "That transcript can't be found."),
])
def test_error_codes_render_a_message(client, tmp_path, monkeypatch, url, message):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    resp = client.get(url)
    assert resp.status_code == 200
    assert message in resp.text


def test_campaign_add_member_without_a_choice_says_so(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import create_campaign
    create_campaign("Test Game", data_dir=tmp_path)

    resp = client.post("/campaigns/test-game/members", data={"profile_key": ""})
    assert resp.status_code == 200
    assert "Choose a speaker to add." in resp.text

def test_campaign_page_member_forms_add_and_remove(client, tmp_path, monkeypatch):
    """Drive the Campaign page's own Add member and remove forms."""
    import re

    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    import numpy as np
    from wisper_transcribe.campaign_manager import create_campaign, load_campaigns
    from wisper_transcribe.models import SpeakerProfile
    from tests._seed import save_profiles

    create_campaign("Test Game", data_dir=tmp_path)
    save_profiles(
        {"alice": SpeakerProfile(
            name="alice", display_name="Alice", role="",
            embedding=np.ones(4, dtype=np.float32) / 2, enrolled_date="2026-04-28",
            enrollment_source="test.mp3",
        )},
        data_dir=tmp_path,
    )

    page = client.get("/campaigns/test-game").text
    add = re.search(r'<form method="post" action="([^"]+)"[^>]*>\s*<select name="profile_key"', page)
    resp = client.post(add.group(1), data={"profile_key": "alice"}, follow_redirects=False)
    assert resp.status_code == 303
    assert "alice" in load_campaigns(tmp_path)["test-game"].members

    page = client.get("/campaigns/test-game").text
    remove = re.search(r'<form method="post" action="([^"]*/members/alice/remove)"', page)
    assert remove is not None
    resp = client.post(remove.group(1), follow_redirects=False)
    assert resp.status_code == 303
    assert "alice" not in load_campaigns(tmp_path)["test-game"].members

def test_campaign_add_unknown_profile_rejects(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import create_campaign
    create_campaign("Test Game", data_dir=tmp_path)

    with patch("wisper_transcribe.web.routes.campaigns.load_profiles", return_value={}):
        resp = client.post(
            "/campaigns/test-game/members",
            data={"profile_key": "nobody", "role": "", "character": ""},
            follow_redirects=False,
        )
    assert resp.status_code == 303
    assert "error=unknown_profile" in resp.headers.get("location", "")


def test_campaign_remove_member_does_not_delete_profile(client, tmp_path, monkeypatch):
    """Removing a member from a campaign never deletes the profile or embedding."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    import numpy as np
    from wisper_transcribe.models import SpeakerProfile
    from wisper_transcribe.campaign_manager import create_campaign, add_member
    from tests._seed import save_profiles

    (tmp_path / "profiles" / "embeddings").mkdir(parents=True)
    save_profiles(
        {"alice": SpeakerProfile(
            name="alice", display_name="Alice", role="",
            embedding=np.ones(4, dtype=np.float32) / 2, enrolled_date="2026-04-28",
            enrollment_source="test.mp3",
        )},
        data_dir=tmp_path,
    )
    create_campaign("Test Game", data_dir=tmp_path)
    add_member("test-game", "alice", data_dir=tmp_path)

    resp = client.post("/campaigns/test-game/members/alice/remove", follow_redirects=False)
    assert resp.status_code == 303
    # Profile and embedding must still exist
    from wisper_transcribe.speaker_manager import load_profiles
    assert load_profiles(tmp_path)["alice"].embedding is not None
    from wisper_transcribe.campaign_manager import get_campaign_profile_keys
    assert "alice" not in get_campaign_profile_keys("test-game", data_dir=tmp_path)


def test_campaign_remove_transcript_unlinks_stem(client, tmp_path, monkeypatch):
    """POST /campaigns/{slug}/transcripts/remove removes the session from the campaign."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import create_campaign, load_campaigns

    create_campaign("Test Game", data_dir=tmp_path)
    tid = _seed.move_to_campaign("session-01", "test-game", data_dir=tmp_path)

    resp = client.post(
        "/campaigns/test-game/transcripts/remove",
        data={"transcript_id": str(tid)},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "/campaigns/test-game" in resp.headers.get("location", "")
    assert "session-01" not in load_campaigns(tmp_path)["test-game"].transcripts


def test_campaign_remove_transcript_noop_for_absent_id(client, tmp_path, monkeypatch):
    """Removing an id not in the campaign redirects with not_found."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import create_campaign

    create_campaign("Test Game", data_dir=tmp_path)

    resp = client.post(
        "/campaigns/test-game/transcripts/remove",
        data={"transcript_id": "999999"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/campaigns/test-game?error=not_found"


def test_campaign_remove_transcript_rejects_non_integer_id(client, tmp_path, monkeypatch):
    """A non-integer transcript_id is rejected with 400."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import create_campaign

    create_campaign("Test Game", data_dir=tmp_path)

    for bad_id in ["../etc/passwd", "foo/bar", "stem\x00bad"]:
        resp = client.post(
            "/campaigns/test-game/transcripts/remove",
            data={"transcript_id": bad_id},
            follow_redirects=False,
        )
        assert resp.status_code == 400, f"expected 400 for id={bad_id!r}, got {resp.status_code}"


def test_campaign_remove_transcript_moves_it_to_the_root(client, tmp_path, monkeypatch):
    """Removing a session from a campaign moves its files to the root (keep both on a clash)."""
    from ._moves import claimed_campaign, placed_session
    from wisper_transcribe import transcript_locations

    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    cid, slug, folder = claimed_campaign("Test Game")
    tid, md = placed_session("S", campaign=slug, directory=tmp_path / folder)

    resp = client.post(f"/campaigns/{slug}/transcripts/remove",
                       data={"transcript_id": str(tid)}, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/campaigns/{slug}"
    assert (tmp_path / "S.md").exists()
    assert transcript_locations.locate(tid).campaign_id is None


def test_campaign_remove_transcript_locked_maps_to_a_fixed_code(client, tmp_path, monkeypatch):
    """A locked .md refuses the remove with ?error=locked and leaves the row in place."""
    from ._moves import claimed_campaign, placed_session, lock_os_replace
    from wisper_transcribe import transcript_locations

    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    cid, slug, folder = claimed_campaign("Test Game")
    tid, md = placed_session("S", campaign=slug, directory=tmp_path / folder)
    lock_os_replace(monkeypatch, {"S.md"})

    resp = client.post(f"/campaigns/{slug}/transcripts/remove",
                       data={"transcript_id": str(tid)}, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/campaigns/{slug}?error=locked"
    assert transcript_locations.locate(tid).campaign_id == cid  # unchanged

    page = client.get(resp.headers["location"]).text
    assert 'data-testid="move-error"' in page


def test_campaign_reorder_transcript_moves_up(client, tmp_path, monkeypatch):
    """POST /campaigns/{slug}/transcripts/reorder moves the session one position up."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import create_campaign, load_campaigns

    create_campaign("Test Game", data_dir=tmp_path)
    ids = {}
    for stem in ("s1", "s2", "s3"):
        ids[stem] = _seed.move_to_campaign(stem, "test-game", data_dir=tmp_path)

    resp = client.post(
        "/campaigns/test-game/transcripts/reorder",
        data={"transcript_id": str(ids["s3"]), "direction": "up"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "/campaigns/test-game" in resp.headers.get("location", "")
    assert load_campaigns(tmp_path)["test-game"].transcripts == ["s1", "s3", "s2"]


def test_campaign_reorder_transcript_moves_down(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import create_campaign, load_campaigns

    create_campaign("Test Game", data_dir=tmp_path)
    ids = {}
    for stem in ("s1", "s2", "s3"):
        ids[stem] = _seed.move_to_campaign(stem, "test-game", data_dir=tmp_path)

    resp = client.post(
        "/campaigns/test-game/transcripts/reorder",
        data={"transcript_id": str(ids["s1"]), "direction": "down"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert load_campaigns(tmp_path)["test-game"].transcripts == ["s2", "s1", "s3"]


def test_campaign_reorder_transcript_invalid_direction_rejected(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import create_campaign

    create_campaign("Test Game", data_dir=tmp_path)
    tid = _seed.move_to_campaign("s1", "test-game", data_dir=tmp_path)

    resp = client.post(
        "/campaigns/test-game/transcripts/reorder",
        data={"transcript_id": str(tid), "direction": "sideways"},
        follow_redirects=False,
    )
    assert resp.status_code == 400


def test_campaign_reorder_transcript_rejects_non_integer_id(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import create_campaign

    create_campaign("Test Game", data_dir=tmp_path)

    for bad_id in ["../etc/passwd", "foo/bar", "stem\x00bad"]:
        resp = client.post(
            "/campaigns/test-game/transcripts/reorder",
            data={"transcript_id": bad_id, "direction": "up"},
            follow_redirects=False,
        )
        assert resp.status_code == 400, f"expected 400 for id={bad_id!r}, got {resp.status_code}"


def test_campaign_reorder_transcript_stale_id_is_noop(client, tmp_path, monkeypatch):
    """An id not currently in the campaign (stale form submit) redirects cleanly, no 500."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import create_campaign

    create_campaign("Test Game", data_dir=tmp_path)

    resp = client.post(
        "/campaigns/test-game/transcripts/reorder",
        data={"transcript_id": "999999", "direction": "up"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/campaigns/test-game?error=not_found"


def test_campaign_journal_post_submits_job_and_redirects(client, tmp_path, monkeypatch):
    """POST /campaigns/{slug}/journal queues a journal job and redirects to it."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.web.jobs import Job
    from wisper_transcribe.campaign_manager import create_campaign
    import uuid

    create_campaign("My Game", data_dir=tmp_path)
    fake_job = MagicMock(spec=Job)
    fake_job.id = str(uuid.uuid4())

    with patch.object(client.app.state.job_queue, "submit_journal",
                      return_value=fake_job) as mock_submit:
        resp = client.post("/campaigns/my-game/journal",
                           data={"mode": "next"}, follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == f"/transcribe/jobs/{fake_job.id}"
    assert mock_submit.call_args.args[0] == "my-game"
    assert mock_submit.call_args.kwargs.get("fold_all") is False


def test_campaign_journal_post_submit_failure_redirects_with_submit_failed(
        client, tmp_path, monkeypatch):
    """A journal job whose history row can't be written redirects with submit_failed."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import create_campaign

    create_campaign("My Game", data_dir=tmp_path)

    with patch.object(client.app.state.job_queue, "submit_journal",
                      side_effect=RuntimeError("database busy")):
        resp = client.post("/campaigns/my-game/journal",
                           data={"mode": "next"}, follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == "/campaigns/my-game?error=submit_failed"


def test_campaign_journal_post_fold_all(client, tmp_path, monkeypatch):
    """mode=all sets fold_all=True on the submitted job."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.web.jobs import Job
    from wisper_transcribe.campaign_manager import create_campaign
    import uuid

    create_campaign("My Game", data_dir=tmp_path)
    fake_job = MagicMock(spec=Job)
    fake_job.id = str(uuid.uuid4())

    with patch.object(client.app.state.job_queue, "submit_journal",
                      return_value=fake_job) as mock_submit:
        resp = client.post("/campaigns/my-game/journal",
                           data={"mode": "all"}, follow_redirects=False)

    assert resp.status_code == 303
    assert mock_submit.call_args.kwargs.get("fold_all") is True


def test_campaign_journal_post_rebuild(client, tmp_path, monkeypatch):
    """mode=rebuild submits rebuild=True and does not set fold_all/session_stem."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.web.jobs import Job
    from wisper_transcribe.campaign_manager import create_campaign
    import uuid

    create_campaign("My Game", data_dir=tmp_path)
    fake_job = MagicMock(spec=Job)
    fake_job.id = str(uuid.uuid4())

    with patch.object(client.app.state.job_queue, "submit_journal",
                      return_value=fake_job) as mock_submit:
        resp = client.post("/campaigns/my-game/journal",
                           data={"mode": "rebuild"}, follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == f"/transcribe/jobs/{fake_job.id}"
    assert mock_submit.call_args.kwargs.get("rebuild") is True
    assert mock_submit.call_args.kwargs.get("resummarize") is False


def test_campaign_journal_post_resummarize(client, tmp_path, monkeypatch):
    """mode=resummarize is the full redrive: rebuild and resummarize."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.web.jobs import Job
    from wisper_transcribe.campaign_manager import create_campaign
    import uuid

    create_campaign("My Game", data_dir=tmp_path)
    fake_job = MagicMock(spec=Job)
    fake_job.id = str(uuid.uuid4())
    with patch.object(client.app.state.job_queue, "submit_journal",
                      return_value=fake_job) as mock_submit:
        resp = client.post("/campaigns/my-game/journal",
                           data={"mode": "resummarize"}, follow_redirects=False)
    assert resp.status_code == 303
    kwargs = mock_submit.call_args.kwargs
    assert kwargs.get("rebuild") is True and kwargs.get("resummarize") is True


def _journaled_game(tmp_path, monkeypatch):
    """A campaign with s1 folded into its journal; returns the output dir."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setenv("WISPER_OUTPUT_DIR", str(out))
    from wisper_transcribe import journal as journal_mod
    from wisper_transcribe.campaign_manager import create_campaign

    create_campaign("My Game")
    _reg(out / "s1.md", "x")
    _reg(out / "s1.summary.md", "A session.")
    _seed.move_to_campaign("s1", "my-game")

    class _Client:
        provider, model = "fake", "m"

        def complete(self, system, user):
            return "## Story So Far\n\nThe heroes gathered."

    journal_mod.update_journal("my-game", _Client(), {}, session_stem="s1")
    return out


def test_campaign_page_shows_stale_banner(client, tmp_path, monkeypatch):
    
    _journaled_game(tmp_path, monkeypatch)
    resp = client.get("/campaigns/my-game")
    assert 'data-testid="journal-stale"' not in resp.text
    assert "Rebuild from transcripts" in resp.text

    _seed.remove_from_campaign("s1")
    resp = client.get("/campaigns/my-game")
    assert 'data-testid="journal-stale"' in resp.text
    resp = client.get("/campaigns/my-game/journal")
    assert 'data-testid="journal-stale"' in resp.text


def test_campaign_journal_download_adds_journaled_sessions(client, tmp_path, monkeypatch):
    from wisper_transcribe.journal_files import parse_journal

    _journaled_game(tmp_path, monkeypatch)
    resp = client.get("/campaigns/my-game/journal/download")
    assert resp.status_code == 200
    assert 'filename="my-game-journal.md"' in resp.headers["content-disposition"]
    meta, body = parse_journal(resp.text)
    assert meta["journaled_sessions"] == ["s1"]
    assert "The heroes gathered." in body


def test_campaign_journal_download_404_without_journal(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import create_campaign

    create_campaign("My Game")
    assert client.get("/campaigns/my-game/journal/download").status_code == 404
    assert client.get("/campaigns/ghost/journal/download").status_code == 404


def test_campaign_journal_post_unknown_campaign(client, tmp_path, monkeypatch):
    """POST to a nonexistent campaign redirects to /campaigns with not_found."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    resp = client.post("/campaigns/ghost/journal",
                       data={"mode": "next"}, follow_redirects=False)
    assert resp.status_code == 303
    assert "error=not_found" in resp.headers.get("location", "")


def test_campaign_relabel_post_submits_job_and_redirects(client, tmp_path, monkeypatch):
    """POST /campaigns/{slug}/relabel queues a re-match job and redirects to it."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.web.jobs import Job
    from wisper_transcribe.campaign_manager import create_campaign
    import uuid

    create_campaign("My Game", data_dir=tmp_path)
    fake_job = MagicMock(spec=Job)
    fake_job.id = str(uuid.uuid4())

    with patch.object(client.app.state.job_queue, "submit_relabel",
                      return_value=fake_job) as mock_submit:
        resp = client.post("/campaigns/my-game/relabel", follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == f"/transcribe/jobs/{fake_job.id}"
    assert mock_submit.call_args.args[0] == "my-game"


def test_campaign_relabel_post_submit_failure_redirects_with_submit_failed(
        client, tmp_path, monkeypatch):
    """A relabel job whose history row can't be written redirects with submit_failed."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import create_campaign

    create_campaign("My Game", data_dir=tmp_path)

    with patch.object(client.app.state.job_queue, "submit_relabel",
                      side_effect=RuntimeError("database busy")):
        resp = client.post("/campaigns/my-game/relabel", follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == "/campaigns/my-game?error=submit_failed"


def test_campaign_relabel_post_unknown_campaign(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    resp = client.post("/campaigns/ghost/relabel", follow_redirects=False)
    assert resp.status_code == 303
    assert "error=not_found" in resp.headers.get("location", "")


def _digest_game(tmp_path, monkeypatch):
    """A campaign with s1,s2 summarized and a combined summary generated."""
    from wisper_transcribe import campaign_digest as cd
    from wisper_transcribe.campaign_manager import create_campaign

    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    monkeypatch.setenv("WISPER_OUTPUT_DIR", str(out))
    create_campaign("My Game")
    for stem in ("s1", "s2"):
        _reg(out / f"{stem}.md", "x")
        (out / f"{stem}.summary.md").write_text("A session happened.", encoding="utf-8")
        _seed.move_to_campaign(stem, "my-game")

    class _Client:
        provider, model = "fake", "m"

        def complete(self, system, user):
            return "## The Story So Far\n\nThe heroes gathered."

    cd.generate_combined_summary("my-game", _Client(), {})
    return out, cd


def test_campaign_summarize_post_submits_job_and_redirects(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.web.jobs import Job
    from wisper_transcribe.campaign_manager import create_campaign
    import uuid

    create_campaign("My Game", data_dir=tmp_path)
    fake_job = MagicMock(spec=Job)
    fake_job.id = str(uuid.uuid4())

    with patch.object(client.app.state.job_queue, "submit_campaign_summary",
                      return_value=fake_job) as mock_submit:
        resp = client.post("/campaigns/my-game/summarize", follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == f"/transcribe/jobs/{fake_job.id}"
    assert mock_submit.call_args.args[0] == "my-game"


def test_campaign_summarize_post_submit_failure(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import create_campaign

    create_campaign("My Game", data_dir=tmp_path)
    with patch.object(client.app.state.job_queue, "submit_campaign_summary",
                      side_effect=RuntimeError("busy")):
        resp = client.post("/campaigns/my-game/summarize", follow_redirects=False)
    assert resp.headers["location"] == "/campaigns/my-game?error=submit_failed"


def test_campaign_recap_post_submits_with_clamped_sessions(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.web.jobs import Job
    from wisper_transcribe.campaign_manager import create_campaign
    import uuid

    create_campaign("My Game", data_dir=tmp_path)
    fake_job = MagicMock(spec=Job)
    fake_job.id = str(uuid.uuid4())

    with patch.object(client.app.state.job_queue, "submit_campaign_recap",
                      return_value=fake_job) as mock_submit:
        resp = client.post("/campaigns/my-game/recap", data={"sessions": "9"},
                           follow_redirects=False)

    assert resp.status_code == 303
    assert mock_submit.call_args.kwargs.get("sessions") == 3


def test_campaign_recap_post_rejects_a_non_numeric_selector(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.web.jobs import Job
    from wisper_transcribe.campaign_manager import create_campaign
    import uuid

    create_campaign("My Game", data_dir=tmp_path)
    fake_job = MagicMock(spec=Job)
    fake_job.id = str(uuid.uuid4())
    with patch.object(client.app.state.job_queue, "submit_campaign_recap",
                      return_value=fake_job) as mock_submit:
        resp = client.post("/campaigns/my-game/recap", data={"sessions": "abc"},
                           follow_redirects=False)
    assert resp.status_code == 303
    assert mock_submit.call_args.kwargs.get("sessions") == 1


def test_campaign_digest_view_and_download(client, tmp_path, monkeypatch):
    out, cd = _digest_game(tmp_path, monkeypatch)
    digest = cd.combined_summary_digest("my-game")
    resp = client.get(f"/campaigns/my-game/summaries/{digest.file_id}")
    assert resp.status_code == 200
    assert "The heroes gathered." in resp.text

    dl = client.get(f"/campaigns/my-game/summaries/{digest.file_id}/download")
    assert dl.status_code == 200
    assert "filename*=UTF-8''My%20Game%20Combined%20Summary.md" in dl.headers["content-disposition"]


def test_campaign_recap_download_survives_a_non_latin1_name(client, tmp_path, monkeypatch):
    """Recap names carry an em dash, which a latin-1 header can't hold."""
    out, cd = _digest_game(tmp_path, monkeypatch)

    class _Client:
        provider, model = "fake", "m"

        def complete(self, system, user):
            return "Last time, the heroes gathered."

    cd.generate_recap("my-game", _Client(), {}, sessions=1)
    recap = cd.list_recaps("my-game")[0]
    dl = client.get(f"/campaigns/my-game/summaries/{recap.file_id}/download")
    assert dl.status_code == 200
    disposition = dl.headers["content-disposition"]
    assert 'filename="my-game-recap-' in disposition
    assert "filename*=UTF-8''My%20Game%20Recap%20%E2%80%94%20s2.md" in disposition


def test_campaign_digest_of_another_campaign_is_denied(client, tmp_path, monkeypatch):
    out, cd = _digest_game(tmp_path, monkeypatch)
    digest = cd.combined_summary_digest("my-game")
    from wisper_transcribe.campaign_manager import create_campaign
    create_campaign("Other Game", data_dir=tmp_path)
    assert client.get(
        f"/campaigns/other-game/summaries/{digest.file_id}",
        follow_redirects=False).status_code == 303
    assert client.get(
        f"/campaigns/other-game/summaries/{digest.file_id}/download").status_code == 404


def test_campaign_digest_view_bad_id_is_denied(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import create_campaign
    create_campaign("My Game", data_dir=tmp_path)
    resp = client.get("/campaigns/my-game/summaries/999999", follow_redirects=False)
    assert resp.status_code == 303
    # A non-integer id doesn't match the route.
    assert client.get("/campaigns/my-game/summaries/notanid").status_code == 404


def test_campaign_page_shows_digest_controls(client, tmp_path, monkeypatch):
    out, cd = _digest_game(tmp_path, monkeypatch)
    resp = client.get("/campaigns/my-game")
    assert "Generate combined summary" in resp.text
    assert "Write recap" in resp.text
    assert "View summary" in resp.text


def test_campaign_page_disables_digest_buttons_without_summaries(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import create_campaign
    create_campaign("My Game", data_dir=tmp_path)
    resp = client.get("/campaigns/my-game")
    assert "Generate combined summary" in resp.text
    assert "disabled" in resp.text


def test_campaign_page_renders_after_reclaiming_the_kept_documents(client, tmp_path, monkeypatch):
    """A re-claimed folder's files are registered but have no digest rows: the
    page shows no generated summary and doesn't error."""
    out, cd = _digest_game(tmp_path, monkeypatch)
    from wisper_transcribe.campaign_manager import create_campaign, delete_campaign

    class _Client:
        provider, model = "fake", "m"

        def complete(self, system, user):
            return "Last time, the heroes gathered."

    cd.generate_recap("my-game", _Client(), {}, sessions=1)
    assert delete_campaign("my-game", data_dir=tmp_path).status == "deleted"
    assert (out / "My Game" / "My Game Combined Summary.md").exists()

    create_campaign("My Game", data_dir=tmp_path)
    # One summarized session, so the summary panel renders (not the empty note).
    _reg(out / "s3.md", "x")
    (out / "s3.summary.md").write_text("A session happened.", encoding="utf-8")
    _seed.move_to_campaign("s3", "my-game")

    resp = client.get("/campaigns/my-game")
    assert resp.status_code == 200
    assert "No combined summary yet" in resp.text
    assert "0 recaps" in resp.text
    assert "View summary" not in resp.text


def test_campaign_page_shows_combined_stale_notice(client, tmp_path, monkeypatch):
    out, cd = _digest_game(tmp_path, monkeypatch)
    assert 'data-testid="combined-stale"' not in client.get("/campaigns/my-game").text
    (out / "s3.md").write_text("x", encoding="utf-8")
    (out / "s3.summary.md").write_text("new", encoding="utf-8")
    import wisper_transcribe.transcript_store as ts
    ts.register(out / "s3.md", origin="reconcile")
    _seed.move_to_campaign("s3", "my-game")
    assert 'data-testid="combined-stale"' in client.get("/campaigns/my-game").text


def test_relabel_job_runs_registry_and_logs_summary(tmp_path):
    from wisper_transcribe.speaker_registry import RelabelReport, TranscriptRelabel
    from wisper_transcribe.web.jobs import COMPLETED, JOB_SPEAKER_RELABEL, JobQueue

    queue = JobQueue()
    job = queue.submit_relabel("my-game")
    report = RelabelReport(
        transcripts=[TranscriptRelabel("s1", renamed={"SPEAKER_00": ("Unknown Speaker 1", "Alice")}),
                     TranscriptRelabel("s2", skipped="no speaker data")],
        recurring=1,
    )
    with patch("wisper_transcribe.speaker_registry.relabel_campaign", return_value=report) as mock_relabel:
        queue._run_job(job)

    assert job.job_type == JOB_SPEAKER_RELABEL
    assert job.status == COMPLETED
    assert mock_relabel.call_args.args[0] == "my-game"
    log = "\n".join(job.log_lines)
    assert "Renamed 1 speaker label(s) across 2 session(s)" in log
    assert "Skipped s2: no speaker data" in log


def test_campaign_journal_view_empty_state(client, tmp_path, monkeypatch):
    """GET the journal page before any journal exists shows the empty state."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import create_campaign

    create_campaign("My Game", data_dir=tmp_path)

    resp = client.get("/campaigns/my-game/journal")
    assert resp.status_code == 200
    assert "No journal yet" in resp.text


def test_campaign_journal_view_renders_body(client, tmp_path, monkeypatch):
    """GET renders an existing journal.md as HTML."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.campaign_manager import create_campaign
    from wisper_transcribe import journal as journal_mod

    create_campaign("My Game", data_dir=tmp_path)
    from wisper_transcribe import campaign_folders
    (tmp_path / "output").mkdir(exist_ok=True)
    campaign_folders.ensure_folder(
        journal_mod.load_campaigns(tmp_path)["my-game"].id, data_dir=tmp_path)

    jpath = journal_mod.journal_path("my-game", data_dir=tmp_path)
    jpath.write_text(journal_mod.render_journal(
        "my-game", "## Story So Far\n\nThe heroes gathered.", "ollama", "llama3.1:8b"
    ), encoding="utf-8")

    resp = client.get("/campaigns/my-game/journal")
    assert resp.status_code == 200
    assert "Story So Far" in resp.text
    assert "The heroes gathered." in resp.text


def test_job_detail_journal_shows_view_journal_not_transcript(client, tmp_path, monkeypatch):
    """A completed campaign_journal job links to the journal, never a transcript."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.web.jobs import Job, JOB_CAMPAIGN_JOURNAL, COMPLETED
    import uuid
    from datetime import datetime

    job = Job(
        id=str(uuid.uuid4()),
        status=COMPLETED,
        created_at=datetime.now(),
        input_path="",
        kwargs={"slug": "my-game"},
        name="Journal: My Game",
        job_type=JOB_CAMPAIGN_JOURNAL,
        output_path=str(tmp_path / "campaigns" / "my-game" / "journal.md"),
        finished_at=datetime.now(),
    )
    client.app.state.job_queue._jobs[job.id] = job

    resp = client.get(f"/transcribe/jobs/{job.id}")
    assert resp.status_code == 200
    assert "/campaigns/my-game/journal" in resp.text
    assert "View journal" in resp.text
    assert "View transcript" not in resp.text


def test_job_detail_journal_pending_bakes_slug_into_js(client, tmp_path, monkeypatch):
    """A pending journal job bakes the slug into the page JS so the live
    'View journal' link does not depend on the SSE payload."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.web.jobs import Job, JOB_CAMPAIGN_JOURNAL, PENDING
    import uuid
    from datetime import datetime

    job = Job(
        id=str(uuid.uuid4()),
        status=PENDING,
        created_at=datetime.now(),
        input_path="",
        kwargs={"slug": "my-game"},
        name="Journal: My Game",
        job_type=JOB_CAMPAIGN_JOURNAL,
    )
    client.app.state.job_queue._jobs[job.id] = job

    resp = client.get(f"/transcribe/jobs/{job.id}")
    assert resp.status_code == 200
    assert 'data-journal-slug="my-game"' in resp.text



def _campaign_job(job_type: str, status: str):
    import uuid
    from datetime import datetime

    from wisper_transcribe.web.jobs import Job

    return Job(
        id=str(uuid.uuid4()),
        status=status,
        created_at=datetime.now(),
        input_path="",
        kwargs={"slug": "my-game"},
        name="Campaign job",
        job_type=job_type,
    )


@pytest.mark.parametrize("job_type", ["campaign_summary", "campaign_recap", "speaker_relabel"])
def test_job_detail_campaign_job_running_passes_slug_to_js(client, tmp_path, monkeypatch, job_type):
    """A campaign job watched to the end swaps its Stop button for a link
    back to the campaign; the page JS needs the slug to build it."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    job = _campaign_job(job_type, "running")
    client.app.state.job_queue._jobs[job.id] = job

    resp = client.get(f"/transcribe/jobs/{job.id}")
    assert resp.status_code == 200
    assert 'data-campaign-slug="my-game"' in resp.text


def test_job_detail_transcription_job_has_no_campaign_slug(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    job = _campaign_job("transcription", "running")
    client.app.state.job_queue._jobs[job.id] = job

    resp = client.get(f"/transcribe/jobs/{job.id}")
    assert 'data-campaign-slug=""' in resp.text


def test_job_detail_completed_relabel_links_back_to_campaign(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    job = _campaign_job("speaker_relabel", "completed")
    client.app.state.job_queue._jobs[job.id] = job

    resp = client.get(f"/transcribe/jobs/{job.id}")
    assert 'href="/campaigns/my-game" class="btn btn-primary">Back to campaign' in resp.text
    assert "Stop job" not in resp.text

def test_transcribe_form_includes_campaign_select(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.models import Campaign
    campaigns = {"dnd-mondays": Campaign(slug="dnd-mondays", display_name="D&D Mondays",
                                        created="2026-04-28", members={})}
    with patch("wisper_transcribe.web.routes.transcribe.load_campaigns", return_value=campaigns):
        resp = client.get("/transcribe")
    assert resp.status_code == 200
    assert 'name="campaign"' in resp.text
    assert "D&amp;D Mondays" in resp.text or "D&D Mondays" in resp.text


def test_transcribe_post_with_campaign_passes_to_queue(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    from wisper_transcribe.web.jobs import Job
    import uuid

    fake_job = MagicMock(spec=Job)
    fake_job.id = str(uuid.uuid4())

    with patch("wisper_transcribe.web.routes.transcribe.load_campaigns", return_value={}), \
         patch("wisper_transcribe.web.routes.transcribe.get_output_root",
               return_value=tmp_path), \
         patch.object(
             client.app.state.job_queue, "submit", return_value=fake_job
         ) as mock_submit:
        resp = client.post(
            "/transcribe",
            files={"file": ("session.mp3", b"fake", "audio/mpeg")},
            data={"campaign": "dnd-mondays"},
            follow_redirects=False,
        )

    assert resp.status_code == 303
    call_kwargs = mock_submit.call_args.kwargs
    assert call_kwargs.get("campaign") == "dnd-mondays"


# ---------------------------------------------------------------------------
# Transcript campaign grouping
# ---------------------------------------------------------------------------


def test_transcripts_list_groups_by_campaign(client, tmp_path, monkeypatch):
    """Transcripts belonging to a campaign appear under its folder section."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    _reg(tmp_path / "session01.md", "---\ntitle: session01\n---\n")
    from wisper_transcribe.models import Campaign
    campaigns = {"alpha": Campaign(slug="alpha", display_name="Alpha Game",
                                  created="2026-04-28", members={},
                                  transcripts=["session01"])}
    with patch("wisper_transcribe.web.routes.transcripts.load_campaigns", return_value=campaigns):
        resp = client.get("/transcripts")
    assert resp.status_code == 200
    assert "Alpha Game" in resp.text
    assert "session01" in resp.text


def test_transcripts_list_shows_uncampaigned(client, tmp_path, monkeypatch):
    """Transcripts with no campaign appear in the ungrouped section."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    _reg(tmp_path / "orphan.md", "---\ntitle: Orphan\n---\n")
    with patch("wisper_transcribe.web.routes.transcripts.get_output_root", return_value=tmp_path), \
         patch("wisper_transcribe.web.routes.transcripts.load_campaigns", return_value={}):
        resp = client.get("/transcripts")
    assert resp.status_code == 200
    assert "orphan" in resp.text


def test_transcript_detail_shows_campaign_dropdown(client, tmp_path, monkeypatch):
    """Transcript detail page shows the campaign assignment dropdown when campaigns exist."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    md = _reg(tmp_path / "session01.md", "---\ntitle: Session 01\n---\n\nHello.")
    tid = _tid(md)
    from wisper_transcribe.models import Campaign
    campaigns = {"alpha": Campaign(slug="alpha", display_name="Alpha Game",
                                  created="2026-04-28", members={}, transcripts=[])}
    with patch("wisper_transcribe.web.routes.transcripts.load_campaigns", return_value=campaigns), \
         patch("wisper_transcribe.web.routes.transcripts.get_campaign_for_transcript",
               return_value=None):
        resp = client.get(f"/transcripts/{tid}")
    assert resp.status_code == 200
    assert 'name="campaign"' in resp.text
    assert "Alpha Game" in resp.text


def test_assign_campaign_moves_transcript(client, tmp_path, monkeypatch):
    """POST /transcripts/{id}/campaign persists the assignment."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    md = _reg(tmp_path / "session01.md", "---\ntitle: Session 01\n---\n")
    tid = _tid(md)
    from wisper_transcribe.campaign_manager import create_campaign
    from wisper_transcribe.transcript_locations import get_campaign_for_transcript
    create_campaign("Test Game", data_dir=tmp_path)

    resp = client.post(
        f"/transcripts/{tid}/campaign",
        data={"campaign": "test-game"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert get_campaign_for_transcript(tid, data_dir=tmp_path) == "test-game"


def test_assign_campaign_unlinks_when_empty(client, tmp_path, monkeypatch):
    """POST with empty campaign field removes the association."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    md = _reg(tmp_path / "session01.md", "---\ntitle: Session 01\n---\n")
    tid = _tid(md)
    from wisper_transcribe.campaign_manager import create_campaign
    from wisper_transcribe.transcript_locations import get_campaign_for_transcript
    create_campaign("Test Game", data_dir=tmp_path)
    _seed.move_to_campaign("session01", "test-game", data_dir=tmp_path)

    resp = client.post(
        f"/transcripts/{tid}/campaign",
        data={"campaign": ""},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert get_campaign_for_transcript(tid, data_dir=tmp_path) is None


def test_assign_campaign_on_a_name_clash_shows_the_prompt(client, tmp_path, monkeypatch):
    """A name already in the target campaign returns to the page with the clash
    panel, which recomputes the clash server-side and offers Overwrite/Keep both."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    md = _reg(tmp_path / "session01.md", "---\ntitle: Session 01\n---\n")
    tid = _tid(md)
    from wisper_transcribe import db
    from wisper_transcribe.campaign_manager import create_campaign
    create_campaign("Test Game", data_dir=tmp_path)
    with db.transaction(tmp_path) as conn:
        conn.execute("INSERT INTO transcripts (stem, campaign_id, position, created_at) "
                     "SELECT 'session01', id, 0, 'now' FROM campaigns")

    resp = client.post(f"/transcripts/{tid}/campaign", data={"campaign": "test-game"},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/transcripts/{tid}?clash=move&to=test-game"

    page = client.get(resp.headers["location"]).text
    assert 'data-testid="clash-panel"' in page
    assert 'value="keep_both"' in page
    assert 'value="overwrite"' in page  # the clashing session is a wisper transcript


def _move_setup(tmp_path, monkeypatch):
    """A claimed campaign ``game`` with a folder, and a root session ``S``."""
    from ._moves import claimed_campaign, placed_session

    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    cid, slug, folder = claimed_campaign("Game")
    tid, md = placed_session("S")
    return cid, slug, folder, tid, md


def test_assign_campaign_keep_both_resolves_the_clash(client, tmp_path, monkeypatch):
    """POST clash=keep_both moves the session and writes <name> (2)."""
    from ._moves import placed_session

    cid, slug, folder, tid, md = _move_setup(tmp_path, monkeypatch)
    other, _ = placed_session("S", campaign=slug, directory=tmp_path / folder)

    resp = client.post(f"/transcripts/{tid}/campaign",
                       data={"campaign": slug, "clash": "keep_both"},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/transcripts/{tid}"
    assert (tmp_path / folder / "S (2).md").exists()


def test_assign_campaign_overwrite_deletes_the_target(client, tmp_path, monkeypatch):
    """POST clash=overwrite deletes the clashing session, then moves the chosen one in."""
    from wisper_transcribe import transcript_locations
    from ._moves import placed_session

    cid, slug, folder, tid, md = _move_setup(tmp_path, monkeypatch)
    other, other_md = placed_session("S", campaign=slug, directory=tmp_path / folder)

    resp = client.post(f"/transcripts/{tid}/campaign",
                       data={"campaign": slug, "clash": "overwrite"},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert transcript_locations.locate(other) is None
    assert (tmp_path / folder / "S.md").exists()


def test_assign_campaign_maps_a_refused_status_to_a_fixed_code(client, tmp_path, monkeypatch):
    """A busy move redirects with ?error=busy and touches no file."""
    import uuid

    from ._moves import placed_session

    cid, slug, folder, tid, md = _move_setup(tmp_path, monkeypatch)
    _ = placed_session
    # A pending journal job for the target campaign makes the move busy.
    from wisper_transcribe import db
    with db.transaction(tmp_path) as conn:
        conn.execute(
            "INSERT INTO jobs (id, type, status, created_at, campaign_id, params_json, log_tail) "
            "VALUES (?, 'campaign_journal', 'pending', ?, ?, '{}', '')",
            (str(uuid.uuid4()), db.now_utc(), cid))

    resp = client.post(f"/transcripts/{tid}/campaign", data={"campaign": slug},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/transcripts/{tid}?error=busy"
    assert md.exists()


def test_rename_route_renames_the_file(client, tmp_path, monkeypatch):
    """POST /transcripts/{id}/rename renames the .md and redirects to the page."""
    from ._moves import add_companion

    cid, slug, folder, tid, md = _move_setup(tmp_path, monkeypatch)
    add_companion(tid, md, ".summary.md", "sum")

    resp = client.post(f"/transcripts/{tid}/rename", data={"new_name": "Renamed"},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/transcripts/{tid}"
    assert (tmp_path / "Renamed.md").exists() and (tmp_path / "Renamed.summary.md").exists()
    assert not md.exists()


def test_rename_route_invalid_name_redirects_with_code(client, tmp_path, monkeypatch):
    """An invalid new name is refused with ?error=invalid_name and nothing moves."""
    cid, slug, folder, tid, md = _move_setup(tmp_path, monkeypatch)

    resp = client.post(f"/transcripts/{tid}/rename", data={"new_name": "../evil"},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/transcripts/{tid}?error=invalid_name"
    assert md.exists()


def test_rename_route_clash_opens_the_prompt(client, tmp_path, monkeypatch):
    """A name already taken returns with ?clash=rename&name=<cleaned> and shows the panel."""
    from ._moves import placed_session

    cid, slug, folder, tid, md = _move_setup(tmp_path, monkeypatch)
    placed_session("Taken", directory=tmp_path)

    resp = client.post(f"/transcripts/{tid}/rename", data={"new_name": "Taken"},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/transcripts/{tid}?clash=rename&name=Taken"

    page = client.get(resp.headers["location"]).text
    assert 'data-testid="clash-panel"' in page
    assert 'value="keep_both"' in page


def test_move_files_route_moves_a_misplaced_session(client, tmp_path, monkeypatch):
    """POST /transcripts/{id}/move-files finishes a partial move."""
    from ._moves import add_companion

    cid, slug, folder, tid, md = _move_setup(tmp_path, monkeypatch)
    from wisper_transcribe import db as _db
    with _db.transaction(tmp_path) as conn:
        conn.execute("UPDATE transcripts SET campaign_id = ?, position = 0 WHERE id = ?",
                     (cid, tid))
    (tmp_path / folder).mkdir(exist_ok=True)
    add_companion(tid, md, ".summary.md", "sum")

    resp = client.post(f"/transcripts/{tid}/move-files", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/transcripts/{tid}"
    assert (tmp_path / folder / "S.md").exists()


def test_move_files_route_clash_is_reported(client, tmp_path, monkeypatch):
    """Move files never overwrites: a name in the target redirects with a clash page error."""
    cid, slug, folder, tid, md = _move_setup(tmp_path, monkeypatch)
    from wisper_transcribe import db as _db
    with _db.transaction(tmp_path) as conn:
        conn.execute("UPDATE transcripts SET campaign_id = ?, position = 0 WHERE id = ?",
                     (cid, tid))
    (tmp_path / folder).mkdir(exist_ok=True)
    (tmp_path / folder / "S.md").write_text("# other\n", encoding="utf-8")

    resp = client.post(f"/transcripts/{tid}/move-files", follow_redirects=False)
    assert resp.status_code == 303
    assert "error=" in resp.headers["location"]
    assert md.exists()


def test_transcript_detail_shows_the_move_files_button_for_a_misplaced_session(
        client, tmp_path, monkeypatch):
    cid, slug, folder, tid, md = _move_setup(tmp_path, monkeypatch)
    from wisper_transcribe import db as _db
    with _db.transaction(tmp_path) as conn:
        conn.execute("UPDATE transcripts SET campaign_id = ?, position = 0 WHERE id = ?",
                     (cid, tid))

    page = client.get(f"/transcripts/{tid}").text
    assert 'data-testid="misplaced-note"' in page
    assert f'action="/transcripts/{tid}/move-files"' in page


def test_bulk_campaign_reports_counts_in_the_redirect(client, tmp_path, monkeypatch):
    """bulk-campaign redirects with integer moved/skipped/busy counts."""
    from ._moves import placed_session

    cid, slug, folder, tid, md = _move_setup(tmp_path, monkeypatch)
    other, other_md = placed_session("S", campaign=slug, directory=tmp_path / folder)

    resp = client.post("/transcripts/bulk-campaign",
                       data={"transcript_id": [str(tid)], "campaign": slug},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/transcripts?moved=0&skipped=1&busy=0"

    page = client.get(resp.headers["location"]).text
    assert 'data-testid="bulk-move-result"' in page


def test_bulk_campaign_moves_the_rest_when_one_clashes(client, tmp_path, monkeypatch):
    """With one clash, bulk-campaign moves the others and counts the clash as skipped."""
    from ._moves import claimed_campaign, placed_session
    from wisper_transcribe import transcript_locations

    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    cid, slug, folder = claimed_campaign("Game")
    clash, _ = placed_session("S", campaign=slug, directory=tmp_path / folder)
    mover, _ = placed_session("S")
    clean, clean_md = placed_session("T")

    resp = client.post("/transcripts/bulk-campaign",
                       data={"transcript_id": [str(mover), str(clean)], "campaign": slug},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/transcripts?moved=1&skipped=1&busy=0"
    assert transcript_locations.locate(clean).campaign_id == cid          # the clean one moved
    assert transcript_locations.locate(mover).campaign_id is None         # the clashing one stayed put


def test_clash_page_render_creates_no_directory(client, tmp_path, monkeypatch):
    """check_move is pure: rendering ?clash=rename creates no campaign folder."""
    from ._moves import placed_session

    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    _seed.seed_campaign("Game", slug="game", data_dir=tmp_path)  # unclaimed, no folder
    tid, md = placed_session("S")
    _seed.seed_transcript("Taken", campaign="game", data_dir=tmp_path)
    _seed.assign_campaign(tid, "game", data_dir=tmp_path)

    page = client.get(f"/transcripts/{tid}", params={"clash": "rename", "name": "Taken"})
    assert page.status_code == 200
    assert 'data-testid="clash-panel"' in page.text
    assert not (tmp_path / "Game").exists()


# ---------------------------------------------------------------------------
# Enrollment — job-centric wizard submit enqueues a JOB_ENROLL job
#
# The route renames synchronously and enqueues (or doesn't) a JOB_ENROLL job.
# Enrollment itself is tested in test_transcript_enroll.py (enroll_profiles)
# and test_web_jobs.py (the runner); asserting on it here would race the
# background worker.
# ---------------------------------------------------------------------------


def test_enroll_submit_enqueues_job_when_segments_present(
    client, tmp_path, monkeypatch
):
    """(a)+(b) job-centric POST renames synchronously and enqueues a
    JOB_ENROLL job carrying the validated rename groups."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))

    from wisper_transcribe.web.jobs import Job, COMPLETED
    from datetime import datetime
    import uuid

    transcript = _reg(tmp_path / "session01.md", 
        "---\nspeakers:\n  - name: SPEAKER_00\n---\n\n**SPEAKER_00** *(00:00)*: Hello."
    )
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"fake")

    fake_segment = MagicMock()
    fake_segment.speaker = "SPEAKER_00"

    job = Job(
        id=str(uuid.uuid4()),
        status=COMPLETED,
        created_at=datetime.now(),
        input_path=str(audio),
        kwargs={"device": "cpu"},
        output_path=str(transcript),
        diarization_segments=[fake_segment],
    )
    from ._seed import seed_sidecar
    seed_sidecar(transcript, {
        "input_path": str(audio),
        "diarization_segments": [{"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"}],
    })
    client.app.state.job_queue._jobs[job.id] = job

    resp = client.post(
        f"/transcribe/jobs/{job.id}/enroll",
        data={"speaker_SPEAKER_00": "Alice"},
        follow_redirects=False,
    )

    assert resp.status_code == 303
    location = resp.headers["location"]
    assert location.startswith("/transcribe/jobs/")
    assert location != f"/transcribe/jobs/{job.id}"  # a NEW enroll job, not the original

    enroll_job_id = location.rsplit("/", 1)[-1]
    enroll_job = client.app.state.job_queue.get(enroll_job_id)
    assert enroll_job is not None
    assert enroll_job.job_type == "enroll"
    assert enroll_job.enroll_groups == {"Alice": ["SPEAKER_00"]}

    # (b) rename applied synchronously, before the redirect
    assert "**Alice**" in transcript.read_text(encoding="utf-8")


def test_enroll_submit_skips_enroll_when_no_segments(client, tmp_path, monkeypatch):
    """No JOB_ENROLL is enqueued when the completed job has no diarization
    segments -- apply_renames() has nothing to group, so the route falls
    back to the plain transcript redirect."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))

    from wisper_transcribe.web.jobs import Job, COMPLETED
    from datetime import datetime
    import uuid

    transcript = _reg(tmp_path / "session01.md", "---\nspeakers:\n  - name: SPEAKER_00\n---\n\nHello.")
    tid = _tid(transcript)
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"fake")

    job = Job(
        id=str(uuid.uuid4()),
        status=COMPLETED,
        created_at=datetime.now(),
        input_path=str(audio),
        kwargs={"device": "cpu"},
        output_path=str(transcript),
        diarization_segments=[],  # no segments
    )
    client.app.state.job_queue._jobs[job.id] = job

    resp = client.post(
        f"/transcribe/jobs/{job.id}/enroll",
        data={"speaker_SPEAKER_00": "Bob"},
        follow_redirects=False,
    )

    assert resp.status_code == 303
    assert resp.headers["location"] == f"/transcripts/{tid}"
    assert all(j.job_type != "enroll" for j in client.app.state.job_queue.list_all())


def test_enroll_form_uses_diarization_segments_not_frontmatter(client, tmp_path, monkeypatch):
    """enroll_form uses raw SPEAKER_N labels from diarization_segments, even after
    the transcript has already been renamed (stale frontmatter guard)."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))

    from wisper_transcribe.web.jobs import Job, COMPLETED
    from datetime import datetime
    import uuid

    # Transcript already renamed — frontmatter shows display names, not raw labels
    transcript = _reg(tmp_path / "session01.md", 
        "---\nspeakers:\n  - name: Alice\n  - name: Bob\n---\n\n"
        "**Alice** *(00:00)*: Hello.\n**Bob** *(00:10)*: Hi."
    )

    seg_a = MagicMock()
    seg_a.speaker = "SPEAKER_00"
    seg_a.start = 0.0
    seg_b = MagicMock()
    seg_b.speaker = "SPEAKER_01"
    seg_b.start = 10.0

    job = Job(
        id=str(uuid.uuid4()),
        status=COMPLETED,
        created_at=datetime.now(),
        input_path=str(tmp_path / "audio.mp3"),
        kwargs={"device": "cpu"},
        output_path=str(transcript),
        diarization_segments=[seg_a, seg_b],
    )
    client.app.state.job_queue._jobs[job.id] = job

    with patch("wisper_transcribe.speaker_manager.load_profiles", return_value={}):
        resp = client.get(f"/transcribe/jobs/{job.id}/enroll")

    assert resp.status_code == 200
    body = resp.content.decode()
    # Must show raw diarization labels, not the already-renamed display names
    assert "SPEAKER_00" in body
    assert "SPEAKER_01" in body
    assert 'name="speaker_SPEAKER_00"' in body
    assert 'name="speaker_SPEAKER_01"' in body


# ---------------------------------------------------------------------------
# Job-path wizard: renames after names are applied, no junk "SPEAKER_XX"
# profiles from untouched fields, EMA merge on resubmission, and averaging
# when two labels map to one profile
# ---------------------------------------------------------------------------


def test_job_path_rename_works_when_transcript_has_display_names(
    client, tmp_path, monkeypatch
):
    """Once match_speakers has already written a display name into the
    body (e.g. from a prior session's enrollment), the job-path submit
    handler must still resolve the raw label -> current display name and
    rename correctly, instead of silently no-op'ing against a body that no
    longer contains "**SPEAKER_00**"."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))

    from wisper_transcribe.web.jobs import Job, COMPLETED
    from wisper_transcribe.models import DiarizationSegment
    from datetime import datetime
    import uuid

    transcript = _reg(tmp_path / "session01.md", 
        "---\nspeakers:\n  - name: Unknown Speaker 1\n---\n\n"
        "**Unknown Speaker 1** *(00:00)*: Hello everyone.",
        encoding="utf-8",
    )
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"fake")

    job = Job(
        id=str(uuid.uuid4()),
        status=COMPLETED,
        created_at=datetime.now(),
        input_path=str(audio),
        kwargs={"device": "cpu"},
        output_path=str(transcript),
        diarization_segments=[
            DiarizationSegment(start=0.0, end=5.0, speaker="SPEAKER_00"),
        ],
    )
    client.app.state.job_queue._jobs[job.id] = job

    with patch("wisper_transcribe.speaker_manager.load_profiles", return_value={}), \
         patch("wisper_transcribe.speaker_manager.enroll_speaker"), \
         patch("wisper_transcribe.audio_utils.convert_to_wav", side_effect=lambda p: p):
        resp = client.post(
            f"/transcribe/jobs/{job.id}/enroll",
            data={"speaker_SPEAKER_00": "Alice"},
            follow_redirects=False,
        )

    assert resp.status_code == 303
    content = transcript.read_text(encoding="utf-8")
    assert "**Alice**" in content
    assert "Unknown Speaker 1" not in content


def test_job_path_get_form_prefills_current_display_name(client, tmp_path, monkeypatch):
    """The GET wizard form must also resolve current_names on the job
    path, as the transcript-centric path does."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))

    from wisper_transcribe.web.jobs import Job, COMPLETED
    from wisper_transcribe.models import DiarizationSegment
    from datetime import datetime
    import uuid

    transcript = _reg(tmp_path / "session01.md", 
        "---\nspeakers:\n  - name: Brandon\n---\n\n"
        "**Brandon** *(00:00)*: Hello everyone.",
        encoding="utf-8",
    )

    job = Job(
        id=str(uuid.uuid4()),
        status=COMPLETED,
        created_at=datetime.now(),
        input_path=str(tmp_path / "audio.mp3"),
        kwargs={"device": "cpu"},
        output_path=str(transcript),
        diarization_segments=[
            DiarizationSegment(start=0.0, end=5.0, speaker="SPEAKER_00"),
        ],
    )
    client.app.state.job_queue._jobs[job.id] = job

    with patch("wisper_transcribe.speaker_manager.load_profiles", return_value={}):
        resp = client.get(f"/transcribe/jobs/{job.id}/enroll")

    assert resp.status_code == 200
    assert 'value="Brandon"' in resp.content.decode()


def test_raw_label_shaped_submission_refused(client, tmp_path, monkeypatch):
    """Submitting an untouched field (value still "SPEAKER_05", pyannote's
    raw format) must not rename the transcript or enroll a junk profile."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))

    from wisper_transcribe.web.jobs import Job, COMPLETED
    from wisper_transcribe.models import DiarizationSegment
    from datetime import datetime
    import uuid

    transcript = tmp_path / "session01.md"
    original = (
        "---\nspeakers:\n  - name: SPEAKER_05\n---\n\n"
        "**SPEAKER_05** *(00:00)*: Hello."
    )
    _reg(transcript, original)
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"fake")

    job = Job(
        id=str(uuid.uuid4()),
        status=COMPLETED,
        created_at=datetime.now(),
        input_path=str(audio),
        kwargs={"device": "cpu"},
        output_path=str(transcript),
        diarization_segments=[
            DiarizationSegment(start=0.0, end=5.0, speaker="SPEAKER_05"),
        ],
    )
    client.app.state.job_queue._jobs[job.id] = job

    with patch("wisper_transcribe.speaker_manager.load_profiles", return_value={}), \
         patch("wisper_transcribe.speaker_manager.enroll_speaker") as mock_enroll, \
         patch("wisper_transcribe.audio_utils.convert_to_wav", side_effect=lambda p: p):
        resp = client.post(
            f"/transcribe/jobs/{job.id}/enroll",
            data={"speaker_SPEAKER_05": "SPEAKER_05"},
            follow_redirects=False,
        )

    assert resp.status_code == 303
    mock_enroll.assert_not_called()
    assert transcript.read_text(encoding="utf-8") == original


def test_existing_profile_name_still_enqueues_job(client, tmp_path, monkeypatch):
    """Resubmitting a name that already has a voice profile (but the
    *transcript's* current name differs, i.e. an actual change) still groups
    and enqueues a JOB_ENROLL job -- the EMA-vs-overwrite branching itself is
    covered at the enroll_shared.enroll_profiles() unit-test level (see
    tests/test_transcript_enroll.py), since it now runs in the job worker,
    not inline with this POST."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))

    from wisper_transcribe.web.jobs import Job, COMPLETED
    from wisper_transcribe.models import DiarizationSegment
    from datetime import datetime
    import uuid

    transcript = _reg(tmp_path / "session01.md", 
        "---\nspeakers:\n  - name: SPEAKER_00\n---\n\n"
        "**SPEAKER_00** *(00:00)*: Hello.",
        encoding="utf-8",
    )
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"fake")

    job = Job(
        id=str(uuid.uuid4()),
        status=COMPLETED,
        created_at=datetime.now(),
        input_path=str(audio),
        kwargs={"device": "cpu"},
        output_path=str(transcript),
        diarization_segments=[
            DiarizationSegment(start=0.0, end=5.0, speaker="SPEAKER_00"),
        ],
    )
    from ._seed import seed_sidecar
    seed_sidecar(transcript, {
        "input_path": str(audio),
        "diarization_segments": [{"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"}],
    })
    client.app.state.job_queue._jobs[job.id] = job

    resp = client.post(
        f"/transcribe/jobs/{job.id}/enroll",
        data={"speaker_SPEAKER_00": "Alice"},
        follow_redirects=False,
    )

    assert resp.status_code == 303
    location = resp.headers["location"]
    assert location.startswith("/transcribe/jobs/")
    enroll_job = client.app.state.job_queue.get(location.rsplit("/", 1)[-1])
    assert enroll_job.job_type == "enroll"
    assert enroll_job.enroll_groups == {"Alice": ["SPEAKER_00"]}


def test_two_labels_same_name_grouped_into_one_job_entry(client, tmp_path, monkeypatch):
    """When two raw pyannote labels are assigned the same display name in
    one submit (pyannote over-segmented one real speaker), apply_renames()
    must group them together on the job so enroll_profiles() (unit-tested
    separately) can average their embeddings -- not create two competing
    entries."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))

    from wisper_transcribe.web.jobs import Job, COMPLETED
    from wisper_transcribe.models import DiarizationSegment
    from datetime import datetime
    import uuid

    transcript = _reg(tmp_path / "session01.md", 
        "---\nspeakers:\n  - name: SPEAKER_00\n  - name: SPEAKER_01\n---\n\n"
        "**SPEAKER_00** *(00:00)*: Hello.\n**SPEAKER_01** *(00:10)*: Hi again.",
        encoding="utf-8",
    )
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"fake")

    job = Job(
        id=str(uuid.uuid4()),
        status=COMPLETED,
        created_at=datetime.now(),
        input_path=str(audio),
        kwargs={"device": "cpu"},
        output_path=str(transcript),
        diarization_segments=[
            DiarizationSegment(start=0.0, end=5.0, speaker="SPEAKER_00"),
            DiarizationSegment(start=10.0, end=15.0, speaker="SPEAKER_01"),
        ],
    )
    from ._seed import seed_sidecar
    seed_sidecar(transcript, {
        "input_path": str(audio),
        "diarization_segments": [{"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"}, {"start": 10.0, "end": 15.0, "speaker": "SPEAKER_01"}],
    })
    client.app.state.job_queue._jobs[job.id] = job

    resp = client.post(
        f"/transcribe/jobs/{job.id}/enroll",
        data={"speaker_SPEAKER_00": "Alice", "speaker_SPEAKER_01": "Alice"},
        follow_redirects=False,
    )

    assert resp.status_code == 303
    location = resp.headers["location"]
    enroll_job = client.app.state.job_queue.get(location.rsplit("/", 1)[-1])
    assert enroll_job.enroll_groups == {"Alice": ["SPEAKER_00", "SPEAKER_01"]}


def test_unchanged_name_with_existing_profile_skips_enroll(client, tmp_path, monkeypatch):
    """Resubmitting the same (already-current) display name for a
    speaker that already has a profile must not call enroll_speaker OR
    update_embedding -- nothing changed, so nothing should be re-extracted."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))

    from wisper_transcribe.web.jobs import Job, COMPLETED
    from wisper_transcribe.models import DiarizationSegment, SpeakerProfile
    from datetime import datetime
    import uuid

    transcript = _reg(tmp_path / "session01.md", 
        "---\nspeakers:\n  - name: Alice\n---\n\n"
        "**Alice** *(00:00)*: Hello.",
        encoding="utf-8",
    )
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"fake")

    job = Job(
        id=str(uuid.uuid4()),
        status=COMPLETED,
        created_at=datetime.now(),
        input_path=str(audio),
        kwargs={"device": "cpu"},
        output_path=str(transcript),
        diarization_segments=[
            DiarizationSegment(start=0.0, end=5.0, speaker="SPEAKER_00"),
        ],
    )
    client.app.state.job_queue._jobs[job.id] = job

    existing_alice = SpeakerProfile(
        name="alice", display_name="Alice", role="", embedding=None,
        enrolled_date="2026-01-01", enrollment_source="old.mp3",
    )

    with patch("wisper_transcribe.speaker_manager.load_profiles", return_value={"alice": existing_alice}), \
         patch("wisper_transcribe.speaker_manager.extract_embedding") as mock_extract, \
         patch("wisper_transcribe.speaker_manager.update_embedding") as mock_update, \
         patch("wisper_transcribe.speaker_manager.enroll_speaker") as mock_enroll, \
         patch("wisper_transcribe.audio_utils.convert_to_wav", side_effect=lambda p: p):
        resp = client.post(
            f"/transcribe/jobs/{job.id}/enroll",
            data={"speaker_SPEAKER_00": "Alice"},
            follow_redirects=False,
        )

    assert resp.status_code == 303
    mock_enroll.assert_not_called()
    mock_update.assert_not_called()
    mock_extract.assert_not_called()


# ---------------------------------------------------------------------------
# Bulk transcript operations (E3)
# ---------------------------------------------------------------------------


def test_bulk_delete_removes_multiple_transcripts(client, tmp_path, monkeypatch):
    """POST /transcripts/bulk-delete deletes all listed ids and redirects."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    md1 = _reg(tmp_path / "session01.md", "# S1")
    md2 = _reg(tmp_path / "session02.md", "# S2")
    _reg(tmp_path / "session02.summary.md", "# notes")

    resp = client.post(
        "/transcripts/bulk-delete",
        data={"transcript_id": [str(_tid(md1)), str(_tid(md2))]},
        follow_redirects=False,
    )

    assert resp.status_code == 303
    assert resp.headers["location"] == "/transcripts"
    assert not (tmp_path / "session01.md").exists()
    assert not (tmp_path / "session02.md").exists()
    assert not (tmp_path / "session02.summary.md").exists()


def test_bulk_delete_removes_excerpt_clips(client, tmp_path, monkeypatch):
    """Bulk-delete removes each session's excerpt clips too."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    md = _reg(tmp_path / "session01.md", "# S1")
    clip = tmp_path / "session01_excerpt_SPEAKER_00.mp3"
    clip.write_bytes(b"fake mp3")

    resp = client.post(
        "/transcripts/bulk-delete",
        data={"transcript_id": [str(_tid(md))]},
        follow_redirects=False,
    )

    assert resp.status_code == 303
    assert not clip.exists()


def test_bulk_delete_skips_invalid_ids(client, tmp_path, monkeypatch):
    """bulk-delete silently drops malformed ids, keeping the valid ones."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    md = _reg(tmp_path / "good.md", "# ok")

    resp = client.post(
        "/transcripts/bulk-delete",
        data={"transcript_id": [str(_tid(md)), "../../etc/passwd", "\x00bad"]},
        follow_redirects=False,
    )

    assert resp.status_code == 303
    assert not (tmp_path / "good.md").exists()  # valid id deleted


def test_bulk_campaign_assigns_multiple_transcripts(client, tmp_path, monkeypatch):
    """POST /transcripts/bulk-campaign moves each listed session."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    md1 = _reg(tmp_path / "s1.md", "# S1")
    md2 = _reg(tmp_path / "s2.md", "# S2")
    from wisper_transcribe.campaign_manager import create_campaign
    create_campaign("My Campaign", data_dir=tmp_path)

    resp = client.post(
        "/transcripts/bulk-campaign",
        data={"transcript_id": [str(_tid(md1)), str(_tid(md2))], "campaign": "my-campaign"},
        follow_redirects=False,
    )

    assert resp.status_code == 303
    from wisper_transcribe.campaign_manager import get_transcripts_for_campaign
    assert sorted(get_transcripts_for_campaign("my-campaign")) == ["s1", "s2"]


def test_bulk_campaign_invalid_slug_redirects_with_error(client, tmp_path, monkeypatch):
    """bulk-campaign rejects an invalid campaign slug."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))

    resp = client.post(
        "/transcripts/bulk-campaign",
        data={"transcript_id": ["1"], "campaign": "../../evil"},
        follow_redirects=False,
    )

    assert resp.status_code == 303
    assert "error=invalid_campaign" in resp.headers["location"]


# ---------------------------------------------------------------------------
# GET /transcribe/jobs/{job_id}/excerpt/{speaker_name} on-disk fallback
# must be scoped to the job's own transcript stem, never glob the whole
# output directory (which could serve a different transcript's same-labelled
# excerpt clip).
# ---------------------------------------------------------------------------

def test_job_excerpt_fallback_scoped_to_job_stem(client, tmp_path):
    """When the in-memory clip_path is missing, the fallback must only look
    for `<this job's transcript stem>_excerpt_<label>.mp3` -- a decoy file
    from a different transcript with the same speaker label must never be
    served."""
    from wisper_transcribe.web.jobs import Job, COMPLETED
    from datetime import datetime
    import uuid

    transcript = _reg(tmp_path / "session01.md", "# Session 01", encoding="utf-8")

    # The correct on-disk clip for THIS job's transcript stem.
    correct_clip = tmp_path / "session01_excerpt_SPEAKER_00.mp3"
    correct_clip.write_bytes(b"correct-clip-bytes")

    # A decoy belonging to a different transcript, same speaker label --
    # must never be served for this job.
    decoy_clip = tmp_path / "otherstem_excerpt_SPEAKER_00.mp3"
    decoy_clip.write_bytes(b"decoy-clip-bytes")

    job = Job(
        id=str(uuid.uuid4()),
        status=COMPLETED,
        created_at=datetime.now(),
        input_path=str(tmp_path / "audio.mp3"),
        kwargs={},
        output_path=str(transcript),
    )
    client.app.state.job_queue._jobs[job.id] = job

    resp = client.get(f"/transcribe/jobs/{job.id}/excerpt/SPEAKER_00")

    assert resp.status_code == 200
    assert resp.content == b"correct-clip-bytes"


def test_job_excerpt_fallback_404_when_job_gone(client, tmp_path):
    """If the in-memory job is gone (server restarted), the route can't know
    which transcript stem to scope a fallback glob to -- it must 404 rather
    than blindly serving whatever matching file happens to exist on disk."""
    decoy_clip = tmp_path / "session01_excerpt_SPEAKER_00.mp3"
    decoy_clip.write_bytes(b"should-not-be-served")

    resp = client.get("/transcribe/jobs/nonexistent-job-id/excerpt/SPEAKER_00")

    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# _build_tailwind must not crash startup when input.css is missing
# ---------------------------------------------------------------------------

def test_build_tailwind_missing_input_css_does_not_raise(tmp_path, monkeypatch):
    """A missing input.css (e.g. a stripped install) warns and continues
    instead of crashing startup."""
    import wisper_transcribe.web.app as app_module

    missing_input = tmp_path / "does-not-exist.css"
    output_css = tmp_path / "tailwind.min.css"
    output_css.write_text("/* stale */", encoding="utf-8")

    monkeypatch.setattr(app_module, "_INPUT_CSS", missing_input)
    monkeypatch.setattr(app_module, "_OUTPUT_CSS", output_css)

    # Should not raise, and should fall through to attempt (and gracefully
    # fail) the subprocess rebuild rather than crashing on the stat() call.
    app_module._build_tailwind()


def _post_config(client, data, stored=None):
    captured = {}
    with patch("wisper_transcribe.web.routes.config.load_config", return_value=dict(stored or {})), \
         patch("wisper_transcribe.web.routes.config.save_config", side_effect=captured.update):
        client.post("/config", data=data, follow_redirects=False)
    return captured


def test_config_post_forced_alignment_saved(client):
    assert _post_config(client, {"forced_alignment": "false"})["forced_alignment"] == "false"


def test_config_post_rejects_value_outside_choices(client):
    saved = _post_config(client, {"forced_alignment": "sometimes", "device": "tpu"},
                         stored={"forced_alignment": "auto", "device": "cpu"})
    assert saved["forced_alignment"] == "auto"
    assert saved["device"] == "cpu"


def test_config_page_shows_forced_alignment(client):
    with patch("wisper_transcribe.web.routes.config.load_config",
               return_value={"forced_alignment": "true"}), \
         patch("wisper_transcribe.web.routes.config.get_config_path",
               return_value=Path("/tmp/config.toml")):
        resp = client.get("/config")
    assert b'name="forced_alignment"' in resp.content
    assert b'<option value="true" selected>' in resp.content


# ---------------------------------------------------------------------------
# Deleting a transcript unlinks it from its campaign
# ---------------------------------------------------------------------------


def _campaign_with(stems):
    from wisper_transcribe.campaign_manager import create_campaign
    from wisper_transcribe.config import get_output_root
    c = create_campaign("Test Campaign")
    out = get_output_root()
    for s in stems:
        _reg(out / f"{s}.md", "#")
        _seed.move_to_campaign(s, c.slug)
    return c.slug


def test_delete_transcript_removes_campaign_entry(client, tmp_path):
    from wisper_transcribe.campaign_manager import get_transcripts_for_campaign
    from wisper_transcribe.config import get_output_root
    from wisper_transcribe import transcript_locations

    slug = _campaign_with(["session01", "session02"])
    tid = transcript_locations.locate_path(get_output_root() / "session01.md").id
    client.post(f"/transcripts/{tid}/delete", follow_redirects=False)
    assert get_transcripts_for_campaign(slug) == ["session02"]


def test_bulk_delete_removes_campaign_entries(client, tmp_path):
    from wisper_transcribe.campaign_manager import get_transcripts_for_campaign
    from wisper_transcribe.config import get_output_root
    from wisper_transcribe import transcript_locations

    slug = _campaign_with(["a", "b", "c"])
    out = get_output_root()
    client.post("/transcripts/bulk-delete",
                data={"transcript_id": [str(transcript_locations.locate_path(out / "a.md").id),
                                        str(transcript_locations.locate_path(out / "c.md").id)]},
                follow_redirects=False)
    assert get_transcripts_for_campaign(slug) == ["b"]


def test_campaign_page_marks_missing_transcripts(client, tmp_path):
    from wisper_transcribe.campaign_manager import create_campaign
    from wisper_transcribe.config import get_output_root
    from wisper_transcribe import transcript_store

    c = create_campaign("Test Campaign")
    out = get_output_root()
    _reg(out / "present.md", "#")
    present_id = _seed.move_to_campaign("present", c.slug)
    gone_id = _seed.move_to_campaign("gone", c.slug)   # a row with no file
    resp = client.get(f"/campaigns/{c.slug}")
    html = resp.text
    assert f'href="/transcripts/{present_id}"' in html
    assert f'href="/transcripts/{gone_id}"' not in html  # no dead link
    assert "MISSING" in html
    # Still listed (not pruned), so the remove control can clear it.
    assert f'name="transcript_id" value="{gone_id}"' in html


def _job_page_data(html: str) -> dict:
    """The job page script's ``dataset``, as the browser would build it."""
    from ._page_scripts import script_dataset
    return script_dataset(html, "job_detail.js")


@pytest.mark.parametrize("will_align", [True, False])
def test_job_detail_align_step_only_when_aligning(client, will_align):
    # Inject a pending job directly: a submitted one would be picked up by the
    # worker, and without ffmpeg (CI) it fails before the page renders.
    import uuid
    from datetime import datetime
    from wisper_transcribe.web.jobs import JOB_TRANSCRIPTION, Job
    job = Job(id=str(uuid.uuid4()), status="pending", created_at=datetime.now(),
              input_path="/tmp/align_step.mp3", kwargs={}, name="align_step",
              job_type=JOB_TRANSCRIPTION)
    client.app.state.job_queue._jobs[job.id] = job
    with patch("wisper_transcribe.web.jobs.Job.will_align", new=will_align):
        html = client.get(f"/transcribe/jobs/{job.id}").text
    assert ('id="step_align"' in html) is will_align
    assert ("align" in _job_page_data(html)["steps"].split()) is will_align


# Minimal DOM + EventSource for running the job page's script under Node:
# every element id resolves to a plain object, and each SSE payload is fed to
# es.onmessage in turn, recording the bar width and step label after each.
_JOB_PAGE_HARNESS = r"""
const els = {};
const el = id => els[id] || (els[id] = {style: {}, textContent: '', innerHTML: '',
  scrollTop: 0, scrollHeight: 0, insertBefore() {}, appendChild() {}});
let n = 0;
globalThis.document = {currentScript: {dataset: %DATASET%}, getElementById: el, createElement: () => el('_new' + n++),
                       createTextNode: () => ({})};
let es;
globalThis.EventSource = class { constructor() { es = this; } addEventListener() {} close() {} };
globalThis.setInterval = () => 0;
%SCRIPT%
const out = [];
for (const evt of %EVENTS%) {
  es.onmessage({data: JSON.stringify(evt)});
  out.push([parseFloat(el('progress-bar').style.width) || 0, el('step-label').textContent]);
}
console.log(JSON.stringify(out));
"""


def _bar(desc, pct, unit="chunk"):
    return {"type": "progress", "message": f"{desc}: {pct:3d}%|####      | {pct}/100 [00:01<00:01, 5.00{unit}/s]"}


def test_job_detail_bar_never_moves_backwards_through_diarize_stages(client):
    """Each diarize stage (and Align after it) reports its own 0-100% bar.
    The page maps them onto one forward-only bar: segmentation fills the
    first 10% of the Diarize slice, speaker embeddings the rest."""
    import json
    import re
    import shutil
    import subprocess
    import uuid
    from datetime import datetime
    from wisper_transcribe.web.jobs import JOB_TRANSCRIPTION, Job

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js not installed")
    job = Job(id=str(uuid.uuid4()), status="pending", created_at=datetime.now(),
              input_path="/tmp/diarize_bar.wav", kwargs={}, name="diarize_bar",
              job_type=JOB_TRANSCRIPTION)
    client.app.state.job_queue._jobs[job.id] = job
    with patch("wisper_transcribe.web.jobs.Job.will_align", new=True):
        html = client.get(f"/transcribe/jobs/{job.id}").text
    steps = re.findall(r'id="step_([a-z]+)"', html)
    from ._page_scripts import PAGES_DIR
    script = (PAGES_DIR / "job_detail.js").read_text(encoding="utf-8")
    events = [
        {"type": "log", "message": "Model  : large-v3-turbo (cuda, float16)"},
        _bar("  Transcribing", 100, "s"),
        _bar("  Diarizing 1/2 · segmentation", 50),
        _bar("  Diarizing 1/2 · segmentation", 100),
        _bar("  Diarizing 2/2 · speaker embeddings", 0, "batch"),
        _bar("  Diarizing 2/2 · speaker embeddings", 50, "batch"),
        _bar("  Diarizing 2/2 · speaker embeddings", 100, "batch"),
        {"type": "log", "message": "Diarize speaker embeddings: 824 batches (165.0s)"},
        _bar("  Aligning words", 0, "seg"),
        _bar("  Aligning words", 50, "seg"),
    ]
    harness = (_JOB_PAGE_HARNESS.replace("%SCRIPT%", script)
               .replace("%DATASET%", json.dumps(_job_page_data(html)))
               .replace("%EVENTS%", json.dumps(events)))
    run = subprocess.run([node, "-"], input=harness, capture_output=True,
                         text=True, encoding="utf-8", timeout=30)
    assert run.returncode == 0, run.stderr
    out = json.loads(run.stdout)
    widths = [w for w, _ in out]
    assert widths == sorted(widths), widths

    slice_w = 100 / len(steps)
    d, a = steps.index("diarize") * slice_w, steps.index("align") * slice_w
    assert widths[3] == pytest.approx(d + 0.10 * slice_w)   # segmentation done
    assert widths[4] == pytest.approx(d + 0.10 * slice_w)   # embeddings 0%: no jump back
    assert widths[5] == pytest.approx(d + 0.55 * slice_w)
    assert widths[6] == pytest.approx(d + slice_w)
    assert widths[8] == pytest.approx(a)
    assert widths[9] == pytest.approx(a + 0.5 * slice_w)
    assert out[3][1] == "Diarizing (1/2: segmentation)…"
    assert out[5][1] == "Diarizing (2/2: speaker embeddings)…"
    assert out[9][1] == "Aligning words…"


# ---------------------------------------------------------------------------
# Upload name collisions: never silently reuse or replace a transcript
# ---------------------------------------------------------------------------

def _post_upload(client, out_dir, filename="session.mp3", **data):
    from wisper_transcribe.web.jobs import Job
    import uuid

    fake_job = MagicMock(spec=Job)
    fake_job.id = str(uuid.uuid4())
    with patch("wisper_transcribe.web.routes.transcribe.get_output_root", return_value=out_dir), \
         patch.object(client.app.state.job_queue, "submit", return_value=fake_job) as mock_submit:
        resp = client.post(
            "/transcribe",
            files={"file": (filename, b"fake audio", "audio/mpeg")},
            data=data, follow_redirects=False,
        )
    return resp, mock_submit


def test_upload_with_taken_name_is_refused(client, tmp_path):
    _reg(tmp_path / "session.md", "old", encoding="utf-8")
    resp, mock_submit = _post_upload(client, tmp_path)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/transcribe?error=name_exists"
    mock_submit.assert_not_called()
    assert (tmp_path / "session.md").read_text(encoding="utf-8") == "old"


def test_upload_with_taken_name_and_overwrite_submits(client, tmp_path):
    _reg(tmp_path / "session.md", "old", encoding="utf-8")
    resp, mock_submit = _post_upload(client, tmp_path, clash="overwrite")
    assert resp.status_code == 303
    assert mock_submit.call_args.kwargs["overwrite"] is True


def test_upload_with_new_name_does_not_overwrite(client, tmp_path):
    resp, mock_submit = _post_upload(client, tmp_path)
    assert mock_submit.call_args.kwargs["overwrite"] is False


def test_name_exists_error_is_explained(client):
    resp = client.get("/transcribe?error=name_exists")
    assert "already exists, so nothing was started" in resp.text


def test_name_check_reports_existing_transcript_and_campaign(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setenv("WISPER_OUTPUT_DIR", str(out))
    from wisper_transcribe.campaign_manager import create_campaign

    _reg(out / "session 1.md", "x", encoding="utf-8")
    create_campaign("The Game")
    _seed.move_to_campaign("session 1", "the-game")

    import os
    from datetime import datetime

    stamp = datetime(2026, 9, 12, 21, 40).timestamp()
    os.utime(out / "session 1.md", (stamp, stamp))

    data = client.get("/transcribe/name-check", params={"filename": "session 1.mp3"}).json()
    assert data == {"exists": True, "campaign": "The Game", "modified": "2026-09-12 21:40",
                    "missing": False, "clashes": ["md"], "overwrite_allowed": True}
    data = client.get("/transcribe/name-check", params={"filename": "other.mp3"}).json()
    assert data == {"exists": False, "campaign": None, "modified": None,
                    "missing": False, "clashes": [], "overwrite_allowed": True}


def test_name_check_reports_a_foreign_flac(client, tmp_path, monkeypatch):
    """A <stem>.flac that isn't the named transcript's own audio is a clash,
    with its modified time."""
    import os
    from datetime import datetime

    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setenv("WISPER_OUTPUT_DIR", str(out))
    flac = out / "take.flac"
    flac.write_bytes(b"not ours")
    stamp = datetime(2026, 1, 2, 3, 4).timestamp()
    os.utime(flac, (stamp, stamp))

    data = client.get("/transcribe/name-check", params={"filename": "take.mp4"}).json()

    assert data["exists"] is True and data["clashes"] == ["flac"]
    assert data["modified"] == "2026-01-02 03:04"
    assert data["campaign"] is None


def test_name_check_ignores_the_transcripts_own_flac_and_flags_a_missing_transcript(
        client, tmp_path, monkeypatch):
    from wisper_transcribe import transcript_reconcile, transcript_store as ts

    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setenv("WISPER_OUTPUT_DIR", str(out))
    md = _reg(out / "mine.md", "x", encoding="utf-8")
    ts.register("mine", origin="job")
    flac = out / "mine.flac"
    flac.write_bytes(b"ours")
    ts.set_audio(md, flac)
    md.unlink()
    flac.unlink()
    transcript_reconcile.reconcile()  # flags the transcript missing

    data = client.get("/transcribe/name-check", params={"filename": "mine.mp4"}).json()
    assert data["missing"] is True and data["clashes"] == ["missing"] and data["exists"] is True

    # With its own file back and the .md present, only the .md clashes.
    _reg(md, "x")
    flac.write_bytes(b"ours")
    transcript_reconcile.reconcile()
    ts.set_audio(md, flac)
    data = client.get("/transcribe/name-check", params={"filename": "mine.mp4"}).json()
    assert data["clashes"] == ["md"]


def test_upload_refused_for_a_flac_only_clash_without_overwrite(client, tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setenv("WISPER_OUTPUT_DIR", str(out))
    (out / "session.flac").write_bytes(b"someone elses")

    resp, mock_submit = _post_upload(client, out)
    assert resp.headers["location"] == "/transcribe?error=name_exists"
    mock_submit.assert_not_called()

    # A foreign .flac can't be overwritten: only Keep both or Cancel.
    data = client.get("/transcribe/name-check", params={"filename": "session.mp4"}).json()
    assert data["clashes"] == ["flac"] and data["overwrite_allowed"] is False

    resp, mock_submit = _post_upload(client, out, clash="keep_both")
    assert mock_submit.call_args.kwargs["original_stem"] == "session (2)"
    assert mock_submit.call_args.kwargs["overwrite"] is False



def _queued_transcription(client, out_dir, stem, status="pending"):
    """A transcription job in the queue that will write ``<stem>.md`` in ``out_dir``."""
    import uuid
    from datetime import datetime

    from wisper_transcribe.web.jobs import JOB_TRANSCRIPTION, Job

    job = Job(id=str(uuid.uuid4()), status=status, created_at=datetime.now(),
              input_path="x.mp3", kwargs={"output_stem": stem, "output_dir": out_dir},
              name=stem, job_type=JOB_TRANSCRIPTION)
    client.app.state.job_queue._jobs[job.id] = job
    return job


def test_upload_of_a_name_a_queued_job_will_write(client, tmp_path):
    """Two uploads of one name queued together: the second is refused (or
    becomes "<name> (2)" with Keep both) instead of failing after its wait
    with "Transcript already exists"."""
    other = tmp_path / "elsewhere"
    other.mkdir()
    _queued_transcription(client, other, "session")            # another folder: no clash
    resp, mock_submit = _post_upload(client, tmp_path)
    assert mock_submit.call_args.kwargs["original_stem"] == "session"

    _queued_transcription(client, tmp_path, "session", status="running")
    resp, mock_submit = _post_upload(client, tmp_path)
    assert resp.headers["location"] == "/transcribe?error=name_exists"
    mock_submit.assert_not_called()

    _queued_transcription(client, tmp_path, "session (2)")
    resp, mock_submit = _post_upload(client, tmp_path, clash="keep_both")
    assert mock_submit.call_args.kwargs["original_stem"] == "session (3)"

def test_upload_passes_the_original_filename_as_source_name(client, tmp_path):
    resp, mock_submit = _post_upload(client, tmp_path)
    assert mock_submit.call_args.kwargs["source_name"] == "session.mp3"
    assert mock_submit.call_args.kwargs["original_stem"] == "session"


def _run_upload_job(call):
    """Run the job a /transcribe POST submitted, with process_file writing
    what the pipeline writes (the .md and its registration)."""
    from wisper_transcribe import transcript_store
    from wisper_transcribe.web.jobs import JobQueue

    out_dir = Path(call.kwargs["output_dir"])

    def _process(path, _result_store=None, job_id=None, **kwargs):
        md = out_dir / (kwargs["output_stem"] + ".md")
        md.write_text("# t", encoding="utf-8")
        transcript_store.register(md, origin="job")
        return md

    queue = JobQueue()
    job = queue.submit(*call.args, **call.kwargs)
    with patch("wisper_transcribe.audio_utils.convert_to_wav", side_effect=lambda p, **kw: Path(p)), \
         patch("wisper_transcribe.web.jobs.transcription.process_file", side_effect=_process):
        queue._run_job(job)
    return job


def _campaign_env(tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    monkeypatch.setenv("WISPER_OUTPUT_DIR", str(out))
    return out


def test_upload_with_a_campaign_lands_in_its_folder(client, tmp_path, monkeypatch):
    out = _campaign_env(tmp_path, monkeypatch)
    from wisper_transcribe import campaign_folders
    from wisper_transcribe.campaign_manager import get_transcripts_for_campaign

    cid = _seed.seed_campaign("The Game", data_dir=tmp_path)
    folder = campaign_folders.ensure_folder(cid, data_dir=tmp_path)

    resp, mock_submit = _post_upload(client, out, campaign="the-game")
    assert resp.status_code == 303
    assert Path(mock_submit.call_args.kwargs["output_dir"]) == folder

    _run_upload_job(mock_submit.call_args)
    assert (folder / "session.md").is_file()
    assert get_transcripts_for_campaign("the-game") == ["session"]


def test_upload_same_name_in_another_campaign_is_no_clash(client, tmp_path, monkeypatch):
    out = _campaign_env(tmp_path, monkeypatch)
    from wisper_transcribe import campaign_folders

    a = _seed.seed_campaign("Alpha", slug="alpha", data_dir=tmp_path)
    b = _seed.seed_campaign("Beta", slug="beta", data_dir=tmp_path)
    folder_a = campaign_folders.ensure_folder(a, data_dir=tmp_path)
    folder_b = campaign_folders.ensure_folder(b, data_dir=tmp_path)
    (folder_a / "session.md").write_text("x")
    from wisper_transcribe import transcript_store
    transcript_store.register(folder_a / "session.md", origin="job")

    resp, mock_submit = _post_upload(client, out, campaign="beta")
    assert resp.status_code == 303 and mock_submit.called
    assert Path(mock_submit.call_args.kwargs["output_dir"]) == folder_b


def test_upload_same_name_in_same_campaign_keep_both(client, tmp_path, monkeypatch):
    out = _campaign_env(tmp_path, monkeypatch)
    from wisper_transcribe import campaign_folders
    from wisper_transcribe.campaign_manager import get_transcripts_for_campaign

    cid = _seed.seed_campaign("The Game", data_dir=tmp_path)
    folder = campaign_folders.ensure_folder(cid, data_dir=tmp_path)
    (folder / "session.md").write_text("old", encoding="utf-8")
    from wisper_transcribe import transcript_store
    transcript_store.register(folder / "session.md", origin="job")

    resp, mock_submit = _post_upload(client, out, campaign="the-game")
    assert resp.headers["location"] == "/transcribe?error=name_exists"

    resp, mock_submit = _post_upload(client, out, campaign="the-game", clash="keep_both")
    assert mock_submit.call_args.kwargs["original_stem"] == "session (2)"
    _run_upload_job(mock_submit.call_args)
    assert (folder / "session (2).md").is_file()
    assert (folder / "session.md").read_text(encoding="utf-8") == "old"


def test_upload_name_equal_to_the_journal_name_is_reserved(client, tmp_path, monkeypatch):
    out = _campaign_env(tmp_path, monkeypatch)
    from wisper_transcribe import campaign_folders

    cid = _seed.seed_campaign("The Game", data_dir=tmp_path)
    campaign_folders.ensure_folder(cid, data_dir=tmp_path)

    # The folder is "The Game"; its journal is "The Game Journal.md".
    data = client.get("/transcribe/name-check",
                      params={"filename": "The Game Journal.md", "campaign": "the-game"}).json()
    assert data["clashes"] == ["reserved"] and data["overwrite_allowed"] is False

    resp, _ = _post_upload(client, out, campaign="the-game",
                           filename="The Game Journal.md")
    assert resp.status_code == 303


def test_upload_into_a_taken_folder_is_refused(client, tmp_path, monkeypatch):
    out = _campaign_env(tmp_path, monkeypatch)
    _seed.seed_campaign("The Game", data_dir=tmp_path)
    (out / "The Game").mkdir()
    (out / "The Game" / "notes.md").write_text("user's own")

    with patch.object(client.app.state.job_queue, "submit") as submit, \
         patch("tempfile.NamedTemporaryFile") as spy:
        resp = client.post("/transcribe", files={"file": ("session.mp3", b"x", "audio/mpeg")},
                           data={"campaign": "the-game"}, follow_redirects=False)
    assert resp.headers["location"] == "/transcribe?error=folder_taken"
    assert spy.call_count == 0 and submit.call_count == 0
    assert (out / "The Game" / "notes.md").read_text() == "user's own"


def test_name_check_on_a_taken_folder_returns_folder_taken(client, tmp_path, monkeypatch):
    out = _campaign_env(tmp_path, monkeypatch)
    _seed.seed_campaign("The Game", data_dir=tmp_path)
    (out / "The Game").mkdir()
    (out / "The Game" / "notes.md").write_text("user's own")

    data = client.get("/transcribe/name-check",
                      params={"filename": "session.mp3", "campaign": "the-game"}).json()
    assert data["clashes"] == ["folder_taken"] and data["overwrite_allowed"] is False
    assert (out / "The Game" / "notes.md").exists()  # nothing created


def test_upload_names_are_made_safe():
    from wisper_transcribe.web.routes.transcribe import _upload_stem

    assert _upload_stem(".wisper-tmp-x.mp3") == "wisper-tmp-x"
    assert _upload_stem("CON.mp3") == "CON_"
    assert len(_upload_stem("a" * 150 + ".mp3")) == 100


def test_upload_overwrite_of_a_misplaced_session_reuses_its_row(client, tmp_path, monkeypatch):
    """Overwriting a misplaced session writes where its .md is: one row, one file."""
    out = _campaign_env(tmp_path, monkeypatch)
    from wisper_transcribe import campaign_folders, db, transcript_store
    from wisper_transcribe.campaign_manager import get_transcripts_for_campaign

    cid = _seed.seed_campaign("The Game", data_dir=tmp_path)
    folder = campaign_folders.ensure_folder(cid, data_dir=tmp_path)
    misplaced = out / "session.md"
    misplaced.write_text("old", encoding="utf-8")
    tid = transcript_store.register(misplaced, origin="job")
    _seed.move_to_campaign("session", "the-game", data_dir=tmp_path)

    resp, mock_submit = _post_upload(client, out, campaign="the-game", clash="overwrite")
    assert resp.status_code == 303
    assert Path(mock_submit.call_args.kwargs["output_dir"]) == out
    assert mock_submit.call_args.kwargs["original_stem"] == "session"

    _run_upload_job(mock_submit.call_args)
    with db.connection() as conn:
        ids = [r[0] for r in conn.execute("SELECT id FROM transcripts")]
    assert ids == [tid]
    assert misplaced.is_file()
    assert not (folder / "session.md").exists()
    assert get_transcripts_for_campaign("the-game") == ["session"]


def test_campaign_page_offers_relink_and_relink_route(client, tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setenv("WISPER_OUTPUT_DIR", str(out))
    from wisper_transcribe import atomic_files, transcript_locations, transcript_reconcile
    from wisper_transcribe.campaign_manager import (
        create_campaign, get_transcripts_for_campaign,
    )

    monkeypatch.setattr(atomic_files, "is_case_insensitive", lambda d: False)
    create_campaign("Game")
    md = _reg(out / "s01.md", "x", encoding="utf-8")
    old_id = _tid(md)
    _seed.move_to_campaign("s01", "game")
    (out / "s01.md").rename(out / "Session 01 renamed.md")
    import os
    os.utime(out / "Session 01 renamed.md", ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    # Reconcile registers the renamed file so the relink form has a candidate.
    transcript_reconcile.reconcile(out)
    new_id = transcript_locations.locate_path(out / "Session 01 renamed.md").id

    resp = client.get("/campaigns/game")
    assert "MISSING" in resp.text
    assert 'data-testid="relink-form"' in resp.text
    assert "Session 01 renamed" in resp.text

    resp = client.post("/campaigns/game/transcripts/relink",
                       data={"old_id": str(old_id), "new_id": str(new_id)},
                       follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/campaigns/game"
    assert get_transcripts_for_campaign("game") == ["Session 01 renamed"]

    resp = client.post("/campaigns/game/transcripts/relink",
                       data={"old_id": str(old_id), "new_id": str(new_id)},
                       follow_redirects=False)
    assert resp.headers["location"] == "/campaigns/game?error=relink_failed"


def test_transcripts_page_has_bulk_actions_wired_to_routes(client, tmp_path, monkeypatch):
    """The bulk bar posts `transcript_id` (+ `campaign`) to the existing bulk routes."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setenv("WISPER_OUTPUT_DIR", str(out))
    from wisper_transcribe.campaign_manager import create_campaign

    create_campaign("Game")
    md = _reg(out / "s01.md", "---\ntitle: Session One\n---\n\nx\n", encoding="utf-8")
    tid = _tid(md)
    resp = client.get("/transcripts")
    assert 'data-testid="bulk-transcripts-bar"' in resp.text
    assert f'class="transcript-select" value="{tid}"' in resp.text
    assert 'action="/transcripts/bulk-delete"' in resp.text
    assert 'action="/transcripts/bulk-campaign"' in resp.text
    from ._page_scripts import PAGES_DIR
    script = (PAGES_DIR / "transcripts.js").read_text(encoding="utf-8")
    assert "input.name = 'transcript_id'" in script
    assert '<option value="game">Game</option>' in resp.text

    resp = client.post("/transcripts/bulk-campaign", data={"transcript_id": [str(tid)], "campaign": "game"},
                       follow_redirects=False)
    from wisper_transcribe.campaign_manager import get_transcripts_for_campaign
    assert get_transcripts_for_campaign("game") == ["s01"]


# ---------------------------------------------------------------------------
# Needs attention (Transcripts page)
# ---------------------------------------------------------------------------


def _kept_owner():
    from wisper_transcribe import file_registry, transcript_locations
    from wisper_transcribe.config import get_output_root

    loc = transcript_locations.locate_path(get_output_root() / "kept.md")
    return file_registry.Owner("transcript", loc.id)


def _attention_setup():
    from wisper_transcribe import file_registry, transcript_store as ts
    from wisper_transcribe.config import get_output_root

    out = get_output_root()
    _reg(out / "kept.md", "---\ntitle: Kept\n---\n\nx\n")
    return out, ts, file_registry
    return out, ts, file_registry


def test_needs_attention_panel_is_hidden_when_nothing_needs_it(client):
    out, _, _ = _attention_setup()
    resp = client.get("/transcripts")
    assert resp.status_code == 200 and 'data-testid="needs-attention"' not in resp.text


def test_needs_attention_lists_orphans_with_delete_only_for_output_files(client):
    from wisper_transcribe.config import get_data_dir

    out, ts, fr = _attention_setup()
    _reg(out / "ghost.summary.md", "orphan", encoding="utf-8")
    stray = get_data_dir() / "recordings" / "no-such-recording" / "combined.wav"
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"RIFF")

    resp = client.get("/transcripts")
    assert 'data-testid="needs-attention"' in resp.text
    assert "ghost.summary.md" in resp.text and "combined.wav" in resp.text
    assert resp.text.count('action="/transcripts/needs-attention/delete-file"') == 1
    assert "Relinking a missing transcript to its renamed file brings its files along." in resp.text

    resp = client.post("/transcripts/needs-attention/delete-file",
                       data={"name": "ghost.summary.md"}, follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/transcripts"
    assert not (out / "ghost.summary.md").exists()
    assert stray.exists()
    assert "ghost.summary.md" not in client.get("/transcripts").text


def test_delete_file_route_refuses_what_it_does_not_list(client):
    out, ts, fr = _attention_setup()
    _reg(out / "kept.summary.md", "mine", encoding="utf-8")
    fr.sync(out)                                          # registered to "kept"
    (out / "notes.txt").write_text("user file", encoding="utf-8")
    _reg(out / "needs-attention.md", "a transcript", encoding="utf-8")
    ts.register("needs-attention", origin="job")

    for name in ("kept.summary.md", "notes.txt", "kept.md", "needs-attention.md",
                 "needs-attention", "../kept.summary.md"):
        resp = client.post("/transcripts/needs-attention/delete-file", data={"name": name},
                           follow_redirects=False)
        assert resp.status_code in (303, 400), name
    assert all((out / n).exists() for n in
               ("kept.summary.md", "notes.txt", "kept.md", "needs-attention.md"))
    assert client.get("/transcripts/needs-attention").status_code == 200


def test_unregistered_flac_can_be_deleted_from_the_panel(client):
    out, ts, fr = _attention_setup()
    (out / "mystery.flac").write_bytes(b"fLaC")
    assert "mystery.flac" in client.get("/transcripts").text
    client.post("/transcripts/needs-attention/delete-file", data={"name": "mystery.flac"})
    assert not (out / "mystery.flac").exists()


def test_forget_clears_a_registered_file_deleted_by_hand(client):
    out, ts, fr = _attention_setup()
    _reg(out / "kept.summary.md", "mine", encoding="utf-8")
    fr.sync(out)
    (out / "kept.summary.md").unlink()

    page = client.get("/transcripts")
    assert 'data-testid="missing-file"' in page.text and "kept.summary.md" in page.text
    row = fr.file_for(_kept_owner(), "summary")
    resp = client.post("/transcripts/needs-attention/forget", data={"file_id": str(row.id)},
                       follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/transcripts"
    assert fr.file_for(_kept_owner(), "summary") is None
    assert 'data-testid="missing-file"' not in client.get("/transcripts").text


def test_forget_refuses_a_file_that_is_on_disk_or_not_a_number(client):
    out, ts, fr = _attention_setup()
    row = fr.file_for(_kept_owner(), "transcript")
    resp = client.post("/transcripts/needs-attention/forget", data={"file_id": str(row.id)},
                       follow_redirects=False)
    assert resp.headers["location"] == "/transcripts?error=forget_failed"
    assert fr.file_for(_kept_owner(), "transcript") is not None
    assert client.post("/transcripts/needs-attention/forget", data={"file_id": "x"}).status_code == 400


def test_missing_transcript_is_listed_and_relinked_with_its_files(client):
    from wisper_transcribe import transcript_locations
    import os

    out, ts, fr = _attention_setup()
    old_id = transcript_locations.locate_path(out / "kept.md").id
    _reg(out / "kept.summary.md", "mine", encoding="utf-8")
    (out / "kept_diar.json").write_text("{}", encoding="utf-8")
    fr.sync(out)
    (out / "kept.md").rename(out / "renamed.md")
    os.utime(out / "renamed.md", ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))

    page = client.get("/transcripts")
    assert 'data-testid="missing-transcript"' in page.text
    assert 'data-testid="relink-form"' in page.text
    assert "Its summary, speaker clips, and audio are deleted too." in page.text
    new_id = transcript_locations.locate_path(out / "renamed.md").id

    resp = client.post("/transcripts/relink", data={"old_id": str(old_id), "new_id": str(new_id)},
                       follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/transcripts"
    assert (out / "renamed.summary.md").exists() and (out / "renamed_diar.json").exists()
    assert not (out / "kept.summary.md").exists()
    assert 'data-testid="needs-attention"' not in client.get("/transcripts").text


def test_relink_route_reports_a_kept_name_and_a_failure(client):
    from wisper_transcribe import transcript_locations
    import os

    out, ts, fr = _attention_setup()
    old_id = transcript_locations.locate_path(out / "kept.md").id
    _reg(out / "kept.summary.md", "mine", encoding="utf-8")
    fr.sync(out)
    (out / "kept.md").rename(out / "renamed.md")
    os.utime(out / "renamed.md", ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    _reg(out / "renamed.summary.md", "theirs", encoding="utf-8")
    client.get("/transcripts")
    new_id = transcript_locations.locate_path(out / "renamed.md").id

    resp = client.post("/transcripts/relink", data={"old_id": str(old_id), "new_id": str(new_id)},
                       follow_redirects=False)
    assert resp.headers["location"] == "/transcripts?notice=relink_kept_names"
    assert "Some files kept their old name" in client.get(resp.headers["location"]).text

    resp = client.post("/transcripts/relink", data={"old_id": str(old_id), "new_id": str(new_id)},
                       follow_redirects=False)
    assert resp.headers["location"] == "/transcripts?error=relink_failed"


def test_campaign_relink_route_reports_a_kept_name(client):
    from wisper_transcribe import transcript_locations
    import os
    from wisper_transcribe.campaign_manager import create_campaign

    out, ts, fr = _attention_setup()
    old_id = transcript_locations.locate_path(out / "kept.md").id
    create_campaign("Game")
    _seed.move_to_campaign("kept", "game")
    _reg(out / "kept.summary.md", "mine", encoding="utf-8")
    fr.sync(out)
    (out / "kept.md").rename(out / "renamed.md")
    os.utime(out / "renamed.md", ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    _reg(out / "renamed.summary.md", "theirs", encoding="utf-8")
    client.get("/campaigns/game")
    new_id = transcript_locations.locate_path(out / "renamed.md").id

    resp = client.post("/campaigns/game/transcripts/relink",
                       data={"old_id": str(old_id), "new_id": str(new_id)}, follow_redirects=False)
    assert resp.headers["location"] == "/campaigns/game?notice=relink_kept_names"
    assert "Some files kept their old name" in client.get(resp.headers["location"]).text


def test_startup_logs_what_needs_attention(tmp_path, monkeypatch, caplog):
    import logging
    from fastapi.testclient import TestClient
    from wisper_transcribe.path_utils import get_output_dir
    from wisper_transcribe.web.app import create_app

    (get_output_dir() / "ghost.summary.md").write_text("orphan", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        with TestClient(create_app()):
            pass
    assert any("Needs attention: 0 missing transcript(s), 0 missing file(s), "
               "1 file(s) with no transcript" in r.getMessage() for r in caplog.records)
    assert (get_output_dir() / "ghost.summary.md").exists()


def _start_after(monkeypatch, caplog, *, version, seed=None):
    """Start the app on a database stopped at ``version`` and return its
    startup warnings. ``seed`` runs against that older schema; the app's first
    ``connect()`` migrates it to ``db.LATEST_VERSION``."""
    import logging
    from fastapi.testclient import TestClient
    from wisper_transcribe import db
    from wisper_transcribe.web.app import create_app

    with monkeypatch.context() as patched:
        patched.setattr(db, "MIGRATIONS", db.MIGRATIONS[:version])
        patched.setattr(db, "LATEST_VERSION", version)
        db.migrate()
        if seed is not None:
            seed()
    with caplog.at_level(logging.WARNING):
        with TestClient(create_app()):
            pass
    return [r.getMessage() for r in caplog.records]


def test_wisper_server_reports_the_upgrade_its_own_connect_applied(monkeypatch, caplog):
    """`wisper server` migrates before the app starts, so it reports the upgrade."""
    import logging
    from unittest.mock import patch

    from click.testing import CliRunner
    from wisper_transcribe import db
    from wisper_transcribe.cli import main

    with monkeypatch.context() as patched:
        patched.setattr(db, "MIGRATIONS", db.MIGRATIONS[:8])
        patched.setattr(db, "LATEST_VERSION", 8)
        db.migrate()
    with caplog.at_level(logging.WARNING), patch("uvicorn.run"):
        result = CliRunner().invoke(main, ["server", "--port", "8099"])
    assert result.exit_code == 0, result.output
    assert any(r.getMessage().startswith("Database upgraded from version 8")
               for r in caplog.records)


def _seed_v8_transcript(audio_name=None):
    """A v8 database with one root transcript and, if given, its audio file."""
    from wisper_transcribe import db
    from wisper_transcribe.path_utils import get_output_dir

    def seed():
        with db.transaction() as conn:
            conn.execute("INSERT INTO transcripts (stem, created_at, audio_rel_path) "
                         "VALUES ('s1', 'now', ?)", (audio_name,))
        (get_output_dir() / "s1.md").write_text("# s1", encoding="utf-8")
        if audio_name:
            (get_output_dir() / audio_name).write_bytes(b"not really video")
    return seed


def _seed_campaign_transcript():
    """An older database with one campaign and one session assigned to it, its
    ``.md`` in the root (so v11 reads it as misplaced). No audio to convert."""
    from wisper_transcribe import db
    from wisper_transcribe.path_utils import get_output_dir

    def seed():
        with db.transaction() as conn:
            conn.execute("INSERT INTO campaigns (id, slug, display_name, created_at) "
                         "VALUES (1, 'game', 'Game', 'now')")
            conn.execute("INSERT INTO transcripts (id, stem, created_at) VALUES (1, 's1', 'now')")
            conn.execute("INSERT INTO campaign_transcripts (transcript_id, campaign_id, position) "
                         "VALUES (1, 1, 0)")
        (get_output_dir() / "s1.md").write_text("# s1", encoding="utf-8")
    return seed


def test_startup_reports_a_database_upgrade_and_suggests_a_trim(monkeypatch, caplog):
    from wisper_transcribe import db

    messages = _start_after(monkeypatch, caplog, version=8,
                            seed=_seed_v8_transcript("s1.mp4"))
    (upgraded,) = [m for m in messages if m.startswith("Database upgraded")]
    assert upgraded.startswith(f"Database upgraded from version 8 to {db.LATEST_VERSION}; "
                               "previous copy in backups/wisper-v8-")
    assert any("wisper storage trim" in m for m in messages)


def test_startup_upgrade_without_audio_to_trim_has_no_trim_hint(monkeypatch, caplog):
    messages = _start_after(monkeypatch, caplog, version=8, seed=_seed_v8_transcript())
    assert any(m.startswith("Database upgraded from version 8") for m in messages)
    assert not any("wisper storage trim" in m for m in messages)


def test_startup_after_v10_assigned_session_suggests_organizing(monkeypatch, caplog):
    messages = _start_after(monkeypatch, caplog, version=10,
                            seed=_seed_campaign_transcript())
    assert any("move existing sessions into their campaign folders" in m for m in messages)
    assert not any("Stored audio can be shrunk" in m for m in messages)


def test_startup_after_v8_assigned_session_suggests_only_organizing(monkeypatch, caplog):
    messages = _start_after(monkeypatch, caplog, version=8,
                            seed=_seed_campaign_transcript())
    assert any("move existing sessions into their campaign folders" in m for m in messages)
    assert not any("Stored audio can be shrunk" in m for m in messages)


def test_startup_on_a_new_database_reports_no_upgrade(caplog):
    import logging
    from fastapi.testclient import TestClient
    from wisper_transcribe.web.app import create_app

    with caplog.at_level(logging.WARNING):
        with TestClient(create_app()):
            pass
    messages = [r.getMessage() for r in caplog.records]
    assert not any("Database upgraded" in m for m in messages)
    assert not any("campaign folders" in m for m in messages)
    assert not any("Stored audio" in m for m in messages)


# ---------------------------------------------------------------------------
# Campaign delete choice
# ---------------------------------------------------------------------------


def _campaign_with_session():
    from wisper_transcribe import file_registry, transcript_moves
    from wisper_transcribe.campaign_manager import create_campaign
    from wisper_transcribe import campaign_folders
    from wisper_transcribe.path_utils import get_output_dir

    out = get_output_dir()
    campaign_folders.ensure_folder(create_campaign("Game").id)
    _reg(out / "s01.md", "x", encoding="utf-8")
    _seed.move_to_campaign("s01", "game")
    assert transcript_moves.move_files_home(_seed.transcript_id("s01")).status == "moved"
    (out / "Game" / "s01.summary.md").write_text("sum", encoding="utf-8")
    journal = out / "Game" / "Game Journal.md"
    journal.write_text("journal", encoding="utf-8")
    file_registry.sync(out)  # registers the journal under its campaign
    return out, journal


def test_campaign_page_offers_both_delete_choices(client):
    _campaign_with_session()
    page = client.get("/campaigns/game").text
    assert 'data-testid="delete-campaign-keep"' in page
    assert 'data-testid="delete-campaign-everything"' in page
    assert 'name="mode" value="keep"' in page and 'name="mode" value="everything"' in page
    assert "If a session's file is open in another program" in page


def test_campaign_delete_everything_route(client):
    out, journal = _campaign_with_session()
    resp = client.post("/campaigns/game/delete", data={"mode": "everything"}, follow_redirects=False)
    assert resp.status_code == 303
    assert list(out.iterdir()) == [] and not journal.exists()
    from wisper_transcribe.campaign_manager import load_campaigns
    assert "game" not in load_campaigns()


def test_campaign_delete_keep_route_leaves_the_journal_on_disk(client):
    out, journal = _campaign_with_session()
    resp = client.post("/campaigns/game/delete", data={"mode": "keep"}, follow_redirects=False)
    assert resp.status_code == 303
    assert (out / "s01.md").exists() and journal.exists()
    from wisper_transcribe.campaign_manager import load_campaigns
    assert "game" not in load_campaigns()


def test_campaign_delete_kept_redirects_with_the_count(client):
    from wisper_transcribe import campaign_manager as cm

    _campaign_with_session()
    with patch("wisper_transcribe.web.routes.campaigns.delete_campaign",
               return_value=cm.DeleteOutcome("kept", ["s01"])):
        resp = client.post("/campaigns/game/delete",
                           data={"mode": "everything"}, follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == "/campaigns/game?error=delete_kept&count=1"


def test_campaign_delete_incomplete_redirects_with_delete_incomplete(client):
    from wisper_transcribe import campaign_manager as cm

    _campaign_with_session()
    with patch("wisper_transcribe.web.routes.campaigns.delete_campaign",
               return_value=cm.DeleteOutcome("delete_incomplete")):
        resp = client.post("/campaigns/game/delete",
                           data={"mode": "everything"}, follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == "/campaigns?error=delete_incomplete"


def test_campaign_delete_busy_redirects_with_busy(client):
    from wisper_transcribe import campaign_manager as cm

    out, journal = _campaign_with_session()
    with patch("wisper_transcribe.web.routes.campaigns.delete_campaign",
               return_value=cm.DeleteOutcome("busy")):
        resp = client.post("/campaigns/game/delete",
                           data={"mode": "keep"}, follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == "/campaigns?error=busy"
    assert journal.exists()


def test_campaign_rename_route_moves_the_folder_and_redirects(client):
    from wisper_transcribe.config import get_output_root
    from wisper_transcribe.campaign_manager import create_campaign
    from wisper_transcribe import campaign_folders

    out = get_output_root()
    c = create_campaign("Game")
    campaign_folders.ensure_folder(c.id)

    resp = client.post("/campaigns/game/rename", data={"display_name": "Renamed"},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/campaigns/renamed"
    assert (out / "Renamed").is_dir() and not (out / "Game").exists()


def test_campaign_rename_route_refuses_taken_and_redirects_with_the_code(client):
    from wisper_transcribe.campaign_manager import create_campaign

    create_campaign("Game")
    create_campaign("Other")
    resp = client.post("/campaigns/game/rename", data={"display_name": "Other"},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/campaigns/game?error=campaign_exists"


def test_campaign_rename_route_old_slug_url_is_not_found(client):
    from wisper_transcribe.campaign_manager import create_campaign

    create_campaign("Game")
    assert client.post("/campaigns/game/rename", data={"display_name": "Renamed"},
                       follow_redirects=False).status_code == 303
    assert client.get("/campaigns/game", follow_redirects=False).headers["location"].endswith(
        "error=not_found")


def test_campaign_rename_route_shows_the_form(client):
    from wisper_transcribe.campaign_manager import create_campaign

    create_campaign("Game")
    page = client.get("/campaigns/game").text
    assert 'data-testid="rename-campaign"' in page
    assert 'action="/campaigns/game/rename"' in page


def test_campaign_finish_rename_route_completes_a_pending_rename(client):
    from wisper_transcribe import campaign_folders
    from wisper_transcribe import db
    from wisper_transcribe.config import get_output_root
    from wisper_transcribe.campaign_manager import create_campaign

    c = create_campaign("Game")
    out = get_output_root()
    import os
    os.rename(out / "Game", out / "Renamed")
    with db.transaction() as conn:
        conn.execute("UPDATE campaigns SET folder_pending = 'Renamed' WHERE id = ?", (c.id,))

    resp = client.post("/campaigns/game/finish-rename", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/campaigns/game"
    assert campaign_folders._row(c.id, None)[:2] == ("Renamed", None)


def test_campaign_finish_rename_without_folder_commits_database_only(client):
    from wisper_transcribe import campaign_folders
    from wisper_transcribe import db
    from wisper_transcribe.config import get_output_root
    from wisper_transcribe.campaign_manager import create_campaign

    c = create_campaign("Game")
    (get_output_root() / "Game").rmdir()
    with db.transaction() as conn:
        conn.execute("UPDATE campaigns SET folder_pending = 'Renamed' WHERE id = ?", (c.id,))

    resp = client.post("/campaigns/game/finish-rename", data={"without_folder": "1"},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert campaign_folders._row(c.id, None)[:2] == ("Renamed", None)
    assert campaign_folders.is_claimed(c.id) is False


def test_campaign_finish_rename_staying_pending_redirects_with_rename_pending(client):
    from wisper_transcribe import db
    from wisper_transcribe.config import get_output_root
    from wisper_transcribe.campaign_manager import create_campaign

    c = create_campaign("Game")
    # Both directories present: the rename is stuck.
    (get_output_root() / "Renamed").mkdir()
    with db.transaction() as conn:
        conn.execute("UPDATE campaigns SET folder_pending = 'Renamed' WHERE id = ?", (c.id,))

    resp = client.post("/campaigns/game/finish-rename", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/campaigns/game?error=rename_pending"


def test_needs_attention_pending_rename_offers_retry(client):
    from wisper_transcribe import db
    from wisper_transcribe.config import get_output_root
    from wisper_transcribe.campaign_manager import create_campaign

    c = create_campaign("Game")
    (get_output_root() / "Renamed").mkdir()  # both present: still pending
    with db.transaction() as conn:
        conn.execute("UPDATE campaigns SET folder_pending = 'Renamed' WHERE id = ?", (c.id,))

    page = client.get("/transcripts").text
    assert 'data-testid="pending-folder"' in page
    assert 'action="/campaigns/game/finish-rename"' in page
    assert "Close it, then Retry." in page


def test_needs_attention_neither_directory_offers_finish_without_folder(client):
    from wisper_transcribe import db
    from wisper_transcribe.config import get_output_root
    from wisper_transcribe.campaign_manager import create_campaign

    c = create_campaign("Game")
    (get_output_root() / "Game").rmdir()
    with db.transaction() as conn:
        conn.execute("UPDATE campaigns SET folder_pending = 'Renamed' WHERE id = ?", (c.id,))

    page = client.get("/transcripts").text
    assert 'data-testid="pending-folder"' in page
    assert 'name="without_folder" value="1"' in page
    assert "Finish without folder" in page


def test_job_page_shows_enroll_audio_missing_notice_only_for_exact_value(client, tmp_path):
    from wisper_transcribe.web.jobs import Job, COMPLETED
    from datetime import datetime

    job = Job(id="notice-test-job", status=COMPLETED, created_at=datetime.now(),
              input_path=str(tmp_path / "audio.mp3"), kwargs={})
    client.app.state.job_queue._jobs[job.id] = job
    text = "no saved voice data"

    assert text in client.get(f"/transcribe/jobs/{job.id}?notice=enroll_audio_missing").text
    assert text not in client.get(f"/transcribe/jobs/{job.id}").text
    other = client.get(f"/transcribe/jobs/{job.id}?notice=<b>evil</b>").text
    assert text not in other and "<b>evil</b>" not in other


# ---------------------------------------------------------------------------
# Playback: audio route, data-start, player, markers
# ---------------------------------------------------------------------------

_TIMED_MD = (
    "---\ntitle: T\n---\n\n"
    "**Ann** *(00:05)*: hello there\n\n"
    "**Bob** *(1:02:03)*: later on\n"
)


def _playback_setup(tmp_path, monkeypatch, body=_TIMED_MD):
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setenv("WISPER_OUTPUT_DIR", str(out))
    md = _reg(out / "s1.md", body)
    return out, md


def _recording_for(tmp_path, md):
    from ._seed import seed_recording
    from wisper_transcribe import transcript_locations
    from wisper_transcribe.recording_manager import link_transcript

    rec = seed_recording(tmp_path)
    link_transcript(rec.id, transcript_locations.locate_path(md).id, tmp_path)
    return rec


def test_audio_route_serves_recording_combined_wav_with_range(client, tmp_path, monkeypatch):
    out, md = _playback_setup(tmp_path, monkeypatch)
    _recording_for(tmp_path, md)  # no _diar.json exists
    tid = _tid(md)
    resp = client.get(f"/transcripts/{tid}/audio", headers={"Range": "bytes=0-99"})
    assert resp.status_code == 206
    assert resp.headers["content-type"] == "audio/wav"
    assert len(resp.content) == 100


def test_audio_route_serves_upload_flac_with_range(client, tmp_path, monkeypatch):
    out, md = _playback_setup(tmp_path, monkeypatch)
    from wisper_transcribe import transcript_store as ts
    (out / "s1.flac").write_bytes(b"fLaC" + b"\x00" * 200)
    ts.set_audio(md, out / "s1.flac")
    tid = _tid(md)
    resp = client.get(f"/transcripts/{tid}/audio", headers={"Range": "bytes=0-99"})
    assert resp.status_code == 206
    assert resp.headers["content-type"] == "audio/flac"


def test_audio_route_serves_recording_combined_flac(client, tmp_path, monkeypatch):
    """A FLAC-only recording plays back as audio/flac."""
    out, md = _playback_setup(tmp_path, monkeypatch)
    rec = _recording_for(tmp_path, md)  # seed_recording writes a legacy .wav
    rec_dir = tmp_path / "recordings" / rec.id
    combined = rec_dir / "combined.flac"
    combined.write_bytes(b"fLaC" + b"\x00" * 200)
    (rec_dir / "combined.wav").unlink()  # FLAC only
    tid = _tid(md)
    resp = client.get(f"/transcripts/{tid}/audio")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "audio/flac"


def test_audio_route_404_without_audio_or_file(client, tmp_path, monkeypatch):
    out, md = _playback_setup(tmp_path, monkeypatch)
    tid = _tid(md)
    assert client.get(f"/transcripts/{tid}/audio").status_code == 404
    assert client.get("/transcripts/999999/audio", follow_redirects=False).status_code == 303
    rec = _recording_for(tmp_path, md)
    (tmp_path / "recordings" / rec.id / "combined.wav").unlink()
    assert client.get(f"/transcripts/{tid}/audio").status_code == 404


def test_audio_route_plays_the_recordings_denoised_listening_copy(client, tmp_path, monkeypatch):
    out, md = _playback_setup(tmp_path, monkeypatch)
    rec = _recording_for(tmp_path, md)
    listen = tmp_path / "recordings" / rec.id / "listen.flac"
    listen.write_bytes(b"fLaC-denoised")
    resp = client.get(f"/transcripts/{_tid(md)}/audio")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "audio/flac"
    assert resp.content == b"fLaC-denoised"


def test_audio_route_without_a_listening_copy_plays_the_original_and_starts_one(
        client, tmp_path, monkeypatch):
    out, md = _playback_setup(tmp_path, monkeypatch)
    rec = _recording_for(tmp_path, md)
    started = []
    monkeypatch.setattr("wisper_transcribe.recording_manager.start_listen_copy",
                        lambda rid, data_dir=None: started.append(rid))
    resp = client.get(f"/transcripts/{_tid(md)}/audio")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "audio/wav"   # the combined track
    assert started == [rec.id]


def test_audio_route_ignores_the_listening_copy_when_denoise_is_off(client, tmp_path, monkeypatch):
    from wisper_transcribe import config

    out, md = _playback_setup(tmp_path, monkeypatch)
    rec = _recording_for(tmp_path, md)
    (tmp_path / "recordings" / rec.id / "listen.flac").write_bytes(b"fLaC-denoised")
    started = []
    monkeypatch.setattr("wisper_transcribe.recording_manager.start_listen_copy",
                        lambda rid, data_dir=None: started.append(rid))
    monkeypatch.setattr(config, "load_config",
                        lambda: {**config.DEFAULTS, "denoise_playback": False})
    resp = client.get(f"/transcripts/{_tid(md)}/audio")
    assert resp.headers["content-type"] == "audio/wav"
    assert started == []


def test_upload_transcript_never_plays_a_listening_copy(client, tmp_path, monkeypatch):
    out, md = _playback_setup(tmp_path, monkeypatch)
    from wisper_transcribe import transcript_store as ts
    (out / "s1.flac").write_bytes(b"fLaC-upload")
    ts.set_audio(md, out / "s1.flac")
    started = []
    monkeypatch.setattr("wisper_transcribe.recording_manager.start_listen_copy",
                        lambda rid, data_dir=None: started.append(rid))
    assert client.get(f"/transcripts/{_tid(md)}/audio").content == b"fLaC-upload"
    assert started == []


def test_detail_page_player_only_with_audio(client, tmp_path, monkeypatch):
    out, md = _playback_setup(tmp_path, monkeypatch)
    tid = _tid(md)
    assert 'id="transcript-audio"' not in client.get(f"/transcripts/{tid}").text
    _recording_for(tmp_path, md)
    page = client.get(f"/transcripts/{tid}").text
    assert 'id="transcript-audio"' in page
    assert f'src="/transcripts/{tid}/audio"' in page
    assert 'id="follow-toggle"' in page


def test_detail_page_has_no_follow_toggle_without_timestamps(client, tmp_path, monkeypatch):
    out, md = _playback_setup(tmp_path, monkeypatch, body="**Ann**: plain text\n")
    _recording_for(tmp_path, md)
    tid = _tid(md)
    page = client.get(f"/transcripts/{tid}").text
    assert 'id="transcript-audio"' in page
    assert 'id="follow-toggle"' not in page


def test_data_start_survives_sanitizing(client, tmp_path, monkeypatch):
    out, md = _playback_setup(tmp_path, monkeypatch)
    tid = _tid(md)
    page = client.get(f"/transcripts/{tid}").text
    assert 'id="b-0" class="block-anchor" data-start="5"' in page
    assert 'id="b-1" class="block-anchor" data-start="3723"' in page


def test_marker_buttons_render_with_times(client, tmp_path, monkeypatch):
    out, md = _playback_setup(tmp_path, monkeypatch)
    tid = _tid(md)
    rec = _recording_for(tmp_path, md)
    from wisper_transcribe import db
    from wisper_transcribe.recording_manager import _ts, load_recording
    from datetime import timedelta
    started = load_recording(rec.id, tmp_path).started_at
    with db.transaction(tmp_path) as conn:
        for secs in (65, 3725):
            conn.execute("INSERT INTO recording_markers (recording_id, marked_at) VALUES (?, ?)",
                         (rec.id, _ts(started + timedelta(seconds=secs))))
    page = client.get(f"/transcripts/{tid}").text
    assert page.count("data-seek=") == 2
    assert 'data-seek="65"' in page and ">0:01:05<" in page
    assert 'data-seek="3725"' in page and ">1:02:05<" in page


def test_no_marker_list_without_markers(client, tmp_path, monkeypatch):
    out, md = _playback_setup(tmp_path, monkeypatch)
    tid = _tid(md)
    _recording_for(tmp_path, md)
    assert "data-seek=" not in client.get(f"/transcripts/{tid}").text


# ---------------------------------------------------------------------------
# Re-transcribe
# ---------------------------------------------------------------------------

def _flac_transcript(tmp_path, monkeypatch, stem="s1"):
    out, md = _playback_setup(tmp_path, monkeypatch)
    from wisper_transcribe import transcript_store as ts
    (out / f"{stem}.flac").write_bytes(b"fLaC" + b"\x00" * 200)
    ts.set_audio(md, out / f"{stem}.flac")
    return out, md


def _submit_spy(client):
    job = MagicMock(id="11111111-1111-4111-8111-111111111111")
    return patch.object(client.app.state.job_queue, "submit", return_value=job)


def test_retranscribe_upload_submits_the_flac_in_place(client, tmp_path, monkeypatch):
    out, md = _flac_transcript(tmp_path, monkeypatch)
    _reg(md, "---\ntitle: Session One\nsource_file: Session 1.mp4\n---\n\nbody\n")
    tid = _tid(md)
    from wisper_transcribe import campaign_manager as cm
    from wisper_transcribe import job_history
    from ._seed import move_to_campaign
    cm.create_campaign("A", tmp_path)
    cm.create_campaign("B", tmp_path)
    move_to_campaign("s1", "b", tmp_path)
    job_history.record(_history_job(md))
    with _submit_spy(client) as submit:
        resp = client.post(f"/transcripts/{tid}/retranscribe", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/transcribe/jobs/11111111-1111-4111-8111-111111111111"
    args, kw = submit.call_args
    assert args == (str(out / "s1.flac"),)
    assert kw["original_stem"] == "s1" and kw["overwrite"] is True
    assert kw["output_dir"] == str(out)
    assert kw["title"] == "Session One" and kw["source_name"] == "Session 1.mp4"
    assert kw["campaign"] == "b"
    assert kw["language"] == "en" and kw["num_speakers"] == 3
    assert "model_size" not in kw


def test_retranscribe_without_campaign_or_history_passes_neither(client, tmp_path, monkeypatch):
    out, md = _flac_transcript(tmp_path, monkeypatch)
    tid = _tid(md)
    with _submit_spy(client) as submit:
        client.post(f"/transcripts/{tid}/retranscribe", follow_redirects=False)
    kw = submit.call_args.kwargs
    assert "campaign" not in kw and "language" not in kw
    assert kw["source_name"] == "s1.flac"


def test_retranscribe_recording_uses_the_hand_off(client, tmp_path, monkeypatch):
    out, md = _playback_setup(tmp_path, monkeypatch)
    tid = _tid(md)
    _recording_for(tmp_path, md)
    job = MagicMock(id="11111111-1111-4111-8111-111111111111")
    with patch("wisper_transcribe.web.routes.record._submit_recording_transcription",
               return_value=(job, None)) as hand_off, _submit_spy(client) as submit:
        resp = client.post(f"/transcripts/{tid}/retranscribe", follow_redirects=False)
    assert resp.headers["location"] == "/transcribe/jobs/11111111-1111-4111-8111-111111111111"
    hand_off.assert_called_once()
    submit.assert_not_called()


def test_retranscribe_recording_error_redirects_to_the_page(client, tmp_path, monkeypatch):
    out, md = _playback_setup(tmp_path, monkeypatch)
    tid = _tid(md)
    _recording_for(tmp_path, md)
    with patch("wisper_transcribe.web.routes.record._submit_recording_transcription",
               return_value=(None, "not_ready")):
        resp = client.post(f"/transcripts/{tid}/retranscribe", follow_redirects=False)
    assert resp.headers["location"] == f"/transcripts/{tid}?error=not_ready"
    assert "isn&#39;t ready" in client.get(f"/transcripts/{tid}?error=not_ready").text


def test_retranscribe_without_audio_redirects_and_submits_nothing(client, tmp_path, monkeypatch):
    out, md = _playback_setup(tmp_path, monkeypatch)
    tid = _tid(md)
    with _submit_spy(client) as submit:
        resp = client.post(f"/transcripts/{tid}/retranscribe", follow_redirects=False)
    assert resp.headers["location"] == f"/transcripts/{tid}?error=no_audio"
    submit.assert_not_called()
    assert "no saved audio to re-transcribe" in client.get(f"/transcripts/{tid}?error=no_audio").text


def test_retranscribe_unknown_transcript_redirects(client, tmp_path, monkeypatch):
    _playback_setup(tmp_path, monkeypatch)
    resp = client.post("/transcripts/999999/retranscribe", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/transcripts?error=not_found"


def test_retranscribe_button_only_with_audio_and_confirm_survives_tojson(client, tmp_path, monkeypatch):
    out, md = _playback_setup(tmp_path, monkeypatch)
    tid = _tid(md)
    assert "/retranscribe" not in client.get(f"/transcripts/{tid}").text
    from wisper_transcribe import transcript_store as ts
    (out / "s1.flac").write_bytes(b"fLaC" + b"\x00" * 200)
    ts.set_audio(md, out / "s1.flac")
    page = client.get(f"/transcripts/{tid}").text
    assert f'action="/transcripts/{tid}/retranscribe"' in page
    assert "aren\\u0027t reused" in page
    assert "onsubmit='return confirm(\"Re-transcribe" in page


def test_transcripts_list_links_by_id_and_orders_newest_first(client, tmp_path, monkeypatch):
    """The Transcripts page links and bulk select carry ids, and the list is
    ordered by the files' modified times (newest first)."""
    from wisper_transcribe import transcript_store

    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setenv("WISPER_OUTPUT_DIR", str(out))
    import os

    older = out / "older.md"
    older.write_text("---\ntitle: Older\n---\n\nx\n", encoding="utf-8")
    older_id = transcript_store.register(older, origin="reconcile")
    newer = out / "newer.md"
    newer.write_text("---\ntitle: Newer\n---\n\nx\n", encoding="utf-8")
    newer_id = transcript_store.register(newer, origin="reconcile")
    os.utime(older, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    os.utime(newer, ns=(1_700_000_100_000_000_000, 1_700_000_100_000_000_000))

    page = client.get("/transcripts").text
    assert f'href="/transcripts/{older_id}"' in page
    assert f'href="/transcripts/{newer_id}"' in page
    # Newest first.
    assert page.index(f'href="/transcripts/{newer_id}"') < page.index(f'href="/transcripts/{older_id}"')
    assert f'class="transcript-select" value="{older_id}"' in page


def test_job_stream_done_event_carries_transcript_id(client, tmp_path, monkeypatch):
    """A completed transcription's SSE `done` event carries the transcript id,
    and the rendered script links by id (no stem)."""
    from datetime import datetime

    from wisper_transcribe import transcript_store
    from wisper_transcribe.web.jobs import Job, COMPLETED

    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setenv("WISPER_OUTPUT_DIR", str(out))
    md = out / "s1.md"
    md.write_text("# x\n", encoding="utf-8")
    tid = transcript_store.register(md, origin="reconcile")

    job = Job(id="done-id-job", status=COMPLETED, created_at=datetime.now(),
              input_path=str(tmp_path / "a.mp3"), kwargs={}, job_type="transcription",
              output_path=str(md), finished_at=datetime.now())
    client.app.state.job_queue._jobs[job.id] = job

    with client.stream("GET", f"/transcribe/jobs/{job.id}/stream") as resp:
        body = "".join(resp.iter_text())
    assert f'"transcript_id": {tid}' in body
    # The rendered script links by id, not a stem.
    assert "${enc}" not in client.get(f"/transcribe/jobs/{job.id}").text


def test_job_stream_done_transcript_id_null_without_a_row(client, tmp_path, monkeypatch):
    """A completed job whose output isn't a registered transcript carries a null
    transcript_id, so the page shows no transcript buttons."""
    from datetime import datetime

    from wisper_transcribe.web.jobs import Job, COMPLETED

    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setenv("WISPER_OUTPUT_DIR", str(out))
    job = Job(id="done-null-job", status=COMPLETED, created_at=datetime.now(),
              input_path=str(tmp_path / "a.mp3"), kwargs={}, job_type="transcription",
              output_path=str(out / "unregistered.md"), finished_at=datetime.now())
    client.app.state.job_queue._jobs[job.id] = job
    with client.stream("GET", f"/transcribe/jobs/{job.id}/stream") as resp:
        body = "".join(resp.iter_text())
    assert '"transcript_id": null' in body


def test_job_stream_done_carries_transcript_id_for_a_summarize_job(client, tmp_path, monkeypatch):
    """A summarize job's `done` event carries its transcript id too."""
    from datetime import datetime

    from wisper_transcribe import transcript_store
    from wisper_transcribe.web.jobs import Job, COMPLETED, JOB_SUMMARIZE

    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setenv("WISPER_OUTPUT_DIR", str(out))
    md = out / "s1.md"
    md.write_text("# x\n", encoding="utf-8")
    tid = transcript_store.register(md, origin="reconcile")
    job = Job(id="done-summarize-job", status=COMPLETED, created_at=datetime.now(),
              input_path=str(md), kwargs={}, job_type=JOB_SUMMARIZE,
              llm_transcript_path=str(md), output_path=str(md), finished_at=datetime.now())
    client.app.state.job_queue._jobs[job.id] = job
    with client.stream("GET", f"/transcribe/jobs/{job.id}/stream") as resp:
        body = "".join(resp.iter_text())
    assert f'"transcript_id": {tid}' in body


def test_bulk_delete_with_a_valid_and_a_bogus_id_deletes_only_the_valid(client, tmp_path, monkeypatch):
    """A malformed id in the bulk form is dropped; the valid one is deleted."""
    from wisper_transcribe import transcript_store

    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setenv("WISPER_OUTPUT_DIR", str(out))
    keep = out / "keep.md"
    keep.write_text("# x\n", encoding="utf-8")
    transcript_store.register(keep, origin="reconcile")
    drop = out / "drop.md"
    drop.write_text("# x\n", encoding="utf-8")
    drop_id = transcript_store.register(drop, origin="reconcile")

    resp = client.post("/transcripts/bulk-delete",
                       data={"transcript_id": [str(drop_id), "not-an-id", "999999"]},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert not drop.exists()
    assert keep.exists()


def _history_job(md):
    import types
    from datetime import datetime
    now = datetime.now()
    return types.SimpleNamespace(
        id="22222222-2222-4222-8222-222222222222", job_type="transcription",
        status="completed", created_at=now, started_at=now, finished_at=now, error=None,
        log_lines=[], recording_id=None, output_path=str(md), post_refine=False,
        post_summarize=False,
        kwargs={"language": "en", "num_speakers": 3, "model_size": "tiny"})


# ---------------------------------------------------------------------------
# Campaign folders in Needs attention
# ---------------------------------------------------------------------------

def test_campaign_page_shows_a_folder_session_as_present_and_summarized(client):
    """A session whose .md and summary are in the campaign's folder."""
    from wisper_transcribe import campaign_folders, db
    from wisper_transcribe.campaign_manager import create_campaign
    from wisper_transcribe.config import get_output_root

    out = get_output_root()
    c = create_campaign("Game")
    campaign_folders.ensure_folder(c.id)
    (out / "Game" / "S.md").write_text("# S\n", encoding="utf-8")
    (out / "Game" / "S.summary.md").write_text("x", encoding="utf-8")
    with db.transaction() as conn:
        tid = conn.execute(
            "INSERT INTO transcripts (stem, campaign_id, position, created_at) "
            "VALUES ('S', ?, 0, ?) RETURNING id", (c.id, db.now_utc())).fetchone()[0]

    html = client.get(f"/campaigns/{c.slug}").text

    assert f'href="/transcripts/{tid}"' in html
    assert "MISSING" not in html


def test_use_this_folder_claims_and_the_next_reconcile_registers_its_files(client):
    from wisper_transcribe import campaign_folders, transcript_locations
    from wisper_transcribe.campaign_manager import create_campaign
    from wisper_transcribe.config import get_output_root

    out = get_output_root()
    cid = _seed.seed_campaign("Game", "game")  # unclaimed, no folder
    (out / "Game").mkdir()
    (out / "Game" / "notes.md").write_text("# mine\n", encoding="utf-8")

    assert 'data-testid="folder-taken"' in client.get("/transcripts").text
    resp = client.post("/transcripts/needs-attention/claim-folder",
                       data={"campaign_id": str(cid)}, follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/transcripts"
    assert campaign_folders.is_claimed(cid)

    client.get("/transcripts")   # a page load reconciles and registers notes.md
    assert transcript_locations.find_by_stem("notes", campaign_id=cid)


def test_use_this_folder_refuses_a_non_integer_id_and_an_unclaimed_state(client):
    assert client.post("/transcripts/needs-attention/claim-folder",
                       data={"campaign_id": "not-a-number"}).status_code == 400
    resp = client.post("/transcripts/needs-attention/claim-folder",
                       data={"campaign_id": "999"}, follow_redirects=False)
    assert resp.headers["location"] == "/transcripts?error=not_found"


def test_recreate_folder_makes_a_missing_folder(client):
    from wisper_transcribe import campaign_folders
    from wisper_transcribe.campaign_manager import create_campaign
    from wisper_transcribe.config import get_output_root

    c = create_campaign("Game")
    campaign_folders.ensure_folder(c.id)
    (get_output_root() / "Game").rmdir()

    assert 'data-testid="missing-folder"' in client.get("/transcripts").text
    resp = client.post("/transcripts/needs-attention/recreate-folder",
                       data={"campaign_id": str(c.id)}, follow_redirects=False)
    assert resp.status_code == 303 and (get_output_root() / "Game").is_dir()
    assert client.post("/transcripts/needs-attention/recreate-folder",
                       data={"campaign_id": "x"}).status_code == 400


def test_the_page_lists_a_misplaced_session(client):
    from wisper_transcribe.campaign_manager import create_campaign
    from wisper_transcribe import campaign_folders

    c = create_campaign("Game")
    campaign_folders.ensure_folder(c.id)
    _seed.seed_transcript("Stray", campaign=c.slug, write_md=True)  # .md in the root

    page = client.get("/transcripts").text

    assert 'data-testid="misplaced-transcript"' in page and "Stray" in page


def test_delete_file_route_deletes_a_campaign_folder_orphan(client):
    from wisper_transcribe import campaign_folders
    from wisper_transcribe.campaign_manager import create_campaign
    from wisper_transcribe.config import get_output_root

    c = create_campaign("Game")
    campaign_folders.ensure_folder(c.id)
    orphan = get_output_root() / "Game" / "ghost.summary.md"
    orphan.write_text("x", encoding="utf-8")
    assert "Game/ghost.summary.md" in client.get("/transcripts").text

    resp = client.post("/transcripts/needs-attention/delete-file",
                       data={"name": "Game/ghost.summary.md"}, follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/transcripts"
    assert not orphan.exists()


@pytest.mark.parametrize("name", ["Other/x.summary.md", "A/../x", "A/B/x", "A\\..\\x", "A:x",
                                 "../x.summary.md"])
def test_delete_file_route_refuses_a_bad_path(client, name):
    resp = client.post("/transcripts/needs-attention/delete-file", data={"name": name},
                       follow_redirects=False)
    assert resp.status_code == 400
    assert name not in resp.text


def test_live_ticker_and_job_errors_render_as_text():
    """Speaker names (user-entered profiles), transcript text, and job errors
    (some carry provider messages) must never be inserted as markup."""
    import re

    from wisper_transcribe.web.app import _STATIC_DIR

    app_js = (_STATIC_DIR / "app.js").read_text(encoding="utf-8")
    start = app_js.index("// ── Record: live transcript ticker ──")
    end = app_js.index("// ── Inline audio excerpt player ──")
    assert ".innerHTML" not in app_js[start:end]

    job_detail = (_STATIC_DIR.parent / "web" / "templates" / "job_detail.html").read_text(encoding="utf-8")
    assert not re.search(r"\$\{[^}]*evt\.error", job_detail)



def _pending_refine(md_path):
    """A pending refine job on ``md_path`` in job history."""
    import types
    import uuid
    from datetime import datetime

    from wisper_transcribe import job_history

    job_history.record(types.SimpleNamespace(
        id=str(uuid.uuid4()), job_type="refine", status="pending", created_at=datetime.now(),
        started_at=None, finished_at=None, error=None, kwargs={}, log_lines=[],
        recording_id=None, output_path=None, llm_transcript_path=str(md_path),
    ))


def test_delete_waits_for_a_job_on_the_transcript(client, tmp_path, monkeypatch):
    """Deleting under a pending refine (or summarize, or retranscribe) would
    fail that job or leave an orphan .md: single and bulk delete refuse."""
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WISPER_OUTPUT_DIR", str(tmp_path / "out"))
    (tmp_path / "out").mkdir()
    from tests._seed import seed_transcript

    busy = seed_transcript("Busy", write_md=True)
    free = seed_transcript("Free", write_md=True)
    _pending_refine(tmp_path / "out" / "Busy.md")

    resp = client.post(f"/transcripts/{busy}/delete", follow_redirects=False)
    assert resp.headers["location"] == f"/transcripts/{busy}?error=busy"
    assert (tmp_path / "out" / "Busy.md").exists()

    resp = client.post("/transcripts/bulk-delete",
                       data={"transcript_id": [str(busy), str(free)]}, follow_redirects=False)
    assert resp.headers["location"] == "/transcripts?error=delete_busy&busy=1"
    assert (tmp_path / "out" / "Busy.md").exists()
    assert not (tmp_path / "out" / "Free.md").exists()
    assert "1 session(s) weren't deleted" in client.get(resp.headers["location"]).text



@pytest.mark.parametrize("url, field, data", [
    ("/transcribe", "file", {}),
    ("/speakers/enroll", "audio", {"name": "Alice"}),
])
def test_a_failed_upload_write_leaves_no_temp_file(app, tmp_path, monkeypatch, url, field, data):
    """A write that fails mid-upload (a full disk) deletes the partial temp
    file instead of leaving it until the next restart."""
    import tempfile as _tempfile

    from fastapi.testclient import TestClient

    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(_tempfile, "tempdir", str(tmp_path))
    real = _tempfile.NamedTemporaryFile

    def failing(*a, **kw):
        f = real(*a, **kw)

        def write(_chunk):
            raise OSError(28, "No space left on device")

        f.write = write
        return f

    monkeypatch.setattr(_tempfile, "NamedTemporaryFile", failing)
    (tmp_path / "output").mkdir(exist_ok=True)
    with TestClient(app, raise_server_exceptions=False) as c:
        resp = c.post(url, files={field: ("s.mp3", b"x" * 100, "audio/mpeg")}, data=data,
                      follow_redirects=False)
        assert resp.headers["location"] == (
            "/speakers/enroll" if "enroll" in url else "/transcribe") + "?error=upload_failed"
        assert "disk may be full" in c.get(resp.headers["location"]).text
    assert list(tmp_path.glob("wisper_*")) == []


# ---------------------------------------------------------------------------
# Campaign page: a member's Discord user ID
# ---------------------------------------------------------------------------

def _discord_id_fields(html):
    """Member-row Discord ID forms as ``{action: shown value}``."""
    import re
    return {action: value for action, value in re.findall(
        r'<form method="post" action="([^"]+/discord-id)".*?name="discord_user_id" value="([^"]*)"',
        html, re.S)}


def test_campaign_page_edits_moves_and_clears_a_members_discord_id(client):
    from wisper_transcribe.campaign_manager import add_member
    from tests import _seed

    _seed.seed_campaign("Iron Gods", slug="iron-gods")
    for key, name in (("alice", "Alice"), ("bob", "Bob")):
        _seed.seed_profile(key, name)
        add_member("iron-gods", key)

    def shown():
        return list(_discord_id_fields(client.get("/campaigns/iron-gods").text).values())

    alice, bob = sorted(_discord_id_fields(client.get("/campaigns/iron-gods").text))
    assert shown() == ["", ""]
    client.post(alice, data={"discord_user_id": " 1234 "})
    assert shown() == ["1234", ""]
    client.post(bob, data={"discord_user_id": "1234"})  # one member per ID
    assert shown() == ["", "1234"]
    refused = client.post(bob, data={"discord_user_id": "@bob"}, follow_redirects=False)
    assert refused.headers["location"].endswith("error=invalid_discord_id")
    assert shown() == ["", "1234"]
    client.post(bob, data={"discord_user_id": ""})
    assert shown() == ["", ""]


# ---------------------------------------------------------------------------
# Older profile keys, odd notes, long sessions, moved sessions
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key", ["d'artagnan", "dr._smith", "zed?", "ann/dm", 'q"x'])
def test_profiles_with_older_keys_can_be_managed(client, key):
    from html import unescape

    from tests._seed import seed_profile
    from wisper_transcribe import campaign_manager as cm
    from wisper_transcribe.speaker_manager import load_profiles

    seed_profile(key, key.title())
    cm.create_campaign("Camp")
    cm.add_member("camp", key)

    page = unescape(client.get("/campaigns/camp").text)
    actions = re.findall(r'action="(/campaigns/camp/members/[^"]+)"', page)
    character, remove = (next(a for a in actions if a.endswith(end))
                         for end in ("/character", "/remove"))
    client.post(character, data={"character": "Hero"})
    assert cm.load_campaigns()["camp"].members[key].character == "Hero"
    client.post(remove)
    assert key not in cm.load_campaigns()["camp"].members

    rename, delete = re.findall(r'action="(/speakers/[^"]+)"', client.get("/speakers").text)
    client.post(rename, data={"new_name": "Fred"})
    assert list(load_profiles()) == ["fred"]
    seed_profile(key, key.title())
    client.post(delete)
    assert list(load_profiles()) == ["fred"]


def test_speaker_names_never_become_page_script(client):
    from tests._seed import seed_profile

    seed_profile("x", "x'); alert(1); ('")
    page = client.get("/speakers").text
    handlers = re.findall(r'on(?:click|submit)="([^"]*)"', page)
    assert handlers and not any("alert" in h for h in handlers)


def test_a_note_with_plain_text_front_matter_doesnt_break_the_list(client):
    from tests._seed import seed_transcript
    from wisper_transcribe import transcript_locations

    tid = seed_transcript("Odd", write_md=True)
    transcript_locations.locate(tid).md.write_text("---\njust a line\n---\n\nBody\n", encoding="utf-8")
    assert client.get("/transcripts").status_code == 200
    assert client.get(f"/transcripts/{tid}").status_code == 200


def test_editing_speakers_works_past_a_thousand_lines(client):
    from tests._seed import seed_transcript
    from wisper_transcribe import transcript_locations

    tid = seed_transcript("Long", write_md=True)
    md = transcript_locations.locate(tid).md
    md.write_text("---\ntitle: Long\n---\n\n" + "\n\n".join(
        f"**Alice** *(00:01)*: line {i}" for i in range(1200)) + "\n", encoding="utf-8")
    form = {f"speaker_{i}": "Alice" for i in range(1200)} | {"speaker_1100": "Guest"}
    assert client.post(f"/transcripts/{tid}/edit", data=form, follow_redirects=False).status_code == 303
    assert md.read_text(encoding="utf-8").count("**Guest**") == 1


def test_naming_speakers_from_a_job_follows_a_moved_session(app, client):
    from datetime import datetime

    from tests._seed import seed_job, seed_transcript
    from wisper_transcribe import transcript_locations, transcript_moves
    from wisper_transcribe.models import DiarizationSegment
    from wisper_transcribe.web.jobs.model import COMPLETED, Job

    tid = seed_transcript("Old", write_md=True)
    old = transcript_locations.locate(tid).md
    old.write_text("---\ntitle: x\n---\n\n**SPEAKER_00** *(00:00)*: hi\n", encoding="utf-8")
    job = Job(id="11111111-1111-4111-8111-111111111111", status=COMPLETED,
              created_at=datetime.now(), input_path="", kwargs={})
    job.output_path, job.transcript_id = str(old), tid
    job.diarization_segments = [DiarizationSegment(0, 4, "SPEAKER_00")]
    app.state.job_queue._jobs[job.id] = job
    assert transcript_moves.rename_transcript(tid, "New").status == "moved"
    seed_transcript("Old", write_md=True)  # another session takes the old name
    other = old.read_text(encoding="utf-8")

    resp = client.post(f"/transcribe/jobs/{job.id}/enroll", data={"speaker_SPEAKER_00": "Alice"},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert "**Alice**" in transcript_locations.locate(tid).md.read_text(encoding="utf-8")
    assert old.read_text(encoding="utf-8") == other


def test_a_saved_token_can_be_replaced(client):
    from wisper_transcribe.config import load_config, save_config

    save_config({**load_config(), "hf_token": "old-hf", "discord_bot_token": "old-bot"})
    for section, field in (("transcription", "hf_token"), ("discord", "discord_bot_token")):
        page = client.get(f"/config?section={section}").text
        assert f'type="password" name="{field}"' in page and "old-" not in page
        client.post("/config", data={field: "new"})
        assert load_config()[field] == "new"
        client.post("/config", data={field: ""})
        assert load_config()[field] == "new"


def test_refine_is_offered_before_a_summary_exists(client):
    from tests._seed import seed_transcript

    tid = seed_transcript("Plain", write_md=True)
    page = client.get(f"/transcripts/{tid}").text
    assert f'action="/transcripts/{tid}/refine"' in page
    assert f'action="/transcripts/{tid}/summarize"' in page


def test_a_full_disk_while_the_form_is_read_returns_to_the_form(client, monkeypatch):
    from starlette.requests import Request as StarletteRequest

    async def full(self, **_kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(StarletteRequest, "_get_form", full)
    for url in ("/transcribe", "/speakers/enroll"):
        resp = client.post(url, files={"file": ("a.mp3", b"x")}, follow_redirects=False)
        assert resp.headers.get("location") == f"{url}?error=upload_failed"


def test_the_record_page_lists_the_running_sessions_segments(app, client, monkeypatch, tmp_path):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from tests._seed import seed_recording
    from wisper_transcribe.models import SegmentRecord
    from wisper_transcribe.config import get_data_dir
    from wisper_transcribe.recording_manager import append_segment

    rec = seed_recording(status="recording", with_audio=False)
    for i in range(7):
        append_segment(rec.id, SegmentRecord(i, "mixed", datetime.now(timezone.utc), 60.0,
                       get_data_dir() / "recordings" / rec.id / f"{i}.wav", True))
    monkeypatch.setattr("wisper_transcribe.web.routes.record._current_active_recording", lambda _r: rec)
    page = client.get("/record").text
    assert "No segments yet" not in page
    assert re.findall(r"#(00\d)<", page) == ["006", "005", "004", "003", "002"]


@pytest.mark.parametrize("provider", ["anthropic", "openai", "google"])
def test_listing_cloud_models_doesnt_hold_up_other_pages(client, monkeypatch, provider):
    """The provider is called off the event loop's thread."""
    import asyncio
    import types

    on_loop = []

    def listing():
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return [] if provider == "google" else types.SimpleNamespace(data=[])

    sdk = MagicMock()
    for name in ("Anthropic", "OpenAI", "Client"):
        getattr(sdk, name).return_value.models.list.side_effect = listing
    if provider == "google":
        monkeypatch.setitem(sys.modules, "google", types.SimpleNamespace(genai=sdk))
    else:
        monkeypatch.setitem(sys.modules, provider, sdk)
    resp = client.post(f"/config/{provider}-models", data={"api_key": "k"})
    assert resp.json()["running"] is True and on_loop == [False]
