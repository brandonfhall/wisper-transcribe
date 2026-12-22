"""Bringing the transcript registry in line with the files on disk."""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional

from . import campaign_paths, db, file_registry
from .atomic_files import TEMP_PREFIX, is_case_insensitive, nfc
from .campaign_paths import (
    LOCATION_LOCK,
    folder_names,
    transcript_dirs,
)
from .config import get_output_root
from .search_index import check_freshness, mark_stale, request_backfill
from .transcript_locations import _dir_key, _resolved_dir, _stem_row
from .transcript_moves import rename_companions, restore_set_aside
from .transcript_store import _point_transcript_row, ensure_row

log = logging.getLogger(__name__)

# Leftover atomic-write temp files older than this are crash debris.
_TEMP_MAX_AGE_S = 600


def _path_key(path: Path) -> str:
    """A comparison key for a file path: resolved folder, NFC, casefolded.
    Only for membership tests where a false match costs nothing."""
    return file_registry._key(str(file_registry._resolve_parent(path)), True)


def _registered_campaign_file(md: Path, registered_campaign_files: set[str]) -> bool:
    """Whether ``md`` has a ``files`` row owned by a campaign (never a session)."""
    return _path_key(md) in registered_campaign_files


def _transcript_files(dirs: list[tuple[Path, Optional[int]]], names: dict[int, str],
                      fold: bool, registered_campaign_files: set[str]) -> dict[tuple[str, str], Path]:
    """``(dir key, NFC stem) -> path`` for every transcript ``.md`` on disk.

    Skips summaries, atomic-write temp files, a campaign folder's own journal,
    and any file registered to a campaign (a journal under its old name, or a
    campaign-level output). Keyed by resolved directory and NFC stem, not
    ``os.path.normcase`` (a no-op on macOS).
    """
    from .campaign_paths import combined_summary_name, journal_name

    found: dict[tuple[str, str], Path] = {}
    for directory, cid in dirs:
        try:
            entries = sorted(os.scandir(directory), key=lambda e: e.name)
        except OSError:
            continue
        folder = names.get(cid, directory.name) if cid is not None else None
        journal_key = (file_registry._key(journal_name(folder), fold)
                       if folder is not None else None)
        digest_key = (file_registry._key(combined_summary_name(folder), fold)
                      if folder is not None else None)
        recap_prefix = f"{folder} Recap \u2014 " if folder is not None else None
        dir_key = file_registry._key(str(_resolved_dir(directory)), fold)
        for entry in entries:
            name = entry.name
            if name.startswith(TEMP_PREFIX) or not name.endswith(".md"):
                continue
            if name.endswith(".summary.md"):
                continue
            try:
                if not entry.is_file():
                    continue
            except OSError:
                continue
            if journal_key is not None and file_registry._key(name, fold) == journal_key:
                continue
            # A campaign's combined summary and recaps are not sessions, even
            # before they are registered (a crash between write and register).
            if digest_key is not None and file_registry._key(name, fold) == digest_key:
                continue
            if recap_prefix is not None and name.startswith(recap_prefix):
                continue
            path = Path(entry.path)
            if _registered_campaign_file(path, registered_campaign_files):
                continue
            found.setdefault((dir_key, nfc(path.stem)), path)
    return found


def _campaign_states(conn: sqlite3.Connection) -> dict[int, tuple]:
    """Each campaign's folder state, compared before and after reconcile's
    write lock: ``(folder, folder_pending, folder_claimed, root_path,
    subfolder, root_move_pending)``."""
    return {
        r["id"]: (r["folder"], r["folder_pending"], bool(r["folder_claimed"]),
                  r["root_path"], r["subfolder"], bool(r["root_move_pending"]))
        for r in conn.execute(
            "SELECT id, folder, folder_pending, folder_claimed, root_path, subfolder, "
            "root_move_pending FROM campaigns")
    }


@dataclass(frozen=True)
class _Scan:
    """What reconcile read from the disk and the database before its write
    transaction. A *key* is ``(directory key, NFC stem)``."""

    output: Path
    data_dir: Optional[Path]
    now: str
    fold: bool  # the output root ignores case
    dirs: list[tuple[Path, Optional[int]]]  # scanned directory, campaign id
    campaigns: dict[int, tuple]  # _campaign_states()
    # Mid-rename, mid root move, or a campaign root that isn't there: none of
    # these campaigns' sessions is matched or flagged missing this pass.
    pending_cids: set[int]
    files: dict[tuple[str, str], Path]  # every transcript .md on disk
    registered: dict[int, Path]  # transcript id -> its registered .md
    rows: dict[tuple[str, str], dict]  # transcripts by identity
    stats: dict[tuple[str, str], tuple[int, int]]  # files with no row: (size, mtime_ns)

    def campaign_of(self, dir_key: str) -> Optional[int]:
        """The campaign whose scanned folder has ``dir_key``."""
        return next((cid for path, cid in self.dirs if _dir_key(path, self.fold) == dir_key), None)


