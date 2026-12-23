"""Where a campaign journal's files are, and how one is parsed."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

import yaml

from .config import get_data_dir

PENDING_SUFFIX = ".wisper-pending"
ADOPTED_SUFFIX = ".v11-adopted"


def legacy_journal_path(slug: str, data_dir: Optional[Path] = None) -> Path:
    """Where an older install kept the journal, in the data dir."""
    return get_campaigns_dir(data_dir) / slug / "journal.md"


def parse_journal(text: str) -> tuple[dict, str]:
    """Split YAML frontmatter from the journal body. Returns (metadata, body)."""
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            try:
                meta = yaml.safe_load(parts[1]) or {}
                if isinstance(meta, dict):
                    return meta, parts[2].strip()
            except Exception:
                pass
    return {}, text.strip()


def _pending_path(jpath: Path) -> Path:
    return jpath.with_name(jpath.name + PENDING_SUFFIX)


def get_campaigns_dir(data_dir: Optional[Path] = None) -> Path:
    """Parent of the per-campaign ``<slug>/`` folders (journals)."""
    base = Path(data_dir) if data_dir else get_data_dir()
    return base / "campaigns"
