"""Where a transcript's files are, and where they should be."""
from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Optional
from collections.abc import Iterable

from . import db, file_registry
from .atomic_files import existing_form, nfc
from .config import get_output_root

# ``find_by_stem(campaign_id=...)`` sentinel: any campaign, including the root.
ANY: Final = object()
# Diarization segments for the enrollment wizard; speakers live in the DB.
SIDECAR_SUFFIX = "_diar.json"


def safe_path(stem: str, suffix: str, output_dir: Optional[Path] = None) -> Optional[Path]:
    """``<output root>/<stem><suffix>``, or None if ``stem`` could escape it.

    Same two-layer guard as the routes (basename, then abspath/startswith):
    CodeQL recognises only ``os.path`` as a sanitiser.
    """
    if not stem or "\x00" in stem:
        return None
    safe = os.path.basename(stem)
    if safe != stem or safe in {".", ".."}:
        return None
    if output_dir is None:
        output_dir = get_output_root()
    base = os.path.abspath(str(output_dir))
    if not base.endswith(os.sep):
        base += os.sep
    target = os.path.abspath(os.path.join(base, f"{safe}{suffix}"))
    if not target.startswith(base):
        return None
    # Only a path already inside the base is probed on disk; re-checked after.
    target = existing_form(target)
    if not target.startswith(base):
        return None
    return Path(target)


def _resolved_dir(path: Path) -> Path:
    """A directory identity for comparison: ``realpath``, so symlinked roots match."""
    return Path(os.path.realpath(path))


def _dirs_equal(a: Path, b: Path, fold: bool) -> bool:
    """Whether two directories name the same place, comparing NFC and case."""
    ar, br = _resolved_dir(a), _resolved_dir(b)
    try:
        if os.path.samefile(ar, br):
            return True
    except OSError:
        pass
    return file_registry._key(str(ar), fold) == file_registry._key(str(br), fold)


@dataclass(frozen=True)
class Located:
    """A transcript's identity and where each of its files is.

    Where a transcript *is* comes from its ``transcript`` row and the other
    ``files`` rows; where it *should be* comes from ``transcripts.campaign_id``
    (``expected_dir``). ``locate`` fills the derived facts (``target_blocked``,
    ``fold``) so the properties on this dataclass stay pure.
    """

    id: int
    stem: str                    # transcripts.stem (NFC)
    campaign_id: Optional[int]
    expected_dir: Path           # output root, or output root / campaigns.folder
    md: Path                     # its `transcript` files row; else expected_dir / f"{stem}.md"
    missing: bool                # missing_since IS NOT NULL
    companions: dict             # (kind, label or "") -> Path, from its files rows
    target_blocked: bool         # campaign folder is taken, pending, or claimed-and-missing
    fold: bool                   # the output root's file_registry._fold
    # Companion keys kept in the data dir by design (a campaign root's
    # non-Markdown files, ``transcript-files/<id>/``): never misplaced.
    detached: frozenset = frozenset()
    # Companion keys beside the ``.md`` that belong elsewhere: a non-Markdown
    # file in a campaign root's folder, which goes to the data dir.
    strays: frozenset = frozenset()
    # Where new non-Markdown companions go when that isn't :attr:`dir`
    # (``<data>/transcript-files/<id>`` for a ``.md`` under a campaign root).
    files_dir: Optional[Path] = None

    @property
    def dir(self) -> Path:
        """The directory the ``.md`` is in."""
        return self.md.parent

    @property
    def companion_dir(self) -> Path:
        """Where its audio, ``_diar.json``, excerpt clips, and ``.md.bak`` go:
        :attr:`dir`, or the data dir for a ``.md`` under a campaign root."""
        return self.files_dir if self.files_dir is not None else self.dir

    @property
    def misplaced(self) -> bool:
        """Whether the files are not where the campaign assignment says.

        False when the target folder can't be written to right now (taken,
        pending rename, or claimed-and-missing): those have their own Needs
        attention entries. Otherwise true when the ``.md`` is elsewhere, or a
        registered companion stayed behind in a different directory.
        """
        if self.target_blocked:
            return False
        if not _dirs_equal(self.dir, self.expected_dir, self.fold) or self.strays:
            return True
        for key, path in self.companions.items():
            if key in self.detached:
                continue
            if not _dirs_equal(path.parent, self.dir, self.fold):
                return True
        return False

    def companion(self, suffix: str) -> Path:
        """The path of a companion with ``suffix`` (``.summary.md``, ``_diar.json``,
        ``.flac``, ``.md.bak``), preferring its registered ``files`` row.

        Registered rows win, so a partial rename or move still finds its files.
        Falls back to ``<stem><suffix>`` in :attr:`dir`; raises ``ValueError``
        when that name could escape the directory.
        """
        kind = {
            ".summary.md": "summary",
            SIDECAR_SUFFIX: "sidecar",
            ".flac": "audio",
            ".md.bak": "backup",
        }.get(suffix)
        if kind is not None:
            row = self.companions.get((kind, ""))
            if row is not None:
                return row
        base = self.dir if suffix == ".summary.md" else self.companion_dir
        path = safe_path(self.stem, suffix, base)
        if path is None:
            raise ValueError(f"invalid companion name: {self.stem!r}{suffix}")
        return path


