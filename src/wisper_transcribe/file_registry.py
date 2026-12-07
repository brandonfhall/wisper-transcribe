"""The ``files`` registry: every file wisper owns is a row.

A row records a file's owner (a transcript, recording, profile, or campaign),
its kind, where it lives, and its size and modified time as last observed.
Renames, moves, deletes, and cleanup act on the rows, so they don't depend
on matching names on disk. This module is the only code that writes ``files``
(apart from the schema's v9 import).

Rules that hold throughout:

- Paths are stored relative to a root. ``output`` and ``campaign`` hold a
  transcript's files and a campaign's documents: ``output`` for the output
  root and its campaign folders, ``campaign`` (``<campaign id>/<name>``) for a
  campaign whose folder is outside it (``campaigns.root_path``). ``data``
  holds everything else, including a transcript's non-Markdown companions
  (audio, ``_diar.json``, excerpt clips, ``.md.bak``) when its campaign is
  outside the output root (``transcript-files/<transcript id>/<name>``). The
  default output root sits inside the data dir, so the path alone can't say
  which root a row belongs to: :meth:`Roots.place` decides from the kind too.
- ``rel_path`` keeps the on-disk spelling. Lookups compare NFC, and casefolded
  where the filesystem ignores case (the schema has no ``COLLATE NOCASE``: it
  folds ASCII only and is wrong on case-sensitive mounts).
- Functions that touch only rows take ``conn``; with one they run in the
  caller's transaction, without one they open their own. Functions that move
  or delete files (``move``, ``unlink_paths``) take no ``conn``: files change
  only after the owner's transaction commits.
- On Windows a file another program holds open can't be moved or deleted.
  Those failures are returned or reported, and the row is left matching the
  disk.
"""
from __future__ import annotations

import errno
import logging
import os
import shutil
import sqlite3
import stat as stat_mod
import threading
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator, Literal, Optional

from . import db

log = logging.getLogger(__name__)

KINDS = (
    "transcript", "summary", "sidecar", "excerpt", "excerpt_text", "audio",
    "backup", "combined", "per_user", "live_draft", "reference_clip", "journal",
    "combined_summary", "recap", "listen",
)
_OUTPUT_KINDS = frozenset(
    {"transcript", "summary", "sidecar", "excerpt", "excerpt_text", "audio", "backup"}
)
# A journal, a combined summary, and a recap live in their campaign's folder,
# so they sit with the transcripts though a campaign (not a transcript) owns them.
_OUTPUT_ROOT_KINDS = _OUTPUT_KINDS | {"journal", "combined_summary", "recap"}
# The root a kind lives under in the default layout (the output root). Kinds
# in _OUTPUT_ROOT_KINDS can also be under `campaign`, and DETACHED_KINDS under
# `data`: Roots.place decides from the path.
ROOT_OF_KIND: dict[str, str] = {
    k: ("output" if k in _OUTPUT_ROOT_KINDS else "data") for k in KINDS
}
# Where a transcript of an outside-root campaign keeps its non-Markdown
# companions: `<data>/transcript-files/<transcript id>/<name>`, so a vault holds
# only the Markdown.
TRANSCRIPT_FILES_DIR = "transcript-files"
# A transcript's companions that live there for an outside-root campaign.
DETACHED_KINDS = frozenset({"audio", "sidecar", "excerpt", "excerpt_text", "backup"})
# Kinds with one file per owner; the rest are unique per (owner, label).
SINGLE_KINDS = frozenset(set(KINDS) - {"excerpt", "excerpt_text", "per_user", "recap"})

OwnerKind = Literal["transcript", "recording", "profile", "campaign"]
MoveResult = Literal["moved", "conflict", "missing", "error"]

_OWNER_COLUMN: dict[str, str] = {
    "transcript": "transcript_id", "recording": "recording_id",
    "profile": "profile_id", "campaign": "campaign_id",
}
_OWNER_OF_KIND: dict[str, str] = {
    **{k: "transcript" for k in _OUTPUT_KINDS},
    "combined": "recording", "per_user": "recording", "live_draft": "recording",
    "listen": "recording",
    "reference_clip": "profile", "journal": "campaign",
    "combined_summary": "campaign", "recap": "campaign",
}
# Recordings in these states are still being written.
_ACTIVE_CAPTURE = ("recording", "degraded")
SYNC_INTERVAL_S = 30.0
_SYNC_BATCH = 50


class OwnershipConflict(Exception):
    """A path or a (owner, kind, label) slot already belongs to something else."""


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _key(text: str, fold: bool) -> str:
    text = _nfc(text)
    return text.casefold() if fold else text


def _fold(directory: Path) -> bool:
    """Whether names differing only in case collide in ``directory``."""
    from .transcript_store import _is_case_insensitive
    try:
        return _is_case_insensitive(directory)
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Connections and directories
# ---------------------------------------------------------------------------

@contextmanager
def _use(conn: Optional[sqlite3.Connection], data_dir: Optional[Path], *,
         write: bool, busy_timeout_ms: Optional[int] = None) -> Iterator[sqlite3.Connection]:
    if conn is not None:
        yield conn
        return
    kwargs = {} if busy_timeout_ms is None else {"busy_timeout_ms": busy_timeout_ms}
    cm = db.transaction(data_dir, **kwargs) if write else db.connection(data_dir, **kwargs)
    with cm as opened:
        yield opened


def _dirs(data_dir: Optional[Path], output_dir: Optional[Path]) -> tuple[Path, Path]:
    data = db._data_dir(data_dir)
    if output_dir is None:
        from .config import get_output_root
        output = get_output_root()
    else:
        output = Path(output_dir)
    return data, output


def _resolve_parent(path: Path) -> Path:
    """``realpath`` of the folder, keeping the name as given: on Windows
    ``realpath`` of an existing file returns its on-disk spelling, which would
    undo a case-only rename."""
    path = Path(path)
    return Path(os.path.realpath(path.parent)) / path.name


