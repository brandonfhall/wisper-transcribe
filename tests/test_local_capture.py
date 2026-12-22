"""Tests for web/local_capture.py — Capture layer + Live-sink tap.

Mirrors tests/test_discord_bot.py's structure but for LocalCaptureManager:
a scripted capture_factory + instant ticker take the place of asyncio fake
audio sources, since LocalCaptureManager is thread-based rather than
asyncio-based (soundcard recorders are blocking pulls). No real soundcard
package, audio devices, or Win32 calls anywhere in this file.
"""
from __future__ import annotations

import sys
import threading
import time
import types
import wave
from unittest.mock import MagicMock

import numpy as np
import pytest

from wisper_transcribe.recording_manager import append_marker, load_recordings, recover_recording
from wisper_transcribe.web.audio_writer import SegmentedWavWriter
from wisper_transcribe.web.local_capture import (
    FIFO_CAP_BYTES,
    LocalCaptureManager,
    _ByteFifo,
    enumerate_devices,
)

from ._flac_mock import frames as combined_frames, install as install_flac_mock


@pytest.fixture(autouse=True)
def _mock_flac_encode(monkeypatch):
    """No real ffmpeg: the combined-track FLAC encode/probe is mocked."""
    install_flac_mock(monkeypatch)


@pytest.fixture(autouse=True)
def _no_jitter_buffer(monkeypatch):
    """Most tests here exercise mixing, padding, levels and the sink with one
    hand-fed tick, so they run without the jitter buffer (depth 0: drain
    whatever is there). The jitter-buffer tests pass ``jitter_s`` explicitly."""
    import wisper_transcribe.web.local_capture as lc
    monkeypatch.setattr(lc, "JITTER_S", 0.0)


# ---------------------------------------------------------------------------
# Fakes: scripted capture_factory + instant ticker
# ---------------------------------------------------------------------------

def _block(n_frames: int = 960, channels: int = 2, value: float = 0.5, sr: int = 48000):
    """One 20 ms block at 48 kHz, matching the shape soundcard would hand back."""
    return np.full((n_frames, channels), value, dtype=np.float32), sr


def scripted_capture_factory(blocks_by_device: dict):
    """capture_factory that yields pre-scripted blocks keyed by device_id.

    A device_id with no entry (or an empty list) yields nothing at all --
    that track's FIFO is simply never populated, exercising the
    starved-track silence-substitution path.
    """
    def _factory(device_id, samplerate):
        for block, sr in blocks_by_device.get(device_id, []):
            yield block, sr
    return _factory


def instant_ticker(n: int):
    """ticker() factory yielding exactly n ticks with no real-time delay."""
    def _ticker():
        for _ in range(n):
            yield
    return _ticker


def _read_wav(path) -> tuple[int, int, int, int, bytes]:
    with wave.open(str(path), "rb") as wf:
        return (
            wf.getframerate(),
            wf.getnchannels(),
            wf.getsampwidth(),
            wf.getnframes(),
            wf.readframes(wf.getnframes()),
        )


def _run_session_to_completion(mgr: LocalCaptureManager) -> None:
    """Wait for the (finite, scripted) capture + tick threads to run to
    natural completion before calling stop_session().

    A finite test ticker exhausts and returns on its own; `stop_session()`
    additionally sets `stop_event`, which the tick loop also checks on
    every iteration. Calling `stop_session()` immediately after
    `start_session()` races that check against the tick thread still
    working through its scripted ticks and can truncate the session early
    -- exactly the interruption `stop_event` is *supposed* to cause for the
    real, infinite production ticker. Joining first (safe here because the
    ticker is finite and always terminates) removes that race for
    duration-sensitive assertions; tests that only check existence/status
    don't need it.
    """
    for t in mgr._capture_threads:
        t.join(timeout=5.0)
    if mgr._tick_thread is not None:
        mgr._tick_thread.join(timeout=5.0)
    mgr.stop_session()


# ---------------------------------------------------------------------------
# start_session / stop_session lifecycle
# ---------------------------------------------------------------------------

def test_start_session_creates_local_recording(tmp_path):
    mgr = LocalCaptureManager(
        data_dir=tmp_path,
        capture_factory=scripted_capture_factory({}),
        ticker=instant_ticker(0),
    )
    rec = mgr.start_session("campaign-1", "mic-dev", "sys-dev")
    assert rec.source == "local"
    assert rec.voice_channel_id == ""
    assert rec.guild_id == ""
    assert rec.status == "recording"
    mgr.stop_session()


def test_start_session_passes_through_name(tmp_path):
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=scripted_capture_factory({}), ticker=instant_ticker(0),
    )
    rec = mgr.start_session("campaign-1", "mic-dev", "sys-dev", name="Session 14 — the ambush")
    assert rec.name == "Session 14 — the ambush"
    mgr.stop_session()


def test_start_session_without_a_name_gets_a_dated_default(tmp_path):
    """Unknown campaign slug: the generic ``Recording YYYY-MM-DD`` default."""
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=scripted_capture_factory({}), ticker=instant_ticker(0),
    )
    rec = mgr.start_session("campaign-1", "mic-dev", "sys-dev")
    assert rec.name == f"Recording {rec.started_at.astimezone():%Y-%m-%d}"
    mgr.stop_session()


def test_start_session_raises_if_already_active(tmp_path):
    mgr = LocalCaptureManager(
        data_dir=tmp_path,
        capture_factory=scripted_capture_factory({}),
        ticker=instant_ticker(0),
    )
    mgr.start_session(None, "mic-dev", "sys-dev")
    with pytest.raises(RuntimeError):
        mgr.start_session(None, "mic-dev", "sys-dev")
    mgr.stop_session()


def test_device_names_fall_back_to_id_when_not_given(tmp_path):
    mgr = LocalCaptureManager(
        data_dir=tmp_path,
        capture_factory=scripted_capture_factory({}),
        ticker=instant_ticker(0),
    )
    mgr.start_session(None, "mic-dev", "sys-dev")
    assert mgr.current_device_ids() == {"mic": "mic-dev", "system": "sys-dev"}
    mgr.stop_session()


# ---------------------------------------------------------------------------
# Per-track WAV output + duration
# ---------------------------------------------------------------------------

def test_per_track_wavs_written_with_correct_params_and_duration(tmp_path):
    n_ticks = 10
    blocks = {
        "mic-dev": [_block() for _ in range(n_ticks)],
        "sys-dev": [_block() for _ in range(n_ticks)],
    }
    mgr = LocalCaptureManager(
        data_dir=tmp_path,
        capture_factory=scripted_capture_factory(blocks),
        ticker=instant_ticker(n_ticks),
    )
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    _run_session_to_completion(mgr)

    for track in ("mic", "system"):
        seg_dir = tmp_path / "recordings" / rec.id / "per-user" / track
        segments = sorted(seg_dir.glob("*.wav"))
        assert segments, f"no segments written for {track}"
        rate, channels, sampwidth, _, _ = _read_wav(segments[-1])
        assert rate == 16000 and channels == 1 and sampwidth == 2
        total_frames = sum(_read_wav(s)[3] for s in segments)
        assert total_frames == n_ticks * 320


