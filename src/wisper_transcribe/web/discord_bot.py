"""BotManager — manages the JDA recording sidecar subprocess.

- Python opens a Unix socket server; the JDA sidecar connects and writes
  length-prefixed 48 kHz stereo PCM frames.
- Wire format: [u32 user_id_len][user_id bytes][u32 pcm_len][pcm bytes]
- PCM samples are signed 16-bit **big-endian**, as JDA delivers them.
- ``user_id == "__mixed__"`` is JDA's pre-mixed all-speakers track.
- Control frame: ``user_id == "__ctrl__"``, pcm = ``struct.pack("<I", close_code)``.
- The stream ending without a control frame means the sidecar died; the source
  reports it as ``CLOSE_SIDECAR_LOST`` so the session rejoins.
- Tests inject ``audio_source_factory=`` instead of a real sidecar.

The wire format is the stable interface: a Python sidecar emitting the same
frames can replace the Java one (see docs/dev/plan.md, "DAVE sidecar → Python").
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import struct
import subprocess
import time
from contextlib import aclosing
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

# Close codes that end the session. Main.java sends 4004 (bad token), 4011
# (server or channel not found) and 4014 (kicked, channel deleted, permission
# lost); anything else is retried.
_PERMANENT = frozenset({4004, 4011, 4014, 4022})
# Discord's "voice server crashed", reused for a sidecar that dies.
CLOSE_SIDECAR_LOST = 4015

# How long the sidecar gets to connect back, to leave the channel by itself
# once stdin closes, and to die after each signal.
_CONNECT_TIMEOUT_S = 15.0
_EXIT_TIMEOUT_S = 3.0
# A connection that lasted this long was good: the next drop starts a fresh
# set of rejoin attempts.
_GOOD_CONNECTION_S = 60.0


# Why a session failed, by the generic code used in ``?error=`` and
# ``BotManager.last_error``. Shown on the Record page and returned by the API.
DISCORD_ERRORS = {
    "discord_unsupported": "Discord recording doesn't run natively on Windows. "
                           "Run wisper in Docker or WSL to use it.",
    "discord_no_java": "Discord recording needs Java 25 or newer, and none was found.",
    "discord_no_sidecar": "The Discord bot program (discord-bot-all.jar) isn't installed. "
                          "The Docker image includes it.",
    "discord_no_token": "No Discord bot token is set. Add one on the Config page.",
    "discord_bad_token": "Discord rejected the bot token. Check it on the Config page.",
    "discord_not_found": "The bot can't see that server or voice channel. "
                         "Check that it was invited and that the IDs are right.",
    "discord_start_failed": "The Discord bot program didn't start. The server log says why.",
    "discord_disconnected": "The bot was disconnected from the voice channel and the session "
                            "ended. What it recorded was saved.",
    "discord_failed": "The Discord session stopped on an error. Anything it recorded was kept; "
                      "open the recording to recover it.",
}
_ERROR_BY_CLOSE_CODE = {4004: "discord_bad_token", 4011: "discord_not_found"}


class SidecarError(Exception):
    """The Discord sidecar can't run. ``code`` is a key of ``DISCORD_ERRORS``."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# JAR discovery
# ---------------------------------------------------------------------------

def _find_sidecar_jar() -> Path:
    """Return the path to the JDA sidecar fat JAR.

    Lookup order:
      1. WISPER_SIDECAR_JAR env var
      2. discord-bot/discord-bot-all.jar alongside the running process (Docker)
      3. discord-bot/ in the repo root, or Gradle's output folder below it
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
    for folder in (pkg_dir / "discord-bot", pkg_dir / "discord-bot" / "build" / "libs"):
        if (folder / "discord-bot-all.jar").exists():
            return folder / "discord-bot-all.jar"

    raise FileNotFoundError(
        "JDA sidecar JAR not found. Build it with: cd discord-bot && gradle shadowJar\n"
        "Or set WISPER_SIDECAR_JAR to the path of discord-bot-all.jar"
    )


def sidecar_problem() -> Optional[SidecarError]:
    """Why the sidecar can't be started on this machine, or None."""
    if not hasattr(asyncio, "start_unix_server"):
        return SidecarError(
            "discord_unsupported",
            "Discord recording needs Unix sockets, which Python doesn't offer on Windows; "
            "run wisper in Docker or WSL")
    if shutil.which("java") is None:
        return SidecarError("discord_no_java", "Java was not found; Discord recording needs Java 25+")
    try:
        jar = _find_sidecar_jar()
    except FileNotFoundError as exc:
        return SidecarError("discord_no_sidecar", str(exc))
    if not jar.is_file():
        return SidecarError("discord_no_sidecar", f"WISPER_SIDECAR_JAR does not exist: {jar}")
    return None