def _scan(output: Path, data_dir: Optional[Path]) -> _Scan:
    """Read the disk and the registry. Writes nothing."""
    fold = is_case_insensitive(output)
    dirs = transcript_dirs(data_dir=data_dir, output_dir=output)
    with db.connection(data_dir) as conn:
        campaigns = _campaign_states(conn)
        names = folder_names(conn)
        roots = file_registry.roots(conn, data_dir=data_dir, output_dir=output)
        registered_campaign_files = {
            _path_key(roots.path(r["root"], r["rel_path"]))
            for r in conn.execute(
                "SELECT root, rel_path FROM files WHERE campaign_id IS NOT NULL")
        }
    pending_cids = {cid for cid, state in campaigns.items()
                    if state[1] is not None or state[5]
                    or not campaign_paths.root_available(state[3])}
    files = _transcript_files(dirs, names, fold, registered_campaign_files)
    now = db.now_utc()
    with db.connection(data_dir) as conn:
        transcripts = [dict(r) for r in conn.execute(
            "SELECT id, stem, campaign_id, missing_since FROM transcripts")]
        registered = {
            r["transcript_id"]: roots.path(r["root"], r["rel_path"])
            for r in conn.execute(
                "SELECT transcript_id, root, rel_path FROM files WHERE kind = 'transcript'")
        }
    rows = _rows_by_identity(transcripts, registered, campaigns, pending_cids,
                             dirs, output, fold)
    # Stat unregistered files before the write transaction.
    stats: dict[tuple[str, str], tuple[int, int]] = {}
    for key, md in files.items():
        if key in rows:
            continue
        try:
            st = md.stat()
        except OSError:
            continue
        stats[key] = (st.st_size, st.st_mtime_ns)
    return _Scan(output=output, data_dir=data_dir, now=now, fold=fold, dirs=dirs,
                 campaigns=campaigns, pending_cids=pending_cids, files=files,
                 registered=registered, rows=rows, stats=stats)


def _rows_by_identity(transcripts: list[dict], registered: dict[int, Path],
                      campaigns: dict[int, tuple], pending_cids: set[int],
                      dirs: list[tuple[Path, Optional[int]]], output: Path,
                      fold: bool) -> dict[tuple[str, str], dict]:
    """Transcript rows keyed by where their ``.md`` is.

    That is the registered ``.md`` when there is one (a misplaced session keeps
    the location it actually has), else the location the row's campaign expects.
    """
    scanned = {_dir_key(path, fold): path for path, _cid in dirs}

    def expected_dir(cid: Optional[int]) -> Path:
        state = campaigns.get(cid) if cid is not None else None
        if state is None:
            return output
        # A folder that isn't scanned (unclaimed or missing) keeps its plain
        # path, which never matches a scanned file.
        plain = campaign_paths.folder_path(output, state[0], state[3], state[4])
        return scanned.get(_dir_key(plain, fold), plain)

    rows: dict[tuple[str, str], dict] = {}
    for t in transcripts:
        if t["campaign_id"] in pending_cids:
            continue  # neither of its directories is scanned
        path = registered.get(t["id"])
        if path is not None:
            key = (_dir_key(path.parent, fold), nfc(path.stem))
        else:
            key = (_dir_key(expected_dir(t["campaign_id"]), fold), nfc(t["stem"]))
        rows.setdefault(key, t)
    return rows


@contextmanager
def _savepoint(conn: sqlite3.Connection) -> Iterator[None]:
    """Undo one file's changes, not the whole pass, when a name is taken.
    The ``IntegrityError`` is re-raised."""
    conn.execute("SAVEPOINT reconcile_file")
    try:
        yield
    except sqlite3.IntegrityError:
        conn.execute("ROLLBACK TO reconcile_file")
        conn.execute("RELEASE reconcile_file")
        raise
    conn.execute("RELEASE reconcile_file")


@dataclass(frozen=True)
class _Move:
    """A transcript whose companion files must follow it after the commit."""

    transcript_id: int
    old_stem: str
    new_stem: str
    old_dir: Path
    new_dir: Path


