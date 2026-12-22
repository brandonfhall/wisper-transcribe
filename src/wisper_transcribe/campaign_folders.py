"""Claiming a campaign's folder, and finishing a folder rename.

``campaign_paths`` decides where the folder is.

wisper owns a folder only once it has claimed it (``campaigns.folder_claimed``):
it created the folder, or found it absent or empty. An unclaimed folder is
never scanned, written to, or deleted from, because the output root (or a
campaign root) can be the user's vault. Outside the subfolder a campaign root
is never touched. The output root and a campaign root are never created here;
an absent one means "unavailable".
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import db
from .campaign_paths import (
    LOCATION_LOCK,
    FolderMissingError,
    FolderPendingError,
    FolderTakenError,
    RootUnavailableError,
    _document_kind,
    _fold,
    _is_wisper_journal,
    combined_summary_name,
    folder_name,
    folder_path,
    holds_only_wisper,
    inside,
    is_clutter,
    journal_name,
    recap_name,
)
from .config import get_output_root

log = logging.getLogger(__name__)


def unique_folder(display_name: str, conn: Optional[sqlite3.Connection] = None, *,
                  exclude_id: Optional[int] = None, data_dir: Optional[Path] = None) -> str:
    """``folder_name`` with a `` (2)``, `` (3)`` suffix until no other campaign's
    ``folder`` or ``folder_pending`` matches it, ignoring case."""
    def taken_set(c: sqlite3.Connection) -> set[str]:
        rows = c.execute(
            "SELECT folder, folder_pending FROM campaigns WHERE id IS NOT ?", (exclude_id,)
        ).fetchall()
        return {_fold(n) for r in rows for n in (r[0], r[1]) if n is not None}

    if conn is not None:
        taken = taken_set(conn)
    else:
        with db.connection(data_dir) as c:
            taken = taken_set(c)
    folder = folder_name(display_name)
    n = 2
    while _fold(folder) in taken:
        sfx = f" ({n})"
        folder = folder_name(display_name, room=80 - len(sfx),
                             byte_room=200 - len(sfx.encode())) + sfx
        n += 1
    return folder


def taken_by_campaign(conn: sqlite3.Connection, name: str, *,
                      exclude_id: Optional[int] = None) -> bool:
    """Whether another campaign's ``folder`` or ``folder_pending`` folds to ``name``.

    The database's NOCASE folds ASCII only, so the comparison casefolds in Python.
    The lookup goes through the unique index on ``folder`` and the scan is of the
    campaign table only, which is tiny.
    """
    want = _fold(name)
    rows = conn.execute(
        "SELECT folder, folder_pending FROM campaigns WHERE id IS NOT ?", (exclude_id,)
    )
    return any(other is not None and _fold(other) == want for row in rows for other in row)


def holds_only_documents(path: Path, folder: str) -> bool:
    """True when the folder holds only wisper's documents (a keep-files delete left it).

    An empty folder is not document-only: it was made by the user, so a campaign
    whose name matches it is refused.
    """
    try:
        nonempty = any(not is_clutter(n) for n in os.listdir(path))
    except OSError:
        return False
    return nonempty and holds_only_wisper(path, folder)


def folder_exists(name: str, *, output_dir: Optional[Path] = None,
                  exclude_folder: Optional[str] = None) -> bool:
    """Whether the output root holds an entry folding to ``name`` that wisper can't re-claim.

    An absent output root finds nothing: the folder is claimed later, on first
    write. ``exclude_folder`` is this campaign's current folder (a no-op rename).
    A directory holding only this campaign's own documents (a keep-files delete:
    the journal, combined summary, and recaps) is re-claimable.
    """
    want = _fold(name)
    if exclude_folder is not None and _fold(exclude_folder) == want:
        return False
    output = Path(output_dir) if output_dir is not None else get_output_root()
    if not output.is_dir():
        return False
    # The two-layer guard on the user-derived name (CWE-22); the loop then matches
    # a differently-cased on-disk entry, whose own name is not user input.
    if inside(output, name) is None:
        return False
    try:
        entries = list(os.scandir(output))
    except OSError:
        return False
    for entry in entries:
        if _fold(entry.name) != want:
            continue
        path = inside(output, entry.name)
        if path is None:
            continue
        if path.is_dir() and holds_only_documents(path, path.name):
            continue
        return True
    return False


def check_available(name: str, conn: Optional[sqlite3.Connection] = None, *,
                    output_dir: Optional[Path] = None,
                    exclude_id: Optional[int] = None) -> Optional[str]:
    """Why ``name`` can't be a campaign folder, or None when it can.

    ``taken`` when another campaign's ``folder`` or ``folder_pending`` folds to
    ``name``. ``folder_exists`` when an entry in the output root folds to
    ``name`` and isn't this campaign's current folder. An absent output root
    finds nothing on disk. A directory holding only this campaign's own
    documents (a keep-files delete) is available and is re-claimed.
    """
    def run(c: sqlite3.Connection) -> Optional[str]:
        if taken_by_campaign(c, name, exclude_id=exclude_id):
            return "taken"
        current = None
        if exclude_id is not None:
            row = c.execute("SELECT folder FROM campaigns WHERE id = ?", (exclude_id,)).fetchone()
            current = row[0] if row is not None else None
        if folder_exists(name, output_dir=output_dir, exclude_folder=current):
            return "folder_exists"
        return None

    if conn is not None:
        return run(conn)
    with db.connection() as c:
        return run(c)


# ---------------------------------------------------------------------------
# Claiming
# ---------------------------------------------------------------------------


def _row(campaign_id: int, data_dir: Optional[Path]):
    with db.connection(data_dir) as conn:
        row = conn.execute(
            "SELECT folder, folder_pending, folder_claimed FROM campaigns WHERE id = ?",
            (campaign_id,),
        ).fetchone()
    if row is None:
        raise KeyError(f"Campaign {campaign_id} not found")
    return row[0], row[1], bool(row[2])


def _root_row(campaign_id: int, data_dir: Optional[Path]):
    """``(root_path, subfolder, root_move_pending)`` for a campaign."""
    with db.connection(data_dir) as conn:
        row = conn.execute(
            "SELECT root_path, subfolder, root_move_pending FROM campaigns WHERE id = ?",
            (campaign_id,),
        ).fetchone()
    if row is None:
        raise KeyError(f"Campaign {campaign_id} not found")
    return row[0], row[1], bool(row[2])


def _claimable(path: Path, folder: str) -> bool:
    """Make the folder if absent; true when it's new, empty, or holds only
    this campaign's own documents."""
    try:
        path.mkdir()
    except FileExistsError:
        pass
    except OSError as exc:
        log.warning("cannot create campaign folder %r: %s (errno %s)", folder, exc, exc.errno)
        return False
    return path.is_dir() and holds_only_wisper(path, folder)