@dataclass(frozen=True)
class Roots:
    """The directories stored paths are relative to.

    ``campaigns`` maps a campaign id to its folder outside the output root
    (``<root_path>/<subfolder>``), for every campaign that has one; the rest
    keep ``<output root>/<folder>``. A ``campaign`` row resolves through this
    map. ``unavailable`` lists campaigns whose ``root_path`` isn't a directory
    right now (drive unplugged, sync client offline, a host path in a
    container): their files aren't missing, just out of reach.
    """

    data: Path
    output: Path
    campaigns: dict = field(default_factory=dict)
    unavailable: frozenset = frozenset()
    _folds: dict = field(default_factory=dict, compare=False, repr=False)

    def campaign_dir(self, campaign_id: Optional[int], folder: Optional[str]) -> Path:
        """A campaign's folder: outside the output root when it has a root,
        else ``<output root>/<folder>``; the output root for no campaign."""
        if campaign_id is not None and campaign_id in self.campaigns:
            return self.campaigns[campaign_id]
        if campaign_id is None or folder is None:
            return self.output
        return self.output / folder

    def path(self, root: str, rel: str) -> Path:
        """The absolute path of a stored ``(root, rel_path)``."""
        if root == "campaign":
            cid, _, rest = rel.partition("/")
            base = self.campaigns.get(int(cid)) if cid.isdigit() else None
            if base is None:
                # No such campaign root (an interrupted move): a path that
                # never exists, so the row reads as unreachable, not as
                # someone else's file.
                return db.from_rel(rel, self.data / ".wisper-no-campaign-root")
            return db.from_rel(rest, base)
        return db.from_rel(rel, self.output if root == "output" else self.data)

    def campaign_of(self, root: str, rel: str) -> Optional[int]:
        """The campaign whose outside folder holds a ``campaign`` row, else None."""
        if root != "campaign":
            return None
        cid = rel.partition("/")[0]
        return int(cid) if cid.isdigit() else None

    def reachable(self, root: str, rel: str) -> bool:
        """False for a ``campaign`` row whose campaign root is unavailable."""
        cid = self.campaign_of(root, rel)
        return cid is None or (cid in self.campaigns and cid not in self.unavailable)

    def _base(self, root: str, rel: str) -> Path:
        if root == "campaign":
            cid = self.campaign_of(root, rel)
            return self.campaigns.get(cid, self.data) if cid is not None else self.data
        return self.output if root == "output" else self.data

    def fold(self, root: str, rel: str = "") -> bool:
        """Whether names in that root ignore case. The data root is compared
        exactly, as it always has been."""
        if root == "data":
            return False
        base = self._base(root, rel)
        key = str(base)
        if key not in self._folds:
            self._folds[key] = _fold(base)
        return self._folds[key]

    def _rel_under(self, path: Path, base: Path) -> str:
        return db.to_rel_pure(_resolve_parent(path), Path(os.path.realpath(base)))

    def place(self, path: Path, kind: str) -> tuple[str, str]:
        """The ``(root, rel_path)`` a file of ``kind`` at ``path`` is stored as.

        Raises ``ValueError`` when the path is outside every root the kind can
        live under, or deeper than a campaign folder's own files.
        """
        path = Path(path)
        if kind in DETACHED_KINDS:
            files_dir = self.data / TRANSCRIPT_FILES_DIR
            try:
                self._rel_under(path, files_dir)
            except ValueError:
                pass
            else:
                return "data", self._rel_under(path, self.data)
        if kind in _OUTPUT_ROOT_KINDS:
            for cid, base in self.campaigns.items():
                try:
                    rel = self._rel_under(path, base)
                except ValueError:
                    continue
                if "/" in rel:
                    raise ValueError(f"{path} is inside a campaign folder's subfolder")
                return "campaign", f"{cid}/{rel}"
            return "output", self._rel_under(path, self.output)
        return "data", self._rel_under(path, self.data)

    def readings(self, path: Path) -> list[tuple[str, str]]:
        """Every ``(root, rel_path)`` ``path`` could be stored as, whatever its kind."""
        bases: list[tuple[str, Optional[int], Path]] = [
            ("campaign", cid, base) for cid, base in self.campaigns.items()]
        bases += [("output", None, self.output), ("data", None, self.data)]
        found = []
        for root, cid, base in bases:
            try:
                rel = self._rel_under(Path(path), base)
            except ValueError:
                continue
            found.append((root, f"{cid}/{rel}" if cid is not None else rel))
        return found


def roots(conn: Optional[sqlite3.Connection] = None, *, data_dir: Optional[Path] = None,
          output_dir: Optional[Path] = None) -> Roots:
    """The :class:`Roots` for these directories, with every campaign that has
    a folder outside the output root."""
    data, output = _dirs(data_dir, output_dir)
    with _use(conn, data_dir, write=False) as c:
        rows = c.execute(
            "SELECT id, root_path, subfolder FROM campaigns WHERE root_path IS NOT NULL"
        ).fetchall()
    campaigns: dict[int, Path] = {}
    unavailable = set()
    for row in rows:
        root = Path(row[1])
        campaigns[row[0]] = root / row[2]
        if not root.is_dir():
            unavailable.add(row[0])
    return Roots(data, output, campaigns, frozenset(unavailable))


def _stat(path: Path, kind: str) -> tuple[Optional[int], Optional[int]]:
    """``(size, mtime_ns)``; both None for a directory, a track dir, or a missing file."""
    if kind == "per_user":
        return None, None
    try:
        st = os.stat(path)
    except OSError:
        return None, None
    if stat_mod.S_ISDIR(st.st_mode):
        return None, None
    return st.st_size, st.st_mtime_ns


