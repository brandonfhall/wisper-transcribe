"""``wisper refine`` and ``wisper summarize``."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

import click

from .. import file_registry
from .. import transcript_locations
from ..atomic_files import atomic_write_text
from ..transcript_store import save_summary, save_transcript
from . import _llm
from ._root import main


def _parse_tasks(raw: str, allowed: tuple[str, ...]) -> list[str]:
    tasks = [t.strip().lower() for t in raw.split(",") if t.strip()]
    bad = [t for t in tasks if t not in allowed]
    if bad:
        raise click.ClickException(
            f"Unknown task(s): {', '.join(bad)}. Allowed: {', '.join(allowed)}"
        )
    return tasks


@main.command()
@click.argument("transcript", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--tasks", "tasks_raw", default="vocabulary", show_default=True,
              help="Comma-separated subset of: vocabulary, unknown")
@click.option("--provider", default=None, type=_llm._LLM_PROVIDER_CHOICE,
              help="LLM provider (default: llm_provider from config)")
@click.option("--model", default=None, help="Model override (default: llm_model from config)")
@click.option("--endpoint", default=None, help="Ollama endpoint override")
@click.option("--dry-run/--apply", "dry_run", default=True, show_default=True,
              help="--dry-run prints a colored diff without writing; --apply writes .md.bak and overwrites the transcript")
@click.option("--no-color", is_flag=True, default=False, help="Disable ANSI colors in diff output")
def refine(transcript: Path, tasks_raw: str, provider: Optional[str],
           model: Optional[str], endpoint: Optional[str], dry_run: bool,
           no_color: bool):
    """Refine a transcript with an LLM pass.

    Two surgical passes are available:
    - vocabulary: fixes phonetic misspellings of proper nouns using the
      configured hotwords and enrolled character names as ground truth.
      Edits are validated by edit-distance; freeform rewrites are rejected.
    - unknown: surfaces suggestions to resolve "Unknown Speaker N" labels.
      NEVER auto-applied regardless of confidence; suggestions are printed
      alongside the diff for manual review via `wisper fix`.

    YAML frontmatter is never sent to the LLM and is never modified.
    Dry-run is on by default; pass --apply to write changes (a .md.bak is
    created first).
    """
    from ..config import load_config
    from ..refine import refine_transcript
    from ..llm.errors import LLMUnavailableError, LLMResponseError
    from ..speaker_manager import load_profiles

    tasks = _parse_tasks(tasks_raw, ("vocabulary", "unknown"))

    cfg = load_config()
    profiles = load_profiles()
    # The transcript's campaign vocabulary plus the global list; character
    # names from profile notes (vocabulary.refine_terms).
    from ..vocabulary import refine_terms
    hotwords, character_names = refine_terms(transcript, profiles, cfg)

    client = _llm._get_llm_client(provider, model, endpoint)
    original = transcript.read_text(encoding="utf-8")

    try:
        refined_md, applied_edits, suggestions = refine_transcript(
            original,
            client=client,
            hotwords=hotwords,
            character_names=character_names,
            profiles=profiles,
            tasks=tasks,
        )
    except (LLMUnavailableError, LLMResponseError) as exc:
        raise click.ClickException(str(exc))

    # Summary counts
    click.echo(f"Provider: {client.provider} / model: {client.model}")
    click.echo(f"Vocabulary edits: {len(applied_edits)}")
    click.echo(f"Unknown-speaker suggestions: {len(suggestions)} "
               f"(never auto-applied)")

    if suggestions:
        click.echo("\nUnresolved speakers:")
        for s in suggestions:
            reason = f" — {s.reason}" if s.reason else ""
            click.echo(f"  line {s.line_idx + 1}: {s.current_label} → "
                       f"{s.suggested_name} ({s.confidence:.0%}){reason}")

    if not applied_edits:
        click.echo("\nNo vocabulary changes to apply.")
        return

    from ..refine import render_diff
    diff = render_diff(original, refined_md, colour=not no_color)
    if diff.strip():
        click.echo("\n" + diff)

    if dry_run:
        click.echo("\n(dry-run) — pass --apply to write changes. "
                   f"A backup {transcript.name}.bak will be created first.")
        return

    from ..transcript_store import backup_target
    backup = backup_target(transcript)
    atomic_write_text(backup, original)
    file_registry.add_if_owned(
        backup, kind="backup", owner=transcript_locations.owner_for_path(transcript))
    save_transcript(transcript, refined_md)
    click.echo(f"\nWrote {transcript}. Backup at {backup}.")


@main.command()
@click.argument("transcript", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--provider", default=None, type=_llm._LLM_PROVIDER_CHOICE,
              help="LLM provider (default: llm_provider from config)")
@click.option("--model", default=None, help="Model override (default: llm_model from config)")
@click.option("--endpoint", default=None, help="Ollama endpoint override")
@click.option("--output", "output_path", type=click.Path(dir_okay=False, path_type=Path),
              default=None,
              help="Output path (default: <transcript>.summary.md alongside input)")
@click.option("--sections", "sections_raw",
              default="summary,loot,npcs,followups", show_default=True,
              help="Comma-separated subset of: summary, loot, npcs, followups")
@click.option("--overwrite", is_flag=True, default=False,
              help="Overwrite existing summary file")
@click.option("--refine", "do_refine", is_flag=True, default=False,
              help="Run vocabulary refine on the transcript first (writes .md.bak, updates transcript)")
@click.option("--refine-tasks", "refine_tasks_raw", default="vocabulary", show_default=True,
              help="Which refine tasks to run when --refine is set. Subset of: vocabulary, unknown")
def summarize(transcript: Path, provider: Optional[str], model: Optional[str],
              endpoint: Optional[str], output_path: Optional[Path],
              sections_raw: str, overwrite: bool, do_refine: bool,
              refine_tasks_raw: str):
    """Generate a campaign-notes summary file from a transcript.

    Produces an Obsidian-friendly `<stem>.summary.md` with sections for the
    session recap, loot/inventory changes, notable NPCs, and plot follow-ups.
    Character names matching enrolled speakers or their `notes` are wrapped
    in `[[wiki-links]]`; unknown names are rendered plain.

    Pass `--refine` to run vocabulary refine on the transcript first (same
    behaviour as `wisper refine --apply`). Any unknown-speaker suggestions
    from `--refine-tasks unknown` are written to an `## Unresolved Speakers`
    section of the summary file — they are never auto-applied.
    """
    from ..config import load_config
    from ..refine import refine_transcript
    from ..summarize import default_summary_path, render_markdown, summarize_transcript
    from ..llm.errors import LLMUnavailableError, LLMResponseError
    from ..speaker_manager import load_profiles

    sections = _parse_tasks(sections_raw, ("summary", "loot", "npcs", "followups"))

    out_path = output_path or default_summary_path(transcript)
    if out_path.exists() and not overwrite:
        raise click.ClickException(
            f"Summary file exists: {out_path}. Pass --overwrite to replace it."
        )

    client = _llm._get_llm_client(provider, model, endpoint)
    click.echo(
        f"Summarizing with {client.provider} / {client.model} ...", err=True
    )
    profiles = load_profiles()
    original = transcript.read_text(encoding="utf-8")

    # Optional refine-then-summarize flow.
    current_md = original
    unresolved: list = []
    refined_flag = False
    if do_refine:
        refine_tasks = _parse_tasks(refine_tasks_raw, ("vocabulary", "unknown"))
        click.echo("Running refine step first...", err=True)
        cfg = load_config()
        from ..vocabulary import refine_terms
        hotwords, character_names = refine_terms(transcript, profiles, cfg)
        try:
            refined_md, applied_edits, unresolved = refine_transcript(
                current_md,
                client=client,
                hotwords=hotwords,
                character_names=character_names,
                profiles=profiles,
                tasks=refine_tasks,
            )
        except (LLMUnavailableError, LLMResponseError) as exc:
            # Fall through to summarize-only with a warning; never abort the
            # combined flow just because refine failed.
            click.echo(f"WARN: refine step failed ({exc}); summarizing original.", err=True)
            refined_md, applied_edits = current_md, []

        if applied_edits and refined_md != current_md:
            from ..transcript_store import backup_target
            backup = backup_target(transcript)
            atomic_write_text(backup, current_md)
            file_registry.add_if_owned(
                backup, kind="backup", owner=transcript_locations.owner_for_path(transcript))
            save_transcript(transcript, refined_md)
            click.echo(f"Refine applied {len(applied_edits)} edit(s). "
                       f"Backup: {backup}")
            current_md = refined_md
            refined_flag = True
        elif applied_edits:
            # Edits returned but after apply they produced identical text —
            # treat as no-op but still mark refined=True for provenance.
            refined_flag = True

    try:
        note = summarize_transcript(
            current_md, profiles, client,
            sections=sections,
            source_transcript=transcript.name,
            unresolved_speakers=unresolved,
            refined=refined_flag,
        )
    except (LLMUnavailableError, LLMResponseError) as exc:
        raise click.ClickException(str(exc))

    body = render_markdown(note, profiles=profiles, sections=sections)
    save_summary(out_path, body)
    click.echo(f"Wrote {out_path}")
    click.echo(
        f"  sections: {', '.join(sections)} | "
        f"loot: {len(note.loot)} | npcs: {len(note.npcs)} | "
        f"follow-ups: {len(note.followups)} | "
        f"unresolved speakers: {len(note.unresolved_speakers)}"
    )
