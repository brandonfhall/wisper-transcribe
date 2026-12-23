"""Names of upload files in the system temp dir, which every server shares.

Each name carries a tag for the data dir, so one server's startup sweep never
deletes uploads that another server, on other data, still has queued.
"""
from __future__ import annotations

import hashlib
import os


def temp_prefix(kind: str) -> str:
    """Prefix for this data dir's temp files of ``kind``: ``upload``, ``enroll``,
    or ``enrollsrc``."""
    from wisper_transcribe.config import get_data_dir

    data_dir = os.path.realpath(str(get_data_dir()))
    tag = hashlib.sha256(data_dir.encode("utf-8", "surrogateescape")).hexdigest()[:8]
    return f"wisper_{kind}_{tag}_"
