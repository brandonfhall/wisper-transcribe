"""Tests for progress.py: who receives status lines, bars, and LLM status."""
from __future__ import annotations

import queue
import sys
import threading

import pytest
from tqdm import tqdm

from wisper_transcribe import progress


class _Recorder(progress.Reporter):
    def __init__(self) -> None:
        self.logs: list[str] = []
        self.bars: list[str] = []

    def log(self, message: str) -> None:
        self.logs.append(message)

    def bar(self, text: str) -> None:
        self.bars.append(text)


@pytest.fixture(autouse=True)
def _reset():
    yield
    progress.set_process_reporter(None)
    progress.set_tee(None)


def test_log_without_a_reporter_prints_and_tees(capsys):
    teed: list[str] = []
    progress.set_tee(teed.append)
    progress.log("hello")
    assert "hello" in capsys.readouterr().out
    assert teed == ["hello"]


def test_reporting_captures_this_threads_lines_and_bars(capsys):
    r = _Recorder()
    with progress.reporting(r):
        progress.log("in job")
        for _ in tqdm(range(3), desc="Transcribing", mininterval=0):
            pass
    progress.log("after")
    assert r.logs == ["in job"]
    assert any("Transcribing" in b and "100%" in b for b in r.bars)
    assert not any("\r" in b or "\x1b" in b for b in r.bars)
    out, err = capsys.readouterr()
    assert "after" in out and "Transcribing" not in err


def test_other_threads_keep_the_terminal():
    """A request thread's output never lands in the running job's log."""
    r = _Recorder()
    seen = []
    with progress.reporting(r):
        t = threading.Thread(target=lambda: seen.append(progress.current()))
        t.start()
        t.join()
        assert progress.current() is r
    assert seen == [None]
    assert progress.current() is None


def test_process_reporter_covers_every_thread():
    r = _Recorder()
    progress.set_process_reporter(r)
    t = threading.Thread(target=progress.log, args=("from a library thread",))
    t.start()
    t.join()
    assert r.logs == ["from a library thread"]


def test_nested_reporting_restores_the_outer_reporter():
    outer, inner = _Recorder(), _Recorder()
    with progress.reporting(outer):
        with pytest.raises(ValueError):
            with progress.reporting(inner):
                raise ValueError
        assert progress.current() is outer


def test_bars_are_unchanged_without_a_reporter():
    with progress.reporting(_Recorder()):
        pass  # installs the hook
    bar = tqdm(total=1, disable=False)
    # tqdm wraps the stream; compare what it wraps.
    assert getattr(bar.fp, "_wrapped", bar.fp) is sys.stderr
    bar.close()


class _Cancelled(_Recorder):
    """Cancelled once the bar has drawn anything past its first render."""

    def check(self) -> None:
        if len(self.bars) > 1:
            raise InterruptedError


@pytest.mark.parametrize("draw", [
    lambda: [None for _ in tqdm(range(3), mininterval=0)],
    lambda: [bar.update() for bar in [tqdm(total=3, mininterval=0)] for _ in range(3)],
])
def test_cancelling_during_a_bar_leaves_tqdm_usable(draw):
    """tqdm keeps its process-wide lock when a bar's write raises, which would
    hang the next job, on another thread."""
    with progress.reporting(_Cancelled()), pytest.raises(InterruptedError):
        draw()
    done = threading.Event()
    threading.Thread(target=lambda: (progress.log("next job"), done.set()), daemon=True).start()
    assert done.wait(5)


def test_cancelling_stops_at_a_status_line():
    r = _Cancelled()
    r.bars = ["a", "b"]
    with progress.reporting(r), pytest.raises(InterruptedError):
        progress.log("not reached")
    assert r.logs == []


def test_status_stream_is_stderr_or_the_reporters():
    assert progress.status_stream() is sys.stderr
    sink = object()

    class Streams(_Recorder):
        def stream(self):
            return sink

    with progress.reporting(Streams()):
        assert progress.status_stream() is sink


def test_queue_reporter_sends_tuples_and_cleans_bars():
    q: queue.SimpleQueue = queue.SimpleQueue()
    progress.set_process_reporter(progress.QueueReporter(q, "transcribe"))
    progress.log("  Loaded  ")
    progress.log("   ")  # blank: dropped
    bar = tqdm(total=2, disable=False, mininterval=1000)
    while not q.empty():
        first = q.get_nowait()
        if first[1] == "log":
            assert first == ("transcribe", "log", "Loaded")
    bar.fp.write("\x1b[32mFrame 1\x1b[0m\rFrame 2\r\x1b[31mFrame 3 with noise 123\x1b[0m 999")
    assert q.get_nowait() == ("transcribe", "bar", "Frame 3 with noise")
