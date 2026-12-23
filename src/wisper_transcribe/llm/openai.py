"""OpenAI client.

Uses chat.completions with response_format={"type": "json_schema"} for
structured output (OpenAI SDK >=1.50).
"""
from __future__ import annotations

from .base import (
    LLMClient,
    _chat_messages,
    _cut_off_error,
    _parse_json_reply,
    _run_cancellable,
)
from .errors import LLMResponseError, LLMUnavailableError


def _load_sdk():
    try:
        import openai
    except ImportError as exc:
        raise LLMUnavailableError(
            "openai SDK not installed. "
            "Run: pip install 'wisper-transcribe[llm-openai]'"
        ) from exc
    return openai


class OpenAIClient(LLMClient):
    provider = "openai"

    def __init__(self, model: str, api_key: str, temperature: float = 0.2):
        self.model = model
        self.temperature = temperature
        sdk = _load_sdk()
        self._client = sdk.OpenAI(api_key=api_key)
        self._errors = (sdk.APIError, sdk.APIConnectionError)

    def _extract_text(self, completion) -> str:
        if not completion.choices:
            raise LLMResponseError("OpenAI response contained no choices")
        if getattr(completion.choices[0], "finish_reason", None) == "length":
            raise _cut_off_error("OpenAI", self.model)
        content = completion.choices[0].message.content
        if not isinstance(content, str):
            raise LLMResponseError("OpenAI response content was not a string")
        return content

    def _create(self, system: str, user: str, **extra) -> str:
        """One chat completion's text. No output limit is sent, so the model's
        own maximum applies."""
        try:
            completion = _run_cancellable(lambda: self._client.chat.completions.create(
                model=self.model,
                temperature=self.temperature,
                messages=_chat_messages(system, user),
                **extra,
            ))
        except self._errors as exc:
            raise LLMUnavailableError(f"OpenAI API error: {exc}") from exc
        return self._extract_text(completion)

    def complete(self, system: str, user: str) -> str:
        return self._create(system, user)

    def complete_json(self, system: str, user: str, schema: dict) -> dict:
        response_format = {
            "type": "json_schema",
            "json_schema": {
                "name": "response",
                "schema": schema,
                "strict": True,
            },
        }
        return _parse_json_reply("OpenAI", self._create(system, user, response_format=response_format))
