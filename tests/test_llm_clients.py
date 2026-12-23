"""Tests for the LLM client layer.

The SDKs (anthropic, openai, google-genai) are not required by the core
install, so tests mock them out via sys.modules injection. The Ollama client
mocks httpx directly.
"""
from __future__ import annotations

import json
import sys
import threading
import types
from unittest.mock import MagicMock, patch

import pytest

from wisper_transcribe.llm.errors import LLMResponseError, LLMUnavailableError


# ---------------------------------------------------------------------------
# _strip_json_fence helper
# ---------------------------------------------------------------------------

def test_strip_json_fence_clean_json():
    from wisper_transcribe.llm.base import _strip_json_fence
    assert _strip_json_fence('{"a": 1}') == '{"a": 1}'


def test_strip_json_fence_with_json_tag():
    from wisper_transcribe.llm.base import _strip_json_fence
    assert _strip_json_fence('```json\n{"a": 1}\n```') == '{"a": 1}'


def test_strip_json_fence_without_tag():
    from wisper_transcribe.llm.base import _strip_json_fence
    assert _strip_json_fence('```\n{"a": 1}\n```') == '{"a": 1}'


def test_strip_json_fence_multiline():
    from wisper_transcribe.llm.base import _strip_json_fence
    raw = '```json\n{\n  "summary": "hello",\n  "loot": []\n}\n```'
    result = _strip_json_fence(raw)
    assert result.startswith("{") and result.endswith("}")


def test_strip_json_fence_not_a_fence():
    from wisper_transcribe.llm.base import _strip_json_fence
    assert _strip_json_fence("not json at all") == "not json at all"


# ---------------------------------------------------------------------------
# get_client factory
# ---------------------------------------------------------------------------

def test_get_client_unknown_provider():
    from wisper_transcribe.llm import get_client

    with pytest.raises(ValueError, match="Unknown LLM provider"):
        get_client("nope", config={})


def test_get_client_ollama_no_key_required(tmp_path, monkeypatch):
    from wisper_transcribe.llm import get_client

    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    client = get_client("ollama", config={
        "llm_provider": "ollama",
        "llm_model": "llama3.1:8b",
        "llm_endpoint": "http://localhost:11434",
        "llm_temperature": 0.3,
    })
    assert client.provider == "ollama"
    assert client.model == "llama3.1:8b"
    assert client.temperature == 0.3


def test_get_client_anthropic_missing_key(tmp_path, monkeypatch):
    from wisper_transcribe.llm import get_client

    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(LLMUnavailableError, match="No API key"):
        get_client("anthropic", config={
            "llm_provider": "anthropic",
            "llm_model": "claude-sonnet-4-6",
            "anthropic_api_key": "",
        })


# ---------------------------------------------------------------------------
# OllamaClient
# ---------------------------------------------------------------------------

def _fake_stream_context(chunks: list[dict], raise_on_enter: Exception | None = None,
                         raise_on_read: Exception | None = None):
    """Build a mock ``httpx.stream()`` context manager.

    ``chunks`` is a list of dicts that will be JSON-serialised and yielded as
    lines by ``resp.iter_lines()``.  Set ``raise_on_enter`` to an
    ``httpx.HTTPError`` subclass instance to simulate a connection failure, or
    ``raise_on_read`` to simulate a timeout while reading chunks.
    """

    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    if raise_on_read is not None:
        def _lines():
            raise raise_on_read
            yield  # pragma: no cover — makes this a generator
        resp.iter_lines.side_effect = _lines
    else:
        resp.iter_lines.return_value = iter(json.dumps(c) for c in chunks)

    cm = MagicMock()
    if raise_on_enter is not None:
        cm.__enter__ = MagicMock(side_effect=raise_on_enter)
    else:
        cm.__enter__ = MagicMock(return_value=resp)
    cm.__exit__ = MagicMock(return_value=False)
    return cm


def _ollama_chunks(content: str) -> list[dict]:
    """Turn a content string into a minimal list of streaming chunks."""
    return [
        {"message": {"role": "assistant", "content": content}, "done": False},
        {"message": {"role": "assistant", "content": ""}, "done": True},
    ]


def test_ollama_complete_ok():
    from wisper_transcribe.llm.ollama import OllamaClient

    client = OllamaClient(model="llama3.1:8b")
    fake_cm = _fake_stream_context(_ollama_chunks("hi there"))
    with patch("httpx.stream", return_value=fake_cm) as mock_stream:
        result = client.complete("sys", "user msg")
    assert result == "hi there"
    _, kwargs = mock_stream.call_args
    assert kwargs["json"]["model"] == "llama3.1:8b"
    assert kwargs["json"]["messages"][0]["role"] == "system"
    assert kwargs["json"]["stream"] is True