# ---------------------------------------------------------------------------
# Owners and rows
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Owner:
    """What a file belongs to. ``id`` is ``transcripts.id``, ``profiles.id``,
    ``campaigns.id`` (int), or ``recordings.id`` (str)."""

    kind: OwnerKind
    id: int | str

    @classmethod
    def for_path(cls, md_path: Path, conn: Optional[sqlite3.Connection] = None, *,
                 data_dir: Optional[Path] = None,
                 output_dir: Optional[Path] = None) -> Optional["Owner"]:
        """The transcript owner of the ``.md`` at ``md_path``, or None."""
        from .transcript_store import locate_path

        loc = locate_path(Path(md_path), conn=conn, data_dir=data_dir, output_dir=output_dir)
        return cls("transcript", loc.id) if loc else None

    @classmethod
    def for_profile_key(cls, key: str, conn: Optional[sqlite3.Connection] = None, *,
                        data_dir: Optional[Path] = None) -> Optional["Owner"]:
        with _use(conn, data_dir, write=False) as c:
            row = c.execute("SELECT id FROM profiles WHERE key = ?", (_nfc(key),)).fetchone()
        return cls("profile", row["id"]) if row else None

    @classmethod
    def for_campaign_slug(cls, slug: str, conn: Optional[sqlite3.Connection] = None, *,
                          data_dir: Optional[Path] = None) -> Optional["Owner"]:
        with _use(conn, data_dir, write=False) as c:
            row = c.execute("SELECT id FROM campaigns WHERE slug = ?", (_nfc(slug),)).fetchone()
        return cls("campaign", row["id"]) if row else None

    @classmethod
    def for_recording(cls, rec_id: str, conn: Optional[sqlite3.Connection] = None, *,
                      data_dir: Optional[Path] = None) -> Optional["Owner"]:
        with _use(conn, data_dir, write=False) as c:
            row = c.execute("SELECT id FROM recordings WHERE id = ?", (rec_id,)).fetchone()
        return cls("recording", row["id"]) if row else None


@dataclass(frozen=True)
class FileRow:
    id: int
    kind: str
    root: str
    rel_path: str
    label: Optional[str]
    owner: Owner
    size: Optional[int]
    mtime_ns: Optional[int]
    path: Path


def _owner_of(row: sqlite3.Row) -> Owner:
    for kind, column in _OWNER_COLUMN.items():
        if row[column] is not None:
            return Owner(kind, row[column])  # type: ignore[arg-type]
    raise ValueError("files row has no owner")  # the schema's CHECK forbids it


def _file_row(row: sqlite3.Row, r: Roots) -> FileRow:
    return FileRow(
        id=row["id"], kind=row["kind"], root=row["root"], rel_path=row["rel_path"],
        label=row["label"], owner=_owner_of(row), size=row["size"],
        mtime_ns=row["mtime_ns"], path=r.path(row["root"], row["rel_path"]),
    )


def _check_kind(kind: str, owner: Owner) -> None:
    if kind not in ROOT_OF_KIND:
        raise ValueError(f"unknown file kind: {kind!r}")
    if _OWNER_OF_KIND[kind] != owner.kind:
        raise ValueError(f"a {kind} file belongs to a {_OWNER_OF_KIND[kind]}, not a {owner.kind}")


def _slot_clause(owner: Owner, kind: str, label: Optional[str]) -> tuple[str, tuple]:
    column = _OWNER_COLUMN[owner.kind]
    return (f"{column} = ? AND kind = ? AND coalesce(label, '') = ?",
            (owner.id, kind, label or ""))


def _find_by_path(conn: sqlite3.Connection, root: str, rel: str,
                  fold: bool) -> Optional[sqlite3.Row]:
    row = conn.execute("SELECT * FROM files WHERE root = ? AND rel_path = ?",
                       (root, rel)).fetchone()
    if row is not None or not (fold or not rel.isascii()):
        return row
    want = _key(rel, fold)
    for candidate in conn.execute("SELECT * FROM files WHERE root = ?", (root,)):
        if _key(candidate["rel_path"], fold) == want:
            return candidate
    return None


# ---------------------------------------------------------------------------
# Register, forget, look up
# ---------------------------------------------------------------------------

def add(path: Path, *, kind: str, owner: Owner, label: Optional[str] = None,
        conn: Optional[sqlite3.Connection] = None, data_dir: Optional[Path] = None,
        output_dir: Optional[Path] = None) -> Optional[Path]:
    """Register ``path`` as ``owner``'s file of ``kind``.

    Returns the path this replaced when the owner already had a file in that
    slot, else None. For a ``transcript`` the "replaced" path can be the same
    file spelled differently, so only ``set_audio`` ever unlinks it.

    Raises ``ValueError`` for a path outside the kind's roots (or an audio file
    under ``<data>/recordings/``, which belongs to the recording), and
    ``OwnershipConflict`` when the path or slot belongs to something else.
    A file that doesn't exist yet is registered without stats.
    """
    _check_kind(kind, owner)
    path = Path(path)
    with _use(conn, data_dir, write=True) as c:
        r = roots(c, data_dir=data_dir, output_dir=output_dir)
        if kind == "audio":
            recordings = Path(os.path.realpath(r.data / "recordings"))
            if Path(os.path.realpath(path)).is_relative_to(recordings):
                raise ValueError("a recording's audio belongs to the recording, not a transcript")
        root, rel = r.place(path, kind)
        size, mtime = _stat(path, kind)
        fold = r.fold(root, rel)
        same = _find_by_path(c, root, rel, fold)
        if same is not None:
            if (_owner_of(same) != owner or same["kind"] != kind
                    or (same["label"] or "") != (label or "")):
                raise OwnershipConflict(f"{rel} is already registered to another file")
            if size is None:
                c.execute("UPDATE files SET rel_path = ? WHERE id = ?", (rel, same["id"]))
            else:
                c.execute("UPDATE files SET rel_path = ?, size = ?, mtime_ns = ? WHERE id = ?",
                          (rel, size, mtime, same["id"]))
            return None

        clause, params = _slot_clause(owner, kind, label)
        slot = c.execute(f"SELECT * FROM files WHERE {clause}", params).fetchone()
        if slot is not None:
            old = r.path(slot["root"], slot["rel_path"])
            try:
                c.execute("UPDATE files SET root = ?, rel_path = ?, size = ?, mtime_ns = ? "
                          "WHERE id = ?", (root, rel, size, mtime, slot["id"]))
            except sqlite3.IntegrityError as exc:
                if "UNIQUE" in str(exc):
                    raise OwnershipConflict(f"{rel} is already registered") from exc
                raise
            return old

        try:
            c.execute(
                f"INSERT INTO files (kind, root, rel_path, label, {_OWNER_COLUMN[owner.kind]}, "
                "size, mtime_ns) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (kind, root, rel, label, owner.id, size, mtime),
            )
        except sqlite3.IntegrityError as exc:
            if "UNIQUE" in str(exc):
                raise OwnershipConflict(f"{rel} is already registered") from exc
            raise
    return None


