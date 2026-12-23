"""Renaming a campaign: display name, slug, folder, and documents."""
from __future__ import annotations

import logging
import os
import sqlite3
from pathlib import Path
from typing import Optional

from . import db
from .campaign_folders import (
    RenameOutcome,
    _active_jobs,
    _rename_digests,
    _rename_journal,
    check_available,
    finish_folder_rename,
    taken_by_campaign,
)
from .campaign_paths import (
    _fold,
    combined_summary_name,
    folder_name,
    folder_path,
    journal_name,
    root_available,
)
from .config import get_output_root

log = logging.getLogger(__name__)


def rename_campaign(slug: str, new_display_name: str, *, data_dir: Optional[Path] = None,
                    output_dir: Optional[Path] = None) -> RenameOutcome:
    """Rename a campaign: display name, slug, folder, and journal file.

    The display name and slug change with the row; a claimed folder moves on
    disk first and the row's ``folder`` changes after (``folder_pending``
    carries it across a crash). An unclaimed campaign changes only in the
    database. A legacy journal's data-dir directory follows the slug change.
    Raises ``KeyError`` for an unknown slug; every refusal is returned as a
    status from the campaign table.
    """
    from .campaign_manager import _integrity_code, _make_slug, _validate_campaign_slug

    safe = _validate_campaign_slug(slug)
    if safe is None:
        return RenameOutcome("invalid")
    display = new_display_name.strip()
    new_slug = _make_slug(display) if display else ""
    if not display or not new_slug:
        return RenameOutcome("invalid")

    output = Path(output_dir) if output_dir is not None else get_output_root()
    with db.connection(data_dir) as conn:
        row = conn.execute(
            "SELECT id, folder, folder_pending, root_path, subfolder, root_move_pending "
            "FROM campaigns WHERE slug = ?", (safe,)
        ).fetchone()
    if row is None:
        raise KeyError(f"Campaign {safe!r} not found")
    cid = row["id"]
    # A campaign root: the directory (``<root>/<subfolder>``) never moves on a
    # rename; only the documents named after the folder do. Refused while the
    # root is offline or moving, so those names can't drift from the row.
    external = bool(row["root_path"])
    if row["root_move_pending"]:
        return RenameOutcome("pending")
    if external and not root_available(row["root_path"]):
        return RenameOutcome("unavailable")

    # An earlier rename still pending: finish it first, never overwrite it.
    if row["folder_pending"] is not None:
        if not finish_folder_rename(cid, data_dir=data_dir, output_dir=output):
            return RenameOutcome("pending", safe)

    new_folder = folder_name(display)
    with db.connection(data_dir) as conn:
        if conn.execute("SELECT 1 FROM campaigns WHERE slug = ? AND id <> ?",
                        (new_slug, cid)).fetchone():
            return RenameOutcome("slug_taken")
        if external:
            # No directory under the output root is involved: only another
            # campaign's name can clash.
            code = "taken" if taken_by_campaign(conn, new_folder, exclude_id=cid) else None
        else:
            code = check_available(new_folder, conn, output_dir=output, exclude_id=cid)
    if code is not None:
        return RenameOutcome(code)

    legacy_dir: Optional[Path] = None
    legacy_target: Optional[Path] = None
    if new_slug != safe:
        from .journal import adopt_legacy_journal, sync_journal
        from .journal_files import _pending_path, legacy_journal_path
        adopt_legacy_journal(safe, data_dir, output)
        sync_journal(safe, data_dir)
        legacy = legacy_journal_path(safe, data_dir)
        if legacy.is_file() or _pending_path(legacy).is_file():
            legacy_dir = legacy.parent
            legacy_target = legacy_dir.parent / new_slug
            if legacy_target.exists():
                return RenameOutcome("legacy_journal")
            try:
                os.replace(legacy_dir, legacy_target)
            except OSError as exc:
                log.warning("Could not move the legacy journal %s: %s", legacy_dir, exc)
                return RenameOutcome("legacy_journal")

    status = "retry"
    try:
        for _attempt in range(2):
            try:
                status = _rename_attempt(cid, safe, display, new_slug, new_folder, data_dir)
            except sqlite3.IntegrityError as exc:
                status = _integrity_code(exc)
                break
            if status != "retry":
                break
        if status == "retry":
            # A claim changed twice under us; re-read rather than guess.
            with db.connection(data_dir) as conn:
                r = conn.execute(
                    "SELECT slug, folder_pending FROM campaigns WHERE id = ?", (cid,)
                ).fetchone()
            if r is None:
                raise KeyError(f"Campaign {cid} not found")
            if r["slug"] == new_slug:
                status = "renamed"
            elif r["folder_pending"] is not None:
                status = "pending"
            else:
                status = "busy"
        if status == "pending" and finish_folder_rename(
                cid, data_dir=data_dir, output_dir=output):
            status = "renamed"
        if status == "renamed" and external and new_folder != row["folder"]:
            directory = folder_path(output, new_folder, row["root_path"], row["subfolder"])
            _rename_journal(cid, output, row["folder"], new_folder, data_dir, directory)
            _rename_digests(cid, output, row["folder"], new_folder, data_dir, directory)
    except BaseException:
        _legacy_back(legacy_dir, legacy_target)
        raise
    if status not in ("renamed", "pending"):
        _legacy_back(legacy_dir, legacy_target)
        return RenameOutcome(status)
    return RenameOutcome(status, new_slug)


