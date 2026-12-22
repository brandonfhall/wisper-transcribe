"""Setting a campaign's root: where its folder lives outside the output root.

A campaign's folder is ``<output root>/<folder>`` until a root is set; then it
is ``<root_path>/<subfolder>`` (see ``campaign_paths.folder_path``). Setting,
changing, or clearing the root moves the campaign's files: every file of the
campaign and of its sessions that is in the campaign's current folder, plus
its sessions' audio (kept in the data dir for a campaign root, beside the
transcript otherwise).

The move is copy, verify, then delete, so the old files stay until the new
location is committed, and roots on different drives work:

1. ``root_move_pending`` with ``root_path_pending``/``subfolder_pending`` is
   committed first. While it is set the campaign owns neither folder: it is
   not scanned, written, or renamed.
2. Each file is copied to its new place through a verified temp file. A copy
   already there from an interrupted move is kept, or replaced if the original
   changed since. A file edited during the copying is copied again.
3. One transaction re-points every row and sets the campaign's root, clearing
   the pending columns. That is the commit point.
4. The old files are deleted (one edited at the last moment is copied again
   first), then the old folder if it is empty. A campaign
   root itself is never deleted or created above the subfolder.

A failure before step 3 deletes the copies and clears the pending state. A
move interrupted by a crash is finished (or rolled back) by
:func:`finish_pending_root_moves` at startup.
"""
from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import db, file_registry
from .campaign_paths import LOCATION_LOCK, folder_name, folder_path, holds_only_wisper, is_reserved
from .campaign_folders import rmdir_if_empty
from .config import get_output_root

log = logging.getLogger(__name__)

DEFAULT_SUBFOLDER = "Transcripts"


class RootError(ValueError):
    """A root or subfolder that can't be used. ``code`` says why."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


#: Why a root was refused, for the CLI and the web.
ROOT_ERROR_MESSAGES = {
    "not_absolute": "Give the full path of the folder.",
    "not_found": "That folder doesn't exist.",
    "not_a_folder": "That path is a file, not a folder.",
    "in_data_dir": "That folder is inside wisper's data folder.",
    "contains_data_dir": "That folder contains wisper's data folder.",
    "in_output": "That folder is inside your transcripts folder; campaigns there need no root.",
    "contains_output": "That folder contains your transcripts folder.",
    "overlaps_campaign": "That folder overlaps another campaign's folder.",
    "invalid_subfolder": "Choose a subfolder name without / \\ : * ? \" < > |, control characters, "
                         "or a leading dot.",
    "subfolder_taken": "That subfolder already holds files that aren't this campaign's.",
    "output_taken": "Your transcripts folder already holds a different folder with this "
                    "campaign's name.",
    "unchanged": "The campaign already uses that folder.",
    "busy": "A job is running for this campaign; try again when it finishes.",
    "pending": "A rename or move of this campaign's folder hasn't finished yet.",
    "unavailable": "The campaign's current folder isn't available; reconnect it first.",
    "output_unavailable": "Your transcripts folder isn't available.",
    "clash": "A different file with the same name is already in the new folder.",
    "failed": "Some files couldn't be copied; nothing was moved.",
}


@dataclass
class RootMove:
    """What :func:`set_root` did: ``status`` is ``moved``, or a refusal code
    from :data:`ROOT_ERROR_MESSAGES`. ``kept`` names what is left in the old
    folder: moved files whose original couldn't be deleted, and notes added
    while the move ran."""

    status: str
    moved: int = 0
    kept: list = field(default_factory=list)
    directory: Optional[Path] = None


def _key(path: Path) -> str:
    return file_registry._key(os.path.realpath(str(path)), True)


def _inside(path: Path, parent: Path) -> bool:
    """Whether ``path`` is ``parent`` or below it (resolved, NFC, casefolded)."""
    p, q = _key(path), _key(parent)
    return p == q or p.startswith(q.rstrip(os.sep) + os.sep)


def valid_subfolder(name: str) -> bool:
    return bool(name) and folder_name(name) == name and not is_reserved(name)


def normalize_root(path: str) -> Path:
    """The absolute, normalized form a root is stored in."""
    import unicodedata

    if not path or "\x00" in path:
        raise RootError("not_absolute")
    raw = os.path.expanduser(path)
    if not os.path.isabs(raw):
        raise RootError("not_absolute")
    return Path(unicodedata.normalize("NFC", os.path.normpath(raw)))


def validate_root(conn: sqlite3.Connection, campaign_id: int, root: Path, subfolder: str, *,
                  data_dir: Path, output: Path, create: bool = False) -> Path:
    """Check a new root and return the campaign's new folder. Raises
    :class:`RootError`. ``create`` makes a missing root (and its parents);
    the caller decides when that is allowed (under ``campaign_roots``)."""
    if not valid_subfolder(subfolder):
        raise RootError("invalid_subfolder")
    # The output root first: by default it is inside the data dir.
    if _inside(root, output):
        raise RootError("in_output")
    if _inside(output, root):
        raise RootError("contains_output")
    if _inside(root, data_dir):
        raise RootError("in_data_dir")
    if _inside(data_dir, root):
        raise RootError("contains_data_dir")
    if os.path.lexists(root) and not root.is_dir():
        raise RootError("not_a_folder")
    if not root.is_dir():
        if not create:
            raise RootError("not_found")
    target = root / subfolder
    for other in conn.execute(
            "SELECT id, folder, root_path, subfolder FROM campaigns "
            "WHERE id <> ? AND root_path IS NOT NULL", (campaign_id,)):
        theirs = folder_path(output, other["folder"], other["root_path"], other["subfolder"])
        if _inside(target, theirs) or _inside(theirs, target):
            raise RootError("overlaps_campaign")
    return target


@dataclass
class _Plan:
    """One file's move: its row, where it goes, and the stored path there."""
    row: file_registry.FileRow
    dst: Path
    root: str
    rel: str
    copy: bool          # False when the file already is at ``dst`` (data-dir audio)