def add_if_owned(path: Path, *, kind: str, owner: Optional[Owner],
                 label: Optional[str] = None, conn: Optional[sqlite3.Connection] = None,
                 data_dir: Optional[Path] = None,
                 output_dir: Optional[Path] = None) -> Optional[Path]:
    """Best-effort :func:`add` for write sites; never raises.

    Returns None without registering when there is no owner or the path is
    outside the kind's root (a CLI ``--output`` file). A failed add is logged
    as a warning. Catching a statement-level error inside the caller's
    transaction leaves that transaction usable.
    """
    if owner is None:
        log.debug("No owner for %s; not registered", path)
        return None
    try:
        return add(path, kind=kind, owner=owner, label=label, conn=conn,
                   data_dir=data_dir, output_dir=output_dir)
    except ValueError as exc:
        log.debug("Not registered (%s): %s", path, exc)
    except (sqlite3.Error, OwnershipConflict, OSError) as exc:
        log.warning("Could not register %s: %s", path, exc)
    return None


def _delete_rows(c: sqlite3.Connection, rows: list[sqlite3.Row], r: Roots) -> list[Path]:
    removed = []
    for row in rows:
        c.execute("DELETE FROM files WHERE id = ?", (row["id"],))
        removed.append(r.path(row["root"], row["rel_path"]))
    return removed


def rows_at(c: sqlite3.Connection, path: Path, r: Roots) -> list[sqlite3.Row]:
    """The rows naming ``path`` under any root (NFC, casefolded where that
    root's filesystem ignores case)."""
    found: list[sqlite3.Row] = []
    for root, rel in r.readings(Path(path)):
        row = _find_by_path(c, root, rel, r.fold(root, rel))
        if row is not None and row["id"] not in {f["id"] for f in found}:
            found.append(row)
    return found


def forget(path: Path, conn: Optional[sqlite3.Connection] = None, *,
           data_dir: Optional[Path] = None, output_dir: Optional[Path] = None) -> list[Path]:
    """Remove the row for ``path``. Returns the absolute paths of the rows removed."""
    with _use(conn, data_dir, write=True) as c:
        r = roots(c, data_dir=data_dir, output_dir=output_dir)
        return _delete_rows(c, rows_at(c, path, r), r)


def forget_kind(owner: Owner, kind: str, label: Optional[str] = None,
                conn: Optional[sqlite3.Connection] = None, *,
                data_dir: Optional[Path] = None,
                output_dir: Optional[Path] = None) -> list[Path]:
    """Remove ``owner``'s rows of ``kind``: the one with ``label``, or all when
    ``label`` is None. Returns the absolute paths removed."""
    column = _OWNER_COLUMN[owner.kind]
    with _use(conn, data_dir, write=True) as c:
        r = roots(c, data_dir=data_dir, output_dir=output_dir)
        sql = f"SELECT * FROM files WHERE {column} = ? AND kind = ?"
        params: list = [owner.id, kind]
        if label is not None:
            sql += " AND label = ?"
            params.append(label)
        return _delete_rows(c, c.execute(sql, params).fetchall(), r)


def is_registered(path: Path, conn: Optional[sqlite3.Connection] = None, *,
                  data_dir: Optional[Path] = None, output_dir: Optional[Path] = None) -> bool:
    """Whether any row names ``path``."""
    with _use(conn, data_dir, write=False) as c:
        return bool(rows_at(c, path, roots(c, data_dir=data_dir, output_dir=output_dir)))


def files_for(owner: Owner, conn: Optional[sqlite3.Connection] = None, *,
              data_dir: Optional[Path] = None,
              output_dir: Optional[Path] = None) -> list[FileRow]:
    with _use(conn, data_dir, write=False) as c:
        r = roots(c, data_dir=data_dir, output_dir=output_dir)
        rows = c.execute(
            f"SELECT * FROM files WHERE {_OWNER_COLUMN[owner.kind]} = ? ORDER BY id",
            (owner.id,),
        ).fetchall()
    return [_file_row(row, r) for row in rows]


def file_for(owner: Owner, kind: str, label: Optional[str] = None,
             conn: Optional[sqlite3.Connection] = None, *,
             data_dir: Optional[Path] = None,
             output_dir: Optional[Path] = None) -> Optional[FileRow]:
    clause, params = _slot_clause(owner, kind, label)
    with _use(conn, data_dir, write=False) as c:
        r = roots(c, data_dir=data_dir, output_dir=output_dir)
        row = c.execute(f"SELECT * FROM files WHERE {clause}", params).fetchone()
    return _file_row(row, r) if row else None


def paths_for_delete(owner: Owner, conn: sqlite3.Connection, *,
                     data_dir: Optional[Path] = None,
                     output_dir: Optional[Path] = None) -> list[Path]:
    """Every file ``owner`` has a row for.

    Call inside the delete transaction, before the owner row goes (the
    cascade removes the rows), then :func:`unlink_paths` after the commit.
    """
    return [r.path for r in files_for(owner, conn, data_dir=data_dir, output_dir=output_dir)]


def unlink_paths(paths: Iterable[Path]) -> list[Path]:
    """Delete files (and track directories) after the owner's commit.

    Returns the paths that couldn't be removed (e.g. held open on Windows).
    Their rows are already gone, so :func:`sync` lists them as unclaimed.
    """
    failed: list[Path] = []
    for path in paths:
        path = Path(path)
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("Could not delete %s: %s", path, exc)
            failed.append(path)
    return failed


# ---------------------------------------------------------------------------
# Move, repoint, refresh
# ---------------------------------------------------------------------------