def expected_dir(campaign_id: Optional[int], conn: Optional[sqlite3.Connection] = None, *,
                 output_dir: Optional[Path] = None) -> Path:
    """Where a transcript assigned to ``campaign_id`` belongs. Never creates it."""
    from .campaign_paths import campaign_dir

    output = Path(output_dir) if output_dir is not None else get_output_root()
    if campaign_id is None:
        return output
    try:
        return campaign_dir(campaign_id, conn, output_dir=output)
    except KeyError:
        return output


def _campaign_folder(conn: sqlite3.Connection, campaign_id: Optional[int]) -> Optional[tuple]:
    """``(folder, folder_pending, folder_claimed, root_path, subfolder,
    root_move_pending)`` for a campaign, else None."""
    if campaign_id is None:
        return None
    row = conn.execute(
        "SELECT folder, folder_pending, folder_claimed, root_path, subfolder, root_move_pending "
        "FROM campaigns WHERE id = ?",
        (campaign_id,),
    ).fetchone()
    return None if row is None else (row[0], row[1], bool(row[2]), row[3], row[4], bool(row[5]))


def dir_campaign(directory: Path, conn: Optional[sqlite3.Connection] = None, *,
                 data_dir: Optional[Path] = None,
                 output_dir: Optional[Path] = None) -> tuple[bool, Optional[int]]:
    """The campaign a directory belongs to: ``(True, id)`` or ``(False, None)``.

    ``(True, None)`` is the output root. A claimed campaign folder is ``(True,
    id)``. A folder rename's ``folder_pending`` is accepted only while the old
    folder is gone or the two are the same directory, so a stale pending name
    doesn't capture the wrong directory.
    """
    output = Path(output_dir) if output_dir is not None else get_output_root()
    fold = file_registry._fold(output)
    if _dirs_equal(Path(directory), output, fold):
        return True, None
    if conn is not None:
        return _dir_campaign_in(conn, Path(directory), output, fold)
    with db.connection(data_dir) as c:
        return _dir_campaign_in(c, Path(directory), output, fold)


def _dir_campaign_in(conn: sqlite3.Connection, directory: Path,
                 output: Path, fold: bool) -> tuple[bool, Optional[int]]:
    """Whether ``directory`` is the output root or a claimed campaign folder
    (under the output root or a campaign root). A campaign mid root move owns
    neither folder until the move finishes."""
    from .campaign_paths import folder_path

    if _dirs_equal(directory, output, fold):
        return True, None
    rows = conn.execute(
        "SELECT id, folder, folder_pending, folder_claimed, root_path, subfolder, "
        "root_move_pending FROM campaigns"
    ).fetchall()
    for row in rows:
        cid, folder, pending, claimed = row[0], row[1], row[2], bool(row[3])
        if not claimed or row[6]:
            continue
        if row[4]:
            ext = folder_path(output, folder, row[4], row[5])
            if _dirs_equal(directory, ext, file_registry._fold(ext)
                           if ext.is_dir() else fold):
                return True, cid
            continue
        if _dirs_equal(directory, output / folder, fold):
            return True, cid
        if pending is not None and _dirs_equal(directory, output / pending, fold):
            old = output / folder
            if not old.is_dir() or _dirs_equal(old, output / pending, fold):
                return True, cid
    return False, None


