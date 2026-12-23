"""Where status lines, progress bars, and LLM status go, and how a Stop reaches them.

Code that reports progress calls :func:`log`, draws an ordinary ``tqdm`` bar, or
writes to :func:`status_stream`. With no reporter these reach the terminal. A
web job runs inside ``reporting(reporter)``, which sends its own thread's output
to the job; a worker process sets one reporter for the whole process with
:func:`set_process_reporter`.

A reporter raises ``InterruptedError`` from :meth:`Reporter.check` once its job
is cancelled. That is how the job stops: at the next thing it reports.
"""
from __future__ import annotations

import re
import sys
import threading
from contextlib import contextmanager
from typing import Any, Optional, TextIO
from collections.abc import Callable, Iterator

from tqdm import tqdm

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


class Reporter:
    """Receives one job's or worker process's output.

    :meth:`bar` must not raise: tqdm calls it holding a process-wide lock that
    it doesn't release on an exception, and every later bar would then hang.
    """

    #: Width of the bars drawn for this reporter.
    columns = 100

    def check(self) -> None:
        """Raise ``InterruptedError`` if the work was cancelled. Called before
        each status line and after each step of a bar."""

    def log(self, message: str) -> None:
        """One status line."""
        raise NotImplementedError

    def bar(self, text: str) -> None:
        """The latest render of a progress bar, without escape codes."""
        raise NotImplementedError

    def stream(self) -> TextIO:
        """A text stream for status written in pieces (see :func:`status_stream`)."""
        return sys.stderr


_thread = threading.local()
_process_reporter: Optional[Reporter] = None
_tee: Optional[Callable[[str], None]] = None
_original_bar_init: Optional[Callable[..., None]] = None


def current() -> Optional[Reporter]:
    """The calling thread's reporter, else the process's, else None."""
    return getattr(_thread, "reporter", None) or _process_reporter


@contextmanager
def reporting(reporter: Optional[Reporter]) -> Iterator[None]:
    """Send this thread's output to ``reporter`` until the block ends. A helper
    thread doesn't inherit it: pass ``current()`` along."""
    _route_bars()
    previous = getattr(_thread, "reporter", None)
    _thread.reporter = reporter
    try:
        yield
    finally:
        _thread.reporter = previous


def set_process_reporter(reporter: Optional[Reporter]) -> None:
    """Send every thread's output to ``reporter``. For worker processes, whose
    libraries draw bars from threads of their own."""
    global _process_reporter
    _route_bars()
    _process_reporter = reporter


def set_tee(tee: Optional[Callable[[str], None]]) -> None:
    """Also pass every terminal status line to ``tee`` (the ``--debug`` log)."""
    global _tee
    _tee = tee


def log(message: str) -> None:
    """Report one status line."""
    reporter = current()
    if reporter is None:
        echo(message)
    else:
        reporter.check()
        reporter.log(message)


def echo(message: str) -> None:
    """Print a status line on the terminal, above any bar, and to the tee."""
    tqdm.write(message)
    if _tee is not None:
        _tee(message)


def status_stream() -> TextIO:
    """Where to write status that arrives in pieces, such as the dots an LLM
    client prints while the model generates: ``sys.stderr`` or the reporter's."""
    reporter = current()
    return sys.stderr if reporter is None else reporter.stream()


class _BarFile:
    """A bar's output file: passes each render's last frame to the reporter."""

    def __init__(self, reporter: Reporter) -> None:
        self._reporter = reporter

    def write(self, text: str) -> None:
        frames = [f.strip() for f in _ANSI.sub("", text).split("\r")]
        self._reporter.bar(next((f for f in reversed(frames) if f), ""))

    def flush(self) -> None:
        pass


def _route_bars() -> None:
    """Make every new ``tqdm`` bar ask for the current reporter.

    The hooks are on the class because libraries (mlx-whisper, huggingface_hub)
    draw their own bars. They are installed once and stay: with no reporter a
    bar is unchanged.
    """
    global _original_bar_init
    if _original_bar_init is not None:
        return
    original = _original_bar_init = tqdm.__init__

    def init(self: tqdm, *args: Any, **kwargs: Any) -> None:
        reporter = current()
        if reporter is not None:
            kwargs.update(file=_BarFile(reporter), dynamic_ncols=False, ncols=reporter.columns)
        original(self, *args, **kwargs)
        self._wisper_reporter = reporter
        if reporter is not None:
            reporter.check()

    original_update = tqdm.update

    def update(self: tqdm, n: float = 1) -> Optional[bool]:
        displayed = original_update(self, n)
        reporter = getattr(self, "_wisper_reporter", None)
        if reporter is not None:
            reporter.check()  # here, not in bar(): tqdm has released its lock
        return displayed

    tqdm.__init__ = init  # type: ignore[method-assign]
    tqdm.update = update  # type: ignore[method-assign]


class QueueReporter(Reporter):
    """Forwards a worker process's output as ``(channel, "log" | "bar", text)``."""

    columns = 80

    def __init__(self, queue: Any, channel: str = "") -> None:
        self._queue = queue
        self._channel = channel

    def log(self, message: str) -> None:
        if message.strip():
            self._queue.put((self._channel, "log", message.strip()))

    def bar(self, text: str) -> None:
        if text:
            # Digits left over from a longer earlier frame.
            self._queue.put((self._channel, "bar", re.sub(r"[\s\d]+$", "", text)))
