"""Transcript registry and file lifecycle.

A transcript is ``<output root>/<stem>.md`` plus a row in ``transcripts``
(``wisper.db``). The ``.md`` is the product (edited in Obsidian, synced); the
row is the identity that campaigns, journals, recordings, and jobs link to.
A write that touches both a file and a row can't be atomic, so one ordering
rule applies everywhere:

    the ``.md`` is the existence marker, the row follows it,
    and companion files follow the row.

- Creating: write the ``.md`` (atomically), then :func:`register` the row.
- Deleting (:func:`delete_transcript`, the only delete path): read the
  companion paths (including the ``files`` rows), unlink the ``.md``, delete
  the row (cascades), then unlink the companions best-effort.

Every transcript, summary, sidecar, and journal write goes through
:func:`atomic_write_text`, so a crash leaves the old file or the new one,
never a truncated one. Transcript and summary rewrites use
:func:`save_transcript`/:func:`save_summary`, which also update the search
index (a test enforces it).
"""
from __future__ import annotations

import glob
import json
import logging
import os
import sqlite3
from collections.abc import Iterable
from pathlib import Path
from typing import Literal, Optional

from . import db, file_registry
from .atomic_files import atomic_write_text, nfc
from .config import get_output_root
from .transcript_locations import (
    ANY,
    SIDECAR_SUFFIX,
    Located,
    _dirs_equal,
    _locate_path_in,
    _path_stem,
    _stem_row,
    _transcript_files_dir,
    _under_campaign_root,
    dir_campaign,
    expected_dir,
    locate,
    locate_many,
    locate_path,
    safe_path,
)

log = logging.getLogger(__name__)

# A stem's byte budget: 255 minus the longest companion suffix
# ("_excerpt_SPEAKER_00.mp3") and the atomic-write temp name's additions.
MAX_STEM_BYTES = 180


class TranscriptExistsError(FileExistsError):
    """A transcript with this name already exists and overwrite wasn't chosen."""

    def __init__(self, stem: str) -> None:
        super().__init__(f"A transcript named {stem!r} already exists")
        self.stem = stem


def save_transcript(md_path: Path, text: str) -> None:
    """Rewrite an existing transcript ``.md`` and reindex it for search.

    For edits (renames, refine). A new transcript is written by the pipeline
    and indexed by :func:`register`. Files outside the output root are
    written but not indexed.
    """
    from .search_index import reindex_path
    atomic_write_text(md_path, text)
    _refresh_transcript_row(Path(md_path))
    reindex_path(md_path)


def save_summary(summary_path: Path, text: str) -> None:
    """Write a ``<stem>.summary.md`` and reindex its transcript for search."""
    from .search_index import SUMMARY_SUFFIX, reindex_path
    atomic_write_text(summary_path, text)
    if Path(summary_path).name.endswith(SUMMARY_SUFFIX):  # not a custom --output name
        _register_summary(Path(summary_path), SUMMARY_SUFFIX)
        reindex_path(summary_path)


def _refresh_transcript_row(md_path: Path) -> None:
    """Re-stat the ``transcript`` file row after a rewrite; best-effort."""
    try:
        loc = locate_path(Path(md_path))
        if loc is None:
            return
        row = file_registry.file_for(file_registry.Owner("transcript", loc.id), "transcript")
        if row is not None:
            file_registry.refresh(row)
    except Exception:
        log.debug("Could not refresh the file record for %s", Path(md_path).name, exc_info=True)