def test_ollama_complete_json_ok():
    from wisper_transcribe.llm.ollama import OllamaClient

    client = OllamaClient(model="llama3.1:8b")
    payload = json.dumps({"changes": [{"original": "a", "corrected": "b"}]})
    fake_cm = _fake_stream_context(_ollama_chunks(payload))
    with patch("httpx.stream", return_value=fake_cm):
        data = client.complete_json("sys", "user",
                                    {"type": "object", "properties": {"changes": {"type": "array"}}})
    assert data == {"changes": [{"original": "a", "corrected": "b"}]}


def test_ollama_connect_error_mentions_daemon():
    from wisper_transcribe.llm.ollama import OllamaClient
    import httpx

    client = OllamaClient(model="llama3.1:8b")
    fake_cm = _fake_stream_context([], raise_on_enter=httpx.ConnectError("refused"))
    with patch("httpx.stream", return_value=fake_cm):
        with pytest.raises(LLMUnavailableError, match="Cannot connect to Ollama"):
            client.complete("sys", "user")


def test_ollama_404_raises_model_not_found():
    from wisper_transcribe.llm.ollama import OllamaClient
    import httpx

    client = OllamaClient(model="nosuchmodel:7b")
    req = httpx.Request("POST", "http://localhost:11434/api/chat")
    fake_resp = httpx.Response(404, request=req)
    status_exc = httpx.HTTPStatusError("404 Not Found", request=req, response=fake_resp)

    resp = MagicMock()
    resp.raise_for_status = MagicMock(side_effect=status_exc)
    resp.iter_lines.return_value = iter([])
    cm = MagicMock()
    cm.__enter__ = MagicMock(return_value=resp)
    cm.__exit__ = MagicMock(return_value=False)

    with patch("httpx.stream", return_value=cm):
        with pytest.raises(LLMUnavailableError, match="not found in Ollama"):
            client.complete("sys", "user")


def test_ollama_non404_http_status_raises_generic():
    """A non-404 HTTP error (e.g. 500) raises LLMUnavailableError with a generic message."""
    from wisper_transcribe.llm.ollama import OllamaClient
    import httpx

    client = OllamaClient(model="llama3.1:8b")
    req = httpx.Request("POST", "http://localhost:11434/api/chat")
    fake_resp = httpx.Response(500, request=req)
    status_exc = httpx.HTTPStatusError("500 Internal Server Error", request=req, response=fake_resp)

    resp = MagicMock()
    resp.raise_for_status = MagicMock(side_effect=status_exc)
    resp.iter_lines.return_value = iter([])
    cm = MagicMock()
    cm.__enter__ = MagicMock(return_value=resp)
    cm.__exit__ = MagicMock(return_value=False)

    with patch("httpx.stream", return_value=cm):
        with pytest.raises(LLMUnavailableError, match="Ollama request failed"):
            client.complete("sys", "user")


def test_ollama_stream_uses_idle_read_timeout():
    """The stream timeout must set read to the shared idle constant, not None."""
    from wisper_transcribe.llm.base import _STREAM_IDLE_TIMEOUT
    from wisper_transcribe.llm.ollama import OllamaClient

    client = OllamaClient(model="llama3.1:8b")
    fake_cm = _fake_stream_context(_ollama_chunks("hi"))
    with patch("httpx.stream", return_value=fake_cm) as mock_stream:
        client.complete("sys", "user")

    timeout = mock_stream.call_args.kwargs["timeout"]
    assert timeout.read == _STREAM_IDLE_TIMEOUT
    assert timeout.connect == client.timeout


def test_ollama_read_timeout_raises_unavailable():
    """A stalled stream (httpx.ReadTimeout) becomes LLMUnavailableError naming the model."""
    import httpx
    from wisper_transcribe.llm.ollama import OllamaClient

    client = OllamaClient(model="deepseek-v4.1-flash")
    fake_cm = _fake_stream_context([], raise_on_read=httpx.ReadTimeout("timed out"))
    with patch("httpx.stream", return_value=fake_cm):
        with pytest.raises(LLMUnavailableError, match="deepseek-v4.1-flash"):
            client.complete("sys", "user")