def _claim_cas(conn: sqlite3.Connection, campaign_id: int, folder: str,
               root_path: Optional[str] = None, subfolder: Optional[str] = None) -> bool:
    """Claim the campaign's folder only if its name (and root) are still what
    the caller checked and no rename or root move is pending."""
    cur = conn.execute(
        "UPDATE campaigns SET folder_claimed = 1 WHERE id = ? "
        "AND folder = ? COLLATE BINARY AND folder_pending IS NULL "
        "AND root_path IS ? AND (? IS NULL OR subfolder = ? COLLATE BINARY) "
        "AND root_move_pending = 0",
        (campaign_id, folder, root_path, subfolder, subfolder),
    )
    return cur.rowcount == 1


def _available_dir(campaign_id: int, folder: str, data_dir: Optional[Path],
                   output: Path) -> tuple[Path, Optional[str], Optional[str]]:
    """``(folder path, root_path, subfolder)``, raising when the place it
    lives in isn't there: ``RootUnavailableError`` for a campaign root,
    ``FileNotFoundError`` for the output root, ``FolderPendingError`` during a
    root move."""
    root_path, subfolder, moving = _root_row(campaign_id, data_dir)
    if moving:
        raise FolderPendingError(folder)
    if root_path:
        if not Path(root_path).is_dir():
            raise RootUnavailableError(f"campaign folder {root_path} is not available")
        return folder_path(output, folder, root_path, subfolder), root_path, subfolder
    if not output.is_dir():
        raise FileNotFoundError(f"output folder {output} is not available")
    return output / folder, None, None


