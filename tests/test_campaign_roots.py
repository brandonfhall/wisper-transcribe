"""Campaigns with a folder outside the output root (``campaigns.root_path``).

The campaign's folder is ``<root_path>/<subfolder>``; wisper never writes to
the root itself, keeps the transcripts' non-Markdown files in the data dir
(``transcript-files/<id>/``), names documents after ``campaigns.folder``,
and treats an absent root as unavailable, never missing.
"""
from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from wisper_transcribe import (
    campaign_folders as cf,
    campaign_paths,
    campaign_rename,
    db,
    file_registry,
    journal,
    transcript_attention,
    transcript_locations,
    transcript_moves,
    transcript_reconcile,
    transcript_sidecar,
    transcript_store as ts,
)
from wisper_transcribe.config import get_output_root

from . import _seed


def _files(tid: int) -> Path:
    """A transcript's data-dir folder (``transcript-files/<id>``)."""
    return db._data_dir(None) / "transcript-files" / str(tid)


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
    with pytest.raises(campaign_paths.RootUnavailableError):
        cf.ensure_folder(cid)
    assert not root.exists()
    assert not cf.is_claimed(cid)


def test_a_custom_subfolder(vault):
    cid = _campaign(vault, subfolder="Session logs")
    assert cf.ensure_folder(cid) == vault / "Session logs"
    assert campaign_paths.campaign_dir(cid) == vault / "Session logs"


def test_campaign_dir_without_a_root_is_under_the_output_root(out):
    cid = _seed.seed_campaign("Plain")
    assert campaign_paths.campaign_dir(cid) == out / "Plain"


def test_transcript_dirs_lists_the_external_folder_and_skips_an_offline_one(vault, tmp_path):
    cid = _campaign(vault, claimed=True)
    offline_root = tmp_path / "gone"
    offline_root.mkdir()
    off = _seed.seed_campaign("Offline", root_path=offline_root, claimed=True)
    shutil.rmtree(offline_root)
    dirs = dict((c, p) for p, c in campaign_paths.transcript_dirs())
    assert dirs[cid] == vault / "Transcripts"
    assert off not in dirs


def test_a_root_move_in_progress_is_not_scanned(vault):
    cid = _campaign(vault, claimed=True)
    with db.transaction() as conn:
        conn.execute("UPDATE campaigns SET root_move_pending = 1 WHERE id = ?", (cid,))
    assert cid not in {c for _p, c in campaign_paths.transcript_dirs()}
    with pytest.raises(campaign_paths.FolderPendingError):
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
    loc = transcript_locations.locate(tid)
    assert loc.campaign_id == cid
    assert loc.md == md
    assert loc.expected_dir == vault / "Transcripts"
    assert not loc.misplaced
    assert transcript_locations.locate_path(md).id == tid


def test_reconcile_finds_a_new_session_in_the_external_folder(vault, out):
    cid = _campaign(vault, claimed=True)
    _write_session(vault / "Transcripts", "Session 2")
    transcript_reconcile.reconcile(out)
    tid = _seed.transcript_id("Session 2")
    assert transcript_locations.locate(tid).campaign_id == cid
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
        transcript_reconcile.reconcile(out)
        report = file_registry.sync(out, scan_only=True)
        assert not report.missing
        with db.connection() as conn:
            assert conn.execute("SELECT missing_since FROM transcripts WHERE id = ?",
                                (tid,)).fetchone()[0] is None
        attention = transcript_attention.needs_attention(out, report=report)
        assert not attention.missing_folders and not attention.folder_taken
        assert transcript_locations.locate(tid).target_blocked
    finally:
        moved.rename(vault)
    assert _files_rows(tid)[0] == ("transcript", "campaign", f"{cid}/Session 1.md")


def test_a_vanished_subfolder_under_a_present_root_is_missing(vault, out):
    cid = _campaign(vault, claimed=True)
    shutil.rmtree(vault / "Transcripts")
    attention = transcript_attention.needs_attention(out)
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
    transcript_reconcile.reconcile(out)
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
    assert target == _files(tid) / "Session 1.flac"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"fLaC")
    ts.set_audio(md, target)
    assert ("audio", "data", f"transcript-files/{tid}/Session 1.flac") in _files_rows(tid)
    assert ts.audio_path(md) == target
    loc = transcript_locations.locate(tid)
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
    wrong = db._data_dir(None) / "transcript-files" / "999" / "Session 1.flac"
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
    outcome = campaign_rename.rename_campaign("the-game", "New Name")
    assert outcome.status == "renamed"
    assert (vault / "Transcripts").is_dir()
    assert not old.exists()
    assert (vault / "Transcripts" / "New Name Journal.md").is_file()
    assert campaign_paths.campaign_dir(cid) == vault / "Transcripts"


def test_a_rename_is_refused_while_the_root_is_offline(vault):
    _campaign(vault, claimed=True)
    moved = vault.parent / "elsewhere"
    vault.rename(moved)
    try:
        assert campaign_rename.rename_campaign("the-game", "New Name").status == "unavailable"
    finally:
        moved.rename(vault)


