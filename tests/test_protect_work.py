"""Nothing the user made is lost when an operation is refused, interrupted,
offline, or runs while they edit.

Whole-behaviour checks across the storage modules; each module's own rules are
in its own test file.
"""
from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path

import pytest

from wisper_transcribe import (
    campaign_digest,
    campaign_folders,
    campaign_manager,
    campaign_roots,
    db,
    file_registry,
    journal,
    pipeline,
    recording_manager,
    storage_trim,
    transcript_locations as tl,
    transcript_moves as tm,
    transcript_reconcile,
    transcript_sidecar,
    transcript_store as ts,
)
from wisper_transcribe.config import get_output_root
from wisper_transcribe.web import enroll_shared
from wisper_transcribe.web.jobs import llm as llm_jobs
from wisper_transcribe.web.jobs.model import JOB_REFINE, JOB_TRANSCRIPTION, Job

from . import _seed
from ._moves import add_companion, claimed_campaign, placed_session


@pytest.fixture
def out() -> Path:
    return get_output_root()


@pytest.fixture
def vault(tmp_path) -> Path:
    path = tmp_path / "Vault"
    path.mkdir()
    return path


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from wisper_transcribe.web.app import create_app
    with TestClient(create_app(), follow_redirects=False) as c:
        yield c


def _job(path: Path, job_type: str = JOB_TRANSCRIPTION, **fields) -> Job:
    return Job(id="j", status="running", created_at=datetime.now(), input_path=str(path),
               kwargs=fields.pop("kwargs", {}), job_type=job_type, **fields)


class _LLM:
    provider = "fake"
    model = "m"

    def __init__(self, during=lambda: None):
        self.during, self.prompts = during, []

    def complete(self, system, user):
        self.prompts.append(user)
        self.during()
        return f"## Story So Far\nfold {len(self.prompts)}"


def _vault_campaign(vault: Path, *stems: str) -> tuple[str, int, Path]:
    """A campaign in ``vault`` with a registered, summarised session per stem."""
    cid, slug, folder = claimed_campaign("Game")
    for stem in stems:
        tid, md = placed_session(stem, campaign=slug, directory=get_output_root() / folder)
        add_companion(tid, md, ".summary.md", f"summary of {stem}")
    assert campaign_roots.set_root(slug, str(vault)).status == "moved"
    return slug, cid, vault / campaign_roots.DEFAULT_SUBFOLDER


def _offline(vault: Path) -> Path:
    away = vault.with_name("unplugged")
    vault.rename(away)
    return away


def _journaled(slug: str) -> tuple[list[str], object]:
    return journal.journaled_stems(slug), journal.journal_stale_since(slug)


# ---------------------------------------------------------------------------
# Overwrite
# ---------------------------------------------------------------------------

def test_rename_overwrite_replaces_the_old_session_and_its_files(out):
    old, old_md = placed_session("Taken")
    add_companion(old, old_md, ".flac", "old audio")
    add_companion(old, old_md, ".summary.md", "old summary")
    new, md = placed_session("Draft")
    add_companion(new, md, ".flac", "new audio")

    assert tm.rename_transcript(new, "Taken", clash="overwrite").status == "moved"
    assert tl.locate(old) is None
    assert sorted(p.name for p in out.iterdir()) == ["Taken.flac", "Taken.md"]
    assert (out / "Taken.md").read_text(encoding="utf-8") == "# Draft\n"
    assert (out / "Taken.flac").read_text(encoding="utf-8") == "new audio"


def test_rename_overwrite_refused_puts_the_old_session_back(out, monkeypatch):
    old, old_md = placed_session("Taken")
    new, md = placed_session("Draft")
    real = file_registry.move_file
    monkeypatch.setattr(file_registry, "move_file",
                        lambda src, dst: False if src == md else real(src, dst))
    assert tm.rename_transcript(new, "Taken", clash="overwrite").status == "locked"
    assert tl.locate(old).stem == "Taken" and old_md.read_text(encoding="utf-8") == "# Taken\n"
    assert tl.locate(new).stem == "Draft" and md.exists()


