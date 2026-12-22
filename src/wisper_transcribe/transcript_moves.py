"""Moving, renaming, and relinking transcripts with their companion files."""
from __future__ import annotations

import logging
import os
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Optional

from . import (
    campaign_paths,
    db,
    file_registry,
)
from .atomic_files import TEMP_PREFIX, nfc
from .campaign_paths import LOCATION_LOCK
from .config import get_output_root
from .transcript_locations import (
    Located,
    _dirs_equal,
    _locate_in,
    _locate_path_in,
    _stem_row,
    locate,
    safe_path,
)
from .transcript_store import (
    _make_files_dir,
    _modified_local,
    _point_transcript_row,
    _prune_files_dir,
    _reindex,
    _same_file,
    _same_location,
    companion_home,
    delete_transcript,
    next_free_stem,
    validate_new_stem,
)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class MoveCheck:
    """Whether a transcript can move or rename, and where it would land.

    Pure: :func:`check_move` computes it with reads only, never a ``mkdir`` or a
    write, so the clash page can render it. ``clash_modified`` is the clashing
    file's last-modified time for the prompt. ``overwrite_allowed`` is true only
    when the clashing file is a registered session (``existing_id`` set).
    """

    status: str
    dst_dir: Path
    stem: str
    clash_modified: Optional[str]
    overwrite_allowed: bool
    existing_id: Optional[int]
    _files_move: bool = True

    @property
    def files_move(self) -> bool:
        """False when there is nothing to move on disk: the session is flagged
        missing, or the ``.md`` is already in ``dst_dir`` under ``stem``."""
        return self._files_move


def _stem_row_folded(conn: sqlite3.Connection, campaign_id: Optional[int], stem: str, fold: bool):
    """The row named ``stem`` in a campaign (or the root), ignoring case when
    the filesystem does. Uses the partial unique index for the exact match."""
    row = _stem_row(conn, campaign_id, stem)
    if row is not None or not fold:
        return row
    if campaign_id is None:
        rows = conn.execute("SELECT id, stem FROM transcripts WHERE campaign_id IS NULL")
    else:
        rows = conn.execute(
            "SELECT id, stem FROM transcripts WHERE campaign_id = ?", (campaign_id,))
    want = file_registry._key(stem, fold)
    for candidate in rows:
        if file_registry._key(candidate[1], fold) == want:
            return candidate
    return None


def _clash_path(directory: Path, stem: str, fold: bool) -> Optional[Path]:
    """An existing ``<stem>.md`` in ``directory``, ignoring case when ``fold``."""
    target = safe_path(stem, ".md", directory)
    if target is not None and target.is_file():
        return target
    if not fold:
        return None
    want = file_registry._key(f"{nfc(stem)}.md", fold)
    try:
        entries = os.scandir(directory)
    except OSError:
        return None
    with entries:
        for entry in entries:
            try:
                if entry.is_file() and file_registry._key(entry.name, fold) == want:
                    return Path(entry.path)
            except OSError:
                continue
    return None


def _is_digest_name(stem: str, folder: str) -> bool:
    """Whether ``stem`` is a name the campaign's own files use in ``folder``:
    the journal, the combined summary, or a recap. A session there would be
    overwritten when that file is written."""
    from .campaign_paths import _fold, combined_summary_name, journal_name, recap_name

    folded = _fold(stem)
    if folded in (_fold(Path(journal_name(folder)).stem),
                  _fold(Path(combined_summary_name(folder)).stem)):
        return True
    return folded.startswith(_fold(recap_name(folder, "")[:-len(".md")]))


def check_move(transcript_id: int, campaign_slug: Optional[str], *, new_stem: Optional[str] = None,
               conn: Optional[sqlite3.Connection] = None, data_dir: Optional[Path] = None,
               output_dir: Optional[Path] = None) -> MoveCheck:
    """Whether transcript ``transcript_id`` can move to ``campaign_slug`` (or the
    root for None), optionally renamed to ``new_stem``.

    Pure: no ``mkdir`` and no writes. Validation runs before any disk access on
    the name, so a query-string name is a path guard too. Status is ``ok`` when
    the move may proceed, else ``unchanged``, ``invalid``, ``busy``,
    ``folder_taken``, ``reserved``, or ``clash``.
    """
    if conn is not None:
        return _check_move_in(conn, transcript_id, campaign_slug, new_stem, output_dir)
    with db.connection(data_dir) as c:
        return _check_move_in(c, transcript_id, campaign_slug, new_stem, output_dir)


