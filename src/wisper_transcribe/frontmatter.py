"""Reading the YAML front matter at the top of a Markdown file."""
from __future__ import annotations

import yaml

# libyaml parses several times faster; PyYAML can be built without it.
_Loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def split(text: str) -> tuple[dict, str]:
    """``(metadata, body)``. Without front matter, or when it isn't a YAML
    mapping (a note can hold plain text there), ``({}, text)`` unchanged."""
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            try:
                meta = yaml.load(parts[1], Loader=_Loader) or {}
            except Exception:
                return {}, text
            if isinstance(meta, dict):
                return meta, parts[2].strip()
    return {}, text
