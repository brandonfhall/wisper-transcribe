"""Tests for web/live_speakers.py — live speaker names on the system track.

No pyannote: ``LiveSpeakerLabeler`` takes an injected ``embed_fn``. Synthetic
system-track spans are constant-valued, and the fake embedder maps each value
to a fixed voice vector, so "who is speaking" is set by the span's value.
"""
from __future__ import annotations

from unittest.mock import patch

import numpy as np
import pytest

from ._seed import make_profile, seed_profile, unit
from wisper_transcribe.web import live_speakers
from wisper_transcribe.web.live_speakers import (
    MIN_EMBED_S,
    RATE,
    LiveSpeakerLabeler,
    VoicePool,
    build_labeler,
    candidate_profiles,
    voice_names,
)

DIM = 32


def _voice(seed: int) -> np.ndarray:
    return unit(np.random.default_rng(seed).standard_normal(DIM))


ALICE, BOB, CAROL = _voice(1), _voice(2), _voice(3)


def _span(value: int, seconds: float = 2.0) -> np.ndarray:
    return np.full(int(seconds * RATE), value, dtype="<i2")


def _embedder(voices: dict[int, np.ndarray]):
    """embed_fn: a span of constant ``value`` speaks with ``voices[value]``;
    anything else (build_labeler's warm-up noise) gets an unrelated voice."""
    other = _voice(99)

    def embed(samples):
        return voices.get(int(samples[0]), other) if np.all(samples == samples[0]) else other
    return embed


def _profiles(**embeddings) -> dict:
    return {key: make_profile(key, embedding=emb) for key, emb in embeddings.items()}


# ---------------------------------------------------------------------------
# VoicePool
# ---------------------------------------------------------------------------

def test_pool_joins_a_close_voice_and_opens_a_new_one_for_a_far_one():
    pool = VoicePool(0.5)
    assert pool.assign(ALICE) == 0
    assert pool.assign(unit(ALICE + 0.1 * BOB)) == 0
    assert pool.assign(BOB) == 1
    assert pool.counts == [2, 1]


def test_pool_centroid_stays_unit_length():
    pool = VoicePool(0.0)
    pool.assign(ALICE)
    pool.assign(BOB)
    assert np.linalg.norm(pool.centroids[0]) == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# voice_names
# ---------------------------------------------------------------------------

def test_voice_names_maps_matched_voices_and_leaves_others_none():
    pool = VoicePool(0.5)
    pool.assign(ALICE)
    pool.assign(CAROL)  # nobody enrolled with this voice
    names = voice_names(pool, _profiles(alice=ALICE, bob=BOB), threshold=0.5)
    assert names == {0: "Alice", 1: None}


def test_voice_names_gives_each_profile_to_one_voice_only():
    pool = VoicePool(0.99)  # two near-identical voices stay separate
    pool.assign(ALICE)
    pool.assign(unit(ALICE + 0.3 * CAROL))
    names = voice_names(pool, _profiles(alice=ALICE), threshold=0.3)
    assert sorted(names.values(), key=str) == ["Alice", None]
    assert names[0] == "Alice"  # the closer voice wins


def test_voice_names_without_profiles_is_all_none():
    pool = VoicePool(0.5)
    pool.assign(ALICE)
    assert voice_names(pool, {}) == {0: None}


# ---------------------------------------------------------------------------
# LiveSpeakerLabeler
# ---------------------------------------------------------------------------

def test_labeler_names_enrolled_voices_and_returns_none_for_strangers():
    labeler = LiveSpeakerLabeler(
        _profiles(alice=ALICE, bob=BOB),
        _embedder({1: ALICE, 2: BOB, 3: CAROL}),
    )
    assert labeler.label(_span(1)) == "Alice"
    assert labeler.label(_span(2)) == "Bob"
    assert labeler.label(_span(3)) is None
    assert labeler.label(_span(1)) == "Alice"
    assert len(labeler.pool.centroids) == 3


