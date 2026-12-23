"""Transcript refinement — vocabulary correction and unknown-speaker ID.

Design tenets:
- YAML frontmatter is never sent to the LLM and is never modified.
- Vocabulary edits are validated against a known-term list by edit-distance;
  freeform LLM rewrites are rejected.
- Unknown-speaker suggestions are never auto-applied — they are returned as
  `SpeakerSuggestion` objects for manual review / summary inclusion.
- Network/endpoint failures soft-fail with a warning; callers may catch
  `LLMUnavailableError` to skip without aborting a pipeline.
"""
from __future__ import annotations

import difflib
import re
import warnings
from pathlib import Path
from typing import Optional
from collections.abc import Iterable

from . import progress
from .llm import LLMClient
from .llm.errors import LLMResponseError, LLMUnavailableError
from .models import Edit, SpeakerProfile, SpeakerSuggestion

# ---------------------------------------------------------------------------
# Tunables (surfaced as module-level so tests can patch cleanly)
# ---------------------------------------------------------------------------

VOCABULARY_BATCH_SIZE = 25
UNKNOWN_WINDOW_SIZE = 20
UNKNOWN_WINDOW_OVERLAP = 5
EDIT_DISTANCE_THRESHOLD = 0.7    # ratio passed to difflib.get_close_matches
UNKNOWN_CONFIDENCE_THRESHOLD = 0.75

_FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
_SPEAKER_LINE_RE = re.compile(r"^\*\*(?P<speaker>[^*]+)\*\*")
_UNKNOWN_LABEL_RE = re.compile(r"^\*\*(?P<label>Unknown Speaker \d+)\*\*", re.IGNORECASE)

# A block's `**Speaker**` / `**Speaker** *(ts)*:` header (group 1, kept
# verbatim) and its spoken text (group 2, the only part edits may touch).
_BLOCK_HEADER_RE = re.compile(r"^(\*\*.+?\*\*(?:\s*\*\(.+?\)\*)?:\s*)(.*)$")


# ---------------------------------------------------------------------------
# Frontmatter / body parsing
# ---------------------------------------------------------------------------

def parse_transcript(md: str) -> tuple[dict, str, str]:
    """Split a transcript markdown file into (frontmatter_dict, body, raw_frontmatter_str).

    raw_frontmatter_str is the full `---\n...\n---\n` prefix (including delimiters),
    preserved byte-for-byte so `apply_edits` can round-trip without disturbing YAML.
    If the transcript has no frontmatter, returns ({}, md, "").
    """
    match = _FRONTMATTER_RE.match(md)
    if not match:
        return {}, md, ""

    raw = match.group(0)
    yaml_text = match.group(1)
    body = md[match.end():]

    # Parse yaml defensively — we never trust the output for logic, only for
    # surfacing existing title/speakers as LLM prompt context.
    try:
        import yaml
        data = yaml.safe_load(yaml_text) or {}
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    return data, body, raw


# ---------------------------------------------------------------------------
# Vocabulary correction (Task A)
# ---------------------------------------------------------------------------

