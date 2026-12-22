"""Atomic file writes and file-name comparison, shared by every storage module."""
from __future__ import annotations

import logging
import os
import threading
import time
import unicodedata
from pathlib import Path

log = logging.getLogger(__name__)

# Prefix of atomic-write temp files, so reconcile can sweep crash leftovers.
TEMP_PREFIX = ".wisper-tmp-"
# os.replace() onto a file another process holds open without
# FILE_SHARE_DELETE (Obsidian, antivirus, the search indexer) fails on
# Windows with these codes. Retried with backoff, then written in place.
_WINDOWS_SHARING_ERRORS = {5, 32, 33}
_REPLACE_ATTEMPTS = 8
_REPLACE_FIRST_DELAY_S = 0.01
_IS_WINDOWS = os.name == "nt"


def replace_file(src: Path, dst: Path) -> bool:
    """``os.replace`` with the Windows sharing-violation retry.

    Returns False when every attempt hit a sharing violation (the caller
    falls back to an in-place write).
    """
    if not _IS_WINDOWS:
        os.replace(src, dst)
        return True
    delay = _REPLACE_FIRST_DELAY_S
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(src, dst)
            return True
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in _WINDOWS_SHARING_ERRORS:
                raise
            if attempt < _REPLACE_ATTEMPTS - 1:
                time.sleep(delay)
                delay *= 2
    return False


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Write ``text`` to ``path`` via a temp file in the same dir + ``os.replace``.

    A crash mid-write leaves either the old file or the new one. On Windows,
    if another process keeps the target locked through every retry (~1.3 s),
    the text is written in place instead and a warning is logged.
    """
    path = Path(path)
    tmp = path.with_name(f"{TEMP_PREFIX}{path.name}.{os.getpid()}-{threading.get_ident()}")
    try:
        with open(tmp, "w", encoding=encoding) as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if not replace_file(tmp, path):
            log.warning("%s is locked by another program; writing it in place", path.name)
            with open(path, "w", encoding=encoding) as fh:
                fh.write(text)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def nfc(stem: str) -> str:
    return unicodedata.normalize("NFC", stem)


def existing_form(target: str) -> str:
    """``target``, or its NFD spelling when only that exists on disk.

    Stems are stored NFC. On a normalization-sensitive filesystem (ext4, e.g.
    Docker) a file synced from a Mac can carry the NFD bytes, so the NFC path
    misses it. New files are still written NFC.
    """
    if target.isascii() or os.path.exists(target):
        return target
    head, tail = os.path.split(target)
    alt = os.path.join(head, unicodedata.normalize("NFD", tail))
    return alt if alt != target and os.path.exists(alt) else target


_case_insensitive: dict[str, bool] = {}


def is_case_insensitive(directory: Path) -> bool:
    """Probe (once per directory) whether names differing only in case collide."""
    key = os.path.realpath(directory)
    if key not in _case_insensitive:
        import tempfile

        fd, probe = tempfile.mkstemp(prefix=f"{TEMP_PREFIX}case-probe-", dir=directory)
        os.close(fd)
        try:
            head, tail = os.path.split(probe)
            _case_insensitive[key] = os.path.exists(os.path.join(head, tail.upper()))
        finally:
            os.unlink(probe)
    return _case_insensitive[key]