def test_a_rename_ignores_a_same_named_folder_in_the_output_root(vault, out):
    _campaign(vault, claimed=True)
    (out / "New Name").mkdir()
    (out / "New Name" / "theirs.txt").write_text("x", encoding="utf-8")
    assert campaign_rename.rename_campaign("the-game", "New Name").status == "renamed"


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

    from wisper_transcribe.web.jobs import artifacts

    _campaign(vault, claimed=True)
    md = _write_session(vault / "Transcripts", "Session 1")
    tid = ts.register(md, origin="job")
    wav = tmp_path / "audio.wav"
    wav.write_bytes(b"RIFF")
    job = _job(wav)
    with patch("wisper_transcribe.audio_utils.encode_flac", side_effect=_fake_encode):
        artifacts._keep_audio(job, md)
    assert Path(job.input_path) == _files(tid) / "Session 1.flac"
    assert Path(job.input_path).is_file()
    assert not list((vault / "Transcripts").glob("*.flac"))


def test_keep_audio_keeps_none_when_the_vault_transcript_has_no_row(vault, tmp_path):
    from unittest.mock import patch

    from wisper_transcribe.web.jobs import artifacts

    _campaign(vault, claimed=True)
    md = _write_session(vault / "Transcripts", "Unregistered")
    wav = tmp_path / "audio.wav"
    wav.write_bytes(b"RIFF")
    job = _job(wav)
    with patch("wisper_transcribe.audio_utils.encode_flac", side_effect=_fake_encode):
        artifacts._keep_audio(job, md)
    assert job.input_path == ""
    assert not list((vault / "Transcripts").glob("*.flac"))
    assert ts.audio_target(md) is None


def test_resubmitting_kept_audio_is_not_treated_as_an_upload(vault):
    from wisper_transcribe.web.jobs import JobQueue

    _campaign(vault, claimed=True)
    md = _write_session(vault / "Transcripts", "Session 1")
    tid = ts.register(md, origin="job")
    audio = _files(tid) / "Session 1.flac"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b"fLaC")
    job = JobQueue().submit(str(audio), original_stem="Session 1",
                            output_dir=str(vault / "Transcripts"), overwrite=True)
    # Only a wisper_upload_* file is deleted after extraction; the kept copy stays.
    assert not job.is_web_upload and not job.upload_dir


# ---------------------------------------------------------------------------
# Phase 2: setting a root moves the campaign (copy, verify, delete)
# ---------------------------------------------------------------------------

from wisper_transcribe import campaign_roots as cr  # noqa: E402


def _session(directory: Path, stem: str) -> int:
    """A session with a summary and kept audio, registered the way a job does."""
    md = _write_session(directory, stem)
    tid = ts.register(md, origin="job")
    summary = directory / f"{stem}.summary.md"
    summary.write_text("notes", encoding="utf-8")
    _seed.seed_file(summary, "summary", file_registry.Owner("transcript", tid))
    audio = ts.audio_target(md)
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b"fLaC" + stem.encode())
    ts.set_audio(md, audio)
    return tid


def _journal(directory: Path, cid: int, folder: str = "The Game") -> Path:
    path = directory / f"{folder} Journal.md"
    path.write_text("---\ntype: campaign-journal\n---\n\nbody\n", encoding="utf-8")
    _seed.seed_file(path, "journal", file_registry.Owner("campaign", cid))
    return path


def _audio_dir() -> Path:
    """Every transcript's data-dir folder."""
    return db._data_dir(None) / "transcript-files"


def test_set_root_moves_the_campaign_into_the_vault(vault, out):
    cid = _seed.seed_campaign("The Game", claimed=True)
    tid = _session(out / "The Game", "Session 1")
    _journal(out / "The Game", cid)
    result = cr.set_root("the-game", str(vault))
    assert result.status == "moved", result
    sub = vault / "Transcripts"
    assert sorted(p.name for p in sub.iterdir()) == [
        "Session 1.md", "Session 1.summary.md", "The Game Journal.md"]
    assert (_files(tid) / "Session 1.flac").read_bytes() == b"fLaCSession 1"
    assert not (out / "The Game").exists()  # the vacated default folder is removed
    assert (vault / "My notes.md").read_text(encoding="utf-8") == "hand-written\n"
    rows = _files_rows(tid)
    assert ("transcript", "campaign", f"{cid}/Session 1.md") in rows
    assert ("audio", "data", f"transcript-files/{tid}/Session 1.flac") in rows
    loc = transcript_locations.locate(tid)
    assert loc.md == sub / "Session 1.md" and not loc.misplaced
    assert journal.journal_path("the-game") == sub / "The Game Journal.md"
    transcript_reconcile.reconcile(out)
    assert transcript_locations.locate(tid).campaign_id == cid and not transcript_locations.locate(tid).missing
    assert not file_registry.sync(out, scan_only=True).missing


