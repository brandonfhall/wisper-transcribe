"""BotManager — manages the JDA recording sidecar subprocess.

- Python opens a Unix socket server; the JDA sidecar connects and writes
  length-prefixed 48 kHz stereo PCM frames.
- Wire format: [u32 user_id_len][user_id bytes][u32 pcm_len][pcm bytes]
- ``user_id == "__mixed__"`` is JDA's pre-mixed all-speakers track.
- Control frame: ``user_id == "__ctrl__"``, pcm = ``struct.pack("<I", close_code)``.
- Tests inject ``audio_source_factory=`` instead of a real sidecar.

The wire format is the stable interface: a Python sidecar emitting the same
frames can replace the Java one (see docs/dev/plan.md, "DAVE sidecar → Python").
"""
from __future__ import annotations

import asyncio
import logging
import os
import struct
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator, Callable, Optional

from wisper_transcribe.campaign_manager import lookup_profile_by_discord_id
from wisper_transcribe.models import Recording, RejoinAttempt
from wisper_transcribe.recording_manager import (
    append_rejoin,
    bind_recording_speaker,
    combined_path_for,
    combined_wav_path_for,
    create_recording,
    encode_combined_flac,
    load_recordings,
    record_completed_wav_segment,
    register_capture_files,
    start_listen_copy,
    trim_recording_audio,
    update_recording_status,
)
from wisper_transcribe.web.audio_writer import (
    SegmentedWavWriter,
    concat_wav_segments,
    downsample_48k_stereo_to_16k_mono,
)

log = logging.getLogger(__name__)

CTRL_USER_ID = "__ctrl__"
# JDA's pre-mixed all-speakers track (see discord-bot Main.java
# handleCombinedAudio) — delivered reliably alongside per-user frames, so it
# is written directly as the combined/mixed track rather than re-mixed here.
MIXED_USER_ID = "__mixed__"

# Close codes: close codes that warrant a retry vs hard abort
_TRANSIENT = frozenset({4009, 4015})
_PERMANENT = frozenset({4014, 4011, 4022})


# ---------------------------------------------------------------------------
# JAR discovery
# ---------------------------------------------------------------------------

def _find_sidecar_jar() -> Path:
    """Return the path to the JDA sidecar fat JAR.

    Lookup order:
      1. WISPER_SIDECAR_JAR env var
      2. discord-bot/discord-bot-all.jar alongside the running process (Docker)
      3. discord-bot/ directory in the package install tree
    """
    env = os.environ.get("WISPER_SIDECAR_JAR", "").strip()
    if env:
        return Path(env)

    # Docker path: JAR copied alongside the app
    cwd_jar = Path("discord-bot") / "discord-bot-all.jar"
    if cwd_jar.exists():
        return cwd_jar.resolve()

    # Editable/development install: JAR in the repo root
    import wisper_transcribe
    pkg_dir = Path(wisper_transcribe.__file__).resolve().parent.parent.parent
    repo_jar = pkg_dir / "discord-bot" / "discord-bot-all.jar"
    if repo_jar.exists():
        return repo_jar

    raise FileNotFoundError(
        "JDA sidecar JAR not found. Build it with: cd discord-bot && gradle shadowJar\n"
        "Or set WISPER_SIDECAR_JAR to the path of discord-bot-all.jar"
    )


# ---------------------------------------------------------------------------
# Unix socket frame reader
# ---------------------------------------------------------------------------

async def _read_frame(reader: asyncio.StreamReader) -> Optional[tuple[str, bytes]]:
    """Read one length-prefixed frame from the socket.

    Returns (user_id, pcm_bytes) or None on EOF.
    """
    # user_id_len (4-byte big-endian)
    raw_len = await reader.readexactly(4)
    user_id_len = int.from_bytes(raw_len, "big")
    # user_id bytes
    raw_uid = await reader.readexactly(user_id_len)
    user_id = raw_uid.decode("utf-8")
    # pcm_len (4-byte big-endian)
    raw_pcm_len = await reader.readexactly(4)
    pcm_len = int.from_bytes(raw_pcm_len, "big")
    # pcm bytes
    pcm = await reader.readexactly(pcm_len)
    return user_id, pcm