# ---------------------------------------------------------------------------
# Unix socket frame reader
# ---------------------------------------------------------------------------

async def _read_frame(reader: asyncio.StreamReader) -> tuple[str, bytes]:
    """Read one length-prefixed frame: ``(user_id, pcm_bytes)``.

    Raises ``IncompleteReadError`` at the end of the stream. Don't wrap it in a
    timeout: cancelling a half-read frame loses its first bytes, and every
    later frame is then misread.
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
    disconnect handling; a sidecar that dies without sending one ends the
    stream with a ``CLOSE_SIDECAR_LOST`` frame.

    Raises ``SidecarError`` when the sidecar never connects. However it ends,
    the sidecar is stopped and the socket removed before it returns, so close
    it (``aclosing``) before opening another.
    """
    from wisper_transcribe.config import get_data_dir

    data_dir = get_data_dir()
    socket_path = data_dir / "discord-bot.sock"
    socket_path.unlink(missing_ok=True)  # left by a crash

    # Use a Future to capture the first (and only) connection
    connected: asyncio.Future = asyncio.get_running_loop().create_future()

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
    log.info("Starting JDA sidecar: %s", ["***" if arg == token else arg for arg in cmd])

    server = await asyncio.start_unix_server(_on_connect, path=str(socket_path))
    proc: Optional[asyncio.subprocess.Process] = None
    try:
        proc = await asyncio.create_subprocess_exec(*cmd, stdin=subprocess.PIPE)
        exited = asyncio.ensure_future(proc.wait())
        try:
            await asyncio.wait({connected, exited}, timeout=_CONNECT_TIMEOUT_S,
                               return_when=asyncio.FIRST_COMPLETED)
        finally:
            exited.cancel()
        if not connected.done():
            raise SidecarError("discord_start_failed",
                               f"the JDA sidecar did not connect (exit code {proc.returncode})")
        reader, _writer = connected.result()
        log.info("JDA sidecar connected on %s", socket_path)

        # No timeout or process polling: a sidecar that exits closes its end.
        told_why = False
        while True:
            try:
                frame = await _read_frame(reader)
            except (asyncio.IncompleteReadError, ConnectionError):
                break
            told_why = told_why or frame[0] == CTRL_USER_ID
            yield frame
        if not told_why:
            log.warning("The JDA sidecar stopped without a disconnect code")
            yield CTRL_USER_ID, struct.pack("<I", CLOSE_SIDECAR_LOST)
    finally:
        try:
            await _stop_sidecar(proc, connected, server)
        finally:
            if proc is not None and proc.returncode is None:
                proc.kill()  # cleanup itself was cancelled
            socket_path.unlink(missing_ok=True)