def test_ollama_cloud_inherits_idle_read_timeout():
    """OllamaCloudClient inherits the streaming idle read timeout."""
    from wisper_transcribe.llm.base import _STREAM_IDLE_TIMEOUT
    from wisper_transcribe.llm.ollama_cloud import OllamaCloudClient

    client = OllamaCloudClient(model="gpt-oss:120b", api_key="secret-token")
    fake_cm = _fake_stream_context(_ollama_chunks("ok"))
    with patch("httpx.stream", return_value=fake_cm) as mock_stream:
        client.complete("sys", "user")

    assert mock_stream.call_args.kwargs["timeout"].read == _STREAM_IDLE_TIMEOUT


def test_ollama_cloud_read_timeout_raises_unavailable():
    """A stalled Ollama Cloud stream maps to LLMUnavailableError like the local client."""
    import httpx
    from wisper_transcribe.llm.ollama_cloud import OllamaCloudClient

    client = OllamaCloudClient(model="deepseek-v4.1-flash", api_key="secret-token")
    fake_cm = _fake_stream_context([], raise_on_read=httpx.ReadTimeout("timed out"))
    with patch("httpx.stream", return_value=fake_cm):
        with pytest.raises(LLMUnavailableError, match="deepseek-v4.1-flash"):
            client.complete("sys", "user")


def test_ollama_cloud_client_requires_api_key():
    """OllamaCloudClient refuses to instantiate without a key."""
    from wisper_transcribe.llm.ollama_cloud import OllamaCloudClient

    with pytest.raises(LLMUnavailableError, match="API key"):
        OllamaCloudClient(model="gpt-oss:120b", api_key="")


def test_ollama_cloud_client_sends_authorization_header():
    """A request from OllamaCloudClient must include the Bearer token."""
    from wisper_transcribe.llm.ollama_cloud import OllamaCloudClient

    client = OllamaCloudClient(model="gpt-oss:120b", api_key="secret-token")
    fake_cm = _fake_stream_context(_ollama_chunks("ok"))
    with patch("httpx.stream", return_value=fake_cm) as mock_stream:
        client.complete("sys", "user")

    _, kwargs = mock_stream.call_args
    assert kwargs["headers"] == {"Authorization": "Bearer secret-token"}
    # And the default endpoint must be ollama.com, not localhost
    assert client.endpoint == "https://ollama.com"


def test_get_client_ollama_cloud(tmp_path, monkeypatch):
    """Factory returns an OllamaCloudClient when provider is `ollama-cloud` and key is set."""
    from wisper_transcribe.llm import get_client
    from wisper_transcribe.llm.ollama_cloud import OllamaCloudClient

    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OLLAMA_API_KEY", "env-token")
    client = get_client("ollama-cloud", config={
        "llm_provider": "ollama-cloud",
        "llm_model": "gpt-oss:120b",
        "llm_temperature": 0.4,
    })
    assert isinstance(client, OllamaCloudClient)
    assert client.provider == "ollama-cloud"
    assert client.api_key == "env-token"
    assert client.endpoint == "https://ollama.com"


def test_get_client_ollama_cloud_missing_key(tmp_path, monkeypatch):
    """Factory raises if no API key is found in env or config."""
    from wisper_transcribe.llm import get_client

    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    with pytest.raises(LLMUnavailableError, match="No API key"):
        get_client("ollama-cloud", config={
            "llm_provider": "ollama-cloud",
            "llm_model": "gpt-oss:120b",
            "ollama_cloud_api_key": "",
        })


def test_ollama_local_client_omits_authorization_header():
    """The bare OllamaClient (no api_key) must NOT send an Authorization header."""
    from wisper_transcribe.llm.ollama import OllamaClient

    client = OllamaClient(model="llama3.1:8b")  # no api_key
    fake_cm = _fake_stream_context(_ollama_chunks("ok"))
    with patch("httpx.stream", return_value=fake_cm) as mock_stream:
        client.complete("sys", "user")

    _, kwargs = mock_stream.call_args
    assert kwargs["headers"] is None


def test_ollama_complete_json_strips_code_fence():
    from wisper_transcribe.llm.ollama import OllamaClient

    client = OllamaClient(model="llama3.1:8b")
    fenced = '```json\n{"changes": []}\n```'
    fake_cm = _fake_stream_context(_ollama_chunks(fenced))
    with patch("httpx.stream", return_value=fake_cm):
        data = client.complete_json("sys", "user", {"type": "object"})
    assert data == {"changes": []}