def test_overwrite_puts_the_old_session_back_when_the_move_raises(out, monkeypatch):
    old, old_md = placed_session("Taken")
    new, _md = placed_session("Draft")
    monkeypatch.setattr(tm, "_rename_locked", lambda *a: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        tm.rename_transcript(new, "Taken", clash="overwrite")
    assert tl.locate(old).stem == "Taken" and old_md.exists()


def test_overwrite_with_a_locked_companion_changes_nothing(out, monkeypatch):
    old, old_md = placed_session("Taken")
    audio = add_companion(old, old_md, ".flac", "old audio")
    new, md = placed_session("Draft")
    real = file_registry.move_file
    monkeypatch.setattr(file_registry, "move_file",
                        lambda src, dst: False if src == audio else real(src, dst))
    assert tm.rename_transcript(new, "Taken", clash="overwrite").status == "locked"
    assert old_md.exists() and audio.exists() and md.exists()
    assert tl.locate(old).stem == "Taken"


def test_overwrite_by_a_session_whose_file_is_gone_is_refused(out):
    _cid, slug, folder = claimed_campaign("Game")
    mover, md = placed_session("S", campaign=slug, directory=out / folder)
    other, other_md = placed_session("S")
    md.unlink()
    outcome = tm.move_transcript(mover, None, clash="overwrite")
    assert (outcome.status, outcome.detail) == ("locked", "source_missing")
    assert other_md.exists() and tl.locate(other).stem == "S"


def test_overwrite_refused_leaves_the_journal_current(out, monkeypatch):
    _cid, slug, folder = claimed_campaign("Game")
    old, old_md = placed_session("S", campaign=slug, directory=out / folder)
    add_companion(old, old_md, ".summary.md", "sum")
    journal.update_journal(slug, _LLM(), {})
    before = _journaled(slug)
    assert before == (["S"], None)
    mover, md = placed_session("S")
    real = file_registry.move_file
    monkeypatch.setattr(file_registry, "move_file",
                        lambda src, dst: False if src == md else real(src, dst))
    assert tm.move_transcript(mover, slug, clash="overwrite").status == "locked"
    assert _journaled(slug) == before


@pytest.mark.parametrize("files_renamed", [True, False])
def test_startup_restores_a_session_left_aside_by_a_crash(out, files_renamed):
    tid, md = placed_session("S")
    audio = add_companion(tid, md, ".flac", "audio")
    aside = "S" + tm.ASIDE_SUFFIX
    if files_renamed:
        assert tm._rename_session(tid, aside, all_or_nothing=True, data_dir=None, output=out)
        assert not md.exists()
    else:  # the crash came between the row and the files
        with db.transaction() as conn:
            conn.execute("UPDATE transcripts SET stem = ? WHERE id = ?", (aside, tid))
    transcript_reconcile.reconcile(sweep=True)
    loc = tl.locate(tid)
    assert (loc.stem, loc.md, loc.companions[("audio", "")]) == ("S", md, audio)
    assert md.exists() and audio.exists()


def test_startup_keeps_a_set_aside_session_whose_name_is_taken(out):
    tid, _md = placed_session("S")
    aside = "S" + tm.ASIDE_SUFFIX
    assert tm._rename_session(tid, aside, all_or_nothing=True, data_dir=None, output=out)
    newer, newer_md = placed_session("S")
    transcript_reconcile.reconcile(sweep=True)
    assert tl.locate(tid).stem == aside and (out / f"{aside}.md").exists()
    assert tl.locate(newer).stem == "S" and newer_md.exists()


def test_overwrite_rechecks_jobs_on_the_session_it_replaces(out, monkeypatch):
    """A job that starts on the other session after the first check."""
    old, old_md = placed_session("Taken")
    new, md = placed_session("Draft")
    real = tm.check_move

    def check_then_job(*a, **k):
        result = real(*a, **k)
        _seed.seed_job("0" * 8 + "-0000-4000-8000-" + "0" * 12, status="running")
        with db.transaction() as conn:
            conn.execute("UPDATE jobs SET transcript_id = ?", (old,))
        return result

    monkeypatch.setattr(tm, "check_move", check_then_job)
    outcome = tm.rename_transcript(new, "Taken", clash="overwrite")
    assert outcome.status == "busy" and len(outcome.busy) == 1
    assert old_md.exists() and md.exists() and tl.locate(old).stem == "Taken"


# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------

def _recorded(out: Path) -> tuple[str, int, Path]:
    """A recording with a combined track, and its linked transcript ``Night``."""
    rec = _seed.seed_recording(as_flac=True)
    combined = recording_manager.combined_path_for(rec.id)
    combined.parent.mkdir(parents=True, exist_ok=True)
    combined.write_bytes(b"combined")
    tid, md = placed_session("Night")
    recording_manager.link_transcript(rec.id, tid)
    return rec.id, tid, combined


def test_overwriting_a_recordings_transcript_unlinks_the_recording(out, tmp_path):
    _rid, tid, _combined = _recorded(out)
    pipeline._write_and_register(out / "Night.md", "new", overwrite=True, campaign=None,
                                 source=tmp_path / "upload.wav")
    assert recording_manager.recording_for_transcript(tid) is None


def test_retranscribing_a_recording_keeps_it_linked(out):
    rid, tid, combined = _recorded(out)
    pipeline._write_and_register(out / "Night.md", "new", overwrite=True, campaign=None,
                                 source=combined)
    assert recording_manager.recording_for_transcript(tid).id == rid


def test_trim_keeps_audio_that_is_not_a_copy_of_the_recording(out, monkeypatch):
    _rid, tid, combined = _recorded(out)
    audio = add_companion(tid, out / "Night.md", ".flac", "a better upload")
    lengths = {audio: 3600.0, combined: 1800.0}
    monkeypatch.setattr("wisper_transcribe.audio_utils.get_duration", lambda p: lengths[Path(p)])
    monkeypatch.setattr(storage_trim, "_store_missing_embeddings", lambda *a: None)
    report = storage_trim.apply(device="cpu")
    assert audio.exists() and ts.audio_path(out / "Night.md") == audio
    assert any("isn't a copy" in e for e in report.errors)


def test_retranscribe_uses_the_upload_that_replaced_a_recording(out, client, monkeypatch):
    _rid, tid, combined = _recorded(out)
    audio = add_companion(tid, out / "Night.md", ".flac", "a better upload")
    lengths = {audio: 3600.0, combined: 1800.0}
    monkeypatch.setattr("wisper_transcribe.audio_utils.get_duration", lambda p: lengths[Path(p)])
    submitted = []
    queue = client.app.state.job_queue
    monkeypatch.setattr(queue, "submit",
                        lambda path, **k: submitted.append(path) or _job(path))
    client.post(f"/transcripts/{tid}/retranscribe")
    assert [Path(p) for p in submitted] == [audio]


def test_cli_overwrite_forgets_the_old_sessions_audio(out, tmp_path):
    tid, md = placed_session("Night")
    audio = add_companion(tid, md, ".flac", "old audio")
    pipeline._write_and_register(md, "new", overwrite=True, campaign=None,
                                 source=tmp_path / "other.mp3", job_keeps_audio=False)
    assert ts.audio_path(md) is None
    assert audio.exists()  # only the link goes


def test_cli_overwrite_from_the_sessions_own_audio_keeps_it(out):
    tid, md = placed_session("Night")
    audio = add_companion(tid, md, ".flac", "audio")
    pipeline._write_and_register(md, "new", overwrite=True, campaign=None,
                                 source=audio, job_keeps_audio=False)
    assert ts.audio_path(md) == audio


def test_sidecar_write_keeps_audio_a_partial_move_left_behind(out):
    _cid, slug, folder = claimed_campaign("Game")
    tid, md = placed_session("Night", campaign=slug, directory=out / folder)
    audio = out / "Night.flac"  # stayed in the root when the .md moved
    audio.write_bytes(b"the only audio")
    file_registry.add(audio, kind="audio", owner=file_registry.Owner("transcript", tid))
    transcript_sidecar.write_sidecar(md, {
        "diarization_segments": [], "speaker_map": {"SPEAKER_00": "Ann"},
        "input_path": str(audio)})
    assert audio.exists() and ts.audio_path(md) == audio


def test_set_audio_never_deletes_a_markdown_file(out, monkeypatch):
    """The schema refuses such a row; this is the last guard before the unlink."""
    _tid, md = placed_session("Night")
    note = out / "Other.md"
    note.write_text("a transcript", encoding="utf-8")
    monkeypatch.setattr(file_registry, "forget_kind", lambda *a, **k: [note])
    ts.set_audio(md, None)
    assert note.exists()


def test_delete_never_touches_recordings_or_another_sessions_files(out):
    tid, md = placed_session("Night")
    other, other_md = placed_session("Other")
    theirs = add_companion(other, other_md, ".flac", "theirs")
    track = db._data_dir(None) / "recordings" / "r1" / "combined.flac"
    track.parent.mkdir(parents=True)
    track.write_bytes(b"track")
    (out / "Night_diar.json").write_text(json.dumps({"input_path": str(theirs)}), encoding="utf-8")
    loc = tl.locate(tid)
    loc.companions[("audio", "")] = track
    with db.connection() as conn:
        doomed = ts._companion_paths(loc, conn)
    assert track not in doomed and theirs not in doomed
    assert ts.delete_transcript(tid) == "deleted"
    assert theirs.exists()


def test_a_locked_old_sidecar_does_not_fail_the_job(out, monkeypatch):
    tid, md = placed_session("Night")
    sidecar = add_companion(tid, md, "_diar.json", "{}")
    real = Path.unlink

    def unlink(self, *a, **k):
        if self == sidecar:
            raise PermissionError(32, "in use")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", unlink)
    assert ts.register(md, origin="job") == tid


def test_stop_is_honoured_only_before_the_transcript_is_written(out, monkeypatch):
    seen = []

    def log(msg):
        seen.append((msg.strip(), (out / "X.md").exists()))

    monkeypatch.setattr(pipeline.progress, "log", log)
    pipeline._write_and_register(out / "X.md", "text", overwrite=False, campaign=None)
    assert seen == [("Writing X.md", False)]


# ---------------------------------------------------------------------------
# Folder or drive offline
# ---------------------------------------------------------------------------

def test_delete_keeps_a_session_whose_vault_is_offline(vault, client):
    slug, cid, folder = _vault_campaign(vault, "S1")
    tid = _seed.transcript_id("S1")
    audio = db._data_dir(None) / "transcript-files" / str(tid) / "S1.flac"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b"audio")
    file_registry.add(audio, kind="audio", owner=file_registry.Owner("transcript", tid))
    away = _offline(vault)

    assert ts.delete_transcript(tid) == "kept"
    r = client.post("/transcripts/bulk-delete", data={"transcript_id": [str(tid)]})
    assert r.headers["location"] == "/transcripts?error=delete_kept&kept=1&busy=0"
    for everything in (True, False):
        outcome = campaign_manager.delete_campaign(slug, delete_transcripts=everything)
        assert (outcome.status, outcome.kept) == ("kept", ["S1"])
    assert audio.exists() and tl.locate(tid) is not None
    away.rename(vault)
    assert (folder / "S1.md").exists()