def test_combined_duration_equals_tick_count_times_20ms(tmp_path):
    n_ticks = 25
    blocks = {"mic-dev": [_block() for _ in range(n_ticks)]}
    mgr = LocalCaptureManager(
        data_dir=tmp_path,
        capture_factory=scripted_capture_factory(blocks),
        ticker=instant_ticker(n_ticks),
    )
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    _run_session_to_completion(mgr)

    assert rec.combined_path is not None and rec.combined_path.exists()
    assert rec.combined_path.name == "combined.flac"
    assert combined_frames(rec.combined_path) == n_ticks * 320


def test_silence_substitution_for_starved_track(tmp_path):
    """system never provides frames -- its track must be entirely silent,
    but still wall-clock continuous (same duration as mic)."""
    n_ticks = 15
    blocks = {"mic-dev": [_block() for _ in range(n_ticks)]}  # system: no entry at all
    mgr = LocalCaptureManager(
        data_dir=tmp_path,
        capture_factory=scripted_capture_factory(blocks),
        ticker=instant_ticker(n_ticks),
    )
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    _run_session_to_completion(mgr)

    seg_dir = tmp_path / "recordings" / rec.id / "per-user" / "system"
    segments = sorted(seg_dir.glob("*.wav"))
    assert segments
    _, _, _, nframes, frames = _read_wav(segments[-1])
    assert nframes == n_ticks * 320
    samples = np.frombuffer(frames, dtype="<i2")
    assert np.all(samples == 0)


def test_stop_session_sets_completed_and_combined_path(tmp_path):
    n_ticks = 5
    blocks = {
        "mic-dev": [_block() for _ in range(n_ticks)],
        "sys-dev": [_block() for _ in range(n_ticks)],
    }
    mgr = LocalCaptureManager(
        data_dir=tmp_path,
        capture_factory=scripted_capture_factory(blocks),
        ticker=instant_ticker(n_ticks),
    )
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    _run_session_to_completion(mgr)

    assert rec.status == "completed"
    assert rec.ended_at is not None
    assert rec.combined_path is not None
    assert rec.combined_path.exists()


def test_no_frames_session_leaves_combined_path_none(tmp_path):
    mgr = LocalCaptureManager(
        data_dir=tmp_path,
        capture_factory=scripted_capture_factory({}),
        ticker=instant_ticker(0),
    )
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    mgr.stop_session()

    assert rec.status == "completed"
    assert rec.combined_path is None
    # finalize() returns a path even for the empty 0-frame segment;
    # record_completed_wav_segment() must skip it.
    loaded = load_recordings(tmp_path)[rec.id]
    assert loaded.segment_manifest == []


def test_stop_session_persists_recording_to_disk(tmp_path):
    from wisper_transcribe.recording_manager import load_recordings

    n_ticks = 3
    blocks = {"mic-dev": [_block() for _ in range(n_ticks)]}
    mgr = LocalCaptureManager(
        data_dir=tmp_path,
        capture_factory=scripted_capture_factory(blocks),
        ticker=instant_ticker(n_ticks),
    )
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    mgr.stop_session()

    loaded = load_recordings(tmp_path)
    assert loaded[rec.id].status == "completed"
    assert loaded[rec.id].source == "local"


def test_stop_session_noop_when_no_active_session(tmp_path):
    mgr = LocalCaptureManager(
        data_dir=tmp_path,
        capture_factory=scripted_capture_factory({}),
        ticker=instant_ticker(0),
    )
    mgr.stop_session()  # must not raise
    assert mgr.active_recording is None


def test_stop_lifecycle_method_stops_active_session(tmp_path):
    n_ticks = 4
    blocks = {"mic-dev": [_block() for _ in range(n_ticks)]}
    mgr = LocalCaptureManager(
        data_dir=tmp_path,
        capture_factory=scripted_capture_factory(blocks),
        ticker=instant_ticker(n_ticks),
    )
    mgr.start()
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    mgr.stop()
    assert rec.status == "completed"


def test_stop_lifecycle_method_noop_when_nothing_active(tmp_path):
    mgr = LocalCaptureManager(
        data_dir=tmp_path,
        capture_factory=scripted_capture_factory({}),
        ticker=instant_ticker(0),
    )
    mgr.start()
    mgr.stop()  # must not raise


# ---------------------------------------------------------------------------
# Degraded status on capture-thread failure
# ---------------------------------------------------------------------------

def _raising_capture_factory(device_id, samplerate):
    raise RuntimeError("device unplugged")


def test_capture_thread_failure_marks_recording_degraded(tmp_path):
    from wisper_transcribe.recording_manager import load_recordings

    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=_raising_capture_factory, ticker=instant_ticker(0),
    )
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    for t in mgr._capture_threads:
        t.join(timeout=5.0)

    assert rec.status == "degraded"
    assert load_recordings(tmp_path)[rec.id].status == "degraded"

    mgr.stop_session()  # cleanup



def test_stopping_a_degraded_session_completes_it(tmp_path):
    """A degraded session (a device died) still ends on Stop: completed with
    an end time, so it can be transcribed and the next session can start."""
    from wisper_transcribe.recording_manager import load_recordings

    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=_raising_capture_factory, ticker=instant_ticker(0),
    )
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    for t in mgr._capture_threads:
        t.join(timeout=5.0)
    assert rec.status == "degraded"

    mgr.stop_session()

    stored = load_recordings(tmp_path)[rec.id]
    assert (rec.status, stored.status) == ("completed", "completed")
    assert stored.ended_at is not None
    nxt = mgr.start_session(None, "mic-dev", "sys-dev")
    assert nxt.id != rec.id
    mgr.stop_session()

def test_device_failing_before_start_session_returns_still_marks_degraded(tmp_path, monkeypatch):
    """Worst case of the race above: each thread runs to completion inside
    Thread.start(), so the device fails before start_session() returns."""
    import threading

    monkeypatch.setattr(threading.Thread, "start", lambda self: self.run())
    monkeypatch.setattr(threading.Thread, "join", lambda self, timeout=None: None)
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=_raising_capture_factory, ticker=instant_ticker(0),
    )
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    assert rec.status == "degraded"


def test_mark_degraded_noop_when_no_active_recording(tmp_path):
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=scripted_capture_factory({}), ticker=instant_ticker(0),
    )
    mgr._mark_degraded()  # must not raise


