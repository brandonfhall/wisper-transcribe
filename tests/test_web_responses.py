"""Shared route responses and lookups (web/_responses.py)."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests import _seed


@pytest.fixture
def client():
    from wisper_transcribe.web.app import create_app

    with TestClient(create_app(), follow_redirects=False) as c:
        yield c


def test_early_response_is_sent_as_it_is(client):
    from fastapi.responses import JSONResponse

    from wisper_transcribe.web._responses import EarlyResponse

    @client.app.get("/early")
    def early():
        raise EarlyResponse(JSONResponse({"error": "nope"}, status_code=418))

    response = client.get("/early")
    assert (response.status_code, response.json()) == (418, {"error": "nope"})


@pytest.mark.parametrize("method, path, status, location", [
    ("GET", "/campaigns/nope", 303, "/campaigns?error=not_found"),
    ("GET", "/campaigns/nope/journal", 303, "/campaigns?error=not_found"),
    ("GET", "/campaigns/bad*slug", 400, None),
    ("GET", "/transcripts/999", 303, "/transcripts?error=not_found"),
    ("GET", "/transcripts/999/summary", 303, "/transcripts?error=not_found"),
    ("POST", "/transcripts/999/refine", 303, "/transcripts?error=not_found"),
    ("GET", "/recordings/nope", 303, "/recordings?error=not_found"),
    ("GET", "/recordings/bad*id", 400, None),
    ("GET", "/api/recordings/nope", 404, None),
    ("GET", "/api/recordings/bad*id", 400, None),
    ("GET", "/transcribe/jobs/nope/enroll", 404, None),
    ("GET", "/transcribe/jobs/bad*id/enroll", 400, None),
])
def test_a_missing_or_invalid_object(client, method, path, status, location):
    response = client.request(method, path)
    assert (response.status_code, response.headers.get("location")) == (status, location)


def test_a_session_whose_file_is_gone_is_a_404(client):
    tid = _seed.seed_transcript("Gone")
    assert client.get(f"/transcripts/{tid}/download").status_code == 404
    assert client.get(f"/transcripts/{tid}/summary").status_code == 404
