"""Bringing the transcript registry in line with the files on disk."""
from __future__ import annotations

import logging
import os
import sqlite3
import time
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
from .transcript_moves import rename_companions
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
    startup), also delete stale atomic-write temp files from every scanned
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
        # The scanned directory named by a campaign, resolved; a campaign
        # whose folder isn't scanned (unclaimed or missing) gets its plain
        # folder path, which never matches a scanned file.
        dir_paths = {_dir_key(path, fold): path for path, _cid in dirs}
        # Mid-rename, mid root move, or a campaign root that isn't there:
        # none of its sessions is matched or flagged missing this pass.
        pending_cids = {cid for cid, state in campaigns.items()
                        if state[1] is not None or state[5]
                        or not campaign_paths.root_available(state[3])}
        files = _transcript_files(dirs, names, fold, registered_campaign_files)
        now = db.now_utc()

        def identity_dir(cid: Optional[int]) -> Path:
            if cid is None:
                return output
            state = campaigns.get(cid)
            if state is None:
                return output
            plain = campaign_paths.folder_path(output, state[0], state[3], state[4])
            scanned = dir_paths.get(_dir_key(plain, fold))
            return scanned if scanned is not None else plain

        with db.connection(data_dir) as conn:
            transcripts = [dict(r) for r in conn.execute(
                "SELECT id, stem, campaign_id, missing_since FROM transcripts")]
            registered = {
                r["transcript_id"]: roots.path(r["root"], r["rel_path"])
                for r in conn.execute(
                    "SELECT transcript_id, root, rel_path FROM files WHERE kind = 'transcript'")
            }
        # A row's identity is its registered `.md` when it has one (a
        # misplaced session keeps the location it actually has), else the
        # location its campaign assignment expects. Keyed by resolved dir
        # and NFC stem.
        rows: dict[tuple[str, str], dict] = {}
        for t in transcripts:
            if t["campaign_id"] in pending_cids:
                continue  # mid-rename: neither directory is scanned
            path = registered.get(t["id"])
            if path is not None:
                key = (_dir_key(path.parent, fold), nfc(path.stem))
            else:
                key = (_dir_key(identity_dir(t["campaign_id"]), fold), nfc(t["stem"]))
            rows.setdefault(key, t)

        # Stat unregistered files before the write transaction.
        new_by_stat: dict[tuple[int, int], list[tuple[str, str]]] = {}
        stat_of: dict[tuple[str, str], tuple[int, int]] = {}
        matched_tids: set[int] = set()
        for key, md in files.items():
            if key in rows:
                continue
            try:
                st = md.stat()
            except OSError:
                continue
            stat_of[key] = (st.st_size, st.st_mtime_ns)
            new_by_stat.setdefault(stat_of[key], []).append(key)

        def campaign_of_dir(key: tuple[str, str]) -> Optional[int]:
            for path, cid in dirs:
                if _dir_key(path, fold) == key[0]:
                    return cid
            return None

        pending_moves: list[tuple[int, str, str, Path, Path]] = []
        with db.transaction(data_dir) as conn:
            # Another process may have renamed a folder or moved a root
            # between our scan and now; skip this pass so no row is matched or
            # flagged against it.
            if _campaign_states(conn) != campaigns:
                return counts

            missing_by_case = {
                (k[0], file_registry._key(k[1], fold)): k
                for k in rows if k not in files
            } if fold else {}

            # A registered `.md` is never a new session, whatever its row's
            # campaign (a mid-rename campaign's misplaced sessions sit in the
            # root). The path map covers rows whose identity dir we skipped.
            registered_path_keys = {
                (_dir_key(p.parent, fold), nfc(p.stem)) for p in registered.values()
            }

            def registered_md(tid: int) -> Optional[Path]:
                return registered.get(tid)

            for key, md in files.items():
                # A row whose registered .md is this file is that row: a
                # misplaced session, or a session whose campaign is unclaimed.
                existing = rows.get(key)
                if existing is not None:
                    matched_tids.add(existing["id"])
                    # The registry wins on a name/file disagreement: the file's
                    # basename is the stem, unless that name is taken.
                    if key[1] != nfc(existing["stem"]):
                        try:
                            conn.execute("SAVEPOINT rename")
                            conn.execute("UPDATE transcripts SET stem = ?, missing_since = NULL "
                                         "WHERE id = ?", (key[1], existing["id"]))
                            mark_stale(conn, [existing["id"]])
                            conn.execute("RELEASE rename")
                            counts["renamed"] += 1
                        except sqlite3.IntegrityError:
                            conn.execute("ROLLBACK TO rename")
                            conn.execute("RELEASE rename")
                    elif existing["missing_since"] is not None:
                        conn.execute("UPDATE transcripts SET missing_since = NULL WHERE id = ?",
                                     (existing["id"],))
                        counts["restored"] += 1
                    continue

                claimed_key = key in registered_path_keys
                twin_key = missing_by_case.pop((key[0], file_registry._key(key[1], fold)), None) if fold else None
                if twin_key is not None:
                    twin = rows[twin_key]
                    old_path = registered_md(twin["id"]) or (md.parent / f"{twin['stem']}.md")
                    try:
                        conn.execute("SAVEPOINT m")
                        conn.execute(
                            "UPDATE transcripts SET stem = ?, missing_since = NULL WHERE id = ?",
                            (key[1], twin["id"]))
                        mark_stale(conn, [twin["id"]])
                        _point_transcript_row(conn, twin["id"], md, data_dir, output)
                        conn.execute("RELEASE m")
                    except sqlite3.IntegrityError:
                        conn.execute("ROLLBACK TO m")
                        conn.execute("RELEASE m")
                        continue
                    pending_moves.append((twin["id"], twin["stem"], key[1],
                                          old_path.parent, md.parent))
                    matched_tids.add(twin["id"])
                    counts["renamed"] += 1
                    continue

                if claimed_key:
                    continue  # already some row's `.md`: never a new session
                cid = campaign_of_dir(key)
                matched = _match_renamed(conn, md, key[1], stat_of.get(key),
                                         new_by_stat, registered, files, dirs, output, fold, data_dir)
                if matched is not None:
                    tid, old_stem, old_dir = matched
                    pending_moves.append((tid, old_stem, key[1], old_dir, md.parent))
                    matched_tids.add(tid)
                    counts["renamed"] += 1
                    continue
                same = _stem_row(conn, cid, key[1])
                if same is not None:
                    other = registered_md(same[0])
                    if other is not None and other.is_file():
                        continue  # a misplaced session's newcomer: unclaimed
                    # The row's .md is gone from where it was: this file is it.
                    try:
                        conn.execute("SAVEPOINT claim")
                        conn.execute("UPDATE transcripts SET missing_since = NULL WHERE id = ?",
                                     (same[0],))
                        _point_transcript_row(conn, same[0], md, data_dir, output)
                        conn.execute("RELEASE claim")
                    except sqlite3.IntegrityError:
                        conn.execute("ROLLBACK TO claim")
                        conn.execute("RELEASE claim")
                        continue
                    if other is not None and _dir_key(other.parent, fold) != key[0]:
                        pending_moves.append((same[0], key[1], key[1], other.parent, md.parent))
                    matched_tids.add(same[0])
                    counts["restored"] += 1
                    continue
                try:
                    conn.execute("SAVEPOINT ins")
                    ensure_row(conn, key[1], output, campaign_id=cid)
                    conn.execute("RELEASE ins")
                    counts["added"] += 1
                except sqlite3.IntegrityError:
                    conn.execute("ROLLBACK TO ins")
                    conn.execute("RELEASE ins")
                    # A row of this campaign already holds the name (a missing
                    # session, or one this pass didn't match): the file is
                    # unclaimed rather than a second row.
                    continue

            for key, row in rows.items():
                if row["id"] in matched_tids or key in files:
                    continue
                if row["campaign_id"] in pending_cids:
                    continue
                if row["missing_since"] is None:
                    conn.execute("UPDATE transcripts SET missing_since = ? WHERE id = ?",
                                 (now, row["id"]))
                    counts["missing"] += 1
    finally:
        LOCATION_LOCK.release()

    if sweep:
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
                        counts["swept"] += 1
                except OSError:
                    pass
    for tid, old_stem, new_stem, old_dir, new_dir in pending_moves:
        dst = new_dir if _dir_key(old_dir, fold) != _dir_key(new_dir, fold) else None
        kept = rename_companions(tid, old_stem, new_stem, src_dir=old_dir, dst_dir=dst,
                                 output_dir=output, data_dir=data_dir)
        if kept:
            log.warning("%d file(s) of %r kept their old names: a file with the new name exists",
                        len(kept), new_stem)
    if sync == "always":
        file_registry.sync(output, data_dir)
    elif sync == "throttled":
        file_registry.sync_if_due(output, data_dir, force=bool(pending_moves))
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