def ensure_folder(campaign_id: int, *, data_dir: Optional[Path] = None,
                  output_dir: Optional[Path] = None) -> Path:
    """The campaign's claimed folder, claiming (and creating) it when it's free.

    Call with no transaction open: the claim opens its own. Raises
    ``FileNotFoundError`` when the output root is absent (its subclass
    ``RootUnavailableError`` when the campaign's own root is),
    ``FolderPendingError`` during a rename or root move, ``FolderMissingError``
    when a claimed folder vanished, and ``FolderTakenError`` when the folder
    holds files wisper doesn't own. Only the folder itself is ever created,
    never the output root or a campaign root.
    """
    output = Path(output_dir) if output_dir is not None else get_output_root()
    for _ in range(2):
        folder, pending, claimed = _row(campaign_id, data_dir)
        if pending is not None:
            # Finish the rename rather than writing into a half-moved folder.
            if not finish_folder_rename(campaign_id, data_dir=data_dir, output_dir=output):
                raise FolderPendingError(folder)
            folder, pending, claimed = _row(campaign_id, data_dir)
            if pending is not None:
                raise FolderPendingError(folder)
        path, root_path, subfolder = _available_dir(campaign_id, folder, data_dir, output)
        if claimed:
            if path.is_dir():
                return path
            raise FolderMissingError(folder)
        if not _claimable(path, folder):
            raise FolderTakenError(folder)
        with db.transaction(data_dir) as conn:
            if _claim_cas(conn, campaign_id, folder, root_path, subfolder):
                _register_documents(conn, campaign_id, path, folder, data_dir, output)
                return path
    _, pending, _ = _row(campaign_id, data_dir)
    raise (FolderPendingError if pending is not None else FolderTakenError)(folder)


def _register_documents(conn: sqlite3.Connection, campaign_id: int, path: Path, folder: str,
                        data_dir: Optional[Path], output: Path) -> None:
    """Register a re-claimed folder's own documents (a keep-files delete left
    them untracked), so a later delete finds them: the journal, the combined
    summary, and each recap with its stem as label."""
    from . import file_registry

    owner = file_registry.Owner("campaign", campaign_id)
    try:
        names = [n for n in os.listdir(path) if not is_clutter(n)]
    except OSError:
        return
    for name in names:
        doc = _document_kind(name, folder)
        if doc is None:
            continue
        kind, label = doc
        file = path / name
        if kind == "journal" and not _is_wisper_journal(file):
            continue
        file_registry.add_if_owned(file, kind=kind, owner=owner, label=label,
                                   conn=conn, data_dir=data_dir, output_dir=output)


def recreate_folder(campaign_id: int, *, data_dir: Optional[Path] = None,
                    output_dir: Optional[Path] = None) -> Path:
    """Make a claimed campaign's vanished folder again. Only the user's
    "Recreate folder" action calls this."""
    output = Path(output_dir) if output_dir is not None else get_output_root()
    folder, pending, claimed = _row(campaign_id, data_dir)
    if pending is not None:
        raise FolderPendingError(folder)
    path, _root, _sub = _available_dir(campaign_id, folder, data_dir, output)
    if not claimed:
        raise FolderTakenError(folder)
    path.mkdir(exist_ok=True)
    return path


# ---------------------------------------------------------------------------
# Rename
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RenameOutcome:
    """What a campaign rename did.

    ``status`` is ``renamed``, or one of the refusal codes from the campaign
    table (``pending``, ``busy``, ``invalid``, ``slug_taken``, ``taken``,
    ``folder_exists``, ``folder_taken``, ``folder_missing``, ``reserved``,
    ``legacy_journal``, ``unavailable`` for a campaign root that's offline).
    ``new_slug`` is set once the slug changed.
    """

    status: str
    new_slug: Optional[str] = None


def _active_jobs(conn: sqlite3.Connection, campaign_id: int, slug: str) -> list:
    from .job_history import active_jobs

    return active_jobs(conn, campaign_ids={campaign_id}, campaign_slugs={slug})


