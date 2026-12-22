"""Campaign vocabulary: storage, merging into hotwords, and every consumer."""
from unittest.mock import patch

import pytest

from wisper_transcribe import vocabulary
from wisper_transcribe.campaign_manager import (
    CampaignError,
    add_member,
    load_campaigns,
    set_campaign_vocabulary,
    set_member_character,
)

from . import _seed


def _campaign_with_member(character: str = "") -> None:
    _seed.seed_campaign("Iron Gods", slug="iron-gods")
    _seed.seed_profile("alice", "Alice")
    add_member("iron-gods", "alice", character=character)


# -- parsing -------------------------------------------------------------------

def test_parse_terms_splits_lines_and_commas_and_drops_comments():
    text = "Ryll\nGolarion, Korvosa\n\n# places\n  Sandpoint  \nryll"
    assert vocabulary.parse_terms(text) == ["Ryll", "Golarion", "Korvosa", "Sandpoint"]


def test_parse_terms_empty():
    assert vocabulary.parse_terms("") == []
    assert vocabulary.parse_terms(None) == []


def test_dedupe_keeps_first_spelling():
    assert vocabulary.dedupe(["Ryll", "RYLL", " ryll ", "", "Kyra"]) == ["Ryll", "Kyra"]


# -- storage -------------------------------------------------------------------

def test_set_campaign_vocabulary_normalises_and_loads():
    _seed.seed_campaign("Iron Gods", slug="iron-gods")
    terms = set_campaign_vocabulary("iron-gods", "Ryll, Golarion\n\nRyll")
    assert terms == ["Ryll", "Golarion"]
    assert load_campaigns()["iron-gods"].vocabulary == "Ryll\nGolarion"


def test_set_campaign_vocabulary_unknown_campaign():
    with pytest.raises(KeyError):
        set_campaign_vocabulary("nope", "Ryll")


def test_set_campaign_vocabulary_too_long():
    _seed.seed_campaign("Iron Gods", slug="iron-gods")
    with pytest.raises(CampaignError):
        set_campaign_vocabulary("iron-gods", "x" * (vocabulary.MAX_VOCABULARY_CHARS + 1))


def test_set_member_character_keeps_role_and_discord_binding():
    from wisper_transcribe.campaign_manager import bind_discord_id

    _seed.seed_campaign("Iron Gods", slug="iron-gods")
    _seed.seed_profile("alice", "Alice")
    add_member("iron-gods", "alice", role="Player")
    bind_discord_id("iron-gods", "alice", "1234")

    set_member_character("iron-gods", "alice", "  Ryll ")
    m = load_campaigns()["iron-gods"].members["alice"]
    assert (m.character, m.role, m.discord_user_id) == ("Ryll", "Player", "1234")


def test_set_member_character_for_a_non_member_raises():
    _seed.seed_campaign("Iron Gods", slug="iron-gods")
    _seed.seed_profile("alice", "Alice")
    with pytest.raises(KeyError):
        set_member_character("iron-gods", "alice", "Ryll")


# -- merging -------------------------------------------------------------------

def test_campaign_terms_are_vocabulary_then_characters():
    _campaign_with_member(character="Ryll")
    set_campaign_vocabulary("iron-gods", "Golarion\nryll")
    assert vocabulary.campaign_terms("iron-gods") == ["Golarion", "ryll"]


def test_campaign_terms_without_a_campaign():
    assert vocabulary.campaign_terms(None) == []
    assert vocabulary.campaign_terms("nope") == []


def test_hotwords_for_orders_job_campaign_then_global():
    _campaign_with_member(character="Ryll")
    set_campaign_vocabulary("iron-gods", "Golarion")
    cfg = {"hotwords": ["Kyra", "golarion"]}
    assert vocabulary.hotwords_for("iron-gods", extra=["Zeldris"], config=cfg) == [
        "Zeldris", "Golarion", "Ryll", "Kyra",
    ]


def test_hotwords_for_accepts_a_string_global_list():
    assert vocabulary.hotwords_for(None, config={"hotwords": "Kyra, Golarion"}) == ["Kyra", "Golarion"]


