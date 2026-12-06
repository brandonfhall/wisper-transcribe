"""Campaigns with a folder outside the output root (``campaigns.root_path``).

The campaign's folder is ``<root_path>/<subfolder>``; wisper never writes to
the root itself, keeps the transcripts' audio in the data dir
(``transcript-audio/<id>.flac``), names documents after ``campaigns.folder``,
and treats an absent root as unavailable, never missing.
"""
from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from . import _seed
from wisper_transcribe import campaign_folders as cf
from wisper_transcribe import db, file_registry, journal
from wisper_transcribe import transcript_store as ts
from wisper_transcribe.config import get_output_root


@pytest.fixture
def out() -> Path:
    return get_output_root()


@pytest.fixture
def vault(tmp_path) -> Path:
    path = tmp_path / "Vault" / "Draw Steel" / "The Game"
    path.mkdir(parents=True)
    (path / "My notes.md").write_text("hand-written\n", encoding="utf-8")
    return path


def _campaign(vault: Path, name: str = "The Game", **kw) -> int:
    return _seed.seed_campaign(name, root_path=vault, **kw)


def _write_session(directory: Path, stem: str) -> Path:
    md = directory / f"{stem}.md"
    md.write_text(f"# {stem}\n", encoding="utf-8")
    return md


def _files_rows(tid: int) -> list[tuple[str, str, str]]:
    with db.connection() as conn:
        return [tuple(r) for r in conn.execute(
            "SELECT kind, root, rel_path FROM files WHERE transcript_id = ? ORDER BY id", (tid,))]


# ---------------------------------------------------------------------------
# The folder
# ---------------------------------------------------------------------------

def test_ensure_folder_makes_only_the_subfolder(vault, out):
    cid = _campaign(vault)
    path = cf.ensure_folder(cid)
    assert path == vault / "Transcripts"
    assert path.is_dir()
    assert cf.is_claimed(cid)
    assert not (out / "The Game").exists()
    # The user's notes beside it are untouched and never scanned.
    assert (vault / "My notes.md").read_text(encoding="utf-8") == "hand-written\n"


def test_ensure_folder_never_creates_an_absent_root(tmp_path):
    root = tmp_path / "unplugged"
    cid = _seed.seed_campaign("Offline", root_path=root)
    with pytest.raises(cf.RootUnavailableError):
        cf.ensure_folder(cid)
    assert not root.exists()
    assert not cf.is_claimed(cid)


def test_a_custom_subfolder(vault):
    cid = _campaign(vault, subfolder="Session logs")
    assert cf.ensure_folder(cid) == vault / "Session logs"
    assert cf.campaign_dir(cid) == vault / "Session logs"


def test_campaign_dir_without_a_root_is_under_the_output_root(out):
    cid = _seed.seed_campaign("Plain")
    assert cf.campaign_dir(cid) == out / "Plain"


def test_transcript_dirs_lists_the_external_folder_and_skips_an_offline_one(vault, tmp_path):
    cid = _campaign(vault, claimed=True)
    offline_root = tmp_path / "gone"
    offline_root.mkdir()
    off = _seed.seed_campaign("Offline", root_path=offline_root, claimed=True)
    shutil.rmtree(offline_root)
    dirs = dict((c, p) for p, c in ts.transcript_dirs())
    assert dirs[cid] == vault / "Transcripts"
    assert off not in dirs


def test_a_root_move_in_progress_is_not_scanned(vault):
    cid = _campaign(vault, claimed=True)
    with db.transaction() as conn:
        conn.execute("UPDATE campaigns SET root_move_pending = 1 WHERE id = ?", (cid,))
    assert cid not in {c for _p, c in ts.transcript_dirs()}
    with pytest.raises(cf.FolderPendingError):
        cf.ensure_folder(cid)