def locate(transcript_id: int, conn: Optional[sqlite3.Connection] = None, *,
           data_dir: Optional[Path] = None,
           output_dir: Optional[Path] = None) -> Optional[Located]:
    """The :class:`Located` for transcript ``transcript_id``, or None.

    For a list of ids use :func:`locate_many`, which reads them together.
    """
    return locate_many([transcript_id], conn, data_dir=data_dir,
                       output_dir=output_dir).get(transcript_id)


def locate_many(transcript_ids: Iterable[int], conn: Optional[sqlite3.Connection] = None, *,
                data_dir: Optional[Path] = None,
                output_dir: Optional[Path] = None) -> dict[int, Located]:
    """The :class:`Located` of each id, in the order given; ids with no row are
    left out.

    Two queries and one read of the campaign roots, however many ids there
    are: the ``transcripts`` rows with their campaigns, then their ``files``
    rows.
    """
    output = Path(output_dir) if output_dir is not None else get_output_root()
    ids = list(transcript_ids)
    if not ids:
        return {}
    if conn is not None:
        return _locate_all(conn, ids, output, data_dir)
    with db.connection(data_dir) as c:
        return _locate_all(c, ids, output, data_dir)


def _locate_in(conn: sqlite3.Connection, transcript_id: int, output: Path,
               data_dir: Optional[Path] = None) -> Optional[Located]:
    return _locate_all(conn, [transcript_id], output, data_dir).get(transcript_id)


def _locate_all(conn: sqlite3.Connection, ids: list[int], output: Path,
                data_dir: Optional[Path]) -> dict[int, Located]:
    wanted = json.dumps(ids)
    rows = {r[0]: r for r in conn.execute(
        "SELECT t.id, t.stem, t.campaign_id, t.missing_since, c.folder "
        "FROM transcripts t LEFT JOIN campaigns c ON c.id = t.campaign_id "
        "WHERE t.id IN (SELECT value FROM json_each(?))", (wanted,))}
    files: dict[int, list] = {}
    for tid, *file in conn.execute(
            "SELECT transcript_id, kind, label, root, rel_path FROM files "
            "WHERE transcript_id IN (SELECT value FROM json_each(?)) ORDER BY id", (wanted,)):
        files.setdefault(tid, []).append(file)
    roots = file_registry.roots(conn, data_dir=data_dir, output_dir=output)
    # Many sessions share a campaign and a folder, and both facts read the disk.
    blocked: dict[Optional[int], bool] = {}
    outside: dict[Path, bool] = {}
    found = {}
    for transcript_id in ids:
        row = rows.get(transcript_id)
        if row is None:
            continue
        tid, stem, campaign_id, missing_since, folder = row
        expected = roots.campaign_dir(campaign_id, folder)
        external = campaign_id in roots.campaigns
        md, companions, detached, strays = _file_paths(files.get(tid, ()), roots, external)
        if md is None:
            md = expected / f"{stem}.md"
        if campaign_id not in blocked:
            blocked[campaign_id] = _target_blocked(conn, campaign_id, output)
        if md.parent not in outside:
            outside[md.parent] = _under_campaign_root(md.parent, roots)
        fold = (roots.fold("campaign", f"{campaign_id}/x") if external
                else roots.fold("output", ""))
        found[tid] = Located(
            tid, stem, campaign_id, expected, md, missing_since is not None, companions,
            blocked[campaign_id], fold, frozenset(detached), frozenset(strays),
            _transcript_files_dir(tid, roots) if outside[md.parent] else None)
    return found