async def _stop_sidecar(
    proc: Optional[asyncio.subprocess.Process],
    connected: asyncio.Future,
    server: asyncio.AbstractServer,
) -> None:
    """Close the connection, stop the sidecar, then close the server.

    In that order: ``Server.wait_closed()`` waits for open connections, so
    awaiting it first never returns. Closing the connection also frees a
    sidecar blocked on writing to it, and closing stdin asks it to leave the
    voice channel; signals follow only if it doesn't.
    """
    if connected.done() and not connected.cancelled():
        connected.result()[1].close()
    if proc is not None and proc.returncode is None:
        try:
            proc.stdin.close()
        except Exception:
            pass
        for signal_it in (None, proc.terminate, proc.kill):
            try:
                if signal_it is not None:
                    signal_it()
                await asyncio.wait_for(proc.wait(), timeout=_EXIT_TIMEOUT_S)
                break
            except ProcessLookupError:
                break
            except asyncio.TimeoutError:
                log.warning("The JDA sidecar is still running; stopping it harder")
    server.close()
    try:
        await asyncio.wait_for(server.wait_closed(), timeout=_EXIT_TIMEOUT_S)
    except asyncio.TimeoutError:
        log.warning("The sidecar's socket did not close in time")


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
        # The whole session (capture, then finalise) and, inside it, the
        # capture. Stop cancels only the capture: cancelling the finalise
        # would leave the recording "recording" for good.
        self._task: Optional[asyncio.Task] = None
        self._capture_task: Optional[asyncio.Task] = None
        # Why the last session failed: a generic code the Record page shows.
        self.last_error: Optional[str] = None
        # Live preview (web/discord_live.py): a DiscordLiveBuffer fed from
        # _route_frame, and a callback that ends its JOB_LIVE job when the
        # session finishes on its own.
        self._live_sink = None
        self._live_on_end: Optional[Callable[[], None]] = None
        self._disk_failing = False

    # ------------------------------------------------------------------
    # Lifecycle (mirrors JobQueue)
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Called from FastAPI lifespan — initialises state."""
        log.info("BotManager started")

    async def stop(self) -> None:
        """Called from FastAPI lifespan — stops any active session, and waits
        for its audio to be saved."""
        self._request_stop()
        if self._task and not self._task.done():
            await asyncio.wait({self._task})
        log.info("BotManager stopped")

    def _request_stop(self) -> None:
        """End the capture. Only the first request cancels it: another would
        interrupt the sidecar's cleanup."""
        if self._stop_event.is_set():
            return
        self._stop_event.set()
        if self._capture_task is not None:
            self._capture_task.cancel()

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
        """Create a Recording and start the audio capture task.

        Raises ``RuntimeError`` while a session is active, and ``SidecarError``
        (before anything is created) when Discord recording can't work here.
        """
        if self._active_recording and self._active_recording.status in {
            "recording", "degraded"
        }:
            raise RuntimeError(
                f"Session {self._active_recording.id} is already active"
            )
        if self._task is not None and not self._task.done():
            raise RuntimeError("the previous session is still being saved")
        if self._source_factory is _unix_socket_source:
            problem = sidecar_problem()
            if problem is not None:
                log.error("Cannot record Discord: %s", problem)
                raise problem

        recording = create_recording(
            voice_channel_id=voice_channel_id,
            guild_id=guild_id,
            campaign_slug=campaign_slug,
            data_dir=self._data_dir,
        )
        self._active_recording = recording
        self.last_error = None
        self._disk_failing = False
        self._capture_task = None
        self._stop_event.clear()
        self._task = asyncio.create_task(
            self._session_loop(recording),
            name=f"bot-session-{recording.id[:8]}",
        )
        log.info("Recording session started: %s", recording.id)
        return recording

    async def stop_session(self) -> None:
        """End the session and wait for it to finalise. Safe to call again.

        Joining and encoding a long session can outlast the wait; it carries
        on in the background and the recording completes when it is done.
        """
        self._request_stop()
        if self._task and not self._task.done():
            await asyncio.wait({self._task}, timeout=30)
        log.info("Recording session stopped: %s",
                 self._active_recording.id if self._active_recording else "none")

    # ------------------------------------------------------------------
    # Internal session loop
    # ------------------------------------------------------------------

    async def _session_loop(self, recording: Recording) -> None:
        """Run the capture until it ends or is stopped, then finalise."""
        token = self._resolve_discord_token(recording)
        if token is None:
            self._end_live()  # no _finalise on this path
            return

        if not self._stop_event.is_set():
            self._capture_task = asyncio.create_task(self._capture(recording, token))
            await asyncio.wait({self._capture_task})
            if not self._capture_task.cancelled():
                exc = self._capture_task.exception()
                if exc is not None:
                    self._fail(recording, exc)
        await self._finalise(recording)

    def _fail(self, recording: Recording, exc: BaseException) -> None:
        """Record why a capture ended on an error; the session becomes failed."""
        self.last_error = exc.code if isinstance(exc, SidecarError) else "discord_failed"
        log.error("Discord recording %s failed: %s", recording.id, exc, exc_info=exc)
        self._set_status(recording, "failed")

    def _set_status(self, recording: Recording, status: str) -> None:
        """Set the status here and in the database. Never raises: a database
        error must not end the capture or skip the finalise."""
        recording.status = status
        if status in ("failed", "completed"):
            recording.ended_at = datetime.now(timezone.utc)
        try:
            update_recording_status(recording.id, status, self._data_dir,
                                    ended_at=recording.ended_at)
        except Exception:
            log.warning("Could not save status %s for recording %s", status, recording.id,
                        exc_info=True)

    async def _capture(self, recording: Recording, token: str) -> None:
        """Read audio frames, route to writers, handle reconnects."""
        attempt = 0
        while True:
            try:
                following = await self._run_connection_attempt(recording, token, attempt)
            except SidecarError as exc:
                if attempt == 0:
                    raise
                # A rejoin that couldn't start counts as another drop.
                log.warning("Rejoin failed: %s", exc)
                if not await self._handle_disconnect(recording, CLOSE_SIDECAR_LOST, attempt):
                    return
                following = attempt + 1
            if following is None:
                return
            attempt = following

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
                self.last_error = "discord_no_token"
                self._set_status(recording, "failed")
                return None
            return "__test_token__"  # non-production source factory; token unused by sidecar
        return token

    async def _run_connection_attempt(
        self, recording: Recording, token: str, attempt: int
    ) -> Optional[int]:
        """Drive one sidecar connection. Returns the next attempt number, or
        None when the session is over (its status is already set)."""
        self._ensure_writers(recording)
        close_code = None
        started = time.monotonic()
        # aclosing: the old sidecar and its socket must be gone before a rejoin
        # opens new ones.
        async with aclosing(self._source_factory(
            recording.id, recording.voice_channel_id, recording.guild_id, token
        )) as source:
            async for user_id, pcm in source:
                if user_id == CTRL_USER_ID:
                    close_code = struct.unpack("<I", pcm[:4])[0]
                    break
                self._route_frame(user_id, pcm, recording)
        if close_code is None:
            return None  # source exhausted cleanly
        if time.monotonic() - started >= _GOOD_CONNECTION_S:
            attempt = 0
        return attempt + 1 if await self._handle_disconnect(recording, close_code, attempt) else None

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
            completed_path = self._write(self._combined_writer, mono_16k, recording)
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

        self._write(self._writers[user_id], mono_16k, recording)
        # After the binding above, so the sink's name lookup can see it.
        self._feed_live(user_id, mono_16k)

    def _write(self, writer: SegmentedWavWriter, pcm: bytes, recording: Recording) -> Optional[Path]:
        """Write to a track. A disk error doesn't end the session: the writer
        keeps the audio and retries it with the next frame."""
        try:
            completed = writer.write(pcm)
        except OSError as exc:
            if not self._disk_failing:
                self._disk_failing = True
                log.error("Could not save audio for recording %s (%s); retrying", recording.id, exc)
                if recording.status == "recording":
                    self._set_status(recording, "degraded")
            return None
        if self._disk_failing and not any(
            w.failing for w in (self._combined_writer, *self._writers.values())
        ):
            self._disk_failing = False
            log.info("Saving audio for recording %s again", recording.id)
            if recording.status == "degraded":
                self._set_status(recording, "recording")
        return completed

    async def _handle_disconnect(
        self, recording: Recording, close_code: int, attempt: int
    ) -> bool:
        """Decide whether to retry. Returns True = retry, False = abort."""
        if close_code in _PERMANENT:
            log.warning(
                "Permanent disconnect (code %d) on recording %s — aborting",
                close_code, recording.id,
            )
            self.last_error = _ERROR_BY_CLOSE_CODE.get(close_code, "discord_disconnected")
            self._set_status(recording, "failed")
            return False

        if attempt >= len(self._backoff):
            log.warning(
                "Max retries (%d) exhausted on recording %s — marking degraded",
                len(self._backoff), recording.id,
            )
            self.last_error = "discord_disconnected"
            self._set_status(recording, "degraded")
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
        finishes. Returns None when no audio was captured; raises when the
        segments couldn't be joined.
        """
        combined_out = combined_wav_path_for(recording_id, self._data_dir)
        combined_out.parent.mkdir(parents=True, exist_ok=True)
        merged = concat_wav_segments(combined_dir, combined_out)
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

        When the segments can't be joined (disk full) the recording is marked
        failed, which offers Recover: the segments are all still there.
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
            try:
                merged = await asyncio.to_thread(self._store_combined, recording.id, combined_dir)
            except Exception as exc:
                merged = None
                self._fail(recording, exc)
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
        if recording.status in ("recording", "degraded"):
            # combined.flac's path is derived from the layout, so only the
            # status needs writing.
            self._set_status(recording, "completed")
            log.info("Recording %s finalised as completed", recording.id)
        # The denoised playback copy is made in the background.
        start_listen_copy(recording.id, self._data_dir)