def test_clear_moves_it_back_and_the_audio_beside_the_transcript(vault, out):
    cid = _campaign(vault, claimed=True)
    tid = _session(vault / "Transcripts", "Session 1")
    _journal(vault / "Transcripts", cid)
    result = cr.set_root("the-game", None)
    assert result.status == "moved", result
    home = out / "The Game"
    assert sorted(p.name for p in home.iterdir()) == [
        "Session 1.flac", "Session 1.md", "Session 1.summary.md", "The Game Journal.md"]
    assert not (vault / "Transcripts").exists()
    assert vault.is_dir() and (vault / "My notes.md").is_file()
    assert not list(_audio_dir().glob("*"))
    assert ("audio", "output", "The Game/Session 1.flac") in _files_rows(tid)
    assert campaign_paths.campaign_dir(cid) == home


def test_a_move_between_two_roots_leaves_the_audio_in_place(vault, tmp_path):
    cid = _campaign(vault, claimed=True)
    tid = _session(vault / "Transcripts", "Session 1")
    other = tmp_path / "Other vault"
    other.mkdir()
    result = cr.set_root("the-game", str(other), "Logs")
    assert result.status == "moved", result
    assert (other / "Logs" / "Session 1.md").is_file()
    assert not (vault / "Transcripts").exists()
    assert (_files(tid) / "Session 1.flac").is_file()
    assert campaign_paths.campaign_dir(cid) == other / "Logs"
    assert transcript_locations.locate(tid).md == other / "Logs" / "Session 1.md"


@pytest.mark.parametrize("where,code", [
    ("missing", "not_found"),
    ("output", "in_output"),
    ("data", "in_data_dir"),
    ("relative", "not_absolute"),
])
def test_set_root_refuses_unusable_folders(where, code, out, tmp_path):
    _seed.seed_campaign("The Game", claimed=True)
    path = {"missing": str(tmp_path / "nope"), "output": str(out / "inside"),
            "data": str(db._data_dir(None) / "x"), "relative": "relative/path"}[where]
    if where in ("output", "data"):
        Path(path).mkdir(parents=True, exist_ok=True)
    assert cr.set_root("the-game", path).status == code


def test_set_root_refuses_a_bad_subfolder_name(vault):
    _seed.seed_campaign("The Game", claimed=True)
    for bad in ("../up", "a/b", ".hidden", "CON", ""):
        assert cr.set_root("the-game", str(vault), bad).status == "invalid_subfolder"


def test_set_root_refuses_a_subfolder_holding_the_users_files(vault):
    _seed.seed_campaign("The Game", claimed=True)
    (vault / "Transcripts").mkdir()
    (vault / "Transcripts" / "mine.md").write_text("x", encoding="utf-8")
    assert cr.set_root("the-game", str(vault)).status == "subfolder_taken"


def test_set_root_refuses_another_campaigns_folder(vault):
    _campaign(vault, name="First", claimed=True)
    _seed.seed_campaign("Second", claimed=True)
    assert cr.set_root("second", str(vault)).status == "overlaps_campaign"
    assert cr.set_root("second", str(vault / "Transcripts")).status == "overlaps_campaign"
    assert cr.set_root("second", str(vault), "Second").status == "moved"


def test_set_root_to_the_same_place_is_unchanged(vault):
    _campaign(vault, claimed=True)
    assert cr.set_root("the-game", str(vault)).status == "unchanged"
    assert cr.set_root("the-game", str(vault), "Transcripts").status == "unchanged"


def test_set_root_is_refused_while_a_job_holds_the_campaign(vault, out):
    cid = _seed.seed_campaign("The Game", claimed=True)
    _seed.seed_job("00000000-0000-4000-8000-000000000001", job_type="campaign_journal", status="running",
                   kwargs={"campaign": "the-game"})
    assert cr.set_root("the-game", str(vault)).status == "busy"
    with db.connection() as conn:
        assert conn.execute("SELECT root_move_pending FROM campaigns WHERE id = ?",
                            (cid,)).fetchone()[0] == 0


def test_a_failed_copy_changes_nothing(vault, out, monkeypatch):
    cid = _seed.seed_campaign("The Game", claimed=True)
    tid = _session(out / "The Game", "Session 1")
    real = file_registry.copy_verified
    calls = []

    def flaky(src, dst):
        calls.append(src)
        if len(calls) == 2:
            raise OSError("disk full")
        real(src, dst)

    monkeypatch.setattr(file_registry, "copy_verified", flaky)
    assert cr.set_root("the-game", str(vault)).status == "failed"
    assert (out / "The Game" / "Session 1.md").is_file()
    assert not list((vault / "Transcripts").glob("*.md"))
    assert transcript_locations.locate(tid).md == out / "The Game" / "Session 1.md"
    with db.connection() as conn:
        row = conn.execute("SELECT root_path, root_move_pending, root_path_pending "
                           "FROM campaigns WHERE id = ?", (cid,)).fetchone()
    assert tuple(row) == (None, 0, None)