def _file_paths(files: Iterable, roots: file_registry.Roots,
                external: bool) -> tuple[Optional[Path], dict, set, set]:
    """``(md, companions, detached, strays)`` from a transcript's ``files`` rows."""
    md = None
    companions: dict = {}
    detached: set = set()
    strays: set = set()
    for kind, label, root, rel_path in files:
        path = roots.path(root, rel_path)
        if kind == "transcript":
            if md is None:
                md = path
            continue
        key = (kind, label or "")
        if key in companions:
            continue
        companions[key] = path
        if root == "data" and external:
            detached.add(key)
        if kind in file_registry.DETACHED_KINDS and root == "campaign":
            strays.add(key)
    return md, companions, detached, strays


def _target_blocked(conn: sqlite3.Connection, campaign_id: Optional[int], output: Path) -> bool:
    """Whether the campaign's target folder can't be written to right now.

    True for an unclaimed folder holding files wisper doesn't own (taken), a
    folder rename or root move in progress (pending), a claimed folder gone
    from disk (missing), or a campaign root that isn't there (unavailable). A
    plain unassigned transcript (campaign_id None) is never blocked.
    """
    from .campaign_paths import folder_path, holds_only_wisper, root_available

    info = _campaign_folder(conn, campaign_id)
    if info is None:
        return False
    folder, pending, claimed, root_path, subfolder, moving = info
    if pending is not None or moving or not root_available(root_path):
        return True
    path = folder_path(output, folder, root_path, subfolder)
    if claimed or not path.is_dir():
        return claimed and not path.is_dir()
    return not holds_only_wisper(path, folder)


def locate_path(md_path: Path, conn: Optional[sqlite3.Connection] = None, *,
                data_dir: Optional[Path] = None,
                output_dir: Optional[Path] = None) -> Optional[Located]:
    """The :class:`Located` for the transcript ``.md`` at ``md_path``, or None.

    1. the ``transcript`` ``files`` row whose path matches (NFC, and casefolded
       when the filesystem ignores case);
    2. else, when ``md_path.parent`` is a transcript folder, the row with that
       campaign (``None`` for the root) and stem, but only if that row has no
       ``transcript`` files row of its own (a row already registered at another
       file isn't this file's session: this is a newcomer);
    3. else None.
    """
    md_path = Path(md_path)
    output = Path(output_dir) if output_dir is not None else get_output_root()
    if conn is not None:
        found = _locate_path_in(conn, md_path, output, data_dir)
    else:
        with db.connection(data_dir) as c:
            found = _locate_path_in(c, md_path, output, data_dir)
    if found is not None:
        loc = locate(found, conn=conn, data_dir=data_dir, output_dir=output)
        if loc is not None:
            return loc
    return None


def _locate_path_in(conn: sqlite3.Connection, md_path: Path, output: Path,
                    data_dir: Optional[Path] = None) -> Optional[int]:
    fold = file_registry._fold(output)
    roots = file_registry.roots(conn, data_dir=data_dir, output_dir=output)
    hits = [h for h in file_registry.rows_at(conn, md_path, roots) if h["root"] != "data"]
    if hits:
        hit = hits[0]
        return hit["transcript_id"] if hit["kind"] == "transcript" else None

    has_dir, campaign_id = _dir_campaign_in(conn, md_path.parent, output, fold)
    if not has_dir:
        return None
    stem = _path_stem(md_path)
    row = _stem_row(conn, campaign_id, stem)
    if row is None:
        return None
    tid = row[0]
    registered = conn.execute(
        "SELECT 1 FROM files WHERE transcript_id = ? AND kind = 'transcript' LIMIT 1", (tid,)
    ).fetchone()
    if registered is not None:
        return None
    return tid


def _stem_row(conn: sqlite3.Connection, campaign_id: Optional[int], stem: str):
    """The row named ``stem`` in a campaign, or in the root for ``None``.

    Two spellings, so each uses its partial unique index (``campaign_id IS ?``
    can use neither).
    """
    if campaign_id is None:
        return conn.execute(
            "SELECT id FROM transcripts WHERE campaign_id IS NULL AND stem = ?", (stem,)
        ).fetchone()
    return conn.execute(
        "SELECT id FROM transcripts WHERE campaign_id = ? AND stem = ?", (campaign_id, stem)
    ).fetchone()