# ---------------------------------------------------------------------------
# Production audio source
# ---------------------------------------------------------------------------

async def _unix_socket_source(
    recording_id: str,
    voice_channel_id: str,
    guild_id: str,
    token: str,
) -> AsyncIterator[tuple[str, bytes]]:
    """Launch JDA sidecar, open Unix socket server, yield PCM frames.

    Opens a Unix domain socket server, spawns the JDA fat JAR as a subprocess
    (which connects back as a client), and yields (user_id, pcm) tuples read
    from the wire. Control frames (__ctrl__) are yielded to the caller for
    disconnect handling.
    """
    from wisper_transcribe.config import get_data_dir

    data_dir = get_data_dir()
    socket_path = data_dir / "discord-bot.sock"

    # Remove stale socket file
    if socket_path.exists():
        socket_path.unlink()

    # Use a Future to capture the first (and only) connection
    connected: asyncio.Future = asyncio.Future()

    async def _on_connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        if not connected.done():
            connected.set_result((reader, writer))
        else:
            writer.close()

    jar = _find_sidecar_jar()
    cmd = [
        "java",
        "--enable-native-access=ALL-UNNAMED",
        "-jar", str(jar),
        "--token", token,
        "--guild", guild_id,
        "--voice-channel", voice_channel_id,
        "--socket", str(socket_path),
    ]

    safe_cmd = list(cmd)
    try:
        ti = safe_cmd.index("--token")
        safe_cmd[ti + 1] = "***"
    except (ValueError, IndexError):
        pass
    log.info("Starting JDA sidecar: %s", safe_cmd)
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=subprocess.PIPE,
    )

    server = await asyncio.start_unix_server(
        _on_connect,
        path=str(socket_path),
    )

    try:
        # Wait for the Java sidecar to connect (15 s timeout)
        reader, writer = await asyncio.wait_for(connected, timeout=15.0)
        log.info("JDA sidecar connected on %s", socket_path)

        while True:
            try:
                frame = await asyncio.wait_for(_read_frame(reader), timeout=1.0)
            except asyncio.TimeoutError:
                if proc.returncode is not None:
                    log.info("JDA sidecar exited with code %s", proc.returncode)
                    break
                continue
            except asyncio.IncompleteReadError:
                log.info("JDA sidecar closed connection")
                break

            if frame is None:
                break
            yield frame

    finally:
        server.close()
        await server.wait_closed()

        if proc.returncode is None:
            try:
                proc.stdin.close()
            except Exception:
                pass
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except (ProcessLookupError, asyncio.TimeoutError):
                proc.kill()

        if socket_path.exists():
            try:
                socket_path.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# BotManager
# ---------------------------------------------------------------------------