def test_delete_keeps_a_session_when_the_output_root_is_offline(out, client):
    tid, _md = placed_session("S1")
    out.rename(out.with_name("away"))
    r = client.post(f"/transcripts/{tid}/delete")
    assert "error=delete_kept" in r.headers["location"]
    assert tl.locate(tid) is not None


def test_delete_still_works_for_a_file_deleted_outside_wisper(out):
    tid, md = placed_session("S1")
    md.unlink()
    assert ts.delete_transcript(tid) == "deleted"


def test_refused_move_keeps_the_journal_entry(out, monkeypatch):
    _cid, slug, folder = claimed_campaign("Game")
    tid, md = placed_session("S1", campaign=slug, directory=out / folder)
    add_companion(tid, md, ".summary.md", "sum")
    journal.update_journal(slug, _LLM(), {})
    before = _journaled(slug)
    monkeypatch.setattr(file_registry, "move_file", lambda src, dst: False)
    assert tm.move_transcript(tid, None).status == "locked"
    assert _journaled(slug) == before == (["S1"], None)


def test_a_copy_does_not_take_over_a_session_in_an_offline_vault(vault, out):
    _slug, cid, folder = _vault_campaign(vault, "S1")
    tid = _seed.transcript_id("S1")
    transcript_reconcile.reconcile()
    shutil.copy2(folder / "S1.md", out / "S1.md")  # keeps the modified time
    away = _offline(vault)
    transcript_reconcile.reconcile()
    assert tl.locate(tid).campaign_id == cid
    away.rename(vault)
    transcript_reconcile.reconcile()
    assert tl.locate(tid).md == folder / "S1.md"