def test_a_move_left_pending_by_a_crash_finishes_at_startup(vault, out):
    cid = _seed.seed_campaign("The Game", claimed=True)
    tid = _session(out / "The Game", "Session 1")
    # The crash came after one file was copied, before the commit.
    (vault / "Transcripts").mkdir()
    file_registry.copy_verified(out / "The Game" / "Session 1.md",
                                vault / "Transcripts" / "Session 1.md")
    with db.transaction() as conn:
        conn.execute("UPDATE campaigns SET root_move_pending = 1, root_path_pending = ?, "
                     "subfolder_pending = 'Transcripts' WHERE id = ?", (str(vault), cid))
    assert cid not in {c for _p, c in campaign_paths.transcript_dirs()}
    campaign_rename.finish_pending_renames()
    assert campaign_paths.campaign_dir(cid) == vault / "Transcripts"
    assert transcript_locations.locate(tid).md == vault / "Transcripts" / "Session 1.md"
    assert not (out / "The Game").exists()


def test_a_pending_move_to_a_vanished_root_rolls_back(vault, out, tmp_path):
    cid = _seed.seed_campaign("The Game", claimed=True)
    tid = _session(out / "The Game", "Session 1")
    with db.transaction() as conn:
        conn.execute("UPDATE campaigns SET root_move_pending = 1, root_path_pending = ?, "
                     "subfolder_pending = 'Transcripts' WHERE id = ?",
                     (str(tmp_path / "unplugged"), cid))
    campaign_rename.finish_pending_renames()
    assert campaign_paths.campaign_dir(cid) == out / "The Game"
    assert transcript_locations.locate(tid).md == out / "The Game" / "Session 1.md"
    assert not (tmp_path / "unplugged").exists()


# ---------------------------------------------------------------------------
# Files cross volumes by copying
# ---------------------------------------------------------------------------

def test_move_file_copies_verifies_and_deletes_across_devices(tmp_path, monkeypatch):
    import errno

    from wisper_transcribe import atomic_files

    src = tmp_path / "a.md"
    src.write_text("hello", encoding="utf-8")
    dst = tmp_path / "b" / "a.md"
    dst.parent.mkdir()
    real = atomic_files.replace_file

    def refuse_rename(a, b):
        if Path(a) == src:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real(a, b)

    monkeypatch.setattr(atomic_files, "replace_file", refuse_rename)
    assert file_registry.move_file(src, dst)
    assert dst.read_text(encoding="utf-8") == "hello"
    assert not src.exists()
    assert not [p for p in dst.parent.iterdir() if p.name != "a.md"]  # no temp left


def test_a_copy_that_does_not_verify_leaves_the_original(tmp_path, monkeypatch):
    src = tmp_path / "a.md"
    src.write_text("hello", encoding="utf-8")
    dst = tmp_path / "b.md"
    monkeypatch.setattr(file_registry, "_sha256",
                        lambda p: "x" if Path(p).name.endswith(f".copy-{__import__('os').getpid()}")
                        else "y")
    with pytest.raises(OSError):
        file_registry.copy_verified(src, dst)
    assert src.is_file() and not dst.exists()
    assert [p.name for p in tmp_path.iterdir()] == ["a.md"]


# ---------------------------------------------------------------------------
# Sessions moving between layouts
# ---------------------------------------------------------------------------

def test_moving_a_session_into_a_vault_campaign_sends_its_audio_to_the_data_dir(vault, out):
    _campaign(vault, claimed=True)
    tid = _session(out, "Session 1")
    outcome = transcript_moves.move_transcript(tid, "the-game")
    assert outcome.status == "moved", outcome
    sub = vault / "Transcripts"
    assert sorted(p.name for p in sub.iterdir()) == ["Session 1.md", "Session 1.summary.md"]
    assert (_files(tid) / "Session 1.flac").is_file()
    assert not (out / "Session 1.flac").exists()
    assert not transcript_locations.locate(tid).misplaced


def test_moving_a_session_out_of_a_vault_campaign_brings_its_audio_back(vault, out):
    _campaign(vault, claimed=True)
    tid = _session(vault / "Transcripts", "Session 1")
    outcome = transcript_moves.move_transcript(tid, None)
    assert outcome.status == "moved", outcome
    assert (out / "Session 1.flac").read_bytes() == b"fLaCSession 1"
    assert not list(_audio_dir().glob("*"))
    assert not transcript_locations.locate(tid).misplaced


def test_renaming_a_session_in_a_vault_campaign_renames_its_companions(vault):
    _campaign(vault, claimed=True)
    tid = _session(vault / "Transcripts", "Session 1")
    outcome = transcript_moves.rename_transcript(tid, "Opening night")
    assert outcome.status == "moved", outcome
    sub = vault / "Transcripts"
    assert sorted(p.name for p in sub.iterdir()) == ["Opening night.md",
                                                     "Opening night.summary.md"]
    assert sorted(p.name for p in _files(tid).iterdir()) == ["Opening night.flac"]