class _Pass:
    """One reconcile pass over a :class:`_Scan`, inside its write transaction.

    Each file is offered to the steps in :meth:`run` in order; the first that
    accounts for it wins. A file no step takes stays unclaimed.
    """

    def __init__(self, conn: sqlite3.Connection, scan: _Scan, counts: dict[str, int]) -> None:
        self.conn = conn
        self.scan = scan
        self.counts = counts
        self.moves: list[_Move] = []
        self.matched: set[int] = set()  # transcripts with a file this pass
        fold = scan.fold
        self.missing_by_case = {
            (k[0], file_registry._key(k[1], fold)): k for k in scan.rows if k not in scan.files
        } if fold else {}
        # Covers rows _rows_by_identity skipped: a mid-rename campaign's
        # misplaced sessions sit in the root.
        self.registered_keys = {
            (_dir_key(p.parent, fold), nfc(p.stem)) for p in scan.registered.values()}
        self.same_stats = Counter(scan.stats.values())

    def run(self) -> None:
        for key, md in self.scan.files.items():
            row = self.scan.rows.get(key)
            if row is not None:
                self._present(row, key[1])
            elif self._case_rename(key, md):
                pass
            elif key in self.registered_keys:
                pass  # already some row's `.md`: never a new session
            elif not self._moved(key, md) and not self._returned(key, md):
                self._new(key)
        self._flag_missing()

    def _present(self, row: dict, stem: str) -> None:
        """The row's own file. The registry wins when the name and the file
        disagree: the file's basename is the stem, unless that name is taken."""
        self.matched.add(row["id"])
        if stem != nfc(row["stem"]):
            try:
                with _savepoint(self.conn):
                    self.conn.execute("UPDATE transcripts SET stem = ?, missing_since = NULL "
                                      "WHERE id = ?", (stem, row["id"]))
                    mark_stale(self.conn, [row["id"]])
            except sqlite3.IntegrityError:
                return
            self.counts["renamed"] += 1
        elif row["missing_since"] is not None:
            self.conn.execute("UPDATE transcripts SET missing_since = NULL WHERE id = ?",
                              (row["id"],))
            self.counts["restored"] += 1

    def _case_rename(self, key: tuple[str, str], md: Path) -> bool:
        """A missing row's file under a name that differs only in case."""
        if not self.scan.fold:
            return False
        twin_key = self.missing_by_case.pop((key[0], file_registry._key(key[1], True)), None)
        if twin_key is None:
            return False
        twin = self.scan.rows[twin_key]
        old_md = self.scan.registered.get(twin["id"])
        try:
            with _savepoint(self.conn):
                self.conn.execute(
                    "UPDATE transcripts SET stem = ?, missing_since = NULL WHERE id = ?",
                    (key[1], twin["id"]))
                mark_stale(self.conn, [twin["id"]])
                _point_transcript_row(self.conn, twin["id"], md, self.scan.data_dir,
                                      self.scan.output)
        except sqlite3.IntegrityError:
            return True  # the name is taken: unclaimed
        self._renamed(twin["id"], twin["stem"], key[1],
                      old_md.parent if old_md is not None else md.parent, md.parent)
        return True

    def _moved(self, key: tuple[str, str], md: Path) -> bool:
        """A missing row's file, renamed or moved outside wisper."""
        stats = self.scan.stats.get(key)
        if stats is None or self.same_stats[stats] != 1:
            return False
        match = _match_renamed(self.conn, md, key[1], stats, self.scan)
        if match is None:
            return False
        tid, old_stem, old_dir = match
        self._renamed(tid, old_stem, key[1], old_dir, md.parent)
        return True

    def _returned(self, key: tuple[str, str], md: Path) -> bool:
        """The directory's campaign already has a row by this name. If that
        row's own ``.md`` is gone, this file is it."""
        same = _stem_row(self.conn, self.scan.campaign_of(key[0]), key[1])
        if same is None:
            return False
        tid = same[0]
        other = self.scan.registered.get(tid)
        if other is not None and other.is_file():
            return True  # that session is misplaced, and this is another file: unclaimed
        try:
            with _savepoint(self.conn):
                self.conn.execute("UPDATE transcripts SET missing_since = NULL WHERE id = ?",
                                  (tid,))
                _point_transcript_row(self.conn, tid, md, self.scan.data_dir, self.scan.output)
        except sqlite3.IntegrityError:
            return True
        if other is not None and _dir_key(other.parent, self.scan.fold) != key[0]:
            self.moves.append(_Move(tid, key[1], key[1], other.parent, md.parent))
        self.matched.add(tid)
        self.counts["restored"] += 1
        return True

    def _new(self, key: tuple[str, str]) -> None:
        """A new session, unless its campaign already has a row by that name."""
        try:
            with _savepoint(self.conn):
                ensure_row(self.conn, key[1], self.scan.output,
                           campaign_id=self.scan.campaign_of(key[0]))
        except sqlite3.IntegrityError:
            return
        self.counts["added"] += 1

    def _flag_missing(self) -> None:
        for key, row in self.scan.rows.items():
            if row["id"] in self.matched or key in self.scan.files:
                continue
            if row["missing_since"] is None:
                self.conn.execute("UPDATE transcripts SET missing_since = ? WHERE id = ?",
                                  (self.scan.now, row["id"]))
                self.counts["missing"] += 1

    def _renamed(self, tid: int, old_stem: str, new_stem: str, old_dir: Path,
                 new_dir: Path) -> None:
        self.moves.append(_Move(tid, old_stem, new_stem, old_dir, new_dir))
        self.matched.add(tid)
        self.counts["renamed"] += 1


