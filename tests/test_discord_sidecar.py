"""Tests for the real sidecar connection in web/discord_bot.py.

A stand-in ``java`` program connects to the real Unix socket server, so the
process handling, socket cleanup and frame reading are the shipped code. No
Java and no Discord.
"""
from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
import time
import wave
from pathlib import Path

import numpy as np
import pytest

from wisper_transcribe.recording_manager import load_recordings, recover_recording
from wisper_transcribe.web import discord_bot
from wisper_transcribe.web.discord_bot import (
    CLOSE_SIDECAR_LOST,
    CTRL_USER_ID,
    DISCORD_ERRORS,
    BotManager,
    SidecarError,
    # conftest replaces these two for every test; bound here, they are the real ones.
    _unix_socket_source as real_source,
    sidecar_problem as real_sidecar_problem,
)

from ._discord_fakes import (
    blocking_source, make_disconnect_frame, make_pcm_frame, multi_attempt_source, scripted_source,
)
from ._flac_mock import frames as combined_frames, install as install_flac_mock

pytestmark = pytest.mark.anyio

needs_unix_sockets = pytest.mark.skipif(
    not hasattr(asyncio, "start_unix_server"), reason="no Unix sockets in asyncio here")

# Prelude of every stand-in: connect like Main.java, and offer send().
_PRELUDE = """#!{python} -ES
import math, os, signal, socket, struct, sys, time
args = dict(zip(sys.argv[1:], sys.argv[2:]))
open(os.path.join(os.path.dirname(args["--socket"]), "pids"), "a").write(str(os.getpid()) + "\\n")
def connect():
    s = socket.socket(socket.AF_UNIX); s.connect(args["--socket"]); return s
def frame(user, pcm):
    u = user.encode(); return struct.pack(">I", len(u)) + u + struct.pack(">I", len(pcm)) + pcm
def tone(i):
    return struct.pack(">1920h", *(int(8000 * math.sin(2 * math.pi * 440 * ((i * 960 + n // 2) / 48000)))
                                   for n in range(1920)))
"""


@pytest.fixture(autouse=True)
def _mock_flac_encode(monkeypatch):
    install_flac_mock(monkeypatch)
    monkeypatch.setattr("wisper_transcribe.web.discord_bot.trim_recording_audio", lambda *_a: 0)


@pytest.fixture
def data_dir(monkeypatch):
    """A short path: Unix socket paths are limited to about 100 characters."""
    path = Path(tempfile.mkdtemp(prefix="wsp", dir="/tmp" if sys.platform != "win32" else None))
    monkeypatch.setenv("WISPER_DATA_DIR", str(path))
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def sidecar(data_dir, monkeypatch):
    """Install a stand-in ``java`` running the given code."""
    jar = data_dir / "bot.jar"
    jar.touch()
    monkeypatch.setenv("WISPER_SIDECAR_JAR", str(jar))
    monkeypatch.setenv("PATH", str(data_dir / "bin"), prepend=":")

    def _install(code: str) -> None:
        java = data_dir / "bin" / "java"
        java.parent.mkdir(exist_ok=True)
        java.write_text(_PRELUDE.replace("{python}", sys.executable) + code)
        java.chmod(0o755)

    return _install


def _pids(data_dir: Path) -> list[int]:
    return [int(p) for p in (data_dir / "pids").read_text().split()]


def _running(pid: int) -> bool:
    import os
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


async def _until(condition, timeout: float = 10.0) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


@needs_unix_sockets
async def test_a_tone_from_the_sidecar_is_a_tone_on_disk(data_dir, sidecar):
    """End to end in JDA's byte order: 440 Hz in, 440 Hz in the saved file."""
    sidecar("""
s = connect()
for i in range(50): s.sendall(frame("__mixed__", tone(i)))
s.sendall(frame("__ctrl__", struct.pack("<I", 4014)))
sys.stdin.read()
""")
    bm = BotManager(data_dir=data_dir, audio_source_factory=real_source)
    rec = await bm.start_session(None, "1", "2")
    await asyncio.wait_for(bm._task, 20)

    segment, = (data_dir / "recordings" / rec.id / "combined").glob("*.wav")
    with wave.open(str(segment), "rb") as wf:
        samples = np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2")
    assert len(samples) == 50 * 320
    energy = np.abs(np.fft.rfft(samples)) ** 2
    assert energy[439:442].sum() / energy.sum() > 0.95