def _campaign(conn: sqlite3.Connection, slug_or_id) -> sqlite3.Row:
    col = "id" if isinstance(slug_or_id, int) else "slug"
    row = conn.execute(
        "SELECT id, slug, folder, folder_pending, folder_claimed, root_path, subfolder, "
        f"root_path_pending, subfolder_pending, root_move_pending FROM campaigns WHERE {col} = ?",
        (slug_or_id,)).fetchone()
    if row is None:
        raise KeyError(f"Campaign {slug_or_id!r} not found")
    return row


def _plan(conn: sqlite3.Connection, c: sqlite3.Row, old_dir: Path, new_dir: Path,
          new_root: Optional[str], r: file_registry.Roots) -> list[_Plan]:
    """Every file that moves: the campaign's own, and each session's file in
    the old folder (a misplaced session's files elsewhere stay put), plus
    each session's files in the data dir. Under a campaign root a session's
    audio, ``_diar.json``, clips, and ``.md.bak`` go to
    ``<data>/transcript-files/<id>/``; without one they go beside the ``.md``."""
    cid = c["id"]
    rows = [file_registry._file_row(row, r) for row in conn.execute(
        "SELECT f.* FROM files f LEFT JOIN transcripts t ON t.id = f.transcript_id "
        "WHERE f.campaign_id = ? OR t.campaign_id = ? ORDER BY f.id", (cid, cid))]
    files_root = r.data / file_registry.TRANSCRIPT_FILES_DIR
    plans: list[_Plan] = []
    for row in rows:
        in_old = file_registry._key(str(row.path.parent), True) ==             file_registry._key(str(old_dir), True)
        detached = row.owner.kind == "transcript" and row.kind in file_registry.DETACHED_KINDS
        in_data = row.root == "data"
        if in_data and not detached:
            continue
        if not in_old and not in_data:
            continue
        if detached and new_root is not None:
            # A campaign root keeps only Markdown: the rest goes to the data dir.
            tid = row.owner.id
            dst = files_root / str(tid) / row.path.name
            plans.append(_Plan(row, dst, "data",
                               f"{file_registry.TRANSCRIPT_FILES_DIR}/{tid}/{row.path.name}",
                               copy=not in_data))
            continue
        plans.append(_Plan(row, new_dir / row.path.name, "", "", copy=True))
    for p in plans:
        if p.root == "data":
            continue
        if new_root is not None:
            p.root, p.rel = "campaign", f"{cid}/{p.dst.name}"
        else:
            p.root, p.rel = "output", db.to_rel_pure(p.dst, r.output)
    return plans


