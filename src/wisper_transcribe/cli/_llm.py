"""LLM options and client setup shared by the commands that call an LLM."""
from __future__ import annotations

from typing import Optional

import click



# --provider choices for LLM commands, derived from config.LLM_PROVIDERS.
# Must be defined above its first use: decorators run at import time.
def _llm_provider_choice() -> click.Choice:
    from ..config import LLM_PROVIDERS
    return click.Choice(LLM_PROVIDERS)


_LLM_PROVIDER_CHOICE = _llm_provider_choice()

def _get_llm_client(provider: Optional[str], model: Optional[str],
                    endpoint: Optional[str]):
    """Resolve provider/model/endpoint from CLI flags + config and return a
    client. Wraps LLMUnavailableError into a click.ClickException so the CLI
    exits cleanly with a user-friendly message.
    """
    from ..config import load_config
    from ..llm import get_client
    from ..llm.errors import LLMUnavailableError

    cfg = load_config()
    effective_provider = (provider or cfg.get("llm_provider", "ollama")).strip().lower()
    if model:
        cfg = dict(cfg)
        cfg["llm_model"] = model
    if endpoint and effective_provider in ("ollama", "lmstudio"):
        cfg = dict(cfg)
        cfg["llm_endpoint"] = endpoint

    try:
        return get_client(effective_provider, config=cfg)
    except LLMUnavailableError as exc:
        raise click.ClickException(str(exc))
    except ValueError as exc:
        raise click.ClickException(str(exc))


def _get_ollama_models() -> list[tuple[str, str]]:
    """Return (name, size) pairs for models installed in the local Ollama instance.

    Calls ``ollama list`` via subprocess. Returns an empty list if ollama is
    not on PATH, not running, or exits non-zero — callers fall back to a plain
    text prompt in that case.
    """
    import subprocess
    try:
        result = subprocess.run(
            ["ollama", "list"], capture_output=True, text=True, timeout=5,
        )
    except Exception:
        return []
    if result.returncode != 0:
        return []
    models: list[tuple[str, str]] = []
    for line in result.stdout.strip().splitlines()[1:]:  # skip header row
        parts = line.split()
        if not parts:
            continue
        name = parts[0]
        size = f"{parts[2]} {parts[3]}" if len(parts) >= 4 else ""
        models.append((name, size))
    return models


def _get_lmstudio_models(endpoint: str = "http://localhost:1234") -> list[tuple[str, str]]:
    """Return (id, size) pairs for models loaded in the local LM Studio instance.

    Queries ``GET /v1/models`` via httpx.  Returns an empty list if LM Studio
    is not running or the request fails — callers fall back to a plain text prompt.
    """
    try:
        import httpx
        r = httpx.get(f"{endpoint.rstrip('/')}/v1/models", timeout=3.0)
        r.raise_for_status()
        data = r.json()
        return [(m["id"], "") for m in data.get("data", []) if m.get("id")]
    except Exception:
        return []
