"""Tests for web/live_transcribe.py — Live local transcription.

WhisperModel is mocked throughout (CLAUDE.md: no GPU/network/real audio in
tests). faster_whisper's Silero VAD ONNX model ships bundled with the
package (no network, cheap CPU inference) so `find_commit_boundary`'s
force-cut/min-duration paths and the pure-silence case use the real VAD
unmocked (unambiguous on all-zero input); the "speech then trailing
silence" cut-point arithmetic is tested with `get_speech_timestamps`
mocked so the test doesn't depend on synthetic audio actually crossing a
real speech-detection confidence threshold.
"""
from __future__ import annotations

import threading
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from wisper_transcribe.web.live_transcribe import (
    NOISE_FLOOR_RMS,
    RATE,
    LiveLine,
    LiveRingBuffer,
    attribute_speaker,
    commit_and_transcribe,
    find_commit_boundary,
    run_live_loop,
    transcribe_array,
)


def _tone_i16(seconds: float, value: int = 1000) -> bytes:
    n = int(seconds * RATE)
    return np.full(n, value, dtype="<i2").tobytes()


def _silence_i16(seconds: float) -> bytes:
    return _tone_i16(seconds, value=0)


# ---------------------------------------------------------------------------
# Level scale (0-100, pinned to 0 dBFS)
# ---------------------------------------------------------------------------

def test_level_scale_is_pinned_to_full_scale_and_minus_60_dbfs():
    from wisper_transcribe.web.live_transcribe import FULL_SCALE, level_from_rms

    assert level_from_rms(FULL_SCALE) == 100.0           # 0 dBFS
    assert level_from_rms(FULL_SCALE * 10) == 100.0      # clamped above full scale
    assert level_from_rms(FULL_SCALE / 1000) == 0.0      # -60 dBFS
    assert level_from_rms(0.0) == 0.0                    # silence
    assert level_from_rms(FULL_SCALE / 10) == pytest.approx(200 / 3)  # -20 dBFS


def test_level_scale_is_logarithmic():
    """Each tenfold rise in RMS (20 dB) adds the same 33.3 points."""
    from wisper_transcribe.web.live_transcribe import level_from_rms

    assert level_from_rms(1000) - level_from_rms(100) == pytest.approx(100 / 3)
    assert level_from_rms(3000) - level_from_rms(300) == pytest.approx(100 / 3)


@pytest.mark.parametrize("level", [1, 25, 32, 50, 99, 100])
def test_rms_from_level_inverts_level_from_rms(level):
    from wisper_transcribe.web.live_transcribe import level_from_rms, rms_from_level

    assert level_from_rms(rms_from_level(level)) == pytest.approx(level)


def test_level_zero_means_no_floor():
    from wisper_transcribe.web.live_transcribe import rms_from_level

    assert rms_from_level(0) == 0.0
    assert rms_from_level(-10) == 0.0


def test_default_noise_floor_keeps_its_old_strength():
    """The default moved from 300 RMS to level 32: within a few RMS of it."""
    assert NOISE_FLOOR_RMS == pytest.approx(300, abs=5)


# ---------------------------------------------------------------------------
# LiveRingBuffer
# ---------------------------------------------------------------------------

def test_ring_buffer_push_and_snapshot():
    buf = LiveRingBuffer()
    buf.push(_tone_i16(0.02, 1), _tone_i16(0.02, 2), _tone_i16(0.02, 3))
    mic, system, mixed, elapsed = buf.snapshot()
    assert len(mixed) == 320 * 2  # 320 samples * 2 bytes
    assert elapsed == pytest.approx(0.02)


def test_ring_buffer_push_empty_mixed_is_noop():
    buf = LiveRingBuffer()
    buf.push(b"", b"", b"")
    assert len(buf) == 0


def test_ring_buffer_drop_prefix_keeps_tracks_aligned():
    buf = LiveRingBuffer()
    buf.push(_tone_i16(0.02, 1), _tone_i16(0.02, 2), _tone_i16(0.02, 3))
    buf.push(_tone_i16(0.02, 4), _tone_i16(0.02, 5), _tone_i16(0.02, 6))
    buf.drop_prefix(320 * 2)  # drop the first tick's worth
    mic, system, mixed, _ = buf.snapshot()
    assert len(mic) == len(system) == len(mixed) == 320 * 2
    assert np.frombuffer(mic, dtype="<i2")[0] == 4
    assert np.frombuffer(system, dtype="<i2")[0] == 5
    assert np.frombuffer(mixed, dtype="<i2")[0] == 6



