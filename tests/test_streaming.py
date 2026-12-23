"""The stream loop the local servers' clients share."""
from __future__ import annotations

import threading
from unittest.mock import MagicMock, patch

import pytest

from wisper_transcribe.llm.cancel import cancel_scope
from wisper_transcribe.llm.errors import LLMResponseError, LLMUnavailableError
from wisper_transcribe.llm.streaming import StreamingClient, StreamLine


class _Client(StreamingClient):
    provider = label = "Fake"
    chat_path = "/chat"
    not_found_hint = "Get {model}."
    connect_hint = "Start it."

    def _read_line(self, line):
        return {"skip": None, "END": StreamLine(finished=True), "CUT": StreamLine(cut_off=True),
                "BAD": StreamLine(error="out of memory")}.get(line, StreamLine(token=line))

    def complete(self, system, user):
        return self._post_chat({"q": user})

    def complete_json(self, system, user, schema):
        raise NotImplementedError


def _stream(lines=(), error=None):
    cm = MagicMock()
    cm.__exit__.return_value = False
    cm.__enter__.return_value.iter_lines.return_value = iter(lines)
    if error is not None:
        cm.__enter__.side_effect = error
    return patch("httpx.stream", return_value=cm)


def _client(**kwargs):
    return _Client("m1", "http://localhost:9/", **kwargs)


def test_tokens_are_joined_until_the_finishing_line():
    with _stream(["a", "", "skip", "b", "END", "never read"]) as stream:
        assert _client().complete("", "hi") == "ab"
    assert stream.call_args.args == ("POST", "http://localhost:9/chat")
    assert stream.call_args.kwargs["json"] == {"q": "hi", "stream": True}
    assert stream.call_args.kwargs["headers"] is None


def test_an_api_key_is_sent_as_a_bearer_token():
    client = _client()
    client.api_key = "k"
    with _stream(["END"]) as stream:
        client.complete("", "")
    assert stream.call_args.kwargs["headers"] == {"Authorization": "Bearer k"}


def test_a_cut_off_reply_is_an_error_not_a_short_answer():
    with _stream(["half", "CUT"]), pytest.raises(LLMResponseError):
        _client().complete("", "")


def test_the_servers_own_error_is_reported():
    with _stream(["BAD"]), pytest.raises(LLMUnavailableError, match="Fake.*out of memory"):
        _client().complete("", "")


def test_http_failures_say_what_to_do():
    import httpx

    request = httpx.Request("POST", "http://localhost:9/chat")
    missing = httpx.HTTPStatusError("x", request=request, response=httpx.Response(404, request=request))
    for error, message in ((missing, "Get m1"), (httpx.ConnectError("x"), "Start it"),
                           (httpx.ReadTimeout("x"), "No response from m1"),
                           (httpx.ReadError("reset"), "Fake request failed")):
        with _stream(error=error), pytest.raises(LLMUnavailableError, match=message):
            _client().complete("", "")


def test_stop_returns_while_the_server_is_silent():
    release, stop = threading.Event(), threading.Event()

    def silent():
        stop.set()
        release.wait(10)
        yield "END"

    try:
        with _stream(silent()), cancel_scope(stop), pytest.raises(InterruptedError):
            _client().complete("", "")
    finally:
        release.set()
