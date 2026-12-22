"""``wisper record``: client for the running server's Discord recorder."""
from __future__ import annotations

import os
from typing import Optional

import click

from ._root import main


# ---------------------------------------------------------------------------
# wisper record — Discord recording bot CLI client
# ---------------------------------------------------------------------------

def _get_server_url() -> str:
    """Return the URL of the running wisper server.

    Priority: WISPER_SERVER_URL env var → data_dir/server.json.
    Raises click.ClickException with a friendly message if neither is set.
    """
    env_url = os.environ.get("WISPER_SERVER_URL", "").strip()
    if env_url:
        return env_url

    from ..config import get_data_dir
    server_json = get_data_dir() / "server.json"
    if not server_json.exists():
        raise click.ClickException(
            "wisper server is not running — start it with `wisper server` and try again.\n"
            "  (Or set WISPER_SERVER_URL to override.)"
        )
    try:
        import json as _json
        data = _json.loads(server_json.read_text(encoding="utf-8"))
        return data["url"]
    except Exception as exc:
        raise click.ClickException(f"Could not read server.json: {exc}")


def _record_request(method: str, path: str, timeout: float = 10, **kwargs) -> dict:
    """Make an HTTP request to the running wisper server. Returns parsed JSON."""
    import httpx
    url = _get_server_url().rstrip("/") + path
    try:
        resp = httpx.request(method, url, timeout=timeout, **kwargs)
        resp.raise_for_status()
        return resp.json()
    except httpx.ConnectError:
        raise click.ClickException(
            "Could not connect to wisper server. Is it still running?"
        )
    except httpx.HTTPStatusError as exc:
        body = exc.response.text[:200]
        raise click.ClickException(f"Server returned {exc.response.status_code}: {body}")


@main.group()
def record():
    """Control the Discord recording bot."""


@record.command("start")
@click.option("--campaign", default=None, help="Campaign slug to associate the recording with")
@click.option("--voice-channel", default=None, help="Discord voice channel ID to join")
@click.option("--guild", default=None, help="Discord guild ID (required if bot is in multiple servers)")
@click.option("--preset", default=None, help="Use a saved preset by name (fills guild + channel)")
def record_start(campaign: Optional[str], voice_channel: Optional[str], guild: Optional[str], preset: Optional[str]):
    """Join a Discord voice channel and start recording."""
    from ..config import load_config

    if preset:
        cfg = load_config()
        presets = list(cfg.get("discord_presets", []) or [])
        match = None
        for p in presets:
            if p["name"] == preset:
                match = p
                break
        if match is None:
            raise click.ClickException(f"No preset named {preset!r}. Run: wisper config discord-presets list")
        if guild is None:
            guild = match["guild_id"]
        if voice_channel is None:
            voice_channel = match["channel_id"]
        click.echo(f"Using preset {preset!r}: guild={guild}, channel={voice_channel}")

    # Fall back to the `wisper config discord` defaults (the web form uses
    # the same keys).
    if guild is None or voice_channel is None:
        cfg = load_config()
        if guild is None:
            guild = cfg.get("discord_default_guild") or None
        if voice_channel is None:
            voice_channel = cfg.get("discord_default_channel") or None

    if not voice_channel:
        raise click.ClickException("--voice-channel is required. Use --preset <name> or pass --voice-channel directly.")
    if not guild:
        raise click.ClickException("--guild is required. Use --preset <name> or pass --guild directly.")

    payload: dict = {"voice_channel_id": voice_channel}
    if campaign:
        payload["campaign_slug"] = campaign
    if guild:
        payload["guild_id"] = guild
    result = _record_request("POST", "/api/record/start", json=payload)
    click.echo(result)


@record.command("stop")
def record_stop():
    """Stop the active recording session and queue transcription."""
    result = _record_request("POST", "/api/record/stop")
    click.echo(result)


@record.command("list")
@click.option("--campaign", default=None, help="Filter by campaign slug")
def record_list(campaign: Optional[str]):
    """List recordings, grouped by campaign."""
    params = {}
    if campaign:
        params["campaign"] = campaign
    result = _record_request("GET", "/api/recordings", params=params)
    click.echo(result)


@record.command("show")
@click.argument("recording_id")
def record_show(recording_id: str):
    """Show metadata and segment info for a recording."""
    from ..recording_manager import _validate_recording_id
    if not _validate_recording_id(recording_id):
        raise click.ClickException(f"Invalid recording ID: {recording_id!r}")
    result = _record_request("GET", f"/api/recordings/{recording_id}")
    click.echo(result)


@record.command("transcribe")
@click.argument("recording_id")
def record_transcribe(recording_id: str):
    """Re-queue transcription for an existing recording."""
    from ..recording_manager import _validate_recording_id
    if not _validate_recording_id(recording_id):
        raise click.ClickException(f"Invalid recording ID: {recording_id!r}")
    result = _record_request("POST", f"/api/recordings/{recording_id}/transcribe")
    click.echo(result)


@record.command("delete")
@click.argument("recording_id")
@click.confirmation_option(
    prompt="This permanently deletes the recording's audio (and transcript, if any) from disk. Continue?"
)
def record_delete(recording_id: str):
    """Delete a recording and its files on disk (audio, transcript, campaign notes)."""
    from ..recording_manager import _validate_recording_id
    if not _validate_recording_id(recording_id):
        raise click.ClickException(f"Invalid recording ID: {recording_id!r}")
    result = _record_request("POST", f"/api/recordings/{recording_id}/delete?purge=true")
    click.echo(result)


@record.command("recover")
@click.argument("recording_id")
def record_recover(recording_id: str):
    """Rebuild a crashed session's audio from its segments so it can be transcribed."""
    from ..recording_manager import _validate_recording_id
    if not _validate_recording_id(recording_id):
        raise click.ClickException(f"Invalid recording ID: {recording_id!r}")
    # Joining hours of segments can take a while.
    result = _record_request("POST", f"/api/recordings/{recording_id}/recover", timeout=600)
    click.echo(result)