def test_mark_degraded_does_not_override_terminal_status(tmp_path):
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=scripted_capture_factory({}), ticker=instant_ticker(0),
    )
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    mgr.stop_session()
    assert rec.status == "completed"

    mgr._mark_degraded()

    assert rec.status == "completed"  # not overwritten by a late/spurious call


# ---------------------------------------------------------------------------
# switch_device() -- change one track's input mid-session
# ---------------------------------------------------------------------------

def _wire_fifo(mgr):
    mgr._fifos = {"mic": _ByteFifo(), "system": _ByteFifo()}


class _CountingFifo:
    """Minimal stand-in for _ByteFifo that counts pushes (no bytes)."""

    def __init__(self):
        self.pushes = 0

    def push(self, data):
        if data:
            self.pushes += 1


def test_capture_loop_never_pushes_after_its_event_is_set(tmp_path):
    """The core concurrency contract: once the track's event is set (a switch
    retired this thread), no further push reaches the FIFO -- even if the
    switch landed while the loop was between blocks."""
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=scripted_capture_factory({}), ticker=instant_ticker(0),
    )
    event = threading.Event()

    def factory(device_id, samplerate):
        yield _block()       # pushed: event not set yet
        event.set()          # simulates switch_device() running now
        yield _block()       # must NOT be pushed

    mgr._capture_factory = factory
    fifo = _CountingFifo()
    mgr._capture_loop("mic", "mic-dev", fifo, event)

    assert event.is_set()
    assert fifo.pushes == 1


def test_capture_loop_pushes_normally_before_any_switch(tmp_path):
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=scripted_capture_factory({}), ticker=instant_ticker(0),
    )
    _wire_fifo(mgr)
    event = threading.Event()

    def factory(device_id, samplerate):
        yield _block()

    mgr._capture_factory = factory
    mgr._capture_loop("mic", "mic-dev", mgr._fifos["mic"], event)
    assert mgr._fifos["mic"].available() > 0


def test_switch_device_restarts_track_and_records_new_device(tmp_path):
    blocks = {"mic-dev": [_block()], "mic-dev2": [_block()]}
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=scripted_capture_factory(blocks), ticker=instant_ticker(0),
    )
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    old = mgr._track_threads["mic"]
    old.join(timeout=5.0)

    mgr.switch_device("mic", "mic-dev2")

    assert mgr._track_device_ids["mic"] == "mic-dev2"
    assert mgr._track_threads["mic"] is not old
    assert mgr.current_device_ids() == {"mic": "mic-dev2", "system": "sys-dev"}
    assert rec.status == "recording"  # the session continues
    mgr._track_threads["mic"].join(timeout=5.0)
    mgr.stop_session()


def test_switch_device_returns_a_degraded_session_to_recording(tmp_path):
    from wisper_transcribe.recording_manager import load_recordings

    def factory(device_id, samplerate):
        if device_id == "bad-mic":
            raise RuntimeError("mic unplugged")
        return iter([_block()])

    mgr = LocalCaptureManager(data_dir=tmp_path, capture_factory=factory, ticker=instant_ticker(0))
    rec = mgr.start_session(None, "bad-mic", "sys-dev")
    mgr._track_threads["mic"].join(timeout=5.0)
    assert rec.status == "degraded"  # the dead mic degraded the session

    mgr.switch_device("mic", "good-mic")

    assert rec.status == "recording"
    assert load_recordings(tmp_path)[rec.id].status == "recording"
    mgr._track_threads["mic"].join(timeout=5.0)
    mgr.stop_session()


def test_switching_the_healthy_track_leaves_a_degraded_session_degraded(tmp_path):
    """The mic died; switching the system track doesn't make the session healthy."""
    def factory(device_id, samplerate):
        if device_id == "bad-mic":
            raise RuntimeError("mic unplugged")
        return iter([_block()])

    mgr = LocalCaptureManager(data_dir=tmp_path, capture_factory=factory, ticker=instant_ticker(0))
    rec = mgr.start_session(None, "bad-mic", "sys-dev")
    mgr._track_threads["mic"].join(timeout=5.0)
    assert rec.status == "degraded"

    mgr.switch_device("system", "sys-dev2")
    assert rec.status == "degraded"

    mgr.switch_device("mic", "good-mic")
    assert rec.status == "recording"
    mgr._track_threads["mic"].join(timeout=5.0)
    mgr.stop_session()


def test_switch_device_unknown_track_raises_and_changes_nothing(tmp_path):
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=scripted_capture_factory({}), ticker=instant_ticker(0),
    )
    mgr.start_session(None, "mic-dev", "sys-dev")
    with pytest.raises(ValueError):
        mgr.switch_device("webcam", "x")
    assert mgr._track_device_ids == {"mic": "mic-dev", "system": "sys-dev"}
    mgr.stop_session()


def test_switch_device_with_no_active_session_raises(tmp_path):
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=scripted_capture_factory({}), ticker=instant_ticker(0),
    )
    with pytest.raises(RuntimeError):
        mgr.switch_device("mic", "mic-dev")


def test_switch_device_keeps_writing_segments_for_the_session(tmp_path):
    """A switch only restarts one track's thread; the tick thread keeps writing
    the combined manifest with no interruption."""
    from wisper_transcribe.recording_manager import load_recordings

    n_ticks = 6
    blocks = {"mic-dev": [_block() for _ in range(n_ticks)]}
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=scripted_capture_factory(blocks), ticker=instant_ticker(n_ticks),
    )
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    mgr.switch_device("mic", "mic-dev")  # same id is a valid restart
    _run_session_to_completion(mgr)

    loaded = load_recordings(tmp_path)[rec.id]
    assert loaded.status == "completed"
    assert len(loaded.segment_manifest) >= 1



# ---------------------------------------------------------------------------
# _do_tick() direct unit tests -- deterministic, no threads
# ---------------------------------------------------------------------------

def _wire_manual_writers(mgr: LocalCaptureManager, tmp_path):
    mgr._fifos = {"mic": _ByteFifo(), "system": _ByteFifo()}
    mgr._writers = {
        "mic": SegmentedWavWriter(stream_dir=tmp_path / "mic"),
        "system": SegmentedWavWriter(stream_dir=tmp_path / "system"),
    }
    mgr._combined_writer = SegmentedWavWriter(stream_dir=tmp_path / "combined")


def _finalize_manual_writers(mgr: LocalCaptureManager):
    mgr._writers["mic"].finalize()
    mgr._writers["system"].finalize()
    mgr._combined_writer.finalize()