def _sweep_temp_files(dirs: list[tuple[Path, Optional[int]]]) -> int:
    """Delete atomic-write temp files a crash left behind. Returns how many."""
    swept = 0
    cutoff = time.time() - _TEMP_MAX_AGE_S
    for directory, _cid in dirs:
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.name.startswith(TEMP_PREFIX) and entry.stat().st_mtime < cutoff:
                    Path(entry.path).unlink()
                    swept += 1
            except OSError:
                pass
    return swept


def _move_companions(moves: list[_Move], scan: _Scan) -> None:
    for m in moves:
        moved_dir = _dir_key(m.old_dir, scan.fold) != _dir_key(m.new_dir, scan.fold)
        kept = rename_companions(m.transcript_id, m.old_stem, m.new_stem, src_dir=m.old_dir,
                                 dst_dir=m.new_dir if moved_dir else None,
                                 output_dir=scan.output, data_dir=scan.data_dir)
        if kept:
            log.warning("%d file(s) of %r kept their old names: a file with the new name exists",
                        len(kept), m.new_stem)


def reconcile(output_dir: Optional[Path] = None, data_dir: Optional[Path] = None,
              *, sweep: bool = False,
              sync: Literal["always", "throttled", "never"] = "always",
              blocking: bool = True) -> dict[str, int]:
    """Bring the registry in line with the ``.md`` files in the output root and
    each claimed campaign folder.

    - An unregistered ``.md`` gets a row in the folder's campaign.
    - A row whose ``.md`` is gone is flagged ``missing_since`` but kept, with
      its campaign position and companions: the file may come back (a sync,
      an unmounted drive). A reappearing file clears the flag.
    - On a case-insensitive filesystem, a ``.md`` whose name differs from a
      missing row's only in case renames that row, keeping its links.
    - An unregistered ``.md`` whose size and modified time equal those the
      registry last saw for exactly one row with no ``.md`` on disk is that
      transcript moved or renamed: the row takes the new stem and campaign.
    - A file whose target ``(campaign, stem)`` is already taken by a different
      present row, or a second file for a row whose own ``.md`` is registered
      elsewhere, is left unclaimed.

    Rows are never deleted here. A moved or renamed transcript's companion
    files follow it after the transaction commits. With ``sweep`` (server
    startup), also rename back sessions an interrupted Overwrite set aside
    (:func:`transcript_moves.restore_set_aside`) and delete stale atomic-write temp files from every scanned
    directory; files with no transcript are never deleted, only listed
    (:func:`needs_attention`). Only cheap work: no file is parsed.

    ``LOCATION_LOCK`` covers the scan and the write. With ``blocking=False``
    (page loads) the whole reconcile is skipped when it's held; startup and
    the CLI block. After the transaction closes, it moves companions, syncs
    the file registry (:func:`file_registry.sync`), then checks search
    freshness. A sync runs on every call with ``"always"``, at most every 30 s
    per directory pair with ``"throttled"``, never with ``"never"``.
    """
    output = Path(output_dir) if output_dir is not None else get_output_root()
    counts = {"added": 0, "missing": 0, "restored": 0, "renamed": 0, "swept": 0}
    if not output.is_dir():
        return counts  # output root absent: unavailable, never "deleted"
    if not LOCATION_LOCK.acquire(blocking=blocking):
        return counts
    try:
        if sweep:
            restore_set_aside(data_dir, output)
        scan = _scan(output, data_dir)
        with db.transaction(data_dir) as conn:
            # Another process may have renamed a folder or moved a root since
            # the scan: skip this pass rather than match or flag against it.
            if _campaign_states(conn) != scan.campaigns:
                return counts
            changes = _Pass(conn, scan, counts)
            changes.run()
    finally:
        LOCATION_LOCK.release()

    if sweep:
        counts["swept"] = _sweep_temp_files(scan.dirs)
    _move_companions(changes.moves, scan)
    if sync == "always":
        file_registry.sync(output, data_dir)
    elif sync == "throttled":
        file_registry.sync_if_due(output, data_dir, force=bool(changes.moves))
    if any(counts.values()):
        log.info("Transcript reconcile: %s", counts)
    # Files edited outside wisper get reindexed; new ones get their first index.
    try:
        check_freshness(output, data_dir)
    except Exception:
        log.warning("Search freshness check failed", exc_info=True)
    if counts["added"] or counts["renamed"] or counts["restored"]:
        request_backfill()
    return counts