def test_hotwords_for_global_only():
    assert vocabulary.hotwords_for(None, config={"hotwords": []}) == []


def test_character_names_from_profiles_skips_voice_of():
    p = _seed.make_profile("bob", "Bob")
    p.notes = "Ryll; Kyra, voice_of: narrator"
    assert vocabulary.character_names_from_profiles({"bob": p}) == ["Ryll", "Kyra"]


def test_refine_terms_uses_the_transcripts_campaign(tmp_path, monkeypatch):
    monkeypatch.setenv("WISPER_OUTPUT_DIR", str(tmp_path))
    _campaign_with_member(character="Ryll")
    _seed.seed_transcript("session-01", campaign="iron-gods", write_md=True)
    from wisper_transcribe.transcript_locations import locate

    md = locate(_seed.transcript_id("session-01")).md
    hotwords, characters = vocabulary.refine_terms(md, {}, config={"hotwords": ["Kyra"]})
    assert hotwords == ["Ryll", "Kyra"]
    assert characters == []


def test_refine_terms_for_an_unregistered_file(tmp_path):
    hotwords, _ = vocabulary.refine_terms(tmp_path / "loose.md", {}, config={"hotwords": ["Kyra"]})
    assert hotwords == ["Kyra"]


# -- consumers -----------------------------------------------------------------

@patch("wisper_transcribe.pipeline.check_ffmpeg")
@patch("wisper_transcribe.pipeline.validate_audio")
@patch("wisper_transcribe.pipeline.convert_to_wav")
@patch("wisper_transcribe.pipeline.get_duration", return_value=60.0)
@patch("wisper_transcribe.pipeline.transcribe")
def test_process_file_adds_the_job_terms_to_the_global_list(
    mock_transcribe, _dur, mock_convert, _val, _ff, tmp_path
):
    """A vocabulary file adds to the configured hotwords instead of replacing them."""
    from wisper_transcribe.models import TranscriptionSegment
    from wisper_transcribe.pipeline import process_file

    mock_transcribe.return_value = [TranscriptionSegment(start=0.0, end=1.0, text="hi")]
    audio = tmp_path / "s.mp3"
    audio.write_bytes(b"x")
    mock_convert.return_value = audio
    cfg = {"hotwords": ["Kyra"], "parallel_stages": False, "use_mlx": "false",
           "forced_alignment": "false", "ml_worker": False}
    with patch("wisper_transcribe.pipeline.load_config", return_value=cfg):
        process_file(audio, output_dir=tmp_path, device="cpu", model_size="tiny",
                     no_diarize=True, hotwords=["Ryll"])
    assert mock_transcribe.call_args.kwargs["hotwords"] == ["Ryll", "Kyra"]


@patch("wisper_transcribe.pipeline.check_ffmpeg")
@patch("wisper_transcribe.pipeline.validate_audio")
@patch("wisper_transcribe.pipeline.convert_to_wav")
@patch("wisper_transcribe.pipeline.get_duration", return_value=60.0)
@patch("wisper_transcribe.pipeline.transcribe")
def test_process_file_uses_the_campaign_vocabulary(
    mock_transcribe, _dur, mock_convert, _val, _ff, tmp_path
):
    from wisper_transcribe.models import TranscriptionSegment
    from wisper_transcribe.pipeline import process_file

    _campaign_with_member(character="Ryll")
    set_campaign_vocabulary("iron-gods", "Golarion")
    mock_transcribe.return_value = [TranscriptionSegment(start=0.0, end=1.0, text="hi")]
    audio = tmp_path / "s.mp3"
    audio.write_bytes(b"x")
    mock_convert.return_value = audio
    process_file(audio, output_dir=tmp_path, device="cpu", model_size="tiny",
                 no_diarize=True, campaign="iron-gods")
    assert mock_transcribe.call_args.kwargs["hotwords"] == ["Golarion", "Ryll"]


# -- web routes ----------------------------------------------------------------

@pytest.fixture()
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from wisper_transcribe.web.app import create_app

    monkeypatch.setenv("WISPER_OUTPUT_DIR", str(tmp_path))
    with TestClient(create_app()) as c:
        yield c