def test_ollama_bad_json_raises_response_error():
    from wisper_transcribe.llm.ollama import OllamaClient

    client = OllamaClient(model="llama3.1:8b")
    fake_cm = _fake_stream_context(_ollama_chunks("not valid json"))
    with patch("httpx.stream", return_value=fake_cm):
        with pytest.raises(LLMResponseError, match="did not parse"):
            client.complete_json("sys", "user", {"type": "object"})


# ---------------------------------------------------------------------------
# OllamaClient retry on empty content
# ---------------------------------------------------------------------------

def test_ollama_complete_retries_an_empty_response():
    """A reasoning model that returns no content is retried, then succeeds."""
    from wisper_transcribe.llm.ollama import OllamaClient

    client = OllamaClient(model="gpt-oss:20b")
    empty = _fake_stream_context(_ollama_chunks(""))
    content = _fake_stream_context(_ollama_chunks("finally"))
    with patch("httpx.stream", side_effect=[empty, content]) as mock_stream, \
         patch("time.sleep"):
        result = client.complete("sys", "user")

    assert result == "finally"
    assert mock_stream.call_count == 2


def test_ollama_complete_empty_exhausts_retries():
    """Three empty responses raise LLMResponseError and make exactly 3 calls."""
    from wisper_transcribe.llm.ollama import OllamaClient

    client = OllamaClient(model="gpt-oss:20b")
    empties = [_fake_stream_context(_ollama_chunks("")) for _ in range(3)]
    with patch("httpx.stream", side_effect=empties) as mock_stream, \
         patch("time.sleep") as mock_sleep, \
         patch("wisper_transcribe.progress.log") as mock_write:
        with pytest.raises(LLMResponseError, match="empty response"):
            client.complete("sys", "user")

    assert mock_stream.call_count == 3
    assert [c.args[0] for c in mock_sleep.call_args_list] == [5.0, 10.0]
    assert [c.args[0] for c in mock_write.call_args_list] == [
        "  LLM returned an empty response; retrying (1/2)…",
        "  LLM returned an empty response; retrying (2/2)…",
    ]


def test_ollama_complete_non_empty_does_not_retry():
    from wisper_transcribe.llm.ollama import OllamaClient

    client = OllamaClient(model="llama3.1:8b")
    fake_cm = _fake_stream_context(_ollama_chunks("hi"))
    with patch("httpx.stream", return_value=fake_cm) as mock_stream:
        assert client.complete("sys", "user") == "hi"

    assert mock_stream.call_count == 1


def test_ollama_stream_error_field_raises_unavailable():
    """A streamed `error` field fails immediately, with no retry."""
    from wisper_transcribe.llm.ollama import OllamaClient

    client = OllamaClient(model="llama3.1:8b")
    fake_cm = _fake_stream_context(
        [{"error": "model requires a subscription"}]
    )
    with patch("httpx.stream", return_value=fake_cm) as mock_stream:
        with pytest.raises(LLMUnavailableError, match="requires a subscription"):
            client.complete("sys", "user")

    assert mock_stream.call_count == 1


def test_ollama_complete_json_parses_a_fence_from_the_retry():
    from wisper_transcribe.llm.ollama import OllamaClient

    client = OllamaClient(model="gpt-oss:20b")
    empty = _fake_stream_context(_ollama_chunks(""))
    fenced = _fake_stream_context(_ollama_chunks('```json\n{"changes": []}\n```'))
    with patch("httpx.stream", side_effect=[empty, fenced]) as mock_stream, \
         patch("time.sleep"):
        data = client.complete_json("sys", "user", {"type": "object"})

    assert data == {"changes": []}
    assert mock_stream.call_count == 2


def test_ollama_complete_json_bad_json_does_not_retry():
    """Non-empty unparseable JSON raises at once (empty-only retry)."""
    from wisper_transcribe.llm.ollama import OllamaClient

    client = OllamaClient(model="llama3.1:8b")
    fake_cm = _fake_stream_context(_ollama_chunks("not valid json"))
    with patch("httpx.stream", return_value=fake_cm) as mock_stream:
        with pytest.raises(LLMResponseError, match="did not parse"):
            client.complete_json("sys", "user", {"type": "object"})

    assert mock_stream.call_count == 1


# ---------------------------------------------------------------------------
# AnthropicClient (mocked SDK)
# ---------------------------------------------------------------------------