def test_combined_summary_of_a_vault_campaign_opens(vault, client):
    slug, _cid, folder = _vault_campaign(vault, "S1")
    written = campaign_digest.generate_combined_summary(slug, _LLM(), {})
    digest = campaign_digest.combined_summary_digest(slug)
    assert digest.path == written.path and digest.path.parent == folder
    r = client.get(f"/campaigns/{slug}/summaries/{digest.file_id}/download")
    assert r.status_code == 200


# ---------------------------------------------------------------------------
# Edits made while a job runs
# ---------------------------------------------------------------------------

_BODY = ("---\ntitle: S\nspeakers:\n- name: Unknown Speaker 1\n---\n\n"
         "**Unknown Speaker 1** *(00:01)*: We met Strod today\n\n"
         "**Bob** *(00:05)*: ok\n\n**Unknown Speaker 1** *(00:10)*: yes\n")


def _diarized(md: Path, names: dict[str, str], *, emb=None) -> None:
    from wisper_transcribe.speaker_registry import embeddings_to_sidecar
    diar = {"diarization_segments": [
        {"start": 0, "end": 4, "speaker": "SPEAKER_00"},
        {"start": 4.5, "end": 9, "speaker": "SPEAKER_01"},
        {"start": 9.5, "end": 14, "speaker": "SPEAKER_00"}],
        "speaker_map": names, "speaker_map_source": dict.fromkeys(names, "auto")}
    if emb is not None:
        diar.update(embeddings_to_sidecar(emb))
    transcript_sidecar.write_sidecar(md, diar)


