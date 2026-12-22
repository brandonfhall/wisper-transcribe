"""Segmented WAV writer and PCM resampling for Discord and local recordings.

Writes 16 kHz mono 16-bit PCM as self-contained WAV segments of at most
``segment_duration_s`` (default 60) via the stdlib ``wave`` module.
``downsample_48k_stereo_to_16k_mono()`` handles Discord's fixed 48 kHz stereo;
``StreamResampler`` handles local capture's arbitrary-rate float32 blocks.

Crash safety: ``writeframes()`` rewrites the header sizes on every call, and
``write()`` flushes after each call (``fsync`` on close). A crash can lose the
last few frames of the current segment, but its header always matches its
data, so it stays playable. Rotated segments are complete. A failed write (disk
full, a file lock) keeps the audio in memory and retries it in a new segment.
"""
from __future__ import annotations

import logging
import math
import os
import threading
import wave
from pathlib import Path
from typing import Optional

import numpy as np

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# PCM downsampling: 48 kHz stereo 16-bit -> 16 kHz mono 16-bit
# ---------------------------------------------------------------------------

def downsample_48k_stereo_to_16k_mono(pcm: bytes) -> bytes:
    """Convert JDA's 48 kHz stereo 16-bit PCM to 16 kHz mono 16-bit PCM.

    JDA delivers **big-endian** samples (``AudioReceiveHandler.OUTPUT_FORMAT``)
    and the sidecar forwards them unchanged; read as little-endian they are
    noise. The output is little-endian, as WAV requires.

    Done at write time so recordings store ~6x less data. Averages L+R, applies
    a 3-tap moving-average low-pass, and decimates by 3 — pure NumPy (``audioop``
    is gone in 3.13) and adequate for speech that Whisper/pyannote resample to
    16 kHz anyway.

    A 20 ms frame (960 stereo samples) becomes exactly 320 mono samples, so
    duration is preserved.
    """
    if not pcm:
        return b""
    n_frames = len(pcm) // 4  # 2 channels * 2 bytes/sample
    if n_frames == 0:
        return b""

    samples = np.frombuffer(pcm[: n_frames * 4], dtype=">i2").reshape(-1, 2)
    mono = samples.astype(np.float64).mean(axis=1)  # average L+R

    if len(mono) >= 3:
        kernel = np.array([1.0, 1.0, 1.0]) / 3.0
        filtered = np.convolve(mono, kernel, mode="same")
    else:
        filtered = mono

    decimated = np.clip(np.round(filtered[::3]), -32768, 32767).astype("<i2")
    return decimated.tobytes()