def _install_fake_anthropic(monkeypatch):
    """Install a fake `anthropic` module into sys.modules for lazy imports."""
    fake = types.ModuleType("anthropic")

    class _APIError(Exception):
        pass

    class _APIConnectionError(_APIError):
        pass

    class _Anthropic:
        def __init__(self, api_key):
            self.api_key = api_key
            self.messages = MagicMock()

    fake.Anthropic = _Anthropic
    fake.APIError = _APIError
    fake.APIConnectionError = _APIConnectionError
    monkeypatch.setitem(sys.modules, "anthropic", fake)
    return fake


def _fake_text_msg(text: str):
    block = MagicMock()
    block.text = text
    block.type = "text"
    msg = MagicMock()
    msg.content = [block]
    return msg


def test_anthropic_complete_joins_text_blocks(monkeypatch):
    _install_fake_anthropic(monkeypatch)
    from wisper_transcribe.llm.anthropic import AnthropicClient

    client = AnthropicClient(model="claude-sonnet-4-6", api_key="sk-test")
    client._client.messages.create.return_value = _fake_text_msg("hello world")
    out = client.complete("sys", "user")
    assert out == "hello world"


def test_anthropic_json_uses_structured_outputs_not_a_forced_tool(monkeypatch):
    """Several Claude models answer 400 to a forced tool call."""
    client, call, _cut = _cloud(monkeypatch, "anthropic")
    call.return_value = _fake_text_msg('{"changes": [{"original": "Kira", "reason": null}]}')
    out = client.complete_json("sys", "user", {"type": "object", "properties": {}})
    assert out == {"changes": [{"original": "Kira"}]}   # null means missing
    sent = call.call_args.kwargs
    assert sent["output_config"]["format"]["type"] == "json_schema"
    assert not {"tools", "tool_choice"} & set(sent)


def test_every_schema_meets_claudes_rules():
    """All properties required, at most 16 that may be null, and no
    optional text at the end of an item, and the app's own schema left alone."""
    import copy

    from wisper_transcribe.llm.anthropic import _strict_schema
    from wisper_transcribe.refine import _UNKNOWN_SCHEMA, _VOCAB_SCHEMA
    from wisper_transcribe.summarize import _SUMMARY_SCHEMA

    def objects(node):
        if node.get("type") == "object":
            yield node
            for child in node["properties"].values():
                yield from objects(child)
        elif node.get("type") == "array":
            yield from objects(node["items"])

    for schema in (_VOCAB_SCHEMA, _UNKNOWN_SCHEMA, _SUMMARY_SCHEMA):
        before = copy.deepcopy(schema)
        strict = _strict_schema(schema)
        assert schema == before
        nullable = 0
        for new, old in zip(objects(strict), objects(schema)):
            assert new["required"] == list(new["properties"])
            assert set(new["properties"]) == set(old["properties"])
            assert new["additionalProperties"] is False
            nullable += sum(isinstance(p["type"], list) for p in new["properties"].values())
        assert nullable <= 16

    summary = _strict_schema(_SUMMARY_SCHEMA)["properties"]
    assert summary["loot"]["type"] == "array"   # may be empty, so never null
    assert summary["session_title"]["type"] == ["string", "null"]
    assert list(summary["npcs"]["items"]["properties"])[-1] != "description"
    assert _strict_schema(_VOCAB_SCHEMA)["properties"]["changes"]["items"]["required"] == [
        "original", "reason", "corrected"]


@pytest.mark.parametrize("stop", ["refusal", "schema_enforcement_failed"])
def test_anthropic_stopping_without_an_answer_is_an_error(monkeypatch, stop):
    client, call, _cut = _cloud(monkeypatch, "anthropic")
    call.return_value = _fake_text_msg('{"summary": "par')
    call.return_value.stop_reason = stop
    with pytest.raises(LLMResponseError):
        client.complete("sys", "user")
    with pytest.raises(LLMResponseError):
        client.complete_json("sys", "user", {"type": "object"})


def test_an_old_anthropic_sdk_says_to_update(monkeypatch):
    client, call, _cut = _cloud(monkeypatch, "anthropic")
    call.side_effect = TypeError("create() got an unexpected keyword argument 'output_config'")
    with pytest.raises(LLMUnavailableError, match="too old"):
        client.complete_json("sys", "user", {"type": "object"})


def test_anthropic_api_error_raises_unavailable(monkeypatch):
    fake = _install_fake_anthropic(monkeypatch)
    from wisper_transcribe.llm.anthropic import AnthropicClient

    client = AnthropicClient(model="claude-sonnet-4-6", api_key="sk-test")
    client._client.messages.create.side_effect = fake.APIError("500")
    with pytest.raises(LLMUnavailableError, match="Anthropic API error"):
        client.complete("sys", "user")


