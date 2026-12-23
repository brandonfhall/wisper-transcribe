"""``wisper enroll`` and ``wisper speakers``."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

import click

from .. import config as _config
from ._root import main


# ---------------------------------------------------------------------------
# wisper enroll
# ---------------------------------------------------------------------------

@main.command()
@click.argument("name")
@click.option("--audio", required=True, type=click.Path(exists=True, path_type=Path), help="Audio file to extract voice from")
@click.option("--segment", default=None, help="Time range to use, e.g. '0:30-1:15'")
@click.option("--notes", default="", help="Free-text notes about this speaker")
@click.option("--update", is_flag=True, default=False, help="Average with existing embedding instead of replacing")
def enroll(name: str, audio: Path, segment: Optional[str], notes: str, update: bool):
    """Enroll a speaker from a reference audio clip."""
    from ..audio_utils import convert_to_wav
    from ..config import get_device, load_config
    from ..speaker_manager import enroll_speaker, extract_embedding, update_embedding

    config = load_config()
    device = get_device() if config.get("device", "auto") == "auto" else config["device"]

    wav_path = convert_to_wav(audio)
    try:
        # Build a fake single-segment diarization covering the whole file (or requested segment)
        if segment:
            start_str, end_str = segment.split("-")
            def _parse_time(t: str) -> float:
                parts = t.strip().split(":")
                return sum(float(p) * (60 ** (len(parts) - 1 - i)) for i, p in enumerate(parts))
            start = _parse_time(start_str)
            end = _parse_time(end_str)
        else:
            from ..audio_utils import get_duration
            start, end = 0.0, get_duration(wav_path)

        from ..models import DiarizationSegment
        fake_segs = [DiarizationSegment(start=start, end=end, speaker="SPEAKER_00")]

        from ..speaker_manager import load_profiles, profile_key_for
        key = profile_key_for(name, load_profiles())

        if update:
            new_emb = extract_embedding(wav_path, fake_segs, "SPEAKER_00", device)
            update_embedding(key, new_emb)
            click.echo(f"Updated embedding for {name!r} (EMA blend).")
        else:
            profile = enroll_speaker(
                name=key,
                display_name=name,
                role="",
                audio_path=wav_path,
                segments=fake_segs,
                speaker_label="SPEAKER_00",
                device=device,
                notes=notes,
            )
            click.echo(f"Enrolled {profile.display_name!r}.")
    finally:
        # Delete the converted temp WAV (no-op when `audio` was already one).
        if wav_path != audio:
            wav_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# wisper speakers
# ---------------------------------------------------------------------------

@main.group()
def speakers():
    """Manage enrolled speaker profiles."""


@speakers.command("list")
def speakers_list():
    """List all enrolled speakers."""
    from ..speaker_manager import load_profiles

    profiles = load_profiles()
    if not profiles:
        click.echo("No speakers enrolled. Run: wisper transcribe --enroll-speakers")
        return

    click.echo(f"{'Name':<20} {'Role':<12} {'Enrolled':<12} {'Source'}")
    click.echo("-" * 60)
    for name, p in sorted(profiles.items()):
        click.echo(f"{p.display_name:<20} {p.role:<12} {p.enrolled_date:<12} {p.enrollment_source}")


@speakers.command("doctor")
def speakers_doctor():
    """Report likely problems with enrolled profiles. Changes nothing.

    Flags pairs of profiles that sound like the same person, profiles from an
    older speaker model, and profiles named like a placeholder.
    """
    from ..speaker_manager import (
        DUPLICATE_SIMILARITY, find_duplicate_profiles, load_profiles,
        placeholder_name_profiles, stale_profile_keys,
    )

    profiles = load_profiles()
    if not profiles:
        click.echo("No speakers enrolled.")
        return

    problems = 0
    duplicates = find_duplicate_profiles(profiles)
    if duplicates:
        problems += len(duplicates)
        click.echo(f"Likely duplicates (voice similarity above {DUPLICATE_SIMILARITY:.2f}):")
        for a, b, sim in duplicates:
            click.echo(f"  {profiles[a].display_name} ({a}) ≈ {profiles[b].display_name} ({b})  {sim:.2f}")
        click.echo("  Keep one: wisper speakers remove <name>, then rename the other if needed.")

    stale = stale_profile_keys(profiles)
    if stale:
        problems += len(stale)
        click.echo("Enrolled with an older speaker model, or no voice sample (never matched):")
        for key in stale:
            click.echo(f"  {profiles[key].display_name} ({key})")
        click.echo("  Re-enroll them: wisper enroll <name> --audio <file>")

    placeholders = placeholder_name_profiles(profiles)
    if placeholders:
        problems += len(placeholders)
        click.echo("Named like a placeholder (probably enrolled by accident):")
        for key in placeholders:
            click.echo(f"  {profiles[key].display_name} ({key})")
        click.echo("  Remove or rename: wisper speakers remove <name> / wisper speakers rename <old> <new>")

    if problems == 0:
        click.echo(f"No problems found in {len(profiles)} profile(s).")


@speakers.command("remove")
@click.argument("name")
def speakers_remove(name: str):
    """Remove an enrolled speaker profile."""
    # Shared with the web remove route (one transaction, then the .mp3 clip).
    from ..speaker_manager import load_profiles, profile_key_for, remove_profile

    key = profile_key_for(name, load_profiles())
    try:
        remove_profile(key)
    except KeyError:
        raise click.ClickException(f"Speaker {name!r} not found.")
    click.echo(f"Removed speaker {name!r}.")


@speakers.command("rename")
@click.argument("old_name")
@click.argument("new_name")
def speakers_rename(old_name: str, new_name: str):
    """Rename an enrolled speaker."""
    # Shared with the web rename route (memberships follow the profile id).
    from ..speaker_manager import load_profiles, profile_key_for, rename_profile

    old_key = profile_key_for(old_name, load_profiles())
    try:
        rename_profile(old_key, new_name)
    except KeyError:
        raise click.ClickException(f"Speaker {old_name!r} not found.")
    except ValueError as e:
        if "exists" in str(e):
            raise click.ClickException(f"Speaker {new_name!r} already exists.")
        raise click.ClickException(f"Invalid speaker name: {new_name!r}")
    click.echo(f"Renamed {old_name!r} → {new_name!r}.")


@speakers.command("test")
@click.argument("audio", type=click.Path(exists=True, path_type=Path))
@click.option("-n", "--num-speakers", default=None, type=int)
@click.option("--campaign", default=None, help="Scope matching to this campaign's roster")
def speakers_test(audio: Path, num_speakers: Optional[int], campaign: Optional[str]):
    """Show speaker matching results for an audio file without writing output."""
    from ..audio_utils import convert_to_wav
    from ..config import get_device, get_hf_token, load_config
    from ..diarizer import diarize
    from ..speaker_manager import match_speakers

    config = load_config()
    device = get_device() if config.get("device", "auto") == "auto" else config["device"]
    hf_token = get_hf_token(config)

    wav_path = convert_to_wav(audio)
    try:
        diarization = diarize(wav_path, hf_token=hf_token, device=device, num_speakers=num_speakers)

        profile_filter = None
        if campaign:
            from ..campaign_manager import _validate_campaign_slug, get_campaign_profile_keys
            safe = _validate_campaign_slug(campaign)
            if safe is None:
                raise click.ClickException(f"Invalid campaign slug: {campaign!r}")
            profile_filter = get_campaign_profile_keys(safe)
            click.echo(f"  Campaign filter: {safe} ({len(profile_filter)} member(s))")

        allow_many_to_one = num_speakers is None
        scores: dict[str, tuple[str, float]] = {}
        matches = match_speakers(wav_path, diarization, device=device,
                                 threshold=config.get("similarity_threshold", _config.DEFAULT_SIMILARITY_THRESHOLD),
                                 profile_filter=profile_filter,
                                 allow_many_to_one=allow_many_to_one,
                                 scores=scores)

        if not matches:
            click.echo("No enrolled profiles to match against.")
            return

        if allow_many_to_one:
            click.echo("  (num_speakers not pinned — many-to-one matching enabled)")

        from ..pipeline import _score_note
        for label, name in sorted(matches.items()):
            click.echo(f"  {label} → {name}{_score_note(name, scores.get(label))}")
    finally:
        # Delete the converted temp WAV, as in `enroll`.
        if wav_path != audio:
            wav_path.unlink(missing_ok=True)


@speakers.command("reset")
@click.option("--yes", is_flag=True, default=False, help="Skip confirmation prompt")
def speakers_reset(yes: bool):
    """Delete all enrolled speaker profiles and embeddings."""
    from ..speaker_manager import load_profiles, reset_profiles

    profiles = load_profiles()
    count = len(profiles)
    if count == 0:
        click.echo("No speakers enrolled — nothing to reset.")
        return

    names = ", ".join(p.display_name for p in profiles.values())
    click.echo(f"This will permanently delete {count} speaker(s): {names}")

    if not yes:
        click.confirm("Reset speaker database?", abort=True)

    reset_profiles()
    click.echo(f"Removed {count} speaker(s). Database is now empty.")
