"""Page scripts live in static/pages/, not inline in templates."""
from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from ._page_scripts import PAGES_DIR, TEMPLATES_DIR, script_dataset

_TEMPLATES = {p.relative_to(TEMPLATES_DIR).as_posix(): p.read_text(encoding="utf-8")
              for p in TEMPLATES_DIR.rglob("*.html")}
_SCRIPTS = sorted(p.name for p in PAGES_DIR.glob("*.js"))


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from wisper_transcribe.web.app import create_app
    with TestClient(create_app()) as c:
        yield c


def test_no_inline_scripts_in_templates():
    inline = [name for name, text in _TEMPLATES.items()
              if re.search(r"<script(?![^>]*\bsrc=)", text)]
    assert inline == [], "put page scripts in static/pages/ and pass values as data-* attributes"


def test_every_page_script_is_used_and_exists():
    used = {name for text in _TEMPLATES.values()
            for name in re.findall(r'src="/static/pages/([\w.]+)\?v=', text)}
    assert used == set(_SCRIPTS)


@pytest.mark.parametrize("name", _SCRIPTS)
def test_page_script_reads_only_attributes_its_tag_sets(name):
    """A misspelt data-* attribute would reach the script as undefined."""
    script = (PAGES_DIR / name).read_text(encoding="utf-8")
    read = set(re.findall(r"document\.currentScript\.dataset\.(\w+)", script))
    if "const page = document.currentScript.dataset;" in script:
        read |= set(re.findall(r"\bpage\.(\w+)", script))
    (tag,) = [m.group(0) for text in _TEMPLATES.values()
              for m in re.finditer(rf"<script src=\"/static/pages/{re.escape(name)}.*?></script>",
                                   text, re.S)]
    sent = {re.sub(r"-(\w)", lambda m: m.group(1).upper(), a)
            for a in re.findall(r"\sdata-([a-z-]+)=", tag)}
    assert read == sent


@pytest.mark.parametrize("name", _SCRIPTS)
def test_page_script_is_served_and_parses(client, name):
    resp = client.get(f"/static/pages/{name}")
    assert resp.status_code == 200 and "javascript" in resp.headers["content-type"]
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js not installed")
    run = subprocess.run([node, "--check", str(PAGES_DIR / name)], capture_output=True,
                         text=True, timeout=30)
    assert run.returncode == 0, run.stderr


def test_config_presets_survive_the_attribute(client):
    """Quotes and markup in a preset name reach the script unchanged."""
    from wisper_transcribe.config import load_config, save_config
    preset = {"name": """Bob's "<b>" & co""", "guild_id": "1", "channel_id": "2"}
    save_config({**load_config(), "discord_presets": [preset]})
    data = script_dataset(client.get("/config").text, "config.js")
    assert json.loads(data["discordPresets"]) == [preset]
    assert data["ollamaCloudKeySaved"] == "false"
