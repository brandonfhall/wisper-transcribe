"""Quick-connect presets on the Record page, run in Node against a small DOM stub."""
from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from ._page_scripts import PAGES_DIR

_HARNESS = r"""
const fs = require('fs');
class El {
  constructor(value) { this.value = value || ''; this.hidden = false; this.children = [];
    this.handlers = {}; this.dataset = {}; this.checked = false; this.textContent = ''; }
  addEventListener(t, f) { (this.handlers[t] = this.handlers[t] || []).push(f); }
  dispatchEvent(e) { (this.handlers[e.type] || []).forEach(f => f(e)); }
  fire(type) { this.dispatchEvent({type, isTrusted: true}); }
}
class Select extends El {
  get value() { return this._v || ''; }
  set value(v) { this._v = (this.children || []).some(c => c.value === v) ? v : ''; }
  get firstChild() { return this.children[0]; }
  removeChild(c) { this.children = this.children.filter(x => x !== c); this._v = ''; }
  appendChild(c) { this.children.push(c); if (!this._v) this._v = c.value; }
}
global.Option = function(text, value) { this.text = text; this.value = value; };
global.Event = function(type) { this.type = type; this.isTrusted = false; };
const cfg = JSON.parse(process.argv[2]);
const ids = {};
for (const id of ['discord-start-form', 'discord-picker', 'discord-picker-status', 'discord-picker-fields',
  'discord-manual-ids', 'discord-manual-toggle', 'preset-guild', 'preset-channel']) ids[id] = new El();
ids['discord-guild-select'] = new Select(); ids['discord-channel-select'] = new Select();
ids['discord-guild-input'] = new El(cfg.defaultGuild); ids['discord-channel-input'] = new El(cfg.defaultChannel);
const radios = cfg.presets.map((_, i) => new El(String(i)));
Object.assign(ids['discord-start-form'], {querySelectorAll: () => radios,
  dataset: {defaultGuild: cfg.defaultGuild, defaultChannel: cfg.defaultChannel, presets: JSON.stringify(cfg.presets)}});
global.document = {getElementById: id => ids[id] || null, addEventListener() {},
  querySelector: s => ids[s.includes('guild_id') ? 'discord-guild-input' : 'discord-channel-input']};
let answer;
global.fetch = () => new Promise(r => { answer = () => r({json: () => Promise.resolve(cfg.response)}); });
const settle = () => new Promise(r => setTimeout(r, 0));
const pick = i => { radios.forEach((r, j) => { r.checked = i === j; }); radios[i].fire('change'); };
const guild = ids['discord-guild-select'], channel = ids['discord-channel-select'];
const guildInput = ids['discord-guild-input'], channelInput = ids['discord-channel-input'];
const toggle = ids['discord-manual-toggle'];
(async () => {
  eval(fs.readFileSync(process.argv[3], 'utf8'));
  const load = async () => { answer(); await settle(); };
  await eval('(async () => {' + cfg.steps + '})()');
  console.log(JSON.stringify({fields: [guildInput.value, channelInput.value],
    picker: [guild.value, channel.value], pickerShown: !ids['discord-picker'].hidden,
    manualShown: !ids['discord-manual-ids'].hidden, checked: radios.map(r => r.checked)}));
})();
"""

_GUILDS = {"guilds": [
    {"id": "1", "name": "One", "voice_channels": [{"id": "10", "name": "a"}, {"id": "11", "name": "b"}]},
    {"id": "2", "name": "Two", "voice_channels": [{"id": "20", "name": "c"}, {"id": "21", "name": "d"}]},
]}
_PRESETS = [
    {"name": "first", "guild_id": "2", "channel_id": "20"},
    {"name": "second", "guild_id": "2", "channel_id": "21"},
    {"name": "gone", "guild_id": "9", "channel_id": "90"},
]


def _run(tmp_path, steps, response=_GUILDS):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js not installed")
    harness = tmp_path / "harness.js"
    harness.write_text(_HARNESS, encoding="utf-8")
    cfg = {"defaultGuild": "1", "defaultChannel": "10", "presets": _PRESETS,
           "response": response, "steps": steps}
    run = subprocess.run([node, str(harness), json.dumps(cfg), str(PAGES_DIR / "record_start.js")],
                         capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def test_defaults_are_used_until_a_preset_is_picked(tmp_path):
    state = _run(tmp_path, "await load();")
    assert state["fields"] == state["picker"] == ["1", "10"]


@pytest.mark.parametrize("steps", ["await load(); pick(1);", "pick(1); await load();"],
                         ids=["after the channel list loads", "before it loads"])
def test_picking_a_preset_fills_the_fields_and_the_picker(tmp_path, steps):
    """The second preset shares its guild with the first, so the channel must be its own."""
    state = _run(tmp_path, steps)
    assert state["fields"] == state["picker"] == ["2", "21"]
    assert state["pickerShown"] and state["checked"] == [False, True, False]


def test_a_preset_the_bot_cannot_list_shows_its_ids(tmp_path):
    state = _run(tmp_path, "await load(); pick(2);")
    assert state["fields"] == ["9", "90"]
    assert state["manualShown"] and not state["pickerShown"]


def test_going_back_to_the_list_records_what_it_shows(tmp_path):
    state = _run(tmp_path, "await load(); pick(2); toggle.fire('click');")
    assert state["pickerShown"] and state["fields"] == state["picker"] == ["1", "10"]
    assert not any(state["checked"])


def test_a_preset_works_when_the_channel_list_fails(tmp_path):
    state = _run(tmp_path, "await load(); pick(0);", response={"error": "no_token"})
    assert state["fields"] == ["2", "20"] and state["manualShown"]


@pytest.mark.parametrize("change", [
    "channel.value = '20'; channel.fire('change');",
    "channelInput.value = '20'; channelInput.fire('input');",
], ids=["picker", "typed"])
def test_changing_a_field_unpicks_the_preset(tmp_path, change):
    state = _run(tmp_path, "await load(); pick(1);" + change)
    assert state["fields"] == ["2", "20"] and not any(state["checked"])
