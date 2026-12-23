"""LM Studio client — local LLM via OpenAI-compatible streaming REST API.

LM Studio exposes an OpenAI-compatible server (default http://localhost:1234).
Uses ``POST /v1/chat/completions`` with ``stream=True`` and SSE parsing.  A
short connect/write timeout guards against the server not being reachable, and
the read timeout bounds the idle gap between chunks, so a stalled stream fails
rather than blocking forever.
"""
from __future__ import annotations

import json
import queue as _queue
import threading

from ..progress import status_stream
from .base import (
    LLMClient, _CANCEL_POLL_SECONDS, _STREAM_IDLE_TIMEOUT, _cut_off_error, _strip_json_fence,
)
from .cancel import current_cancel_event
from .errors import LLMResponseError, LLMUnavailableError

_DOT_INTERVAL = 50   # print a progress dot every N content tokens


class LMStudioClient(LLMClient):
    provider = "lmstudio"

    def __init__(self, model: str, endpoint: str = "http://localhost:1234",
                 temperature: float = 0.2, timeout: float = 30.0):
        self.model = model
        self.endpoint = endpoint.rstrip("/")
        self.temperature = temperature
        self.timeout = timeout   # connect / write timeout in seconds

    def _post_chat(self, payload: dict) -> str:
        """POST to /v1/chat/completions with SSE streaming; return full content.

        Prints progress dots to stderr while the model generates.  Uses
        ``connect=self.timeout`` and ``read=_STREAM_IDLE_TIMEOUT``; the read
        timeout is per chunk, so a server that stalls without sending bytes
        fails instead of blocking forever.
        """
        try:
            import httpx
        except ImportError as exc:  # pragma: no cover — httpx is a core dep
            raise LLMUnavailableError(
                "httpx not installed. Run: pip install httpx"
            ) from exc

        url = f"{self.endpoint}/v1/chat/completions"
        stream_payload = dict(payload)
        stream_payload["stream"] = True

        timeout = httpx.Timeout(connect=self.timeout, read=_STREAM_IDLE_TIMEOUT,
                                write=self.timeout, pool=10.0)

        parts: list[str] = []
        messages: "_queue.Queue" = _queue.Queue()
        held: dict = {}

        def _read() -> None:
            """Read the stream in a daemon thread; the caller stays pollable."""
            token_count = 0
            try:
                with httpx.stream("POST", url, json=stream_payload,
                                  timeout=timeout) as resp:
                    held["resp"] = resp
                    resp.raise_for_status()
                    # All progress writes happen on the caller's side, so an
                    # abandoned reader can never write into a later job's log.
                    messages.put(("waiting", None))
                    for line in resp.iter_lines():
                        if not line or line == "data: [DONE]":
                            continue
                        if not line.startswith("data: "):
                            continue
                        try:
                            chunk = json.loads(line[6:])
                        except json.JSONDecodeError:
                            continue
                        if chunk.get("error"):
                            raise LLMUnavailableError(
                                f"LM Studio request failed ({url}): {chunk['error']}"
                            )
                        choices = chunk.get("choices") or []
                        token = (choices[0].get("delta") or {}).get("content", "") if choices else ""
                        if token:
                            if token_count == 0:
                                messages.put(("start", None))
                            parts.append(token)
                            token_count += 1
                            if token_count % _DOT_INTERVAL == 0:
                                messages.put(("dot", None))
                        if choices and choices[0].get("finish_reason") == "length":
                            raise _cut_off_error("LM Studio", self.model)
                        if choices and choices[0].get("finish_reason") == "stop":
                            break
                if token_count > 0:
                    messages.put(("end", None))
                messages.put(("done", None))
            except BaseException as exc:
                messages.put(("error", exc))

        generating = False
        status = status_stream()
        try:
            status.write(f"  Connecting to LM Studio ({self.endpoint})...\n")
            status.flush()
            reader = threading.Thread(target=_read, daemon=True)
            reader.start()
            event = current_cancel_event()
            while True:
                # Closing the response won't reliably wake a blocked read,
                # so abandon the reader and fail at once; the close is
                # best-effort only.
                if event is not None and event.is_set():
                    resp = held.get("resp")
                    if resp is not None:
                        try:
                            resp.close()
                        except Exception:
                            pass
                    raise InterruptedError("Job cancelled by user")
                try:
                    kind, payload = messages.get(timeout=_CANCEL_POLL_SECONDS)
                except _queue.Empty:
                    continue
                if kind == "done":
                    break
                if kind == "error":
                    raise payload
                if kind == "waiting":
                    status.write(
                        f"  Waiting for {self.model} to start generating...\n"
                    )
                elif kind == "start":
                    generating = True
                    status.write(f"  Generating ({self.model}): ")
                elif kind == "dot":
                    status.write("·")
                else:  # "end"
                    status.write("\n")
                status.flush()
        except httpx.HTTPStatusError as exc:
            if generating:
                status.write("\n")
                status.flush()
            if exc.response.status_code == 404:
                raise LLMUnavailableError(
                    f"Model {self.model!r} not found in LM Studio. "
                    f"Load a model in the LM Studio UI first, then pick it on "
                    f"the Config page or run `wisper config llm`."
                ) from exc
            raise LLMUnavailableError(
                f"LM Studio request failed ({url}): {exc}"
            ) from exc
        except httpx.ConnectError as exc:
            if generating:
                status.write("\n")
                status.flush()
            raise LLMUnavailableError(
                f"Cannot connect to LM Studio at {self.endpoint}. "
                f"Is the local server running? Enable it in LM Studio → "
                f"Developer → Local Server."
            ) from exc
        except httpx.ReadTimeout as exc:
            if generating:
                status.write("\n")
                status.flush()
            minutes = int(_STREAM_IDLE_TIMEOUT // 60)
            raise LLMUnavailableError(
                f"No response from {self.model} for {minutes} minutes; "
                f"the provider may be overloaded. Try again or pick another model."
            ) from exc
        except httpx.HTTPError as exc:
            if generating:
                status.write("\n")
                status.flush()
            raise LLMUnavailableError(
                f"LM Studio request failed ({url}): {exc}"
            ) from exc

        return "".join(parts)

    def complete(self, system: str, user: str) -> str:
        payload = {
            "model": self.model,
            "temperature": self.temperature,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        return self._retry_on_empty(lambda: self._post_chat(payload))

    def complete_json(self, system: str, user: str, schema: dict) -> dict:
        payload = {
            "model": self.model,
            "temperature": self.temperature,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        text = _strip_json_fence(self._retry_on_empty(lambda: self._post_chat(payload)))
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise LLMResponseError(
                f"LM Studio JSON response did not parse: {exc}. Raw: {text[:200]!r}"
            ) from exc
