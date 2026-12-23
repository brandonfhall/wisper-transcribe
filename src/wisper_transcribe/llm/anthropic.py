"""Anthropic Claude client.

Uses the Messages API. JSON replies use structured outputs
(``output_config.format``), which every current Claude model accepts; several
of them refuse a forced tool call.
"""
from __future__ import annotations

from typing import Any

from .base import LLMClient, _cut_off_error, _parse_json_reply, _run_cancellable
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


def _strict_schema(schema: dict) -> dict:
    """``schema`` with every property required.

    Claude may leave out an optional property even when it has a value for it,
    so an optional one becomes required: an array can be empty, and anything
    else can be null (see :func:`_without_nulls`). Newer models can also end an
    array early when its items finish with free text, so an item never ends
    with a property that was optional.
    """
    if schema.get("type") == "array":
        items = _strict_schema(schema["items"])
        names = list(items.get("properties", {}))
        if len(names) > 1 and names[-1] not in schema["items"].get("required", []):
            names[-2:] = names[:-3:-1]
            items["properties"] = {name: items["properties"][name] for name in names}
            items["required"] = names
        return {**schema, "items": items}
    if schema.get("type") != "object":
        return schema
    required = schema.get("required", [])
    properties = {}
    for name, value in schema.get("properties", {}).items():
        value = _strict_schema(value)
        if name not in required and value.get("type") != "array":
            value = {**value, "type": [value["type"], "null"]}
        properties[name] = value
    return {**schema, "properties": properties, "required": list(properties),
            "additionalProperties": False}


def _without_nulls(value: Any) -> Any:
    """Drop null properties, so a caller sees a missing value as missing."""
    if isinstance(value, dict):
        return {k: _without_nulls(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_without_nulls(v) for v in value]
    return value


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

    def _create(self, system: str, user: str, **extra) -> str:
        """The text of one Messages call. No ``temperature``: Claude 4.7 and later reject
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
        except TypeError as exc:   # an SDK without output_config
            raise LLMUnavailableError(
                "The installed anthropic SDK is too old. "
                "Run: pip install --upgrade 'wisper-transcribe[llm-anthropic]'"
            ) from exc
        stop = getattr(msg, "stop_reason", None)
        if stop in ("max_tokens", "model_context_window_exceeded"):
            raise _cut_off_error("Anthropic", self.model)
        if stop == "refusal":
            raise LLMResponseError(f"The Anthropic model {self.model!r} declined this request.")
        if stop == "schema_enforcement_failed":
            raise LLMResponseError(
                f"The Anthropic model {self.model!r} didn't return the expected format. Try again.")
        return "".join(getattr(block, "text", None) or "" for block in msg.content)

    def complete(self, system: str, user: str) -> str:
        return self._create(system, user)

    def complete_json(self, system: str, user: str, schema: dict) -> dict:
        reply = self._create(system, user, output_config={
            "format": {"type": "json_schema", "schema": _strict_schema(schema)}})
        return _without_nulls(_parse_json_reply("Anthropic", reply))
