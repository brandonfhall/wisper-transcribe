"""Best-effort speaker names for the live preview of a local recording.

Several people can share one input: the OS loopback track arrives already
mixed, and a table can sit around one mic. This module names the lines of any
input that isn't pinned to one person: each line's span of that track gets a
WeSpeaker embedding, joins a per-session
``VoicePool``, and the pool's voices are matched to the enrolled profiles with
``speaker_manager.assign_labels``. A voice that matches no profile stays
"Other".

The post-session Transcribe pass (full pyannote diarization) stays the
authoritative transcript; these labels are a preview.

Measured with ``scripts/live_diarization_eval.py``, which imports ``VoicePool``
from here so the harness replays exactly what ships. Re-run it before changing
either threshold or the embedding model.
"""
from __future__ import annotations

import logging
from typing import Optional
from collections.abc import Callable, Collection

import numpy as np

from wisper_transcribe.models import SpeakerProfile
from wisper_transcribe.speaker_manager import _cosine_similarity, assign_labels

log = logging.getLogger(__name__)

RATE = 16000

# Cosine at which an utterance joins an existing pool voice. Lower than the
# offline DEFAULT_SIMILARITY_THRESHOLD because a live utterance is a single
# short excerpt: in the harness, 0.35 labelled more speech correctly than 0.55
# (more pool voices, but each one purer).
POOL_THRESHOLD = 0.35
# Cosine a pool voice needs against a profile to show that profile's name.
# The harness measured name accuracy with the same value as POOL_THRESHOLD.
MATCH_THRESHOLD = 0.35

# Embeddings of excerpts shorter than this are noise (or NaN); such lines
# keep the generic label.
MIN_EMBED_S = 0.5


class VoicePool:
    """Per-session voices grown online from unit embeddings.

    An utterance whose cosine against the closest running-mean centroid is at
    least ``threshold`` joins that voice (its centroid is updated); otherwise it
    opens a new voice.
    """

    def __init__(self, threshold: float) -> None:
        self.threshold = threshold
        self.centroids: list[np.ndarray] = []
        self.counts: list[int] = []

    def assign(self, embedding: np.ndarray) -> int:
        best_id, best_sim = -1, -1.0
        for i, centroid in enumerate(self.centroids):
            sim = _cosine_similarity(embedding, centroid)
            if sim > best_sim:
                best_id, best_sim = i, sim
        if best_id >= 0 and best_sim >= self.threshold:
            total = self.centroids[best_id] * self.counts[best_id] + embedding
            norm = np.linalg.norm(total)
            self.centroids[best_id] = total / norm if norm > 0 else total
            self.counts[best_id] += 1
            return best_id
        self.centroids.append(np.asarray(embedding, dtype=np.float32))
        self.counts.append(1)
        return len(self.centroids) - 1


def voice_names(
    pool: VoicePool,
    profiles: dict[str, SpeakerProfile],
    threshold: float = MATCH_THRESHOLD,
) -> dict[int, Optional[str]]:
    """Map each pool voice to a profile display name, or None if unmatched.

    Uses ``assign_labels``' exclusive pass, so each profile names at most one
    voice (the closest); its "Unknown Speaker N" results become None.
    """
    labels = [f"VOICE_{i:04d}" for i in range(len(pool.centroids))]
    queries = {label: pool.centroids[i] for i, label in enumerate(labels)}
    assigned = assign_labels(labels, queries, profiles, threshold=threshold)
    matched = {p.display_name for p in profiles.values()}
    return {
        i: (assigned.get(label) if assigned.get(label) in matched else None)
        for i, label in enumerate(labels)
    }


