"""``wisper config``, including the LLM and Discord wizards."""
from __future__ import annotations

import os
from pathlib import Path

import click

from .. import config as _config
from . import _llm
from ._root import main


@main.group()
def config():
    """Manage wisper configuration."""


@config.command("show")
def config_show():
    """Show current configuration and data paths."""
    import os
    from ..config import get_config_path, get_data_dir, get_device, load_config, resolve_compute_type

    cfg = load_config()
    data_dir = get_data_dir()
    profiles_dir = data_dir / "profiles"
    hf_cache = os.environ.get(
        "HF_HOME",
        os.path.join(os.path.expanduser("~"), ".cache", "huggingface", "hub"),
    )

    click.echo("─" * 50)
    click.echo("Paths")
    click.echo("─" * 50)
    click.echo(f"  Config file    : {get_config_path()}")
    click.echo(f"  Data directory : {data_dir}")
    click.echo(f"  Speaker profiles: {profiles_dir}")
    click.echo(f"  HF model cache : {hf_cache}")
    click.echo("")
    click.echo("─" * 50)
    click.echo("Models")
    click.echo("─" * 50)
    device = get_device()
    model = cfg.get("model", "medium")
    ct_setting = cfg.get("compute_type", "auto")
    ct_resolved = resolve_compute_type(ct_setting, device)
    ct_display = f"{ct_setting} → {ct_resolved}" if ct_setting == "auto" else ct_setting
    click.echo(f"  Device         : {device}")
    click.echo(f"  Whisper model  : {model}")
    click.echo(f"  Compute type   : {ct_display}")
    click.echo(f"  Diarization    : {_config.DIARIZATION_MODEL}")
    click.echo(f"  Embedding      : {_config.DIARIZATION_MODEL} ({_config.EMBEDDING_SUBFOLDER}/)")
    click.echo("")
    click.echo("─" * 50)
    click.echo("Settings")
    click.echo("─" * 50)
    from ..config import LLM_SECRET_KEYS
    secret_keys = {"hf_token", "discord_bot_token"} | set(LLM_SECRET_KEYS)
    for k, v in cfg.items():
        display = "***" if k in secret_keys and v else repr(v)
        click.echo(f"  {k:<22} = {display}")


@config.command("set")
@click.argument("key")
@click.argument("value")
def config_set(key: str, value: str):
    """Set a configuration value."""
    from ..config import CONFIG_CHOICES, DEFAULTS, load_config, save_config

    if key not in DEFAULTS:
        raise click.ClickException(
            f"Unknown config key {key!r}; run `wisper config show` to list keys."
        )
    if key in CONFIG_CHOICES and value not in CONFIG_CHOICES[key]:
        raise click.ClickException(
            f"Invalid value {value!r} for {key}; choose from: {', '.join(CONFIG_CHOICES[key])}."
        )

    cfg = load_config()
    # Coerce to DEFAULTS[key]'s type (not the stored value's, which may be
    # wrong). bool first: bool is a subclass of int.
    schema_value = DEFAULTS[key]
    coerced: object
    if isinstance(schema_value, bool):
        coerced = value.lower() in ("true", "1", "yes")
    elif isinstance(schema_value, int):
        coerced = int(value)
    elif isinstance(schema_value, float):
        coerced = float(value)
    elif key == "campaign_roots":
        # Folders, separated like PATH (";" on Windows, ":" elsewhere): a
        # folder name may contain a comma. Stored absolute.
        coerced = [str(Path(p.strip()).expanduser().resolve())
                   for p in value.split(os.pathsep) if p.strip()]
    elif isinstance(schema_value, list):
        # Accept comma-separated input: "Kyra, Golarion, Zeldris" → ["Kyra", "Golarion", "Zeldris"]
        coerced = [w.strip() for w in value.split(",") if w.strip()]
    elif key == "output_dir" and value.strip():
        # Store an absolute path so the root doesn't depend on the CWD.
        coerced = str(Path(value.strip()).expanduser().resolve())
    else:
        coerced = value
    cfg[key] = coerced
    save_config(cfg)
    click.echo(f"Set {key} = {coerced!r}")


@config.command("path")
def config_path():
    """Show path to config file."""
    from ..config import get_config_path

    click.echo(get_config_path())