def test_refine_keeps_a_name_given_while_it_ran(out, monkeypatch):
    _tid, md = placed_session("S")
    md.write_text(_BODY, encoding="utf-8")
    _diarized(md, {"SPEAKER_00": "Unknown Speaker 1", "SPEAKER_01": "Bob"})

    class Client:
        provider, model = "fake", "m"

        def complete_json(self, *a, **k):
            enroll_shared.rename_speaker(md, "Unknown Speaker 1", "Alice")
            return {"changes": [{"original": "Strod", "corrected": "Strahd"}]}

    monkeypatch.setattr("wisper_transcribe.llm.get_client", lambda *a, **k: Client())
    monkeypatch.setattr("wisper_transcribe.vocabulary.refine_terms", lambda *a: (["Strahd"], []))
    job = _job(md, JOB_REFINE, llm_transcript_path=str(md))
    llm_jobs.run_llm_job(job)
    text = md.read_text(encoding="utf-8")
    assert "**Alice** *(00:01)*: We met Strahd today" in text and "Unknown Speaker" not in text
    assert "**Alice**" in ts.backup_target(md).read_text(encoding="utf-8")


def test_relabel_keeps_a_name_typed_while_it_ran(out, monkeypatch):
    import numpy as np

    from wisper_transcribe import speaker_registry

    vec = np.zeros(256, dtype=np.float32)
    vec[0] = 1
    _seed.seed_profile("bob", "Bob", embedding=vec)
    _cid, slug, folder = claimed_campaign("Game")
    campaign_manager.add_member(slug, "bob")
    _tid, md = placed_session("S", campaign=slug, directory=out / folder)
    md.write_text(_BODY, encoding="utf-8")
    _diarized(md, {"SPEAKER_00": "Unknown Speaker 1"}, emb={"SPEAKER_00": vec})
    real = speaker_registry._cluster_unknowns

    def typed_meanwhile(*a):
        enroll_shared.rename_speaker(md, "Unknown Speaker 1", "Carol")
        return real(*a)

    monkeypatch.setattr(speaker_registry, "_cluster_unknowns", typed_meanwhile)
    speaker_registry.relabel_campaign(slug, device="cpu")
    assert "**Carol**" in md.read_text(encoding="utf-8")
    diar = transcript_sidecar.read_sidecar(md)
    assert diar["speaker_map"]["SPEAKER_00"] == "Carol"
    assert diar["speaker_map_source"]["SPEAKER_00"] == "manual"


def test_renaming_a_speaker_leaves_hand_corrected_lines_alone(out):
    _tid, md = placed_session("S")
    text = _BODY.replace("**Unknown Speaker 1** *(00:10)*", "**Dana** *(00:10)*")
    md.write_text(text, encoding="utf-8")
    _diarized(md, {"SPEAKER_00": "Unknown Speaker 1", "SPEAKER_01": "Bob"})
    enroll_shared.rename_speaker(md, "Unknown Speaker 1", "Alice")
    after = md.read_text(encoding="utf-8")
    assert "**Alice** *(00:01)*" in after and "**Dana** *(00:10)*" in after


