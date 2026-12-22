"""Diarization data: speakers in the database, segments in ``<stem>_diar.json``."""
from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Optional

from . import db, file_registry
from .atomic_files import atomic_write_text
from .config import get_output_root
from .transcript_locations import SIDECAR_SUFFIX, locate_path
from .transcript_store import (
    _make_files_dir,
    _row_for_path,
    _same_file,
    audio_path,
    companion_home,
    set_audio,
)

log = logging.getLogger(__name__)

_SPEAKER_FIELDS = ("speaker_map", "speaker_map_source", "speaker_embeddings",
                   "embedding_space", "input_path", "campaign")


def derived_source(name: str) -> str:
    """Provenance for a label with none recorded (sidecars before
    ``speaker_map_source``): pipeline-shaped names were automatic, anything
    else may have been typed by the user."""
    from .web.enroll_shared import AUTO_NAME_RE
    return "auto" if AUTO_NAME_RE.match(str(name)) else "manual"


def read_sidecar(md_path: Path, data_dir: Optional[Path] = None) -> Optional[dict]:
    """The transcript's diarization data as one dict (the sidecar shape), or None.

    ``diarization_segments`` comes from ``<stem>_diar.json`` (its only
    content); ``speaker_map``, ``speaker_map_source``, ``speaker_embeddings`` +
    ``embedding_space``, ``input_path`` (:func:`audio_path`), and ``campaign``
    come from the database. A sidecar still carrying
    the old fields (e.g. synced from an older install) is used as a fallback
    only when the database has nothing for the transcript.
    """
    import numpy as np

    md_path = Path(md_path)
    loc = locate_path(md_path, data_dir=data_dir)
    path = (loc.companion(SIDECAR_SUFFIX) if loc is not None
            else md_path.with_name(md_path.stem + SIDECAR_SUFFIX))
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    diar: dict = {"diarization_segments": raw.get("diarization_segments") or [], "input_path": ""}
    for key in _SPEAKER_FIELDS:
        if key in raw:
            diar[key] = raw[key]

    with db.connection(data_dir) as conn:
        loc = locate_path(md_path, conn=conn, data_dir=data_dir)
        if loc is None:
            return diar
        speakers = conn.execute(
            "SELECT label, display_name, source, embedding, embedding_space "
            "FROM transcript_speakers WHERE transcript_id = ? ORDER BY label",
            (loc.id,),
        ).fetchall()
        audio = audio_path(md_path, conn=conn, data_dir=data_dir)
        owner = file_registry.Owner("transcript", loc.id)
        has_audio_row = file_registry.file_for(
            owner, "audio", conn=conn, data_dir=data_dir) is not None
        slug = conn.execute("SELECT slug FROM campaigns WHERE id = ?",
                            (loc.campaign_id,)).fetchone() if loc.campaign_id is not None else None
    diar["campaign"] = slug[0] if slug is not None else None
    if audio is not None:
        diar["input_path"] = str(audio)
    if not speakers and not has_audio_row:
        return diar  # nothing stored yet: keep any legacy file fields
    diar["speaker_map"] = {s["label"]: s["display_name"] for s in speakers}
    diar["speaker_map_source"] = {s["label"]: s["source"] for s in speakers}
    embedded = [s for s in speakers if s["embedding"] is not None]
    diar.pop("speaker_embeddings", None)
    diar.pop("embedding_space", None)
    if embedded:
        diar["embedding_space"] = embedded[0]["embedding_space"]
        diar["speaker_embeddings"] = {
            s["label"]: np.frombuffer(s["embedding"], dtype=np.float32).tolist()
            for s in embedded if s["embedding_space"] == diar["embedding_space"]
        }
    diar["input_path"] = str(audio) if audio is not None else ""
    return diar


