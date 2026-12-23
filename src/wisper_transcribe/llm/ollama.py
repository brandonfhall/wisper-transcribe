"""Ollama client: the local daemon, or Ollama Cloud with an API key.

``POST /api/chat`` streams one JSON object per line.
"""
from __future__ import annotations

import json
from typing import Optional

from .base import _chat_messages, _parse_json_reply
from .streaming import StreamingClient, StreamLine


class OllamaClient(StreamingClient):
    provider = "ollama"
    label = "Ollama"
    chat_path = "/api/chat"
    not_found_hint = ("Run: `ollama pull {model}` — or pick an installed model "
                      "with `wisper config llm` / the web Config page.")
    connect_hint = "Is the daemon running? Try: `ollama serve`"

    def __init__(self, model: str, endpoint: str = "http://localhost:11434",
                 temperature: float = 0.2, timeout: float = 30.0,
                 api_key: Optional[str] = None):
        super().__init__(model, endpoint, temperature, timeout)
        self.api_key = api_key   # set for ollama-cloud direct calls; None for local daemon

    def _read_line(self, line: str) -> Optional[StreamLine]:
        try:
            chunk = json.loads(line)
        except json.JSONDecodeError:
            return None
        return StreamLine(
            token=(chunk.get("message") or {}).get("content", ""),
            error=chunk.get("error"),
            cut_off=chunk.get("done_reason") == "length",
            finished=bool(chunk.get("done")),
        )

    def _chat(self, system: str, user: str, **extra) -> str:
        payload = {
            "model": self.model,
            "options": {"temperature": self.temperature},
            "messages": _chat_messages(system, user),
            **extra,
        }
        return self._retry_on_empty(lambda: self._post_chat(payload))

    def complete(self, system: str, user: str) -> str:
        return self._chat(system, user)

    def complete_json(self, system: str, user: str, schema: dict) -> dict:
        # Newer versions hold the reply to a schema; "json" is any JSON.
        return _parse_json_reply(self.label, self._chat(system, user, format=schema or "json"))