class LiveSpeakerLabeler:
    """Names utterances for one live session.

    One pool serves both inputs, so a profile names at most one voice across
    them.

    ``embed_fn`` takes int16 mono 16 kHz samples and returns a unit embedding,
    or raises; it is injected so tests run without pyannote. Not thread-safe:
    only the live loop's thread calls ``label()``.
    """

    def __init__(
        self,
        profiles: dict[str, SpeakerProfile],
        embed_fn: Callable[[np.ndarray], np.ndarray],
        pool_threshold: float = POOL_THRESHOLD,
        match_threshold: float = MATCH_THRESHOLD,
    ) -> None:
        self.profiles = profiles
        self.embed_fn = embed_fn
        self.pool = VoicePool(pool_threshold)
        self.match_threshold = match_threshold
        self._warned = False

    def label(self, span: np.ndarray) -> Optional[str]:
        """Return the profile name for this utterance's voice, or None.

        None means "keep the generic label": the span was too short, the
        embedding failed, or the voice matches no profile yet. Never raises.
        """
        if len(span) < int(MIN_EMBED_S * RATE):
            return None
        try:
            embedding = np.asarray(self.embed_fn(span), dtype=np.float32).reshape(-1)
        except Exception:
            # Once per session at WARNING: a call path that fails every line
            # would otherwise just show "Other" everywhere with no signal.
            if not self._warned:
                self._warned = True
                log.warning("Live speaker embedding failed; line keeps its generic label",
                            exc_info=True)
            return None
        if embedding.size == 0 or not np.isfinite(embedding).all():
            return None
        voice = self.pool.assign(embedding)
        # Re-matched every line: a voice's centroid moves as it grows, and a
        # better-matching voice can take a profile from another.
        return voice_names(self.pool, self.profiles, self.match_threshold).get(voice)


def candidate_profiles(
    campaign_slug: Optional[str] = None,
    exclude_keys: Collection[str] = (),
) -> dict[str, SpeakerProfile]:
    """Profiles the live labeler may name: current-model embeddings only,
    scoped to the campaign's roster when the recording has a campaign (the
    same filter the Transcribe pass uses), minus the people pinned to an input.
    """
    from wisper_transcribe.speaker_manager import load_profile_embedding, load_profiles, stale_profile_keys

    profiles = load_profiles()
    if campaign_slug:
        from wisper_transcribe.campaign_manager import get_campaign_profile_keys

        roster = get_campaign_profile_keys(campaign_slug)
        profiles = {k: p for k, p in profiles.items() if k in roster}
    stale = set(stale_profile_keys(profiles))
    return {
        k: p for k, p in profiles.items()
        if k not in exclude_keys and k not in stale and load_profile_embedding(p) is not None
    }


def make_embed_fn(device: str) -> Callable[[np.ndarray], np.ndarray]:
    """Load the WeSpeaker model on ``device`` and return an in-memory embedder.

    Called on the live job's thread, which never delegates to ``ml_worker``,
    so the model lives in the server process beside the live Whisper model.
    Raises if the model can't load (no HF token, no network on first run).
    """
    import torch

    from wisper_transcribe.speaker_manager import _load_embedding_model, _unit

    inference = _load_embedding_model(device)

    def embed(samples_i16: np.ndarray) -> np.ndarray:
        waveform = torch.from_numpy(samples_i16.astype(np.float32) / 32768.0).unsqueeze(0)
        emb = np.asarray(
            inference({"waveform": waveform, "sample_rate": RATE}), dtype=np.float32,
        ).reshape(-1)
        return _unit(emb)

    return embed


def _warmup_noise(seconds: float = 1.0) -> np.ndarray:
    rng = np.random.default_rng(0)
    return (rng.standard_normal(int(seconds * RATE)) * 3000).astype("<i2")


def build_labeler(
    campaign_slug: Optional[str],
    exclude_keys: Collection[str],
    device: str,
    on_warning: Optional[Callable[[str], None]] = None,
) -> Optional[LiveSpeakerLabeler]:
    """Return a labeler for this session, or None to keep "Other".

    None when no profile can be named (nobody enrolled, or the campaign's
    roster is empty) or the embedding model won't load; the session carries on
    without names either way.
    """
    try:
        profiles = candidate_profiles(campaign_slug, exclude_keys)
    except Exception:
        log.warning("Could not load profiles for live speaker names", exc_info=True)
        return None
    if not profiles:
        return None
    try:
        embed_fn = make_embed_fn(device)
        # Warm-up on synthetic noise (zeros can embed as NaN): a call path
        # that can't embed turns names off here, once, and the first-call
        # latency lands at job start instead of on the first line.
        warm = embed_fn(_warmup_noise())
        if not np.isfinite(np.asarray(warm, dtype=np.float32)).all():
            raise ValueError("warm-up embedding is not finite")
    except Exception:
        log.warning("Live speaker names disabled: embedding model unavailable", exc_info=True)
        if on_warning is not None:
            on_warning("Live speaker names are off: the speaker model didn't load (see server log)")
        return None
    return LiveSpeakerLabeler(profiles, embed_fn)