def _same_file(src: Path, dst: Path) -> bool:
    """Whether ``dst`` names the file ``src`` already is (a case-only rename)."""
    try:
        return os.path.samefile(src, dst)
    except OSError:
        return (src.parent == dst.parent
                and _key(src.name, True) == _key(dst.name, True)
                and _fold(dst.parent))


def _same_dir(src: Path, dst: Path, fold: bool) -> bool:
    """Whether two directories name the same place, comparing NFC and case."""
    a, b = Path(os.path.realpath(src)), Path(os.path.realpath(dst))
    try:
        if os.path.samefile(a, b):
            return True
    except OSError:
        pass
    return _key(str(a), fold) == _key(str(b), fold)


def move(row: FileRow, new_path: Path, *, data_dir: Optional[Path] = None,
         output_dir: Optional[Path] = None) -> MoveResult:
    """Move ``row``'s file to ``new_path`` and re-point its row.

    Call after the owner's transaction commits. Returns ``"missing"`` (and
    forgets the row) when the source is gone, ``"conflict"`` when the target
    is a different existing file, and ``"error"`` when the move fails (e.g. a
    Windows sharing violation), leaving the row unchanged. Raises when the
    row can't be updated after the file moved; the file is moved back first.
    """
    src, dst = row.path, Path(new_path)
    # Roots.place resolves only the folder: on Windows realpath(dst) returns
    # the source's spelling during a case-only rename.
    new_root, new_rel = roots(data_dir=data_dir, output_dir=output_dir).place(dst, row.kind)
    if not os.path.lexists(src):
        forget_id(row.id, data_dir=data_dir)
        # Needs attention lists missing rows from the last sync's report.
        drop_from_report(data_dir, output_dir, file_ids=[row.id])
        return "missing"
    if os.path.lexists(dst) and not _same_file(src, dst):
        return "conflict"
    try:
        if not move_file(src, dst):
            return "error"
    except OSError as exc:
        log.warning("Could not move %s to %s: %s", src, dst, exc)
        return "error"
    size, mtime = _stat(dst, row.kind)
    try:
        with db.transaction(data_dir) as c:
            c.execute("UPDATE files SET root = ?, rel_path = ?, size = coalesce(?, size), "
                      "mtime_ns = coalesce(?, mtime_ns) WHERE id = ?",
                      (new_root, new_rel, size, mtime, row.id))
    except BaseException:
        try:
            move_file(dst, src)
        except OSError:
            log.error("Could not move %s back to %s", dst, src)
        raise
    return "moved"


_CROSS_DEVICE_ERRNOS = {errno.EXDEV}
_CROSS_DEVICE_WINERRORS = {17}  # ERROR_NOT_SAME_DEVICE


def _is_cross_device(exc: OSError) -> bool:
    return (exc.errno in _CROSS_DEVICE_ERRNOS
            or getattr(exc, "winerror", None) in _CROSS_DEVICE_WINERRORS)


def _sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def copy_verified(src: Path, dst: Path) -> None:
    """Copy ``src`` to ``dst`` through a temp file beside ``dst``, fsynced and
    checked (size and SHA-256) before it takes the name. ``src`` is left in
    place. Raises ``OSError`` on any failure, leaving ``dst`` untouched."""
    from .transcript_store import TEMP_PREFIX, _replace

    src, dst = Path(src), Path(dst)
    tmp = dst.with_name(f"{TEMP_PREFIX}{dst.name}.copy-{os.getpid()}")
    try:
        with open(src, "rb") as fin, open(tmp, "wb") as fout:
            shutil.copyfileobj(fin, fout, 1 << 20)
            fout.flush()
            os.fsync(fout.fileno())
        shutil.copystat(src, tmp)
        if os.path.getsize(tmp) != os.path.getsize(src) or _sha256(tmp) != _sha256(src):
            raise OSError(f"copy of {src.name} did not verify")
        if not _replace(tmp, dst):
            raise OSError(f"{dst.name} is locked by another program")
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            log.warning("Could not remove the temp copy %s", tmp.name)


def move_file(src: Path, dst: Path) -> bool:
    """Move a file: a rename when ``src`` and ``dst`` are on one volume, else
    copy, verify, delete (a campaign root on another drive, a container
    mount). Returns False when Windows held the file through every retry.

    After a verified copy the original is deleted; if that fails the new copy
    still stands and the original is left for Needs attention.
    """
    from .transcript_store import _replace

    try:
        return _replace(src, dst)
    except OSError as exc:
        if not _is_cross_device(exc) or os.path.isdir(src):
            raise
    copy_verified(src, dst)
    try:
        os.unlink(src)
    except OSError as exc:
        log.warning("Moved %s by copying, but could not delete the original: %s", src.name, exc)
    return True


def forget_id(file_id: int, conn: Optional[sqlite3.Connection] = None, *,
              data_dir: Optional[Path] = None) -> None:
    """Remove one row by id."""
    with _use(conn, data_dir, write=True) as c:
        c.execute("DELETE FROM files WHERE id = ?", (file_id,))


def repoint(row: FileRow, new_path: Path, conn: Optional[sqlite3.Connection] = None, *,
            data_dir: Optional[Path] = None, output_dir: Optional[Path] = None) -> None:
    """Point ``row`` at a file that has already moved (renamed outside wisper)."""
    new_path = Path(new_path)
    size, mtime = _stat(new_path, row.kind)
    with _use(conn, data_dir, write=True) as c:
        root, rel = roots(c, data_dir=data_dir, output_dir=output_dir).place(new_path, row.kind)
        c.execute("UPDATE files SET root = ?, rel_path = ?, size = coalesce(?, size), "
                  "mtime_ns = coalesce(?, mtime_ns) WHERE id = ?",
                  (root, rel, size, mtime, row.id))


def repoint_rel(conn: sqlite3.Connection, file_id: int, rel_path: str) -> None:
    """Point a row at a new stored path, unchanged on disk (a folder rename)."""
    conn.execute("UPDATE files SET rel_path = ? WHERE id = ?", (rel_path, file_id))