def test_ring_buffer_keeps_only_the_newest_max_buffer_s():
    """A live job queued behind another job doesn't read the buffer: it keeps
    the newest MAX_BUFFER_S, aligned, with elapsed time still counting the
    whole session so later lines are stamped right."""
    from wisper_transcribe.web.live_transcribe import MAX_BUFFER_S

    buf = LiveRingBuffer()
    for second in range(int(MAX_BUFFER_S) + 30):
        v = second + 1
        buf.push(_tone_i16(1.0, v), _tone_i16(1.0, -v), _tone_i16(1.0, v))
    mic, system, mixed, elapsed = buf.snapshot()

    assert len(mic) == len(system) == len(mixed) == int(MAX_BUFFER_S * RATE) * 2
    assert np.frombuffer(mixed, dtype="<i2")[0] == 31  # the first 30 s were dropped
    assert np.frombuffer(system, dtype="<i2")[0] == -31
    assert elapsed == pytest.approx(MAX_BUFFER_S + 30)
    chunk_start_s = elapsed - len(mixed) / 2 / RATE
    assert chunk_start_s == pytest.approx(30.0)

def test_ring_buffer_len():
    buf = LiveRingBuffer()
    assert len(buf) == 0
    buf.push(_tone_i16(0.02), _tone_i16(0.02), _tone_i16(0.02))
    assert len(buf) == 320 * 2


# ---------------------------------------------------------------------------
# find_commit_boundary
# ---------------------------------------------------------------------------

def test_find_commit_boundary_below_min_duration_returns_none():
    mixed = np.frombuffer(_silence_i16(0.1), dtype="<i2")
    assert find_commit_boundary(mixed) is None


def test_find_commit_boundary_pure_silence_not_ready():
    """Real (unmocked) VAD: all-zero input is unambiguously non-speech."""
    mixed = np.frombuffer(_silence_i16(2.0), dtype="<i2")
    assert find_commit_boundary(mixed) is None


def test_find_commit_boundary_force_cuts_at_15s():
    mixed = np.frombuffer(_silence_i16(15.0), dtype="<i2")
    cut = find_commit_boundary(mixed)
    assert cut == len(mixed)


def test_find_commit_boundary_cuts_after_trailing_silence_gap():
    """Only the last _VAD_WINDOW_S seconds of the buffer are scanned (see
    find_commit_boundary's docstring) -- the mocked VAD result is expressed
    in tail-relative coordinates, and the returned cut is absolute."""
    from wisper_transcribe.web.live_transcribe import _VAD_WINDOW_S

    n = int(2.0 * RATE)
    mixed = np.zeros(n, dtype="<i2")
    window_samples = int(_VAD_WINDOW_S * RATE)
    offset = n - window_samples
    tail_relative_end = int(1.0 * RATE)  # 0.6s of trailing silence within the tail
    fake_timestamps = [{"start": 0, "end": tail_relative_end}]
    with patch("faster_whisper.vad.get_speech_timestamps", return_value=fake_timestamps):
        cut = find_commit_boundary(mixed)
    assert cut == offset + tail_relative_end


def test_find_commit_boundary_only_scans_tail_window_not_whole_buffer():
    """The actual point of the windowing: a 10s buffer should hand VAD only
    ~_VAD_WINDOW_S seconds, not all 10 -- this is what keeps repeated
    polling from being O(n^2) across a session."""
    from wisper_transcribe.web.live_transcribe import _VAD_WINDOW_S

    n = int(10.0 * RATE)  # under FORCE_CUT_S=15s, so VAD does get called
    mixed = np.zeros(n, dtype="<i2")
    with patch("faster_whisper.vad.get_speech_timestamps", return_value=[]) as mock_vad:
        find_commit_boundary(mixed)

    scanned_audio = mock_vad.call_args.args[0]
    assert len(scanned_audio) == int(_VAD_WINDOW_S * RATE)
    assert len(scanned_audio) < n


