"""``wisper campaigns``."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

import click

from .. import config as _config
from . import _llm
from ._root import main


# One table for campaign name/delete refusals, shared with the web's ?error= codes.
_CAMPAIGN_CODE_MESSAGES = {
    "invalid": "Enter a campaign name.",
    "slug_taken": "A campaign with that name already exists.",
    "taken": "A campaign with that name already exists.",
    "folder_exists": "A folder with that name already exists in your transcripts folder.",
    "folder_taken": "A folder with that name already exists in your transcripts folder.",
    "busy": "A job is running for this campaign; try again when it finishes.",
    "pending": "The last rename of this campaign's folder hasn't finished; "
               "Retry it under Needs attention first.",
    "folder_missing": "The campaign's folder is missing from your transcripts folder; "
                      "see Needs attention.",
    "reserved": "A session in this campaign is named like the renamed journal; "
                "rename that session first.",
    "legacy_journal": "This campaign's old journal is waiting to be moved; see Needs attention.",
    "unavailable": "This campaign's folder is on a drive or synced folder that isn't "
                   "available right now; reconnect it and try again.",
    "delete_incomplete": "A new session appeared in the campaign while it was being deleted; "
                         "nothing else was removed.",
}


@main.group()
def campaigns():
    """Manage campaigns (per-show speaker rosters)."""


@campaigns.command("list")
def campaigns_list():
    """List all campaigns."""
    from ..campaign_manager import load_campaigns

    data = load_campaigns()
    if not data:
        click.echo("No campaigns. Run: wisper campaigns create \"My Campaign\"")
        return

    click.echo(f"{'Slug':<25} {'Name':<30} {'Members':<8} {'Created'}")
    click.echo("-" * 72)
    for slug, c in sorted(data.items()):
        click.echo(f"{slug:<25} {c.display_name:<30} {len(c.members):<8} {c.created}")


@campaigns.command("create")
@click.argument("display_name")
def campaigns_create(display_name: str):
    """Create a new campaign. The slug is auto-derived from the name."""
    from ..campaign_manager import CampaignError, create_campaign

    try:
        campaign = create_campaign(display_name)
    except CampaignError as exc:
        raise click.ClickException(_CAMPAIGN_CODE_MESSAGES.get(exc.code, str(exc)))
    except ValueError as exc:
        raise click.ClickException(str(exc))

    click.echo(f"Created campaign {campaign.display_name!r} (slug: {campaign.slug}) "
               f"(folder: {campaign.folder})")


@campaigns.command("delete")
@click.argument("slug")
@click.option("--yes", is_flag=True, default=False, help="Skip confirmation prompt")
@click.option("--delete-transcripts", is_flag=True, default=False,
              help="Also delete the campaign's transcripts, their files, and its journal")
def campaigns_delete(slug: str, yes: bool, delete_transcripts: bool):
    """Delete a campaign. Does not affect enrolled speaker profiles.

    By default the campaign's transcripts and journal file stay.
    """
    from ..campaign_manager import _validate_campaign_slug, delete_campaign

    safe = _validate_campaign_slug(slug)
    if safe is None:
        raise click.ClickException(f"Invalid campaign slug: {slug!r}")

    if not yes:
        what = ("and delete its transcripts, their files, and its journal"
                if delete_transcripts else "and move its transcripts to the output root")
        click.confirm(f"Delete campaign {safe!r} {what}?", abort=True)

    try:
        outcome = delete_campaign(safe, delete_transcripts=delete_transcripts)
    except KeyError:
        raise click.ClickException(f"Campaign {safe!r} not found.")

    if outcome.status == "deleted":
        click.echo(f"Deleted campaign {safe!r}.")
        return
    if outcome.status == "kept":
        names = ", ".join(outcome.kept)
        raise click.ClickException(
            f"Campaign {safe!r} was kept: {len(outcome.kept)} session(s) didn't "
            f"{'delete' if delete_transcripts else 'move'} ({names}). "
            "Close any file open in another program, reconnect the campaign's drive, and retry."
        )
    if outcome.status == "busy":
        raise click.ClickException(_CAMPAIGN_CODE_MESSAGES["busy"])
    raise click.ClickException(_CAMPAIGN_CODE_MESSAGES["delete_incomplete"])


@campaigns.command("rename")
@click.argument("slug")
@click.argument("new_name")
def campaigns_rename(slug: str, new_name: str):
    """Rename a campaign: its display name, slug, folder, and journal file."""
    from ..campaign_manager import _validate_campaign_slug, load_campaigns
    from ..campaign_rename import rename_campaign

    safe = _validate_campaign_slug(slug)
    if safe is None:
        raise click.ClickException(f"Invalid campaign slug: {slug!r}")

    try:
        outcome = rename_campaign(safe, new_name)
    except KeyError:
        raise click.ClickException(f"Campaign {safe!r} not found.")

    if outcome.status == "renamed":
        campaign = load_campaigns().get(outcome.new_slug)
        if campaign is not None:
            click.echo(f"Renamed campaign {safe!r} to {campaign.display_name!r} "
                       f"(slug: {campaign.slug}, folder: {campaign.folder}).")
            return
    if outcome.status == "pending":
        click.echo(_CAMPAIGN_CODE_MESSAGES["pending"])
        return
    raise click.ClickException(_CAMPAIGN_CODE_MESSAGES.get(outcome.status, outcome.status))


@campaigns.command("set-folder")
@click.argument("slug")
@click.argument("path", required=False)
@click.option("--subfolder", default=None,
              help="The folder inside PATH that wisper writes to (default: Transcripts).")
@click.option("--clear", is_flag=True,
              help="Move the campaign back into your transcripts folder.")
def campaigns_set_folder(slug: str, path: Optional[str], subfolder: Optional[str], clear: bool):
    """Keep a campaign's files in PATH/<subfolder>, e.g. a folder in your Obsidian vault.

    PATH must already exist. Everything else in PATH is left alone. The
    campaign's sessions, summaries, journal, and recaps move there; their
    audio moves to wisper's data folder. With --clear they move back.
    """
    from ..campaign_manager import _validate_campaign_slug
    from ..campaign_roots import ROOT_ERROR_MESSAGES, set_root

    safe = _validate_campaign_slug(slug)
    if safe is None:
        raise click.ClickException(f"Invalid campaign slug: {slug!r}")
    if clear == (path is not None):
        raise click.UsageError("Give a PATH, or --clear (not both).")
    if clear and subfolder is not None:
        raise click.UsageError("--subfolder needs a PATH.")
    from .. import campaign_rename
    campaign_rename.finish_pending_renames()
    try:
        outcome = set_root(safe, None if clear else path, subfolder)
    except KeyError:
        raise click.ClickException(f"Campaign {safe!r} not found.")
    if outcome.status == "unchanged":
        click.echo(ROOT_ERROR_MESSAGES["unchanged"])
        return
    if outcome.status != "moved":
        raise click.ClickException(ROOT_ERROR_MESSAGES.get(outcome.status, outcome.status))
    click.echo(f"Moved {outcome.moved} file(s); the campaign's folder is now {outcome.directory}.")
    for kept in outcome.kept:
        click.echo(f"  Left in the old folder: {kept}")


@campaigns.command("show")
@click.argument("slug")
def campaigns_show(slug: str):
    """Show the roster for a campaign."""
    from ..campaign_manager import _validate_campaign_slug, load_campaigns
    from ..speaker_manager import load_profiles

    safe = _validate_campaign_slug(slug)
    if safe is None:
        raise click.ClickException(f"Invalid campaign slug: {slug!r}")

    data = load_campaigns()
    if safe not in data:
        raise click.ClickException(f"Campaign {safe!r} not found.")

    campaign = data[safe]
    profiles = load_profiles()

    click.echo(f"Campaign: {campaign.display_name} (slug: {campaign.slug})")
    click.echo(f"Created:  {campaign.created}")
    from .. import db
    with db.connection() as conn:
        pending = conn.execute(
            "SELECT folder_pending FROM campaigns WHERE id = ?", (campaign.id,)
        ).fetchone()
    from ..campaign_roots import describe
    where = describe(safe)
    state = {"ok": "", "unavailable": "  (UNAVAILABLE: reconnect the drive or folder)",
             "missing": "  (MISSING: see Needs attention)", "pending": "  (move pending)",
             "unclaimed": "  (not created yet)"}[where["state"]]
    click.echo(f"Folder:   {where['folder']}{state}")
    if pending is not None and pending[0] is not None:
        click.echo(f"Rename pending → {pending[0]}")
    from ..journal import journal_path, journal_stale_since, sync_journal
    sync_journal(safe)
    jpath = journal_path(safe)
    if jpath is not None and jpath.exists():
        stale = journal_stale_since(safe)
        if stale:
            click.echo(f"Journal:  STALE since {stale} — it mentions sessions that were moved, "
                       "removed, or re-transcribed.")
            click.echo(f"          Rebuild it: wisper campaigns journal {safe} --rebuild")
        else:
            click.echo("Journal:  up to date")
    click.echo("")

    if not campaign.members:
        click.echo("  No members yet. Run: wisper campaigns add-member <slug> <profile_key>")
        return

    click.echo(f"  {'Profile Key':<20} {'Display Name':<20} {'Role':<12} {'Character'}")
    click.echo("  " + "-" * 64)
    for key, m in sorted(campaign.members.items()):
        display = profiles[key].display_name if key in profiles else f"(removed: {key})"
        click.echo(f"  {key:<20} {display:<20} {m.role:<12} {m.character}")


@campaigns.command("add-member")
@click.argument("slug")
@click.argument("profile_key")
@click.option("--role", default="", help="Per-campaign role (e.g. DM, Player)")
@click.option("--character", default="", help="Character name for this campaign")
def campaigns_add_member(slug: str, profile_key: str, role: str, character: str):
    """Add a speaker to a campaign roster."""
    from ..campaign_manager import _validate_campaign_slug, add_member
    from ..speaker_manager import load_profiles

    safe = _validate_campaign_slug(slug)
    if safe is None:
        raise click.ClickException(f"Invalid campaign slug: {slug!r}")

    profiles = load_profiles()
    if profile_key not in profiles:
        raise click.ClickException(
            f"Speaker {profile_key!r} is not enrolled. Run: wisper speakers list"
        )

    try:
        add_member(safe, profile_key, role=role, character=character)
    except KeyError:
        raise click.ClickException(f"Campaign {safe!r} not found.")

    display = profiles[profile_key].display_name
    click.echo(f"Added {display!r} to campaign {safe!r}.")


@campaigns.command("remove-member")
@click.argument("slug")
@click.argument("profile_key")
def campaigns_remove_member(slug: str, profile_key: str):
    """Remove a speaker from a campaign roster."""
    from ..campaign_manager import _validate_campaign_slug, remove_member

    safe = _validate_campaign_slug(slug)
    if safe is None:
        raise click.ClickException(f"Invalid campaign slug: {slug!r}")

    try:
        remove_member(safe, profile_key)
    except KeyError:
        raise click.ClickException(f"Campaign {safe!r} not found.")

    click.echo(f"Removed {profile_key!r} from campaign {safe!r}.")


@campaigns.command("reorder")
@click.argument("slug")
@click.argument("stem", required=False, default=None)
@click.option("--up", "move_up", is_flag=True, default=False,
              help="Move STEM one position earlier")
@click.option("--down", "move_down", is_flag=True, default=False,
              help="Move STEM one position later")
@click.option("--set", "set_order_raw", default=None,
              help="Replace the whole order in one shot: comma-separated list "
                   "of every transcript stem in the campaign, in the desired order")
def campaigns_reorder(slug: str, stem: Optional[str], move_up: bool, move_down: bool,
                      set_order_raw: Optional[str]):
    """Reorder a campaign's transcripts.

    This is the order sessions get folded into the rolling journal in
    (`wisper campaigns journal`) — not necessarily the order they were
    recorded, since it tracks when a transcript was associated with the
    campaign, not any date parsed from its filename.

    \b
    wisper campaigns reorder d-d-mondays s02 --up
    wisper campaigns reorder d-d-mondays --set "s01,s02,s03"
    """
    from ..campaign_manager import (
        _validate_campaign_slug, get_transcripts_for_campaign, load_campaigns,
        reorder_campaign_transcript, set_campaign_transcript_order,
    )

    safe = _validate_campaign_slug(slug)
    if safe is None:
        raise click.ClickException(f"Invalid campaign slug: {slug!r}")
    if safe not in load_campaigns():
        raise click.ClickException(f"Campaign {safe!r} not found.")

    if set_order_raw is not None:
        if stem is not None or move_up or move_down:
            raise click.ClickException("--set cannot be combined with STEM/--up/--down.")
        order = [s.strip() for s in set_order_raw.split(",") if s.strip()]
        try:
            set_campaign_transcript_order(safe, order)
        except ValueError as exc:
            raise click.ClickException(str(exc))
    else:
        if move_up == move_down:
            raise click.ClickException("Pass exactly one of --up or --down (or use --set).")
        if not stem:
            raise click.ClickException("STEM is required with --up/--down.")
        try:
            reorder_campaign_transcript(safe, stem, "up" if move_up else "down")
        except ValueError as exc:
            raise click.ClickException(str(exc))

    click.echo(f"Transcript order for {safe!r}:")
    for i, s in enumerate(get_transcripts_for_campaign(safe), 1):
        marker = " <-" if s == stem else ""
        click.echo(f"  {i}. {s}{marker}")


@campaigns.command("relabel")
@click.argument("slug")
@click.option("--dry-run", is_flag=True, default=False,
              help="Show what would change without writing anything")
@click.option("--no-backfill", is_flag=True, default=False,
              help="Only use voice data already stored with each transcript; "
                   "don't re-read source audio for older ones")
@click.option("--device", default="auto", type=click.Choice(_config.DEVICES),
              help="Device for extracting voice data from source audio")
def campaigns_relabel(slug: str, dry_run: bool, no_backfill: bool, device: str):
    """Re-match automatically named speakers across a campaign's sessions.

    Every web-transcribed session in the campaign is matched against the
    roster again, and unknown voices heard in two or more sessions get one
    shared "Recurring Speaker N" name. Names you set by hand are never changed.
    """
    from ..campaign_manager import _validate_campaign_slug, load_campaigns
    from ..config import get_device
    from ..speaker_registry import relabel_campaign

    safe = _validate_campaign_slug(slug)
    if safe is None:
        raise click.ClickException(f"Invalid campaign slug: {slug!r}")
    if safe not in load_campaigns():
        raise click.ClickException(f"Campaign {safe!r} not found.")
    if device == "auto":
        device = get_device()

    report = relabel_campaign(safe, device=device, backfill=not no_backfill,
                              dry_run=dry_run, progress=click.echo)
    changed = sum(len(t.renamed) for t in report.transcripts)
    verb = "Would rename" if dry_run else "Renamed"
    click.echo(f"{verb} {changed} speaker label(s) across {len(report.transcripts)} session(s).")
    if report.recurring:
        click.echo(f"Unknown voices heard in more than one session: {report.recurring}")
    for t in report.transcripts:
        if t.skipped:
            click.echo(f"  Skipped {t.stem}: {t.skipped}")


@campaigns.command("journal")
@click.argument("slug")
@click.option("--session", default=None,
              help="Specific session stem to fold (default: next unjournalled)")
@click.option("--all", "fold_all", is_flag=True, default=False,
              help="Fold every pending session in one run (oldest first)")
@click.option("--rebuild", is_flag=True, default=False,
              help="Start the journal over from each session's existing "
                   "summary (one LLM call per session; summaries and your "
                   "edits to them are kept). Asks for confirmation unless "
                   "--yes is also passed.")
@click.option("--resummarize", is_flag=True, default=False,
              help="With --rebuild: re-summarize every session transcript "
                   "first, overwriting the summaries (two LLM calls per session).")
@click.option("--export", "export", is_flag=True, default=False,
              help="Print the journal with its folded-session list in the "
                   "frontmatter (no LLM call). Use -o to write a file.")
@click.option("-o", "--output", "output", type=click.Path(dir_okay=False, path_type=Path),
              default=None, help="With --export: write to this file")
@click.option("--yes", is_flag=True, default=False,
              help="Skip the --rebuild confirmation prompt")
@click.option("--provider", default=None, type=_llm._LLM_PROVIDER_CHOICE,
              help="LLM provider (default: llm_provider from config)")
@click.option("--model", default=None, help="Model override (default: llm_model from config)")
@click.option("--endpoint", default=None, help="Ollama endpoint override")
def campaigns_journal(slug: str, session: Optional[str], fold_all: bool,
                      rebuild: bool, resummarize: bool, export: bool,
                      output: Optional[Path], yes: bool,
                      provider: Optional[str], model: Optional[str],
                      endpoint: Optional[str]):
    """Fold session summaries into a rolling campaign journal.

    The journal is a single living document at
    ``<output root>/<folder>/<folder> Journal.md`` in the campaign's folder,
    which the LLM rewrites as each new session is folded in. With no flags it
    folds the next unjournalled session (one that has a ``.summary.md`` from
    `wisper summarize`). Pass ``--all`` to fold every pending session,
    ``--session <stem>`` to fold a specific one, ``--rebuild`` to start the
    journal over from the existing summaries (add ``--resummarize`` to
    re-summarize the transcripts first), or ``--export`` to print it with its
    folded-session list.
    """
    from ..campaign_manager import _validate_campaign_slug, get_transcripts_for_campaign, load_campaigns
    from ..journal import (
        export_journal, rebuild_campaign, refold_campaign, unjournalled_sessions, update_journal,
    )
    from ..llm.errors import LLMResponseError, LLMUnavailableError
    from ..speaker_manager import load_profiles

    safe = _validate_campaign_slug(slug)
    if safe is None:
        raise click.ClickException(f"Invalid campaign slug: {slug!r}")
    if safe not in load_campaigns():
        raise click.ClickException(f"Campaign {safe!r} not found.")

    exclusive = [session is not None, fold_all, rebuild, export]
    if sum(exclusive) > 1:
        raise click.ClickException("--session, --all, --rebuild, and --export are mutually exclusive.")
    if resummarize and not rebuild:
        raise click.ClickException("--resummarize only applies with --rebuild.")
    if output is not None and not export:
        raise click.ClickException("-o/--output only applies with --export.")

    if export:
        text = export_journal(safe)
        if text is None:
            raise click.ClickException(f"Campaign {safe!r} has no journal yet.")
        if output is None:
            click.echo(text, nl=False)
        else:
            output.write_bytes(text.encode("utf-8"))
            click.echo(f"Wrote {output}")
        return

    if rebuild:
        stems = get_transcripts_for_campaign(safe)
        transcript_count = len(stems)
        if transcript_count == 0:
            click.echo(f"Campaign {safe!r} has no transcripts to rebuild from.")
            return
        if resummarize:
            calls = transcript_count * 2
            question = (f"Rebuild {safe!r} from transcripts: re-summarize all {transcript_count} "
                        f"session(s), overwriting their summaries, and regenerate the journal "
                        f"from scratch? This is {calls} LLM calls.")
        else:
            from ..transcript_locations import find_by_stem
            campaign_id = load_campaigns()[safe].id
            unsummarized = sum(
                1 for st in stems
                if not any(loc.companion(".summary.md").exists()
                           for loc in find_by_stem(st, campaign_id=campaign_id))
            )
            calls = transcript_count + unsummarized
            extra = f" ({unsummarized} need a summary first)" if unsummarized else ""
            question = (f"Rebuild {safe!r}: start the journal over from the {transcript_count} "
                        f"sessions' existing summaries{extra}? About {calls} LLM calls.")
        if not yes:
            click.confirm(question, abort=True)
        client = _llm._get_llm_client(provider, model, endpoint)
        click.echo(f"Rebuilding {safe!r} with {client.provider} / {client.model} "
                   f"({transcript_count} session(s)) ...", err=True)
        rebuild_fn = rebuild_campaign if resummarize else refold_campaign
        try:
            result = rebuild_fn(
                safe, client, load_profiles(), data_dir=None,
                on_progress=lambda msg: click.echo(f"  {msg}", err=True),
            )
        except LLMUnavailableError as exc:
            raise click.ClickException(str(exc))
        click.echo(f"Summarized: {len(result.resummarized)}")
        if result.skipped:
            click.echo(f"Skipped: {len(result.skipped)}")
            for stem, reason in result.skipped:
                click.echo(f"  {stem}: {reason}")
        if result.journal is not None:
            click.echo(f"Wrote {result.journal.path}")
            click.echo(f"  journaled sessions: {len(result.journal.journaled_sessions)}")
        elif result.skipped:
            raise click.ClickException("No session could be folded; the journal is unchanged.")
        return

    # Decide the work list up front so we can report 'nothing to do' cleanly.
    if session:
        targets = [session]
    else:
        targets = unjournalled_sessions(safe)
        if not targets:
            click.echo("Journal is already up to date — no sessions to fold.")
            click.echo("  (Sessions need a .summary.md first: run `wisper summarize`.)")
            return
        if not fold_all:
            targets = targets[:1]

    client = _llm._get_llm_client(provider, model, endpoint)
    click.echo(f"Folding {len(targets)} session(s) with "
               f"{client.provider} / {client.model} ...", err=True)

    result = None
    for stem in targets:
        click.echo(f"  Folding in: {stem}", err=True)
        try:
            result = update_journal(safe, client, load_profiles(), session_stem=stem)
        except FileNotFoundError as exc:
            raise click.ClickException(str(exc))
        except (LLMUnavailableError, LLMResponseError) as exc:
            raise click.ClickException(str(exc))

    if result is not None:
        click.echo(f"Wrote {result.path}")
        click.echo(f"  journaled sessions: {len(result.journaled_sessions)}")


def _digest_cli_common(slug: str) -> str:
    """Validate a campaign slug and return it, without creating an LLM client."""
    from ..campaign_manager import _validate_campaign_slug, load_campaigns

    safe = _validate_campaign_slug(slug)
    if safe is None:
        raise click.ClickException(f"Invalid campaign slug: {slug!r}")
    if safe not in load_campaigns():
        raise click.ClickException(f"Campaign {safe!r} not found.")
    return safe


@campaigns.command("summarize")
@click.argument("slug")
@click.option("--provider", default=None, type=_llm._LLM_PROVIDER_CHOICE,
              help="LLM provider (default: llm_provider from config)")
@click.option("--model", default=None, help="Model override (default: llm_model from config)")
@click.option("--endpoint", default=None, help="Ollama endpoint override")
def campaigns_summarize(slug: str, provider: Optional[str], model: Optional[str],
                        endpoint: Optional[str]):
    """Write a combined summary of every summarized session in a campaign.

    One LLM call over the sessions' ``.summary.md`` sidecars, in campaign order,
    written to ``<campaign folder>/<campaign folder> Combined Summary.md`` and
    overwritten each run.
    """
    from ..campaign_digest import generate_combined_summary, summarized_sessions
    from ..llm.errors import LLMResponseError, LLMUnavailableError
    from ..speaker_manager import load_profiles

    safe = _digest_cli_common(slug)
    if not summarized_sessions(safe):
        raise click.ClickException(
            f"Campaign {safe!r} has no summarized sessions to combine. "
            "Run `wisper summarize` on a session first."
        )
    client = _llm._get_llm_client(provider, model, endpoint)
    click.echo(f"Summarizing {safe!r} with {client.provider} / {client.model} ...", err=True)
    try:
        result = generate_combined_summary(safe, client, load_profiles())
    except (LLMUnavailableError, LLMResponseError) as exc:
        raise click.ClickException(str(exc))
    except (ValueError, KeyError) as exc:
        raise click.ClickException(str(exc))
    assert result is not None  # guarded by summarized_sessions above
    click.echo(f"Wrote {result.path}")
    click.echo(f"  sessions covered: {len(result.sessions)}")


@campaigns.command("recap")
@click.argument("slug")
@click.option("--sessions", type=int, default=1,
              help="How many of the latest summarized sessions to recap (1-3; default 1)")
@click.option("--provider", default=None, type=_llm._LLM_PROVIDER_CHOICE,
              help="LLM provider (default: llm_provider from config)")
@click.option("--model", default=None, help="Model override (default: llm_model from config)")
@click.option("--endpoint", default=None, help="Ollama endpoint override")
def campaigns_recap(slug: str, sessions: int, provider: Optional[str], model: Optional[str],
                    endpoint: Optional[str]):
    """Write a player-facing "Previously on…" recap from the latest sessions.

    A 200-400 word, spoiler-free recap from the last 1-3 summarized sessions
    (default 1), written to ``<campaign folder>/<campaign folder> Recap —
    <newest session>.md``. Re-running for the same newest session replaces that
    one file.
    """
    from ..campaign_digest import clamp_recap_sessions, generate_recap, summarized_sessions
    from ..llm.errors import LLMResponseError, LLMUnavailableError
    from ..speaker_manager import load_profiles

    safe = _digest_cli_common(slug)
    if not summarized_sessions(safe):
        raise click.ClickException(
            f"Campaign {safe!r} has no summarized sessions to recap. "
            "Run `wisper summarize` on a session first."
        )
    count = clamp_recap_sessions(sessions)
    client = _llm._get_llm_client(provider, model, endpoint)
    click.echo(f"Writing a recap of {count} session(s) with "
               f"{client.provider} / {client.model} ...", err=True)
    try:
        result = generate_recap(safe, client, load_profiles(), sessions=count)
    except (LLMUnavailableError, LLMResponseError) as exc:
        raise click.ClickException(str(exc))
    except (ValueError, KeyError) as exc:
        raise click.ClickException(str(exc))
    assert result is not None  # guarded by summarized_sessions above
    click.echo(f"Wrote {result.path}")
    click.echo(f"  sessions covered: {len(result.sessions)}")
