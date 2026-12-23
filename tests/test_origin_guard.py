"""Requests that another website makes through the user's browser are refused."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from wisper_transcribe.web.origin_guard import host_allowed, same_site_write


@pytest.fixture
def client():
    from wisper_transcribe.web.app import create_app
    with TestClient(create_app(), base_url="http://localhost:8080",
                    follow_redirects=False) as c:
        yield c


@pytest.mark.parametrize("host", [
    "localhost:8080", "127.0.0.1:8080", "192.168.1.20:8080", "[::1]:8080", "nas:8080", "nas",
    "nas.local:8080", "wisper.home.arpa", "LOCALHOST", "localhost.",
])
def test_local_hosts_are_allowed(host):
    assert host_allowed(host)


@pytest.mark.parametrize("host", [
    "", "evil.example", "evil.example:8080", "127.0.0.1.evil.example", "localhost.evil.example",
    "[::1", "evil.local.example", "user@evil.example",
])
def test_outside_hosts_are_refused(host):
    assert not host_allowed(host)


def test_extra_hosts_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("WISPER_ALLOWED_HOSTS", " Wisper.example.com , other.example")
    assert host_allowed("wisper.example.com:443") and host_allowed("other.example")
    assert not host_allowed("sub.wisper.example.com")


@pytest.mark.parametrize("headers, ok", [
    ({}, True),  # curl, scripts
    ({"sec-fetch-site": "same-origin"}, True),
    ({"sec-fetch-site": "none"}, True),
    ({"sec-fetch-site": "cross-site"}, False),
    ({"sec-fetch-site": "same-site"}, False),  # another port on this computer
    ({"origin": "http://nas:8080", "host": "nas:8080"}, True),
    ({"origin": "http://nas:3000", "host": "nas:8080"}, False),
    ({"origin": "https://evil.example", "host": "nas:8080"}, False),
    ({"origin": "null", "host": "nas:8080"}, False),
    ({"origin": "http://nas", "host": "app:8080", "x-forwarded-host": "nas"}, True),
    ({"origin": "http://evil.example", "host": "app:8080", "x-forwarded-host": "nas"}, False),
    ({"origin": "http://[bad", "host": "nas:8080"}, False),
])
def test_who_may_change_things(headers, ok):
    assert same_site_write(headers) is ok


def test_another_site_cannot_change_the_config(client):
    from wisper_transcribe.config import load_config

    before = load_config().get("llm_endpoint")
    form = {"llm_endpoint": "http://evil.example"}
    resp = client.post("/config", data=form, headers={
        "Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"})
    assert resp.status_code == 403 and load_config().get("llm_endpoint") == before
    assert resp.headers["X-Frame-Options"] == "DENY"
    # The same form from wisper's own page works.
    assert client.post("/config", data=form, headers={
        "Origin": "http://localhost:8080", "Sec-Fetch-Site": "same-origin"}).status_code == 303
    assert load_config()["llm_endpoint"] == "http://evil.example"


def test_a_rebound_domain_cannot_read_pages(client):
    resp = client.get("/transcripts", headers={"Host": "evil.example:8080"})
    assert resp.status_code == 403 and "WISPER_ALLOWED_HOSTS" in resp.text
    assert "evil.example" not in resp.text


def test_links_from_other_sites_still_open(client):
    assert client.get("/transcripts", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 200