def test_do_tick_mixes_two_tracks_into_combined(tmp_path):
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=scripted_capture_factory({}), ticker=instant_ticker(0)
    )
    _wire_manual_writers(mgr, tmp_path)

    mgr._fifos["mic"].push(np.full(320, 1000, dtype="<i2").tobytes())
    mgr._fifos["system"].push(np.full(320, 2000, dtype="<i2").tobytes())

    mgr._do_tick()
    _finalize_manual_writers(mgr)

    _, _, _, _, combined_frames = _read_wav(sorted((tmp_path / "combined").glob("*.wav"))[0])
    assert np.all(np.frombuffer(combined_frames, dtype="<i2") == 3000)


def test_do_tick_pads_starved_track_with_silence(tmp_path):
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=scripted_capture_factory({}), ticker=instant_ticker(0)
    )
    _wire_manual_writers(mgr, tmp_path)

    mgr._fifos["mic"].push(np.full(320, 5000, dtype="<i2").tobytes())
    # system FIFO stays empty -- starved

    mgr._do_tick()
    _finalize_manual_writers(mgr)

    _, _, _, sys_nframes, sys_frames = _read_wav(sorted((tmp_path / "system").glob("*.wav"))[0])
    assert sys_nframes == 320
    assert np.all(np.frombuffer(sys_frames, dtype="<i2") == 0)

    _, _, _, _, combined_frames = _read_wav(sorted((tmp_path / "combined").glob("*.wav"))[0])
    assert np.all(np.frombuffer(combined_frames, dtype="<i2") == 5000)  # mic(5000) + silence(0)


def test_do_tick_overflow_drains_surplus_and_pads_other_track(tmp_path):
    """A FIFO past FIFO_CAP_BYTES drains its full surplus this tick; the
    other track's chunk is padded with silence to the same (larger) length
    so the mix stays a straight per-sample sum of equal-length arrays."""
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=scripted_capture_factory({}), ticker=instant_ticker(0)
    )
    _wire_manual_writers(mgr, tmp_path)

    overflow_samples = FIFO_CAP_BYTES // 2 + 500  # samples, past the cap
    mgr._fifos["mic"].push(np.full(overflow_samples, 100, dtype="<i2").tobytes())
    # system FIFO stays empty this tick

    mgr._do_tick()
    _finalize_manual_writers(mgr)

    _, _, _, mic_nframes, _ = _read_wav(sorted((tmp_path / "mic").glob("*.wav"))[0])
    _, _, _, sys_nframes, _ = _read_wav(sorted((tmp_path / "system").glob("*.wav"))[0])
    assert mic_nframes == sys_nframes == overflow_samples
    assert mic_nframes > 320  # confirms this tick drained more than the nominal 20ms


# ---------------------------------------------------------------------------
# Live-transcription sink tap
# ---------------------------------------------------------------------------

def test_do_tick_calls_live_sink_with_three_equal_length_tracks(tmp_path):
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=scripted_capture_factory({}), ticker=instant_ticker(0)
    )
    _wire_manual_writers(mgr, tmp_path)
    mgr._fifos["mic"].push(np.full(320, 1000, dtype="<i2").tobytes())
    mgr._fifos["system"].push(np.full(320, 2000, dtype="<i2").tobytes())

    calls = []
    mgr.set_live_sink(lambda mic, system, mixed: calls.append((mic, system, mixed)))
    mgr._do_tick()
    _finalize_manual_writers(mgr)

    assert len(calls) == 1
    mic, system, mixed = calls[0]
    assert len(mic) == len(system) == len(mixed) == 320 * 2
    assert np.all(np.frombuffer(mic, dtype="<i2") == 1000)
    assert np.all(np.frombuffer(system, dtype="<i2") == 2000)
    assert np.all(np.frombuffer(mixed, dtype="<i2") == 3000)


def test_do_tick_no_sink_registered_is_noop(tmp_path):
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=scripted_capture_factory({}), ticker=instant_ticker(0)
    )
    _wire_manual_writers(mgr, tmp_path)
    mgr._fifos["mic"].push(np.full(320, 1, dtype="<i2").tobytes())
    mgr._fifos["system"].push(np.full(320, 1, dtype="<i2").tobytes())
    mgr._do_tick()  # must not raise with no sink set
    _finalize_manual_writers(mgr)


def test_live_sink_exception_disables_sink_without_crashing_tick(tmp_path):
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=scripted_capture_factory({}), ticker=instant_ticker(0)
    )
    _wire_manual_writers(mgr, tmp_path)
    mgr._fifos["mic"].push(np.full(320, 1, dtype="<i2").tobytes())
    mgr._fifos["system"].push(np.full(320, 1, dtype="<i2").tobytes())

    calls = {"n": 0}

    def bad_sink(mic, system, mixed):
        calls["n"] += 1
        raise RuntimeError("boom")

    mgr.set_live_sink(bad_sink)
    mgr._do_tick()  # must not raise
    assert calls["n"] == 1
    assert mgr._live_sink is None  # disabled after the exception

    mgr._fifos["mic"].push(np.full(320, 1, dtype="<i2").tobytes())
    mgr._fifos["system"].push(np.full(320, 1, dtype="<i2").tobytes())
    mgr._do_tick()  # second tick proceeds fine with the sink cleared
    assert calls["n"] == 1


# ---------------------------------------------------------------------------
# Live level gauge (Record page noise-floor meter)
# ---------------------------------------------------------------------------

def test_get_and_reset_levels_defaults_to_zero(tmp_path):
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=scripted_capture_factory({}), ticker=instant_ticker(0)
    )
    assert mgr.get_and_reset_levels() == {"mic": 0.0, "system": 0.0}


def test_do_tick_updates_level_peaks(tmp_path):
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=scripted_capture_factory({}), ticker=instant_ticker(0)
    )
    _wire_manual_writers(mgr, tmp_path)
    mgr._fifos["mic"].push(np.full(320, 1000, dtype="<i2").tobytes())
    mgr._fifos["system"].push(np.full(320, 2000, dtype="<i2").tobytes())

    mgr._do_tick()
    _finalize_manual_writers(mgr)

    levels = mgr.get_and_reset_levels()
    assert levels == {"mic": 1000.0, "system": 2000.0}


def test_get_and_reset_levels_resets_after_read(tmp_path):
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=scripted_capture_factory({}), ticker=instant_ticker(0)
    )
    _wire_manual_writers(mgr, tmp_path)
    mgr._fifos["mic"].push(np.full(320, 1000, dtype="<i2").tobytes())
    mgr._fifos["system"].push(np.full(320, 1000, dtype="<i2").tobytes())
    mgr._do_tick()
    _finalize_manual_writers(mgr)

    mgr.get_and_reset_levels()
    assert mgr.get_and_reset_levels() == {"mic": 0.0, "system": 0.0}