def test_two_campaigns_cannot_share_a_root_and_subfolder(vault):
    _campaign(vault)
    with pytest.raises(sqlite3.IntegrityError):
        _seed.seed_campaign("Other", root_path=vault)
    # A different subfolder of the same root is fine.
    _seed.seed_campaign("Other", root_path=vault, subfolder="Other")


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

def test_a_session_in_the_external_folder_is_stored_under_the_campaign_root(vault):
    cid = _campaign(vault, claimed=True)
    md = _write_session(vault / "Transcripts", "Session 1")
    tid = ts.register(md, origin="job")
    assert tid is not None
    assert _files_rows(tid) == [("transcript", "campaign", f"{cid}/Session 1.md")]
    loc = ts.locate(tid)
    assert loc.campaign_id == cid
    assert loc.md == md
    assert loc.expected_dir == vault / "Transcripts"
    assert not loc.misplaced
    assert ts.locate_path(md).id == tid


def test_reconcile_finds_a_new_session_in_the_external_folder(vault, out):
    cid = _campaign(vault, claimed=True)
    _write_session(vault / "Transcripts", "Session 2")
    ts.reconcile(out)
    tid = _seed.transcript_id("Session 2")
    assert ts.locate(tid).campaign_id == cid
    # The hand-written note beside the subfolder never becomes a session.
    with pytest.raises(KeyError):
        _seed.transcript_id("My notes")


def test_an_offline_root_leaves_its_sessions_and_files_alone(vault, out):
    cid = _campaign(vault, claimed=True)
    md = _write_session(vault / "Transcripts", "Session 1")
    tid = ts.register(md, origin="job")
    summary = vault / "Transcripts" / "Session 1.summary.md"
    summary.write_text("s", encoding="utf-8")
    _seed.seed_file(summary, "summary", file_registry.Owner("transcript", tid))
    moved = vault.parent / "elsewhere"
    vault.rename(moved)  # the drive is unplugged
    try:
        ts.reconcile(out)
        report = file_registry.sync(out, scan_only=True)
        assert not report.missing
        with db.connection() as conn:
            assert conn.execute("SELECT missing_since FROM transcripts WHERE id = ?",
                                (tid,)).fetchone()[0] is None
        attention = ts.needs_attention(out, report=report)
        assert not attention.missing_folders and not attention.folder_taken
        assert ts.locate(tid).target_blocked
    finally:
        moved.rename(vault)
    assert _files_rows(tid)[0] == ("transcript", "campaign", f"{cid}/Session 1.md")


def test_a_vanished_subfolder_under_a_present_root_is_missing(vault, out):
    cid = _campaign(vault, claimed=True)
    shutil.rmtree(vault / "Transcripts")
    attention = ts.needs_attention(out)
    assert [c for c, _n, _f in attention.missing_folders] == [cid]
    assert cf.recreate_folder(cid) == vault / "Transcripts"
    assert vault.is_dir()


# ---------------------------------------------------------------------------
# Documents are named after campaigns.folder, not the directory
# ---------------------------------------------------------------------------

def test_the_journal_is_named_after_the_campaign(vault):
    _campaign(vault, claimed=True)
    path = journal.journal_path("the-game")
    assert path == vault / "Transcripts" / "The Game Journal.md"


def test_sync_registers_the_journal_in_the_external_folder(vault, out):
    cid = _campaign(vault, claimed=True)
    path = vault / "Transcripts" / "The Game Journal.md"
    path.write_text("---\ntype: campaign-journal\n---\n\nbody\n", encoding="utf-8")
    file_registry.sync(out, scan_only=False)
    row = file_registry.file_for(file_registry.Owner("campaign", cid), "journal")
    assert row is not None and row.root == "campaign" and row.path == path
    # A journal is never mistaken for a session.
    ts.reconcile(out)
    with pytest.raises(KeyError):
        _seed.transcript_id("The Game Journal")


def test_a_session_cannot_take_the_journals_name(vault):
    cid = _campaign(vault, claimed=True)
    name = ts.next_free_stem(vault / "Transcripts", "The Game Journal", cid)
    assert name != "The Game Journal"


