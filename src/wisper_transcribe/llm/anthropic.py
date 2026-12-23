"""Anthropic Claude client.

Uses the Messages API. For JSON output, uses tool-use with a forced tool, so
the reply is held to the schema.
"""
from __future__ import annotations

import json

from .base import LLMClient, _cut_off_error, _run_cancellable
from .errors import LLMResponseError, LLMUnavailableError


def _load_sdk():
    try:
        import anthropic
    except ImportError as exc:
        raise LLMUnavailableError(
            "anthropic SDK not installed. "
            "Run: pip install 'wisper-transcribe[llm-anthropic]'"
        ) from exc
    return anthropic


# Covers thinking and text together. The SDK refuses more than 21,333 without
# streaming.
_MAX_TOKENS = 20_000


class AnthropicClient(LLMClient):
    provider = "anthropic"

    def __init__(self, model: str, api_key: str, temperature: float = 0.2,
                 max_tokens: int = _MAX_TOKENS):
        self.model = model
        # Kept for the common interface; never sent (see _create).
        self.temperature = temperature
        self.max_tokens = max_tokens
        sdk = _load_sdk()
        self._client = sdk.Anthropic(api_key=api_key)
        self._errors = (sdk.APIError, sdk.APIConnectionError)

    def _create(self, system: str, user: str, **extra):
        """One Messages call. No ``temperature``: Claude 4.7 and later reject
        any value but the default."""
        try:
            msg = _run_cancellable(lambda: self._client.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
                **extra,
            ))
        except self._errors as exc:
            raise LLMUnavailableError(f"Anthropic API error: {exc}") from exc
        if getattr(msg, "stop_reason", None) in ("max_tokens", "model_context_window_exceeded"):
            raise _cut_off_error("Anthropic", self.model)
        return msg

    def complete(self, system: str, user: str) -> str:
        msg = self._create(system, user)

        # Text blocks are the default for non-tool-use responses.
        parts = []
        for block in msg.content:
            text = getattr(block, "text", None)
            if text:
                parts.append(text)
        return "".join(parts)

    def complete_json(self, system: str, user: str, schema: dict) -> dict:
        tool = {
            "name": "respond",
            "description": "Return the structured response.",
            "input_schema": schema,
        }
        msg = self._create(system, user, tools=[tool],
                           tool_choice={"type": "tool", "name": "respond"})

        for block in msg.content:
            if getattr(block, "type", None) == "tool_use" and getattr(block, "name", "") == "respond":
                data = getattr(block, "input", None)
                if isinstance(data, dict):
                    return data
                if isinstance(data, str):
                    try:
                        return json.loads(data)
                    except json.JSONDecodeError as exc:
                        raise LLMResponseError(
                            f"Anthropic tool_use input did not parse: {exc}"
                        ) from exc
        raise LLMResponseError(
            "Anthropic response did not include the expected tool_use block."
        )