def write_sidecar(md_path: Path, diar: dict, data_dir: Optional[Path] = None) -> None:
    """Store a transcript's diarization data (the sidecar-shaped dict).

    Speakers (name, provenance, embedding) go to the database in one
    transaction; the segments go to ``<stem>_diar.json`` after it (companion
    files follow the row), and the sidecar is registered. The ``campaign``
    key is ignored: the campaign is the transcript's own
    ``campaign_id``. ``input_path`` becomes the transcript's ``audio`` file when it lies
    inside the ``.md``'s folder (:func:`set_audio`), and stays it when it already
    is; any other value clears it, and an audio copy replaced by a different one (re-transcribe) is
    deleted. Does nothing when the ``.md`` isn't in a transcript folder.
    """
    import numpy as np

    md_path = Path(md_path)
    output = get_output_root()
    speaker_map = {str(k): str(v) for k, v in (diar.get("speaker_map") or {}).items()}
    sources = dict(diar.get("speaker_map_source") or {})
    space = diar.get("embedding_space")
    embeddings = {}
    if space and isinstance(diar.get("speaker_embeddings"), dict):
        for label, vec in diar["speaker_embeddings"].items():
            arr = np.asarray(vec, dtype=np.float32).reshape(-1)
            if arr.size:
                embeddings[str(label)] = arr
    audio: Optional[Path] = None
    keep_audio = False
    if diar.get("input_path"):
        # The audio copy must sit in the transcript's companion folder (the
        # .md's own, or its data-dir folder under a campaign root).
        loc_for_audio = locate_path(md_path, data_dir=data_dir, output_dir=output)
        guard = loc_for_audio.companion_dir if loc_for_audio is not None else md_path.parent
        try:
            db.to_rel(Path(diar["input_path"]), guard)
            audio = Path(diar["input_path"])
        except ValueError:
            audio = None  # outside the .md's folder: not ours to track
            registered = (loc_for_audio.companions.get(("audio", ""))
                          if loc_for_audio is not None else None)
            # Unless it already is this transcript's audio, left behind by a
            # partial move: it stays, and stays registered.
            keep_audio = registered is not None and _same_file(registered, Path(diar["input_path"]))

    with db.transaction(data_dir) as conn:
        tid = _row_for_path(conn, md_path, data_dir=data_dir, output_dir=output)
        if tid is None:
            log.warning("Not storing speaker data for %s: it is not in a transcript folder",
                        md_path.name)
            return
        conn.execute("DELETE FROM transcript_speakers WHERE transcript_id = ?", (tid,))
        for label in sorted(set(speaker_map) | set(embeddings)):
            name = speaker_map.get(label, label)
            source = sources.get(label)
            if source not in ("auto", "manual"):
                source = derived_source(name)
            emb = embeddings.get(label)
            conn.execute(
                "INSERT INTO transcript_speakers (transcript_id, label, display_name, source, "
                "embedding, embedding_space) VALUES (?, ?, ?, ?, ?, ?)",
                (tid, label, name, source,
                 None if emb is None else emb.tobytes(), None if emb is None else space),
            )

    r = file_registry.roots(data_dir=data_dir, output_dir=output)
    sidecar = companion_home(tid, md_path.stem + SIDECAR_SUFFIX, md_path.parent, r)
    _make_files_dir(sidecar, r)
    atomic_write_text(
        sidecar,
        json.dumps({"diarization_segments": diar.get("diarization_segments") or []}, indent=2),
    )
    file_registry.add_if_owned(sidecar, kind="sidecar", owner=file_registry.Owner("transcript", tid),
                               data_dir=data_dir, output_dir=output)
    if keep_audio:
        return
    try:
        set_audio(md_path, audio, data_dir=data_dir, output_dir=output)
    except (ValueError, sqlite3.Error, file_registry.OwnershipConflict, OSError) as exc:
        # An input that can't be registered (a recording's audio, a name the
        # schema rejects) is left untracked rather than failing the write.
        log.warning("Audio for %s not recorded: %s", md_path.name, exc)


def set_speaker_names(md_path: Path, names: dict[str, str], sources: dict[str, str],
                      data_dir: Optional[Path] = None) -> None:
    """Record each label's current display name and provenance (wizard renames).

    Only the given labels' names and sources change; embeddings, the audio
    path, and the segments file are left alone. A label with no row yet gets
    one without an embedding. A missing or invalid source is derived from the
    name (see :func:`derived_source`). Does nothing when the ``.md`` isn't in
    a transcript folder.
    """
    md_path = Path(md_path)
    with db.transaction(data_dir) as conn:
        tid = _row_for_path(conn, md_path)
        if tid is None:
            log.warning("Not recording speaker names for %s: it is not in a transcript folder",
                        md_path.name)
            return
        for label, name in names.items():
            source = sources.get(label)
            if source not in ("auto", "manual"):
                source = derived_source(name)
            conn.execute(
                "INSERT INTO transcript_speakers (transcript_id, label, display_name, source) "
                "VALUES (?, ?, ?, ?) ON CONFLICT (transcript_id, label) DO UPDATE SET "
                "display_name = excluded.display_name, source = excluded.source",
                (tid, str(label), str(name), source),
            )


def set_speaker_embeddings(md_path: Path, embeddings: dict, space: str,
                           data_dir: Optional[Path] = None) -> None:
    """Store per-label voice embeddings (the campaign relabel backfill).

    Names are kept; a label with no row yet is named after itself. Does
    nothing when the ``.md`` isn't in a transcript folder.
    """
    import numpy as np

    md_path = Path(md_path)
    with db.transaction(data_dir) as conn:
        tid = _row_for_path(conn, md_path)
        if tid is None:
            log.warning("Not storing embeddings for %s: it is not in a transcript folder",
                        md_path.name)
            return
        for label, vec in embeddings.items():
            blob = np.asarray(vec, dtype=np.float32).reshape(-1).tobytes()
            conn.execute(
                "INSERT INTO transcript_speakers (transcript_id, label, display_name, source, "
                "embedding, embedding_space) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (transcript_id, label) DO UPDATE SET "
                "embedding = excluded.embedding, embedding_space = excluded.embedding_space",
                (tid, str(label), str(label), derived_source(str(label)), blob, space),
            )
