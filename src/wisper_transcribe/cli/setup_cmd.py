"""``wisper setup``."""
from __future__ import annotations

import os
import sys

import click

from .. import config as _config
from . import _llm
from ._root import main


@main.command()
def setup():
    """Guided first-run setup: ffmpeg, HF token, and model pre-download."""

    from ..config import check_ffmpeg, get_device, load_config, save_config

    click.echo("")
    click.echo("wisper-transcribe setup")
    click.echo("=" * 42)

    # ── ffmpeg ────────────────────────────────────────────────────────────────
    click.echo("\n>> Checking ffmpeg...")
    try:
        check_ffmpeg()
        click.echo("   OK  : ffmpeg found")
    except RuntimeError as e:
        click.echo(f"   FAIL: {e}", err=True)
        click.echo("   Run setup.sh (Mac/Linux) or setup.ps1 (Windows) to install it automatically.")
        sys.exit(1)

    # ── Device ────────────────────────────────────────────────────────────────
    click.echo("\n>> Detecting compute device...")
    device = get_device()
    labels = {"cuda": "NVIDIA GPU (CUDA)", "mps": "Apple Silicon GPU (MPS)", "cpu": "CPU"}
    click.echo(f"   OK  : {labels.get(device, device)}")
    if device == "mps":
        from ..transcriber import _is_mlx_available
        if _is_mlx_available():
            click.echo("   Note: transcription uses MLX; diarization and word alignment use MPS")
        else:
            click.echo("   Note: transcription uses CPU (install the [macos] extra for MLX); "
                       "diarization and word alignment use MPS")

    # ── HuggingFace token ─────────────────────────────────────────────────────
    click.echo("\n>> Checking HuggingFace token...")
    config = load_config()
    token = os.environ.get("HUGGINGFACE_TOKEN", "") or config.get("hf_token", "")
    if token:
        click.echo("   OK  : token already configured")
    else:
        click.echo("   A free HuggingFace token is required for speaker diarization.")
        click.echo("   Get one at: https://huggingface.co/settings/tokens")
        click.echo("")
        click.echo("   You must also accept the model license (free, one-time):")
        click.echo(f"     https://huggingface.co/{_config.DIARIZATION_MODEL}")
        click.echo("")
        token = click.prompt("   HuggingFace token", hide_input=True).strip()
        if token:
            config["hf_token"] = token
            save_config(config)
            click.echo("   OK  : token saved")
        else:
            click.echo("   WARN: no token provided — diarization will be skipped on first run")

    # ── Model pre-download ────────────────────────────────────────────────────
    if token:
        click.echo("\n>> Pre-downloading pyannote models (first run only — may take a few minutes)...")
        try:
            from pyannote.audio import Pipeline

            click.echo(f"   Downloading {_config.DIARIZATION_MODEL} ...")
            pipeline = Pipeline.from_pretrained(_config.DIARIZATION_MODEL, token=token)
            del pipeline
            click.echo("   OK  : all models cached — subsequent runs start immediately")
        except Exception as e:
            click.echo(f"   WARN: model download failed: {e}", err=True)
            click.echo("   Models will download automatically on first transcription run.")

    cfg = _config.load_config()
    if _config.forced_alignment_enabled(cfg.get("forced_alignment", "auto"), _config.get_device()):
        click.echo(f"\n>> Pre-downloading the word alignment model ({_config.FORCED_ALIGNMENT_MODEL}, ~1.7 GB)...")
        try:
            from huggingface_hub import snapshot_download

            snapshot_download(_config.FORCED_ALIGNMENT_MODEL)
            click.echo("   OK  : alignment model cached")
        except Exception as e:
            click.echo(f"   WARN: alignment model download failed: {e}", err=True)
            click.echo("   It will download automatically on first transcription run.")

    # ── LLM post-processing (opt-in) ──────────────────────────────────────────
    click.echo("\n>> LLM post-processing (wisper refine / wisper summarize)")
    click.echo("   These commands clean up transcripts and generate campaign notes.")
    click.echo("   The default provider is Ollama (local — no API key required).")
    click.echo("   Cloud providers (Anthropic, OpenAI, Google) need an API key.")
    want_llm = click.confirm("   Configure an LLM provider now?", default=False)
    if want_llm:
        from ..config import LLM_PROVIDERS

        provider = click.prompt(
            f"   Provider [{'/'.join(LLM_PROVIDERS)}]",
            default=config.get("llm_provider", "ollama"),
            show_default=False,
        ).strip().lower()
        if provider not in LLM_PROVIDERS:
            click.echo(f"   WARN: unknown provider {provider!r} — skipping LLM setup", err=True)
        else:
            from ..config import _LLM_DEFAULT_ENDPOINTS, _LLM_DEFAULT_MODELS
            suggested_model = config.get("llm_model", "") or _LLM_DEFAULT_MODELS.get(provider, "")

            if provider in ("ollama", "lmstudio"):
                default_ep = _LLM_DEFAULT_ENDPOINTS.get(provider, "http://localhost:11434")
                endpoint = config.get("llm_endpoint") or default_ep
                endpoint = click.prompt(
                    f"   Endpoint [{endpoint}]", default=endpoint, show_default=False
                ).strip()
                config["llm_endpoint"] = endpoint

                local_models = _llm._get_ollama_models() if provider == "ollama" else _llm._get_lmstudio_models(endpoint)
                if local_models:
                    click.echo("")
                    label = "Ollama" if provider == "ollama" else "LM Studio"
                    click.echo(f"   Installed {label} models:")
                    for i, (name, size) in enumerate(local_models, 1):
                        suffix = f"  ({size})" if size else ""
                        click.echo(f"   {i}. {name}{suffix}")
                    raw = click.prompt(
                        f"   Model — number or name [{suggested_model}]",
                        default=suggested_model, show_default=False,
                    ).strip()
                    model_choice = local_models[int(raw) - 1][0] if (raw.isdigit() and 1 <= int(raw) <= len(local_models)) else raw
                else:
                    model_choice = click.prompt(
                        f"   Model [{suggested_model}]", default=suggested_model, show_default=False
                    ).strip()
            else:
                model_choice = click.prompt(
                    f"   Model [{suggested_model}]", default=suggested_model, show_default=False
                ).strip()

            config["llm_provider"] = provider
            config["llm_model"] = model_choice

            if provider not in ("ollama", "lmstudio"):
                from ..config import _LLM_API_KEY_ENV
                env_name, config_key = _LLM_API_KEY_ENV[provider]
                click.echo(f"\n   Tip: the env var {env_name} always takes precedence if set.")
                click.echo("   Leave blank to set it later via the env var.")
                entered = click.prompt("   API key", default="", show_default=False,
                                       hide_input=True).strip()
                if entered:
                    config[config_key] = entered

            save_config(config)
            click.echo(f"   OK  : LLM config saved ({provider} / {model_choice})")
    else:
        click.echo("   Skipped — run 'wisper config llm' any time to configure this.")

    # ── Done ──────────────────────────────────────────────────────────────────
    click.echo("")
    click.echo("=" * 42)
    click.echo("Setup complete!")
    click.echo("")
    click.echo("Next steps:")
    click.echo("  wisper transcribe <file.mp3> --enroll-speakers")
    click.echo("  wisper refine session.md --dry-run       # optional: LLM vocabulary cleanup")
    click.echo("  wisper summarize session.md              # optional: generate campaign notes")
    click.echo("")