def test_find_commit_boundary_waits_when_trailing_silence_too_short():
    n = int(1.2 * RATE)
    mixed = np.zeros(n, dtype="<i2")
    # speech ends 0.2s before buffer end -- below SILENCE_GAP_S (0.6s)
    fake_timestamps = [{"start": 0, "end": int(1.0 * RATE)}]
    with patch("faster_whisper.vad.get_speech_timestamps", return_value=fake_timestamps):
        cut = find_commit_boundary(mixed)
    assert cut is None


# ---------------------------------------------------------------------------
# attribute_speaker
# ---------------------------------------------------------------------------

def test_attribute_speaker_mic_dominant_is_you():
    mic = np.full(100, 5000, dtype="<i2")
    system = np.full(100, 100, dtype="<i2")
    assert attribute_speaker(mic, system) == "You"


def test_attribute_speaker_system_dominant_is_other():
    mic = np.full(100, 100, dtype="<i2")
    system = np.full(100, 5000, dtype="<i2")
    assert attribute_speaker(mic, system) == "Other"


def test_attribute_speaker_both_silent_returns_none():
    """Both tracks below the noise floor return None rather than mic_label,
    so background noise isn't attributed to the mic owner."""
    mic = np.zeros(100, dtype="<i2")
    system = np.zeros(100, dtype="<i2")
    assert attribute_speaker(mic, system) is None


def test_attribute_speaker_empty_spans_returns_none():
    assert attribute_speaker(np.array([], dtype="<i2"), np.array([], dtype="<i2")) is None


def test_attribute_speaker_both_below_noise_floor_returns_none():
    """Quiet room tone / mic self-noise on both tracks (nonzero, but below
    the floor) is dropped rather than attributed to either side."""
    mic = np.full(100, 50, dtype="<i2")
    system = np.full(100, 30, dtype="<i2")
    assert attribute_speaker(mic, system, noise_floor=150.0) is None


def test_attribute_speaker_quiet_but_above_floor_still_attributed():
    """A quiet but real voice (above the floor) is still attributed
    normally, not dropped -- the floor only catches noise below it."""
    mic = np.full(100, 200, dtype="<i2")
    system = np.full(100, 30, dtype="<i2")
    assert attribute_speaker(mic, system, noise_floor=150.0) == "You"


def test_attribute_speaker_custom_mic_label():
    """A pinned mic: mic-dominant lines use the given label instead
    of the generic 'You'."""
    mic = np.full(100, 5000, dtype="<i2")
    system = np.full(100, 100, dtype="<i2")
    assert attribute_speaker(mic, system, mic_label="Brandon") == "Brandon"
    assert attribute_speaker(system, mic, mic_label="Brandon") == "Other"


# ---------------------------------------------------------------------------
# transcribe_array / commit_and_transcribe (mocked WhisperModel)
# ---------------------------------------------------------------------------

def _install_fake_model(monkeypatch, segments):
    from wisper_transcribe import transcriber as _transcriber

    fake_model = MagicMock()
    fake_model.transcribe.return_value = (segments, MagicMock())
    monkeypatch.setattr(_transcriber, "_model", fake_model)
    monkeypatch.setattr(_transcriber, "_model_key", ("base", "cpu", "auto"))
    monkeypatch.setattr("wisper_transcribe.config.get_device", lambda: "cpu")
    return fake_model


def _fake_whisper_segment(start, end, text):
    seg = MagicMock()
    seg.start = start
    seg.end = end
    seg.text = text
    return seg


def test_transcribe_array_returns_transcription_segments(monkeypatch):
    _install_fake_model(monkeypatch, [_fake_whisper_segment(0.0, 1.0, "hello there")])
    audio = np.zeros(RATE, dtype=np.float32)
    result = transcribe_array(audio, model_size="base", device="cpu")
    assert len(result) == 1
    assert result[0].text == "hello there"


def test_transcribe_array_passes_hotwords_as_one_string(monkeypatch):
    model = _install_fake_model(monkeypatch, [])
    transcribe_array(np.zeros(RATE, dtype=np.float32), device="cpu", hotwords=["Kyra", "Golarion"])
    assert model.transcribe.call_args.kwargs["hotwords"] == "Kyra, Golarion"