def test_get_and_reset_levels_keeps_peak_across_multiple_ticks(tmp_path):
    """A quiet tick after a loud one must not erase the loud peak -- the
    gauge should reflect the loudest moment since the last poll, not the
    most recent tick."""
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=scripted_capture_factory({}), ticker=instant_ticker(0)
    )
    _wire_manual_writers(mgr, tmp_path)

    mgr._fifos["mic"].push(np.full(320, 3000, dtype="<i2").tobytes())
    mgr._fifos["system"].push(np.full(320, 3000, dtype="<i2").tobytes())
    mgr._do_tick()

    mgr._fifos["mic"].push(np.full(320, 10, dtype="<i2").tobytes())
    mgr._fifos["system"].push(np.full(320, 10, dtype="<i2").tobytes())
    mgr._do_tick()
    _finalize_manual_writers(mgr)

    assert mgr.get_and_reset_levels() == {"mic": 3000.0, "system": 3000.0}


def test_start_session_resets_stale_level_peaks(tmp_path):
    mgr = LocalCaptureManager(
        data_dir=tmp_path, capture_factory=scripted_capture_factory({}), ticker=instant_ticker(0)
    )
    mgr._level_peaks = {"mic": 500.0, "system": 500.0}
    mgr.start_session(None, "mic-1", "sys-1")
    try:
        assert mgr.get_and_reset_levels() == {"mic": 0.0, "system": 0.0}
    finally:
        mgr.stop_session()


def test_set_live_sink_replaces_and_clears():
    mgr = LocalCaptureManager(
        data_dir=".", capture_factory=scripted_capture_factory({}), ticker=instant_ticker(0)
    )
    sink = lambda mic, system, mixed: None
    mgr.set_live_sink(sink)
    assert mgr._live_sink is sink
    mgr.set_live_sink(None)
    assert mgr._live_sink is None


@pytest.fixture(autouse=True)
def trim_mock(monkeypatch):
    """Finalise would delete the segments and per-user tracks these tests read."""
    mock = MagicMock(return_value=0)
    monkeypatch.setattr("wisper_transcribe.web.local_capture.trim_recording_audio", mock)
    return mock


def test_finalise_trims_the_recording_audio(tmp_path, trim_mock):
    blocks = {"mic-dev": [_block() for _ in range(2)]}
    mgr = LocalCaptureManager(
        data_dir=tmp_path,
        capture_factory=scripted_capture_factory(blocks),
        ticker=instant_ticker(2),
    )
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    _run_session_to_completion(mgr)
    trim_mock.assert_called_once_with(rec.id, tmp_path)


def test_finalise_survives_a_failing_trim(tmp_path, trim_mock):
    trim_mock.side_effect = OSError("disk")
    blocks = {"mic-dev": [_block() for _ in range(2)]}
    mgr = LocalCaptureManager(
        data_dir=tmp_path,
        capture_factory=scripted_capture_factory(blocks),
        ticker=instant_ticker(2),
    )
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    _run_session_to_completion(mgr)
    assert load_recordings(tmp_path)[rec.id].status == "completed"


def test_finalise_clears_live_sink(tmp_path):
    n_ticks = 2
    blocks = {"mic-dev": [_block() for _ in range(n_ticks)]}
    mgr = LocalCaptureManager(
        data_dir=tmp_path,
        capture_factory=scripted_capture_factory(blocks),
        ticker=instant_ticker(n_ticks),
    )
    mgr.set_live_sink(lambda mic, system, mixed: None)
    mgr.start_session(None, "mic-dev", "sys-dev")
    _run_session_to_completion(mgr)
    assert mgr._live_sink is None


# ---------------------------------------------------------------------------
# Segment manifest + concurrent-append preservation
# ---------------------------------------------------------------------------

def test_combined_track_rotation_and_finalize_populate_segment_manifest(tmp_path, monkeypatch):
    """Each combined-track rotation in _do_tick, plus the final segment
    closed by _finalise, lands in Recording.segment_manifest as
    stream == "mixed"."""
    import functools

    import wisper_transcribe.web.local_capture as local_capture_module

    monkeypatch.setattr(
        local_capture_module,
        "SegmentedWavWriter",
        functools.partial(SegmentedWavWriter, segment_duration_s=0.1),
    )

    n_ticks = 13
    blocks = {"mic-dev": [_block() for _ in range(n_ticks)]}
    mgr = LocalCaptureManager(
        data_dir=tmp_path,
        capture_factory=scripted_capture_factory(blocks),
        ticker=instant_ticker(n_ticks),
    )
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    _run_session_to_completion(mgr)

    combined_dir = tmp_path / "recordings" / rec.id / "combined"
    segments_on_disk = sorted(combined_dir.glob("*.wav"))

    manifest = load_recordings(tmp_path)[rec.id].segment_manifest
    assert len(manifest) == len(segments_on_disk)
    assert all(seg.stream == "mixed" for seg in manifest)
    assert [seg.index for seg in manifest] == list(range(len(segments_on_disk)))


def test_marker_added_mid_session_survives_finalise(tmp_path):
    """A marker appended mid-session (from the route) survives the
    manager's own saves of its long-lived Recording object."""
    n_ticks = 5
    blocks = {"mic-dev": [_block() for _ in range(n_ticks)]}
    mgr = LocalCaptureManager(
        data_dir=tmp_path,
        capture_factory=scripted_capture_factory(blocks),
        ticker=instant_ticker(n_ticks),
    )
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    append_marker(rec.id, data_dir=tmp_path)
    _run_session_to_completion(mgr)

    loaded = load_recordings(tmp_path)[rec.id]
    assert len(loaded.markers) == 1


# ---------------------------------------------------------------------------
# _ByteFifo
# ---------------------------------------------------------------------------

def test_byte_fifo_drain_returns_less_than_requested_when_starved():
    fifo = _ByteFifo()
    fifo.push(b"\x01\x02")
    assert fifo.drain(10) == b"\x01\x02"
    assert fifo.available() == 0


def test_byte_fifo_push_empty_is_noop():
    fifo = _ByteFifo()
    fifo.push(b"")
    assert fifo.available() == 0


# ---------------------------------------------------------------------------
# enumerate_devices()
# ---------------------------------------------------------------------------

def test_enumerate_devices_unavailable_when_soundcard_not_installed(monkeypatch):
    monkeypatch.setitem(sys.modules, "soundcard", None)
    result = enumerate_devices()
    assert result == {
        "microphones": [],
        "loopbacks": [],
        "available": False,
        "default_microphone_id": "",
        "default_loopback_id": "",
    }


def _fake_device(id_: str, name: str, isloopback: bool = False):
    dev = MagicMock()
    dev.id = id_
    dev.name = name
    dev.isloopback = isloopback
    return dev