def _check_move_in(conn: sqlite3.Connection, transcript_id: int, campaign_slug: Optional[str],
                   new_stem: Optional[str], output_dir: Optional[Path]) -> MoveCheck:
    from .campaign_paths import holds_only_wisper

    output = Path(output_dir) if output_dir is not None else get_output_root()
    target_cid: Optional[int] = None
    target_folder: Optional[str] = None
    target_pending: Optional[str] = None
    target_claimed = False
    if campaign_slug is None:
        target_dir = output
    else:
        row = conn.execute(
            "SELECT id, folder, folder_pending, folder_claimed, root_path, subfolder, "
            "root_move_pending FROM campaigns WHERE slug = ?",
            (campaign_slug,),
        ).fetchone()
        if row is None:
            return MoveCheck("invalid", output, nfc(new_stem or ""), None, False, None)
        target_cid, target_folder, target_pending, target_claimed = (
            row[0], row[1], row[2], bool(row[3]))
        target_dir = campaign_paths.folder_path(output, target_folder, row[4], row[5])
        if row[6] or not campaign_paths.root_available(row[4]):
            # Mid root move, or its root is offline: _folder_taken_detail says which.
            return MoveCheck("folder_taken", target_dir, nfc(new_stem or ""), None, False, None)

    stem = ""
    if new_stem is not None:
        cleaned = validate_new_stem(new_stem)
        if cleaned is None or safe_path(cleaned, ".md", target_dir) is None:
            return MoveCheck("invalid", target_dir, cleaned or nfc(new_stem.strip()), None, False, None)
        stem = cleaned

    loc = _locate_in(conn, transcript_id, output)
    if loc is None:
        return MoveCheck("invalid", target_dir, stem, None, False, None)
    if new_stem is None:
        stem = loc.stem

    fold = loc.fold
    same_dir = _dirs_equal(loc.dir, target_dir, loc.fold)
    files_move = not loc.missing and not (same_dir and nfc(stem) == nfc(loc.stem))

    def unchanged() -> MoveCheck:
        return MoveCheck("unchanged", target_dir, stem, None, False, None, _files_move=files_move)

    if loc.campaign_id == target_cid and nfc(stem) == nfc(loc.stem):
        return unchanged()

    source_slug = None
    if loc.campaign_id is not None:
        r = conn.execute("SELECT slug FROM campaigns WHERE id = ?", (loc.campaign_id,)).fetchone()
        source_slug = r[0] if r is not None else None

    from .job_history import active_jobs
    if active_jobs(conn, transcript_id=transcript_id,
                   campaign_ids={loc.campaign_id, target_cid} - {None},
                   campaign_slugs={source_slug, campaign_slug} - {None}):
        return MoveCheck("busy", target_dir, stem, None, False, None, _files_move=files_move)

    if target_cid is not None:
        if target_pending is not None:
            return MoveCheck("folder_taken", target_dir, stem, None, False, None)
        if target_claimed and not target_dir.is_dir():
            return MoveCheck("folder_taken", target_dir, stem, None, False, None)
        if (not target_claimed and target_dir.is_dir()
                and not holds_only_wisper(target_dir, target_folder)):
            return MoveCheck("folder_taken", target_dir, stem, None, False, None)
        if _is_digest_name(stem, target_folder):
            return MoveCheck("reserved", target_dir, stem, None, False, None)

    clash_file = _clash_path(target_dir, stem, fold)
    if clash_file is not None and _same_file(clash_file, loc.md):
        clash_file = None
    existing = _stem_row_folded(conn, target_cid, stem, fold)
    existing_id = existing[0] if existing is not None and existing[0] != transcript_id else None
    if clash_file is None and existing_id is None:
        return MoveCheck("ok", target_dir, stem, None, False, None, _files_move=files_move)

    if existing_id is None and clash_file is not None:
        hit = _locate_path_in(conn, clash_file, output)
        existing_id = None if hit == transcript_id else hit
    if clash_file is not None:
        modified = _modified_local(clash_file)
    elif existing_id is not None:
        other = _locate_in(conn, existing_id, output)
        modified = _modified_local(other.md) if other is not None else None
    else:
        modified = None
    return MoveCheck("clash", target_dir, stem, modified, existing_id is not None, existing_id,
                     _files_move=files_move)


@dataclass(frozen=True)
class MoveOutcome:
    """What a move, rename, or move-home did.

    ``status`` is ``moved``, ``unchanged``, ``invalid``, ``busy``,
    ``folder_taken``, ``unavailable``, ``clash``, ``reserved``, ``locked``, or
    ``partial``. ``detail`` carries ``folder_pending``/``folder_missing`` for
    ``folder_taken`` (``folder_unavailable`` when the campaign's own root isn't
    there), ``campaign_root`` for ``unavailable`` for the same reason, and
    ``source_missing`` for ``locked``. ``kept`` names the
    files left behind (a ``partial``); ``busy`` the job ids that refused it.
    """

    status: str
    detail: Optional[str] = None
    new_stem: Optional[str] = None
    clash_modified: Optional[str] = None
    overwrite_allowed: bool = False
    kept: list[Path] = field(default_factory=list)
    busy: list[str] = field(default_factory=list)