def repoint_stored(conn: sqlite3.Connection, file_id: int, root: str, rel_path: str) -> None:
    """Point a row at a new ``(root, rel_path)`` its file was already copied to
    (a campaign root move commits every row this way in one transaction)."""
    conn.execute("UPDATE files SET root = ?, rel_path = ? WHERE id = ?",
                 (root, rel_path, file_id))


def refresh(row: FileRow, conn: Optional[sqlite3.Connection] = None, *,
            data_dir: Optional[Path] = None) -> None:
    """Re-stat ``row``'s file. A missing file keeps its last observed stats."""
    size, mtime = _stat(row.path, row.kind)
    if size is None:
        return
    with _use(conn, data_dir, write=True) as c:
        c.execute("UPDATE files SET size = ?, mtime_ns = ? WHERE id = ?",
                  (size, mtime, row.id))


# ---------------------------------------------------------------------------
# Sync: the registry vs. the disk
# ---------------------------------------------------------------------------

@dataclass
class SyncReport:
    registered: list[Path] = field(default_factory=list)
    refreshed: list[Path] = field(default_factory=list)
    missing: list[FileRow] = field(default_factory=list)   # rows whose file is gone
    unclaimed: list[Path] = field(default_factory=list)    # pattern files with no owner
    errors: list[str] = field(default_factory=list)


@dataclass
class _Found:
    kind: str
    path: Path
    root: str
    owner: Optional[Owner]
    label: Optional[str] = None
    registrable: bool = True   # False for files that are only ever listed


_reports: dict[tuple[str, str], SyncReport] = {}
_last_run: dict[tuple[str, str], float] = {}
_state_lock = threading.Lock()


def _state_key(data: Path, output: Path) -> tuple[str, str]:
    return os.path.realpath(data), os.path.realpath(output)


def last_report(data_dir: Optional[Path] = None,
                output_dir: Optional[Path] = None) -> Optional[SyncReport]:
    """The most recent :func:`sync` result for these directories, if any."""
    data, output = _dirs(data_dir, output_dir)
    return _reports.get(_state_key(data, output))


def drop_from_report(data_dir: Optional[Path] = None, output_dir: Optional[Path] = None, *,
                     file_ids: Iterable[int] = (), paths: Iterable[Path] = ()) -> None:
    """Remove handled entries (forgotten rows, deleted files) from the cached report."""
    data, output = _dirs(data_dir, output_dir)
    report = _reports.get(_state_key(data, output))
    if report is None:
        return
    ids = set(file_ids)
    gone = {os.path.realpath(p) for p in paths}
    with _state_lock:
        report.missing = [r for r in report.missing if r.id not in ids]
        report.unclaimed = [p for p in report.unclaimed if os.path.realpath(p) not in gone]


def reset_state() -> None:
    """Forget every cached report and throttle timestamp (tests)."""
    with _state_lock:
        _reports.clear()
        _last_run.clear()


def sync_if_due(output_dir: Optional[Path] = None, data_dir: Optional[Path] = None, *,
                interval_s: float = SYNC_INTERVAL_S, busy_timeout_ms: Optional[int] = 500,
                force: bool = False) -> Optional[SyncReport]:
    """:func:`sync`, unless one ran for these directories within ``interval_s``.

    Used by page loads: a short busy timeout keeps a view from waiting on a
    busy database. Returns None when skipped.
    """
    data, output = _dirs(data_dir, output_dir)
    key = _state_key(data, output)
    now = time.monotonic()
    if not force and now - _last_run.get(key, -interval_s - 1.0) < interval_s:
        return None
    _last_run[key] = now
    return sync(output, data, busy_timeout_ms=busy_timeout_ms)


def _output_candidates(name: str) -> list[tuple[str, str, Optional[str]]]:
    """``(kind, stem, label)`` readings of an output-root file name, most likely first."""
    lower = name.lower()
    if lower.endswith(".summary.md"):
        return [("summary", name[:-len(".summary.md")], None)]
    if lower.endswith(".md"):
        return [("transcript", name[:-3], None)]
    if lower.endswith(".md.bak"):
        return [("backup", name[:-len(".md.bak")], None)]
    if name.endswith("_diar.json"):
        return [("sidecar", name[:-len("_diar.json")], None)]
    if name.endswith((".mp3", ".txt")) and "_excerpt_" in name:
        kind = "excerpt" if name.endswith(".mp3") else "excerpt_text"
        found = []
        at = name.rfind("_excerpt_")
        while at != -1:
            label = name[at + len("_excerpt_"):-4]
            if at > 0 and label:
                found.append((kind, name[:at], label))
            at = name.rfind("_excerpt_", 0, at)
        return found
    if lower.endswith(".flac"):
        return [("audio", name[:-5], None)]
    return []


def _digest_candidate(name: str, folder: str) -> Optional[tuple[str, Optional[str]]]:
    """``(kind, label)`` when ``name`` is this campaign's combined summary or a
    recap, else None."""
    from .campaign_folders import combined_summary_name, recap_name

    # combined_summary_name/recap_name take the folder, so match the fixed tail.
    if _key(name, True) == _key(combined_summary_name(folder), True):
        return ("combined_summary", None)
    prefix = f"{folder} Recap \u2014 "
    if name.startswith(prefix) and name.endswith(".md"):
        stem = name[len(prefix):-3]
        if stem:
            return ("recap", stem)
    return None


def _scan_output(directory: Path, owner_by_stem: dict[str, Owner],
                 fold: bool, journal: Optional[str] = None,
                 digest_owner: Optional[Owner] = None,
                 folder: Optional[str] = None) -> list[_Found]:
    """Files in one transcript directory (the root or a campaign folder).

    ``journal`` is the campaign folder's journal file name and
    ``digest_owner`` its campaign: both are never sessions. ``folder`` is the
    campaign's folder name, which its documents are named after (a folder
    outside the output root is named ``<subfolder>``, not ``<folder>``).
    """
    from .transcript_store import TEMP_PREFIX
    found = []
    try:
        entries = sorted(os.scandir(directory), key=lambda e: e.name)
    except OSError:
        return found
    for entry in entries:
        name = entry.name
        if name.startswith(TEMP_PREFIX):
            continue
        if journal is not None and _key(name, fold) == _key(journal, fold):
            continue
        try:
            if not entry.is_file():
                continue
        except OSError:
            continue
        if digest_owner is not None:
            digest = _digest_candidate(name, folder if folder is not None else directory.name)
            if digest is not None:
                kind, label = digest
                found.append(_Found(kind, Path(entry.path), "output", digest_owner, label))
                continue
        candidates = _output_candidates(name)
        if not candidates:
            continue
        owner, picked = None, candidates[0]
        for cand in candidates:
            owner = owner_by_stem.get(_key(cand[1], fold))
            if owner is not None:
                picked = cand
                break
        kind, _stem, label = picked
        # An unregistered .flac may be the user's own file: it is only ever listed.
        found.append(_Found(kind, Path(entry.path), "output", owner, label,
                            registrable=(kind != "audio")))
    return found