def test_enumerate_devices_splits_mics_and_loopbacks(monkeypatch):
    fake_sc = types.ModuleType("soundcard")
    fake_sc.all_microphones = MagicMock(return_value=[
        _fake_device("mic1", "Built-in Microphone", isloopback=False),
        _fake_device("loop1", "Speakers (loopback)", isloopback=True),
    ])
    fake_sc.default_microphone = MagicMock(return_value=_fake_device("mic1", "Built-in Microphone"))
    fake_sc.default_speaker = MagicMock(return_value=_fake_device("loop1", "Speakers (loopback)"))
    monkeypatch.setitem(sys.modules, "soundcard", fake_sc)

    result = enumerate_devices()
    assert result["available"] is True
    assert result["microphones"] == [{"id": "mic1", "name": "Built-in Microphone"}]
    assert result["loopbacks"] == [{"id": "loop1", "name": "Speakers (loopback)"}]
    assert result["default_microphone_id"] == "mic1"
    assert result["default_loopback_id"] == "loop1"


def test_enumerate_devices_default_ids_blank_when_lookup_fails(monkeypatch):
    fake_sc = types.ModuleType("soundcard")
    fake_sc.all_microphones = MagicMock(return_value=[
        _fake_device("mic1", "Built-in Microphone", isloopback=False),
    ])
    fake_sc.default_microphone = MagicMock(side_effect=RuntimeError("no default"))
    fake_sc.default_speaker = MagicMock(side_effect=RuntimeError("no default"))
    monkeypatch.setitem(sys.modules, "soundcard", fake_sc)

    result = enumerate_devices()
    assert result["available"] is True
    assert result["default_microphone_id"] == ""
    assert result["default_loopback_id"] == ""


def test_enumerate_devices_recognizes_virtual_loopback_drivers_by_name(monkeypatch):
    # macOS: soundcard's isloopback flag never fires (CoreAudio has no true
    # loopback), so a virtual driver like BlackHole must be recognized by name.
    fake_sc = types.ModuleType("soundcard")
    fake_sc.all_microphones = MagicMock(return_value=[
        _fake_device("mic1", "MacBook Pro Microphone", isloopback=False),
        _fake_device("bh1", "BlackHole 16ch", isloopback=False),
        _fake_device("sf1", "Soundflower (2ch)", isloopback=False),
        _fake_device("la1", "Loopback Audio", isloopback=False),
    ])
    monkeypatch.setitem(sys.modules, "soundcard", fake_sc)

    result = enumerate_devices()
    assert result["microphones"] == [{"id": "mic1", "name": "MacBook Pro Microphone"}]
    assert result["loopbacks"] == [
        {"id": "bh1", "name": "BlackHole 16ch"},
        {"id": "sf1", "name": "Soundflower (2ch)"},
        {"id": "la1", "name": "Loopback Audio"},
    ]


def test_enumerate_devices_degrades_to_unavailable_on_exception(monkeypatch):
    fake_sc = types.ModuleType("soundcard")
    fake_sc.all_microphones = MagicMock(side_effect=RuntimeError("boom"))
    monkeypatch.setitem(sys.modules, "soundcard", fake_sc)

    result = enumerate_devices()
    assert result == {
        "microphones": [],
        "loopbacks": [],
        "available": False,
        "default_microphone_id": "",
        "default_loopback_id": "",
    }


# ---------------------------------------------------------------------------
# Jitter buffer, soft limiter, WASAPI buffer size, discontinuity counting
# ---------------------------------------------------------------------------

def _tick_with(mgr, push: bool, value: int = 1000):
    """Feed one 20 ms chunk to both tracks (unless ``push`` is False, i.e. the
    capture threads are stalled), then run one tick."""
    if push:
        mgr._fifos["mic"].push(np.full(320, value, dtype="<i2").tobytes())
        mgr._fifos["system"].push(np.full(320, value, dtype="<i2").tobytes())
    mgr._do_tick()


def _track_samples(tmp_path, track):
    frames = b"".join(_read_wav(p)[4] for p in sorted((tmp_path / track).glob("*.wav")))
    return np.frombuffer(frames, dtype="<i2")


def _first_sound(samples) -> int:
    return int(np.argmax(samples != 0))


def _stall_then_burst(mgr):
    """Steady capture, then a stall: three back-to-back catch-up ticks with no
    data, then the capture threads push their backlog at once."""
    for _ in range(10):
        _tick_with(mgr, push=True)
    for _ in range(3):
        _tick_with(mgr, push=False)
    for _ in range(3):
        mgr._fifos["mic"].push(np.full(320, 1000, dtype="<i2").tobytes())
        mgr._fifos["system"].push(np.full(320, 1000, dtype="<i2").tobytes())
    for _ in range(10):
        _tick_with(mgr, push=True)


def _manual_manager(tmp_path, jitter_s):
    mgr = LocalCaptureManager(data_dir=tmp_path, capture_factory=scripted_capture_factory({}),
                              ticker=instant_ticker(0), jitter_s=jitter_s)
    _wire_manual_writers(mgr, tmp_path)
    return mgr


def test_without_a_jitter_buffer_a_stall_inserts_zeros_mid_speech(tmp_path):
    """The bug the buffer fixes: catch-up ticks pad empty FIFOs with zeros."""
    mgr = _manual_manager(tmp_path, jitter_s=0)
    _stall_then_burst(mgr)
    _finalize_manual_writers(mgr)
    mic = _track_samples(tmp_path, "mic")
    assert np.any(mic[_first_sound(mic):] == 0)


def test_jitter_buffer_rides_out_a_stall_without_inserting_zeros(tmp_path):
    mgr = _manual_manager(tmp_path, jitter_s=0.1)   # 5 ticks deep
    _stall_then_burst(mgr)
    _finalize_manual_writers(mgr)

    assert mgr._underruns == {"mic": 0, "system": 0}
    starts = {}
    for track in ("mic", "system"):
        samples = _track_samples(tmp_path, track)
        starts[track] = _first_sound(samples)
        assert starts[track] > 0                               # silent while priming
        assert np.all(samples[starts[track]:] == 1000), track  # then no holes
    assert starts["mic"] == starts["system"]                   # tracks stay aligned


def test_jitter_buffer_underrun_pads_and_reprimes(tmp_path):
    mgr = _manual_manager(tmp_path, jitter_s=0.04)  # 2 ticks deep
    _tick_with(mgr, push=True)                      # 1 chunk: not primed yet
    assert mgr._primed["mic"] is False
    _tick_with(mgr, push=True)                      # 2 chunks: primed, drains 1
    assert mgr._primed["mic"] is True
    for _ in range(3):                              # a stall longer than the buffer
        _tick_with(mgr, push=False)
    assert mgr._underruns["mic"] == 1 and mgr._primed["mic"] is False
    _tick_with(mgr, push=True)                      # refilling: still silent
    assert mgr._primed["mic"] is False
    _tick_with(mgr, push=True)
    assert mgr._primed["mic"] is True
    _finalize_manual_writers(mgr)
    assert len(_track_samples(tmp_path, "mic")) == 7 * 320   # wall-clock continuous