def _path_stem(md_path: Path) -> str:
    return nfc(md_path.stem)


def find_by_stem(stem: str, conn: Optional[sqlite3.Connection] = None, *,
                 campaign_id=ANY, present_only: bool = False,
                 data_dir: Optional[Path] = None,
                 output_dir: Optional[Path] = None) -> list[Located]:
    """Every transcript named ``stem`` (NFC, then casefold where the filesystem
    ignores case), optionally narrowed to one campaign.

    ``campaign_id`` defaults to :data:`ANY`; ``None`` means the root only.
    ``present_only`` drops rows flagged missing (no disk check).
    """
    stem = nfc(stem)
    output = Path(output_dir) if output_dir is not None else get_output_root()
    if conn is not None:
        ids = _find_ids(conn, stem, campaign_id, present_only, output)
    else:
        with db.connection(data_dir) as c:
            ids = _find_ids(c, stem, campaign_id, present_only, output)
    return list(locate_many(ids, conn, data_dir=data_dir, output_dir=output).values())


def _find_ids(conn: sqlite3.Connection, stem: str, campaign_id, present_only: bool,
              output: Path) -> list[int]:
    fold = file_registry._fold(output)
    if campaign_id is ANY:
        ids = [r[0] for r in conn.execute("SELECT id FROM transcripts WHERE stem = ?", (stem,))]
    else:
        row = _stem_row(conn, campaign_id, stem)
        ids = [] if row is None else [row[0]]
    if fold:
        # Other case spellings of the name; the exact match above used an index.
        want = file_registry._key(stem, fold)
        if campaign_id is ANY:
            rows = conn.execute("SELECT id, stem FROM transcripts")
        elif campaign_id is None:
            rows = conn.execute("SELECT id, stem FROM transcripts WHERE campaign_id IS NULL")
        else:
            rows = conn.execute(
                "SELECT id, stem FROM transcripts WHERE campaign_id = ?", (campaign_id,)
            )
        ids += [r[0] for r in rows if r[0] not in ids and file_registry._key(r[1], fold) == want]
    if present_only and ids:
        placeholders = ",".join("?" * len(ids))
        present = {r[0] for r in conn.execute(
            f"SELECT id FROM transcripts WHERE id IN ({placeholders}) AND missing_since IS NULL",
            ids,
        )}
        ids = [i for i in ids if i in present]
    return sorted(ids)


def _dir_key(path: Path, fold: bool) -> str:
    return file_registry._key(str(_resolved_dir(path)), fold)


def _transcript_files_dir(transcript_id: int, r: file_registry.Roots) -> Path:
    return r.data / file_registry.TRANSCRIPT_FILES_DIR / str(transcript_id)


def _under_campaign_root(directory: Path, r: file_registry.Roots) -> bool:
    """Whether ``directory`` is a campaign root's folder (or inside one)."""
    if not r.campaigns:
        return False
    return any(root == "campaign" for root, _rel in r.readings(Path(directory) / "x"))


def get_campaign_for_transcript(transcript_id: int, data_dir: Optional[Path] = None) -> Optional[str]:
    """Return the slug of the campaign that owns this transcript id, or None."""
    with db.connection(data_dir) as conn:
        row = conn.execute(
            "SELECT c.slug FROM transcripts t JOIN campaigns c ON c.id = t.campaign_id "
            "WHERE t.id = ?",
            (transcript_id,),
        ).fetchone()
    return row[0] if row else None


def owner_for_path(md_path: Path, conn: Optional[sqlite3.Connection] = None, *,
                   data_dir: Optional[Path] = None,
                   output_dir: Optional[Path] = None) -> Optional[file_registry.Owner]:
    """The ``files`` owner of the transcript ``.md`` at ``md_path``, or None."""
    loc = locate_path(Path(md_path), conn=conn, data_dir=data_dir, output_dir=output_dir)
    return file_registry.Owner("transcript", loc.id) if loc else None