def test_journal_update_keeps_an_edit_saved_during_the_llm_call(out):
    _cid, slug, folder = claimed_campaign("Game")
    for stem in ("S1", "S2"):
        tid, md = placed_session(stem, campaign=slug, directory=out / folder)
        add_companion(tid, md, ".summary.md", f"summary of {stem}")
    path = journal.update_journal(slug, _LLM(), {}).path
    edits = iter(["MY EDIT"])

    def edit():
        for text in edits:
            path.write_text(path.read_text(encoding="utf-8") + text, encoding="utf-8")

    llm = _LLM(edit)
    assert journal.update_journal(slug, llm, {}).folded == "S2"
    assert len(llm.prompts) == 2 and "MY EDIT" in llm.prompts[1]
    assert journal.journaled_stems(slug) == ["S1", "S2"]


def test_opening_the_campaign_while_a_fold_commits_loses_nothing(out, monkeypatch):
    """A page load syncs the journal between the pending file and the commit."""
    import threading

    _cid, slug, folder = claimed_campaign("Game")
    tid, md = placed_session("S1", campaign=slug, directory=out / folder)
    add_companion(tid, md, ".summary.md", "sum")
    real, threads = journal._sha256, []

    def sha(path):
        if path.name.endswith(".wisper-pending") and not threads:
            threads.append(threading.Thread(target=journal.sync_journal, args=(slug,)))
            threads[0].start()
            threads[0].join(0.3)
        return real(path)

    monkeypatch.setattr(journal, "_sha256", sha)
    path = journal.update_journal(slug, _LLM(), {}).path
    threads[0].join(10)
    assert "fold 1" in path.read_text(encoding="utf-8")
    assert journal.journaled_stems(slug) == ["S1"]


def test_fold_survives_another_process_removing_its_pending_file(out, monkeypatch):
    _cid, slug, folder = claimed_campaign("Game")
    tid, md = placed_session("S1", campaign=slug, directory=out / folder)
    add_companion(tid, md, ".summary.md", "sum")
    real = journal._sha256

    def sha(path):
        digest = real(path)
        if path.name.endswith(".wisper-pending"):
            path.unlink()
        return digest

    monkeypatch.setattr(journal, "_sha256", sha)
    path = journal.update_journal(slug, _LLM(), {}).path
    assert "fold 1" in path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Changing a campaign's folder
# ---------------------------------------------------------------------------

def _two_sessions(out: Path) -> tuple[str, Path]:
    _cid, slug, folder = claimed_campaign("Game")
    for stem in ("S1", "S2"):
        placed_session(stem, campaign=slug, directory=out / folder)
    return slug, out / folder


def _on_copy(monkeypatch, action) -> None:
    """Run ``action(n)`` after the nth file is copied."""
    real, count = file_registry.copy_verified, [0]

    def copy(src, dst):
        real(src, dst)
        count[0] += 1
        action(count[0])

    monkeypatch.setattr(file_registry, "copy_verified", copy)


def test_folder_change_keeps_an_edit_saved_during_the_copy(out, vault, monkeypatch):
    slug, old = _two_sessions(out)
    _on_copy(monkeypatch, lambda n: n == 2 and (old / "S1.md").write_text("EDITED"))
    assert campaign_roots.set_root(slug, str(vault)).status == "moved"
    assert (vault / "Transcripts" / "S1.md").read_text() == "EDITED"
    assert not old.exists()


def test_folder_change_keeps_an_edit_saved_after_the_commit(out, vault, monkeypatch):
    slug, old = _two_sessions(out)
    real = campaign_roots._delete_original
    edits = iter(["LATE EDIT"])

    def late(p, copied):
        for text in edits:
            (old / "S1.md").write_text(text)
        return real(p, copied)

    monkeypatch.setattr(campaign_roots, "_delete_original", late)
    assert campaign_roots.set_root(slug, str(vault)).status == "moved"
    assert (vault / "Transcripts" / "S1.md").read_text() == "LATE EDIT"


def test_folder_change_takes_notes_added_since_the_last_scan(out, vault):
    slug, old = _two_sessions(out)
    (old / "S3.md").write_text("added in Obsidian")
    assert campaign_roots.set_root(slug, str(vault)).status == "moved"
    assert (vault / "Transcripts" / "S3.md").read_text() == "added in Obsidian"
    assert not old.exists()