def test_anthropic_missing_sdk_raises_unavailable(monkeypatch):
    # Force ImportError at the lazy SDK loader
    monkeypatch.setitem(sys.modules, "anthropic", None)
    from wisper_transcribe.llm.anthropic import AnthropicClient

    with pytest.raises(LLMUnavailableError, match="anthropic SDK not installed"):
        AnthropicClient(model="x", api_key="y")


# ---------------------------------------------------------------------------
# OpenAIClient (mocked SDK)
# ---------------------------------------------------------------------------

def _install_fake_openai(monkeypatch):
    fake = types.ModuleType("openai")

    class _APIError(Exception):
        pass

    class _APIConnectionError(_APIError):
        pass

    class _OpenAI:
        def __init__(self, api_key):
            self.api_key = api_key
            self.chat = MagicMock()
            self.chat.completions = MagicMock()

    fake.OpenAI = _OpenAI
    fake.APIError = _APIError
    fake.APIConnectionError = _APIConnectionError
    monkeypatch.setitem(sys.modules, "openai", fake)
    return fake


def _fake_chat_completion(content: str):
    choice = MagicMock()
    choice.message.content = content
    completion = MagicMock()
    completion.choices = [choice]
    return completion


def test_openai_complete_ok(monkeypatch):
    _install_fake_openai(monkeypatch)
    from wisper_transcribe.llm.openai import OpenAIClient

    client = OpenAIClient(model="gpt-4o-mini", api_key="sk-test")
    client._client.chat.completions.create.return_value = _fake_chat_completion("hello")
    assert client.complete("sys", "user") == "hello"


def test_openai_complete_json_parses(monkeypatch):
    _install_fake_openai(monkeypatch)
    from wisper_transcribe.llm.openai import OpenAIClient

    client = OpenAIClient(model="gpt-4o-mini", api_key="sk-test")
    client._client.chat.completions.create.return_value = _fake_chat_completion(
        json.dumps({"changes": []})
    )
    assert client.complete_json("sys", "user", {"type": "object"}) == {"changes": []}


def test_openai_complete_json_strips_code_fence(monkeypatch):
    _install_fake_openai(monkeypatch)
    from wisper_transcribe.llm.openai import OpenAIClient

    client = OpenAIClient(model="gpt-4o-mini", api_key="sk-test")
    client._client.chat.completions.create.return_value = _fake_chat_completion(
        '```json\n{"changes": []}\n```'
    )
    assert client.complete_json("sys", "user", {"type": "object"}) == {"changes": []}


def test_openai_bad_json_raises(monkeypatch):
    _install_fake_openai(monkeypatch)
    from wisper_transcribe.llm.openai import OpenAIClient

    client = OpenAIClient(model="gpt-4o-mini", api_key="sk-test")
    client._client.chat.completions.create.return_value = _fake_chat_completion("not json")
    with pytest.raises(LLMResponseError):
        client.complete_json("sys", "user", {"type": "object"})


# ---------------------------------------------------------------------------
# GoogleClient (mocked SDK)
# ---------------------------------------------------------------------------

def _install_fake_google(monkeypatch):
    # google.genai namespace
    google_pkg = types.ModuleType("google")
    google_pkg.__path__ = []  # make it a package
    genai = types.ModuleType("google.genai")
    types_mod = types.ModuleType("google.genai.types")

    class _GenerateContentConfig:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    types_mod.GenerateContentConfig = _GenerateContentConfig

    class _Client:
        def __init__(self, api_key):
            self.api_key = api_key
            self.models = MagicMock()

    genai.Client = _Client
    genai.types = types_mod
    google_pkg.genai = genai
    monkeypatch.setitem(sys.modules, "google", google_pkg)
    monkeypatch.setitem(sys.modules, "google.genai", genai)
    monkeypatch.setitem(sys.modules, "google.genai.types", types_mod)
    return genai


def test_google_complete_ok(monkeypatch):
    _install_fake_google(monkeypatch)
    from wisper_transcribe.llm.google import GoogleClient

    client = GoogleClient(model="gemini-1.5-flash", api_key="k")
    resp = MagicMock()
    resp.text = "session recap"
    client._client.models.generate_content.return_value = resp
    assert client.complete("sys", "user") == "session recap"


