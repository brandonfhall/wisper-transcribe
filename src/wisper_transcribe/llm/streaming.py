"""Shared base for the local servers' clients (Ollama, LM Studio).

Both answer a chat request with a line-by-line HTTP stream. This reads it so
that Stop works at any moment, shows progress, and turns every failure into
an ``LLMUnavailableError`` that says what to do. A client supplies its URL,
its payloads, and how to read one line.
"""
from __future__ import annotations

import queue as _queue
import threading
from abc import abstractmethod
from typing import NamedTuple, Optional

from ..progress import status_stream
from .base import _CANCEL_POLL_SECONDS, _STREAM_IDLE_TIMEOUT, LLMClient, _cut_off_error
from .cancel import raise_if_cancelled
from .errors import LLMUnavailableError

_DOT_INTERVAL = 50   # print a progress dot every N content tokens


class StreamLine(NamedTuple):
    """What one line of the stream says."""

    token: str = ""
    error: object = None        # the server's own error message
    cut_off: bool = False       # stopped by a length limit
    finished: bool = False


class StreamingClient(LLMClient):
    label = ""                  # the server's name in messages
    chat_path = ""
    not_found_hint = ""         # what to do about a 404; may use {model}
    connect_hint = ""           # what to do when nothing answers
    api_key: Optional[str] = None

    def __init__(self, model: str, endpoint: str, temperature: float = 0.2,
                 timeout: float = 30.0):
        self.model = model
        self.endpoint = endpoint.rstrip("/")
        self.temperature = temperature
        self.timeout = timeout   # connect / write timeout in seconds

    @abstractmethod
    def _read_line(self, line: str) -> Optional[StreamLine]:
        """Parse one non-empty line; None to skip it."""

    def _post_chat(self, payload: dict) -> str:
        """POST ``payload`` with streaming on and return the whole reply.

        The connect and write timeouts are short, for a server that isn't
        there. The read timeout is per chunk, so a long reply never trips it
        but a stalled one fails.
        """
        import httpx

        url = f"{self.endpoint}{self.chat_path}"
        timeout = httpx.Timeout(connect=self.timeout, read=_STREAM_IDLE_TIMEOUT,
                                write=self.timeout, pool=10.0)
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else None
        parts: list[str] = []
        messages: _queue.Queue = _queue.Queue()
        held: dict = {}

        def read() -> None:
            """Read the stream in a daemon thread; the caller stays pollable.

            Only posts messages: progress is written on the caller's side, so
            an abandoned reader can never write into a later job's log.
            """
            try:
                with httpx.stream("POST", url, json={**payload, "stream": True},
                                  headers=headers, timeout=timeout) as resp:
                    held["resp"] = resp
                    resp.raise_for_status()
                    messages.put(("waiting", None))
                    for raw in resp.iter_lines():
                        line = self._read_line(raw) if raw else None
                        if line is None:
                            continue
                        if line.error:
                            raise LLMUnavailableError(
                                f"{self.label} request failed ({url}): {line.error}")
                        if line.token:
                            if not parts:
                                messages.put(("start", None))
                            parts.append(line.token)
                            if len(parts) % _DOT_INTERVAL == 0:
                                messages.put(("dot", None))
                        if line.cut_off:
                            raise _cut_off_error(self.label, self.model)
                        if line.finished:
                            break
                messages.put(("done", None))
            except BaseException as exc:
                messages.put(("error", exc))

        status = status_stream()

        def say(text: str) -> None:
            status.write(text)
            status.flush()

        say(f"  Connecting to {self.label} ({self.endpoint})...\n")
        threading.Thread(target=read, daemon=True).start()
        generating = False
        while True:
            try:
                raise_if_cancelled()
            except InterruptedError:
                # Closing the response doesn't reliably wake a blocked read, so
                # the reader is abandoned; the close is best-effort.
                try:
                    held["resp"].close()
                except Exception:
                    pass
                raise
            try:
                kind, exc = messages.get(timeout=_CANCEL_POLL_SECONDS)
            except _queue.Empty:
                continue
            if kind == "waiting":
                say(f"  Waiting for {self.model} to start generating...\n")
            elif kind == "start":
                generating = True
                say(f"  Generating ({self.model}): ")
            elif kind == "dot":
                say("·")
            else:
                if generating:
                    say("\n")
                if kind == "done":
                    return "".join(parts)
                if isinstance(exc, httpx.HTTPError):
                    raise self._unavailable(exc, url) from exc
                raise exc

    def _unavailable(self, exc: Exception, url: str) -> LLMUnavailableError:
        """What a failed request means for the user."""
        import httpx

        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 404:
            return LLMUnavailableError(
                f"Model {self.model!r} not found in {self.label}. "
                f"{self.not_found_hint.format(model=self.model)}")
        if isinstance(exc, httpx.ConnectError):
            return LLMUnavailableError(
                f"Cannot connect to {self.label} at {self.endpoint}. {self.connect_hint}")
        if isinstance(exc, httpx.ReadTimeout):
            return LLMUnavailableError(
                f"No response from {self.model} for {int(_STREAM_IDLE_TIMEOUT // 60)} minutes; "
                f"the provider may be overloaded. Try again or pick another model.")
        return LLMUnavailableError(f"{self.label} request failed ({url}): {exc}")
