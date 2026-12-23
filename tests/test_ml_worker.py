"""Tests for the warm ML worker subprocess (wisper_transcribe.ml_worker).

Real spawned children, but the functions run are the fakes in
``tests/_ml_fake.py`` — never a real ML function.  Keep this file's
real-spawn tests few: each spawn costs 1-2 s.
"""
from __future__ import annotations

import threading

import pytest

from . import _ml_fake

_ALLOW = {
    "echo": "tests._ml_fake:echo",
    "boom": "tests._ml_fake:boom",
    "weird": "tests._ml_fake:weird",
    "slow": "tests._ml_fake:slow",
    "crash": "tests._ml_fake:crash",
    "emit": "tests._ml_fake:emit",
    "last_words": "tests._ml_fake:last_words",
}


def _worker():
    from wisper_transcribe.ml_worker import MLWorker
    return MLWorker(allow_list=_ALLOW)


@pytest.fixture()
def worker():
    w = _worker()
    try:
        yield w
    finally:
        w.stop()


def test_import_is_cheap():
    """Importing ml_worker must not pull in any ML library."""
    import subprocess
    import sys

    code = (
        "import sys; import wisper_transcribe.ml_worker; "
        "bad=[m for m in ('torch','faster_whisper','transformers') if m in sys.modules]"
        "; sys.exit(1 if bad else 0)"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True)
    assert result.returncode == 0, result.stderr.decode()


def test_call_round_trip_and_error_mapping(worker):
    """One spawn covers the happy path and both error mappings."""
    # Picklable value round-trips unchanged.
    assert worker.call("echo", {"a": 1, "b": [1, 2, 3]}) == {"a": 1, "b": [1, 2, 3]}
    # A known type is re-raised as itself.
    with pytest.raises(ValueError, match="known boom"):
        worker.call("boom")
    # Anything else becomes a plain RuntimeError.
    with pytest.raises(RuntimeError, match="unknown nope"):
        worker.call("weird")


def test_logs_and_bars_reach_callbacks(worker):
    logs: list[str] = []
    bars: list[str] = []
    assert worker.call("emit", on_log=logs.append, on_bar=bars.append) == "emitted"
    assert any("hello from the child" in line for line in logs)
    assert any("fake" in bar for bar in bars)


def test_cancel_kills_the_child_and_raises(worker):
    cancel = threading.Event()

    def _cancel_soon():
        cancel.set()

    timer = threading.Timer(0.3, _cancel_soon)
    timer.start()
    try:
        with pytest.raises(InterruptedError):
            worker.call("slow", 10.0, cancel_event=cancel)
    finally:
        timer.cancel()

    assert not worker.alive


def test_next_call_respawns_after_cancel(worker):
    cancel = threading.Event()
    timer = threading.Timer(0.3, cancel.set)
    timer.start()
    try:
        with pytest.raises(InterruptedError):
            worker.call("slow", 10.0, cancel_event=cancel)
    finally:
        timer.cancel()
    first_pid = worker.pid

    assert worker.call("echo", "back") == "back"
    assert worker.alive
    assert worker.pid is not None and worker.pid != first_pid


def test_crash_raises_then_respawns(worker):
    with pytest.raises(RuntimeError, match="ML worker exited unexpectedly"):
        worker.call("crash")
    assert worker.call("echo", "recovered") == "recovered"


def test_stop_leaves_no_live_child(worker):
    worker.call("echo", "x")
    assert worker.alive
    worker.stop()
    assert not worker.alive
    worker.stop()  # idempotent


def test_delegating_is_thread_local_and_cleared(worker):
    from wisper_transcribe import ml_worker

    assert ml_worker.active() is None

    seen = {}

    def other_thread():
        seen["active"] = ml_worker.active()

    with ml_worker.delegating(worker):
        assert ml_worker.active() is not None
        t = threading.Thread(target=other_thread)
        t.start()
        t.join()

    assert seen["active"] is None
    assert ml_worker.active() is None