@config.command("llm")
def config_llm():
    """Interactive wizard for LLM provider, model, and API key / endpoint.

    Applies to both local (Ollama) and cloud (Anthropic / OpenAI / Google).
    Mirrors the HF-token setup flow. API keys can alternatively be set via
    environment variables (ANTHROPIC_API_KEY, OPENAI_API_KEY, GOOGLE_API_KEY),
    which always take precedence over stored config values.
    """
    from ..config import LLM_PROVIDERS, load_config, save_config

    cfg = load_config()
    current_provider = cfg.get("llm_provider", "ollama")

    click.echo("")
    click.echo("LLM provider configuration")
    click.echo("─" * 40)
    provider = click.prompt(
        f"Provider [{'/'.join(LLM_PROVIDERS)}]",
        default=current_provider,
        show_default=False,
    ).strip().lower()
    if provider not in LLM_PROVIDERS:
        raise click.ClickException(f"Unknown provider: {provider!r}")

    from ..config import _LLM_DEFAULT_ENDPOINTS, _LLM_DEFAULT_MODELS
    suggested_model = cfg.get("llm_model", "") or _LLM_DEFAULT_MODELS.get(provider, "")

    if provider in ("ollama", "lmstudio"):
        default_ep = _LLM_DEFAULT_ENDPOINTS.get(provider, "http://localhost:11434")
        endpoint = cfg.get("llm_endpoint") or default_ep
        endpoint = click.prompt(f"Endpoint [{endpoint}]", default=endpoint,
                                show_default=False).strip()
        cfg["llm_endpoint"] = endpoint

        if provider == "ollama":
            local_models = _llm._get_ollama_models()
        else:
            local_models = _llm._get_lmstudio_models(endpoint)

        if local_models:
            click.echo("")
            label = "Ollama" if provider == "ollama" else "LM Studio"
            click.echo(f"Installed {label} models:")
            for i, (name, size) in enumerate(local_models, 1):
                suffix = f"  ({size})" if size else ""
                click.echo(f"  {i}. {name}{suffix}")
            raw = click.prompt(
                f"Model — number or name [{suggested_model}]",
                default=suggested_model, show_default=False,
            ).strip()
            model = local_models[int(raw) - 1][0] if (raw.isdigit() and 1 <= int(raw) <= len(local_models)) else raw
        else:
            model = click.prompt(f"Model [{suggested_model}]", default=suggested_model,
                                 show_default=False).strip()
    else:
        model = click.prompt(f"Model [{suggested_model}]", default=suggested_model,
                             show_default=False).strip()

    cfg["llm_provider"] = provider
    cfg["llm_model"] = model

    if provider not in ("ollama", "lmstudio"):
        from ..config import _LLM_API_KEY_ENV
        env_name, config_key = _LLM_API_KEY_ENV[provider]
        click.echo(
            f"\nAPI key: the env var {env_name} always takes precedence if set.\n"
            "Leave blank to keep the current stored value (or rely on the env var)."
        )
        entered = click.prompt("API key", default="", show_default=False, hide_input=True).strip()
        if entered:
            cfg[config_key] = entered

    save_config(cfg)
    click.echo("")
    click.echo(f"Saved. Test with: wisper summarize <file.md> --provider {provider}")


# ---------------------------------------------------------------------------
# wisper config discord
# ---------------------------------------------------------------------------

@config.command("discord")
def config_discord():
    """Configure the Discord recording bot token and defaults."""
    from ..config import load_config, save_config

    cfg = load_config()
    click.echo("")
    click.echo("wisper Discord bot configuration")
    click.echo("=" * 42)
    click.echo("  Get your bot token from: https://discord.com/developers/applications")
    click.echo("  Required permissions: View Channels, Connect, Speak")
    click.echo("")

    current_token = cfg.get("discord_bot_token", "")
    token_display = "***set***" if current_token else "not set"
    new_token = click.prompt(
        f"  Bot token [{token_display}]",
        default="",
        show_default=False,
        hide_input=True,
    ).strip()
    if new_token:
        cfg["discord_bot_token"] = new_token

    current_guild = cfg.get("discord_default_guild", "")
    new_guild = click.prompt(
        f"  Default guild (server) ID [{current_guild or 'none'}]",
        default=current_guild,
        show_default=False,
    ).strip()
    if new_guild:
        cfg["discord_default_guild"] = new_guild

    current_channel = cfg.get("discord_default_channel", "")
    new_channel = click.prompt(
        f"  Default voice channel ID [{current_channel or 'none'}]",
        default=current_channel,
        show_default=False,
    ).strip()
    if new_channel:
        cfg["discord_default_channel"] = new_channel

    save_config(cfg)
    click.echo("")
    click.echo("  OK  : Discord config saved.")
    click.echo("  Tip : DISCORD_BOT_TOKEN env var always takes precedence over config.")


@config.group("discord-presets")
def config_discord_presets():
    """Manage saved Discord channel presets for quick-select."""


@config_discord_presets.command("add")
@click.option("--name", required=True, help="Label for this preset (e.g. 'Weekly D&D')")
@click.option("--guild", required=True, help="Discord guild (server) ID")
@click.option("--channel", required=True, help="Discord voice channel ID")
def discord_presets_add(name: str, guild: str, channel: str):
    """Add a Discord channel preset."""
    from ..config import load_config, save_config
    cfg = load_config()
    presets = list(cfg.get("discord_presets", []) or [])
    presets.append({"name": name.strip(), "guild_id": guild.strip(), "channel_id": channel.strip()})
    cfg["discord_presets"] = presets
    save_config(cfg)
    click.echo(f"Added preset {name!r} (guild={guild}, channel={channel})")


@config_discord_presets.command("list")
def discord_presets_list():
    """List saved Discord channel presets."""
    from ..config import load_config
    cfg = load_config()
    presets = list(cfg.get("discord_presets", []) or [])
    if not presets:
        click.echo("No presets saved. Run: wisper config discord-presets add --name <label> --guild <id> --channel <id>")
        return
    click.echo(f"{'Name':<25} {'Guild ID':<22} {'Channel ID'}")
    click.echo("-" * 64)
    for p in presets:
        click.echo(f"{p['name']:<25} {p['guild_id']:<22} {p['channel_id']}")


@config_discord_presets.command("remove")
@click.argument("name")
def discord_presets_remove(name: str):
    """Remove a Discord channel preset by name."""
    from ..config import load_config, save_config
    cfg = load_config()
    presets = list(cfg.get("discord_presets", []) or [])
    new_presets = [p for p in presets if p["name"] != name]
    if len(new_presets) == len(presets):
        raise click.ClickException(f"No preset named {name!r}. Run: wisper config discord-presets list")
    cfg["discord_presets"] = new_presets
    save_config(cfg)
    click.echo(f"Removed preset {name!r}.")