def test_transcribe_array_without_hotwords_passes_none(monkeypatch):
    model = _install_fake_model(monkeypatch, [])
    transcribe_array(np.zeros(RATE, dtype=np.float32), device="cpu")
    assert model.transcribe.call_args.kwargs["hotwords"] is None


def test_run_live_loop_passes_hotwords_to_every_chunk(monkeypatch):
    model = _install_fake_model(monkeypatch, [_fake_whisper_segment(0.0, 1.0, "yo")])
    buf = LiveRingBuffer()
    buf.push(_tone_i16(1.0, 1000), _silence_i16(1.0), _tone_i16(1.0, 1000))
    buf.push(_silence_i16(1.0), _silence_i16(1.0), _silence_i16(1.0))
    stop_event = threading.Event()
    with patch("faster_whisper.vad.get_speech_timestamps", return_value=[{"start": 0, "end": RATE}]):
        run_live_loop(buf, stop_event, lambda line: stop_event.set(), hotwords=["Kyra"],
                      model_size="base", device="cpu", poll_interval_s=0.0, sleep_fn=lambda s: None)
    assert model.transcribe.call_args.kwargs["hotwords"] == "Kyra"


def test_transcribe_array_skips_blank_segments(monkeypatch):
    _install_fake_model(monkeypatch, [_fake_whisper_segment(0.0, 1.0, "   ")])
    audio = np.zeros(RATE, dtype=np.float32)
    result = transcribe_array(audio, model_size="base", device="cpu")
    assert result == []


def test_commit_and_transcribe_attributes_by_dominant_track(monkeypatch):
    _install_fake_model(monkeypatch, [_fake_whisper_segment(0.0, 0.5, "hi")])
    n = int(0.5 * RATE)
    mic_bytes = np.full(n, 5000, dtype="<i2").tobytes()
    system_bytes = np.full(n, 0, dtype="<i2").tobytes()
    mixed_bytes = np.full(n, 2500, dtype="<i2").tobytes()

    lines = commit_and_transcribe(
        mic_bytes, system_bytes, mixed_bytes, chunk_start_s=10.0,
        model_size="base", device="cpu",
    )
    assert len(lines) == 1
    assert lines[0].speaker == "You"
    assert lines[0].text == "hi"
    assert lines[0].start_s == pytest.approx(10.0)
    assert lines[0].end_s == pytest.approx(10.5)


def test_commit_and_transcribe_uses_custom_mic_label(monkeypatch):
    _install_fake_model(monkeypatch, [_fake_whisper_segment(0.0, 0.5, "hi")])
    n = int(0.5 * RATE)
    mic_bytes = np.full(n, 5000, dtype="<i2").tobytes()
    system_bytes = np.full(n, 0, dtype="<i2").tobytes()
    mixed_bytes = np.full(n, 2500, dtype="<i2").tobytes()

    lines = commit_and_transcribe(
        mic_bytes, system_bytes, mixed_bytes, chunk_start_s=0.0,
        model_size="base", device="cpu", mic_label="Brandon",
    )
    assert lines[0].speaker == "Brandon"


class _FakeLabeler:
    def __init__(self, name):
        self.name = name
        self.spans = []

    def label(self, span):
        self.spans.append(span)
        return self.name


def _two_lines(monkeypatch):
    """A chunk whose first line is mic-dominant and second system-dominant."""
    _install_fake_model(monkeypatch, [
        _fake_whisper_segment(0.0, 1.0, "mine"),
        _fake_whisper_segment(1.0, 2.0, "theirs"),
    ])
    n = RATE
    mic = np.concatenate([np.full(n, 5000), np.zeros(n)]).astype("<i2").tobytes()
    system = np.concatenate([np.zeros(n), np.full(n, 5000)]).astype("<i2").tobytes()
    return mic, system, system


def test_commit_and_transcribe_labeler_names_only_other_lines(monkeypatch):
    mic, system, mixed = _two_lines(monkeypatch)
    labeler = _FakeLabeler("Alice")
    lines = commit_and_transcribe(mic, system, mixed, chunk_start_s=0.0, device="cpu",
                                  labeler=labeler)
    assert [line.speaker for line in lines] == ["You", "Alice"]
    assert len(labeler.spans) == 1
    assert len(labeler.spans[0]) == RATE  # the system track over that line only


