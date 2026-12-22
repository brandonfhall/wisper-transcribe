"""Recording manager — Discord and local recording sessions.

Data lives in ``wisper.db`` (``recordings`` plus the ``recording_discord``
subtype, ``recording_speakers``, ``recording_segments``, ``recording_markers``,
``recording_rejoins``). Audio stays on disk in a fixed
layout under ``$DATA_DIR/recordings/<id>/``:

    per-user/<track>/NNNN.wav   60 s segments per Discord user id, or mic/system
    combined/NNNN.wav           60 s segments of the mixed track
    combined.flac               concatenated at session end (a legacy capture left combined.wav)
    live_transcript.md          live draft (local sessions)

``combined.flac`` (or a legacy ``combined.wav``) is the recording's only lasting
audio. Readers resolve either suffix through :func:`existing_combined_path`,
preferring ``.flac`` when both exist. Once it is verified complete,
:func:`trim_recording_audio` deletes ``combined/`` and the per-user tracks
nothing still needs: all of a local session's, and a Discord user's once that
user is bound to a profile (an unbound user's track is what enrollment reads).
Segment rows stay as metadata.

so paths are never stored: :class:`~wisper_transcribe.models.Recording`'s
``combined_path``, ``per_user_dir``, and segment ``path`` are derived from
the layout. So is ``status``: only the capture lifecycle is stored
(``capture_status``); ``transcribed`` means the recording has a transcript
(``transcript_id``, which ``ON DELETE SET NULL`` clears when the transcript
is deleted) and ``transcribing`` means a pending or running transcription
job for it exists in ``jobs``. Startup marks jobs left pending or running as
interrupted, so a recording can never be stuck in ``transcribing``.

Writes never lose each other's updates: :func:`save_recording` updates the
recording's own fields and only *adds* missing segment, marker, and rejoin
rows, so a long-lived ``Recording`` held by a capture manager can't erase a
marker another request appended meanwhile.
"""
from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import threading
import uuid
import wave
from datetime import UTC, datetime, timezone
from pathlib import Path
from typing import Optional

from . import db, file_registry
from .config import get_data_dir
from .models import Marker, Recording, RejoinAttempt, SegmentRecord
from .path_utils import validate_path_component

log = logging.getLogger(__name__)

CAPTURE_STATUSES = ("recording", "degraded", "completed", "failed")
ACTIVE_CAPTURE = ("recording", "degraded")
# The capture hot path waits at most this long for the database, then logs
# and carries on (startup reconcile restores missing segment rows).
HOT_PATH_BUSY_MS = 500
# Directories awaiting deletion after a trim; removed at startup if a crash left them.
TRASH_PREFIX = ".wisper-trash-"


# ---------------------------------------------------------------------------
# Path helpers (fixed layout)
# ---------------------------------------------------------------------------

def get_recordings_dir(data_dir: Optional[Path] = None) -> Path:
    base = Path(data_dir) if data_dir else get_data_dir()
    return base / "recordings"


def get_recording_dir(recording_id: str, data_dir: Optional[Path] = None) -> Path:
    return get_recordings_dir(data_dir) / recording_id


def combined_path_for(recording_id: str, data_dir: Optional[Path] = None) -> Path:
    """Where a new capture writes its combined track: ``combined.flac``."""
    return get_recording_dir(recording_id, data_dir) / "combined.flac"


def combined_wav_path_for(recording_id: str, data_dir: Optional[Path] = None) -> Path:
    """The legacy ``combined.wav`` a pre-FLAC capture left, if any."""
    return get_recording_dir(recording_id, data_dir) / "combined.wav"


def existing_combined_path(recording_id: str,
                           data_dir: Optional[Path] = None) -> Optional[Path]:
    """The recording's combined track on disk: ``.flac`` if present, else ``.wav``.

    Every reader resolves through here so a legacy ``combined.wav`` stays
    readable and a new ``combined.flac`` is preferred when both exist (e.g.
    during a conversion). Returns None when neither is a file.
    """
    directory = get_recording_dir(recording_id, data_dir)
    for name in ("combined.flac", "combined.wav"):
        path = directory / name
        if path.is_file():
            return path
    return None


def segment_path_for(recording_id: str, idx: int, data_dir: Optional[Path] = None) -> Path:
    return get_recording_dir(recording_id, data_dir) / "combined" / f"{idx:04d}.wav"


# ---------------------------------------------------------------------------
# Security: recording ID validation (regex + os.path round-trip; .claude/rules/web-security.md)
# ---------------------------------------------------------------------------

def _validate_recording_id(recording_id: str) -> Optional[str]:
    return validate_path_component(recording_id, "_recordings_guard")


# ---------------------------------------------------------------------------
# Timestamps: ISO-8601 UTC with microseconds (markers can be a second apart)
# ---------------------------------------------------------------------------