def test_audio_left_in_a_vault_folder_is_misplaced_and_moved_home(vault):
    cid = _campaign(vault, claimed=True)
    md = _write_session(vault / "Transcripts", "Session 1")
    tid = ts.register(md, origin="job")
    stray = vault / "Transcripts" / "Session 1.flac"
    stray.write_bytes(b"fLaC")
    _seed.seed_file(stray, "audio", file_registry.Owner("transcript", tid))
    assert transcript_locations.locate(tid).misplaced
    assert transcript_moves.move_files_home(tid).status == "moved"
    assert not stray.exists()
    assert (_files(tid) / "Session 1.flac").is_file()
    assert not transcript_locations.locate(tid).misplaced
    assert cid


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def test_cli_set_folder_and_clear(vault, out):
    from click.testing import CliRunner

    from wisper_transcribe.cli import main

    cid = _seed.seed_campaign("The Game", claimed=True)
    _session(out / "The Game", "Session 1")
    runner = CliRunner()
    result = runner.invoke(main, ["campaigns", "set-folder", "the-game", str(vault)])
    assert result.exit_code == 0, result.output
    assert "Transcripts" in result.output
    assert campaign_paths.campaign_dir(cid) == vault / "Transcripts"
    result = runner.invoke(main, ["campaigns", "set-folder", "the-game", "--clear"])
    assert result.exit_code == 0, result.output
    assert campaign_paths.campaign_dir(cid) == out / "The Game"


def test_cli_set_folder_reports_a_refusal(out, tmp_path):
    from click.testing import CliRunner

    from wisper_transcribe.cli import main

    _seed.seed_campaign("The Game", claimed=True)
    runner = CliRunner()
    result = runner.invoke(main, ["campaigns", "set-folder", "the-game", str(tmp_path / "nope")])
    assert result.exit_code != 0
    assert "doesn't exist" in result.output
    result = runner.invoke(main, ["campaigns", "set-folder", "the-game"])
    assert result.exit_code != 0


# ---------------------------------------------------------------------------
# Phase 3: the campaign_roots setting and the web picker
# ---------------------------------------------------------------------------

def _allow(*roots: Path) -> None:
    from wisper_transcribe.config import load_config, save_config

    cfg = load_config()
    cfg["campaign_roots"] = [str(r) for r in roots]
    save_config(cfg)


def test_get_campaign_roots_drops_blank_and_relative_entries(tmp_path):
    from wisper_transcribe.config import get_campaign_roots

    assert get_campaign_roots({"campaign_roots": [str(tmp_path), "", "relative"]}) == [tmp_path]
    assert get_campaign_roots({"campaign_roots": []}) == []
    assert get_campaign_roots({}) == []


def test_cli_config_set_campaign_roots_splits_like_path(tmp_path):
    import os

    from click.testing import CliRunner

    from wisper_transcribe.cli import main
    from wisper_transcribe.config import get_campaign_roots

    a, b = tmp_path / "A, with comma", tmp_path / "B"
    result = CliRunner().invoke(main, ["config", "set", "campaign_roots",
                                       f"{a}{os.pathsep}{b}"])
    assert result.exit_code == 0, result.output
    assert get_campaign_roots() == [a, b]


def test_list_subfolders_hides_files_and_dot_folders(tmp_path):
    (tmp_path / "b").mkdir()
    (tmp_path / "A").mkdir()
    (tmp_path / ".obsidian").mkdir()
    (tmp_path / "note.md").write_text("x", encoding="utf-8")
    assert cr.list_subfolders(tmp_path) == ["A", "b"]


