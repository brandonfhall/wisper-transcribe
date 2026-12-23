"""LM Studio client: a local server with an OpenAI-compatible API.

``POST /v1/chat/completions`` streams server-sent events.
"""
from __future__ import annotations

import json
from typing import Optional

from .base import _chat_messages, _parse_json_reply
from .streaming import StreamingClient, StreamLine


class LMStudioClient(StreamingClient):
    provider = "lmstudio"
    label = "LM Studio"
    chat_path = "/v1/chat/completions"
    not_found_hint = ("Load a model in the LM Studio UI first, then pick it on "
                      "the Config page or run `wisper config llm`.")
    connect_hint = ("Is the local server running? Enable it in LM Studio → "
                    "Developer → Local Server.")

    def __init__(self, model: str, endpoint: str = "http://localhost:1234",
                 temperature: float = 0.2, timeout: float = 30.0):
        super().__init__(model, endpoint, temperature, timeout)

    def _read_line(self, line: str) -> Optional[StreamLine]:
        if not line.startswith("data: ") or line == "data: [DONE]":
            return None
        try:
            chunk = json.loads(line[6:])
        except json.JSONDecodeError:
            return None
        choice = (chunk.get("choices") or [{}])[0]
        reason = choice.get("finish_reason")
        return StreamLine(
            token=(choice.get("delta") or {}).get("content", ""),
            error=chunk.get("error"),
            cut_off=reason == "length",
            finished=reason == "stop",
        )

    def _chat(self, system: str, user: str, **extra) -> str:
        payload = {
            "model": self.model,
            "temperature": self.temperature,
            "messages": _chat_messages(system, user),
            **extra,
        }
        return self._retry_on_empty(lambda: self._post_chat(payload))

    def complete(self, system: str, user: str) -> str:
        return self._chat(system, user)

    def complete_json(self, system: str, user: str, schema: dict) -> dict:
        return _parse_json_reply(self.label, self._chat(
            system, user, response_format={"type": "json_object"}))