def _slug_of(conn: sqlite3.Connection, campaign_id: Optional[int]) -> Optional[str]:
    if campaign_id is None:
        return None
    row = conn.execute("SELECT slug FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
    return row[0] if row is not None else None


def _target_cid(conn: sqlite3.Connection, campaign_slug: Optional[str]) -> Optional[int]:
    if campaign_slug is None:
        return None
    row = conn.execute("SELECT id FROM campaigns WHERE slug = ?", (campaign_slug,)).fetchone()
    return row[0] if row is not None else None


def _move_busy_ids(conn: sqlite3.Connection, transcript_id: int, campaign_slug: Optional[str],
                   output: Path, extra_transcript_id: Optional[int] = None) -> list:
    """The active job ids that make a move of ``transcript_id`` unsafe.

    The whole source and target campaign is in scope, because journal and
    relabel jobs read every session of their campaign. ``extra_transcript_id``
    adds the transcript an Overwrite would delete.
    """
    from .job_history import active_jobs

    loc = _locate_in(conn, transcript_id, output)
    if loc is None:
        return []
    campaign_ids = {loc.campaign_id, _target_cid(conn, campaign_slug)} - {None}
    campaign_slugs = {_slug_of(conn, loc.campaign_id), campaign_slug} - {None}
    ids: set = set()
    for tid in (transcript_id, extra_transcript_id):
        if tid is None:
            continue
        ids.update(active_jobs(conn, transcript_id=tid,
                               campaign_ids=campaign_ids, campaign_slugs=campaign_slugs))
    return sorted(ids)


def _folder_taken_detail(campaign_slug: Optional[str], data_dir: Optional[Path],
                         output: Path) -> Optional[str]:
    if campaign_slug is None:
        return None
    with db.connection(data_dir) as conn:
        row = conn.execute(
            "SELECT folder, folder_pending, folder_claimed, root_path, subfolder, "
            "root_move_pending FROM campaigns WHERE slug = ?",
            (campaign_slug,)).fetchone()
    if row is None:
        return None
    folder, pending, claimed = row[0], row[1], bool(row[2])
    if pending is not None or row[5]:
        return "folder_pending"
    if not campaign_paths.root_available(row[3]):
        return "folder_unavailable"
    if claimed and not campaign_paths.folder_path(output, folder, row[3], row[4]).is_dir():
        return "folder_missing"
    return None


def _outcome_from_check(check: MoveCheck, transcript_id: int, campaign_slug: Optional[str],
                        data_dir: Optional[Path], output: Path) -> MoveOutcome:
    """Map a non-``ok`` :class:`MoveCheck` to a :class:`MoveOutcome`."""
    if check.status == "busy":
        with db.connection(data_dir) as conn:
            return MoveOutcome("busy", busy=_move_busy_ids(conn, transcript_id, campaign_slug, output))
    if check.status == "folder_taken":
        return MoveOutcome("folder_taken", detail=_folder_taken_detail(campaign_slug, data_dir, output))
    return MoveOutcome(check.status, new_stem=check.stem, clash_modified=check.clash_modified,
                       overwrite_allowed=check.overwrite_allowed)


def _move_md(transcript_id: int, old_md: Path, target_md: Path, data_dir: Optional[Path],
             output: Path) -> tuple:
    """Move a transcript's ``.md`` through its registry row (``files follow rows``).

    Returns ``(result, had_row)`` with the :func:`file_registry.move` result, or
    ``os.replace`` + :func:`file_registry.add` when the row isn't registered yet.
    """
    owner = file_registry.Owner("transcript", transcript_id)
    row = file_registry.file_for(owner, "transcript", data_dir=data_dir, output_dir=output)
    if row is not None:
        return file_registry.move(row, target_md, data_dir=data_dir, output_dir=output), True
    try:
        os.replace(old_md, target_md)
    except OSError as exc:
        log.warning("Could not move %s to %s: %s", old_md, target_md, exc)
        return "error", False
    file_registry.add(target_md, kind="transcript", owner=owner, data_dir=data_dir, output_dir=output)
    return "moved", False


@dataclass(frozen=True)
class _JournalLink:
    """A session's journal entry and its campaign's stale flag. Leaving a
    campaign deletes the entry (a trigger), so a refused move puts it back."""

    campaign_id: int
    folded_at: str
    stale_before: Optional[str]
    stale_after: Optional[str]


def _journal_entry(conn: sqlite3.Connection, transcript_id: int):
    """``(campaign_id, folded_at, journal_stale_since)`` of the session's journal entry."""
    return conn.execute(
        "SELECT je.campaign_id, je.folded_at, c.journal_stale_since FROM journal_entries je "
        "JOIN campaigns c ON c.id = je.campaign_id WHERE je.transcript_id = ?",
        (transcript_id,)).fetchone()


def _stale_since(conn: sqlite3.Connection, campaign_id: int) -> Optional[str]:
    row = conn.execute("SELECT journal_stale_since FROM campaigns WHERE id = ?",
                       (campaign_id,)).fetchone()
    return row[0] if row is not None else None


def _revert_move(transcript_id: int, *, old_cid: Optional[int], old_stem: str,
                 old_pos: Optional[int], new_cid: Optional[int], new_stem: str,
                 journal: Optional[_JournalLink],
                 data_dir: Optional[Path]) -> int:
    """Undo the row change's assignment after a failed file move, compare-and-swapped.

    Only a row still at ``(new_cid, new_stem)`` is reverted. The old position is
    kept when its slot is free, else the row is appended; the root has none.
    ``journal`` restores the journal entry the assignment dropped, and the stale
    flag if nothing else has set it since.
    Returns the rows changed (0 when the swap lost a race or the old name was
    taken, or an ``IntegrityError``).
    """
    with db.transaction(data_dir) as conn:
        pos = old_pos
        if old_cid is None:
            pos = None
        elif old_pos is None or conn.execute(
                "SELECT 1 FROM transcripts WHERE campaign_id = ? AND position = ? AND id <> ?",
                (old_cid, old_pos, transcript_id)).fetchone():
            pos = conn.execute(
                "SELECT coalesce(max(position), -1) + 1 FROM transcripts WHERE campaign_id = ?",
                (old_cid,)).fetchone()[0]
        try:
            cur = conn.execute(
                "UPDATE transcripts SET campaign_id = :oc, stem = :os, position = :op "
                "WHERE id = :id AND campaign_id IS :nc AND stem = :ns",
                {"oc": old_cid, "os": old_stem, "op": pos, "id": transcript_id,
                 "nc": new_cid, "ns": new_stem})
        except sqlite3.IntegrityError:
            return 0
        if cur.rowcount and journal is not None:
            conn.execute(
                "INSERT OR IGNORE INTO journal_entries (transcript_id, campaign_id, folded_at) "
                "VALUES (?, ?, ?)", (transcript_id, journal.campaign_id, journal.folded_at))
            conn.execute(
                "UPDATE campaigns SET journal_stale_since = ? "
                "WHERE id = ? AND journal_stale_since IS ?",
                (journal.stale_before, journal.campaign_id, journal.stale_after))
        return cur.rowcount


def _revert_stem(transcript_id: int, *, old_stem: str, new_stem: str,
                 data_dir: Optional[Path]) -> int:
    """Undo a rename after a failed ``.md`` move, compare-and-swapped on the stem."""
    with db.transaction(data_dir) as conn:
        try:
            cur = conn.execute("UPDATE transcripts SET stem = ? WHERE id = ? AND stem = ?",
                               (old_stem, transcript_id, new_stem))
        except sqlite3.IntegrityError:
            return 0
        return cur.rowcount


def _recheck_clash(conn: sqlite3.Connection, transcript_id: int, target_cid: Optional[int],
                   directory: Path, stem: str, loc: Located, output: Path):
    """Re-run a move's clash check inside the write transaction.

    Returns ``(clash_file, existing_id)``; both None means free. The session's
    own file and row are excluded, so a misplaced move-home or a case-only
    rename isn't a clash with itself.
    """
    fold = file_registry._fold(output)
    clash_file = _clash_path(directory, stem, fold)
    if clash_file is not None and _same_file(clash_file, loc.md):
        clash_file = None
    existing = _stem_row_folded(conn, target_cid, stem, fold)
    existing_id = existing[0] if existing is not None and existing[0] != transcript_id else None
    return clash_file, existing_id


# ---------------------------------------------------------------------------
# Overwrite: set the old session aside, move, then delete it
# ---------------------------------------------------------------------------

#: Added to a session's name while another session takes it. The set-aside
#: session keeps its row and every file, so nothing is lost if the move fails.
ASIDE_SUFFIX = " (being overwritten)"
_ASIDE_RE = re.compile(rf"^(?P<stem>.+){re.escape(ASIDE_SUFFIX)}(?: \(\d+\))?$", re.DOTALL)


def _set_stem_quietly(conn: sqlite3.Connection, transcript_id: int, stem: str) -> None:
    """Change a stem without marking the journal stale (a trigger does that):
    a set-aside name is temporary."""
    entry = _journal_entry(conn, transcript_id)
    conn.execute("UPDATE transcripts SET stem = ? WHERE id = ?", (stem, transcript_id))
    if entry is not None:
        conn.execute("UPDATE campaigns SET journal_stale_since = ? WHERE id = ?",
                     (entry[2], entry[0]))


def _rename_session(transcript_id: int, new_stem: str, *, all_or_nothing: bool,
                    data_dir: Optional[Path], output: Path) -> bool:
    """Rename a session and its files for Overwrite. False when it kept its name.

    A ``.md`` that can't be renamed undoes the rename. So does any companion
    with ``all_or_nothing``; without it that file keeps its old name, still
    registered to the session. A missing ``.md`` has only its record renamed.
    """
    try:
        with db.transaction(data_dir) as conn:
            loc = _locate_in(conn, transcript_id, output)
            if loc is None or not loc.dir.is_dir():
                return False
            old_stem, old_md = loc.stem, loc.md
            new_md = loc.dir / f"{new_stem}.md"
            has_md = old_md.is_file()
            _set_stem_quietly(conn, transcript_id, new_stem)
            row = file_registry.file_for(file_registry.Owner("transcript", transcript_id),
                                         "transcript", conn=conn, data_dir=data_dir,
                                         output_dir=output)
            if not has_md and row is not None:
                file_registry.repoint(row, new_md, conn=conn, data_dir=data_dir,
                                      output_dir=output)
    except sqlite3.IntegrityError:
        return False

    def undo() -> None:
        with db.transaction(data_dir) as conn:
            _set_stem_quietly(conn, transcript_id, old_stem)

    if has_md and nfc(old_md.name) != nfc(new_md.name):
        try:
            result, _had_row = _move_md(transcript_id, old_md, new_md, data_dir, output)
        except BaseException:
            undo()
            raise
        if result != "moved":
            undo()
            return False
    kept = rename_companions(transcript_id, old_stem, new_stem, src_dir=loc.dir,
                             output_dir=output, data_dir=data_dir)
    if kept and all_or_nothing:
        _rename_session(transcript_id, old_stem, all_or_nothing=False,
                        data_dir=data_dir, output=output)
        return False
    return True


def _put_back(transcript_id: int, stem: str, *, data_dir: Optional[Path], output: Path) -> bool:
    """Give a set-aside session its name back, unless something else has it now."""
    with db.connection(data_dir) as conn:
        loc = _locate_in(conn, transcript_id, output)
        if loc is None or _recheck_clash(conn, transcript_id, loc.campaign_id, loc.dir, stem,
                                         loc, output) != (None, None):
            return False
    return _rename_session(transcript_id, stem, all_or_nothing=False,
                           data_dir=data_dir, output=output)


def restore_set_aside(data_dir: Optional[Path] = None, output_dir: Optional[Path] = None) -> int:
    """Rename back every session an interrupted Overwrite left set aside.

    One whose name is taken (the overwriting session did arrive) keeps the
    set-aside name for the user to delete: nothing is deleted here. Startup
    calls this through ``reconcile(sweep=True)``. Returns how many were renamed.
    """
    output = Path(output_dir) if output_dir is not None else get_output_root()
    restored = 0
    with LOCATION_LOCK:
        with db.connection(data_dir) as conn:
            aside = [(r[0], m["stem"]) for r in conn.execute("SELECT id, stem FROM transcripts")
                     if (m := _ASIDE_RE.match(r[1]))]
        for tid, stem in aside:
            try:
                if _put_back(tid, stem, data_dir=data_dir, output=output):
                    restored += 1
                    log.info("Restored %r after an interrupted overwrite", stem)
            except Exception:
                log.exception("Could not restore session %s after an interrupted overwrite", tid)
    return restored


def _overwrite(transcript_id: int, campaign_slug: Optional[str], existing_id: int,
               run: Callable[[], MoveOutcome], *, data_dir: Optional[Path],
               output: Path) -> MoveOutcome:
    """Run a move or rename that replaces session ``existing_id``.

    The old session is renamed aside, ``run`` does the move, and only then is
    the old one deleted. Any other outcome renames it back, so a refused move
    loses neither session. Call with ``LOCATION_LOCK`` held.
    """
    with db.connection(data_dir) as conn:
        ids = _move_busy_ids(conn, transcript_id, campaign_slug, output,
                             extra_transcript_id=existing_id)
        if ids:
            return MoveOutcome("busy", busy=ids)
        mover = _locate_in(conn, transcript_id, output)
        old = _locate_in(conn, existing_id, output)
        if mover is None or old is None:
            return MoveOutcome("invalid")
        if not mover.md.is_file():
            # Nothing would take the old session's place.
            return MoveOutcome("locked", detail="source_missing")
        aside = next_free_stem(old.dir, old.stem + ASIDE_SUFFIX, old.campaign_id, conn=conn)
    if not _rename_session(existing_id, aside, all_or_nothing=True,
                           data_dir=data_dir, output=output):
        return MoveOutcome("locked")
    replaced = False
    try:
        outcome = run()
        # A partial with nothing in ``kept`` is a move that couldn't be undone.
        replaced = outcome.status == "moved" or (outcome.status == "partial" and bool(outcome.kept))
    finally:
        if not replaced:
            _put_back(existing_id, old.stem, data_dir=data_dir, output=output)
    if not replaced:
        return outcome
    if delete_transcript(existing_id, data_dir=data_dir, output_dir=output) == "kept":
        return MoveOutcome("partial", new_stem=outcome.new_stem,
                           kept=[*outcome.kept, old.dir / f"{aside}.md"])
    return outcome


def move_transcript(transcript_id: int, campaign_slug: Optional[str], *,
                    clash: Literal["ask", "overwrite", "keep_both", "skip"] = "ask",
                    data_dir: Optional[Path] = None,
                    output_dir: Optional[Path] = None) -> MoveOutcome:
    """Move a transcript to a campaign (or the root) and move its files.

    Rows change first; the files follow after the commit (``files follow rows``).
    ``LOCATION_LOCK`` is held from before the first write transaction until the
    files have moved, so no reconcile races the swap. A failed ``.md`` move is
    reverted with a compare-and-swap on the whole assignment; a companion that
    can't move stays registered, and the result is ``partial``. ``clash``
    chooses the clash behaviour: ``ask``/``skip`` return ``clash`` unchanged,
    ``keep_both`` appends `` (2)``, ``overwrite`` replaces the clashing session
    (only when it is a registered transcript), deleting it once the move has
    succeeded (:func:`_overwrite`).
    """
    output = Path(output_dir) if output_dir is not None else get_output_root()
    check = check_move(transcript_id, campaign_slug, data_dir=data_dir, output_dir=output)

    if check.status == "clash":
        if clash == "overwrite" and not check.overwrite_allowed:
            return MoveOutcome("clash", new_stem=check.stem,
                               clash_modified=check.clash_modified, overwrite_allowed=False)
        if clash in ("ask", "skip"):
            return MoveOutcome("clash", new_stem=check.stem,
                               clash_modified=check.clash_modified,
                               overwrite_allowed=check.overwrite_allowed)
    elif check.status != "ok":
        return _outcome_from_check(check, transcript_id, campaign_slug, data_dir, output)

    with LOCATION_LOCK:
        if check.status == "clash" and clash == "overwrite" and check.existing_id is not None:
            existing_id = check.existing_id
            return _overwrite(
                transcript_id, campaign_slug, existing_id,
                lambda: _move_locked(transcript_id, campaign_slug, check, False, existing_id,
                                     data_dir, output),
                data_dir=data_dir, output=output)
        return _move_locked(transcript_id, campaign_slug, check, check.status == "clash", None,
                            data_dir, output)


def _move_locked(transcript_id: int, campaign_slug: Optional[str], check: MoveCheck,
                 keep_both: bool, overwriting: Optional[int], data_dir: Optional[Path],
                 output: Path) -> MoveOutcome:
    """:func:`move_transcript` once the clash is decided, under ``LOCATION_LOCK``.
    ``overwriting`` is the set-aside session, which must stay free of jobs."""
    files_move = check.files_move
    dst_dir = check.dst_dir
    with db.connection(data_dir) as conn:
        target_cid = _target_cid(conn, campaign_slug)
    if campaign_slug is not None and target_cid is None:
        return MoveOutcome("invalid")

    # Step 2: the target folder (or the root) when there is a file to move.
    if files_move:
        if target_cid is not None:
            from .campaign_folders import ensure_folder
            from .campaign_paths import (
                FolderMissingError,
                FolderPendingError,
                FolderTakenError,
                RootUnavailableError,
            )
            try:
                dst_dir = ensure_folder(target_cid, data_dir=data_dir, output_dir=output)
            except FolderPendingError:
                return MoveOutcome("folder_taken", detail="folder_pending")
            except FolderMissingError:
                return MoveOutcome("folder_taken", detail="folder_missing")
            except FolderTakenError:
                return MoveOutcome("folder_taken")
            except RootUnavailableError:
                return MoveOutcome("unavailable", detail="campaign_root")
            except FileNotFoundError:
                return MoveOutcome("unavailable")
        else:
            dst_dir = output
            if not dst_dir.is_dir():
                return MoveOutcome("unavailable")

    # Step 3: keep both picks a free name in the target folder.
    new_stem = check.stem
    if keep_both:
        with db.connection(data_dir) as conn:
            new_stem = next_free_stem(dst_dir, check.stem, target_cid, conn=conn)

    # Step 4: one transaction, re-checking busy and clash under the write lock.
    with db.transaction(data_dir) as conn:
        ids = _move_busy_ids(conn, transcript_id, campaign_slug, output,
                             extra_transcript_id=overwriting)
        if ids:
            return MoveOutcome("busy", busy=ids)
        loc = _locate_in(conn, transcript_id, output)
        if loc is None:
            return MoveOutcome("invalid")
        clash_file, existing_id = _recheck_clash(
            conn, transcript_id, target_cid, dst_dir, new_stem, loc, output)
        if clash_file is not None or existing_id is not None:
            modified = _modified_local(clash_file) if clash_file is not None else None
            return MoveOutcome("clash", new_stem=new_stem, clash_modified=modified,
                               overwrite_allowed=existing_id is not None)
        old = conn.execute(
            "SELECT campaign_id, stem, position FROM transcripts WHERE id = ?",
            (transcript_id,)).fetchone()
        old_cid, old_stem, old_pos = old[0], old[1], old[2]
        old_dir, old_md = loc.dir, loc.md
        if target_cid is None:
            new_pos = None
        else:
            new_pos = conn.execute(
                "SELECT coalesce(max(position), -1) + 1 FROM transcripts WHERE campaign_id = ?",
                (target_cid,)).fetchone()[0]
        entry = _journal_entry(conn, transcript_id)
        _assign(conn, transcript_id, target_cid, new_pos, stem=new_stem)
        journal = None if entry is None else _JournalLink(
            entry[0], entry[1], entry[2], _stale_since(conn, entry[0]))

    # Step 5: the files follow the rows.
    if not files_move:
        return MoveOutcome("moved", new_stem=new_stem)
    target_md = dst_dir / f"{new_stem}.md"
    result, had_row = _move_md(transcript_id, old_md, target_md, data_dir, output)
    if result in ("error", "conflict", "missing"):
        if result == "missing" and had_row:
            file_registry.add(old_md, kind="transcript",
                              owner=file_registry.Owner("transcript", transcript_id),
                              data_dir=data_dir, output_dir=output)
        changed = _revert_move(transcript_id, old_cid=old_cid, old_stem=old_stem,
                               old_pos=old_pos, new_cid=target_cid, new_stem=new_stem,
                               journal=journal, data_dir=data_dir)
        if changed:
            detail = "source_missing" if result == "missing" else None
            return MoveOutcome("locked", detail=detail, kept=[old_md])
        return MoveOutcome("partial", new_stem=new_stem)
    kept = rename_companions(transcript_id, old_stem, new_stem, src_dir=old_dir,
                             dst_dir=dst_dir, output_dir=output, data_dir=data_dir)
    if kept:
        return MoveOutcome("partial", new_stem=new_stem, kept=kept)
    return MoveOutcome("moved", new_stem=new_stem)


def move_files_home(transcript_id: int, *, data_dir: Optional[Path] = None,
                     output_dir: Optional[Path] = None) -> MoveOutcome:
    """Move a misplaced session's files into the folder its campaign names.

    The assignment doesn't change, so no ``transcripts`` row is written; every
    registered file moves. A name already in the target folder is a ``clash``:
    it is never overwritten or renamed automatically. A missing session changes
    nothing (``unchanged``). Used by Needs attention and ``storage trim``.

    ``LOCATION_LOCK`` is held from the busy check until the files have moved,
    so neither a reconcile nor another move runs in between.
    """
    with LOCATION_LOCK:
        return _move_files_home_locked(transcript_id, data_dir=data_dir, output_dir=output_dir)


def _move_files_home_locked(transcript_id: int, *, data_dir: Optional[Path],
                            output_dir: Optional[Path]) -> MoveOutcome:
    output = Path(output_dir) if output_dir is not None else get_output_root()
    with db.transaction(data_dir) as conn:
        loc = _locate_in(conn, transcript_id, output)
        if loc is None:
            return MoveOutcome("invalid")
        campaign_slug = _slug_of(conn, loc.campaign_id)
        ids = _move_busy_ids(conn, transcript_id, campaign_slug, output)
        if ids:
            return MoveOutcome("busy", busy=ids)
        target_cid = loc.campaign_id
        stem = loc.stem
        old_dir = loc.dir
        md = loc.md
        companions = dict(loc.companions)
        missing = loc.missing
        fold = loc.fold

    if missing:
        return MoveOutcome("unchanged", new_stem=stem)
    if target_cid is not None:
        from .campaign_folders import ensure_folder
        from .campaign_paths import (
            FolderMissingError,
            FolderPendingError,
            FolderTakenError,
            RootUnavailableError,
        )
        try:
            expected = ensure_folder(target_cid, data_dir=data_dir, output_dir=output)
        except FolderPendingError:
            return MoveOutcome("folder_taken", detail="folder_pending")
        except FolderMissingError:
            return MoveOutcome("folder_taken", detail="folder_missing")
        except FolderTakenError:
            return MoveOutcome("folder_taken")
        except RootUnavailableError:
            return MoveOutcome("unavailable", detail="campaign_root")
        except FileNotFoundError:
            return MoveOutcome("unavailable")
    else:
        expected = output
        if not expected.is_dir():
            return MoveOutcome("unavailable")

    r = file_registry.roots(data_dir=data_dir, output_dir=output)

    def home(key: tuple, path: Path) -> Path:
        if key[0] not in file_registry.DETACHED_KINDS:
            return expected / path.name
        return companion_home(transcript_id, path.name, expected, r)

    md_moves = not _dirs_equal(old_dir, expected, fold)
    homes = {key: home(key, path) for key, path in companions.items()}
    if not md_moves and all(_same_location(path, homes[key], fold)
                            for key, path in companions.items()):
        return MoveOutcome("unchanged", new_stem=stem)

    targets = [(path, homes[key]) for key, path in companions.items()
               if os.path.lexists(path) and not _same_location(path, homes[key], fold)]
    if md_moves:
        targets.insert(0, (md, expected / f"{stem}.md"))
    for src, dst in targets:
        if os.path.lexists(dst) and not _same_file(src, dst):
            return MoveOutcome("clash", new_stem=stem, clash_modified=_modified_local(dst))

    owner = file_registry.Owner("transcript", transcript_id)
    rows = {(row.kind, row.label or ""): row for row in
            file_registry.files_for(owner, data_dir=data_dir, output_dir=output)}
    kept: list = []
    if md_moves:
        result, had_row = _move_md(transcript_id, md, expected / f"{stem}.md", data_dir, output)
        if result in ("error", "conflict", "missing"):
            if result == "missing" and had_row:
                file_registry.add(md, kind="transcript", owner=owner,
                                  data_dir=data_dir, output_dir=output)
            return MoveOutcome("locked", kept=[md])
    for key, path in companions.items():
        target = homes[key]
        if _same_location(path, target, fold):
            continue
        row = rows.get(key)
        if row is None:
            continue
        _make_files_dir(target, r)
        if file_registry.move(row, target,
                              data_dir=data_dir, output_dir=output) in ("conflict", "error"):
            kept.append(path)
    _prune_files_dir(transcript_id, r)
    if kept:
        return MoveOutcome("partial", new_stem=stem, kept=kept)
    return MoveOutcome("moved", new_stem=stem)


def rename_transcript(transcript_id: int, new_name: str, *,
                      clash: Literal["ask", "overwrite", "keep_both", "skip"] = "ask",
                      data_dir: Optional[Path] = None,
                      output_dir: Optional[Path] = None) -> MoveOutcome:
    """Rename a transcript's ``.md`` and every companion together.

    The stem changes in one transaction; the files follow after the commit,
    holding ``LOCATION_LOCK``. The same clash rule as a move applies. A failed
    ``.md`` move restores the old stem (compare-and-swapped) and returns
    ``locked``; a companion that can't move is a ``partial``. Case-only renames
    are allowed.
    """
    output = Path(output_dir) if output_dir is not None else get_output_root()
    cleaned = validate_new_stem(new_name)
    if cleaned is None:
        return MoveOutcome("invalid")
    with db.connection(data_dir) as conn:
        loc = _locate_in(conn, transcript_id, output)
        if loc is None:
            return MoveOutcome("invalid")
        campaign_slug = _slug_of(conn, loc.campaign_id)

    check = check_move(transcript_id, campaign_slug, new_stem=cleaned,
                       data_dir=data_dir, output_dir=output)
    if check.status == "clash":
        if clash == "overwrite" and not check.overwrite_allowed:
            return MoveOutcome("clash", new_stem=check.stem,
                               clash_modified=check.clash_modified, overwrite_allowed=False)
        if clash in ("ask", "skip"):
            return MoveOutcome("clash", new_stem=check.stem,
                               clash_modified=check.clash_modified,
                               overwrite_allowed=check.overwrite_allowed)
    elif check.status != "ok":
        return _outcome_from_check(check, transcript_id, campaign_slug, data_dir, output)

    with LOCATION_LOCK:
        if check.status == "clash" and clash == "overwrite" and check.existing_id is not None:
            existing_id = check.existing_id
            return _overwrite(
                transcript_id, campaign_slug, existing_id,
                lambda: _rename_locked(transcript_id, cleaned, False, existing_id,
                                       data_dir, output),
                data_dir=data_dir, output=output)
        return _rename_locked(transcript_id, cleaned, check.status == "clash", None,
                              data_dir, output)


def _rename_locked(transcript_id: int, cleaned: str, keep_both: bool,
                   overwriting: Optional[int], data_dir: Optional[Path],
                   output: Path) -> MoveOutcome:
    """:func:`rename_transcript` once the clash is decided, under ``LOCATION_LOCK``."""
    with db.connection(data_dir) as conn:
        loc = _locate_in(conn, transcript_id, output)
        if loc is None:
            return MoveOutcome("invalid")
        campaign_slug = _slug_of(conn, loc.campaign_id)
        current_cid = loc.campaign_id
        old_dir = loc.dir
        missing = loc.missing

    new_stem = cleaned
    if keep_both:
        with db.connection(data_dir) as conn:
            new_stem = next_free_stem(old_dir, cleaned, current_cid, conn=conn)

    with db.transaction(data_dir) as conn:
        ids = _move_busy_ids(conn, transcript_id, campaign_slug, output,
                             extra_transcript_id=overwriting)
        if ids:
            return MoveOutcome("busy", busy=ids)
        loc = _locate_in(conn, transcript_id, output)
        if loc is None:
            return MoveOutcome("invalid")
        old = conn.execute("SELECT stem FROM transcripts WHERE id = ?",
                           (transcript_id,)).fetchone()
        old_stem = old[0]
        old_dir, old_md = loc.dir, loc.md
        clash_file, existing_id = _recheck_clash(
            conn, transcript_id, current_cid, old_dir, new_stem, loc, output)
        if clash_file is not None or existing_id is not None:
            modified = _modified_local(clash_file) if clash_file is not None else None
            return MoveOutcome("clash", new_stem=new_stem, clash_modified=modified,
                               overwrite_allowed=existing_id is not None)
        conn.execute("UPDATE transcripts SET stem = ? WHERE id = ?", (new_stem, transcript_id))

    if missing:
        return MoveOutcome("moved", new_stem=new_stem)
    target_md = old_dir / f"{new_stem}.md"
    result, had_row = _move_md(transcript_id, old_md, target_md, data_dir, output)
    if result in ("error", "conflict", "missing"):
        if result == "missing" and had_row:
            file_registry.add(old_md, kind="transcript",
                              owner=file_registry.Owner("transcript", transcript_id),
                              data_dir=data_dir, output_dir=output)
        changed = _revert_stem(transcript_id, old_stem=old_stem, new_stem=new_stem,
                               data_dir=data_dir)
        if changed:
            return MoveOutcome("locked", kept=[old_md])
        return MoveOutcome("partial", new_stem=new_stem)
    kept = rename_companions(transcript_id, old_stem, new_stem, src_dir=old_dir,
                             output_dir=output, data_dir=data_dir)
    if kept:
        return MoveOutcome("partial", new_stem=new_stem, kept=kept)
    return MoveOutcome("moved", new_stem=new_stem)


def rename_companions(transcript_id: int, old_stem: str, new_stem: str, *,
                      src_dir: Path, dst_dir: Optional[Path] = None,
                      output_dir: Optional[Path] = None,
                      data_dir: Optional[Path] = None) -> list[Path]:
    """Rename or move a transcript's other files from ``old_stem`` to ``new_stem``.

    Call after the ``stem`` change has committed (companion files follow the
    row), with the stem captured before it. ``src_dir`` is where the old files
    are; with ``dst_dir`` they also move there (a campaign change), otherwise
    they are renamed in place. The files are the transcript's ``files`` rows
    except the ``.md`` itself, plus any summary, sidecar, excerpt, or backup of
    ``old_stem`` found in ``src_dir`` that isn't registered yet (registered
    first). An unregistered ``.flac`` is never claimed: it may be the user's
    own. With a ``dst_dir``, every other registered row of the transcript also
    moves, keeping its file name (a partial rename's leftovers). ``output_dir``
    is the output root, for ``file_registry``.

    A file's new name replaces the ``old_stem`` prefix and keeps the rest
    (``_excerpt_SPEAKER_00.mp3``, ``.summary.md``, ``_1.flac``). Returns the
    files that kept their old name because the new name is taken or the move
    failed (e.g. held open on Windows); their rows are unchanged.
    """
    output_dir = Path(output_dir) if output_dir is not None else get_output_root()
    src_dir = Path(src_dir)
    dst_dir = Path(dst_dir) if dst_dir is not None else None
    old_stem, new_stem = nfc(old_stem), nfc(new_stem)
    if old_stem == new_stem and dst_dir is None:
        return []
    fold = file_registry._fold(output_dir)
    owner = file_registry.Owner("transcript", transcript_id)
    target_dir = dst_dir or src_dir

    def is_old(name: str) -> bool:
        return nfc(name)[:len(old_stem)].casefold() == old_stem.casefold() if fold \
            else nfc(name).startswith(old_stem)

    rows = file_registry.files_for(owner, data_dir=data_dir, output_dir=output_dir)
    taken = {(r.kind, r.label or "") for r in rows}
    try:
        names = sorted(e.name for e in os.scandir(src_dir) if e.is_file())
    except OSError:
        names = []
    registered = False
    for name in names:
        if name.startswith(TEMP_PREFIX) or not is_old(name):
            continue
        for kind, stem, label in file_registry._output_candidates(name):
            if kind in ("transcript", "audio") or file_registry._key(stem, fold) != \
                    file_registry._key(old_stem, fold):
                continue
            if (kind, label or "") not in taken:
                taken.add((kind, label or ""))
                file_registry.add_if_owned(src_dir / name, kind=kind, owner=owner, label=label,
                                           data_dir=data_dir, output_dir=output_dir)
                registered = True
            break
    if registered:
        rows = file_registry.files_for(owner, data_dir=data_dir, output_dir=output_dir)

    r = file_registry.roots(data_dir=data_dir, output_dir=output_dir)
    kept: list[Path] = []
    for row in rows:
        if row.kind == "transcript":
            continue
        if is_old(row.path.name):
            name = new_stem + nfc(row.path.name)[len(old_stem):]
        elif dst_dir is not None:
            name = row.path.name
        else:
            continue
        if row.kind in file_registry.DETACHED_KINDS:
            # Into the data dir under a campaign root, beside the .md otherwise.
            target = companion_home(transcript_id, name, target_dir, r)
        else:
            target = target_dir / name
        # Exact name: a case-only rename on a case-insensitive disk still moves.
        if _dirs_equal(row.path.parent, target.parent, fold) and nfc(row.path.name) == nfc(name):
            continue
        # A companion the user already moved along with the .md is re-pointed,
        # not moved (its source is gone and its target is already there).
        if dst_dir is not None and not os.path.lexists(row.path) and os.path.lexists(target):
            try:
                file_registry.repoint(row, target, data_dir=data_dir, output_dir=output_dir)
            except (ValueError, sqlite3.Error, OSError):
                pass
            continue
        _make_files_dir(target, r)
        result = file_registry.move(row, target, data_dir=data_dir, output_dir=output_dir)
        if result in ("conflict", "error"):
            kept.append(row.path)
    _prune_files_dir(transcript_id, r)
    return kept


def relink(old_id: int, new_md: Path, data_dir: Optional[Path] = None) -> list[Path]:
    """Give a missing transcript's identity to a file under a new name.

    ``old_id`` must be flagged missing; ``new_md`` must exist and its stem must
    not be linked to anything yet (no campaign, no journal entry). The old row
    takes the new name, so its campaign position, journal entry, and speakers
    are kept; the new name's own row (reconcile may have created one) is
    removed. The old name's companion files are renamed to match
    (:func:`rename_companions`); returns the ones that couldn't be.

    Raises ValueError (not missing, or target already linked) or KeyError (no
    such file or transcript).
    """
    new_md = Path(new_md)
    output = get_output_root()
    if not new_md.is_file():
        raise KeyError(f"No transcript file named {new_md.stem!r}")
    new_stem = nfc(new_md.stem)
    new_dir = new_md.parent
    old_loc = locate(old_id, data_dir=data_dir)
    if old_loc is None:
        raise KeyError(f"No transcript with id {old_id}")
    if not old_loc.missing:
        raise ValueError(f"{old_loc.stem!r} is not missing")
    with db.transaction(data_dir) as conn:
        old = conn.execute("SELECT stem FROM transcripts WHERE id = ?", (old_id,)).fetchone()
        rows = conn.execute(
            "SELECT id FROM transcripts WHERE stem = ? LIMIT 2", (new_stem,)
        ).fetchall()
        if len(rows) > 1:
            raise ValueError(f"more than one session is named {new_stem!r}")
        if rows:
            linked = conn.execute(
                "SELECT 1 FROM transcripts WHERE id = ? AND campaign_id IS NOT NULL "
                "UNION SELECT 1 FROM journal_entries WHERE transcript_id = ?",
                (rows[0][0], rows[0][0]),
            ).fetchone()
            if linked:
                raise ValueError(f"{new_stem!r} already belongs to a campaign")
            conn.execute("DELETE FROM transcripts WHERE id = ?", (rows[0][0],))
        conn.execute("UPDATE transcripts SET stem = ?, missing_since = NULL WHERE id = ?",
                     (new_stem, old_id))
        _point_transcript_row(conn, old_id, new_md, data_dir, output)
    kept = rename_companions(old_id, old["stem"], new_stem, src_dir=old_loc.dir,
                             dst_dir=new_md.parent, output_dir=output, data_dir=data_dir)
    _reindex(old_id, data_dir)  # the old identity's index described the old file
    return kept


def relink_candidates(data_dir: Optional[Path] = None,
                      output_dir: Optional[Path] = None) -> list[Located]:
    """Present transcripts not linked to any campaign, newest first — the
    files a missing campaign entry can be relinked to."""
    with db.connection(data_dir) as conn:
        ids = [r[0] for r in conn.execute(
            "SELECT t.id FROM transcripts t WHERE t.missing_since IS NULL "
            "AND t.campaign_id IS NULL "
            "ORDER BY t.created_at DESC, t.stem"
        )]
        return [loc for loc in
                (locate(tid, conn=conn, data_dir=data_dir, output_dir=output_dir) for tid in ids)
                if loc is not None]


def _assign(conn: sqlite3.Connection, tid: int, campaign_id: Optional[int],
            position: Optional[int], stem: Optional[str] = None) -> None:
    """Set a session's campaign slot, and its stem when ``stem`` is given.

    The one primitive that writes a session's assignment; only
    ``transcript_moves.move_transcript`` moves a session between campaigns. A
    name already taken in the target (a campaign, or the root) violates a
    partial unique index; that is reported as a ValueError. The ``stem`` column
    is written only when it changes, so a plain assignment doesn't re-fire the
    title trigger.
    """
    row = conn.execute("SELECT stem FROM transcripts WHERE id = ?", (tid,)).fetchone()
    if row is None:
        raise KeyError(f"No transcript with id {tid}")
    new_stem = row[0] if stem is None else stem
    try:
        if new_stem != row[0]:
            conn.execute(
                "UPDATE transcripts SET campaign_id = ?, position = ?, stem = ? WHERE id = ?",
                (campaign_id, position, new_stem, tid),
            )
        else:
            conn.execute(
                "UPDATE transcripts SET campaign_id = ?, position = ? WHERE id = ?",
                (campaign_id, position, tid),
            )
    except sqlite3.IntegrityError:
        raise ValueError(f"a session named {new_stem!r} is already there") from None