def test_commit_and_transcribe_detects_voices_on_the_mic(monkeypatch):
    """A detected mic line is matched on the mic track, not the system one."""
    mic, system, mixed = _two_lines(monkeypatch)
    labeler = _FakeLabeler("Alice")
    lines = commit_and_transcribe(mic, system, mixed, chunk_start_s=0.0, device="cpu",
                                  mic_label=None, system_label="Bob", labeler=labeler)
    assert [line.speaker for line in lines] == ["Alice", "Bob"]
    assert len(labeler.spans) == 1  # Bob is pinned, so only the mic line is embedded
    assert (labeler.spans[0] == 5000).all()


def test_commit_and_transcribe_detected_mic_without_a_match_is_other(monkeypatch):
    """Nobody claimed the mic, so an unknown voice must not read "You"."""
    mic, system, mixed = _two_lines(monkeypatch)
    for labeler in (_FakeLabeler(None), None):
        lines = commit_and_transcribe(mic, system, mixed, chunk_start_s=0.0, device="cpu",
                                      mic_label=None, labeler=labeler)
        assert [line.speaker for line in lines] == ["Other", "Other"]


def test_commit_and_transcribe_unmatched_voice_stays_other(monkeypatch):
    mic, system, mixed = _two_lines(monkeypatch)
    lines = commit_and_transcribe(mic, system, mixed, chunk_start_s=0.0, device="cpu",
                                  labeler=_FakeLabeler(None))
    assert [line.speaker for line in lines] == ["You", "Other"]


def test_commit_and_transcribe_attribute_hook_replaces_track_rms(monkeypatch):
    """A Discord session has no mic/system tracks: attribute() names each line
    from the segment's sample span, and None drops it."""
    _install_fake_model(monkeypatch, [
        _fake_whisper_segment(0.0, 1.0, "first"),
        _fake_whisper_segment(1.0, 2.0, "dropped"),
    ])
    calls = []

    def attribute(start, end, floor):
        calls.append((start, end, floor))
        return "Alice" if start == 0 else None

    mixed = np.full(2 * RATE, 2000, dtype="<i2").tobytes()
    lines = commit_and_transcribe(b"", b"", mixed, chunk_start_s=5.0, device="cpu",
                                  noise_floor=123.0, attribute=attribute)
    assert [(l.speaker, l.text, l.start_s) for l in lines] == [("Alice", "first", 5.0)]
    assert calls == [(0, RATE, 123.0), (RATE, 2 * RATE, 123.0)]


def test_commit_and_transcribe_empty_mixed_returns_no_lines(monkeypatch):
    _install_fake_model(monkeypatch, [])
    lines = commit_and_transcribe(b"", b"", b"", chunk_start_s=0.0)
    assert lines == []


def test_commit_and_transcribe_no_segments_returns_no_lines(monkeypatch):
    _install_fake_model(monkeypatch, [])
    n = int(0.5 * RATE)
    silence = np.zeros(n, dtype="<i2").tobytes()
    lines = commit_and_transcribe(silence, silence, silence, chunk_start_s=0.0, device="cpu")
    assert lines == []


def test_commit_and_transcribe_drops_hallucination_on_noise_floor(monkeypatch):
    """Whisper can still return text for a chunk that's really just room
    tone / mic self-noise (a VAD false positive, or the mixed track has
    enough energy to look like "something" even though neither individual
    track does) -- that hallucinated line must be dropped, not mislabeled
    under mic_label."""
    _install_fake_model(monkeypatch, [_fake_whisper_segment(0.0, 0.5, "thanks for watching")])
    n = int(0.5 * RATE)
    mic_bytes = np.full(n, 50, dtype="<i2").tobytes()      # below NOISE_FLOOR_RMS
    system_bytes = np.full(n, 30, dtype="<i2").tobytes()   # below NOISE_FLOOR_RMS
    mixed_bytes = np.full(n, 80, dtype="<i2").tobytes()

    lines = commit_and_transcribe(
        mic_bytes, system_bytes, mixed_bytes, chunk_start_s=0.0,
        model_size="base", device="cpu",
    )
    assert lines == []