def test_campaign_page_saves_and_shows_vocabulary(client):
    _campaign_with_member()
    resp = client.post("/campaigns/iron-gods/vocabulary", data={"vocabulary": "Ryll, Golarion"},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/campaigns/iron-gods?vocabulary=saved"
    html = client.get(resp.headers["location"]).text
    assert "Ryll\nGolarion</textarea>" in html
    assert 'data-testid="vocabulary-saved"' in html


def test_campaign_vocabulary_too_long_says_so(client):
    _campaign_with_member()
    resp = client.post("/campaigns/iron-gods/vocabulary",
                       data={"vocabulary": "x" * (vocabulary.MAX_VOCABULARY_CHARS + 1)},
                       follow_redirects=False)
    assert resp.headers["location"] == "/campaigns/iron-gods?error=too_long"


def test_campaign_vocabulary_invalid_slug(client):
    resp = client.post("/campaigns/..%2F/vocabulary", data={"vocabulary": "x"}, follow_redirects=False)
    assert resp.status_code in (400, 404)


def test_campaign_vocabulary_unknown_campaign(client):
    resp = client.post("/campaigns/nope/vocabulary", data={"vocabulary": "x"}, follow_redirects=False)
    assert resp.status_code == 303 and "error=not_found" in resp.headers["location"]


def test_member_character_route_sets_and_shows_it(client):
    _campaign_with_member()
    resp = client.post("/campaigns/iron-gods/members/alice/character", data={"character": "Ryll"},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert load_campaigns()["iron-gods"].members["alice"].character == "Ryll"
    assert 'name="character" value="Ryll"' in client.get("/campaigns/iron-gods").text


def test_member_character_route_for_a_non_member(client):
    _seed.seed_campaign("Iron Gods", slug="iron-gods")
    _seed.seed_profile("bob", "Bob")
    resp = client.post("/campaigns/iron-gods/members/bob/character", data={"character": "Ryll"},
                       follow_redirects=False)
    assert "error=not_found" in resp.headers["location"]


def test_member_character_route_rejects_a_long_name(client):
    _campaign_with_member()
    resp = client.post("/campaigns/iron-gods/members/alice/character", data={"character": "x" * 201},
                       follow_redirects=False)
    assert "error=too_long" in resp.headers["location"]


def test_add_member_form_sets_the_character(client):
    _seed.seed_campaign("Iron Gods", slug="iron-gods")
    _seed.seed_profile("alice", "Alice")
    assert 'placeholder="Character (optional)"' in client.get("/campaigns/iron-gods").text
    client.post("/campaigns/iron-gods/members", data={"profile_key": "alice", "character": "Ryll"},
                follow_redirects=False)
    assert load_campaigns()["iron-gods"].members["alice"].character == "Ryll"


def test_config_page_saves_and_shows_global_hotwords(client):
    from wisper_transcribe.config import load_config

    resp = client.post("/config", data={"hotwords": "Kyra, Golarion\nkyra"}, follow_redirects=False)
    assert resp.status_code == 303
    assert load_config()["hotwords"] == ["Kyra", "Golarion"]
    assert 'name="hotwords" value="Kyra, Golarion"' in client.get("/config").text


def test_live_preview_gets_the_campaign_vocabulary(client, tmp_path):
    """A local live session's job gets the merged list for its campaign."""
    from wisper_transcribe.recording_manager import create_recording
    from wisper_transcribe.web.routes.record import _start_live_transcription

    _campaign_with_member(character="Ryll")
    set_campaign_vocabulary("iron-gods", "Golarion")
    rec = create_recording("", "", campaign_slug="iron-gods", data_dir=tmp_path, source="local")

    class _LCM:
        def set_live_sink(self, *a, **k):
            pass

    class _Req:
        app = client.app

    with patch("wisper_transcribe.web.routes.record.load_config",
               return_value={"hotwords": ["Kyra"]}):
        _start_live_transcription(_Req(), _LCM(), rec, tmp_path, "")
    queue = client.app.state.job_queue
    job = queue.find_live_job_for_recording(rec.id)
    try:
        assert job.kwargs["hotwords"] == ["Golarion", "Ryll", "Kyra"]
    finally:
        queue.stop_live(job.id)