@needs_unix_sockets
async def test_stop_ends_the_sidecar_at_once_and_removes_the_socket(data_dir, sidecar):
    sidecar("""
s = connect()
s.sendall(frame("__mixed__", tone(0)))
sys.stdin.read()
open(args["--socket"] + ".left", "w").close()  # like Main.java leaving the channel
""")
    bm = BotManager(data_dir=data_dir, audio_source_factory=real_source)
    rec = await bm.start_session(None, "1", "2")
    await _until(lambda: bm._combined_writer is not None and bm._combined_writer._seg_samples)
    started = time.monotonic()
    await bm.stop_session()

    assert time.monotonic() - started < 2.5
    assert not _running(_pids(data_dir)[0])
    assert (data_dir / "discord-bot.sock.left").exists()  # it was asked, not killed
    assert not (data_dir / "discord-bot.sock").exists()
    assert load_recordings(data_dir)[rec.id].status == "completed"


@needs_unix_sockets
async def test_a_sidecar_that_ignores_stop_is_killed(data_dir, sidecar, monkeypatch):
    monkeypatch.setattr(discord_bot, "_EXIT_TIMEOUT_S", 0.2)
    sidecar("""
signal.signal(signal.SIGTERM, signal.SIG_IGN)
s = connect()
s.sendall(frame("__mixed__", tone(0)))
while True: time.sleep(1)
""")
    bm = BotManager(data_dir=data_dir, audio_source_factory=real_source)
    await bm.start_session(None, "1", "2")
    await _until(lambda: bm._combined_writer is not None and bm._combined_writer._seg_samples)
    await asyncio.wait_for(bm.stop(), 10)
    assert not _running(_pids(data_dir)[0])


@needs_unix_sockets
async def test_a_sidecar_that_dies_mid_frame_makes_the_session_rejoin(data_dir, sidecar):
    """The first run dies halfway through a frame; the second one works."""
    sidecar("""
first = len(open(os.path.join(os.path.dirname(args["--socket"]), "pids")).read().split()) == 1
s = connect()
s.sendall(frame("__mixed__", tone(0)))
if first:
    s.sendall(frame("__mixed__", tone(1))[:1000]); os._exit(1)
s.sendall(frame("__ctrl__", struct.pack("<I", 4014)))
sys.stdin.read()
""")
    bm = BotManager(data_dir=data_dir, audio_source_factory=real_source, _backoff=[0] * 5)
    rec = await bm.start_session(None, "1", "2")
    await asyncio.wait_for(bm._task, 20)

    loaded = load_recordings(data_dir)[rec.id]
    assert [r.close_code for r in loaded.rejoin_log] == [CLOSE_SIDECAR_LOST]
    assert len(_pids(data_dir)) == 2
    assert combined_frames(rec.combined_path) == 2 * 320


@needs_unix_sockets
async def test_a_frame_that_arrives_slowly_is_not_misread(data_dir, sidecar):
    sidecar("""
s = connect()
data = frame("__mixed__", tone(0))
s.sendall(data[:9]); time.sleep(1.3); s.sendall(data[9:])
s.sendall(frame("U1", tone(1)))
sys.stdin.read()
""")
    source = real_source("r", "1", "2", "t")
    try:
        got = [await asyncio.wait_for(anext(source), 10) for _ in range(2)]
    finally:
        await source.aclose()
    assert [(user, len(pcm)) for user, pcm in got] == [("__mixed__", 3840), ("U1", 3840)]


@needs_unix_sockets
@pytest.mark.parametrize("code", ["sys.exit(1)", "time.sleep(60)"])
async def test_a_sidecar_that_never_connects_fails_the_session(data_dir, sidecar, monkeypatch, code):
    monkeypatch.setattr(discord_bot, "_CONNECT_TIMEOUT_S", 1.0)
    sidecar(code)
    bm = BotManager(data_dir=data_dir, audio_source_factory=real_source)
    rec = await bm.start_session(None, "1", "2")
    await asyncio.wait_for(bm._task, 20)
    assert load_recordings(data_dir)[rec.id].status == "failed"
    assert bm.last_error == "discord_start_failed"
    assert not (data_dir / "discord-bot.sock").exists()


