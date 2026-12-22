"""``wisper transcripts`` and ``wisper fix``."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

import click

from ._root import main


# ---------------------------------------------------------------------------
# wisper transcripts
# ---------------------------------------------------------------------------


@main.group()
def transcripts():
    """Manage transcripts — list, move between campaigns, or rename."""


@transcripts.command("list")
@click.option("--campaign", default=None, help="Show only transcripts for this campaign slug")
def transcripts_list(campaign: Optional[str]):
    """List transcripts, grouped by campaign."""
    from wisper_transcribe.campaign_manager import load_campaigns, _validate_campaign_slug
    from wisper_transcribe.config import get_output_root

    if campaign:
        safe = _validate_campaign_slug(campaign)
        if safe is None:
            raise click.ClickException("Invalid campaign slug")

    # get_output_root(), not get_output_dir(): listing must not create the
    # output root. An unmerged build's guard (db._check_output_env) refuses
    # first, and a refused run must leave the disk untouched.
    out_dir = get_output_root()
    from .. import campaign_rename
    from ..transcript_store import list_transcripts
    from ..transcript_reconcile import reconcile
    campaign_rename.finish_pending_renames()  # before scanning the folders
    reconcile(out_dir)  # register new files, flag ones deleted outside wisper

    # Present sessions from the database, newest first (same order as the page).
    present_locs = list_transcripts(output_dir=out_dir)
    all_stems = list(dict.fromkeys(loc.stem for loc in present_locs))
    present = set(all_stems)

    campaigns = load_campaigns()

    # Build stem → campaign slug mapping
    stem_to_campaign: dict[str, str] = {}
    for slug, c in campaigns.items():
        for stem in c.transcripts:
            stem_to_campaign[stem] = slug

    def _label(stem: str) -> str:
        return stem if stem in present else f"{stem}  (missing — file not found)"

    def _attention_note() -> None:
        from ..transcript_attention import needs_attention
        total = needs_attention(out_dir).total
        if total:
            noun = "item needs" if total == 1 else "items need"
            click.echo(f"\n{total} {noun} attention; see the Transcripts page or `wisper storage trim`")

    if campaign:
        # Campaign order, including entries whose file is missing.
        stems = campaigns[campaign].transcripts if campaign in campaigns else []
        if not stems:
            click.echo(f"No transcripts found for campaign {campaign!r}.")
        for stem in stems:
            click.echo(_label(stem))
        _attention_note()
        return

    # Grouped output, each campaign in its fold order
    printed_any = False
    for slug, c in campaigns.items():
        if not c.transcripts:
            continue
        click.echo(f"\n📁 {c.display_name} [{slug}]")
        for stem in c.transcripts:
            click.echo(f"   {_label(stem)}")
        printed_any = True

    uncampaigned = [s for s in all_stems if s not in stem_to_campaign]
    if uncampaigned:
        if printed_any:
            click.echo("\n(no campaign)")
        for stem in uncampaigned:
            click.echo(f"   {stem}")
    elif not printed_any:
        click.echo("No transcripts found.")
    _attention_note()


def _find_transcript(name: str, from_slug: Optional[str], *, exclude_slug: Optional[str] = None,
                     data_dir=None):
    """One :class:`Located` named ``name``, narrowed by ``from_slug``.

    A name in several campaigns is refused unless ``--from`` (the source
    campaign) picks one; for a move, the target campaign is dropped from the
    candidates first, so a name already in the target identifies the session
    coming in. The error names the campaigns.
    """
    from .. import db
    from wisper_transcribe.campaign_manager import _validate_campaign_slug
    from ..transcript_locations import find_by_stem

    def campaign_id(slug: str) -> int:
        safe = _validate_campaign_slug(slug)
        if safe is None:
            raise click.ClickException("Invalid campaign slug")
        with db.connection(data_dir) as conn:
            row = conn.execute("SELECT id FROM campaigns WHERE slug = ?", (safe,)).fetchone()
        if row is None:
            raise click.ClickException(f"Campaign {safe!r} not found.")
        return row[0]

    if from_slug:
        found = find_by_stem(name, campaign_id=campaign_id(from_slug), data_dir=data_dir)
    else:
        found = find_by_stem(name, data_dir=data_dir)

    if not found:
        raise click.ClickException(
            f"No transcript named {name!r}. Run `wisper transcripts list`; a file just added "
            "is picked up by the next scan."
        )
    if len(found) > 1 and exclude_slug:
        excluded = campaign_id(exclude_slug)
        remaining = [loc for loc in found if loc.campaign_id != excluded]
        if remaining:
            found = remaining
    if len(found) > 1:
        with db.connection(data_dir) as conn:
            slugs = [conn.execute("SELECT slug FROM campaigns WHERE id = ?",
                                  (loc.campaign_id,)).fetchone() for loc in found]
        places = sorted(r[0] if r else "no campaign" for r in slugs)
        raise click.ClickException(
            f"{name!r} is in several campaigns ({', '.join(places)}); pass --from <slug>."
        )
    return found[0]


def _clash_flag(keep_both: bool, overwrite: bool) -> str:
    if keep_both and overwrite:
        raise click.ClickException("Pass only one of --keep-both or --overwrite.")
    return "keep_both" if keep_both else "overwrite" if overwrite else "ask"


def _report_move(outcome, stem: str, target_slug: Optional[str]) -> None:
    """Print a :class:`MoveOutcome` and exit 1 for the statuses that failed."""
    where = f"campaign {target_slug!r}" if target_slug else "the transcripts folder"
    if outcome.status == "moved":
        click.echo(f"Moved {stem!r} to {where}.")
    elif outcome.status == "unchanged":
        click.echo(f"{stem!r} is already there.")
    elif outcome.status == "partial":
        names = ", ".join(p.name for p in outcome.kept)
        click.echo(f"Moved {stem!r} to {where}; kept in place: {names}.")
    elif outcome.status == "invalid":
        raise click.ClickException(f"{stem!r} is not a valid session name.")
    elif outcome.status == "busy":
        ids = ", ".join(outcome.busy)
        raise click.ClickException(
            f"A job is running for this session ({ids}). If no wisper server is running, these "
            "are left over from a crash: start the server once to clear them."
        )
    elif outcome.status == "folder_taken":
        raise click.ClickException(
            f"The campaign's folder isn't available ({outcome.detail or 'folder taken'})."
        )
    elif outcome.status == "unavailable":
        raise click.ClickException("The transcripts folder isn't available.")
    elif outcome.status == "clash":
        when = f" (last modified {outcome.clash_modified})" if outcome.clash_modified else ""
        raise click.ClickException(
            f"A file with that name is already there{when}. Use --keep-both or --overwrite."
        )
    elif outcome.status == "reserved":
        raise click.ClickException("That name is the campaign journal's.")
    elif outcome.status == "locked" and outcome.detail == "source_missing":
        raise click.ClickException(f"The file of {stem!r} is missing; nothing was moved or replaced.")
    elif outcome.status == "locked":
        raise click.ClickException("A file is open in another program; nothing was moved.")
    else:
        raise click.ClickException(f"Could not complete the move ({outcome.status}).")


@transcripts.command("move")
@click.argument("stem")
@click.option("--campaign", default=None, help="Campaign slug to move the session into")
@click.option("--no-campaign", "unlink", is_flag=True, default=False,
              help="Move the session to the transcripts folder root")
@click.option("--from", "from_slug", default=None,
              help="Disambiguate a name that is in several campaigns")
@click.option("--keep-both", is_flag=True, default=False,
              help="On a name clash, save the moved session as '<name> (2)'")
@click.option("--overwrite", is_flag=True, default=False,
              help="On a name clash, replace the existing session")
def transcripts_move(stem: str, campaign: Optional[str], unlink: bool, from_slug: Optional[str],
                      keep_both: bool, overwrite: bool):
    """Move a transcript to a campaign, or out of all of them, moving its files."""
    from wisper_transcribe.campaign_manager import _validate_campaign_slug
    from ..transcript_moves import move_transcript

    if unlink and campaign:
        raise click.ClickException("Pass only one of --campaign or --no-campaign.")
    if not unlink and not campaign:
        raise click.ClickException("Provide --campaign <slug> or --no-campaign")
    clash = _clash_flag(keep_both, overwrite)

    target = None
    if campaign:
        target = _validate_campaign_slug(campaign)
        if target is None:
            raise click.ClickException("Invalid campaign slug")
    loc = _find_transcript(stem, from_slug, exclude_slug=target)
    outcome = move_transcript(loc.id, target, clash=clash)
    _report_move(outcome, loc.stem, target)


@transcripts.command("rename")
@click.argument("name")
@click.argument("new_name")
@click.option("--campaign", default=None, help="Disambiguate a name that is in several campaigns")
@click.option("--keep-both", is_flag=True, default=False,
              help="On a name clash, use the next free '<new_name> (2)'")
@click.option("--overwrite", is_flag=True, default=False,
              help="On a name clash, replace the existing session")
def transcripts_rename(name: str, new_name: str, campaign: Optional[str],
                       keep_both: bool, overwrite: bool):
    """Rename a transcript and its companion files."""
    from ..transcript_moves import rename_transcript

    clash = _clash_flag(keep_both, overwrite)
    loc = _find_transcript(name, campaign)
    outcome = rename_transcript(loc.id, new_name, clash=clash)
    if outcome.status == "moved":
        click.echo(f"Renamed {loc.stem!r} to {outcome.new_stem!r}.")
        return
    if outcome.status == "unchanged":
        click.echo(f"{loc.stem!r} is already named that.")
        return
    if outcome.status == "partial":
        names = ", ".join(p.name for p in outcome.kept)
        click.echo(f"Renamed {loc.stem!r} to {outcome.new_stem!r}; kept in place: {names}.")
        return
    _report_move(outcome, new_name, campaign)


# ---------------------------------------------------------------------------
# wisper fix
# ---------------------------------------------------------------------------

@main.command()
@click.argument("transcript", type=click.Path(exists=True, path_type=Path))
@click.option("--speaker", required=True, help="Current speaker name to replace")
@click.option("--name", "new_name", required=True, help="Correct name")
@click.option("--re-enroll", is_flag=True, default=False, help="Print the command that re-enrolls the voice from the original audio")
def fix(transcript: Path, speaker: str, new_name: str, re_enroll: bool):
    """Fix a speaker name in an existing transcript."""
    from ..web.enroll_shared import rename_speaker

    rename_speaker(transcript, speaker, new_name)
    click.echo(f"Updated {transcript.name}: {speaker!r} → {new_name!r}")

    if re_enroll:
        click.echo("To re-enroll the voice, run: "
                   "wisper enroll <name> --audio <original_file> --update")