# ---------------------------------------------------------------------------
# Audio stays in the data dir
# ---------------------------------------------------------------------------

def test_audio_for_an_external_campaign_goes_in_the_data_dir(vault):
    cid = _campaign(vault, claimed=True)
    md = _write_session(vault / "Transcripts", "Session 1")
    tid = ts.register(md, origin="job")
    target = ts.audio_target(md)
    assert target == db._data_dir(None) / "transcript-audio" / f"{tid}.flac"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"fLaC")
    ts.set_audio(md, target)
    assert ("audio", "data", f"transcript-audio/{tid}.flac") in _files_rows(tid)
    assert ts.audio_path(md) == target
    loc = ts.locate(tid)
    assert not loc.misplaced  # the audio is apart from the .md by design
    assert not any(p.suffix == ".flac" for p in (vault / "Transcripts").iterdir())

    assert ts.delete_transcript(tid) == "deleted"
    assert not target.exists()
    assert not md.exists()


def test_audio_for_a_plain_campaign_stays_beside_the_transcript(out):
    _seed.seed_campaign("Plain", claimed=True)
    md = _write_session(out / "Plain", "Session 1")
    ts.register(md, origin="job")
    assert ts.audio_target(md) == out / "Plain" / "Session 1.flac"


def test_data_dir_audio_must_be_named_for_its_transcript(vault):
    _campaign(vault, claimed=True)
    md = _write_session(vault / "Transcripts", "Session 1")
    ts.register(md, origin="job")
    wrong = db._data_dir(None) / "transcript-audio" / "999.flac"
    wrong.parent.mkdir(parents=True, exist_ok=True)
    wrong.write_bytes(b"fLaC")
    with pytest.raises(sqlite3.IntegrityError):
        ts.set_audio(md, wrong)


# ---------------------------------------------------------------------------
# Rename and delete
# ---------------------------------------------------------------------------

def test_a_rename_keeps_the_directory_and_renames_the_documents(vault):
    cid = _campaign(vault, claimed=True)
    old = vault / "Transcripts" / "The Game Journal.md"
    old.write_text("---\ntype: campaign-journal\n---\n\nbody\n", encoding="utf-8")
    _seed.seed_file(old, "journal", file_registry.Owner("campaign", cid))
    outcome = cf.rename_campaign("the-game", "New Name")
    assert outcome.status == "renamed"
    assert (vault / "Transcripts").is_dir()
    assert not old.exists()
    assert (vault / "Transcripts" / "New Name Journal.md").is_file()
    assert cf.campaign_dir(cid) == vault / "Transcripts"


def test_a_rename_is_refused_while_the_root_is_offline(vault):
    _campaign(vault, claimed=True)
    moved = vault.parent / "elsewhere"
    vault.rename(moved)
    try:
        assert cf.rename_campaign("the-game", "New Name").status == "unavailable"
    finally:
        moved.rename(vault)


def test_a_rename_ignores_a_same_named_folder_in_the_output_root(vault, out):
    _campaign(vault, claimed=True)
    (out / "New Name").mkdir()
    (out / "New Name" / "theirs.txt").write_text("x", encoding="utf-8")
    assert cf.rename_campaign("the-game", "New Name").status == "renamed"


def test_deleting_the_campaign_removes_only_an_empty_subfolder(vault):
    from wisper_transcribe import campaign_manager as cm

    _campaign(vault, claimed=True)
    cm.delete_campaign("the-game")
    assert not (vault / "Transcripts").exists()
    assert (vault / "My notes.md").is_file()
    assert vault.is_dir()


# ---------------------------------------------------------------------------
# The registry
# ---------------------------------------------------------------------------

def test_an_unknown_campaign_row_resolves_to_an_unreachable_path(tmp_path, out):
    r = file_registry.Roots(tmp_path, out, {})
    path = r.path("campaign", "42/Session.md")
    assert not path.exists()
    assert not r.reachable("campaign", "42/Session.md")
    assert r.reachable("output", "Session.md")