def test_delegating_cleared_on_exception(worker):
    from wisper_transcribe import ml_worker

    with pytest.raises(RuntimeError):
        with ml_worker.delegating(worker):
            raise RuntimeError("boom")
    assert ml_worker.active() is None


def test_four_gpu_functions_delegate_when_active():
    """Each guarded function routes through the worker without touching its
    real implementation (a sentinel return proves the guard fired first)."""
    from wisper_transcribe import (
        diarizer, ml_worker, speaker_manager, transcriber, word_alignment,
    )

    calls: list[str] = []

    class FakeWorker:
        def call(self, name, *args, **kwargs):
            calls.append(name)
            return "SENTINEL"

    with ml_worker.delegating(FakeWorker()):
        assert transcriber.transcribe("audio.wav") == "SENTINEL"
        assert diarizer.diarize("audio.wav", "token", "cpu") == "SENTINEL"
        assert word_alignment.align_words("audio.wav", [], "cpu") == "SENTINEL"
        assert speaker_manager.extract_embedding("audio.wav", [], "SPEAKER_00") == "SENTINEL"

    assert calls == ["transcribe", "diarize", "align_words", "extract_embedding"]


def test_delegated_call_inactive_returns_false():
    from wisper_transcribe import ml_worker

    assert ml_worker.delegated_call("transcribe", ("x",), {}) == (False, None)


def test_a_set_cancel_raises_without_spawning(worker):
    """After a Stop, a caller that swallowed the first InterruptedError must
    not start a new child (and load its models) on its next GPU call."""
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(InterruptedError):
        worker.call("echo", 1, cancel_event=cancel)
    assert worker.pid is None


def test_delegating_raises_when_a_cancel_was_swallowed(worker):
    """A block that ends normally after a Stop still ends Cancelled."""
    from wisper_transcribe import ml_worker

    cancel = threading.Event()
    with pytest.raises(InterruptedError):
        with ml_worker.delegating(worker, cancel_event=cancel):
            cancel.set()  # e.g. a per-speaker loop caught the InterruptedError
    assert ml_worker.active() is None


def test_leaving_before_the_reply_kills_the_child(worker):
    """A callback raising mid-call leaves the child busy; its late reply must
    not answer the next call, so the child is killed and respawned."""
    def failing_log(_msg):
        raise RuntimeError("log sink broke")

    with pytest.raises(RuntimeError, match="log sink broke"):
        worker.call("emit", on_log=failing_log)
    first = worker.pid
    assert worker.call("echo", "fresh") == "fresh"
    assert worker.pid != first


def test_no_log_line_is_lost_when_the_call_returns(worker):
    for _ in range(2):  # a leftover end marker would cut the second call short
        lines: list[str] = []
        assert worker.call("last_words", 300, on_log=lines.append) == "done"
        assert [int(line.split()[1]) for line in lines] == list(range(300))


@pytest.mark.skipif(not hasattr(__import__("signal"), "SIGKILL"), reason="POSIX force-kill")
def test_the_child_exits_when_the_server_is_force_killed():
    import os
    import signal
    import subprocess
    import sys
    import time
    from pathlib import Path

    server = (
        "import threading, time\n"
        "from wisper_transcribe.ml_worker import MLWorker\n"
        "if __name__ == '__main__':\n"
        "    w = MLWorker(allow_list={'slow': 'tests._ml_fake:slow', 'echo': 'tests._ml_fake:echo'})\n"
        "    w.call('echo', 1)\n"
        "    print(w.pid, flush=True)\n"
        "    w.call('slow', 60)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", server], stdout=subprocess.PIPE, text=True,
                            cwd=Path(__file__).parent.parent)
    child = int(proc.stdout.readline())
    proc.send_signal(signal.SIGKILL)
    proc.wait(10)
    proc.stdout.close()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    os.kill(child, signal.SIGKILL)
    pytest.fail("the worker outlived its server")