def test_switching_a_device_reprimes_that_track(tmp_path):
    mgr = LocalCaptureManager(data_dir=tmp_path, capture_factory=scripted_capture_factory({}),
                              ticker=instant_ticker(0), jitter_s=0.04)
    mgr.start_session(None, "mic-dev", "sys-dev")
    try:
        mgr._primed = {"mic": True, "system": True}
        mgr.switch_device("mic", "mic-2")
        assert mgr._primed == {"mic": False, "system": True}
    finally:
        mgr.stop_session()


def test_flush_drains_what_the_jitter_buffer_holds(tmp_path):
    mgr = _manual_manager(tmp_path, jitter_s=0.25)
    mgr._fifos["mic"].push(np.full(3 * 320, 700, dtype="<i2").tobytes())   # never primed
    mgr._do_tick(flush=True)
    _finalize_manual_writers(mgr)
    assert np.all(_track_samples(tmp_path, "mic") == 700)
    assert len(_track_samples(tmp_path, "mic")) == 3 * 320
    assert len(_track_samples(tmp_path, "system")) == 3 * 320             # padded to match


def test_stop_session_keeps_the_audio_still_in_the_jitter_buffer(tmp_path):
    n = 5
    blocks = {"mic-dev": [_block() for _ in range(n)], "sys-dev": [_block() for _ in range(n)]}
    mgr = LocalCaptureManager(data_dir=tmp_path, capture_factory=scripted_capture_factory(blocks),
                              ticker=instant_ticker(0), jitter_s=0.25)
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    _run_session_to_completion(mgr)   # no ticks ran: everything is still buffered
    # The resampler's filter still holds the last 10 samples (0.6 ms).
    assert combined_frames(rec.combined_path) == n * 320 - 10


def test_soft_limit_passes_normal_levels_and_never_wraps():
    from wisper_transcribe.web.local_capture import LIMIT_KNEE, soft_limit

    knee = int(LIMIT_KNEE * 32767)
    quiet = np.array([0, 1, -1, 3000, -3000, knee, -knee], dtype=np.int32)
    assert np.array_equal(soft_limit(quiet), quiet.astype("<i2"))

    loud = np.array([knee + 1, 40000, 65534, -40000, -65536], dtype=np.int32)
    out = soft_limit(loud).astype(np.int32)
    assert np.all(np.sign(out) == np.sign(loud))             # no wrap-around
    assert np.all(np.abs(out) <= 32767)
    assert np.all(np.abs(out) > knee)
    assert out[1] < out[2]                                    # still monotonic


def _fake_soundcard(monkeypatch, recorder_calls, emit_warning=False):
    """A stand-in ``soundcard`` module whose recorder hands back silent blocks."""
    class FakeWarning(RuntimeWarning):
        pass

    class _Recorder:
        def __init__(self, **kw):
            recorder_calls.append(kw)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def record(self, numframes=None):
            import warnings as _w
            if emit_warning:
                _w.warn("data discontinuity in recording", FakeWarning)
            return np.zeros((960, 2), dtype=np.float32)

    class _Mic:
        def recorder(self, **kw):
            return _Recorder(**kw)

    fake = types.ModuleType("soundcard")
    fake.SoundcardRuntimeWarning = FakeWarning
    fake.get_microphone = lambda id, include_loopback: _Mic()
    monkeypatch.setitem(sys.modules, "soundcard", fake)
    return fake


@pytest.fixture
def fresh_warning_counter(monkeypatch):
    """Let _install_discontinuity_counter() install against the fake module,
    and undo its global warnings changes afterwards."""
    import warnings
    import wisper_transcribe.web.local_capture as lc
    monkeypatch.setattr(lc, "_counter_installed", False)
    monkeypatch.setattr(warnings, "showwarning", warnings.showwarning)
    monkeypatch.setattr(warnings, "filters", list(warnings.filters))
    monkeypatch.setattr(lc, "_com_init", lambda: None)
    monkeypatch.setattr(lc, "_com_uninit", lambda: None)
    lc.take_discontinuities()
    yield lc
    lc.take_discontinuities()


@pytest.mark.parametrize("platform, expected", [
    ("win32", {"samplerate": 48000, "blocksize": 24000}),
    ("linux", {"samplerate": 48000}),
    ("darwin", {"samplerate": 48000}),
])
def test_capture_factory_opens_a_half_second_wasapi_buffer_on_windows(
        monkeypatch, fresh_warning_counter, platform, expected):
    lc = fresh_warning_counter
    calls = []
    _fake_soundcard(monkeypatch, calls)
    monkeypatch.setattr(lc.sys, "platform", platform)
    gen = lc._soundcard_capture_factory("dev", 48000)
    next(gen)
    gen.close()
    assert calls == [expected]


def test_discontinuity_warnings_are_counted_per_track_not_printed(
        monkeypatch, capsys, fresh_warning_counter):
    lc = fresh_warning_counter
    _fake_soundcard(monkeypatch, [], emit_warning=True)

    def _capture(n):
        gen = lc._soundcard_capture_factory("dev", 48000)
        for _ in range(n):
            next(gen)
        gen.close()

    t = threading.Thread(target=_capture, args=(3,), name="local-capture-system-abcd1234")
    t.start()
    t.join()

    assert lc.take_discontinuities() == {"system": 3}
    assert lc.take_discontinuities() == {}
    assert "discontinuity" not in capsys.readouterr().err


def test_other_warnings_still_reach_the_previous_handler(monkeypatch, fresh_warning_counter):
    import warnings
    lc = fresh_warning_counter
    _fake_soundcard(monkeypatch, [])
    seen = []
    monkeypatch.setattr(warnings, "showwarning", lambda *a, **k: seen.append(a[0]))
    lc._install_discontinuity_counter()
    warnings.warn_explicit("unrelated", UserWarning, "x.py", 1)
    assert [str(m) for m in seen] == ["unrelated"]


def _match_like_coreaudio(devices: dict):
    """soundcard's CoreAudio matching: exact id, then substring of a name."""
    def _get(id, include_loopback):
        if id in devices:
            return devices[id]
        for name in devices.values():
            if id in name:
                return name
        raise IndexError(id)
    return MagicMock(get_microphone=_get)