def _register_summary(summary_path: Path, suffix: str) -> None:
    """Register ``<stem>.summary.md`` for a registered transcript; best-effort.

    A file outside the output root (a CLI ``--output``) isn't tracked.
    """
    try:
        summary_path = Path(summary_path)
        md = summary_path.with_name(f"{summary_path.name[: -len(suffix)]}.md")
        loc = locate_path(md, output_dir=get_output_root())
        owner = file_registry.Owner("transcript", loc.id) if loc else None
        file_registry.add_if_owned(summary_path, kind="summary", owner=owner,
                                   output_dir=get_output_root())
    except Exception:
        log.debug("Could not register %s", Path(summary_path).name, exc_info=True)


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def _file_timestamp(path: Path) -> str:
    from datetime import UTC, datetime
    return datetime.fromtimestamp(path.stat().st_mtime, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _modified_local(path: Optional[Path]) -> Optional[str]:
    """A file's last-modified time as ``%Y-%m-%d %H:%M`` local, or None."""
    if path is None:
        return None
    from datetime import datetime
    try:
        return datetime.fromtimestamp(Path(path).stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    except OSError:
        return None


def validate_new_stem(name: str) -> Optional[str]:
    """``name`` as a new session stem, or None when it is refused.

    NFC-normalized and stripped. Non-empty, at most 100 characters and
    ``MAX_STEM_BYTES`` UTF-8 bytes (filesystems cap a name at 255 bytes, and
    companions and atomic-write temp names add to the stem); no
    path separators (``/ \\ : * ? " < > |``) or control characters or DEL; no
    leading dot (which also refuses an atomic-write temp name); no trailing dot
    or space; not ending in ``.summary`` or ``.md`` (case-insensitive); and not
    a Windows device name.
    """
    from .campaign_paths import is_reserved

    if not name:
        return None
    name = nfc(name).strip()
    if not name or len(name) > 100 or len(name.encode("utf-8")) > MAX_STEM_BYTES:
        return None
    if any(c in '/\\:*?"<>|' or ord(c) < 32 or ord(c) == 127 for c in name):
        return None
    if name.startswith(".") or name.endswith((".", " ")):
        return None
    low = name.casefold()
    if low.endswith((".summary", ".md")):
        return None
    if is_reserved(name):
        return None
    return name


def stem_from_title(title: Optional[str]) -> Optional[str]:
    """A session stem made from free text such as a recording's name, or None.

    Unlike :func:`validate_new_stem`, which refuses a bad name, this repairs
    one: whitespace runs become one space, path separators and control
    characters become ``-``, leading dots and trailing dots/spaces go, the
    name is cut to the length limits, and a Windows device name gets ``_``.
    The result still passes through :func:`validate_new_stem`, so None means
    nothing usable was left.
    """
    import re

    from .campaign_paths import is_reserved

    if not title:
        return None
    name = re.sub(r"\s+", " ", nfc(title))
    name = re.sub(r'[/\\:*?"<>|\x00-\x1f\x7f]', "-", name).strip().lstrip(".")
    name = name[:100]
    while len(name.encode("utf-8")) > MAX_STEM_BYTES:
        name = name[:-1]
    name = name.rstrip(". ")
    if name and is_reserved(name):
        name += "_"
    return validate_new_stem(name)


def next_free_stem(directory: Path, stem: str, campaign_id: Optional[int],
                   conn: Optional[sqlite3.Connection] = None, *,
                   also_taken: Iterable[str] = ()) -> str:
    """A free session name in ``directory`` for campaign ``campaign_id``.

    ``stem``, else ``stem (2)``, ``stem (3)``, …: the first with no
    ``<name>.md`` or ``<name>.flac`` in ``directory``, no ``(campaign_id, name)``
    row (casefolded where the filesystem ignores case), not the folder's
    journal name, and not in ``also_taken`` (names queued jobs will write).
    ``campaign_id`` ``None`` means the output root.
    """
    from .campaign_paths import journal_name

    directory = Path(directory)
    fold = file_registry._fold(directory)
    journal = None
    if campaign_id is not None:
        # The journal is named after campaigns.folder, which for a campaign
        # root is not the directory's own name.
        sql = "SELECT folder FROM campaigns WHERE id = ?"
        if conn is not None:
            frow = conn.execute(sql, (campaign_id,)).fetchone()
        else:
            with db.connection() as c:
                frow = c.execute(sql, (campaign_id,)).fetchone()
        journal = journal_name(frow[0] if frow is not None else directory.name)[:-len(".md")]

    queued = {file_registry._key(nfc(n), fold) for n in also_taken}

    def taken(name: str) -> bool:
        if file_registry._key(name, fold) in queued:
            return True
        for suffix in (".md", ".flac"):
            path = safe_path(name, suffix, directory)
            if path is not None and path.is_file():
                return True
        if journal is not None and file_registry._key(name, fold) == file_registry._key(journal, fold):
            return True
        if conn is not None:
            return _stem_taken(conn, campaign_id, name, fold)
        with db.connection() as c:
            return _stem_taken(c, campaign_id, name, fold)

    candidate = nfc(stem)
    if not taken(candidate):
        return candidate
    n = 2
    while True:
        candidate = f"{nfc(stem)} ({n})"
        if not taken(candidate):
            return candidate
        n += 1


def _stem_taken(conn: sqlite3.Connection, campaign_id: Optional[int], stem: str,
                fold: bool) -> bool:
    if _stem_row(conn, campaign_id, stem) is not None:
        return True
    if not fold:
        return False
    if campaign_id is None:
        rows = conn.execute("SELECT stem FROM transcripts WHERE campaign_id IS NULL")
    else:
        rows = conn.execute("SELECT stem FROM transcripts WHERE campaign_id = ?", (campaign_id,))
    want = file_registry._key(stem, fold)
    return any(file_registry._key(r[0], fold) == want for r in rows)


def list_transcripts(conn: Optional[sqlite3.Connection] = None, *,
                     campaign_id: object = ANY,
                     limit: Optional[int] = None,
                     data_dir: Optional[Path] = None,
                     output_dir: Optional[Path] = None) -> list[Located]:
    """Every **present** transcript, newest file first (the first ``limit``).

    ``campaign_id`` defaults to :data:`ANY`; ``None`` means the root only, an
    int one campaign. Ordered by the ``transcript`` row's ``mtime_ns``
    descending (rows without a fingerprint last), then ``created_at``
    descending, then ``id``. Rows flagged missing are left out; they belong to
    Needs attention and their campaign page.
    """
    output = Path(output_dir) if output_dir is not None else get_output_root()
    if conn is not None:
        return list(locate_many(_list_ids(conn, campaign_id)[:limit], conn,
                                data_dir=data_dir, output_dir=output).values())
    with db.connection(data_dir) as c:
        return list_transcripts(c, campaign_id=campaign_id, limit=limit,
                                data_dir=data_dir, output_dir=output)


def count_transcripts(data_dir: Optional[Path] = None) -> int:
    """How many transcripts :func:`list_transcripts` lists."""
    with db.connection(data_dir) as conn:
        return conn.execute(
            "SELECT count(*) FROM transcripts WHERE missing_since IS NULL").fetchone()[0]


def _list_ids(conn: sqlite3.Connection, campaign_id: object) -> list[int]:
    """Ids of present transcripts in the required order (see list_transcripts)."""
    if campaign_id is ANY:
        where, params = "t.missing_since IS NULL", []
    elif campaign_id is None:
        where, params = "t.missing_since IS NULL AND t.campaign_id IS NULL", []
    else:
        where, params = "t.missing_since IS NULL AND t.campaign_id = ?", [campaign_id]
    rows = conn.execute(
        "SELECT t.id FROM transcripts t "
        "LEFT JOIN files f ON f.transcript_id = t.id AND f.kind = 'transcript' "
        f"WHERE {where} "
        "ORDER BY (f.mtime_ns IS NULL), f.mtime_ns DESC, t.created_at DESC, t.id",
        params,
    ).fetchall()
    return [r[0] for r in rows]


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

def ensure_row(conn: sqlite3.Connection, stem: str, output_dir: Optional[Path] = None,
               *, campaign_id: Optional[int] = None) -> int:
    """The registry row for ``stem`` in a campaign, created if absent (in ``conn``).

    ``campaign_id`` ``None`` means the root. A new campaign row is appended to
    the campaign's order; a root row has no position. A new row whose ``.md``
    doesn't exist is flagged ``missing_since`` (e.g. a campaign association
    made before the transcript was written).
    """
    stem = nfc(stem)
    row = _stem_row(conn, campaign_id, stem)
    if row is not None:
        return row[0]
    output = Path(output_dir) if output_dir is not None else get_output_root()
    expected = output if campaign_id is None else expected_dir(campaign_id, conn, output_dir=output)
    md = safe_path(stem, ".md", expected)
    exists = md is not None and md.is_file()
    now = db.now_utc()
    position = None
    if campaign_id is not None:
        position = conn.execute(
            "SELECT coalesce(max(position), -1) + 1 FROM transcripts WHERE campaign_id = ?",
            (campaign_id,),
        ).fetchone()[0]
    return conn.execute(
        "INSERT INTO transcripts (stem, campaign_id, position, created_at, missing_since) "
        "VALUES (?, ?, ?, ?, ?) RETURNING id",
        (stem, campaign_id, position, _file_timestamp(md) if exists else now,
         None if exists else now),
    ).fetchone()[0]


def _row_for_path(conn: sqlite3.Connection, md_path: Path, *,
                  data_dir: Optional[Path] = None,
                  output_dir: Optional[Path] = None) -> Optional[int]:
    """The transcript row the ``.md`` at ``md_path`` belongs to, else None.

    Runs inside the caller's ``conn`` and touches no files or speakers; it may
    create the row (:func:`ensure_row`) for a new ``.md`` in a transcript folder. A file already registered as
    some transcript's ``.md`` is that transcript, whatever its campaign (a
    misplaced session re-transcribed in place keeps its row). Otherwise, in a
    transcript folder, a row of that campaign and stem is the file's session,
    unless that row already has a different, present ``.md`` (a misplaced
    session: the newcomer must not take over the row).
    """
    output = Path(output_dir) if output_dir is not None else get_output_root()
    md_path = Path(md_path)
    found = _locate_path_in(conn, md_path, output)
    if found is not None:
        return found
    has_dir, campaign_id = dir_campaign(md_path.parent, conn, output_dir=output)
    if not has_dir:
        return None
    stem = _path_stem(md_path)
    row = _stem_row(conn, campaign_id, stem)
    if row is None:
        return ensure_row(conn, stem, output, campaign_id=campaign_id)
    registered = conn.execute(
        "SELECT root, rel_path FROM files WHERE transcript_id = ? AND kind = 'transcript' LIMIT 1",
        (row[0],),
    ).fetchone()
    if registered is not None:
        other = file_registry.roots(conn, output_dir=output).path(registered[0], registered[1])
        if _same_file(other, md_path) or not other.is_file():
            return row[0]
        return None  # a different, present .md already owns that row
    return row[0]


def _forget_old_audio(conn: sqlite3.Connection, tid: int, source: Path, job_keeps_audio: bool,
                      data_dir: Optional[Path], output: Path) -> None:
    """Drop the links to audio that a transcript's new text wasn't made from.

    A recording stays linked only when ``source`` is one of its files. Without
    ``job_keeps_audio`` nothing records the new audio, so an ``audio`` row for
    any other file is dropped too; the file stays on disk.
    """
    rec = conn.execute("SELECT id FROM recordings WHERE transcript_id = ?", (tid,)).fetchone()
    if rec is not None:
        folder = os.path.realpath(db._data_dir(data_dir) / "recordings" / rec["id"])
        if not Path(os.path.realpath(source)).is_relative_to(folder):
            conn.execute("UPDATE recordings SET transcript_id = NULL WHERE id = ?", (rec["id"],))
    if job_keeps_audio:
        return
    owner = file_registry.Owner("transcript", tid)
    row = file_registry.file_for(owner, "audio", conn=conn, data_dir=data_dir, output_dir=output)
    if row is not None and not _same_file(row.path, source):
        file_registry.forget_kind(owner, "audio", conn=conn, data_dir=data_dir, output_dir=output)


def audio_is_copy(audio: Path, combined: Path) -> bool:
    """Whether a transcript's own audio is a copy of its recording's track,
    judged by length. True when either length can't be read."""
    from .audio_utils import get_duration

    try:
        return abs(get_duration(Path(audio)) - get_duration(Path(combined))) <= 2.0
    except Exception:
        return True


def register(md_path: Path, *, origin: Literal["job", "reconcile"],
             source: Optional[Path] = None, job_keeps_audio: bool = True,
             data_dir: Optional[Path] = None) -> Optional[int]:
    """Record that the ``.md`` at ``md_path`` exists. Returns the row id, or None.

    Call after the ``.md`` is written. The row is found (or created) by
    :func:`_row_for_path`, so a file in a campaign folder joins that campaign and
    a misplaced session keeps its row. An existing row keeps its id, campaign
    position, and journal entries, so an overwrite or re-transcribe keeps its
    links; a row flagged missing is un-flagged. ``origin`` is ``"job"`` when the
    app just wrote the file (an existing, journaled transcript then marks that
    campaign's journal stale), ``"reconcile"`` when it was found on disk. None
    means nothing was registered (the file is in no transcript folder).

    ``source`` is the audio a job transcribed: a recording or audio copy linked
    to the overwritten text is unlinked when it isn't that one
    (:func:`_forget_old_audio`). ``job_keeps_audio`` is False for a CLI run,
    which stores no audio copy of its own.
    """
    if origin not in ("job", "reconcile"):
        raise ValueError(f"invalid origin: {origin!r}")
    md_path = Path(md_path)
    output = get_output_root()
    stale_sidecar = None
    with db.transaction(data_dir) as conn:
        tid = _row_for_path(conn, md_path, data_dir=data_dir, output_dir=output)
        if tid is None:
            log.warning("Not registering %s: it is not in a transcript folder", md_path.name)
            return None
        stem = conn.execute("SELECT stem FROM transcripts WHERE id = ?", (tid,)).fetchone()[0]
        row = conn.execute("SELECT missing_since FROM transcripts WHERE id = ?", (tid,)).fetchone()
        if row["missing_since"] is not None:
            conn.execute("UPDATE transcripts SET missing_since = NULL WHERE id = ?", (tid,))
            if origin == "job":
                log.info("Reused the name of a previously missing transcript: %s", stem)
        if origin == "job":
            # Overwritten or re-transcribed: a journal that folded the old text
            # describes something else. Flag it; never un-fold automatically.
            conn.execute(
                "UPDATE campaigns SET journal_stale_since = coalesce(journal_stale_since, ?) "
                "WHERE id IN (SELECT campaign_id FROM journal_entries WHERE transcript_id = ?)",
                (db.now_utc(), tid),
            )
            if source is not None:
                _forget_old_audio(conn, tid, Path(source), job_keeps_audio, data_dir, output)
            # The old run's speakers describe the old text. A web job writes
            # fresh ones (write_sidecar) right after; a CLI overwrite has none.
            conn.execute("DELETE FROM transcript_speakers WHERE transcript_id = ?", (tid,))
            removed = file_registry.forget_kind(file_registry.Owner("transcript", tid), "sidecar",
                                                conn=conn, data_dir=data_dir, output_dir=output)
            # Beside this .md: the output root may hold another session of the same name.
            stale_sidecar = removed[0] if removed else safe_path(stem, SIDECAR_SUFFIX, md_path.parent)
        file_registry.add_if_owned(md_path, kind="transcript",
                                   owner=file_registry.Owner("transcript", tid),
                                   conn=conn, data_dir=data_dir, output_dir=output)
    if stale_sidecar is not None:
        try:
            stale_sidecar.unlink(missing_ok=True)
        except OSError:  # held open on Windows; the new run replaces it
            log.warning("Could not delete the old %s", stale_sidecar.name, exc_info=True)
    # The app just wrote this file: index it now. Files found on disk
    # (reconcile) are left to the backfill, so no request parses them.
    if origin == "job":
        _reindex(tid, data_dir)
    return tid


def _reindex(transcript_id: int, data_dir: Optional[Path]) -> None:
    """Index a transcript the app just wrote or relinked; never fails the write."""
    from .search_index import reindex
    try:
        reindex(transcript_id, data_dir=data_dir)
    except Exception:
        log.warning("Search reindex failed for transcript %s", transcript_id, exc_info=True)


# ---------------------------------------------------------------------------
# Deletion
# ---------------------------------------------------------------------------

def _companion_paths(loc: Located, conn: Optional[sqlite3.Connection] = None) -> list[Path]:
    """Every file that belongs to ``loc``'s transcript except its ``.md``.

    The union of three sources, so unregistered files are still found:
    - the transcript's ``files`` rows (summary, sidecar, audio, excerpts, backup);
    - the names derived from the stem, in :attr:`Located.dir` (summary,
      sidecar, ``glob.escape``d excerpt clips);
    - an old sidecar's ``input_path``, only inside the output root (old
      sidecars point at temp dirs or user files) and never under
      ``<data>/recordings/``.

    Read before anything is deleted: an audio copy's name can't be derived
    from the stem.
    """
    output_dir = get_output_root()
    r = file_registry.roots(conn, output_dir=output_dir)
    stem = loc.stem
    paths: list[Path] = []
    seen: set[str] = set()

    def add(path: Path) -> None:
        key = os.path.normcase(os.path.abspath(path))
        if key not in seen:
            seen.add(key)
            if not owned_elsewhere(path):
                paths.append(path)

    recordings = Path(os.path.realpath(db._data_dir(None) / "recordings"))

    def owned_elsewhere(path: Path) -> bool:
        """Registered to something else: a name can be reused by another session."""
        if conn is None:
            return False
        return any(file_registry._owner_of(row) != file_registry.Owner("transcript", loc.id)
                   for row in file_registry.rows_at(conn, path, r))

    def in_recordings(path: Path) -> bool:
        return Path(os.path.realpath(path)).is_relative_to(recordings)

    for path in loc.companions.values():
        if not in_recordings(path):
            add(path)
    summary = loc.companion(".summary.md")
    add(summary)
    sidecar = loc.companion(SIDECAR_SUFFIX)
    add(sidecar)
    try:
        stored = json.loads(sidecar.read_text(encoding="utf-8")).get("input_path")
    except (OSError, ValueError, AttributeError):
        stored = None
    if stored:
        base = os.path.abspath(str(loc.companion_dir))
        if not base.endswith(os.sep):
            base += os.sep
        candidate = os.path.abspath(stored)
        if (candidate.startswith(base) and not candidate.endswith(".md")
                and not in_recordings(Path(candidate))):
            add(Path(candidate))
    if loc.md is not None:
        # glob.escape: a stem like "mix*" must not match other transcripts' clips.
        clip_dirs = [loc.dir] + ([loc.files_dir] if loc.files_dir is not None else [])
        for clip in (c for d in clip_dirs for c in d.glob(f"{glob.escape(stem)}_excerpt_*")):
            # Only this transcript's clips: the prefix also matches another
            # session named "<stem>_excerpt_..." and its .md and companions.
            if any(kind in ("excerpt", "excerpt_text") and nfc(owner) == nfc(stem)
                   for kind, owner, _label in file_registry._output_candidates(clip.name)):
                add(clip)
    return paths


def delete_blocked(transcript_id: int, data_dir: Optional[Path] = None) -> bool:
    """Whether a pending or running job (or a capture) uses this transcript or
    its campaign, the rule rename and move use: deleting under a refine,
    summarize, or retranscribe job would fail it or leave an orphan ``.md``."""
    from .job_history import active_jobs

    with db.connection(data_dir) as conn:
        row = conn.execute(
            "SELECT t.campaign_id, c.slug FROM transcripts t "
            "LEFT JOIN campaigns c ON c.id = t.campaign_id WHERE t.id = ?",
            (transcript_id,),
        ).fetchone()
        if row is None:
            return False
        return bool(active_jobs(conn, transcript_id=transcript_id,
                                campaign_ids={row[0]} - {None},
                                campaign_slugs={row[1]} - {None}))


def _out_of_reach(loc: Located, r: file_registry.Roots) -> bool:
    """Whether the place ``loc``'s ``.md`` lives in is offline (an unplugged
    drive, an unsynced vault): the file may still exist there."""
    for campaign_id, folder in r.campaigns.items():
        if _dirs_equal(loc.dir, folder, False):
            return campaign_id in r.unavailable
    return not r.output.is_dir()


def delete_transcript(transcript_id: int, data_dir: Optional[Path] = None,
                      output_dir: Optional[Path] = None) -> Literal["deleted", "kept", "absent"]:
    """Delete a transcript, its links, and its companion files.

    The only way a transcript is deleted. Follows the ordering rule: read the
    companion paths (registered and name-derived) before any write lock,
    unlink the ``.md``, delete the row in one transaction (cascading to its
    ``files``, campaign, and journal rows), then unlink the companions. A
    crash between the last two steps leaves companions with no ``.md`` and
    no row; Needs attention lists them.

    Returns ``"absent"`` when there is no such row, ``"kept"`` when the ``.md``
    couldn't be unlinked or its folder is offline (nothing is deleted), else
    ``"deleted"``.
    """
    output = Path(output_dir) if output_dir is not None else get_output_root()
    with db.connection(data_dir) as conn:
        loc = locate(transcript_id, conn=conn, data_dir=data_dir, output_dir=output_dir)
        if loc is None:
            return "absent"
        if not loc.md.is_file() and _out_of_reach(
                loc, file_registry.roots(conn, data_dir=data_dir, output_dir=output)):
            log.warning("Not deleting %s: its folder isn't available", loc.md.name)
            return "kept"
        companions = _companion_paths(loc, conn)
    md = loc.md
    try:
        md.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("Could not delete %s: %s", md.name, exc)
        return "kept"  # the file is still there, so the row stays too

    with db.transaction(data_dir) as conn:
        # Cascades to files/campaign/journal/speaker rows; a recording that
        # produced it goes back to "completed" (recordings.transcript_id SET NULL).
        conn.execute("DELETE FROM transcripts WHERE id = ?", (transcript_id,))

    for path in companions:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    if loc.files_dir is not None:
        try:
            loc.files_dir.rmdir()  # only when empty: wisper's own folder for this id
        except OSError:
            pass
    return "deleted"


def _point_transcript_row(conn: sqlite3.Connection, tid: int, md: Path,
                          data_dir: Optional[Path], output_dir: Path) -> None:
    """Make the ``transcript`` file row of transcript ``tid`` name ``md``.

    A transcript that went missing before its first sync has no row yet, so
    it is registered instead.
    """
    owner = file_registry.Owner("transcript", tid)
    row = file_registry.file_for(owner, "transcript", conn=conn,
                                 data_dir=data_dir, output_dir=output_dir)
    try:
        if row is not None:
            file_registry.repoint(row, md, conn=conn, data_dir=data_dir, output_dir=output_dir)
            return
    except (ValueError, sqlite3.Error, OSError):
        log.warning("Could not re-point the file record to %s", md.name, exc_info=True)
        return
    file_registry.add_if_owned(md, kind="transcript", owner=owner, conn=conn,
                               data_dir=data_dir, output_dir=output_dir)


def audio_path(md_path: Path, conn: Optional[sqlite3.Connection] = None,
               data_dir: Optional[Path] = None,
               output_dir: Optional[Path] = None) -> Optional[Path]:
    """Where a transcript's audio is, or None.

    The transcript's ``audio`` file if it exists; else, for a transcript made
    from a recording, that recording's combined track (``combined.flac``, or a
    legacy ``combined.wav``) if it exists. The recording's file is never a
    transcript's own, so deleting the transcript leaves it.
    """
    md_path = Path(md_path)
    if conn is None:
        with db.connection(data_dir) as opened:
            return _audio_for(md_path, opened, data_dir, output_dir)
    return _audio_for(md_path, conn, data_dir, output_dir)


def _audio_for(md_path: Path, conn: sqlite3.Connection, data_dir: Optional[Path],
               output_dir: Optional[Path]) -> Optional[Path]:
    loc = locate_path(md_path, conn=conn, data_dir=data_dir, output_dir=output_dir)
    if loc is None:
        return None
    audio = loc.companions.get(("audio", ""))
    if audio is not None and audio.is_file():
        return audio
    rec = conn.execute("SELECT id FROM recordings WHERE transcript_id = ?",
                       (loc.id,)).fetchone()
    if rec is not None:
        from .recording_manager import existing_combined_path
        combined = existing_combined_path(rec["id"], data_dir)
        if combined is not None:
            return combined
    return None


def _prune_files_dir(transcript_id: int, r: file_registry.Roots) -> None:
    """Remove ``<data>/transcript-files/<id>`` once nothing is left in it."""
    try:
        _transcript_files_dir(transcript_id, r).rmdir()
    except OSError:
        pass


def _make_files_dir(target: Path, r: file_registry.Roots) -> None:
    """Create ``<data>/transcript-files/<id>`` before a file moves into it."""
    if _dirs_equal(target.parent.parent, r.data / file_registry.TRANSCRIPT_FILES_DIR, False):
        target.parent.mkdir(parents=True, exist_ok=True)


def companion_dir_for(md_path: Path, *, data_dir: Optional[Path] = None,
                      output_dir: Optional[Path] = None) -> Optional[Path]:
    """Where the transcript at ``md_path`` keeps its audio, ``_diar.json``,
    excerpt clips, and ``.md.bak``. Never creates anything.

    The ``.md``'s own folder; for a ``.md`` under a campaign root,
    ``<data>/transcript-files/<transcript id>`` instead, so a vault holds only
    Markdown. None for a ``.md`` under a campaign root with no transcript row
    yet: the caller writes nothing rather than write it beside the ``.md``.
    Decided by where the ``.md`` is, not by its row.
    """
    md_path = Path(md_path)
    output = Path(output_dir) if output_dir is not None else get_output_root()
    with db.connection(data_dir) as conn:
        r = file_registry.roots(conn, data_dir=data_dir, output_dir=output)
        if not _under_campaign_root(md_path.parent, r):
            return md_path.parent
        loc = locate_path(md_path, conn=conn, data_dir=data_dir, output_dir=output)
        return None if loc is None else _transcript_files_dir(loc.id, r)


def companion_target(md_path: Path, suffix: str, *, data_dir: Optional[Path] = None,
                     output_dir: Optional[Path] = None) -> Optional[Path]:
    """``<stem><suffix>`` in :func:`companion_dir_for`, or None (no place yet,
    or an unsafe stem)."""
    directory = companion_dir_for(md_path, data_dir=data_dir, output_dir=output_dir)
    if directory is None:
        return None
    return safe_path(Path(md_path).stem, suffix, directory)


def backup_target(md_path: Path, *, data_dir: Optional[Path] = None,
                  output_dir: Optional[Path] = None) -> Path:
    """Where a refine writes the transcript's ``.md.bak``: in
    :func:`companion_dir_for` (created), else beside the ``.md``."""
    target = companion_target(md_path, ".md.bak", data_dir=data_dir, output_dir=output_dir)
    if target is None:
        md_path = Path(md_path)
        return md_path.with_suffix(md_path.suffix + ".bak")
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def audio_target(md_path: Path, *, data_dir: Optional[Path] = None,
                 output_dir: Optional[Path] = None) -> Optional[Path]:
    """Where a transcript's kept audio copy belongs (``<stem>.flac`` in
    :func:`companion_dir_for`). Never creates anything."""
    return companion_target(md_path, ".flac", data_dir=data_dir, output_dir=output_dir)


def companion_home(transcript_id: int, name: str, directory: Path,
                   r: file_registry.Roots) -> Path:
    """Where a non-Markdown companion called ``name`` belongs when its ``.md``
    is in ``directory``: ``directory / name``, or for a campaign root
    ``<data>/transcript-files/<transcript id>/<name>``. Every move and rename
    uses it, so these files never land in a vault."""
    if _under_campaign_root(directory, r):
        return _transcript_files_dir(transcript_id, r) / name
    return Path(directory) / name


def _same_location(a: Path, b: Path, fold: bool) -> bool:
    return (_dirs_equal(a.parent, b.parent, fold)
            and file_registry._key(a.name, fold) == file_registry._key(b.name, fold))


def _same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.realpath(a) == os.path.realpath(b)


def set_audio(md_path: Path, path: Optional[Path], *, data_dir: Optional[Path] = None,
              output_dir: Optional[Path] = None) -> None:
    """Record ``path`` as the transcript's ``audio`` file, or clear it (None).

    A different file replaced by this call is deleted after the commit, so
    call it after your own transaction. Raises ``ValueError`` for a path
    outside the output root or under ``<data>/recordings/``: a recording's
    audio belongs to the recording. Does nothing when the ``.md`` isn't in a
    transcript folder.
    """
    md_path = Path(md_path)
    output = Path(output_dir) if output_dir is not None else get_output_root()
    with db.transaction(data_dir) as conn:
        tid = _row_for_path(conn, md_path, data_dir=data_dir, output_dir=output)
        if tid is None:
            log.warning("Not recording audio for %s: it is not in a transcript folder", md_path.name)
            return
        owner = file_registry.Owner("transcript", tid)
        if path is None:
            replaced = file_registry.forget_kind(owner, "audio", conn=conn,
                                                 data_dir=data_dir, output_dir=output)
        else:
            old = file_registry.add(Path(path), kind="audio", owner=owner, conn=conn,
                                    data_dir=data_dir, output_dir=output)
            replaced = [old] if old is not None else []
    for old in replaced:
        if path is not None and _same_file(old, Path(path)):
            continue
        try:
            if old.is_file() and not old.name.endswith(".md"):
                old.unlink()
        except OSError:
            pass