def test_labeler_skips_spans_too_short_to_embed():
    calls = []
    labeler = LiveSpeakerLabeler(_profiles(alice=ALICE), lambda s: calls.append(s) or ALICE)
    assert labeler.label(_span(1, seconds=MIN_EMBED_S / 2)) is None
    assert calls == []


def test_labeler_survives_an_embedding_failure():
    def boom(samples):
        raise RuntimeError("model fell over")
    labeler = LiveSpeakerLabeler(_profiles(alice=ALICE), boom)
    assert labeler.label(_span(1)) is None
    assert labeler.pool.centroids == []


def test_labeler_ignores_a_nan_embedding():
    labeler = LiveSpeakerLabeler(_profiles(alice=ALICE), lambda s: np.full(DIM, np.nan))
    assert labeler.label(_span(1)) is None
    assert labeler.pool.centroids == []


# ---------------------------------------------------------------------------
# candidate_profiles / build_labeler
# ---------------------------------------------------------------------------

def test_candidate_profiles_drops_pinned_people_and_stale_profiles():
    seed_profile("alice", embedding=ALICE)
    seed_profile("bob", embedding=BOB)
    seed_profile("old", embedding=CAROL, embedding_space="some-older-model")
    assert set(candidate_profiles(None, exclude_keys=["bob"])) == {"alice"}


def test_candidate_profiles_scopes_to_the_campaign_roster():
    from wisper_transcribe import campaign_manager as cm

    seed_profile("alice", embedding=ALICE)
    seed_profile("bob", embedding=BOB)
    campaign = cm.create_campaign("Test Table")
    cm.add_member(campaign.slug, "alice")
    assert set(candidate_profiles(campaign.slug)) == {"alice"}


def test_build_labeler_is_none_when_nobody_can_be_named():
    with patch.object(live_speakers, "make_embed_fn") as make:
        assert build_labeler(None, [], "cpu") is None
    make.assert_not_called()  # no profiles: the model is never loaded


def test_build_labeler_is_none_and_warns_when_the_model_will_not_load():
    seed_profile("alice", embedding=ALICE)
    warnings = []
    with patch.object(live_speakers, "make_embed_fn", side_effect=RuntimeError("no token")):
        assert build_labeler(None, [], "cpu", on_warning=warnings.append) is None
    assert len(warnings) == 1
    assert "no token" not in warnings[0]  # generic text, never exception detail


def test_build_labeler_is_none_when_the_warm_up_embed_fails():
    seed_profile("alice", embedding=ALICE)
    warnings = []

    def broken(samples):
        raise RuntimeError("bad input shape")
    with patch.object(live_speakers, "make_embed_fn", return_value=broken):
        assert build_labeler(None, [], "cpu", on_warning=warnings.append) is None
    assert len(warnings) == 1


def test_build_labeler_is_none_when_the_warm_up_embed_is_nan():
    seed_profile("alice", embedding=ALICE)
    with patch.object(live_speakers, "make_embed_fn",
                      return_value=lambda s: np.full(DIM, np.nan)):
        assert build_labeler(None, [], "cpu") is None


def test_labeler_warns_once_when_embedding_keeps_failing(caplog):
    def boom(samples):
        raise RuntimeError("model fell over")
    labeler = LiveSpeakerLabeler(_profiles(alice=ALICE), boom)
    with caplog.at_level("WARNING", logger=live_speakers.__name__):
        labeler.label(_span(1))
        labeler.label(_span(1))
    assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 1


def test_build_labeler_returns_a_labeler_over_the_candidates():
    seed_profile("alice", embedding=ALICE)
    with patch.object(live_speakers, "make_embed_fn", return_value=_embedder({1: ALICE})):
        labeler = build_labeler(None, [], "cpu")
    assert labeler is not None
    assert labeler.label(_span(1)) == "Alice"