class StreamResampler:
    """Converts one track's float32 blocks to 16 kHz mono 16-bit PCM.

    Local devices deliver [-1.0, 1.0] floats at their native rate (often
    44.1 kHz) in blocks of a few hundred frames. Resampling each block on its
    own rounds every block's length up (512 frames at 48 kHz is 170.67 samples,
    not 171), so the track drifts from the clock, and it restarts the filter at
    every block edge, which distorts. This keeps the filter history between
    calls: the joined output equals ``scipy.signal.resample_poly`` over the
    whole signal, delayed by under 1 ms at 44.1/48 kHz.

    One instance per track; not thread-safe.
    """

    def __init__(self, samplerate: int):
        g = math.gcd(16000, samplerate)
        self._up, self._down = 16000 // g, samplerate // g
        self._history = np.zeros(0)  # input not yet fully used
        self._start = 0              # absolute input index of _history[0]
        self._produced = 0           # output samples returned so far
        if self._up == self._down:
            return
        import scipy.signal

        # resample_poly's filter. Its half length is rounded up to a multiple
        # of ``down`` so output positions stay aligned with upfirdn's steps.
        widest = max(self._up, self._down)
        self._half = math.ceil(10 * widest / self._down) * self._down
        self._taps = scipy.signal.firwin(
            2 * self._half + 1, 1 / widest, window=("kaiser", 5.0)) * self._up

    def process(self, data: np.ndarray) -> bytes:
        """Return the 16 kHz PCM now available. ``data`` is (n, channels) or (n,)."""
        if data is None or len(data) == 0:
            return b""
        mono = data.astype(np.float64)
        if mono.ndim == 2:
            mono = mono.mean(axis=1)
        out = mono if self._up == self._down else self._resample(mono)
        # Scaled before rounding; as floats everything would round to silence.
        return np.clip(np.round(out * 32767.0), -32768, 32767).astype("<i2").tobytes()

    def _resample(self, mono: np.ndarray) -> np.ndarray:
        import scipy.signal

        up, down, half = self._up, self._down, self._half
        self._history = np.concatenate([self._history, mono])
        total = self._start + len(self._history)
        # Output n is centred on upsampled position n*down and needs input up
        # to n*down + half.
        end = ((total - 1) * up - half) // down + 1
        if end <= self._produced:
            return np.zeros(0)
        filtered = scipy.signal.upfirdn(self._taps, self._history, up, down)
        offset = (self._start * up - half) // down  # output index of filtered[0]
        out = filtered[self._produced - offset:end - offset]
        self._produced = end
        # Drop input no later output needs, in whole steps of ``down``.
        oldest = max(0, (end * down - half) // up)
        keep_from = max(self._start, oldest // down * down)
        self._history = self._history[keep_from - self._start:]
        self._start = keep_from
        return out


# ---------------------------------------------------------------------------
# SegmentedWavWriter
# ---------------------------------------------------------------------------

class SegmentedWavWriter:
    """Writes 16 kHz mono 16-bit PCM into rotating, self-contained WAV files.

    Thread-safe: write() and finalize() may be called from different
    threads. This writer stores whatever 16 kHz mono 16-bit PCM bytes it
    receives — downsampling from Discord's native 48 kHz stereo happens in
    the caller via `downsample_48k_stereo_to_16k_mono()`.

    A failed disk write raises ``OSError`` but loses nothing yet: the broken
    segment is abandoned and the audio is held in memory, then written to a
    new segment by the next ``write()`` or ``finalize()`` that succeeds. Up to
    ``MAX_BACKLOG_S`` is held; audio past that is replaced by silence of the
    same length, so tracks stay aligned.
    """

    RATE = 16000
    CHANNELS = 1
    SAMPWIDTH = 2
    MAX_BACKLOG_S = 300.0

    def __init__(
        self,
        stream_dir: Path,
        segment_duration_s: float = 60.0,
    ):
        self._dir = Path(stream_dir)
        self._duration = segment_duration_s
        self._samples_per_seg = int(self._duration * self.RATE)

        self._lock = threading.Lock()
        # Start at the next index after any existing segments (crash recovery).
        existing = sorted(self._dir.glob("*.wav"))
        self._seg_index = (int(existing[-1].stem) + 1) if existing else 0
        self._seg_samples = 0          # samples written to current segment
        self._fh: Optional[object] = None
        self._wf: Optional[wave.Wave_write] = None
        self._backlog = bytearray()     # audio a failed write left unsaved
        self._dropped_bytes = 0         # audio past the backlog cap, owed as silence
        self._completed: Optional[Path] = None  # closed segment not yet reported

        try:
            self._open_segment()
        except OSError:
            self._abandon_segment()  # the first write() tries again and reports it

    # ------------------------------------------------------------------
    # Segment file paths
    # ------------------------------------------------------------------

    def _segment_path(self, index: int) -> Path:
        return self._dir / f"{index:04d}.wav"

    def _open_segment(self) -> None:
        path = self._segment_path(self._seg_index)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._fh = open(path, "wb")
        self._wf = wave.open(self._fh, "wb")
        self._wf.setnchannels(self.CHANNELS)
        self._wf.setsampwidth(self.SAMPWIDTH)
        self._wf.setframerate(self.RATE)
        self._seg_samples = 0

    def _close_segment(self) -> Path:
        """Patch header, flush, fsync, close. Returns the closed segment's path."""
        path = self._segment_path(self._seg_index)
        self._wf.close()  # patches header sizes if needed
        self._fh.flush()
        os.fsync(self._fh.fileno())
        self._fh.close()
        self._fh = None
        self._wf = None
        return path

    def _abandon_segment(self) -> None:
        """Let go of a segment that failed. What it already holds stays
        readable; an empty one's number is used again."""
        for handle in (self._wf, self._fh):
            try:
                if handle is not None:
                    handle.close()
            except Exception:
                pass  # the disk is failing; the caller reports the first error
        self._wf = self._fh = None
        if self._seg_samples:
            self._seg_index += 1
            self._seg_samples = 0

    def _append(self, pcm: bytes) -> None:
        """Write ``pcm``, rotating first when the segment is full."""
        try:
            if self._wf is None:
                self._open_segment()
            elif self._seg_samples >= self._samples_per_seg:
                self._completed = self._close_segment()
                self._seg_index += 1
                self._seg_samples = 0
                self._open_segment()
            self._wf.writeframes(pcm)
            self._fh.flush()
        except OSError:
            self._abandon_segment()
            raise
        self._seg_samples += len(pcm) // (self.CHANNELS * self.SAMPWIDTH)

    def _write_backlog(self) -> None:
        """Save what earlier failed writes left, oldest first."""
        if self._backlog:
            self._append(bytes(self._backlog))
            self._backlog.clear()
        chunk = self.RATE * self.SAMPWIDTH  # 1 s of silence at a time
        while self._dropped_bytes:
            n = min(chunk, self._dropped_bytes)
            self._append(bytes(n))
            self._dropped_bytes -= n

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def failing(self) -> bool:
        """True while audio from a failed write is still waiting to be saved."""
        return bool(self._backlog or self._dropped_bytes)

    def write(self, pcm_16k_mono: bytes) -> Optional[Path]:
        """Write one chunk of 16 kHz mono 16-bit PCM, rotating at the duration cap.

        Rotation counts samples (media time), not wall-clock time. Returns the
        completed segment's path when a rotation happened, else None. Raises
        ``OSError`` when the disk refuses it; the chunk is kept for the next call.
        """
        if not pcm_16k_mono:
            return None
        with self._lock:
            try:
                self._write_backlog()
                self._append(pcm_16k_mono)
            except OSError:
                room = int(self.MAX_BACKLOG_S * self.RATE) * self.SAMPWIDTH - len(self._backlog)
                if self._dropped_bytes or len(pcm_16k_mono) > room:
                    self._dropped_bytes += len(pcm_16k_mono)
                else:
                    self._backlog += pcm_16k_mono
                raise
            completed, self._completed = self._completed, None
            return completed

    def finalize(self) -> Optional[Path]:
        """Save any backlog and close the current segment.

        Returns its path, or None when the last write failed and there is
        nothing open to close.
        """
        with self._lock:
            self._write_backlog()
            return self._close_segment() if self._wf is not None else None

    @property
    def current_segment_index(self) -> int:
        return self._seg_index

    @property
    def current_segment_path(self) -> Path:
        return self._segment_path(self._seg_index)

    @property
    def stream_dir(self) -> Path:
        return self._dir


# ---------------------------------------------------------------------------
# Segment concatenation
# ---------------------------------------------------------------------------

def concat_wav_segments(segments_dir: Path, out_path: Path) -> Optional[Path]:
    """Concatenate the WAV segments in ``segments_dir`` into one file.

    Segments share params, so frames are concatenated without re-encoding.
    Unreadable or empty segments (e.g. left by a crash) are skipped with a
    warning. Returns ``out_path``, or None if nothing was readable — callers
    then leave ``Recording.combined_path`` unset.

    Raises ``OSError`` when ``out_path`` can't be written (disk full), after
    deleting the partial file: a short join must not pass for the recording.
    """
    segments_dir = Path(segments_dir)
    segments = sorted(segments_dir.glob("*.wav"))

    out_wf: Optional[wave.Wave_write] = None
    try:
        for seg_path in segments:
            try:
                with wave.open(str(seg_path), "rb") as in_wf:
                    params = in_wf.getparams()
                    frames = in_wf.readframes(in_wf.getnframes())
            except (wave.Error, EOFError, OSError) as exc:
                log.warning("Skipping unreadable combined-track segment %s: %s", seg_path, exc)
                continue
            if not frames:
                continue
            if out_wf is None:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_wf = wave.open(str(out_path), "wb")
                out_wf.setnchannels(params.nchannels)
                out_wf.setsampwidth(params.sampwidth)
                out_wf.setframerate(params.framerate)
            out_wf.writeframes(frames)
        if out_wf is not None:
            out_wf.close()  # flushes, so it can fail too
    except OSError:
        if out_wf is not None:
            try:
                out_wf.close()
            except Exception:
                pass
        out_path.unlink(missing_ok=True)
        raise

    if out_wf is None:
        out_path.unlink(missing_ok=True)
        return None
    return out_path