_VOCAB_SCHEMA = {
    "type": "object",
    "properties": {
        "changes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "original": {"type": "string"},
                    "corrected": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["original", "corrected"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["changes"],
    "additionalProperties": False,
}

_VOCAB_SYSTEM = (
    "You are a transcription proof-reader. The user will give you a list of "
    "proper-noun spellings that MUST appear exactly as given, followed by "
    "numbered transcript lines that may contain phonetic misspellings of those "
    "names. Return a JSON object with a `changes` array of "
    "{original, corrected, reason} substitutions. Change ONLY phonetic "
    "misspellings of names in the known list. Do not rewrite grammar, style, "
    "or anything else. If nothing needs fixing, return {\"changes\": []}."
)


def _batch(items: list, size: int) -> Iterable[list]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _validate_vocab_edit(edit: Edit, known_terms: list[str]) -> bool:
    """Accept only substitutions whose `corrected` text matches a known term
    by edit-distance ≥ EDIT_DISTANCE_THRESHOLD. Rejects freeform rewrites."""
    if not edit.original or not edit.corrected:
        return False
    if edit.original == edit.corrected:
        return False
    # The corrected token must be close to something in the known list.
    close = difflib.get_close_matches(
        edit.corrected, known_terms, n=1, cutoff=EDIT_DISTANCE_THRESHOLD
    )
    return bool(close)


def fix_vocabulary(body: str, hotwords: list[str], character_names: list[str],
                   client: LLMClient) -> list[Edit]:
    """Run the vocabulary-correction pass over transcript body text.

    Returns validated Edit objects ready to be applied. Invalid edits
    (freeform rewrites, changes to tokens not in the known list) are dropped
    silently with a warning count emitted at the end. A chunk whose reply is
    unusable is reported and skipped; if no chunk got a usable reply, the
    error is raised, so the caller doesn't report a pass that never ran. When
    the provider drops, the edits so far are returned, or the error is raised
    if there was no reply at all.
    """
    known_terms = sorted({t.strip() for t in (hotwords or []) + (character_names or []) if t and t.strip()})
    if not known_terms:
        # Nothing to anchor validation against — refuse to propose any change.
        warnings.warn(
            "fix_vocabulary: no hotwords or character names provided; skipping.",
            stacklevel=2,
        )
        return []

    lines = body.splitlines()
    edits: list[Edit] = []
    rejected = 0

    known_header = "Proper nouns (must be spelled exactly): " + ", ".join(known_terms)
    answered = 0
    unusable: Optional[LLMResponseError] = None
    for number, chunk in enumerate(_batch(lines, VOCABULARY_BATCH_SIZE), start=1):
        numbered = "\n".join(f"{i + 1}. {line}" for i, line in enumerate(chunk))
        user = f"{known_header}\n\nLines:\n{numbered}"
        try:
            data = client.complete_json(_VOCAB_SYSTEM, user, _VOCAB_SCHEMA)
            changes = data.get("changes") if isinstance(data, dict) else None
            if not isinstance(changes, list):
                raise LLMResponseError("the reply had no list of changes")
        except LLMResponseError as exc:
            unusable = exc
            progress.log(f"  Skipped part {number} of the transcript: {exc}")
            continue
        except LLMUnavailableError as exc:
            if not answered:
                raise
            progress.log("  The LLM stopped responding; keeping the corrections found so far")
            warnings.warn(f"fix_vocabulary: LLM call failed ({exc}); returning partial results.",
                          stacklevel=2)
            break
        answered += 1

        for raw in changes:
            if not isinstance(raw, dict):
                continue
            edit = Edit(
                original=str(raw.get("original", "")),
                corrected=str(raw.get("corrected", "")),
                reason=str(raw.get("reason", "")),
            )
            if _validate_vocab_edit(edit, known_terms):
                edits.append(edit)
            else:
                rejected += 1

    if unusable is not None and not answered:
        raise unusable
    if rejected:
        warnings.warn(
            f"fix_vocabulary: rejected {rejected} freeform edit(s) that did not match any known term.",
            stacklevel=2,
        )
    # Deduplicate while preserving order (same original→corrected repeated across batches).
    seen: set[tuple[str, str]] = set()
    unique: list[Edit] = []
    for e in edits:
        key = (e.original, e.corrected)
        if key in seen:
            continue
        seen.add(key)
        unique.append(e)
    return unique


def _word_boundary_pattern(token: str) -> re.Pattern:
    """Compile a whole-word-anchored regex for `token`.

    `\\b` only makes sense next to a "word" character ([\\w]); when `token`
    starts or ends with punctuation (e.g. "Dan," or "O'Brien"), a `\\b` on
    that edge would never engage the way a caller expects, so that side
    falls back to a plain (unanchored) edge instead of `\\b`.
    """
    left = r"\b" if token[:1].isalnum() or token[:1] == "_" else ""
    right = r"\b" if token[-1:].isalnum() or token[-1:] == "_" else ""
    return re.compile(left + re.escape(token) + right)


def apply_edits(body: str, edits: list[Edit]) -> str:
    """Apply whole-word substitutions to transcript body text.

    Only the body (no YAML frontmatter) should be passed. Each edit's
    `original` token is replaced with `corrected` -- but only as a whole
    word (`\\b`-anchored regex, never a raw substring match), and only in
    the spoken-text portion of a transcript block, never inside the
    `**Speaker**` label itself.

    So "Dan" never rewrites "Dandy" or the ``**Dan**:`` header (speaker
    renames go through ``speaker_manager.rename_profile``). Order-preserving;
    duplicate edits don't compound.
    """
    lines = body.splitlines(keepends=True)
    patterns = [
        (_word_boundary_pattern(edit.original), edit.corrected)
        for edit in edits
        if edit.original
    ]
    if not patterns:
        return body

    out_lines = []
    for line in lines:
        stripped = line.rstrip("\r\n")
        line_ending = line[len(stripped):]

        m = _BLOCK_HEADER_RE.match(stripped)
        header, text = (m.group(1), m.group(2)) if m else ("", stripped)

        for pattern, corrected in patterns:
            text = pattern.sub(lambda _m, _c=corrected: _c, text)

        out_lines.append(header + text + line_ending)

    return "".join(out_lines)


# ---------------------------------------------------------------------------
# Unknown-speaker identification (Task D)
# ---------------------------------------------------------------------------

_UNKNOWN_SCHEMA = {
    "type": "object",
    "properties": {
        "suggestions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "line_number": {"type": "integer"},
                    "current_label": {"type": "string"},
                    "suggested_name": {"type": "string"},
                    "confidence": {"type": "number"},
                    "reason": {"type": "string"},
                },
                "required": ["line_number", "current_label", "suggested_name", "confidence"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["suggestions"],
    "additionalProperties": False,
}

_UNKNOWN_SYSTEM = (
    "You are assisting a tabletop RPG transcription tool. Some lines are "
    "labelled 'Unknown Speaker N' because the automatic speaker-matcher could "
    "not identify the voice. Using the enrolled speaker list (names and any "
    "notes / character names) and the surrounding dialogue, suggest which "
    "enrolled person is most likely speaking each Unknown line. "
    "Return JSON {\"suggestions\": [...]} with one entry per Unknown line you "
    "can resolve. Use `confidence` between 0.0 and 1.0. Do NOT suggest names "
    "that are not in the enrolled list. Skip any Unknown line you cannot "
    "confidently attribute (confidence < 0.5)."
)


def _describe_profiles(profiles: dict[str, SpeakerProfile]) -> str:
    if not profiles:
        return "(none enrolled)"
    parts = []
    for p in profiles.values():
        suffix = f" — {p.notes}" if p.notes else ""
        role = f" [{p.role}]" if p.role else ""
        parts.append(f"- {p.display_name}{role}{suffix}")
    return "\n".join(parts)


def identify_unknown_speakers(body: str, profiles: dict[str, SpeakerProfile],
                              client: LLMClient) -> list[SpeakerSuggestion]:
    """Run the unknown-speaker identification pass.

    Emits `SpeakerSuggestion` objects with `confidence >= UNKNOWN_CONFIDENCE_THRESHOLD`.
    Callers never auto-apply these; they surface them for manual review.
    """
    if not profiles:
        return []

    lines = body.splitlines()
    unknown_line_indices = [i for i, line in enumerate(lines) if _UNKNOWN_LABEL_RE.match(line)]
    if not unknown_line_indices:
        return []

    profile_desc = _describe_profiles(profiles)
    valid_names = {p.display_name for p in profiles.values()}

    suggestions: list[SpeakerSuggestion] = []
    seen_keys: set[tuple[int, str]] = set()
    answered = 0

    step = max(1, UNKNOWN_WINDOW_SIZE - UNKNOWN_WINDOW_OVERLAP)
    for start in range(0, len(lines), step):
        end = min(start + UNKNOWN_WINDOW_SIZE, len(lines))
        window = lines[start:end]
        window_has_unknown = any(_UNKNOWN_LABEL_RE.match(line) for line in window)
        if not window_has_unknown:
            if end >= len(lines):
                break
            continue

        numbered = "\n".join(f"{start + i + 1}. {line}" for i, line in enumerate(window))
        user = (
            f"Enrolled speakers:\n{profile_desc}\n\n"
            f"Transcript window (line numbers match the full transcript):\n{numbered}"
        )
        try:
            data = client.complete_json(_UNKNOWN_SYSTEM, user, _UNKNOWN_SCHEMA)
        except (LLMUnavailableError, LLMResponseError) as exc:
            if isinstance(exc, LLMUnavailableError) and not answered:
                raise
            warnings.warn(
                f"identify_unknown_speakers: LLM call failed ({exc}); returning partial results.",
                stacklevel=2,
            )
            break
        answered += 1

        raw = data.get("suggestions") if isinstance(data, dict) else None
        if not isinstance(raw, list):
            continue
        for item in raw:
            if not isinstance(item, dict):
                continue
            try:
                line_no = int(item.get("line_number", 0))
                confidence = float(item.get("confidence", 0.0))
            except (TypeError, ValueError):
                continue
            suggested = str(item.get("suggested_name", "")).strip()
            current = str(item.get("current_label", "")).strip()
            if not suggested or not current:
                continue
            if suggested not in valid_names:
                # LLM hallucinated a name not in the enrolled list; drop silently.
                continue
            if confidence < UNKNOWN_CONFIDENCE_THRESHOLD:
                continue
            idx = line_no - 1
            key = (idx, current)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            suggestions.append(SpeakerSuggestion(
                line_idx=idx,
                current_label=current,
                suggested_name=suggested,
                confidence=confidence,
                reason=str(item.get("reason", "")),
            ))

        if end >= len(lines):
            break

    suggestions.sort(key=lambda s: s.line_idx)
    return suggestions


# ---------------------------------------------------------------------------
# Diff rendering (used by --dry-run)
# ---------------------------------------------------------------------------

def render_diff(original: str, modified: str, *, colour: bool = True,
                context_lines: int = 1) -> str:
    """Return a unified diff between two transcript strings, optionally colourised
    for terminal output. Used by `wisper refine --dry-run`.
    """
    diff = difflib.unified_diff(
        original.splitlines(keepends=False),
        modified.splitlines(keepends=False),
        fromfile="original",
        tofile="refined",
        n=context_lines,
        lineterm="",
    )
    if not colour:
        return "\n".join(diff)

    RED = "\x1b[31m"
    GREEN = "\x1b[32m"
    CYAN = "\x1b[36m"
    RESET = "\x1b[0m"
    out = []
    for line in diff:
        if line.startswith(("---", "+++")):
            out.append(f"{CYAN}{line}{RESET}")
        elif line.startswith("@@"):
            out.append(f"{CYAN}{line}{RESET}")
        elif line.startswith("+"):
            out.append(f"{GREEN}{line}{RESET}")
        elif line.startswith("-"):
            out.append(f"{RED}{line}{RESET}")
        else:
            out.append(line)
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Top-level orchestrator used by the CLI
# ---------------------------------------------------------------------------

def refine_transcript(md: str, *, client: LLMClient,
                      hotwords: Optional[list[str]] = None,
                      character_names: Optional[list[str]] = None,
                      profiles: Optional[dict[str, SpeakerProfile]] = None,
                      tasks: Optional[list[str]] = None
                      ) -> tuple[str, list[Edit], list[SpeakerSuggestion]]:
    """Run selected refine tasks.

    Returns (refined_markdown, applied_edits, unresolved_suggestions).
    YAML frontmatter in the input is preserved verbatim.
    `tasks` is a list of {"vocabulary", "unknown"}; default: ["vocabulary"].
    """
    tasks = tasks or ["vocabulary"]
    _, body, raw_fm = parse_transcript(md)

    applied: list[Edit] = []
    new_body = body
    if "vocabulary" in tasks:
        edits = fix_vocabulary(new_body, hotwords or [], character_names or [], client)
        new_body = apply_edits(new_body, edits)
        applied = edits

    suggestions: list[SpeakerSuggestion] = []
    if "unknown" in tasks:
        suggestions = identify_unknown_speakers(new_body, profiles or {}, client)

    return raw_fm + new_body, applied, suggestions


def apply_edits_to_file(transcript_path: Path, edits: list[Edit]) -> tuple[str, Optional[Path]]:
    """Apply a refine's edits to the transcript as it is now.

    The LLM pass takes minutes, so speaker names and corrections saved
    meanwhile are kept: the substitutions go onto the current text, and the
    ``.md.bak`` holds that text. Returns the transcript's text and the backup's
    path (None when nothing changed and nothing was written).
    """
    from . import file_registry
    from .atomic_files import atomic_write_text
    from .transcript_locations import owner_for_path
    from .transcript_store import backup_target, save_transcript

    current = transcript_path.read_text(encoding="utf-8")
    _, body, raw_fm = parse_transcript(current)
    refined = raw_fm + apply_edits(body, edits)
    if refined == current:
        return current, None
    backup = backup_target(transcript_path)
    atomic_write_text(backup, current)
    file_registry.add_if_owned(backup, kind="backup", owner=owner_for_path(transcript_path))
    save_transcript(transcript_path, refined)
    return refined, backup
