"""Live transcript preview for Discord sessions.

The Discord sidecar sends JDA's pre-mixed track (``__mixed__``) plus a
separate stream per speaking user. The live loop transcribes the mixed track,
exactly as it does a local session's mix, and ``DiscordLiveBuffer.attribute``
names each line after the user who was loudest over its span.

Per-user frames arrive only while someone speaks and aren't sample-aligned
with the mix, so the buffer doesn't keep their audio. It keeps one entry per
mixed frame (a "slot", normally 20 ms): the RMS of each user's frames that
arrived since the previous mixed frame. A line's speaker is the user with the
most energy summed over the slots it covers.
"""
from __future__ import annotations

import threading
from typing import Optional
from collections.abc import Callable

import numpy as np

from wisper_transcribe.web.live_transcribe import BYTES_PER_SAMPLE, MAX_BUFFER_S, RATE, _rms

# A user whose name can't be resolved shows as "Speaker N", numbered by first
# appearance in the session.
_FALLBACK_LABEL = "Speaker {n}"


class DiscordLiveBuffer:
    """Mixed 16 kHz mono PCM plus per-slot user energies, for ``run_live_loop``.

    Implements the ring-buffer interface the loop uses (``snapshot``,
    ``drop_prefix``, ``len``). ``snapshot()`` returns empty mic/system tracks:
    attribution goes through ``attribute()`` instead of track RMS.

    ``note_user_frame``/``push_mixed`` run on the bot's event loop and stay
    cheap; ``snapshot``/``attribute``/``drop_prefix`` run on the live loop's
    thread. ``attribute`` reads the slots copied by the latest ``snapshot``, so
    a push that trims the front between the two can't shift them.

    ``name_for(user_id)`` returns a display name or None (then "Speaker N").
    """

    def __init__(self, name_for: Optional[Callable[[str], Optional[str]]] = None) -> None:
        self._lock = threading.Lock()
        self._mixed = bytearray()
        self._slots: list[tuple[int, dict[str, float]]] = []  # (samples, {uid: rms})
        self._pending: dict[str, float] = {}
        self._elapsed_s = 0.0
        self._snap_slots: list[tuple[int, dict[str, float]]] = []
        self._name_for = name_for
        self._fallback: dict[str, str] = {}

    # -- producer side (bot event loop) -------------------------------------

    def note_user_frame(self, user_id: str, pcm_16k_mono: bytes) -> None:
        """Record one user's loudness until the next mixed frame."""
        level = _rms(np.frombuffer(pcm_16k_mono, dtype="<i2"))
        with self._lock:
            if level > self._pending.get(user_id, 0.0):
                self._pending[user_id] = level

    def push_mixed(self, pcm_16k_mono: bytes) -> None:
        """Append one mixed frame; it takes the user energies noted since the last."""
        if not pcm_16k_mono:
            return
        n = len(pcm_16k_mono) // BYTES_PER_SAMPLE
        with self._lock:
            self._mixed.extend(pcm_16k_mono)
            self._slots.append((n, self._pending))
            self._pending = {}
            self._elapsed_s += n / RATE
            excess = len(self._mixed) - int(MAX_BUFFER_S * RATE) * BYTES_PER_SAMPLE
            if excess > 0:
                self._drop_locked(excess)

    # -- consumer side (live loop thread) -----------------------------------

    def snapshot(self) -> tuple[bytes, bytes, bytes, float]:
        with self._lock:
            self._snap_slots = list(self._slots)
            return b"", b"", bytes(self._mixed), self._elapsed_s

    def drop_prefix(self, n_bytes: int) -> None:
        if n_bytes <= 0:
            return
        with self._lock:
            self._drop_locked(n_bytes)

    def __len__(self) -> int:
        with self._lock:
            return len(self._mixed)

    def _drop_locked(self, n_bytes: int) -> None:
        del self._mixed[:n_bytes]
        remaining = n_bytes // BYTES_PER_SAMPLE
        while remaining > 0 and self._slots:
            n, energies = self._slots[0]
            if n <= remaining:
                self._slots.pop(0)
                remaining -= n
            else:
                self._slots[0] = (n - remaining, energies)
                remaining = 0

    def attribute(self, start_sample: int, end_sample: int, noise_floor: float) -> Optional[str]:
        """The display name of the loudest user over ``[start, end)`` samples of
        the last snapshot, or None when nobody's frames clear ``noise_floor``
        (the caller drops the line, as for a local session's room tone)."""
        totals: dict[str, float] = {}
        pos = 0
        for n, energies in self._snap_slots:
            if pos >= end_sample:
                break
            if pos + n > start_sample:
                for uid, level in energies.items():
                    if level >= noise_floor:
                        totals[uid] = totals.get(uid, 0.0) + level
            pos += n
        if not totals:
            return None
        # Highest energy wins; ties go to the smaller id so results are stable.
        uid = max(sorted(totals), key=lambda u: totals[u])
        return self.display_name(uid)

    def display_name(self, user_id: str) -> str:
        name = None
        if self._name_for is not None:
            try:
                name = self._name_for(user_id)
            except Exception:
                name = None
        if name:
            return name
        if user_id not in self._fallback:
            self._fallback[user_id] = _FALLBACK_LABEL.format(n=len(self._fallback) + 1)
        return self._fallback[user_id]