def test_picker_browses_and_moves_the_campaign(tmp_path, out):
    from fastapi.testclient import TestClient

    from wisper_transcribe.web.app import create_app

    allowed = tmp_path / "Vault"
    (allowed / "TTRPG" / ".obsidian").mkdir(parents=True)
    (allowed / "TTRPG" / "Draw Steel").mkdir()
    _allow(allowed)
    cid = _seed.seed_campaign("The Game", claimed=True)
    tid = _session(out / "The Game", "Session 1")
    client = TestClient(create_app())

    page = client.get("/campaigns/the-game/folder")
    assert page.status_code == 200 and str(allowed) in page.text
    assert 'data-testid="folder-browse"' not in page.text  # TestClient isn't loopback
    level = client.get("/campaigns/the-game/folder/children", params={"root": "0"})
    assert 'data-path="TTRPG"' in level.text
    level = client.get("/campaigns/the-game/folder/children",
                       params={"root": "0", "path": "TTRPG"})
    assert 'data-path="TTRPG/Draw Steel"' in level.text and ".obsidian" not in level.text
    assert str(allowed / "TTRPG" / "Draw Steel") in level.text

    resp = client.post("/campaigns/the-game/folder",
                       data={"root": "0", "path": "TTRPG/Draw Steel", "new_folder": "The Game",
                             "subfolder": "Transcripts"},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/campaigns/the-game?folder=moved"
    target = allowed / "TTRPG" / "Draw Steel" / "The Game" / "Transcripts"
    assert campaign_paths.campaign_dir(cid) == target
    assert transcript_locations.locate(tid).md == target / "Session 1.md"
    assert "Transcripts" in client.get("/campaigns/the-game").text

    resp = client.post("/campaigns/the-game/folder", data={"clear": "1"},
                       follow_redirects=False)
    assert resp.headers["location"] == "/campaigns/the-game?folder=moved"
    assert campaign_paths.campaign_dir(cid) == out / "The Game"


def test_picker_reports_a_refused_move(tmp_path):
    from fastapi.testclient import TestClient

    from wisper_transcribe.web.app import create_app

    allowed = tmp_path / "Vault"
    (allowed / "Transcripts").mkdir(parents=True)
    (allowed / "Transcripts" / "mine.md").write_text("x", encoding="utf-8")
    _allow(allowed)
    _seed.seed_campaign("The Game", claimed=True)
    client = TestClient(create_app())
    resp = client.post("/campaigns/the-game/folder", data={"root": "0", "path": ""},
                       follow_redirects=False)
    assert resp.headers["location"] == "/campaigns/the-game/folder?error=subfolder_taken"
    page = client.get(resp.headers["location"])
    assert "already holds files" in page.text


def test_picker_without_campaign_roots_explains_the_setting(tmp_path):
    from fastapi.testclient import TestClient

    from wisper_transcribe.web.app import create_app

    _seed.seed_campaign("The Game", claimed=True)
    page = TestClient(create_app()).get("/campaigns/the-game/folder")
    assert "wisper config set campaign_roots" in page.text


def test_new_campaign_can_go_straight_to_the_picker():
    from fastapi.testclient import TestClient

    from wisper_transcribe.web.app import create_app

    resp = TestClient(create_app()).post("/campaigns", data={"display_name": "New Game",
                                                             "choose_folder": "1"},
                                         follow_redirects=False)
    assert resp.headers["location"] == "/campaigns/new-game/folder"


# ---------------------------------------------------------------------------
# A vault holds only Markdown: speaker data, clips, and backups go to the data dir
# ---------------------------------------------------------------------------

_EXTRA_NAMES = ["{stem}.md.bak", "{stem}_diar.json", "{stem}_excerpt_SPEAKER_00.mp3",
                "{stem}_excerpt_SPEAKER_00.txt"]


def _extras(directory: Path, stem: str, tid: int) -> list[Path]:
    """A backup, a sidecar, and one speaker's clip pair, registered."""
    owner = file_registry.Owner("transcript", tid)
    directory.mkdir(parents=True, exist_ok=True)
    made = []
    for pattern, kind, label in zip(_EXTRA_NAMES, ("backup", "sidecar", "excerpt", "excerpt_text"),
                                    (None, None, "SPEAKER_00", "SPEAKER_00")):
        path = directory / pattern.format(stem=stem)
        path.write_text(f"{kind} of {stem}", encoding="utf-8")
        _seed.seed_file(path, kind, owner, label)
        made.append(path)
    return made


def _names(stem: str) -> list[str]:
    return sorted(p.format(stem=stem) for p in _EXTRA_NAMES)


def test_companion_dir_for_a_vault_transcript_is_in_the_data_dir(vault, out):
    from wisper_transcribe.web.enroll_shared import clip_dir

    _campaign(vault, claimed=True)
    md = _write_session(vault / "Transcripts", "Session 1")
    tid = ts.register(md, origin="job")
    assert ts.companion_dir_for(md) == _files(tid)
    assert ts.companion_target(md, "_diar.json") == _files(tid) / "Session 1_diar.json"
    assert clip_dir(md) == _files(tid)
    assert transcript_locations.locate(tid).companion_dir == _files(tid)
    backup = ts.backup_target(md)
    assert backup == _files(tid) / "Session 1.md.bak" and backup.parent.is_dir()
    plain = _write_session(out, "Plain")
    ts.register(plain, origin="job")
    assert ts.companion_dir_for(plain) == out
    assert ts.backup_target(plain) == out / "Plain.md.bak"


def test_write_and_read_sidecar_for_a_vault_transcript(vault):
    _campaign(vault, claimed=True)
    md = _write_session(vault / "Transcripts", "Session 1")
    tid = ts.register(md, origin="job")
    segments = [{"start": 0.0, "end": 1.0, "speaker": "SPEAKER_00"}]
    transcript_sidecar.write_sidecar(md, {"diarization_segments": segments,
                          "speaker_map": {"SPEAKER_00": "Alice"}})
    assert (_files(tid) / "Session 1_diar.json").is_file()
    assert not (vault / "Transcripts" / "Session 1_diar.json").exists()
    assert ("sidecar", "data", f"transcript-files/{tid}/Session 1_diar.json") in _files_rows(tid)
    diar = transcript_sidecar.read_sidecar(md)
    assert diar["diarization_segments"] == segments
    assert diar["speaker_map"] == {"SPEAKER_00": "Alice"}


def test_excerpts_for_a_vault_transcript_are_cut_into_the_data_dir(vault, tmp_path):
    import types
    from unittest.mock import patch

    from wisper_transcribe.web.jobs import artifacts

    _campaign(vault, claimed=True)
    md = _write_session(vault / "Transcripts", "Session 1")
    tid = ts.register(md, origin="job")
    seg = types.SimpleNamespace(speaker="SPEAKER_00", start=0.0, end=5.0, text="Hello there")
    job = _job(tmp_path / "audio.wav")

    def fake_ffmpeg(cmd, **_kw):
        Path(cmd[-1]).write_bytes(b"ID3")

    with patch("wisper_transcribe.web.jobs.artifacts.subprocess.run", side_effect=fake_ffmpeg):
        artifacts._extract_speaker_excerpts(job, md, aligned_segments=[seg], diarization_segments=[])
    assert sorted(p.name for p in _files(tid).iterdir()) == [
        "Session 1_excerpt_SPEAKER_00.mp3", "Session 1_excerpt_SPEAKER_00.txt"]
    assert sorted(p.name for p in (vault / "Transcripts").iterdir()) == ["Session 1.md"]
    kinds = {k for k, root, _rel in _files_rows(tid) if root == "data"}
    assert kinds == {"excerpt", "excerpt_text"}


def test_excerpts_are_not_cut_for_an_unregistered_vault_transcript(vault, tmp_path):
    import types
    from unittest.mock import patch

    from wisper_transcribe.web.jobs import artifacts

    _campaign(vault, claimed=True)
    md = _write_session(vault / "Transcripts", "Loose")
    seg = types.SimpleNamespace(speaker="SPEAKER_00", start=0.0, end=5.0, text="Hi")
    with patch("wisper_transcribe.web.jobs.artifacts.subprocess.run") as run:
        artifacts._extract_speaker_excerpts(_job(tmp_path / "a.wav"), md, aligned_segments=[seg],
                                       diarization_segments=[])
    run.assert_not_called()
    assert sorted(p.name for p in (vault / "Transcripts").iterdir()) == ["Loose.md"]


def test_set_root_moves_every_non_markdown_file_to_the_data_dir_and_back(vault, out):
    cid = _seed.seed_campaign("The Game", claimed=True)
    tid = _session(out / "The Game", "Session 1")
    _extras(out / "The Game", "Session 1", tid)
    assert cr.set_root("the-game", str(vault)).status == "moved"
    assert sorted(p.name for p in (vault / "Transcripts").iterdir()) == [
        "Session 1.md", "Session 1.summary.md"]
    assert sorted(p.name for p in _files(tid).iterdir()) == sorted(
        _names("Session 1") + ["Session 1.flac"])
    assert not transcript_locations.locate(tid).misplaced
    assert not file_registry.sync(out, scan_only=True).missing

    assert cr.set_root("the-game", None).status == "moved"
    assert sorted(p.name for p in (out / "The Game").iterdir()) == sorted(
        _names("Session 1") + ["Session 1.flac", "Session 1.md", "Session 1.summary.md"])
    assert not _files(tid).exists()
    assert campaign_paths.campaign_dir(cid) == out / "The Game"


def test_moving_and_renaming_a_vault_session_carries_its_data_dir_files(vault, out):
    _campaign(vault, claimed=True)
    tid = _session(out, "Session 1")
    _extras(out, "Session 1", tid)
    assert transcript_moves.move_transcript(tid, "the-game").status == "moved"
    assert sorted(p.name for p in _files(tid).iterdir()) == sorted(
        _names("Session 1") + ["Session 1.flac"])
    assert transcript_moves.rename_transcript(tid, "Opening night").status == "moved"
    assert sorted(p.name for p in _files(tid).iterdir()) == sorted(
        _names("Opening night") + ["Opening night.flac"])
    assert sorted(p.name for p in (vault / "Transcripts").iterdir()) == [
        "Opening night.md", "Opening night.summary.md"]
    assert transcript_moves.move_transcript(tid, None).status == "moved"
    assert not _files(tid).exists()
    assert (out / "Opening night_diar.json").is_file()


def test_files_left_in_a_vault_folder_are_misplaced_and_moved_home(vault):
    _campaign(vault, claimed=True)
    md = _write_session(vault / "Transcripts", "Session 1")
    tid = ts.register(md, origin="job")
    _extras(vault / "Transcripts", "Session 1", tid)
    assert transcript_locations.locate(tid).misplaced
    assert transcript_moves.move_files_home(tid).status == "moved"
    assert sorted(p.name for p in (vault / "Transcripts").iterdir()) == ["Session 1.md"]
    assert sorted(p.name for p in _files(tid).iterdir()) == _names("Session 1")
    assert not transcript_locations.locate(tid).misplaced


def test_deleting_a_vault_session_removes_its_data_dir_folder(vault):
    _campaign(vault, claimed=True)
    md = _write_session(vault / "Transcripts", "Session 1")
    tid = ts.register(md, origin="job")
    _extras(_files(tid), "Session 1", tid)
    assert ts.delete_transcript(tid) == "deleted"
    assert not _files(tid).exists()
    assert not md.exists()


def test_sync_registers_files_found_in_a_transcripts_data_dir_folder(vault, out):
    _campaign(vault, claimed=True)
    md = _write_session(vault / "Transcripts", "Session 1")
    tid = ts.register(md, origin="job")
    _files(tid).mkdir(parents=True)
    (_files(tid) / "Session 1_diar.json").write_text("{}", encoding="utf-8")
    (_files(tid) / "Session 1_excerpt_SPEAKER_01.mp3").write_bytes(b"ID3")
    file_registry.sync(out)
    rows = _files_rows(tid)
    assert ("sidecar", "data", f"transcript-files/{tid}/Session 1_diar.json") in rows
    assert ("excerpt", "data", f"transcript-files/{tid}/Session 1_excerpt_SPEAKER_01.mp3") in rows


def test_a_data_dir_companion_must_be_in_its_own_transcripts_folder(vault):
    _campaign(vault, claimed=True)
    md = _write_session(vault / "Transcripts", "Session 1")
    tid = ts.register(md, origin="job")
    with db.transaction() as conn:
        for rel in (f"transcript-files/{tid + 1}/Session 1_diar.json",
                    f"transcript-files/{tid}/sub/Session 1_diar.json",
                    "Session 1_diar.json"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO files (kind, root, rel_path, transcript_id) "
                             "VALUES ('sidecar', 'data', ?, ?)", (rel, tid))


def test_web_pages_with_a_campaign_folder_offline(vault):
    """An offline vault: the list shows its sessions as unavailable and a
    session's own page redirects with a message, never a 500 or "not found"."""
    from fastapi.testclient import TestClient

    from wisper_transcribe.web.app import create_app

    _campaign(vault, claimed=True)
    md = _write_session(vault / "Transcripts", "Session 1")
    tid = ts.register(md, origin="job")
    offline = vault.with_name(vault.name + " offline")
    vault.rename(offline)
    client = TestClient(create_app())
    page = client.get("/transcripts")
    assert page.status_code == 200
    assert 'data-testid="transcript-unavailable"' in page.text
    assert client.get("/transcripts/partials/recent").status_code == 200
    resp = client.get(f"/transcripts/{tid}", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/transcripts?error=campaign_root_unavailable"
    offline.rename(vault)
    assert client.get(f"/transcripts/{tid}").status_code == 200


# ---------------------------------------------------------------------------
# Browse…: the OS folder dialog, same machine only
# ---------------------------------------------------------------------------

def _local_client():
    from fastapi.testclient import TestClient

    from wisper_transcribe.web.app import create_app

    return TestClient(create_app(), client=("127.0.0.1", 50000))


def test_browse_moves_the_campaign_to_the_folder_picked_in_the_dialog(tmp_path, out, monkeypatch):
    from wisper_transcribe import folder_dialog

    picked = tmp_path / "Anywhere"
    picked.mkdir()
    cid = _seed.seed_campaign("The Game", claimed=True)
    _session(out / "The Game", "Session 1")
    monkeypatch.setattr(folder_dialog, "available", lambda: True)
    monkeypatch.setattr(folder_dialog, "choose_folder", lambda title: str(picked))
    client = _local_client()
    assert 'data-testid="folder-browse"' in client.get("/campaigns/the-game/folder").text
    resp = client.post("/campaigns/the-game/folder/browse", data={"subfolder": "Logs"},
                       follow_redirects=False)
    assert resp.headers["location"] == "/campaigns/the-game?folder=moved"
    assert campaign_paths.campaign_dir(cid) == picked / "Logs"


def test_browse_cancelled_changes_nothing(out, monkeypatch):
    from wisper_transcribe import folder_dialog

    cid = _seed.seed_campaign("The Game", claimed=True)
    monkeypatch.setattr(folder_dialog, "available", lambda: True)
    monkeypatch.setattr(folder_dialog, "choose_folder", lambda title: None)
    resp = _local_client().post("/campaigns/the-game/folder/browse", follow_redirects=False)
    assert resp.headers["location"] == "/campaigns/the-game/folder"
    assert campaign_paths.campaign_dir(cid) == out / "The Game"


def test_browse_is_refused_from_another_machine_or_without_a_display(monkeypatch):
    from fastapi.testclient import TestClient

    from wisper_transcribe import folder_dialog
    from wisper_transcribe.web.app import create_app

    _seed.seed_campaign("The Game", claimed=True)
    opened = []
    monkeypatch.setattr(folder_dialog, "choose_folder", lambda title: opened.append(1))
    monkeypatch.setattr(folder_dialog, "available", lambda: True)
    remote = TestClient(create_app(), client=("192.168.1.20", 50000))
    resp = remote.post("/campaigns/the-game/folder/browse", follow_redirects=False)
    assert resp.headers["location"] == "/campaigns/the-game/folder?error=browse_unavailable"
    monkeypatch.setattr(folder_dialog, "available", lambda: False)
    resp = _local_client().post("/campaigns/the-game/folder/browse", follow_redirects=False)
    assert resp.headers["location"] == "/campaigns/the-game/folder?error=browse_unavailable"
    assert not opened


def test_browse_while_a_dialog_is_open(monkeypatch):
    from wisper_transcribe import folder_dialog

    _seed.seed_campaign("The Game", claimed=True)

    def busy(title):
        raise folder_dialog.DialogBusy()

    monkeypatch.setattr(folder_dialog, "available", lambda: True)
    monkeypatch.setattr(folder_dialog, "choose_folder", busy)
    resp = _local_client().post("/campaigns/the-game/folder/browse", follow_redirects=False)
    assert resp.headers["location"] == "/campaigns/the-game/folder?error=browse_busy"