def test_get_microphone_by_id_looks_up_macos_ids_as_numbers():
    """The <select> returns CoreAudio's integer ids as strings. Looked up as a
    string, "55" is also part of the other device's name."""
    from wisper_transcribe.web.local_capture import _get_microphone_by_id

    sc = _match_like_coreaudio({41: "Scarlett 455", 55: "Built-in Microphone"})
    assert _get_microphone_by_id(sc, "55") == "Built-in Microphone"


def test_get_microphone_by_id_reraises_for_non_numeric_id():
    from wisper_transcribe.web.local_capture import _get_microphone_by_id

    sc = MagicMock()
    sc.get_microphone.side_effect = IndexError("nope")
    with pytest.raises(IndexError):
        _get_microphone_by_id(sc, "{0.0.1.00000000}.{abc}")
    assert sc.get_microphone.call_count == 1


# ---------------------------------------------------------------------------
# A device or disk that fails without ending the session
# ---------------------------------------------------------------------------

def _wait_for(condition, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def _short_ticker():
    """Real-time ticks, sped up."""
    while True:
        time.sleep(0.002)
        yield


class _Device:
    """A device that delivers blocks until told to go quiet, then blocks in
    ``record()`` without an error, as CoreAudio does for an unplugged one."""

    def __init__(self):
        self.live = threading.Event()
        self.live.set()
        self.released = threading.Event()

    def factory(self, device_id, samplerate):
        while not self.released.is_set():
            if device_id != "mic-dev" or self.live.wait(0.01):
                time.sleep(0.002)
                yield _block()


@pytest.fixture
def device():
    d = _Device()
    yield d
    d.released.set()


def test_a_device_that_goes_silent_degrades_the_session_until_it_returns(tmp_path, monkeypatch, device):
    monkeypatch.setattr("wisper_transcribe.web.local_capture.DEVICE_SILENT_S", 0.2)
    mgr = LocalCaptureManager(data_dir=tmp_path, capture_factory=device.factory, ticker=_short_ticker)
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    _wait_for(lambda: mgr._ticks > 20)
    assert rec.status == "recording"

    device.live.clear()
    _wait_for(lambda: load_recordings(tmp_path)[rec.id].status == "degraded")
    device.live.set()
    _wait_for(lambda: load_recordings(tmp_path)[rec.id].status == "recording")
    mgr.stop_session()
    assert load_recordings(tmp_path)[rec.id].status == "completed"


def test_stop_does_not_wait_long_for_blocked_devices(tmp_path, monkeypatch):
    monkeypatch.setattr("wisper_transcribe.web.local_capture._CAPTURE_JOIN_S", 0.2)
    release = threading.Event()

    def _blocked(device_id, samplerate):
        release.wait(30)
        yield _block()

    mgr = LocalCaptureManager(data_dir=tmp_path, capture_factory=_blocked, ticker=_short_ticker)
    mgr.start_session(None, "mic-dev", "sys-dev")
    started = time.monotonic()
    mgr.stop_session()
    release.set()
    assert time.monotonic() - started < 2.0  # both threads share one deadline


def test_stop_and_switch_wait_for_the_capture_thread(tmp_path):
    """A thread in the middle of a block finishes before the session is saved."""
    def _slow(device_id, samplerate):
        while True:
            time.sleep(0.1)
            yield _block()

    mgr = LocalCaptureManager(data_dir=tmp_path, capture_factory=_slow, ticker=_short_ticker)
    mgr.start_session(None, "mic-dev", "sys-dev")
    before = mgr._track_threads["mic"]
    mgr.switch_device("mic", "mic-2")
    assert not before.is_alive()
    threads = list(mgr._capture_threads)
    mgr.stop_session()
    assert not any(t.is_alive() for t in threads)


def test_an_error_in_one_tick_does_not_end_the_recording(tmp_path, monkeypatch, device):
    mgr = LocalCaptureManager(data_dir=tmp_path, capture_factory=device.factory, ticker=_short_ticker)
    real, failures = mgr._do_tick, []

    def _do_tick(flush=False):
        if 10 <= mgr._ticks < 15:
            failures.append(1)
            raise ValueError("unexpected")
        real(flush)

    monkeypatch.setattr(mgr, "_do_tick", _do_tick)
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    _wait_for(lambda: mgr._ticks > 40)
    assert len(failures) == 5
    assert rec.status == "degraded"
    mgr.stop_session()
    assert combined_frames(rec.combined_path) > 25 * 320


def test_a_disk_error_loses_no_audio_and_clears_when_it_ends(tmp_path, monkeypatch, device):
    from wisper_transcribe.web.audio_writer import SegmentedWavWriter as Writer

    mgr = LocalCaptureManager(data_dir=tmp_path, capture_factory=device.factory, ticker=_short_ticker)
    disk_full, real = threading.Event(), Writer._append

    def _append(self, pcm):
        if disk_full.is_set():
            self._abandon_segment()
            raise OSError(28, "No space left on device")
        real(self, pcm)

    monkeypatch.setattr(Writer, "_append", _append)
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    _wait_for(lambda: mgr._ticks > 10)
    disk_full.set()
    _wait_for(lambda: rec.status == "degraded")
    seen = mgr._ticks
    _wait_for(lambda: mgr._ticks > seen + 10)
    disk_full.clear()
    _wait_for(lambda: rec.status == "recording")
    mgr.stop_session()
    assert combined_frames(rec.combined_path) >= mgr._ticks * 320


def test_two_stops_finalise_once(tmp_path, monkeypatch):
    mgr = LocalCaptureManager(data_dir=tmp_path, capture_factory=scripted_capture_factory({}),
                              ticker=instant_ticker(5))
    calls, real = [], mgr._finalise

    def _finalise(recording):
        calls.append(1)
        time.sleep(0.2)
        real(recording)

    monkeypatch.setattr(mgr, "_finalise", _finalise)
    mgr.start_session(None, "mic-dev", "sys-dev")
    stops = [threading.Thread(target=mgr.stop_session) for _ in range(2)]
    for t in stops:
        t.start()
    for t in stops:
        t.join()
    assert calls == [1]


def test_a_failed_join_leaves_the_recording_recoverable(tmp_path, monkeypatch):
    monkeypatch.setattr("wisper_transcribe.web.local_capture.concat_wav_segments",
                        MagicMock(side_effect=OSError(28, "No space left on device")))
    mgr = LocalCaptureManager(data_dir=tmp_path, capture_factory=scripted_capture_factory({}),
                              ticker=instant_ticker(5))
    rec = mgr.start_session(None, "mic-dev", "sys-dev")
    _run_session_to_completion(mgr)
    assert load_recordings(tmp_path)[rec.id].status == "failed"

    recovered = recover_recording(rec.id, tmp_path)
    assert recovered.status == "completed"
    assert combined_frames(recovered.combined_path) == 5 * 320