def test_commit_and_transcribe_custom_noise_floor_overrides_default(monkeypatch):
    """A caller-supplied noise_floor (the slider) is honored over the
    module default -- a lower floor lets quieter audio through that the
    default would have dropped."""
    _install_fake_model(monkeypatch, [_fake_whisper_segment(0.0, 0.5, "hi")])
    n = int(0.5 * RATE)
    mic_bytes = np.full(n, 50, dtype="<i2").tobytes()      # below default NOISE_FLOOR_RMS
    system_bytes = np.full(n, 0, dtype="<i2").tobytes()
    mixed_bytes = np.full(n, 50, dtype="<i2").tobytes()

    lines = commit_and_transcribe(
        mic_bytes, system_bytes, mixed_bytes, chunk_start_s=0.0,
        model_size="base", device="cpu", noise_floor=10.0,
    )
    assert len(lines) == 1
    assert lines[0].speaker == "You"


# ---------------------------------------------------------------------------
# run_live_loop
# ---------------------------------------------------------------------------

def test_run_live_loop_commits_and_calls_on_line(monkeypatch):
    _install_fake_model(monkeypatch, [_fake_whisper_segment(0.0, 1.0, "yo")])

    buf = LiveRingBuffer()
    # 1s of "speech" + trailing silence long enough to trigger a cut.
    buf.push(_tone_i16(1.0, 1000), _silence_i16(1.0), _tone_i16(1.0, 1000))
    buf.push(_silence_i16(1.0), _silence_i16(1.0), _silence_i16(1.0))

    stop_event = threading.Event()
    lines_received = []

    def on_line(line):
        lines_received.append(line)
        stop_event.set()  # end the loop after the first committed line

    fake_timestamps = [{"start": 0, "end": RATE}]  # 1s of speech at the start
    with patch("faster_whisper.vad.get_speech_timestamps", return_value=fake_timestamps):
        run_live_loop(
            buf, stop_event, on_line,
            model_size="base", device="cpu", poll_interval_s=0.0, sleep_fn=lambda s: None,
        )

    assert len(lines_received) == 1
    assert isinstance(lines_received[0], LiveLine)
    assert lines_received[0].text == "yo"


def test_run_live_loop_passes_mic_label_through(monkeypatch):
    _install_fake_model(monkeypatch, [_fake_whisper_segment(0.0, 1.0, "yo")])

    buf = LiveRingBuffer()
    buf.push(_tone_i16(1.0, 1000), _silence_i16(1.0), _tone_i16(1.0, 1000))
    buf.push(_silence_i16(1.0), _silence_i16(1.0), _silence_i16(1.0))

    stop_event = threading.Event()
    lines_received = []

    def on_line(line):
        lines_received.append(line)
        stop_event.set()

    fake_timestamps = [{"start": 0, "end": RATE}]
    with patch("faster_whisper.vad.get_speech_timestamps", return_value=fake_timestamps):
        run_live_loop(
            buf, stop_event, on_line, mic_label="Brandon",
            model_size="base", device="cpu", poll_interval_s=0.0, sleep_fn=lambda s: None,
        )

    assert lines_received[0].speaker == "Brandon"


def test_run_live_loop_stops_immediately_when_stop_event_already_set():
    buf = LiveRingBuffer()
    stop_event = threading.Event()
    stop_event.set()
    calls = []
    run_live_loop(buf, stop_event, lambda line: calls.append(line), sleep_fn=lambda s: None)
    assert calls == []


def test_run_live_loop_skips_flaky_chunk_without_ending_loop(monkeypatch):
    """A per-chunk transcription exception is logged and skipped, not fatal."""
    buf = LiveRingBuffer()
    buf.push(_tone_i16(15.0, 1000), _tone_i16(15.0, 1000), _tone_i16(15.0, 1000))

    stop_event = threading.Event()
    call_count = {"n": 0}

    def failing_commit(*a, **kw):
        call_count["n"] += 1
        stop_event.set()
        raise RuntimeError("boom")

    with patch("wisper_transcribe.web.live_transcribe.commit_and_transcribe", side_effect=failing_commit):
        run_live_loop(buf, stop_event, lambda line: None, sleep_fn=lambda s: None)

    assert call_count["n"] == 1  # ran once, didn't crash the loop


