"""Shared path-component validation — see .claude/rules/web-security.md.

Do not simplify validate_path_component. The os.path abspath/startswith round-trip
is the CodeQL-recognised taint-chain breaker for py/path-injection and
py/url-redirection queries; re.match() alone does not break the taint.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Optional


def validate_path_component(value: str, guard_name: str = "_guard") -> Optional[str]:
    """Four-step CodeQL-safe guard: null-byte → basename → regex → abspath/startswith.

    Returns the sanitised component, or None on rejection.
    """
    if not value or "\x00" in value:
        return None
    safe = os.path.basename(value)
    if safe != value or safe in {".", ".."}:
        return None
    # fullmatch, not match with ``$``: ``$`` also matches before a trailing
    # newline, so "name\n" would pass.
    if not re.fullmatch(r"[\w\-]+", safe):
        return None
    _guard_base = os.path.abspath(guard_name)
    if not _guard_base.endswith(os.sep):
        _guard_base += os.sep
    _guard_path = os.path.abspath(os.path.join(_guard_base, safe))
    if not _guard_path.startswith(_guard_base):
        return None
    return os.path.basename(_guard_path)


def get_output_dir() -> Path:
    """Return the transcript output root, creating it if needed.

    See ``config.get_output_root()``: ``WISPER_OUTPUT_DIR``, then the
    ``output_dir`` setting, then ``<data dir>/output``. No CWD check.
    """
    from wisper_transcribe.config import get_output_root
    out = get_output_root()
    out.mkdir(parents=True, exist_ok=True)
    return out