def test_google_complete_json_parses(monkeypatch):
    _install_fake_google(monkeypatch)
    from wisper_transcribe.llm.google import GoogleClient

    client = GoogleClient(model="gemini-1.5-flash", api_key="k")
    resp = MagicMock()
    resp.text = json.dumps({"summary": "ok"})
    client._client.models.generate_content.return_value = resp
    out = client.complete_json("sys", "user", {"type": "object"})
    assert out == {"summary": "ok"}


def test_google_complete_json_strips_code_fence(monkeypatch):
    _install_fake_google(monkeypatch)
    from wisper_transcribe.llm.google import GoogleClient

    client = GoogleClient(model="gemini-1.5-flash", api_key="k")
    resp = MagicMock()
    resp.text = '```json\n{"summary": "ok"}\n```'
    client._client.models.generate_content.return_value = resp
    assert client.complete_json("sys", "user", {"type": "object"}) == {"summary": "ok"}


def test_google_generate_error_raises_unavailable(monkeypatch):
    _install_fake_google(monkeypatch)
    from wisper_transcribe.llm.google import GoogleClient

    client = GoogleClient(model="gemini-1.5-flash", api_key="k")
    client._client.models.generate_content.side_effect = RuntimeError("boom")
    with pytest.raises(LLMUnavailableError, match="Google API error"):
        client.complete("sys", "user")


# ---------------------------------------------------------------------------
# OllamaClient cancellation via the thread-local cancel scope
# ---------------------------------------------------------------------------

def _blocking_stream_context(started: threading.Event, release: threading.Event):
    """A stream whose iteration blocks until ``release`` is set.

    ``started`` is set once the reader is inside the stream, so a test can
    cancel after the read is genuinely blocked.
    """
    import json as _json

    resp = MagicMock()
    resp.raise_for_status = MagicMock()

    def _lines():
        started.set()
        release.wait(5)
        yield _json.dumps({"message": {"content": "late"}, "done": True})

    resp.iter_lines.side_effect = _lines
    cm = MagicMock()
    cm.__enter__ = MagicMock(return_value=resp)
    cm.__exit__ = MagicMock(return_value=False)
    return cm


def test_ollama_complete_cancels_a_blocked_stream():
    """Inside a cancel_scope, Stop ends a blocked stream within ~1 s."""
    import threading
    import time

    from wisper_transcribe.llm.cancel import cancel_scope
    from wisper_transcribe.llm.ollama import OllamaClient

    client = OllamaClient(model="llama3.1:8b")
    started, release = threading.Event(), threading.Event()
    fake_cm = _blocking_stream_context(started, release)
    cancel = threading.Event()

    def _cancel_later() -> None:
        started.wait(2)
        cancel.set()

    threading.Thread(target=_cancel_later, daemon=True).start()
    try:
        with patch("httpx.stream", return_value=fake_cm):
            with cancel_scope(cancel):
                began = time.monotonic()
                with pytest.raises(InterruptedError, match="Job cancelled by user"):
                    client.complete("sys", "user")
                assert time.monotonic() - began < 1.0
    finally:
        release.set()


def test_ollama_complete_outside_scope_waits_for_the_stream():
    """With no scope the caller simply waits for the reader thread to finish."""
    import threading

    from wisper_transcribe.llm.ollama import OllamaClient

    client = OllamaClient(model="llama3.1:8b")
    started, release = threading.Event(), threading.Event()
    fake_cm = _blocking_stream_context(started, release)

    def _release_later() -> None:
        started.wait(2)
        release.set()

    threading.Thread(target=_release_later, daemon=True).start()
    with patch("httpx.stream", return_value=fake_cm):
        assert client.complete("sys", "user") == "late"


def test_ollama_reader_thread_error_propagates_unchanged():
    """An error raised on the reader thread re-raises in the caller as-is."""
    from wisper_transcribe.llm.ollama import OllamaClient

    client = OllamaClient(model="llama3.1:8b")

    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.iter_lines.side_effect = LLMUnavailableError("reader blew up")
    cm = MagicMock()
    cm.__enter__ = MagicMock(return_value=resp)
    cm.__exit__ = MagicMock(return_value=False)

    with patch("httpx.stream", return_value=cm):
        with pytest.raises(LLMUnavailableError, match="reader blew up"):
            client.complete("sys", "user")


# ---------------------------------------------------------------------------
# Cloud clients: cut-off replies, Stop, and request parameters
# ---------------------------------------------------------------------------