def finish_folder_rename(campaign_id: int, *, without_folder: bool = False,
                         data_dir: Optional[Path] = None,
                         output_dir: Optional[Path] = None) -> bool:
    """Finish a campaign folder rename: move the folder, then the database.

    Returns True when no rename is pending any more. The folder moves first,
    then one compare-and-swap commits ``folder = folder_pending`` and rewrites
    every ``files.rel_path`` under the old prefix. A crash between the two is
    recovered here: the disk is inspected first. ``without_folder=True`` is the
    "neither directory" case: the swap is committed database-only and the
    claim is dropped, to be re-made on first write.

    Returns False without committing when a job holds the campaign, the output
    root is absent, the disk isn't in a state the rename can finish, or another
    caller changed the row. Raises ``KeyError`` for an unknown id.
    """
    from .job_history import active_jobs

    try:
        with db.connection(data_dir) as conn:
            meta = conn.execute(
                "SELECT id, slug, folder, folder_pending FROM campaigns WHERE id = ?",
                (campaign_id,),
            ).fetchone()
    except sqlite3.OperationalError as exc:  # no table yet (a very early startup)
        log.warning("Could not read campaign %s to finish its rename: %s", campaign_id, exc)
        return False
    if meta is None:
        raise KeyError(f"Campaign {campaign_id} not found")
    old, new = meta["folder"], meta["folder_pending"]
    if new is None:
        return True

    # Busy (early exit). The transaction in step 5 checks again.
    with db.connection(data_dir) as conn:
        if active_jobs(conn, campaign_ids={campaign_id}, campaign_slugs={meta["slug"]}):
            return False

    output = Path(output_dir) if output_dir is not None else get_output_root()
    if not output.is_dir():
        return False  # an unmounted drive must never commit the swap

    with LOCATION_LOCK:
        old_dir, new_dir = output / old, output / new
        renamed_here = False
        if not old_dir.exists() and not new_dir.exists():
            if not without_folder:
                return False
        elif without_folder:
            # A folder is on disk after all: finish normally, never database-only.
            without_folder = False
        if without_folder:
            pass
        elif not old_dir.exists() and new_dir.is_dir():
            # The crash-recovery case: check the target belongs to this rename.
            if not _all_belong_to(old_dir, new_dir, data_dir, output):
                return False
        elif old_dir.exists() and new_dir.exists() and os.path.samefile(old_dir, new_dir):
            try:
                os.rename(old_dir, new_dir)  # changes the case
            except OSError as exc:
                log.warning("Could not rename %s to %s: %s", old_dir, new_dir, exc)
                return False
            renamed_here = True
        elif old_dir.is_dir() and not new_dir.exists():
            if not _rename_with_retry(old_dir, new_dir, retries=3):
                return False
            renamed_here = True
        else:
            return False  # both present and different, or the old name is a file

        try:
            _swap_rename(campaign_id, old, new, meta["slug"], without_folder,
                         data_dir, output)
        except FolderBusy:
            if renamed_here:
                _rename_back(old_dir, new_dir, campaign_id, old, new, data_dir)
            return False
        except _DiskChanged:
            return False  # another process moved the folder back; nothing committed
        except _Taken:
            if renamed_here:
                _rename_back(old_dir, new_dir, campaign_id, old, new, data_dir)
            return False
        except BaseException:
            if renamed_here:
                _rename_back(old_dir, new_dir, campaign_id, old, new, data_dir)
            raise

        _rename_journal(campaign_id, output, old, new, data_dir)
        _rename_digests(campaign_id, output, old, new, data_dir)
    return True


class FolderBusy(Exception):
    """A job holds the campaign inside the commit transaction."""


def _rename_with_retry(old_dir: Path, new_dir: Path, *, retries: int) -> bool:
    for attempt in range(retries):
        try:
            os.rename(old_dir, new_dir)
            return True
        except OSError as exc:
            if attempt + 1 >= retries:
                log.warning("Could not rename %s to %s: %s", old_dir, new_dir, exc)
            else:
                time.sleep(0.5)
    return False


def _all_belong_to(old_dir: Path, new_dir: Path, data_dir: Optional[Path], output: Path) -> bool:
    """Whether ``new_dir`` is the campaign's folder ``old/``, already renamed.

    It is when it holds any file registered under ``old/``, whatever else the
    user keeps there, or nothing but clutter. A folder with only unknown files
    is one the user made, and is left alone.
    """
    from . import file_registry

    want_prefix = file_registry._key(old_dir.name, True)
    with db.connection(data_dir) as conn:
        registered = {
            file_registry._key(r["rel_path"].partition("/")[2].partition("/")[0], True)
            for r in conn.execute("SELECT rel_path FROM files WHERE root = 'output'")
            if file_registry._key(r["rel_path"].partition("/")[0], True) == want_prefix
        }
    present = {file_registry._key(name, True) for name in os.listdir(new_dir)
               if not is_clutter(name)}
    return not present or bool(present & registered)