def set_root(slug: str, root: Optional[str], subfolder: Optional[str] = None, *,
             create: bool = False, data_dir: Optional[Path] = None,
             output_dir: Optional[Path] = None) -> RootMove:
    """Give campaign ``slug`` a root (``root`` None: back to the output root)
    and move its files there. Raises ``KeyError`` for an unknown campaign."""
    from .campaign_paths import root_available
    from .job_history import active_jobs

    data = db._data_dir(data_dir)
    output = Path(output_dir) if output_dir is not None else get_output_root()
    with db.connection(data_dir) as conn:
        c = _campaign(conn, slug)
        if c["folder_pending"] is not None or c["root_move_pending"]:
            return RootMove("pending")
        if active_jobs(conn, campaign_ids={c["id"]}, campaign_slugs={c["slug"]}):
            return RootMove("busy")
        sub = subfolder if subfolder is not None else (c["subfolder"] or DEFAULT_SUBFOLDER)
        try:
            if root is None:
                new_root = None
                if not output.is_dir():
                    return RootMove("output_unavailable")
                new_dir = output / c["folder"]
            else:
                new_root_path = normalize_root(root)
                new_dir = validate_root(conn, c["id"], new_root_path, sub, data_dir=data,
                                        output=output, create=create)
                new_root = str(new_root_path)
        except RootError as exc:
            return RootMove(exc.code)
    if new_root == c["root_path"] and (new_root is None or sub == c["subfolder"]):
        return RootMove("unchanged")
    if not root_available(c["root_path"]):
        return RootMove("unavailable")
    if new_root is None and not _output_folder_free(output / c["folder"], c["folder"]):
        return RootMove("output_taken")
    if new_root is not None and new_dir.is_dir() and not holds_only_wisper(new_dir, c["folder"]):
        return RootMove("subfolder_taken")
    if create and new_root is not None:
        Path(new_root).mkdir(parents=True, exist_ok=True)

    # Notes added to the folder since the last scan move too: only registered files do.
    from .transcript_reconcile import reconcile
    reconcile(output, data_dir)

    with db.transaction(data_dir) as conn:
        cur = conn.execute(
            "UPDATE campaigns SET root_move_pending = 1, root_path_pending = ?, "
            "subfolder_pending = ? WHERE id = ? AND root_move_pending = 0 "
            "AND folder_pending IS NULL",
            (new_root, sub if new_root is not None else None, c["id"]))
        if cur.rowcount != 1:
            return RootMove("pending")
    return _finish(c["id"], data_dir=data_dir, output=output)


def _output_folder_free(path: Path, folder: str) -> bool:
    """Whether ``<output root>/<folder>`` is absent or holds only this campaign's documents."""
    return not path.is_dir() or holds_only_wisper(path, folder)