def _cloud(monkeypatch, provider):
    """(client, the mocked SDK call, a reply that hit the length limit)."""
    if provider == "anthropic":
        _install_fake_anthropic(monkeypatch)
        from wisper_transcribe.llm.anthropic import AnthropicClient
        client = AnthropicClient(model="m", api_key="k")
        cut = _fake_text_msg("half a jour")
        cut.stop_reason = "max_tokens"
        return client, client._client.messages.create, cut
    if provider == "openai":
        _install_fake_openai(monkeypatch)
        from wisper_transcribe.llm.openai import OpenAIClient
        client = OpenAIClient(model="m", api_key="k")
        cut = _fake_chat_completion("half a jour")
        cut.choices[0].finish_reason = "length"
        return client, client._client.chat.completions.create, cut
    _install_fake_google(monkeypatch)
    from wisper_transcribe.llm.google import GoogleClient
    client = GoogleClient(model="m", api_key="k")
    cut = MagicMock(text="half a jour")
    cut.candidates = [types.SimpleNamespace(
        finish_reason=types.SimpleNamespace(name="MAX_TOKENS"))]
    return client, client._client.models.generate_content, cut


_CLOUD = ["anthropic", "openai", "google"]


@pytest.mark.parametrize("provider", _CLOUD)
def test_a_cut_off_cloud_reply_is_an_error(monkeypatch, provider):
    client, call, cut = _cloud(monkeypatch, provider)
    call.return_value = cut
    with pytest.raises(LLMResponseError, match="cut off"):
        client.complete("sys", "user")
    with pytest.raises(LLMResponseError, match="cut off"):
        client.complete_json("sys", "user", {"type": "object"})


@pytest.mark.parametrize("provider", _CLOUD)
def test_stop_ends_a_blocked_cloud_call_and_prevents_the_next(monkeypatch, provider):
    import threading
    import time

    from wisper_transcribe.llm.cancel import cancel_scope

    client, call, _cut = _cloud(monkeypatch, provider)
    stop, release = threading.Event(), threading.Event()

    def blocked(**_kw):
        stop.set()
        release.wait(10)

    call.side_effect = blocked
    try:
        with cancel_scope(stop):
            started = time.monotonic()
            with pytest.raises(InterruptedError):
                client.complete("sys", "user")
            assert time.monotonic() - started < 5
            with pytest.raises(InterruptedError):
                client.complete("sys", "user")
    finally:
        release.set()
    assert call.call_count == 1


@pytest.mark.parametrize("provider", _CLOUD)
def test_cloud_errors_keep_their_type_inside_a_cancel_scope(monkeypatch, provider):
    import threading

    from wisper_transcribe.llm.cancel import cancel_scope

    client, call, _cut = _cloud(monkeypatch, provider)
    error = {"anthropic": "anthropic", "openai": "openai"}.get(provider)
    call.side_effect = sys.modules[error].APIError("x") if error else RuntimeError("x")
    with cancel_scope(threading.Event()), pytest.raises(LLMUnavailableError):
        client.complete("sys", "user")


def test_anthropic_request_sends_no_temperature(monkeypatch):
    """Claude 4.7 and later answer 400 to a temperature other than 1, and the
    SDK refuses more than 21,333 output tokens without streaming."""
    client, call, _cut = _cloud(monkeypatch, "anthropic")
    call.return_value = _fake_text_msg("ok")
    client.complete("sys", "user")
    assert "temperature" not in call.call_args.kwargs
    assert 4096 < call.call_args.kwargs["max_tokens"] <= 21_333


def test_ollama_cut_off_reply_is_an_error():
    from wisper_transcribe.llm.ollama import OllamaClient

    resp = MagicMock()
    resp.iter_lines.return_value = [
        json.dumps({"message": {"content": "half"}, "done": True, "done_reason": "length"})]
    stream = MagicMock()
    stream.__enter__.return_value = resp
    stream.__exit__.return_value = False
    with patch("httpx.stream", return_value=stream), pytest.raises(LLMResponseError, match="cut off"):
        OllamaClient(model="m").complete("sys", "user")


@pytest.mark.parametrize("provider, saved, expected", [
    ("lmstudio", "http://localhost:11434", "http://localhost:1234"),
    ("ollama", "http://localhost:1234/", "http://localhost:11434"),
    ("lmstudio", "", "http://localhost:1234"),
    ("lmstudio", "http://nas:9000/", "http://nas:9000"),
])
def test_a_local_provider_never_uses_the_other_ones_default(provider, saved, expected):
    from wisper_transcribe.llm import get_client

    client = get_client(provider, config={"llm_model": "m", "llm_endpoint": saved})
    assert client.endpoint == expected