def _swap_rename(campaign_id: int, old: str, new: str, slug: str, without_folder: bool,
                 data_dir: Optional[Path], output: Path) -> None:
    """Commit the swap and rewrite the prefix, in one transaction."""
    from .job_history import active_jobs

    old_dir, new_dir = output / old, output / new
    with db.transaction(data_dir) as conn:
        if active_jobs(conn, campaign_ids={campaign_id}, campaign_slugs={slug}):
            raise FolderBusy()
        if not without_folder and not (
                new_dir.is_dir() and (not old_dir.exists() or os.path.samefile(old_dir, new_dir))):
            raise _DiskChanged()
        cur = conn.execute(
            "UPDATE campaigns SET folder = folder_pending, folder_pending = NULL, "
            "folder_claimed = CASE WHEN :without THEN 0 ELSE folder_claimed END "
            "WHERE id = :id AND folder = :old COLLATE BINARY "
            "AND folder_pending = :new COLLATE BINARY RETURNING folder",
            {"without": 1 if without_folder else 0, "id": campaign_id,
             "old": old, "new": new},
        )
        row = cur.fetchone()
        if row is None:
            return  # another caller finished it; nothing to touch
        committed = row[0]
        if taken_by_campaign(conn, old, exclude_id=campaign_id):
            raise _Taken()
        _rewrite_prefix(conn, old, committed)
        _assert_prefix(conn, old, committed)


class _DiskChanged(Exception):
    """The folder moved between the disk check and the write lock."""


class _Taken(Exception):
    """Another campaign claims the old name (ASCII-NOCASE compare)."""


def _rewrite_prefix(conn: sqlite3.Connection, old: str, new: str) -> None:
    from . import file_registry

    rows = conn.execute(
        "SELECT id, rel_path FROM files WHERE root = 'output' AND instr(rel_path, '/') > 0"
    ).fetchall()
    for row in rows:
        component, _, rest = row["rel_path"].partition("/")
        if file_registry._key(component, fold=True) == file_registry._key(old, fold=True):
            file_registry.repoint_rel(conn, row["id"], f"{new}/{rest}")


def _assert_prefix(conn: sqlite3.Connection, old: str, new: str) -> None:
    """The same transaction must leave no output row folding to ``old``."""
    from . import file_registry

    want = file_registry._key(old, fold=True)
    rows = conn.execute(
        "SELECT rel_path FROM files WHERE root = 'output' AND instr(rel_path, '/') > 0"
    ).fetchall()
    for row in rows:
        component = row["rel_path"].partition("/")[0]
        if file_registry._key(component, fold=True) == want and component != new:
            raise RuntimeError(f"folder prefix not rewritten: {row['rel_path']!r}")


def _rename_back(old_dir: Path, new_dir: Path, campaign_id: int, old: str, new: str,
                 data_dir: Optional[Path]) -> None:
    """Undo a rename whose database commit raised, while holding the lock."""
    with db.transaction(data_dir) as conn:
        row = conn.execute(
            "SELECT 1 FROM campaigns WHERE id = :id AND folder = :old COLLATE BINARY "
            "AND folder_pending = :new COLLATE BINARY",
            {"old": old, "new": new, "id": campaign_id},
        ).fetchone()
        if row is None:
            return
        try:
            os.rename(new_dir, old_dir)
        except OSError as exc:
            log.error("Could not rename %s back to %s: %s", new_dir, old_dir, exc)


def _in_dir(path: Path, directory: Path) -> bool:
    """Whether ``path`` is directly in ``directory`` (NFC, casefolded)."""
    from . import file_registry

    return (file_registry._key(str(path.parent), True)
            == file_registry._key(str(directory), True))