def _finish(campaign_id: int, *, data_dir: Optional[Path], output: Path) -> RootMove:
    """Steps 2-4 for a campaign whose root move is pending."""
    from .job_history import active_jobs

    with LOCATION_LOCK:
        with db.connection(data_dir) as conn:
            c = _campaign(conn, campaign_id)
            if not c["root_move_pending"]:
                return RootMove("unchanged")
            r = file_registry.roots(conn, data_dir=data_dir, output_dir=output)
            old_dir = folder_path(output, c["folder"], c["root_path"], c["subfolder"])
            new_root = c["root_path_pending"]
            new_dir = folder_path(output, c["folder"], new_root,
                                  c["subfolder_pending"] or c["subfolder"])
            plans = _plan(conn, c, old_dir, new_dir, new_root, r)
        if new_root is not None and not Path(new_root).is_dir():
            return _abort(campaign_id, [], "unavailable", data_dir)
        if new_root is None and not output.is_dir():
            return _abort(campaign_id, [], "output_unavailable", data_dir)

        made: list[Path] = []
        copied: dict[int, tuple[int, int]] = {}  # file id -> the original's stats when copied
        try:
            new_dir.mkdir(exist_ok=True)
        except OSError:
            log.warning("Could not create %s", new_dir, exc_info=True)
            return _abort(campaign_id, made, "failed", data_dir)
        for p in plans:
            if not p.copy:
                continue
            if not os.path.lexists(p.row.path):
                continue  # already gone: its row moves and reads missing there too
            if _same_path(p.row.path, p.dst):
                continue
            if os.path.lexists(p.dst):
                stats = _stats(p.row.path)
                if _same_contents(p.row.path, p.dst):
                    made.append(p.dst)
                    if stats is not None:
                        copied[p.row.id] = stats
                    continue
                if _stats(p.dst) != (p.row.size, p.row.mtime_ns):
                    return _abort(campaign_id, made, "clash", data_dir)
                # An interrupted move's copy of an older version of this file.
            if not _copy(p, copied):
                return _abort(campaign_id, made, "failed", data_dir)
            made.append(p.dst)

        # Files edited while the others were copied. The commit checks again.
        for _ in range(_RECOPY_ROUNDS):
            edited = [p for p in plans if _edited(p, copied)]
            if not edited:
                break
            if not all(_copy(p, copied) for p in edited):
                return _abort(campaign_id, made, "failed", data_dir)

        try:
            with db.transaction(data_dir) as conn:
                c2 = _campaign(conn, campaign_id)
                if not c2["root_move_pending"] or c2["root_path_pending"] != new_root:
                    raise _Changed()
                if active_jobs(conn, campaign_ids={campaign_id}, campaign_slugs={c2["slug"]}):
                    raise _Busy()
                if any(_edited(p, copied) for p in plans):
                    raise _Edited()
                for p in plans:
                    file_registry.repoint_stored(conn, p.row.id, p.root, p.rel)
                conn.execute(
                    "UPDATE campaigns SET root_path = root_path_pending, "
                    "subfolder = coalesce(subfolder_pending, subfolder), root_path_pending = NULL, "
                    "subfolder_pending = NULL, root_move_pending = 0, folder_claimed = 1 "
                    "WHERE id = ?", (campaign_id,))
        except _Busy:
            return _abort(campaign_id, made, "busy", data_dir)
        except _Edited:
            return _abort(campaign_id, made, "failed", data_dir)
        except _Changed:
            # Another process took this move over. Files it finished moving are
            # the campaign's now; only copies nothing points at are leftovers.
            _delete([path for path in made if not file_registry.is_registered(
                path, data_dir=data_dir, output_dir=output)])
            return RootMove("pending")
        except sqlite3.IntegrityError:
            log.warning("Could not commit the root move for campaign %s", campaign_id,
                        exc_info=True)
            return _abort(campaign_id, made, "overlaps_campaign", data_dir)

        kept = [p.row.path for p in plans
                if p.copy and os.path.lexists(p.row.path)
                and not _same_path(p.row.path, p.dst) and not _delete_original(p, copied)]
        kept += _new_notes(old_dir, new_dir, {p.row.path for p in plans})
        rmdir_if_empty(c["folder"], output_dir=output, root_path=c["root_path"],
                       subfolder=c["subfolder"])
        for p in plans:
            if p.copy and p.row.root == "data":
                try:
                    p.row.path.parent.rmdir()  # a session's data-dir folder, once empty
                except OSError:
                    pass
    log.info("Moved campaign %s's folder to %s (%d files)", campaign_id, new_dir, len(plans))
    return RootMove("moved", moved=len(plans), kept=kept, directory=new_dir)


