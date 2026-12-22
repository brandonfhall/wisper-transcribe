"""Where campaign folders are and what their files are called.

A campaign's folder is ``<output root>/<campaigns.folder>``, or, when the
campaign has a root outside the output root (``campaigns.root_path``),
``<root_path>/<campaigns.subfolder>``; :func:`folder_path` and
:func:`campaign_dir` are the one place that decides. ``folder`` also names the
campaign's documents (``<folder> Journal.md``) in either layout.

Everything here only reads. Claiming and renaming folders is in
``campaign_folders`` and ``campaign_rename``.
"""
from __future__ import annotations

import os
import re
import sqlite3
import threading
import unicodedata
from pathlib import Path
from typing import Optional

from . import db
from .config import get_output_root

# Serializes filesystem location changes (folder renames, transcript moves)
# with reconcile: one lock per process, taken before the database transaction.
# A page-load reconcile takes it without blocking and skips when it's held. A
# second process isn't covered (see docs/dev/architecture.md).
LOCATION_LOCK = threading.RLock()
# Microsoft "Naming Files, Paths, and Namespaces": COM0-9, LPT0-9, and the superscript forms.
_RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
             *(f"{p}{d}" for p in ("COM", "LPT") for d in "0123456789¹²³")}
_CLUTTER = {".ds_store", "thumbs.db", "desktop.ini"}


class FolderTakenError(Exception):
    """The campaign's folder holds files wisper doesn't own, or can't be made."""


class FolderPendingError(FolderTakenError):
    """A folder rename is in progress for the campaign."""


class FolderMissingError(FolderTakenError):
    """The campaign's claimed folder is gone from the output root."""


class RootUnavailableError(FileNotFoundError):
    """The campaign's folder is outside the output root, and that root isn't
    there right now (an unplugged drive, a sync client offline, a host path in
    a container). Nothing is created, deleted, or flagged missing."""


def folder_path(output: Path, folder: str, root_path: Optional[str],
                subfolder: Optional[str]) -> Path:
    """A campaign's folder from its row: ``<root_path>/<subfolder>`` when it
    has a root outside the output root, else ``<output>/<folder>``."""
    if root_path:
        return Path(root_path) / (subfolder or "Transcripts")
    return Path(output) / folder


def campaign_dir(campaign_id: int, conn: Optional[sqlite3.Connection] = None, *,
                 data_dir: Optional[Path] = None,
                 output_dir: Optional[Path] = None) -> Path:
    """Where campaign ``campaign_id`` keeps its files. Never creates it.

    Raises ``KeyError`` for an unknown campaign.
    """
    output = Path(output_dir) if output_dir is not None else get_output_root()
    sql = "SELECT folder, root_path, subfolder FROM campaigns WHERE id = ?"
    if conn is not None:
        row = conn.execute(sql, (campaign_id,)).fetchone()
    else:
        with db.connection(data_dir) as c:
            row = c.execute(sql, (campaign_id,)).fetchone()
    if row is None:
        raise KeyError(f"Campaign {campaign_id} not found")
    return folder_path(output, row[0], row[1], row[2])


def root_available(root_path: Optional[str]) -> bool:
    """False when a campaign root is set and isn't a directory right now."""
    return not root_path or Path(root_path).is_dir()


def _trim(s: str) -> str:
    while True:
        t = s.strip().lstrip(".").rstrip(". ")
        if t == s:
            return s
        s = t


def _cut(s: str, room: int, byte_room: int) -> str:
    # ext4 and APFS cap one name at 255 bytes; the journal name adds to the folder's.
    s = s[:room]
    while len(s.encode("utf-8")) > byte_room:
        s = s[:-1]
    return s


def is_reserved(name: str) -> bool:
    """Whether Windows treats ``name`` as a device name (``con.txt`` and ``nul .md`` too)."""
    return name.partition(".")[0].rstrip().upper() in _RESERVED


def folder_name(display_name: str, room: int = 80, byte_room: int = 200) -> str:
    """A display name made safe as one folder name on Windows, macOS, and Linux."""
    s = unicodedata.normalize("NFC", display_name)
    s = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]', " ", s)
    s = re.sub(r"\s+", " ", s)
    s = _trim(_cut(_trim(s), room, byte_room))
    head, dot, tail = s.partition(".")
    core = head.rstrip()  # Windows ignores spaces before the extension: "nul .txt" is NUL
    if core.upper() in _RESERVED:
        s = _trim(_cut(core + "_" + head[len(core):] + dot + tail, room, byte_room))
    return s or "Campaign"