def _match_renamed(conn: sqlite3.Connection, md: Path, stem: str, stats: tuple[int, int],
                   scan: _Scan) -> Optional[tuple[int, str, Path]]:
    """The transcript ``md`` is the moved/renamed file of, if provably one.

    ``stats`` is the file's size and modified time, which the caller has checked
    no other unregistered file shares. Provable means exactly one row with no
    ``.md`` on disk last saw those stats. On a match the row takes the stem and
    the scanned directory's campaign, its ``transcript`` file row is re-pointed,
    and ``(id, old_stem, old_dir)`` is returned; a target name another present row already holds, or any
    integrity failure, leaves the file unclaimed (returns None).
    """
    fold, output, data_dir = scan.fold, scan.output, scan.data_dir
    new_dir_key = _dir_key(md.parent, fold)
    candidates: list[sqlite3.Row] = []
    for r in conn.execute(
        "SELECT t.id, t.stem, t.campaign_id, f.size, f.mtime_ns FROM transcripts t "
        "JOIN files f ON f.transcript_id = t.id AND f.kind = 'transcript' "
        "WHERE f.size IS NOT NULL AND f.mtime_ns IS NOT NULL"
    ):
        if (r["size"], r["mtime_ns"]) != stats:
            continue
        if r["campaign_id"] in scan.pending_cids:
            return None  # its folder is offline or moving, so its .md may well exist
        old_md = scan.registered.get(r["id"])
        if old_md is not None and (_dir_key(old_md.parent, fold), nfc(old_md.stem)) in scan.files:
            continue  # it still has an .md on disk
        candidates.append(r)
    if len(candidates) != 1:
        return None
    cand = candidates[0]
    tid = cand["id"]

    # A rename within one directory keeps the transcript's campaign; only a
    # different directory moves it.
    old_md = scan.registered.get(tid)
    old_dir = old_md.parent if old_md is not None else output
    same_dir = _dir_key(old_dir, fold) == new_dir_key
    effective_cid = cand["campaign_id"] if same_dir else scan.campaign_of(new_dir_key)

    # Target taken: another row of the target campaign holds the name
    # (casefolded where the filesystem ignores case), present or not.
    want = file_registry._key(stem, fold)
    if effective_cid is None:
        others = conn.execute(
            "SELECT id, stem FROM transcripts WHERE id <> ? AND campaign_id IS NULL", (tid,))
    else:
        others = conn.execute(
            "SELECT id, stem FROM transcripts WHERE id <> ? AND campaign_id = ?",
            (tid, effective_cid))
    if any(file_registry._key(nfc(o["stem"]), fold) == want for o in others):
        return None
    owner = file_registry.Owner("transcript", tid)
    file_row = file_registry.file_for(owner, "transcript", conn=conn,
                                      data_dir=data_dir, output_dir=output)
    try:
        with _savepoint(conn):  # a failure undoes the re-point too
            if file_row is not None:
                file_registry.repoint(file_row, md, conn=conn, data_dir=data_dir, output_dir=output)
            conn.execute(
                "UPDATE transcripts SET stem = ?, campaign_id = ?, missing_since = NULL, "
                "position = CASE WHEN ? IS NULL THEN NULL "
                "WHEN campaign_id = ? THEN position "
                "ELSE (SELECT coalesce(max(position), -1) + 1 FROM transcripts WHERE campaign_id = ?) END "
                "WHERE id = ?",
                (stem, effective_cid, effective_cid, effective_cid, effective_cid, tid),
            )
    except sqlite3.IntegrityError:
        log.warning("Could not match %s to a missing transcript", md.name, exc_info=True)
        return None
    return tid, cand["stem"], old_dir
