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


_LIST_HARNESS = """
const fs = require('fs'), vm = require('vm');
const cfg = JSON.parse(process.argv[2]);
const rows = cfg.rows.map(r => ({dataset: r, style: {}}));
const groups = [...new Set(cfg.rows.map(r => r.campaign))].map(c => ({dataset: {campaign: c}, style: {}}));
const boxes = rows.map((row, i) => ({value: String(i), checked: false, closest: sel =>
  sel === '.campaign-group' ? groups.find(g => g.dataset.campaign === row.dataset.campaign) : row}));
let sent = [];
const els = {};
const element = id => els[id] = els[id] || {style: {}, appendChild(i) { sent.push(i.value); }, submit() {},
                                            set innerHTML(_) { sent = []; }};
const document = {
  getElementById: element, createElement: () => ({}),
  querySelectorAll: q => q.endsWith('-select') ? boxes : q === '.campaign-group' ? groups
                       : q === '.filter-pill' ? [] : rows,
};
const pill = {classList: {add() {}}};
const ctx = {document, confirm: () => true, Array, Object, pill};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[3], 'utf8'), ctx);
vm.runInContext(cfg.steps, ctx);
console.log(JSON.stringify(sent));
"""


def _bulk_delete(tmp_path, script, rows, steps):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js not installed")
    harness = tmp_path / "harness.js"
    harness.write_text(_LIST_HARNESS, encoding="utf-8")
    run = subprocess.run([node, str(harness), json.dumps({"rows": rows, "steps": steps}),
                          str(PAGES_DIR / script)], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


_ALL = "wisperToggleAllTranscripts({checked: true});"
_DELETE = "wisperBulkDeleteTranscripts();"


@pytest.mark.parametrize("steps, sent", [
    (_ALL, ["0", "1", "2"]),
    ("wisperCampaignFilter(pill, 'a');" + _ALL, ["0"]),
    (_ALL + "wisperCampaignFilter(pill, 'a');", ["0"]),  # selected, then hidden
    ("wisperSearchTranscripts('two');" + _ALL, ["1"]),
])
def test_bulk_delete_sends_only_visible_transcripts(tmp_path, steps, sent):
    rows = [{"title": "one", "campaign": "a"}, {"title": "two", "campaign": "b"},
            {"title": "three", "campaign": "b"}]
    assert _bulk_delete(tmp_path, "transcripts.js", rows, steps + _DELETE) == sent


@pytest.mark.parametrize("steps, sent", [
    ("", ["0", "1", "2"]),
    ("wisperFilter(pill, 'failed');", ["0", "1"]),
    ("wisperFilter(pill, 'failed'); wisperSearchRecordings('two');", ["1"]),
    ("wisperSearchRecordings('two'); wisperFilter(pill, 'completed');", []),
])
def test_bulk_delete_sends_only_visible_recordings(tmp_path, steps, sent):
    rows = [{"name": "one", "status": "failed"}, {"name": "two", "status": "failed"},
            {"name": "three", "status": "completed"}]
    steps += "wisperToggleAllRecordings({checked: true}); wisperBulkDeleteRecordings();"
    assert _bulk_delete(tmp_path, "recordings.js", rows, steps) == sent


def test_the_edit_page_sends_only_changed_lines(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js not installed")
    code = """
      let handler;
      global.document = {getElementById: () => ({addEventListener: (_n, h) => { handler = h; }})};
      require(process.argv[1]);
      const inputs = [['speaker_0', 'A', 'A'], ['speaker_1', 'Guest', 'A']]
        .map(([name, value, defaultValue]) => ({name, value, defaultValue}));
      const data = new Map(inputs.map(i => [i.name, i.value]));
      handler({target: {querySelectorAll: () => inputs}, formData: data});
      console.log(JSON.stringify([...data]));
    """
    run = subprocess.run([node, "-e", code, str(PAGES_DIR / "transcript_edit.js")],
                         capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == [["speaker_1", "Guest"]]
