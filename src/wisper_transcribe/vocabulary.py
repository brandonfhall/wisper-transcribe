"""Vocabulary for transcription: the words Whisper should spell a set way.

Three sources feed a transcription's hotwords, merged by ``hotwords_for()``:

- the global ``hotwords`` config list (Config page, ``wisper config set``);
- the campaign's vocabulary (``campaigns.vocabulary``, the campaign page's
  Vocabulary box), one term per line;
- the campaign members' character names (``campaign_members.character``).

A job's own terms (an upload's vocabulary file, ``--vocab-file``) are added
on top. Terms are de-duplicated case-insensitively, keeping the first
spelling, so a campaign's "Ryll" and a global "ryll" don't both reach the
prompt. Whisper reads only the first couple of hundred tokens of the prompt,
so earlier sources win when the list is long: job terms, then the campaign's,
then characters, then global.

Refine (the LLM pass) uses the same list, plus character names from profile
notes (``character_names_from_profiles``).
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Optional
from collections.abc import Iterable

from . import db

# Longest stored vocabulary text; matches the column's CHECK.
MAX_VOCABULARY_CHARS = 20000

_SPLIT = re.compile(r"[\n,]")


def parse_terms(text: Optional[str]) -> list[str]:
    """Terms from free text: split on newlines and commas, trimmed, blank and
    ``#`` comment lines dropped, duplicates (case-insensitive) removed."""
    return dedupe(t for t in _SPLIT.split(text or "") if not t.strip().startswith("#"))


def dedupe(terms: Iterable[str]) -> list[str]:
    """Trimmed, non-empty terms in order, first spelling of each kept."""
    seen: set[str] = set()
    out: list[str] = []
    for t in terms:
        t = (t or "").strip()
        if t and t.casefold() not in seen:
            seen.add(t.casefold())
            out.append(t)
    return out


def campaign_terms(slug: Optional[str], data_dir: Optional[Path] = None) -> list[str]:
    """The campaign's vocabulary, then its members' character names.

    Empty for no campaign or an unknown slug.
    """
    if not slug:
        return []
    with db.connection(data_dir) as conn:
        row = conn.execute("SELECT id, vocabulary FROM campaigns WHERE slug = ?", (slug,)).fetchone()
        if row is None:
            return []
        characters = [r[0] for r in conn.execute(
            "SELECT character FROM campaign_members WHERE campaign_id = ? ORDER BY rowid",
            (row["id"],),
        )]
    return dedupe(parse_terms(row["vocabulary"]) + characters)


def hotwords_for(
    campaign_slug: Optional[str],
    extra: Optional[Iterable[str]] = None,
    config: Optional[dict] = None,
    data_dir: Optional[Path] = None,
) -> list[str]:
    """Every term a transcription for ``campaign_slug`` should use.

    ``extra`` (a job's own terms) first, then the campaign's terms, then the
    global ``hotwords`` from ``config`` (loaded when not given).
    """
    if config is None:
        from .config import load_config
        config = load_config()
    global_terms = config.get("hotwords") or []
    if isinstance(global_terms, str):
        global_terms = parse_terms(global_terms)
    return dedupe(list(extra or []) + campaign_terms(campaign_slug, data_dir) + list(global_terms))


def character_names_from_profiles(profiles: dict) -> list[str]:
    """Character names from profile notes (comma- or semicolon-separated),
    skipping ``voice_of:`` entries. Refine's ground truth alongside hotwords."""
    names: list[str] = []
    for p in profiles.values():
        if p.notes:
            for token in p.notes.replace(";", ",").split(","):
                t = token.strip()
                if t and not t.lower().startswith("voice_of:"):
                    names.append(t)
    return names


def campaign_for_transcript_path(path: Path) -> Optional[str]:
    """The slug of the campaign a transcript file is in, or None."""
    from .transcript_locations import get_campaign_for_transcript
    from .transcript_locations import locate_path

    try:
        loc = locate_path(Path(path))
        return get_campaign_for_transcript(loc.id) if loc is not None else None
    except Exception:
        return None


def refine_terms(transcript_path: Path, profiles: dict,
                 config: Optional[dict] = None) -> tuple[list[str], list[str]]:
    """``(hotwords, character_names)`` for refining one transcript: the
    merged list for its campaign, and character names from profile notes."""
    slug = campaign_for_transcript_path(transcript_path)
    return hotwords_for(slug, config=config), character_names_from_profiles(profiles)
