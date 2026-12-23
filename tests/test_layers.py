"""Storage modules import only from the layers below them."""
from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).parent.parent / "src" / "wisper_transcribe"

# Lowest first. A module may import, at any depth, only modules listed above
# it. New storage modules go in this list.
LAYERS = (
    "atomic_files",
    "frontmatter",
    "journal_files",
    "db",
    "campaign_paths",
    "file_registry",
    "transcript_locations",
    "job_history",
    "search_index",
    "recording_manager",
    "campaign_folders",
    "transcript_store",
    "transcript_sidecar",
    "transcript_moves",
    "transcript_reconcile",
    "vocabulary",
    "campaign_manager",
    "journal",
    "campaign_roots",
    "transcript_attention",
    "campaign_rename",
)


def _imports(module: str) -> set[str]:
    found = set()
    for node in ast.walk(ast.parse((SRC / f"{module}.py").read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.level == 1:
            found |= {node.module} if node.module else {a.name for a in node.names}
    return found


def test_storage_modules_import_only_lower_layers():
    rank = {name: i for i, name in enumerate(LAYERS)}
    upward = [f"{module} -> {dep}" for module in LAYERS for dep in sorted(_imports(module))
              if rank.get(dep, -1) >= rank[module]]
    assert upward == []
