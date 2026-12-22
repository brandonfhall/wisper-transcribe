"""Needs attention: what wisper can't resolve on its own."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import (
    campaign_paths,
    db,
    file_registry,
)
from .campaign_paths import transcript_dirs
from .config import get_output_root
from .transcript_locations import Located, locate


def _companion_stem(name: str) -> Optional[str]:
    """The transcript stem a pattern-identifiable output-root file belongs to.

    Covers summaries, sidecars, excerpt clips, ``.md.bak`` backups, and
    ``.flac`` audio.
    """
    if name.endswith(".summary.md"):
        return name[: -len(".summary.md")]
    if name.endswith("_diar.json"):
        return name[: -len("_diar.json")]
    if "_excerpt_" in name and name.endswith((".mp3", ".txt")):
        return name.rsplit("_excerpt_", 1)[0]
    if name.endswith(".md.bak"):
        return name[: -len(".md.bak")]
    if name.lower().endswith(".flac"):
        return name[: -len(".flac")]
    return None


@dataclass
class MissingTranscript:
    id: int
    stem: str
    campaign: Optional[str]   # the campaign's display name


@dataclass
class PendingFolderRename:
    """A campaign folder rename that didn't finish (a file open, or a crash)."""

    slug: str
    campaign: str        # the campaign's display name
    folder: str          # the current folder
    pending: str         # the target folder
    neither: bool = False  # both directories are gone: Finish without folder


@dataclass
class Attention:
    """Everything the user has to resolve; nothing here is deleted automatically."""

    missing_transcripts: list[MissingTranscript] = field(default_factory=list)
    missing_files: list[file_registry.FileRow] = field(default_factory=list)
    unclaimed: list[Path] = field(default_factory=list)
    misplaced: list[Located] = field(default_factory=list)
    pending_folders: list[PendingFolderRename] = field(default_factory=list)
    folder_taken: list[tuple[int, str, str]] = field(default_factory=list)
    legacy_journals: list[str] = field(default_factory=list)
    missing_folders: list[tuple[int, str, str]] = field(default_factory=list)

    @property
    def total(self) -> int:
        return (len(self.missing_transcripts) + len(self.missing_files) + len(self.unclaimed)
                + len(self.misplaced) + len(self.pending_folders) + len(self.folder_taken)
                + len(self.legacy_journals) + len(self.missing_folders))