class BotManager:
    """Manages per-session JDA sidecar subprocess and audio routing.

    Mirrors JobQueue's start()/stop() interface for FastAPI lifespan integration.
    One session at a time. Thread-safe via asyncio (all public methods are async
    or called from the same event loop).
    """

    DEFAULT_BACKOFF = [2, 5, 15, 30, 60]

    def __init__(
        self,
        data_dir: Path,
        audio_source_factory: Optional[Callable] = None,
        _backoff: Optional[list] = None,
    ):
        """
        audio_source_factory(recording_id, voice_channel_id, guild_id, token)
            → AsyncIterator[tuple[str, bytes]]

        Each item: (user_id, pcm_bytes) or (CTRL_USER_ID, close_code_bytes).
        Factory is called once per connection attempt (including rejoin retries).
        Defaults to _unix_socket_source.

        _backoff: override DEFAULT_BACKOFF for tests (e.g. [0]*5 to skip delays).
        """
        self._data_dir = Path(data_dir)
        self._source_factory = audio_source_factory or _unix_socket_source
        self._backoff = _backoff if _backoff is not None else self.DEFAULT_BACKOFF

        self._active_recording: Optional[Recording] = None
        self._writers: dict[str, SegmentedWavWriter] = {}
        self._combined_writer: Optional[SegmentedWavWriter] = None
        self._combined_dir: Optional[Path] = None
        # Wall-clock start of the combined writer's *current* segment, used
        # by record_completed_wav_segment() to approximate segment
        # duration -- see that function's docstring.
        self._combined_segment_started_at: Optional[datetime] = None
        self._stop_event = asyncio.Event()
        self._task: Optional[asyncio.Task] = None
        # Live preview (web/discord_live.py): a DiscordLiveBuffer fed from
        # _route_frame, and a callback that ends its JOB_LIVE job when the
        # session finishes on its own.
        self._live_sink = None
        self._live_on_end: Optional[Callable[[], None]] = None

    # ------------------------------------------------------------------
    # Lifecycle (mirrors JobQueue)
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Called from FastAPI lifespan — initialises state."""
        log.info("BotManager started")

    async def stop(self) -> None:
        """Called from FastAPI lifespan — stops any active session."""
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        log.info("BotManager stopped")

    # ------------------------------------------------------------------
    # Session control
    # ------------------------------------------------------------------

    @property
    def active_recording(self) -> Optional[Recording]:
        return self._active_recording

    def set_live_sink(self, sink, on_end: Optional[Callable[[], None]] = None) -> None:
        """Tap frames for the live preview, or detach with ``None``.

        ``sink`` gets ``push_mixed(pcm)`` for each mixed frame and
        ``note_user_frame(user_id, pcm)`` for each per-user frame (16 kHz mono).
        A sink that raises is detached, never the session. ``on_end`` runs
        once when the session finalises, so the live job can't outlive it.
        """
        self._live_sink = sink
        self._live_on_end = on_end if sink is not None else None

    def _end_live(self) -> None:
        """Detach the live sink and run its ``on_end`` once."""
        on_end = self._live_on_end
        self.set_live_sink(None)
        if on_end is not None:
            try:
                on_end()
            except Exception:
                log.warning("Could not stop the live preview job", exc_info=True)

    def _feed_live(self, user_id: str, mono_16k: bytes) -> None:
        sink = self._live_sink
        if sink is None:
            return
        try:
            if user_id == MIXED_USER_ID:
                sink.push_mixed(mono_16k)
            else:
                sink.note_user_frame(user_id, mono_16k)
        except Exception:
            log.warning("Live preview sink failed; detaching it", exc_info=True)
            self._live_sink = None

    async def start_session(
        self,
        campaign_slug: Optional[str],
        voice_channel_id: str,
        guild_id: str,
    ) -> Recording:
        """Create a Recording and start the audio capture task."""
        if self._active_recording and self._active_recording.status in {
            "recording", "degraded"
        }:
            raise RuntimeError(
                f"Session {self._active_recording.id} is already active"
            )

        recording = create_recording(
            voice_channel_id=voice_channel_id,
            guild_id=guild_id,
            campaign_slug=campaign_slug,
            data_dir=self._data_dir,
        )
        self._active_recording = recording
        self._stop_event.clear()
        self._task = asyncio.create_task(
            self._session_loop(recording),
            name=f"bot-session-{recording.id[:8]}",
        )
        log.info("Recording session started: %s", recording.id)
        return recording

    async def stop_session(self) -> None:
        """Signal the session to stop and wait for it to finalise."""
        self._stop_event.set()
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await asyncio.wait_for(self._task, timeout=30)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
        log.info("Recording session stopped: %s",
                 self._active_recording.id if self._active_recording else "none")

    # ------------------------------------------------------------------
    # Internal session loop
    # ------------------------------------------------------------------

    async def _session_loop(self, recording: Recording) -> None:
        """Read audio frames, route to writers, handle reconnects."""
        token = self._resolve_discord_token(recording)
        if token is None:
            self._end_live()  # no _finalise on this path
            return

        attempt = 0
        try:
            while not self._stop_event.is_set():
                result = await self._run_connection_attempt(recording, token, attempt)
                if result is None:   # fatal disconnect; status already set
                    return
                if result:           # transient disconnect; schedule reconnect
                    attempt += 1
                else:                # clean exit or stop requested
                    break
        except asyncio.CancelledError:
            pass  # clean stop via stop_session()
        finally:
            await self._finalise(recording)

    def _resolve_discord_token(self, recording: Recording) -> Optional[str]:
        """Return the configured bot token, or None after aborting the recording."""
        token = os.environ.get("DISCORD_BOT_TOKEN", "")
        if not token:
            from wisper_transcribe.config import load_config
            token = load_config().get("discord_bot_token", "")
        if not token:
            if self._source_factory is _unix_socket_source:
                log.error(
                    "No Discord bot token configured; aborting recording %s", recording.id
                )
                recording.status = "failed"
                recording.ended_at = datetime.now(timezone.utc)
                update_recording_status(recording.id, "failed", self._data_dir,
                                        ended_at=recording.ended_at)
                return None
            return "__test_token__"  # non-production source factory; token unused by sidecar
        return token

    async def _run_connection_attempt(
        self, recording: Recording, token: str, attempt: int
    ) -> Optional[bool]:
        """Drive one sidecar connection. Returns True=reconnect, False=done, None=fatal."""
        self._ensure_writers(recording)
        source = self._source_factory(
            recording.id, recording.voice_channel_id, recording.guild_id, token
        )
        async for user_id, pcm in source:
            if self._stop_event.is_set():
                return False
            if user_id == CTRL_USER_ID:
                close_code = struct.unpack("<I", pcm[:4])[0]
                should_retry = await self._handle_disconnect(recording, close_code, attempt)
                return True if should_retry else None
            self._route_frame(user_id, pcm, recording)
        return False  # source exhausted cleanly

    def _ensure_writers(self, recording: Recording) -> None:
        """Initialise the combined-track writer (idempotent across reconnects)."""
        if self._combined_writer is None:
            self._combined_dir = (
                self._data_dir / "recordings" / recording.id / "combined"
            )
            self._combined_writer = SegmentedWavWriter(stream_dir=self._combined_dir)
            self._combined_segment_started_at = datetime.now(timezone.utc)

    def _route_frame(
        self, user_id: str, pcm: bytes, recording: Recording
    ) -> None:
        """Route one 20 ms 48 kHz stereo PCM frame to the right writer.

        `__mixed__` is JDA's pre-mixed all-speakers track (see
        `handleCombinedAudio` in Main.java) — it is the combined track
        directly, not a per-user stream, so it bypasses per-user-dir
        creation, auto-tagging, and unbound-speaker tracking entirely.
        """
        mono_16k = downsample_48k_stereo_to_16k_mono(pcm)

        if user_id == MIXED_USER_ID:
            self._feed_live(user_id, mono_16k)
            completed_path = self._combined_writer.write(mono_16k)
            if completed_path is not None:
                self._combined_segment_started_at = record_completed_wav_segment(
                    recording.id,
                    completed_path,
                    self._combined_segment_started_at,
                    finalized=True,
                    data_dir=self._data_dir,
                )
            return

        if user_id not in self._writers:
            per_user_dir = (
                self._data_dir
                / "recordings"
                / recording.id
                / "per-user"
                / user_id
            )
            self._writers[user_id] = SegmentedWavWriter(stream_dir=per_user_dir)
            if user_id not in recording.discord_speakers:
                profile_key = ""
                if recording.campaign_slug:
                    resolved = lookup_profile_by_discord_id(
                        recording.campaign_slug, user_id, data_dir=self._data_dir
                    )
                    if resolved:
                        profile_key = resolved
                recording.discord_speakers[user_id] = profile_key
                if not profile_key and user_id not in recording.unbound_speakers:
                    recording.unbound_speakers.append(user_id)
                try:
                    bind_recording_speaker(recording.id, user_id, profile_key or "", self._data_dir)
                except Exception:
                    log.warning("Could not record speaker %s on recording %s", user_id,
                                recording.id, exc_info=True)

        self._writers[user_id].write(mono_16k)
        # After the binding above, so the sink's name lookup can see it.
        self._feed_live(user_id, mono_16k)

    async def _handle_disconnect(
        self, recording: Recording, close_code: int, attempt: int
    ) -> bool:
        """Decide whether to retry. Returns True = retry, False = abort."""
        if close_code in _PERMANENT:
            log.warning(
                "Permanent disconnect (code %d) on recording %s — aborting",
                close_code, recording.id,
            )
            recording.status = "failed"
            recording.ended_at = datetime.now(timezone.utc)
            update_recording_status(recording.id, "failed", self._data_dir,
                                    ended_at=recording.ended_at)
            return False

        if attempt >= len(self._backoff):
            log.warning(
                "Max retries (%d) exhausted on recording %s — marking degraded",
                len(self._backoff), recording.id,
            )
            recording.status = "degraded"
            update_recording_status(recording.id, "degraded", self._data_dir)
            return False

        delay = self._backoff[attempt]
        log.info(
            "Transient disconnect (code %d), retrying in %ds (attempt %d/%d)",
            close_code, delay, attempt + 1, len(self._backoff),
        )
        rejoin = RejoinAttempt(
            timestamp=datetime.now(timezone.utc),
            close_code=close_code,
            attempt_number=attempt + 1,
        )
        recording.rejoin_log.append(rejoin)
        try:
            append_rejoin(recording.id, rejoin, self._data_dir)
        except Exception:
            log.warning("Could not log rejoin on recording %s", recording.id, exc_info=True)

        if delay > 0:
            await asyncio.sleep(delay)
        return True

    def _store_combined(self, recording_id: str, combined_dir) -> Optional[Path]:
        """Join the combined-track segments and store them as ``combined.flac``.

        The FLAC is verified before the joined WAV is deleted; on any failure
        the WAV is kept and becomes the combined file, so the capture still
        finishes. Returns None when no audio was captured.
        """
        combined_out = combined_wav_path_for(recording_id, self._data_dir)
        combined_out.parent.mkdir(parents=True, exist_ok=True)
        try:
            merged = concat_wav_segments(combined_dir, combined_out)
        except Exception as exc:
            log.warning("Failed to concatenate combined-track segments: %s", exc)
            return None
        if merged is not None and encode_combined_flac(recording_id, merged, self._data_dir) is not None:
            merged.unlink(missing_ok=True)
            return combined_path_for(recording_id, self._data_dir)
        return merged

    async def _finalise(self, recording: Recording) -> None:
        """Close all writers, merge the combined track, mark recording completed.

        Concatenates the combined-track segments into a WAV, encodes it to
        ``recordings/<id>/combined.flac`` and verifies the frame count, then
        deletes the WAV; when any step fails the WAV is kept. Either way
        ``combined_path`` points at the file that survived, or stays None when
        no audio was captured. The live preview is detached first and its job
        told to end, whether the user pressed Stop or the session ended itself.
        """
        self._end_live()
        for writer in self._writers.values():
            try:
                writer.finalize()
            except Exception as exc:
                log.warning("Failed to finalise writer: %s", exc)
        self._writers.clear()

        if self._combined_writer:
            final_path: Optional[Path] = None
            try:
                final_path = self._combined_writer.finalize()
            except Exception as exc:
                log.warning("Failed to finalise combined writer: %s", exc)
            if final_path is not None:
                record_completed_wav_segment(
                    recording.id,
                    final_path,
                    self._combined_segment_started_at,
                    finalized=True,
                    data_dir=self._data_dir,
                )

            combined_dir = self._combined_dir
            self._combined_writer = None
            self._combined_dir = None
            self._combined_segment_started_at = None

            # Joining and encoding a long session takes minutes: off the event loop.
            merged = await asyncio.to_thread(self._store_combined, recording.id, combined_dir)
            if merged is not None:
                recording.combined_path = merged
                log.info("Recording %s combined track written to %s", recording.id, merged)

        await asyncio.to_thread(register_capture_files, recording.id, self._data_dir)
        try:
            await asyncio.to_thread(trim_recording_audio, recording.id, self._data_dir)
        except Exception:
            log.warning("Could not trim recording %s", recording.id, exc_info=True)

        # Degraded (rejoins exhausted) is a live state: once the session ends it
        # completes like any other, or it would block every new session. The
        # rejoin log keeps the history; only failed is terminal.
        became_completed = recording.status in ("recording", "degraded")
        if became_completed:
            recording.status = "completed"
            recording.ended_at = datetime.now(timezone.utc)

        # combined.flac's path is derived from the layout, so only a status
        # change needs writing; a failed status saved by a disconnect handler
        # is kept.
        if became_completed:
            update_recording_status(recording.id, "completed", self._data_dir,
                                    ended_at=recording.ended_at)
            log.info("Recording %s finalised as completed", recording.id)
        # The denoised playback copy is made in the background.
        start_listen_copy(recording.id, self._data_dir)