def _scan_data(data: Path, in_output, recordings: dict[str, str],
               profiles: dict[str, Owner], transcript_ids: Iterable[int] = ()) -> list[_Found]:
    found = []
    ids = set(transcript_ids)

    def listing(directory: Path) -> list[Path]:
        try:
            return sorted(directory.iterdir())
        except OSError:
            return []

    rec_root = data / "recordings"
    if not in_output(rec_root):
        for rec_dir in listing(rec_root):
            if not rec_dir.is_dir() or in_output(rec_dir):
                continue
            status = recordings.get(rec_dir.name)
            if status in _ACTIVE_CAPTURE:
                continue
            owner = Owner("recording", rec_dir.name) if status is not None else None
            for kind, names in (("combined", ("combined.flac", "combined.wav")),
                                ("live_draft", ("live_transcript.md",)),
                                ("listen", ("listen.flac",))):
                for name in names:
                    if (rec_dir / name).is_file():
                        found.append(_Found(kind, rec_dir / name, "data", owner))
            for track in listing(rec_dir / "per-user"):
                if track.is_dir() and (track.name in ("mic", "system") or track.name.isdigit()):
                    found.append(_Found("per_user", track, "data", owner, track.name))
    clips = data / "profiles" / "embeddings"
    if not in_output(clips):
        for clip in listing(clips):
            if clip.suffix == ".mp3" and clip.is_file():
                found.append(_Found("reference_clip", clip, "data", profiles.get(_nfc(clip.stem))))
    from .transcript_store import TEMP_PREFIX

    files = data / TRANSCRIPT_FILES_DIR
    if not in_output(files):
        for tdir in listing(files):
            # wisper's own folder: `<transcript id>/<name>`, owned by that transcript.
            if not tdir.name.isdigit() or not tdir.is_dir():
                continue
            tid = int(tdir.name)
            owner = Owner("transcript", tid) if tid in ids else None
            for path in listing(tdir):
                if path.name.startswith(TEMP_PREFIX) or not path.is_file():
                    continue
                for kind, _stem, label in _output_candidates(path.name)[:1]:
                    if kind in DETACHED_KINDS:
                        found.append(_Found(kind, path, "data", owner, label))
    return found


def _scan_journals(folders: list[tuple[int, Path, str]]) -> list[_Found]:
    """A claimed campaign's journal, if the file is there: ``(campaign id, its
    folder, the folder name the journal is named after)``. Unclaimed folders
    and folders mid-rename are not wisper's to read."""
    from .campaign_folders import journal_name

    found = []
    for cid, directory, folder in folders:
        path = directory / journal_name(folder)
        if path.is_file():
            found.append(_Found("journal", path, "output", Owner("campaign", cid)))
    return found


def sync(output_dir: Optional[Path] = None, data_dir: Optional[Path] = None, *,
         busy_timeout_ms: Optional[int] = None, scan_only: bool = False) -> SyncReport:
    """Bring the registry in line with the disk, without deleting anything.

    - A pattern file whose owner exists and has no row of that kind and label
      is registered. An unregistered ``.flac`` is only listed.
    - A row whose stats changed is refreshed.
    - A row whose file is gone is listed as ``missing`` (stats kept; a missing
      ``.md`` is ``transcripts.missing_since``'s business).
    - A pattern file with no owner, or a second file for an owned slot, is
      listed as ``unclaimed``.

    The disk is scanned outside any transaction, then changes are written in
    short batches with compare-and-set, re-statting each new path first.
    Errors are collected per file; this never raises. With ``scan_only`` the
    report is computed the same way but nothing is written: files that
    would be registered or refreshed are not, and the report is not cached.
    """
    report = SyncReport()
    try:
        data, output = _dirs(data_dir, output_dir)
    except Exception as exc:  # unusable directories: nothing to do
        report.errors.append(f"sync could not start: {exc}")
        return report
    try:
        _sync(report, data, output, data_dir, busy_timeout_ms, scan_only)
    except (sqlite3.Error, OSError) as exc:
        report.errors.append(f"sync stopped: {exc}")
        log.warning("File sync stopped: %s", exc)
    except Exception as exc:
        report.errors.append(f"sync failed: {exc}")
        log.warning("File sync failed", exc_info=True)
    if not scan_only:
        with _state_lock:
            _reports[_state_key(data, output)] = report
    return report