def test_a_campaign_row_must_name_its_own_campaign(vault):
    cid = _campaign(vault, claimed=True)
    other = _seed.seed_campaign("Other")
    with db.transaction() as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO files (kind, root, rel_path, campaign_id) "
            "VALUES ('journal', 'campaign', ?, ?)", (f"{cid}/Other Journal.md", other))


def test_a_campaign_whose_folder_holds_anothers_files_cannot_be_deleted(vault):
    cid = _campaign(vault, claimed=True)
    md = _write_session(vault / "Transcripts", "Session 1")
    tid = ts.register(md, origin="job")
    with db.transaction() as conn:
        conn.execute("UPDATE transcripts SET campaign_id = NULL, position = NULL WHERE id = ?",
                     (tid,))
    with db.transaction() as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM campaigns WHERE id = ?", (cid,))


def test_a_file_nested_inside_the_campaign_folder_is_refused(vault):
    _campaign(vault, claimed=True)
    deep = vault / "Transcripts" / "sub"
    deep.mkdir()
    with db.connection() as conn:
        r = file_registry.roots(conn)
    with pytest.raises(ValueError):
        r.place(deep / "x.md", "transcript")


# ---------------------------------------------------------------------------
# The web job never puts audio in the vault
# ---------------------------------------------------------------------------

def _job(wav: Path):
    from datetime import datetime

    from wisper_transcribe.web.jobs import Job

    return Job(id="keep-audio", status="running", created_at=datetime.now(),
               input_path=str(wav), kwargs={})


def _fake_encode(src, dst):
    Path(dst).write_bytes(b"fLaC")


def test_keep_audio_writes_to_the_data_dir_for_a_campaign_root(vault, tmp_path):
    from unittest.mock import patch

    from wisper_transcribe.web import jobs

    _campaign(vault, claimed=True)
    md = _write_session(vault / "Transcripts", "Session 1")
    tid = ts.register(md, origin="job")
    wav = tmp_path / "audio.wav"
    wav.write_bytes(b"RIFF")
    job = _job(wav)
    with patch("wisper_transcribe.audio_utils.encode_flac", side_effect=_fake_encode):
        jobs._keep_audio(job, md)
    assert Path(job.input_path) == db._data_dir(None) / "transcript-audio" / f"{tid}.flac"
    assert Path(job.input_path).is_file()
    assert not list((vault / "Transcripts").glob("*.flac"))


def test_keep_audio_keeps_none_when_the_vault_transcript_has_no_row(vault, tmp_path):
    from unittest.mock import patch

    from wisper_transcribe.web import jobs

    _campaign(vault, claimed=True)
    md = _write_session(vault / "Transcripts", "Unregistered")
    wav = tmp_path / "audio.wav"
    wav.write_bytes(b"RIFF")
    job = _job(wav)
    with patch("wisper_transcribe.audio_utils.encode_flac", side_effect=_fake_encode):
        jobs._keep_audio(job, md)
    assert job.input_path == ""
    assert not list((vault / "Transcripts").glob("*.flac"))
    assert ts.audio_target(md) is None


def test_resubmitting_kept_audio_is_not_treated_as_an_upload(vault):
    from wisper_transcribe.web.jobs import JobQueue

    _campaign(vault, claimed=True)
    md = _write_session(vault / "Transcripts", "Session 1")
    tid = ts.register(md, origin="job")
    audio = db._data_dir(None) / "transcript-audio" / f"{tid}.flac"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b"fLaC")
    job = JobQueue().submit(str(audio), original_stem="Session 1",
                            output_dir=str(vault / "Transcripts"), overwrite=True)
    # Only a wisper_upload_* file is deleted after extraction; the kept copy stays.
    assert not job.is_web_upload and not job.upload_dir