# ---------------------------------------------------------------------------
# What can be checked before a session starts
# ---------------------------------------------------------------------------

def _problem_code() -> str | None:
    problem = real_sidecar_problem()
    assert problem is None or problem.code in DISCORD_ERRORS
    return problem.code if problem else None


def test_sidecar_problem_names_what_is_missing(tmp_path, monkeypatch):
    jar = tmp_path / "bot.jar"
    monkeypatch.setenv("WISPER_SIDECAR_JAR", str(jar))
    monkeypatch.setattr(asyncio, "start_unix_server", object(), raising=False)
    monkeypatch.setattr(discord_bot.shutil, "which", lambda _name: "/usr/bin/java")
    assert _problem_code() == "discord_no_sidecar"
    jar.touch()
    assert _problem_code() is None
    monkeypatch.setattr(discord_bot.shutil, "which", lambda _name: None)
    assert _problem_code() == "discord_no_java"
    monkeypatch.delattr(asyncio, "start_unix_server")
    assert _problem_code() == "discord_unsupported"


async def test_a_session_that_cannot_start_creates_no_recording(tmp_path, monkeypatch):
    monkeypatch.setattr(discord_bot, "sidecar_problem",
                        lambda: SidecarError("discord_no_java", "no java"))
    bm = BotManager(data_dir=tmp_path)
    with pytest.raises(SidecarError):
        await bm.start_session(None, "1", "2")
    assert load_recordings(tmp_path) == {}


async def test_a_session_without_a_token_is_saved_as_failed(tmp_path, monkeypatch):
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    monkeypatch.setenv("WISPER_DATA_DIR", str(tmp_path))
    bm = BotManager(data_dir=tmp_path)
    rec = await bm.start_session(None, "1", "2")
    await asyncio.wait_for(bm._task, 5)
    assert load_recordings(tmp_path)[rec.id].status == "failed"
    assert bm.last_error == "discord_no_token"


# ---------------------------------------------------------------------------
# Stop, second start, disconnects
# ---------------------------------------------------------------------------

async def test_a_second_session_is_refused_while_one_records(tmp_path):
    bm = BotManager(data_dir=tmp_path, audio_source_factory=blocking_source())
    rec = await bm.start_session(None, "1", "2")
    with pytest.raises(RuntimeError):
        await bm.start_session(None, "3", "4")
    assert bm.active_recording is rec and rec.status == "recording"
    assert list(load_recordings(tmp_path)) == [rec.id]
    await bm.stop()


async def test_pressing_stop_again_does_not_interrupt_saving(tmp_path, monkeypatch):
    """The join and encode run after Stop; a second Stop, or shutting the
    server down, waits for them instead of cancelling them."""
    bm = BotManager(data_dir=tmp_path, audio_source_factory=blocking_source())
    real = bm._store_combined

    def _slow(*args):
        time.sleep(0.4)
        return real(*args)

    monkeypatch.setattr(bm, "_store_combined", _slow)
    rec = await bm.start_session(None, "1", "2")
    await asyncio.sleep(0.05)
    first = asyncio.create_task(bm.stop_session())
    await asyncio.sleep(0.1)
    with pytest.raises(RuntimeError):  # still saving
        await bm.start_session(None, "1", "2")
    second = asyncio.create_task(bm.stop_session())
    await asyncio.sleep(0.05)
    await bm.stop()
    await asyncio.gather(first, second)
    assert load_recordings(tmp_path)[rec.id].status == "completed"


@pytest.mark.parametrize("code, reason", [
    (4004, "discord_bad_token"), (4011, "discord_not_found"), (4014, "discord_disconnected")])
async def test_a_permanent_disconnect_says_why(tmp_path, code, reason):
    bm = BotManager(data_dir=tmp_path, audio_source_factory=scripted_source([make_disconnect_frame(code)]))
    rec = await bm.start_session(None, "1", "2")
    await asyncio.wait_for(bm._task, 5)
    assert load_recordings(tmp_path)[rec.id].status == "failed"
    assert bm.last_error == reason and reason in DISCORD_ERRORS