def _sync(report: SyncReport, data: Path, output: Path, data_dir_arg: Optional[Path],
          busy_timeout_ms: Optional[int], scan_only: bool = False) -> None:
    fold = _fold(output)
    data_real = Path(os.path.realpath(data))
    out_real = Path(os.path.realpath(output))
    skip_output = out_real == data_real or out_real.is_relative_to(data_real)

    def in_output(p: Path) -> bool:
        return skip_output and Path(os.path.realpath(p)).is_relative_to(out_real)

    with _use(None, data_dir_arg, write=False, busy_timeout_ms=busy_timeout_ms) as c:
        r_ = roots(c, data_dir=data_dir_arg, output_dir=output)
        stems = {r["id"]: r["stem"] for r in c.execute("SELECT id, stem FROM transcripts")}
        recordings = {r["id"]: r["capture_status"]
                      for r in c.execute("SELECT id, capture_status FROM recordings")}
        profiles = {_nfc(r["key"]): Owner("profile", r["id"])
                    for r in c.execute("SELECT id, key FROM profiles")}
        journal_folders = [
            (r["id"], r_.campaign_dir(r["id"], r["folder"]), r["folder"]) for r in c.execute(
                "SELECT id, folder FROM campaigns WHERE folder_claimed = 1 "
                "AND folder_pending IS NULL AND root_move_pending = 0")]
        db_rows = c.execute("SELECT * FROM files ORDER BY id").fetchall()
        # The directory a transcript's `.md` is in, from its `transcript` row,
        # else the directory its campaign assignment expects.
        folder_of = {r["id"]: r["folder"] for r in c.execute(
            "SELECT id, folder FROM campaigns")}
        md_dirs: dict[int, Path] = {}
        for r in c.execute("SELECT id, campaign_id FROM transcripts"):
            md_dirs[r["id"]] = r_.campaign_dir(r["campaign_id"], folder_of.get(r["campaign_id"]))
        for r in c.execute(
                "SELECT transcript_id, root, rel_path FROM files WHERE kind = 'transcript'"):
            md_dirs[r["transcript_id"]] = r_.path(r["root"], r["rel_path"]).parent
        from .transcript_store import transcript_dirs
        dirs = transcript_dirs(conn=c, output_dir=output)

    from .campaign_folders import journal_name
    rows = [_file_row(r, r_) for r in db_rows]
    by_path = {(r.root, _key(r.rel_path, r_.fold(r.root, r.rel_path))): r for r in rows}
    taken = {(r.owner, r.kind, r.label or "") for r in rows}

    # Rows: refresh changed stats, list the missing.
    refresh_rows: list[tuple[FileRow, int, int]] = []
    for r in rows:
        if not r_.reachable(r.root, r.rel_path):
            continue  # its campaign root is unavailable: not missing, not checked
        row_fold = r_.fold(r.root, r.rel_path)
        if r.kind == "transcript":
            want = _key(stems.get(r.owner.id, "") + ".md", row_fold)
            if _key(r.path.name, row_fold) != want:
                report.errors.append(
                    f"transcript row {r.rel_path!r} does not match its stem {stems.get(r.owner.id)!r}")
        if not os.path.lexists(r.path):
            if r.kind != "transcript":
                report.missing.append(r)
            continue
        size, mtime = _stat(r.path, r.kind)
        if size is not None and (size, mtime) != (r.size, r.mtime_ns):
            refresh_rows.append((r, size, mtime))

    # Files: register what has an owner and an empty slot, list the rest.
    scanned = (_scan_data(data, in_output, recordings, profiles, stems)
               + _scan_journals(journal_folders))
    for directory, cid in dirs:
        dir_fold = fold if cid is None or cid not in r_.campaigns else _fold(directory)
        # The owner of `<S><suffix>` is the transcript whose `.md` is beside it.
        owner_by_stem = {
            _key(stem, dir_fold): Owner("transcript", tid)
            for tid, stem in stems.items()
            if _same_dir(md_dirs.get(tid, output), directory, dir_fold)
        }
        folder = folder_of.get(cid) if cid is not None else None
        journal = journal_name(folder) if folder is not None else None
        digest_owner = Owner("campaign", cid) if cid is not None else None
        scanned += _scan_output(directory, owner_by_stem, dir_fold, journal, digest_owner,
                                folder)
    new_files: list[_Found] = []
    for f in scanned:
        try:
            f_root, rel = r_.place(f.path, f.kind)
        except ValueError:
            continue
        if (f_root, _key(rel, r_.fold(f_root, rel))) in by_path:
            continue
        slot = (f.owner, f.kind, f.label or "")
        if f.owner is None or not f.registrable or slot in taken:
            report.unclaimed.append(f.path)
            continue
        taken.add(slot)
        new_files.append(f)

    if scan_only:
        return

    # Writes: short transactions, nothing at all when nothing changed.
    for start in range(0, len(refresh_rows), _SYNC_BATCH):
        batch = refresh_rows[start:start + _SYNC_BATCH]
        try:
            with _use(None, data_dir_arg, write=True, busy_timeout_ms=busy_timeout_ms) as c:
                for r, size, mtime in batch:
                    new = _stat(r.path, r.kind)
                    if new[0] is None:
                        continue
                    cur = c.execute(
                        "UPDATE files SET size = ?, mtime_ns = ? WHERE id = ? AND rel_path = ? "
                        "AND size IS ? AND mtime_ns IS ?",
                        (new[0], new[1], r.id, r.rel_path, r.size, r.mtime_ns))
                    if cur.rowcount:
                        report.refreshed.append(r.path)
        except sqlite3.Error as exc:
            report.errors.append(f"could not refresh file records: {exc}")

    for start in range(0, len(new_files), _SYNC_BATCH):
        batch_files = new_files[start:start + _SYNC_BATCH]
        try:
            with _use(None, data_dir_arg, write=True, busy_timeout_ms=busy_timeout_ms) as c:
                for f in batch_files:
                    _insert_found(c, f, r_, report)
        except sqlite3.Error as exc:
            report.errors.append(f"could not register files: {exc}")


def _insert_found(c: sqlite3.Connection, f: _Found, r: Roots, report: SyncReport) -> None:
    assert f.owner is not None
    if not os.path.lexists(f.path):  # deleted since the scan
        return
    try:
        root, rel = r.place(f.path, f.kind)
        size, mtime = _stat(f.path, f.kind)
        c.execute(
            f"INSERT INTO files (kind, root, rel_path, label, {_OWNER_COLUMN[f.owner.kind]}, "
            "size, mtime_ns) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (f.kind, root, rel, f.label, f.owner.id, size, mtime))
        report.registered.append(f.path)
    except sqlite3.IntegrityError as exc:
        text = str(exc)
        if "UNIQUE" in text or "FOREIGN KEY" in text:
            return  # registered, or its owner deleted, since the scan
        report.errors.append(f"{f.path.name}: {text}")
    except (ValueError, OSError) as exc:
        report.errors.append(f"{f.path.name}: {exc}")
