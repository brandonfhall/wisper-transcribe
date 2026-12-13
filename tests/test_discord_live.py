"""Tests for web/discord_live.py — the Discord session's live-preview buffer.

Synthetic 16 kHz mono frames only: 320 samples is one 20 ms slot.
"""
from __future__ import annotations

import numpy as np

from wisper_transcribe.web.discord_live import DiscordLiveBuffer
from wisper_transcribe.web.live_transcribe import BYTES_PER_SAMPLE, MAX_BUFFER_S, RATE

SLOT = 320  # samples in one 20 ms frame at 16 kHz


def _frame(value: int, samples: int = SLOT) -> bytes:
    return np.full(samples, value, dtype="<i2").tobytes()


def _tick(buf: DiscordLiveBuffer, **users: int) -> None:
    """One 20 ms step: each named user's frame, then the mixed frame."""
    for uid, value in users.items():
        buf.note_user_frame(uid, _frame(value))
    buf.push_mixed(_frame(sum(users.values()) or 0))


def test_snapshot_returns_the_mix_with_empty_mic_and_system():
    buf = DiscordLiveBuffer()
    _tick(buf, alice=1000)
    mic, system, mixed, elapsed = buf.snapshot()
    assert mic == b"" and system == b""
    assert len(mixed) == SLOT * BYTES_PER_SAMPLE
    assert elapsed == SLOT / RATE


def test_attribute_picks_the_loudest_user_over_the_span():
    buf = DiscordLiveBuffer()
    for _ in range(10):
        _tick(buf, alice=3000, bob=500)
    for _ in range(10):
        _tick(buf, bob=3000)
    buf.snapshot()
    assert buf.attribute(0, 10 * SLOT, noise_floor=100) == "Speaker 1"      # alice
    assert buf.attribute(10 * SLOT, 20 * SLOT, noise_floor=100) == "Speaker 2"  # bob


def test_attribute_ignores_users_below_the_noise_floor():
    buf = DiscordLiveBuffer()
    for _ in range(5):
        _tick(buf, alice=50)
    buf.snapshot()
    assert buf.attribute(0, 5 * SLOT, noise_floor=300) is None


def test_attribute_with_no_user_frames_is_none():
    buf = DiscordLiveBuffer()
    for _ in range(5):
        buf.push_mixed(_frame(1000))
    buf.snapshot()
    assert buf.attribute(0, 5 * SLOT, noise_floor=0) is None


def test_names_come_from_name_for_else_numbered_fallbacks():
    names = {"alice": "Alice"}
    buf = DiscordLiveBuffer(name_for=names.get)
    for _ in range(3):
        _tick(buf, alice=2000)
    for _ in range(3):
        _tick(buf, carol=2000)
    for _ in range(3):
        _tick(buf, dave=2000)
    buf.snapshot()
    assert buf.attribute(0, 3 * SLOT, 0) == "Alice"
    assert buf.attribute(3 * SLOT, 6 * SLOT, 0) == "Speaker 1"
    assert buf.attribute(6 * SLOT, 9 * SLOT, 0) == "Speaker 2"
    assert buf.attribute(3 * SLOT, 6 * SLOT, 0) == "Speaker 1"  # stable


def test_a_failing_name_lookup_falls_back():
    def boom(uid):
        raise RuntimeError("db gone")
    buf = DiscordLiveBuffer(name_for=boom)
    _tick(buf, alice=2000)
    buf.snapshot()
    assert buf.attribute(0, SLOT, 0) == "Speaker 1"


def test_drop_prefix_keeps_slots_aligned_with_the_mix_even_mid_slot():
    buf = DiscordLiveBuffer()
    _tick(buf, alice=2000)
    _tick(buf, bob=2000)
    buf.drop_prefix((SLOT + SLOT // 2) * BYTES_PER_SAMPLE)  # 1.5 slots
    assert len(buf) == (SLOT // 2) * BYTES_PER_SAMPLE
    buf.snapshot()
    assert buf.attribute(0, SLOT // 2, 0) == "Speaker 1"  # bob, the only one left


def test_buffer_keeps_only_max_buffer_s_and_slots_follow():
    buf = DiscordLiveBuffer()
    slots = int(MAX_BUFFER_S * RATE / SLOT)
    _tick(buf, old=2000)
    for _ in range(slots):
        _tick(buf, new=2000)
    assert len(buf) == slots * SLOT * BYTES_PER_SAMPLE
    buf.snapshot()
    assert buf.attribute(0, SLOT, 0) == "Speaker 1"  # "new": "old" was trimmed with its audio


def test_attribute_reads_the_snapshot_not_later_pushes():
    buf = DiscordLiveBuffer()
    _tick(buf, alice=2000)
    buf.snapshot()
    _tick(buf, bob=9000)  # arrives after the snapshot
    assert buf.attribute(0, 2 * SLOT, 0) == "Speaker 1"  # alice only