def test_run_live_loop_reports_flaky_chunk_via_on_warning(monkeypatch):
    """A per-chunk failure must reach the caller's on_warning callback (wired
    to job.append_log in production) so it shows up in the job's log/SSE
    stream instead of only the server console."""
    buf = LiveRingBuffer()
    buf.push(_tone_i16(15.0, 1000), _tone_i16(15.0, 1000), _tone_i16(15.0, 1000))

    stop_event = threading.Event()

    def failing_commit(*a, **kw):
        stop_event.set()
        raise RuntimeError("boom")

    warnings = []
    with patch("wisper_transcribe.web.live_transcribe.commit_and_transcribe", side_effect=failing_commit):
        run_live_loop(
            buf, stop_event, lambda line: None,
            sleep_fn=lambda s: None, on_warning=warnings.append,
        )

    assert len(warnings) == 1
    assert "failed" in warnings[0].lower()


def test_run_live_loop_does_not_chain_initial_prompt():
    """A committed chunk's text is never chained into the next chunk's
    initial_prompt (chaining causes repetition loops)."""
    buf = LiveRingBuffer()
    # 15s+ force-cuts (find_commit_boundary short-circuits past real VAD
    # once total_s >= FORCE_CUT_S), so no VAD mocking is needed here.
    buf.push(_tone_i16(15.0, 1000), _tone_i16(15.0, 1000), _tone_i16(15.0, 1000))

    stop_event = threading.Event()
    prompts_seen = []
    call_count = {"n": 0}

    def fake_commit(*a, **kw):
        call_count["n"] += 1
        prompts_seen.append(kw.get("initial_prompt"))
        if call_count["n"] >= 2:
            stop_event.set()
        else:
            buf.push(_tone_i16(15.0, 1000), _tone_i16(15.0, 1000), _tone_i16(15.0, 1000))
        return [LiveLine(speaker="You", text="column column column", start_s=0.0, end_s=1.0)]

    with patch("wisper_transcribe.web.live_transcribe.commit_and_transcribe", side_effect=fake_commit):
        run_live_loop(buf, stop_event, lambda line: None, initial_prompt=None, sleep_fn=lambda s: None)

    assert call_count["n"] == 2
    assert prompts_seen == [None, None]


def test_run_live_loop_reads_noise_floor_live_each_chunk():
    """get_noise_floor is called fresh every iteration -- not once at loop
    start -- so a slider adjustment mid-session takes effect on the very
    next chunk without restarting the session."""
    buf = LiveRingBuffer()
    buf.push(_tone_i16(15.0, 1000), _tone_i16(15.0, 1000), _tone_i16(15.0, 1000))

    stop_event = threading.Event()
    floors_seen = []
    call_count = {"n": 0}
    current_floor = {"v": 150.0}

    def fake_commit(*a, **kw):
        call_count["n"] += 1
        floors_seen.append(kw.get("noise_floor"))
        if call_count["n"] >= 2:
            stop_event.set()
        else:
            current_floor["v"] = 400.0  # simulate the slider moving between chunks
            buf.push(_tone_i16(15.0, 1000), _tone_i16(15.0, 1000), _tone_i16(15.0, 1000))
        return []

    with patch("wisper_transcribe.web.live_transcribe.commit_and_transcribe", side_effect=fake_commit):
        run_live_loop(
            buf, stop_event, lambda line: None, sleep_fn=lambda s: None,
            get_noise_floor=lambda: current_floor["v"],
        )

    assert floors_seen == [150.0, 400.0]


def test_run_live_loop_defaults_noise_floor_when_not_given():
    """Without an explicit get_noise_floor, the module default is used."""
    buf = LiveRingBuffer()
    buf.push(_tone_i16(15.0, 1000), _tone_i16(15.0, 1000), _tone_i16(15.0, 1000))
    stop_event = threading.Event()
    floors_seen = []

    def fake_commit(*a, **kw):
        floors_seen.append(kw.get("noise_floor"))
        stop_event.set()
        return []

    with patch("wisper_transcribe.web.live_transcribe.commit_and_transcribe", side_effect=fake_commit):
        run_live_loop(buf, stop_event, lambda line: None, sleep_fn=lambda s: None)

    assert floors_seen == [NOISE_FLOOR_RMS]