def journal_name(folder: str) -> str:
    """The campaign journal's file name; per campaign so Obsidian links stay unambiguous."""
    return f"{folder} Journal.md"


def combined_summary_name(folder: str) -> str:
    """The campaign's combined summary file name (one per campaign)."""
    return f"{folder} Combined Summary.md"


def recap_name(folder: str, stem: str) -> str:
    """A recap's file name: one per newest session stem, so several coexist."""
    return f"{folder} Recap \u2014 {stem}.md"


def _fold(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def inside(root: Path, name: str) -> Optional[Path]:
    """``root/name`` when it stays inside ``root``, else None (CWE-22 path guard).

    The two layers CodeQL recognises: strip leading components with
    ``os.path.basename``, then confirm with ``abspath`` + ``startswith``.
    """
    base = os.path.abspath(root)
    safe = os.path.basename(name)
    path = os.path.abspath(os.path.join(base, safe))
    if path == base or not path.startswith(base + os.sep):
        return None
    return Path(path)


def is_clutter(name: str) -> bool:
    """OS and wisper temp files that don't make a folder non-empty."""
    from .atomic_files import TEMP_PREFIX

    return name.lower() in _CLUTTER or name.startswith("._") or name.startswith(TEMP_PREFIX)


def _is_wisper_journal(path: Path) -> bool:
    from .journal_files import parse_journal

    try:
        meta, _ = parse_journal(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return False
    return isinstance(meta, dict) and meta.get("type") == "campaign-journal"


def _recap_stem(name: str, folder: str) -> Optional[str]:
    """The stem from ``<folder> Recap — <stem>.md``, or None (NFC, casefolded)."""
    prefix = recap_name(folder, "")[:-len(".md")]  # "<folder> Recap — "
    if len(name) <= len(prefix) or _fold(name[:len(prefix)]) != _fold(prefix):
        return None
    if name[-3:].lower() != ".md":
        return None
    stem = name[len(prefix):-3]
    return stem or None


def _document_kind(name: str, folder: str) -> Optional[tuple[str, Optional[str]]]:
    """``(kind, label)`` when ``name`` is one of this campaign's document files."""
    if _fold(name) == _fold(journal_name(folder)):
        return ("journal", None)
    if _fold(name) == _fold(combined_summary_name(folder)):
        return ("combined_summary", None)
    stem = _recap_stem(name, folder)
    return ("recap", stem) if stem is not None else None


def holds_only_wisper(path: Path, folder: str) -> bool:
    """True when the existing folder is empty or holds only this campaign's own
    documents: the journal, the combined summary, and recaps (no mkdir)."""
    try:
        names = [n for n in os.listdir(path) if not is_clutter(n)]
    except OSError:
        return False
    if not names:
        return True
    for name in names:
        doc = _document_kind(name, folder)
        if doc is None:
            return False
        if doc[0] == "journal" and not _is_wisper_journal(path / name):
            return False
    return True


def transcript_dirs(conn: Optional[sqlite3.Connection] = None, *,
                    data_dir: Optional[Path] = None,
                    output_dir: Optional[Path] = None) -> list[tuple[Path, Optional[int]]]:
    """The directories reconcile and sync scan: the output root, then each
    claimed campaign folder that exists (under the output root or a campaign
    root).

    ``(dir, None)`` is the output root; ``(folder, campaign_id)`` is a campaign
    folder. An unclaimed folder, a campaign mid-rename or mid root move, a
    campaign whose root is unavailable, and every other subfolder are never
    scanned. A campaign folder's documents are named after
    ``campaigns.folder``, not the directory's name: see :func:`folder_names`.
    """

    output = Path(output_dir) if output_dir is not None else get_output_root()
    dirs: list[tuple[Path, Optional[int]]] = [(output, None)]

    def collect(c: sqlite3.Connection) -> None:
        for r in c.execute(
            "SELECT id, folder, root_path, subfolder FROM campaigns "
            "WHERE folder_claimed = 1 AND folder_pending IS NULL AND root_move_pending = 0 "
            "ORDER BY id"
        ):
            path = folder_path(output, r["folder"], r["root_path"], r["subfolder"])
            if path.is_dir():
                dirs.append((path, r["id"]))

    if conn is not None:
        collect(conn)
    else:
        with db.connection(data_dir) as c:
            collect(c)
    return dirs


def folder_names(conn: sqlite3.Connection) -> dict[int, str]:
    """``campaigns.folder`` by campaign id: what a campaign folder's documents
    are named after, whichever directory the folder is."""
    return {r[0]: r[1] for r in conn.execute("SELECT id, folder FROM campaigns")}