def _legacy_back(legacy_dir: Optional[Path], legacy_target: Optional[Path]) -> None:
    if legacy_dir is None or legacy_target is None:
        return
    try:
        os.replace(legacy_target, legacy_dir)
    except OSError as exc:
        log.error("Could not move the legacy journal %s back: %s", legacy_target, exc)


def _rename_attempt(cid: int, slug: str, display: str, new_slug: str, new_folder: str,
                    data_dir: Optional[Path]) -> str:
    """One compare-and-swap rename attempt; ``retry`` when the row changed under it."""
    with db.transaction(data_dir) as conn:
        r = conn.execute(
            "SELECT folder, folder_pending, folder_claimed, root_path, root_move_pending "
            "FROM campaigns WHERE id = ?",
            (cid,),
        ).fetchone()
        if r is None:
            raise KeyError(f"Campaign {cid} not found")
        if r["folder_pending"] is not None or r["root_move_pending"]:
            return "pending"
        claimed = bool(r["folder_claimed"])
        if _active_jobs(conn, cid, slug):
            return "busy"
        if conn.execute("SELECT 1 FROM campaigns WHERE slug = ? AND id <> ?",
                        (new_slug, cid)).fetchone():
            return "slug_taken"
        if taken_by_campaign(conn, new_folder, exclude_id=cid):
            return "taken"
        reserved = {_fold(journal_name(new_folder)[:-len(".md")]),
                    _fold(combined_summary_name(new_folder)[:-len(".md")])}
        if any(_fold(s[0]) in reserved for s in conn.execute(
                "SELECT stem FROM transcripts WHERE campaign_id = ?", (cid,))):
            return "reserved"
        if r["root_path"]:
            # A campaign root: no directory moves, so the name commits now.
            cur = conn.execute(
                "UPDATE campaigns SET display_name = ?, slug = ?, folder = ? "
                "WHERE id = ? AND folder_pending IS NULL AND root_move_pending = 0 "
                "AND root_path IS NOT NULL",
                (display, new_slug, new_folder, cid),
            )
            return "renamed" if cur.rowcount == 1 else "retry"
        pending_folder = (new_folder if claimed and new_folder != r["folder"]
                          else None)
        if claimed:
            cur = conn.execute(
                "UPDATE campaigns SET display_name = ?, slug = ?, folder_pending = ? "
                "WHERE id = ? AND folder_pending IS NULL AND folder_claimed = 1",
                (display, new_slug, pending_folder, cid),
            )
        else:
            cur = conn.execute(
                "UPDATE campaigns SET display_name = ?, slug = ?, folder = ? "
                "WHERE id = ? AND folder_pending IS NULL AND folder_claimed = 0",
                (display, new_slug, new_folder, cid),
            )
        if cur.rowcount == 0:
            return "retry"
        return "pending" if pending_folder is not None else "renamed"


def finish_pending_renames(data_dir: Optional[Path] = None) -> None:
    """Finish every campaign's pending folder rename. Never raises, never loops.

    Startup calls this before reconcile. A rename that can't finish (a locked
    folder, an absent output root, a job) logs and stays pending for Needs
    attention; the next startup or Retry finishes it. A pending campaign root
    move is finished or rolled back here too
    (``campaign_roots.finish_pending_root_moves``).
    """
    from .campaign_roots import finish_pending_root_moves

    try:
        with db.connection(data_dir) as conn:
            ids = [r[0] for r in conn.execute(
                "SELECT id FROM campaigns WHERE folder_pending IS NOT NULL ORDER BY id")]
    except sqlite3.Error:
        log.warning("Could not list campaigns with a pending rename", exc_info=True)
        return
    for campaign_id in ids:
        try:
            finish_folder_rename(campaign_id, data_dir=data_dir)
        except Exception:
            log.exception("Could not finish the folder rename for campaign %s", campaign_id)
    finish_pending_root_moves(data_dir)