class _Busy(Exception):
    pass


class _Changed(Exception):
    pass


class _Edited(Exception):
    pass


#: How often files edited during a move are copied again before it gives up.
_RECOPY_ROUNDS = 5


def _stats(path: Path) -> Optional[tuple[int, int]]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_size, st.st_mtime_ns


def _copy(p: _Plan, copied: dict[int, tuple[int, int]]) -> bool:
    """Copy one file and note the version copied. The stats are read first, so
    an edit during the copy shows up in :func:`_edited`."""
    stats = _stats(p.row.path)
    if stats is None:
        return True  # deleted meanwhile: its row moves and reads missing
    try:
        p.dst.parent.mkdir(parents=True, exist_ok=True)
        file_registry.copy_verified(p.row.path, p.dst)
    except OSError:
        log.warning("Could not copy %s", p.row.path.name, exc_info=True)
        return False
    copied[p.row.id] = stats
    return True


def _edited(p: _Plan, copied: dict[int, tuple[int, int]]) -> bool:
    """Whether a copied file's original has changed since it was copied."""
    before = copied.get(p.row.id)
    return before is not None and _stats(p.row.path) not in (before, None)


def _delete_original(p: _Plan, copied: dict[int, tuple[int, int]]) -> bool:
    """Delete a moved file's original, bringing over a last-moment edit first.
    False when the original stays."""
    if p.row.id not in copied:
        return False  # it wasn't there to copy: don't delete what appeared since
    if _edited(p, copied) and not _copy(p, copied):
        return False
    return _unlink(p.row.path)


def _new_notes(old_dir: Path, new_dir: Path, moved: set[Path]) -> list[Path]:
    """Notes added to the old folder while it was being moved. The folder isn't
    scanned any more, so the caller names them to the user."""
    if _same_path(old_dir, new_dir):
        return []
    try:
        return sorted(path for path in old_dir.glob("*.md")
                      if path.is_file() and path not in moved)
    except OSError:
        return []


def _same_path(a: Path, b: Path) -> bool:
    return _key(a) == _key(b)


def _same_contents(a: Path, b: Path) -> bool:
    try:
        if _same_path(a, b):
            return True
        return (os.path.getsize(a) == os.path.getsize(b)
                and file_registry._sha256(a) == file_registry._sha256(b))
    except OSError:
        return False


def _unlink(path: Path) -> bool:
    try:
        os.unlink(path)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        log.warning("Could not delete %s after moving it", path.name, exc_info=True)
        return False


def _delete(paths: list[Path]) -> None:
    for path in paths:
        _unlink(path)


def _abort(campaign_id: int, made: list[Path], code: str,
           data_dir: Optional[Path]) -> RootMove:
    """Delete the copies made so far and clear the pending move."""
    _delete(made)
    with db.transaction(data_dir) as conn:
        conn.execute(
            "UPDATE campaigns SET root_move_pending = 0, root_path_pending = NULL, "
            "subfolder_pending = NULL WHERE id = ?", (campaign_id,))
    return RootMove(code)


def finish_pending_root_moves(data_dir: Optional[Path] = None,
                              output_dir: Optional[Path] = None) -> None:
    """Finish (or roll back) every root move a crash left pending. Startup
    calls this before reconcile. A move that can't finish is rolled back: the
    copies it made are deleted and the campaign keeps its old folder."""
    output = Path(output_dir) if output_dir is not None else get_output_root()
    try:
        with db.connection(data_dir) as conn:
            ids = [row[0] for row in conn.execute(
                "SELECT id FROM campaigns WHERE root_move_pending = 1 ORDER BY id")]
    except sqlite3.Error:
        log.warning("Could not list campaigns with a pending folder move", exc_info=True)
        return
    for campaign_id in ids:
        try:
            outcome = _finish(campaign_id, data_dir=data_dir, output=output)
            log.info("Pending folder move for campaign %s: %s", campaign_id, outcome.status)
        except Exception:
            log.exception("Could not finish the folder move for campaign %s", campaign_id)