def _match_renamed(conn: sqlite3.Connection, md: Path, stem: str,
                   key: Optional[tuple[int, int]],
                   new_by_stat: dict[tuple[int, int], list[tuple[str, str]]],
                   registered: dict[int, Path],
                   files: dict[tuple[str, str], Path],
                   dirs: list[tuple[Path, Optional[int]]],
                   output: Path, fold: bool, data_dir: Optional[Path],
                   ) -> Optional[tuple[int, str, Path]]:
    """The transcript ``md`` is the moved/renamed file of, if provably one.

    Provable means: no other unregistered file has the same size and modified
    time, and exactly one row with no ``.md`` on disk last saw those stats. On
    a match the row takes the stem and the scanned directory's campaign, its
    ``transcript`` file row is re-pointed, and ``(id, old_stem, old_dir)`` is
    returned; a target name another present row already holds, or any
    integrity failure, leaves the file unclaimed (returns None).
    """
    if key is None or len(new_by_stat.get(key, ())) != 1:
        return None
    new_dir_key = _dir_key(md.parent, fold)
    new_cid = next((cid for path, cid in dirs if _dir_key(path, fold) == new_dir_key), None)
    candidates: list[sqlite3.Row] = []
    for r in conn.execute(
        "SELECT t.id, t.stem, t.campaign_id, f.size, f.mtime_ns FROM transcripts t "
        "JOIN files f ON f.transcript_id = t.id AND f.kind = 'transcript' "
        "WHERE f.size IS NOT NULL AND f.mtime_ns IS NOT NULL"
    ):
        if (r["size"], r["mtime_ns"]) != key:
            continue
        old_md = registered.get(r["id"])
        if old_md is not None and (_dir_key(old_md.parent, fold), nfc(old_md.stem)) in files:
            continue  # it still has an .md on disk
        candidates.append(r)
    if len(candidates) != 1:
        return None
    cand = candidates[0]
    tid = cand["id"]

    # A rename within one directory keeps the transcript's campaign; only a
    # different directory moves it.
    old_md = registered.get(tid)
    old_dir = old_md.parent if old_md is not None else output
    same_dir = _dir_key(old_dir, fold) == new_dir_key
    effective_cid = cand["campaign_id"] if same_dir else new_cid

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
    try:  # SAVEPOINT so a failure undoes the re-point too
        conn.execute("SAVEPOINT move")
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
        conn.execute("RELEASE move")
    except sqlite3.IntegrityError:
        conn.execute("ROLLBACK TO move")
        conn.execute("RELEASE move")
        log.warning("Could not match %s to a missing transcript", md.name, exc_info=True)
        return None
    return tid, cand["stem"], old_dir