async def test_the_old_connection_is_closed_before_the_next_opens(tmp_path):
    """The old sidecar's cleanup removes the socket file, so it must not run
    after the new one has created it."""
    events = []

    async def _source(*_a):
        n = sum(e.startswith("open") for e in events)
        events.append(f"open{n}")
        try:
            yield make_disconnect_frame(4015 if n == 0 else 4014)
        finally:
            events.append(f"close{n}")

    bm = BotManager(data_dir=tmp_path, audio_source_factory=_source, _backoff=[0] * 5)
    await bm.start_session(None, "1", "2")
    await asyncio.wait_for(bm._task, 5)
    assert events == ["open0", "close0", "open1", "close1"]


async def test_a_good_connection_resets_the_rejoin_attempts(tmp_path, monkeypatch):
    """Drops spread over a long session don't use up its rejoins."""
    monkeypatch.setattr(discord_bot, "_GOOD_CONNECTION_S", 0.0)
    drops = [[make_disconnect_frame(4015)]] * 8
    bm = BotManager(data_dir=tmp_path, _backoff=[0, 0],
                    audio_source_factory=multi_attempt_source(drops + [[("__mixed__", make_pcm_frame())]]))
    rec = await bm.start_session(None, "1", "2")
    await asyncio.wait_for(bm._task, 5)
    assert len(rec.rejoin_log) == 8
    assert combined_frames(rec.combined_path) == 320


async def test_a_rejoin_that_cannot_start_is_retried(tmp_path):
    calls = []

    async def _source(*_a):
        calls.append(1)
        if len(calls) == 2:
            raise SidecarError("discord_start_failed", "no connection")
        yield make_disconnect_frame(4015) if len(calls) == 1 else ("__mixed__", make_pcm_frame())

    bm = BotManager(data_dir=tmp_path, audio_source_factory=_source, _backoff=[0] * 5)
    rec = await bm.start_session(None, "1", "2")
    await asyncio.wait_for(bm._task, 5)
    assert len(calls) == 3 and rec.status == "completed"


async def test_an_unexpected_error_keeps_the_audio_and_fails_the_session(tmp_path):
    async def _source(*_a):
        yield "__mixed__", make_pcm_frame()
        raise ValueError("unexpected")

    bm = BotManager(data_dir=tmp_path, audio_source_factory=_source)
    rec = await bm.start_session(None, "1", "2")
    await asyncio.wait_for(bm._task, 5)
    assert load_recordings(tmp_path)[rec.id].status == "failed"
    assert bm.last_error == "discord_failed"
    assert combined_frames(rec.combined_path) == 320


async def test_a_disk_error_degrades_then_recovers_without_losing_audio(tmp_path, monkeypatch):
    from wisper_transcribe.web.audio_writer import SegmentedWavWriter as Writer

    real, seen, full = Writer._append, [], [False]

    def _append(self, pcm):
        if full[0]:
            self._abandon_segment()
            raise OSError(28, "No space left on device")
        real(self, pcm)

    monkeypatch.setattr(Writer, "_append", _append)

    async def _source(*_a):
        for i in range(9):
            full[0] = 3 <= i < 6
            yield "__mixed__", make_pcm_frame()
            seen.append(rec.status)

    bm = BotManager(data_dir=tmp_path, audio_source_factory=_source)
    rec = await bm.start_session(None, "1", "2")
    await asyncio.wait_for(bm._task, 5)
    assert seen == ["recording"] * 3 + ["degraded"] * 3 + ["recording"] * 3
    assert combined_frames(rec.combined_path) == 9 * 320


async def test_a_failed_join_leaves_the_recording_recoverable(tmp_path, monkeypatch):
    def _full(*_a):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(discord_bot, "concat_wav_segments", _full)
    bm = BotManager(data_dir=tmp_path,
                    audio_source_factory=scripted_source([("__mixed__", make_pcm_frame())] * 5))
    rec = await bm.start_session(None, "1", "2")
    await asyncio.wait_for(bm._task, 5)
    assert load_recordings(tmp_path)[rec.id].status == "failed"

    recovered = recover_recording(rec.id, tmp_path)
    assert recovered.status == "completed"
    assert combined_frames(recovered.combined_path) == 5 * 320