def needs_attention(output_dir: Optional[Path] = None,
                    data_dir: Optional[Path] = None,
                    report: Optional[file_registry.SyncReport] = None) -> Attention:
    """The transcripts and files that need the user's decision.

    - missing transcripts: rows flagged ``missing_since``;
    - missing files: registered companions, clips, or journals whose file is gone;
    - unclaimed files: pattern-matching files with no owner;
    - misplaced: present transcripts not in the folder their campaign names;
    - pending folder renames, taken folders, unadoptable legacy journals, and
      claimed folders gone from disk.

    The files come from ``report`` if given, else the latest
    :func:`file_registry.sync` report (taken on demand if there is none), and
    are re-checked against the disk.
    """
    from .journal_files import legacy_journal_path

    if output_dir is None:
        output_dir = get_output_root()
    if report is None:
        report = file_registry.last_report(data_dir, output_dir)
    if report is None:
        report = file_registry.sync(output_dir, data_dir)
    root_present = output_dir.is_dir()
    with db.connection(data_dir) as conn:
        missing = [MissingTranscript(r["id"], r["stem"], r["display_name"]) for r in conn.execute(
            "SELECT t.id, t.stem, c.display_name FROM transcripts t "
            "LEFT JOIN campaigns c ON c.id = t.campaign_id "
            "WHERE t.missing_since IS NOT NULL ORDER BY t.stem")]
        campaigns = [dict(r) for r in conn.execute(
            "SELECT id, slug, display_name, folder, folder_pending, folder_claimed, "
            "root_path, subfolder, root_move_pending FROM campaigns ORDER BY id")]
        present_ids = [r[0] for r in conn.execute(
            "SELECT id FROM transcripts WHERE missing_since IS NULL ORDER BY id")]

    misplaced = [loc for loc in (locate(tid, data_dir=data_dir, output_dir=output_dir)
                                 for tid in present_ids)
                 if loc is not None and loc.misplaced]

    pending_folders: list[PendingFolderRename] = []
    folder_taken: list[tuple[int, str, str]] = []
    legacy_journals: list[str] = []
    missing_folders: list[tuple[int, str, str]] = []
    for c in campaigns:
        folder = c["folder"]
        pending = c["folder_pending"]
        claimed = bool(c["folder_claimed"])
        if c["root_path"]:
            # A campaign root: unavailable or mid-move is not "missing" or
            # "taken"; there is nothing for the user to fix here.
            if legacy_journal_path(c["slug"], data_dir).is_file():
                legacy_journals.append(c["display_name"])
            if c["root_move_pending"] or not campaign_paths.root_available(c["root_path"]):
                continue
            path = campaign_paths.folder_path(output_dir, folder, c["root_path"], c["subfolder"])
            if claimed and not path.is_dir():
                missing_folders.append((c["id"], c["display_name"], folder))
            elif not claimed and path.is_dir() and not campaign_paths.holds_only_wisper(
                    path, folder):
                folder_taken.append((c["id"], c["display_name"], folder))
            continue
        path = output_dir / folder
        if pending is not None:
            pending_folders.append(PendingFolderRename(
                slug=c["slug"], campaign=c["display_name"], folder=folder, pending=pending,
                neither=root_present and not path.is_dir()
                and not (output_dir / pending).is_dir(),
            ))
            continue
        if claimed:
            if root_present and not path.is_dir():
                missing_folders.append((c["id"], c["display_name"], folder))
        elif path.is_dir() and not campaign_paths.holds_only_wisper(path, folder):
            folder_taken.append((c["id"], c["display_name"], folder))
        if legacy_journal_path(c["slug"], data_dir).is_file():
            legacy_journals.append(c["display_name"])

    return Attention(
        missing_transcripts=missing,
        missing_files=[r for r in report.missing if not os.path.lexists(r.path)],
        unclaimed=[p for p in report.unclaimed if os.path.isfile(p)],
        misplaced=misplaced,
        pending_folders=pending_folders,
        folder_taken=folder_taken,
        legacy_journals=legacy_journals,
        missing_folders=missing_folders,
    )


def delete_unowned_file(path: Path, output_dir: Optional[Path] = None,
                        data_dir: Optional[Path] = None) -> bool:
    """Delete a regular file in a scanned transcript directory that no ``files``
    row names.

    Returns False, deleting nothing, for anything else: a path not directly
    inside the output root or a scanned campaign folder (under the output root
    or a campaign root), a directory or symlink, a registered file, or a file
    that couldn't be removed. Callers decide which names are eligible.
    """
    if output_dir is None:
        output_dir = get_output_root()
    target = os.path.abspath(str(path))
    base = None
    for directory, _cid in transcript_dirs(data_dir=data_dir, output_dir=output_dir):
        candidate = os.path.abspath(str(directory))
        if not candidate.endswith(os.sep):
            candidate += os.sep
        rest = target[len(candidate):]
        if target.startswith(candidate) and rest and os.sep not in rest:
            base = candidate
            break
    if base is None:
        return False
    # Re-check on ``target`` itself, ahead of every filesystem call: CodeQL's
    # path-injection model needs the abspath + startswith pair to guard the
    # value that reaches the sink, not a flag set inside the loop.
    if not target.startswith(base) or not target[len(base):] or os.sep in target[len(base):]:
        return False
    if os.path.islink(target) or not os.path.isfile(target):
        return False
    if file_registry.is_registered(Path(target), data_dir=data_dir, output_dir=output_dir):
        return False
    if file_registry.unlink_paths([Path(target)]):
        return False
    file_registry.drop_from_report(data_dir, output_dir, paths=[Path(target)])
    return True