def _ts(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _dt(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Load
# ---------------------------------------------------------------------------

def _load(conn: sqlite3.Connection, data_dir: Optional[Path],
          where: str = "", params: tuple = ()) -> dict[str, Recording]:
    # recordings.campaign_id is the campaign chosen when recording started, used
    # until a transcript exists; a transcribed recording's campaign is its transcript's.
    rows = conn.execute(
        "SELECT r.*, c.slug AS campaign_slug, "
        "d.guild_id, d.voice_channel_id, "
        "(SELECT j.id FROM jobs j WHERE j.recording_id = r.id AND j.type = 'transcription' "
        " ORDER BY j.created_at DESC, j.rowid DESC LIMIT 1) AS latest_job_id, "
        "EXISTS (SELECT 1 FROM jobs j WHERE j.recording_id = r.id AND j.type = 'transcription' "
        " AND j.status IN ('pending', 'running')) AS job_active "
        "FROM recordings r "
        "LEFT JOIN transcripts t ON t.id = r.transcript_id "
        "LEFT JOIN campaigns c ON c.id = "
        "CASE WHEN r.transcript_id IS NOT NULL THEN t.campaign_id ELSE r.campaign_id END "
        "LEFT JOIN recording_discord d ON d.recording_id = r.id "
        f"{where} ORDER BY r.rowid",
        params,
    ).fetchall()
    if not rows:
        return {}
    ids = [r["id"] for r in rows]
    marks = ",".join("?" * len(ids))

    def _children(sql: str) -> dict[str, list]:
        out: dict[str, list] = {}
        for row in conn.execute(sql.format(marks=marks), ids):
            out.setdefault(row["recording_id"], []).append(row)
        return out

    speakers = _children(
        "SELECT s.recording_id, s.discord_user_id, p.key FROM recording_speakers s "
        "LEFT JOIN profiles p ON p.id = s.profile_id WHERE s.recording_id IN ({marks}) "
        "ORDER BY s.rowid")
    segments = _children("SELECT * FROM recording_segments WHERE recording_id IN ({marks}) ORDER BY idx")
    markers = _children("SELECT * FROM recording_markers WHERE recording_id IN ({marks}) ORDER BY marked_at")
    rejoins = _children("SELECT * FROM recording_rejoins WHERE recording_id IN ({marks}) ORDER BY attempted_at")

    recordings: dict[str, Recording] = {}
    for r in rows:
        rid = r["id"]
        started = _dt(r["started_at"])
        tid = r["transcript_id"]
        transcript_path = None
        if tid is not None:
            from .transcript_locations import locate
            loc = locate(tid, conn=conn)
            transcript_path = loc.md if loc is not None else None
        if tid is not None:
            status = "transcribed"
        elif r["capture_status"] == "completed" and r["job_active"]:
            status = "transcribing"
        else:
            status = r["capture_status"]
        combined = existing_combined_path(rid, data_dir)
        has_combined = combined is not None
        spk = speakers.get(rid, [])
        recordings[rid] = Recording(
            id=rid,
            campaign_slug=r["campaign_slug"],
            started_at=started,
            ended_at=_dt(r["ended_at"]),
            status=status,
            voice_channel_id=r["voice_channel_id"] or "",
            guild_id=r["guild_id"] or "",
            discord_speakers={s["discord_user_id"]: s["key"] or "" for s in spk},
            segment_manifest=[
                SegmentRecord(index=s["idx"], stream="mixed", started_at=_dt(s["started_at"]),
                              duration_s=s["duration_s"],
                              path=segment_path_for(rid, s["idx"], data_dir),
                              finalized=bool(s["finalized"]))
                for s in segments.get(rid, [])
            ],
            combined_path=combined,
            per_user_dir=get_recording_dir(rid, data_dir) / "per-user",
            transcript_path=transcript_path,
            transcript_id=tid,
            rejoin_log=[
                RejoinAttempt(timestamp=_dt(j["attempted_at"]), close_code=j["close_code"],
                              attempt_number=j["attempt_number"])
                for j in rejoins.get(rid, [])
            ],
            notes=r["notes"],
            unbound_speakers=[s["discord_user_id"] for s in spk if s["key"] is None],
            job_id=r["latest_job_id"],
            source=r["source"],
            name=r["name"],
            markers=[
                Marker(timestamp=_dt(m["marked_at"]),
                       elapsed_s=(_dt(m["marked_at"]) - started).total_seconds())
                for m in markers.get(rid, [])
            ],
            recovered_at=_dt(r["recovered_at"]),
            # A failed session whose audio is on disk: its segments, or a
            # combined track a disconnect (bot kicked, channel deleted) left.
            recoverable=(r["capture_status"] == "failed"
                         and (has_combined or _has_segment_files(rid, data_dir))),
        )
    return recordings


def _has_segment_files(recording_id: str, data_dir: Optional[Path]) -> bool:
    combined_dir = get_recording_dir(recording_id, data_dir) / "combined"
    return combined_dir.is_dir() and any(combined_dir.glob("*.wav"))


def load_recordings(data_dir: Optional[Path] = None) -> dict[str, Recording]:
    """All recordings by id, oldest first, with status and paths derived."""
    with db.connection(data_dir) as conn:
        return _load(conn, data_dir)


def load_recording(recording_id: str, data_dir: Optional[Path] = None) -> Optional[Recording]:
    with db.connection(data_dir) as conn:
        return _load(conn, data_dir, "WHERE r.id = ?", (recording_id,)).get(recording_id)


def recording_for_transcript(transcript_id: int,
                             data_dir: Optional[Path] = None) -> Optional[Recording]:
    """The recording whose ``transcript_id`` is this transcript, or None."""
    with db.connection(data_dir) as conn:
        row = conn.execute("SELECT id FROM recordings WHERE transcript_id = ?",
                           (transcript_id,)).fetchone()
        if row is None:
            return None
        return _load(conn, data_dir, "WHERE r.id = ?", (row["id"],)).get(row["id"])


# ---------------------------------------------------------------------------
# Save
# ---------------------------------------------------------------------------

def _check_derived(rec: Recording, data_dir: Optional[Path]) -> None:
    """Refuse values that can only be derived, so a caller can't believe it
    stored something that is silently recomputed."""
    if rec.status not in CAPTURE_STATUSES and rec.status not in ("transcribing", "transcribed"):
        raise ValueError(f"unknown recording status {rec.status!r}")
    if rec.combined_path is not None and Path(rec.combined_path) not in (
            combined_path_for(rec.id, data_dir), combined_wav_path_for(rec.id, data_dir)):
        raise ValueError("combined_path is fixed: recordings/<id>/combined.wav or .flac")
    for seg in rec.segment_manifest:
        if seg.stream != "mixed" or Path(seg.path) != segment_path_for(rec.id, seg.index, data_dir):
            raise ValueError("segment paths are fixed: recordings/<id>/combined/NNNN.wav (mixed)")
    if rec.source not in ("discord", "local"):
        raise ValueError(f"unknown recording source {rec.source!r}")


def _capture_status(conn: sqlite3.Connection, rec: Recording) -> str:
    """The stored capture state for ``rec.status``. ``transcribing`` and
    ``transcribed`` are derived, so they leave the stored state as it is."""
    if rec.status in CAPTURE_STATUSES:
        return rec.status
    row = conn.execute("SELECT capture_status FROM recordings WHERE id = ?", (rec.id,)).fetchone()
    return row[0] if row else "completed"


def _profile_id(conn: sqlite3.Connection, key: str) -> Optional[int]:
    if not key:
        return None
    row = conn.execute("SELECT id FROM profiles WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def save_recording(recording: Recording, data_dir: Optional[Path] = None) -> None:
    """Persist a recording's own fields; add (never remove) its segment,
    marker, and rejoin rows.

    For creating a recording and for edits made from a freshly loaded
    object. Capture code holds a long-lived ``Recording`` whose name and notes
    may be stale, so it uses the targeted writers instead
    (``update_recording_status``, ``bind_recording_speaker``,
    ``append_rejoin``, ``append_segment``, ``append_marker``); a test enforces it.

    Raises ValueError for values that are derived, not stored (a
    ``combined_path`` or segment path off the fixed layout).
    """
    rec = recording
    _check_derived(rec, data_dir)
    with db.transaction(data_dir) as conn:
        campaign_id = None
        if rec.campaign_slug:
            row = conn.execute("SELECT id FROM campaigns WHERE slug = ?", (rec.campaign_slug,)).fetchone()
            campaign_id = row[0] if row else None
        capture = _capture_status(conn, rec)
        ended = None if capture in ACTIVE_CAPTURE else _ts(rec.ended_at)
        recovered = _ts(getattr(rec, "recovered_at", None)) if capture == "completed" else None
        conn.execute(
            "INSERT INTO recordings (id, source, name, notes, campaign_id, transcript_id, "
            "capture_status, started_at, ended_at, recovered_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (id) DO UPDATE SET name = excluded.name, notes = excluded.notes, "
            "campaign_id = CASE WHEN recordings.transcript_id IS NULL "
            "THEN excluded.campaign_id ELSE recordings.campaign_id END, transcript_id = excluded.transcript_id, "
            "capture_status = excluded.capture_status, started_at = excluded.started_at, "
            "ended_at = excluded.ended_at, "
            "recovered_at = coalesce(excluded.recovered_at, recordings.recovered_at)",
            (rec.id, rec.source, rec.name, rec.notes, campaign_id,
             rec.transcript_id, capture,
             _ts(rec.started_at), ended, recovered),
        )
        if rec.source == "discord":
            conn.execute(
                "INSERT INTO recording_discord (recording_id, guild_id, voice_channel_id) "
                "VALUES (?, ?, ?) ON CONFLICT (recording_id) DO UPDATE SET "
                "guild_id = excluded.guild_id, voice_channel_id = excluded.voice_channel_id",
                (rec.id, rec.guild_id or "", rec.voice_channel_id or ""),
            )
            heard = dict.fromkeys(list(rec.discord_speakers) + list(rec.unbound_speakers))
            for uid in heard:
                if not str(uid).isdigit():
                    log.warning("Ignoring non-numeric Discord user id on recording %s", rec.id)
                    continue
                pid = _profile_id(conn, rec.discord_speakers.get(uid, ""))
                # A binding is never undone by a save: a long-lived capture
                # object may predate an enrollment that bound this user.
                conn.execute(
                    "INSERT INTO recording_speakers (recording_id, discord_user_id, profile_id) "
                    "VALUES (?, ?, ?) ON CONFLICT (recording_id, discord_user_id) DO UPDATE SET "
                    "profile_id = coalesce(excluded.profile_id, recording_speakers.profile_id)",
                    (rec.id, str(uid), pid),
                )
            for attempt in rec.rejoin_log:
                _insert_rejoin(conn, rec.id, attempt)
        for seg in rec.segment_manifest:
            _insert_segment(conn, rec.id, seg)
        for marker in rec.markers:
            conn.execute(
                "INSERT OR IGNORE INTO recording_markers (recording_id, marked_at) VALUES (?, ?)",
                (rec.id, _ts(marker.timestamp)),
            )


def _insert_segment(conn: sqlite3.Connection, recording_id: str, seg: SegmentRecord) -> None:
    conn.execute(
        "INSERT INTO recording_segments (recording_id, idx, started_at, duration_s, finalized) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT (recording_id, idx) DO UPDATE SET "
        "finalized = max(recording_segments.finalized, excluded.finalized), "
        "duration_s = max(recording_segments.duration_s, excluded.duration_s)",
        (recording_id, int(seg.index), _ts(seg.started_at), max(0.0, float(seg.duration_s)),
         int(bool(seg.finalized))),
    )


def _insert_rejoin(conn: sqlite3.Connection, recording_id: str, attempt: RejoinAttempt) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO recording_rejoins (recording_id, attempted_at, close_code, "
        "attempt_number) VALUES (?, ?, ?, ?)",
        (recording_id, _ts(attempt.timestamp), int(attempt.close_code),
         max(1, int(attempt.attempt_number))),
    )


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------

def default_recording_name(
    campaign_slug: Optional[str],
    started_at: Optional[datetime] = None,
    data_dir: Optional[Path] = None,
) -> str:
    """The name a recording gets when none is typed at Start.

    ``<campaign display name> YYYY-MM-DD`` for a recording in a campaign,
    else ``Recording YYYY-MM-DD``, in the server's local date. Names needn't
    be unique: two sessions on one day share it, and their transcripts get
    ``(2)``-style stems from ``next_free_stem``.
    """
    local = (started_at or datetime.now(timezone.utc)).astimezone()
    campaign_name = None
    if campaign_slug:
        with db.connection(data_dir) as conn:
            row = conn.execute("SELECT display_name FROM campaigns WHERE slug = ?",
                               (campaign_slug,)).fetchone()
        campaign_name = row[0] if row is not None else None
    return f"{campaign_name or 'Recording'} {local:%Y-%m-%d}"


def create_recording(
    voice_channel_id: str,
    guild_id: str,
    campaign_slug: Optional[str] = None,
    data_dir: Optional[Path] = None,
    source: str = "discord",
    name: Optional[str] = None,
) -> Recording:
    """Create and persist a new Recording in 'recording' status.

    `source` backs local capture sessions (`web/local_capture.py`):
    `voice_channel_id`/`guild_id` are empty strings there.
    `name` is the session title typed at Start; blank gets
    ``default_recording_name()`` (campaign + date), so no page or transcript
    falls back to the id. Display-only, never used in a file path directly
    (a transcript stem is repaired from it). Device names are not stored;
    capture threads hold device ids in memory.
    """
    recording_id = str(uuid.uuid4())
    started_at = datetime.now(timezone.utc)
    if not (name and name.strip()):
        name = default_recording_name(campaign_slug, started_at, data_dir)
    recording = Recording(
        id=recording_id,
        campaign_slug=campaign_slug,
        started_at=started_at,
        ended_at=None,
        status="recording",
        voice_channel_id=voice_channel_id,
        guild_id=guild_id,
        discord_speakers={},
        segment_manifest=[],
        combined_path=None,
        per_user_dir=get_recording_dir(recording_id, data_dir) / "per-user",
        transcript_path=None,
        rejoin_log=[],
        source=source,
        name=name,
    )
    save_recording(recording, data_dir)
    return recording


def update_recording_status(
    recording_id: str,
    status: str,
    data_dir: Optional[Path] = None,
    ended_at: Optional[datetime] = None,
) -> None:
    if status not in CAPTURE_STATUSES:
        raise ValueError(f"{status!r} is derived, not stored")
    with db.transaction(data_dir) as conn:
        row = conn.execute("SELECT ended_at FROM recordings WHERE id = ?", (recording_id,)).fetchone()
        if row is None:
            raise KeyError(f"Recording {recording_id!r} not found")
        ended = None if status in ACTIVE_CAPTURE else (_ts(ended_at) or row["ended_at"])
        conn.execute("UPDATE recordings SET capture_status = ?, ended_at = ? WHERE id = ?",
                     (status, ended, recording_id))


def append_segment(
    recording_id: str,
    segment: SegmentRecord,
    data_dir: Optional[Path] = None,
) -> None:
    """Add one segment row (a single short insert; safe from any thread)."""
    with db.transaction(data_dir, busy_timeout_ms=HOT_PATH_BUSY_MS) as conn:
        if conn.execute("SELECT 1 FROM recordings WHERE id = ?", (recording_id,)).fetchone() is None:
            raise KeyError(f"Recording {recording_id!r} not found")
        _insert_segment(conn, recording_id, segment)


def record_completed_wav_segment(
    recording_id: str,
    path: Path,
    started_at: datetime,
    *,
    finalized: bool,
    data_dir: Optional[Path] = None,
) -> datetime:
    """Record a completed "mixed" combined-track segment; return the next segment's start.

    Called by both recording managers whenever the combined writer rotates or
    finalises. Duration is wall-clock since ``started_at`` (the writer doesn't
    expose per-segment media time); good enough for the UI.

    Zero-frame or unreadable segments are skipped, matching
    ``concat_wav_segments()``, so a no-audio session shows no segments.

    Never raises: it runs on the capture hot path. If the database stays busy
    past a short timeout the row is skipped and logged; startup reconcile
    restores it from the file on disk.
    """
    now = datetime.now(timezone.utc)
    try:
        with wave.open(str(path), "rb") as wf:
            if wf.getnframes() == 0:
                return now
    except (wave.Error, EOFError, OSError):
        return now

    try:
        segment = SegmentRecord(
            index=int(Path(path).stem),
            stream="mixed",
            started_at=started_at,
            duration_s=(now - started_at).total_seconds(),
            path=Path(path),
            finalized=finalized,
        )
        append_segment(recording_id, segment, data_dir=data_dir)
    except Exception:
        log.warning("Failed to append segment record for recording %s", recording_id, exc_info=True)
    return now


def append_marker(recording_id: str, data_dir: Optional[Path] = None) -> Marker:
    """Add a marker at the current time -- the "Add marker" button on `/record`.

    `elapsed_s` is derived from `started_at` (which never changes). Marker
    times carry microseconds, so two clicks in one second are two markers.
    Not on the capture hot path (it's a web request), so it waits the normal
    busy timeout: unlike a segment row, a dropped marker can't be restored.
    """
    now = datetime.now(timezone.utc)
    with db.transaction(data_dir) as conn:
        row = conn.execute("SELECT started_at FROM recordings WHERE id = ?", (recording_id,)).fetchone()
        if row is None:
            raise KeyError(f"Recording {recording_id!r} not found")
        conn.execute("INSERT OR IGNORE INTO recording_markers (recording_id, marked_at) VALUES (?, ?)",
                     (recording_id, _ts(now)))
    return Marker(timestamp=now, elapsed_s=(now - _dt(row["started_at"])).total_seconds())


def bind_recording_speaker(recording_id: str, discord_user_id: str, profile_key: str = "",
                           data_dir: Optional[Path] = None) -> None:
    """Record that a Discord user was heard, bound to ``profile_key`` if given.

    A binding is never undone: an empty ``profile_key`` leaves an existing
    one in place. Unknown profile keys count as unbound. Runs on the capture
    hot path (short busy timeout).
    """
    uid = str(discord_user_id)
    if not uid.isdigit():
        log.warning("Ignoring non-numeric Discord user id on recording %s", recording_id)
        return
    with db.transaction(data_dir, busy_timeout_ms=HOT_PATH_BUSY_MS) as conn:
        conn.execute(
            "INSERT INTO recording_speakers (recording_id, discord_user_id, profile_id) "
            "VALUES (?, ?, ?) ON CONFLICT (recording_id, discord_user_id) DO UPDATE SET "
            "profile_id = coalesce(excluded.profile_id, recording_speakers.profile_id)",
            (recording_id, uid, _profile_id(conn, profile_key)),
        )


def append_rejoin(recording_id: str, attempt: RejoinAttempt, data_dir: Optional[Path] = None) -> None:
    """Log one Discord auto-rejoin attempt."""
    with db.transaction(data_dir, busy_timeout_ms=HOT_PATH_BUSY_MS) as conn:
        _insert_rejoin(conn, recording_id, attempt)


def register_capture_files(recording_id: str, data_dir: Optional[Path] = None) -> None:
    """Register the files a finished capture left: its combined track
    (``.flac``, or a legacy ``.wav``), each ``per-user/<track>/`` directory,
    and the live draft. Best-effort, and a file that doesn't exist is skipped.
    """
    try:
        with db.transaction(data_dir) as conn:
            owner = file_registry.Owner.for_recording(recording_id, conn=conn)
            if owner is None:
                return
            rec_dir = get_recording_dir(recording_id, data_dir)
            combined = existing_combined_path(recording_id, data_dir)
            for kind, path in (("combined", combined),
                               ("live_draft", rec_dir / "live_transcript.md")):
                if path is not None and path.is_file():
                    file_registry.add_if_owned(path, kind=kind, owner=owner, conn=conn,
                                               data_dir=data_dir)
            tracks = rec_dir / "per-user"
            for track in sorted(tracks.iterdir()) if tracks.is_dir() else []:
                if track.is_dir():
                    file_registry.add_if_owned(track, kind="per_user", owner=owner,
                                               label=track.name, conn=conn, data_dir=data_dir)
    except (sqlite3.Error, OSError):
        log.warning("Could not register the files of recording %s", recording_id, exc_info=True)


def recover_recording(recording_id: str, data_dir: Optional[Path] = None) -> Recording:
    """Rebuild the combined track for a session that crashed, from its segments.

    Segments are self-contained WAVs (the writer patches each header when it
    closes), so recovery is a plain join; only the last partial minute can be
    missing. The join is written as ``combined.wav``, encoded to
    ``combined.flac`` and verified, and only then is the WAV deleted; if the
    encode fails the WAV is kept. The recording becomes ``completed`` with
    ``recovered_at`` set and can then be transcribed like any other. Slow for
    long sessions: call it off the request thread.

    A failed session that already has its combined track (a Discord session
    ended by a kick or a deleted channel writes one) needs no join: it just
    becomes ``completed``.

    Raises KeyError (unknown id) or ValueError (active, not failed, or no
    readable segments).
    """
    from .web.audio_writer import concat_wav_segments

    rec = load_recording(recording_id, data_dir)
    if rec is None:
        raise KeyError(f"Recording {recording_id!r} not found")
    if rec.status in ACTIVE_CAPTURE:
        raise ValueError("the session is still recording")
    if not rec.recoverable:
        raise ValueError("nothing to recover")
    if existing_combined_path(recording_id, data_dir) is None:
        combined = combined_wav_path_for(recording_id, data_dir)
        merged = concat_wav_segments(combined.parent / "combined", combined)
        if merged is None:
            raise ValueError("no readable audio segments")
        # Verify the FLAC before deleting the WAV; on failure the WAV is kept and
        # goes on to be registered as the recording's combined file.
        if encode_combined_flac(recording_id, merged, data_dir) is not None:
            merged.unlink(missing_ok=True)
    with db.transaction(data_dir) as conn:
        conn.execute(
            "UPDATE recordings SET capture_status = 'completed', recovered_at = ?, "
            "ended_at = coalesce(ended_at, ?) WHERE id = ? AND capture_status = 'failed'",
            (_ts(datetime.now(timezone.utc)), _ts(datetime.now(timezone.utc)), recording_id),
        )
    registered = existing_combined_path(recording_id, data_dir)
    if registered is not None:
        file_registry.add_if_owned(
            registered, kind="combined", owner=file_registry.Owner.for_recording(recording_id),
            data_dir=data_dir)
    log.info("Recovered recording %s", recording_id)
    try:
        trim_recording_audio(recording_id, data_dir)
    except Exception:
        log.warning("Could not trim recording %s after recovery", recording_id, exc_info=True)
    return load_recording(recording_id, data_dir)


def _wav_frames(path: Path) -> int:
    """Frame count of a readable WAV, else 0 (the test ``concat_wav_segments`` applies)."""
    try:
        with wave.open(str(path), "rb") as wf:
            return wf.getnframes()
    except (wave.Error, EOFError, OSError):
        return 0


def combined_frames(path: Optional[Path]) -> int:
    """Sample-frame count of a combined track, or 0 if unreadable.

    A WAV is read from its header; a FLAC is probed with ffprobe. A FLAC's
    decoded frame count equals the WAV's because both are 16 kHz mono s16
    (segments are written at ``audio_writer.RATE``), so frame counts compare
    directly.
    """
    if path is None:
        return 0
    if Path(path).suffix.lower() == ".flac":
        from .audio_utils import probe_frames
        try:
            return probe_frames(Path(path))
        except Exception:
            return 0
    return _wav_frames(Path(path))


def encode_combined_flac(recording_id: str, wav: Path,
                         data_dir: Optional[Path] = None) -> Optional[Path]:
    """Encode a finished ``combined.wav`` to the recording's ``combined.flac``.

    Returns the FLAC path once it verifies (16000 Hz, mono, and exactly the
    WAV's frame count), else None. A partial or unverifiable ``.flac`` is
    removed; the ``.wav`` is never deleted, so a capture is never lost to an
    ffmpeg failure. Callers delete the ``.wav`` only after this returns a path.
    """
    from .audio_utils import encode_flac, probe_format

    wav = Path(wav)
    flac = combined_path_for(recording_id, data_dir)
    expected = _wav_frames(wav)
    if expected <= 0:
        return None
    try:
        encode_flac(wav, flac)
        if probe_format(flac) != (16000, 1) or combined_frames(flac) != expected:
            raise ValueError("the encoded FLAC did not verify")
    except Exception:
        log.warning("Could not store recording %s's combined track as FLAC; keeping the WAV",
                    recording_id, exc_info=True)
        flac.unlink(missing_ok=True)
        return None
    return flac


def listen_path_for(recording_id: str, data_dir: Optional[Path] = None) -> Path:
    """Where a recording's denoised listening copy lives (it may not exist)."""
    return get_recording_dir(recording_id, data_dir) / "listen.flac"


_listen_lock = threading.Lock()
_listen_busy: set[str] = set()
# Tests turn this off so finishing a session or loading a player never starts
# a real ffmpeg thread; listening-copy tests call ensure_listen_copy() directly.
LISTEN_AUTOSTART = True


def ensure_listen_copy(recording_id: str, data_dir: Optional[Path] = None,
                       audio_filter: Optional[str] = None) -> Optional[Path]:
    """Make the recording's ``listen.flac`` if it's missing; return its path.

    The combined track run through the playback filter (``denoise_filter``),
    for the transcript player only: transcription, enrollment and re-transcribe
    keep reading the untouched combined track. The copy must match the
    combined track's frame count, so timestamps seek to the same words, and is
    registered as the recording's ``listen`` file. One encode per recording at
    a time; a concurrent call returns None at once. Never raises: on any
    failure it logs, removes a partial file, and returns None.
    """
    from .audio_utils import encode_listen_flac
    from .config import load_config

    out = listen_path_for(recording_id, data_dir)
    if out.is_file():
        return out
    with _listen_lock:
        if recording_id in _listen_busy:
            return None
        _listen_busy.add(recording_id)
    try:
        if out.is_file():
            return out
        source = existing_combined_path(recording_id, data_dir)
        if source is None:
            return None
        if audio_filter is None:
            audio_filter = str(load_config().get("denoise_filter") or "")
        expected = combined_frames(source)
        encode_listen_flac(source, out, audio_filter)
        if expected <= 0 or combined_frames(out) != expected:
            raise ValueError("the listening copy did not verify")
        with db.transaction(data_dir) as conn:
            owner = file_registry.Owner.for_recording(recording_id, conn=conn)
            if owner is None:   # the recording was deleted meanwhile
                raise ValueError("the recording is gone")
            file_registry.add_if_owned(out, kind="listen", owner=owner, conn=conn,
                                       data_dir=data_dir)
        log.info("Recording %s listening copy written to %s", recording_id, out)
        return out
    except Exception:
        log.warning("Could not make recording %s's listening copy", recording_id, exc_info=True)
        out.unlink(missing_ok=True)
        return None
    finally:
        with _listen_lock:
            _listen_busy.discard(recording_id)


def start_listen_copy(recording_id: str, data_dir: Optional[Path] = None) -> None:
    """Run :func:`ensure_listen_copy` on a daemon thread when playback denoise
    is on and the copy is missing, so a session stop or a page load never
    waits on ffmpeg."""
    from .config import load_config

    if not LISTEN_AUTOSTART or not load_config().get("denoise_playback", True):
        return
    if listen_path_for(recording_id, data_dir).is_file():
        return
    threading.Thread(target=ensure_listen_copy, args=(recording_id, data_dir),
                     name=f"listen-copy-{recording_id[:8]}", daemon=True).start()


def _tree_bytes(path: Path) -> int:
    total = 0
    for root, _dirs, names in os.walk(path):
        for name in names:
            try:
                total += os.stat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def _free_trash_name(rec_dir: Path) -> Path:
    n = 0
    while os.path.lexists(rec_dir / f"{TRASH_PREFIX}{n}"):
        n += 1
    return rec_dir / f"{TRASH_PREFIX}{n}"


def _trim_targets(rid: str, data_dir: Optional[Path]) -> list[tuple[Path, Optional[str]]]:
    """The directories :func:`trim_recording_audio` would remove, or ``[]``.

    Each is ``(directory, per_user label)``; the label is None for ``combined/``
    and ``""`` for a local session's whole ``per-user/``. Empty unless the
    combined track (``.flac`` or a legacy ``.wav``) verifies as complete (see
    :func:`trim_recording_audio`).
    """
    rec_dir = get_recording_dir(rid, data_dir)
    combined = existing_combined_path(rid, data_dir)
    total = combined_frames(combined) if combined is not None else 0
    if total <= 0:
        return []

    with db.connection(data_dir) as conn:
        rec = conn.execute("SELECT source FROM recordings WHERE id = ?", (rid,)).fetchone()
        if rec is None:
            return []
        seg_rows = conn.execute(
            "SELECT count(*) FROM recording_segments WHERE recording_id = ?", (rid,)).fetchone()[0]
        bound = [r[0] for r in conn.execute(
            "SELECT discord_user_id FROM recording_speakers "
            "WHERE recording_id = ? AND profile_id IS NOT NULL", (rid,))]
        source = rec["source"]

    seg_dir = rec_dir / "combined"
    targets: list[tuple[Path, Optional[str]]] = []
    if seg_dir.is_dir():
        readable = seg_frames = 0
        for wav in seg_dir.glob("*.wav"):
            frames = _wav_frames(wav)
            if frames > 0:
                readable += 1
                seg_frames += frames
        if seg_frames != total or readable < seg_rows:
            return []
        targets.append((seg_dir, None))
    per_user = rec_dir / "per-user"
    if source == "local":
        targets.append((per_user, ""))
    else:
        targets.extend((per_user / uid, uid) for uid in sorted(bound))
    return targets


def trimmable_bytes(recording_id: str, data_dir: Optional[Path] = None) -> int:
    """Bytes :func:`trim_recording_audio` would free right now; changes nothing."""
    rid = _validate_recording_id(recording_id)
    if rid is None:
        return 0
    rec_dir = get_recording_dir(rid, data_dir)
    base = os.path.abspath(rec_dir) + os.sep
    return sum(
        _tree_bytes(target) for target, _label in _trim_targets(rid, data_dir)
        if os.path.abspath(target).startswith(base) and target.is_dir()
        and not target.is_symlink()
    )


def trim_recording_audio(recording_id: str, data_dir: Optional[Path] = None) -> int:
    """Delete the audio the recording's combined track makes redundant; return
    the bytes freed.

    Changes nothing (returns 0) unless the combined track (``combined.flac``,
    or a legacy ``combined.wav``) is complete: it holds at least one frame and,
    while ``combined/`` still exists, its frames equal the summed frames of the
    readable, non-empty segments (what ``concat_wav_segments`` joined) and no
    fewer segment files are readable than there are segment rows. Segment
    ``duration_s`` is wall-clock time, so it is not used. Once ``combined/`` is
    gone an earlier trim has verified the file, so only the first check applies;
    that is what lets a Discord user bound later have their track deleted.

    Deletes ``combined/``, then ``per-user/`` for a local session or
    ``per-user/<uid>/`` for each bound Discord user. Each directory is renamed
    to ``.wisper-trash-<n>`` first and removed after the registry rows are
    forgotten, so a long delete never holds the database write lock and a
    crash leaves only trash for ``app._cleanup_recording_trash``. Never touches
    the combined track itself.
    """
    rid = _validate_recording_id(recording_id)
    if rid is None:
        return 0
    rec_dir = get_recording_dir(rid, data_dir)
    base = os.path.abspath(rec_dir) + os.sep
    targets = _trim_targets(rid, data_dir)

    freed = 0
    trashed: list[tuple[Path, Optional[str]]] = []
    for target, label in targets:
        if not os.path.abspath(target).startswith(base) or not target.is_dir() \
                or target.is_symlink():
            continue
        size = _tree_bytes(target)
        trash = _free_trash_name(rec_dir)
        try:
            from .atomic_files import replace_file
            if not replace_file(target, trash):
                continue
        except OSError as exc:
            log.warning("Could not trim %s: %s", target, exc)
            continue
        freed += size
        trashed.append((trash, label))

    owner = file_registry.Owner("recording", rid)
    try:
        with db.transaction(data_dir) as conn:
            for _trash, label in trashed:
                if label == "":
                    file_registry.forget_kind(owner, "per_user", conn=conn, data_dir=data_dir)
                elif label is not None:
                    file_registry.forget_kind(owner, "per_user", label, conn=conn,
                                              data_dir=data_dir)
            for row in file_registry.files_for(owner, conn, data_dir=data_dir):
                if row.kind == "per_user" and not os.path.lexists(row.path):
                    file_registry.forget_id(row.id, conn, data_dir=data_dir)
    except (sqlite3.Error, OSError):
        log.warning("Could not update the file registry after trimming recording %s", rid,
                    exc_info=True)
    for trash, _label in trashed:
        shutil.rmtree(trash, ignore_errors=True)
    if freed:
        log.info("Trimmed %d bytes of audio from recording %s", freed, rid)
    return freed


def link_transcript(recording_id: str, transcript_id: int,
                    data_dir: Optional[Path] = None) -> None:
    """Record that transcript ``transcript_id`` is this recording's transcript
    (it then reads as ``transcribed``). A transcript can belong to one recording."""
    with db.transaction(data_dir) as conn:
        row = conn.execute("SELECT id FROM transcripts WHERE id = ?", (transcript_id,)).fetchone()
        if row is None:
            raise KeyError(f"No transcript with id {transcript_id}")
        conn.execute("UPDATE recordings SET transcript_id = NULL WHERE transcript_id = ? AND id <> ?",
                     (transcript_id, recording_id))
        conn.execute("UPDATE recordings SET transcript_id = ? WHERE id = ?", (transcript_id, recording_id))


def delete_recording(recording_id: str, data_dir: Optional[Path] = None) -> None:
    """Delete the recording's rows. Does NOT delete audio files.

    The web routes that expose deletion (``web/routes/record.py``) call
    ``_purge_recording_files()`` first to remove the files themselves -- a
    route-layer concern kept separate on purpose, so callers that only want
    the entry gone still have that option.
    """
    with db.transaction(data_dir) as conn:
        conn.execute("DELETE FROM recordings WHERE id = ?", (recording_id,))


# ---------------------------------------------------------------------------
# Crash recovery
# ---------------------------------------------------------------------------

def reconcile_on_startup(data_dir: Optional[Path] = None) -> None:
    """On server start: an active capture state means the server crashed
    mid-session, so mark it 'failed' (its audio is kept); then restore any
    combined-track segment rows the hot path couldn't write."""
    now = _ts(datetime.now(timezone.utc))
    try:
        with db.transaction(data_dir) as conn:
            crashed = conn.execute(
                "UPDATE recordings SET capture_status = 'failed', ended_at = coalesce(ended_at, ?) "
                "WHERE capture_status IN ('recording', 'degraded') RETURNING id",
                (now,),
            ).fetchall()
            for (rid,) in crashed:
                log.warning("Recording %s was active at startup — marked failed (crash recovery)", rid)
            _restore_segment_rows(conn, data_dir)
    except Exception:
        log.warning("reconcile_on_startup failed", exc_info=True)


def _restore_segment_rows(conn: sqlite3.Connection, data_dir: Optional[Path]) -> None:
    rows = conn.execute("SELECT id, started_at FROM recordings").fetchall()
    for r in rows:
        combined_dir = get_recording_dir(r["id"], data_dir) / "combined"
        if not combined_dir.is_dir():
            continue
        known = {x[0] for x in conn.execute(
            "SELECT idx FROM recording_segments WHERE recording_id = ?", (r["id"],))}
        for wav in sorted(combined_dir.glob("*.wav")):
            if not wav.stem.isdigit() or int(wav.stem) in known:
                continue
            try:
                with wave.open(str(wav), "rb") as wf:
                    frames, rate = wf.getnframes(), wf.getframerate()
            except (wave.Error, EOFError, OSError):
                continue
            if frames == 0:
                continue
            duration = frames / float(rate or 16000)
            # The file was last written when the segment ended.
            started = datetime.fromtimestamp(wav.stat().st_mtime - duration, UTC)
            conn.execute(
                "INSERT OR IGNORE INTO recording_segments (recording_id, idx, started_at, "
                "duration_s, finalized) VALUES (?, ?, ?, ?, 1)",
                (r["id"], int(wav.stem), _ts(started), duration),
            )
            log.info("Restored segment %s of recording %s from disk", wav.name, r["id"])