def _rename_journal(campaign_id: int, output: Path, old_folder: str, new_folder: str,
                    data_dir: Optional[Path], directory: Optional[Path] = None) -> None:
    """Move the journal file to the renamed folder's journal name (best effort).

    ``directory`` is the campaign's folder (default ``<output>/<new_folder>``;
    for a campaign root, ``<root>/<subfolder>``). A journal still under the
    old name but unregistered (a crash between its write and its
    registration) is registered first: left behind, the next ``sync_journal``
    would find no journal at the new name and reset it.
    """
    from . import file_registry

    directory = directory if directory is not None else output / new_folder
    owner = file_registry.Owner("campaign", campaign_id)
    with db.transaction(data_dir) as conn:
        row = file_registry.file_for(owner, "journal", conn=conn, data_dir=data_dir,
                                     output_dir=output)
        if row is None:
            stray = directory / journal_name(old_folder)
            if not (stray.is_file() and _is_wisper_journal(stray)):
                return
            file_registry.add_if_owned(stray, kind="journal", owner=owner, conn=conn,
                                       data_dir=data_dir, output_dir=output)
            row = file_registry.file_for(owner, "journal", conn=conn, data_dir=data_dir,
                                         output_dir=output)
            if row is None:
                return
    target_name = journal_name(new_folder)
    if row.path.name == target_name:
        return
    if not _in_dir(row.path, directory):
        return  # a misplaced journal: reconcile lists it, don't move it here
    file_registry.move(row, row.path.parent / target_name,
                       data_dir=data_dir, output_dir=output)


def _rename_digests(campaign_id: int, output: Path, old_folder: str, new_folder: str,
                    data_dir: Optional[Path], directory: Optional[Path] = None) -> None:
    """Rename the combined summary and each recap to the new folder's name.

    A digest is named after the folder, so a folder rename renames the file too
    (the same way the journal does). Best effort: a file that can't move keeps
    its name and row for the next reconcile.
    """
    from . import file_registry

    directory = directory if directory is not None else output / new_folder
    owner = file_registry.Owner("campaign", campaign_id)
    rows = file_registry.files_for(owner, data_dir=data_dir, output_dir=output)
    for row in rows:
        if row.kind == "combined_summary":
            target_name = combined_summary_name(new_folder)
        elif row.kind == "recap" and row.label:
            target_name = recap_name(new_folder, row.label)
        else:
            continue
        if row.path.name == target_name or not _in_dir(row.path, directory):
            continue
        file_registry.move(row, row.path.parent / target_name,
                           data_dir=data_dir, output_dir=output)


def claim_folder(campaign_id: int, conn: Optional[sqlite3.Connection] = None, *,
                 data_dir: Optional[Path] = None) -> None:
    """Claim an existing non-empty folder. Only the user's "Use this folder"
    action calls this, after confirming every ``.md`` in it becomes a session."""
    def run(c: sqlite3.Connection) -> None:
        row = c.execute(
            "SELECT folder, folder_pending FROM campaigns WHERE id = ?", (campaign_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"Campaign {campaign_id} not found")
        if not _claim_cas(c, campaign_id, row[0]):
            raise FolderPendingError(row[0])

    if conn is not None:
        run(conn)
    else:
        with db.transaction(data_dir) as c:
            run(c)


def rmdir_if_empty(folder: str, *, output_dir: Optional[Path] = None,
                   root_path: Optional[str] = None, subfolder: Optional[str] = None) -> bool:
    """Remove the campaign's folder only when it holds nothing: ``folder``
    under the output root, or ``subfolder`` under ``root_path`` (never the
    campaign root itself).

    Never raises: a non-empty folder, an absent one, and an ``OSError`` all
    leave it in place. Returns whether it was removed.
    """
    if root_path:
        path = inside(Path(root_path), subfolder or "Transcripts")
    else:
        output = Path(output_dir) if output_dir is not None else get_output_root()
        path = inside(output, folder)
    if path is None:
        return False
    try:
        path.rmdir()
        return True
    except OSError:
        return False


def is_claimed(campaign_id: int, conn: Optional[sqlite3.Connection] = None, *,
               data_dir: Optional[Path] = None) -> bool:
    sql = "SELECT folder_claimed FROM campaigns WHERE id = ?"
    if conn is not None:
        row = conn.execute(sql, (campaign_id,)).fetchone()
    else:
        with db.connection(data_dir) as c:
            row = c.execute(sql, (campaign_id,)).fetchone()
    return bool(row and row[0])