def test_folder_change_names_a_note_added_during_the_move(out, vault, monkeypatch):
    slug, old = _two_sessions(out)
    _on_copy(monkeypatch, lambda n: (old / "Late.md").write_text("late"))
    outcome = campaign_roots.set_root(slug, str(vault))
    assert outcome.status == "moved" and outcome.kept == [old / "Late.md"]


def test_interrupted_folder_change_finishes_with_the_later_edit(out, vault, monkeypatch):
    slug, old = _two_sessions(out)

    def crash(n):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        _on_copy(m, crash)
        with pytest.raises(KeyboardInterrupt):
            campaign_roots.set_root(slug, str(vault))
    (old / "S1.md").write_text("edited after the crash")
    campaign_roots.finish_pending_root_moves()
    assert (vault / "Transcripts" / "S1.md").read_text() == "edited after the crash"
    assert (vault / "Transcripts" / "S2.md").exists() and not old.exists()


@pytest.mark.parametrize("finished", [True, False])
def test_folder_change_overtaken_by_another_process(out, vault, monkeypatch, finished):
    """Leftover copies go, but not files the other process finished moving."""
    slug, old = _two_sessions(out)
    real, state = campaign_roots._edited, {"done": False}

    def overtake(p, copied):
        if not state["done"]:
            state["done"] = True
            if finished:
                assert campaign_roots._finish(_cid(slug), data_dir=None,
                                              output=out).status == "moved"
            else:
                with db.transaction() as conn:
                    conn.execute("UPDATE campaigns SET root_move_pending = 0, "
                                 "root_path_pending = NULL, subfolder_pending = NULL")
        return real(p, copied)

    monkeypatch.setattr(campaign_roots, "_edited", overtake)
    assert campaign_roots.set_root(slug, str(vault)).status == "pending"
    new = vault / "Transcripts"
    assert (new / "S1.md").exists() is finished
    assert (old / "S1.md").exists() is not finished


def _cid(slug: str) -> int:
    with db.connection() as conn:
        return conn.execute("SELECT id FROM campaigns WHERE slug = ?", (slug,)).fetchone()[0]


def test_interrupted_rename_finishes_with_the_users_own_file_in_the_folder(out):
    slug, old = _two_sessions(out)
    (old / "map.png").write_bytes(b"mine")
    with db.transaction() as conn:
        conn.execute("UPDATE campaigns SET folder_pending = 'New'")
    old.rename(out / "New")
    assert campaign_folders.finish_folder_rename(_cid(slug))
    assert tl.locate(_seed.transcript_id("S1")).md == out / "New" / "S1.md"
    assert (out / "New" / "map.png").exists()


# ---------------------------------------------------------------------------
# Kept audio, and a failed conversion
# ---------------------------------------------------------------------------

def test_kept_audio_never_replaces_another_sessions_file(out, tmp_path, monkeypatch):
    from wisper_transcribe.web.jobs import artifacts

    _tid, md = placed_session("Night")
    other, other_md = placed_session("Other")
    theirs = out / "Night.flac"  # a partial rename left it under this name
    theirs.write_bytes(b"theirs")
    file_registry.add(theirs, kind="audio", owner=file_registry.Owner("transcript", other))
    monkeypatch.setattr("wisper_transcribe.audio_utils.encode_flac",
                        lambda src, dst: Path(dst).write_bytes(b"mine"))
    job = _job(tmp_path / "a.wav", kwargs={"overwrite": True})
    artifacts._keep_audio(job, md)
    assert theirs.read_bytes() == b"theirs" and job.input_path == ""


def test_trim_keeps_the_original_when_conversion_fails(out, monkeypatch):
    tid, md = placed_session("Night")
    wav = out / "Night.wav"
    wav.write_bytes(b"original")
    file_registry.add(wav, kind="audio", owner=file_registry.Owner("transcript", tid))
    monkeypatch.setattr(storage_trim, "_store_missing_embeddings", lambda *a: None)

    def fail(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr("wisper_transcribe.audio_utils.encode_flac", fail)
    report = storage_trim.apply(device="cpu")
    assert wav.read_bytes() == b"original" and ts.audio_path(md) == wav
    assert any("could not convert" in e for e in report.errors)
    assert not [p for p in out.iterdir() if p.name.startswith(".")]