#: The most folders the picker lists at one level.
PICK_LIMIT = 500


def resolve_pick(index: int, rel: str, new: str = "", *,
                 roots: Optional[list[Path]] = None) -> Optional[Path]:
    """The folder the web picker means: allowed root number ``index``
    (``config.get_campaign_roots``), ``rel`` (existing folder names joined by
    ``/``), and optionally ``new``, one more folder name that needn't exist.

    None for an index out of range, an allowed root that isn't there, any
    name that isn't a plain, visible folder name (``..``, a separator, a null
    byte, a leading dot), or a path that leads outside the allowed root,
    through a link or junction too. Every name passes ``os.path.basename``
    and each join is checked with ``abspath``/``startswith`` against the root.
    """
    from .config import get_campaign_roots

    allowed = roots if roots is not None else get_campaign_roots()
    if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(allowed):
        return None
    base = os.path.abspath(str(allowed[index]))
    if not os.path.isdir(base):
        return None
    prefix = base if base.endswith(os.sep) else base + os.sep
    parts = rel.split("/") if rel else []
    if new:
        parts.append(new)
    current = base
    for k, part in enumerate(parts):
        safe = os.path.basename(part)
        if safe != part or not valid_subfolder(safe):
            return None
        candidate = os.path.abspath(os.path.join(current, safe))
        if not candidate.startswith(prefix):
            return None
        if not (new and k == len(parts) - 1) and not os.path.isdir(candidate):
            return None
        current = candidate
    # A link or junction inside the root must not lead out of it.
    real_base = os.path.realpath(base)
    real_prefix = real_base if real_base.endswith(os.sep) else real_base + os.sep
    existing = current if os.path.isdir(current) else os.path.dirname(current)
    real = os.path.realpath(existing)
    if real != real_base and not real.startswith(real_prefix):
        return None
    return Path(current)


def list_subfolders(path: Path) -> list[str]:
    """The plain folders directly in ``path``, sorted: no files, hidden
    (dot) folders, links, junctions, or names the picker would refuse."""
    names = []
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    if (entry.is_symlink() or entry.is_junction()
                            or not entry.is_dir(follow_symlinks=False)):
                        continue
                except OSError:
                    continue
                if valid_subfolder(entry.name):
                    names.append(entry.name)
    except OSError:
        return []
    return sorted(names, key=str.casefold)[:PICK_LIMIT]


def describe(slug: str, *, data_dir: Optional[Path] = None,
             output_dir: Optional[Path] = None) -> dict:
    """The campaign's folder and its state, for display: ``folder`` (path),
    ``root`` (None for the output root), ``subfolder``, and ``state``
    (``ok``, ``unavailable``, ``missing``, ``pending``, ``unclaimed``)."""
    output = Path(output_dir) if output_dir is not None else get_output_root()
    with db.connection(data_dir) as conn:
        c = _campaign(conn, slug)
    path = folder_path(output, c["folder"], c["root_path"], c["subfolder"])
    if c["root_move_pending"] or c["folder_pending"] is not None:
        state = "pending"
    elif c["root_path"] and not Path(c["root_path"]).is_dir():
        state = "unavailable"
    elif not c["folder_claimed"]:
        state = "unclaimed"
    elif not path.is_dir():
        state = "missing"
    else:
        state = "ok"
    return {"folder": path, "root": c["root_path"], "subfolder": c["subfolder"],
            "state": state}


__all__ = ["DEFAULT_SUBFOLDER", "PICK_LIMIT", "ROOT_ERROR_MESSAGES", "RootError", "RootMove",
           "describe", "finish_pending_root_moves", "list_subfolders", "normalize_root",
           "resolve_pick", "set_root", "valid_subfolder", "validate_root"]
