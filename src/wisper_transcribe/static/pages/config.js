// Server-rendered values arrive as data-* attributes on this script's tag.
const _ollamaCloudKeySaved = document.currentScript.dataset.ollamaCloudKeySaved === 'true';
const _PROVIDERS = {
  ollama: {
    label: 'Ollama', kind: 'local', method: 'GET',
    endpoint: '/config/ollama-status',
    cloudOverlay: '/config/ollama-cloud-catalog',
    cloudSuffix: '-cloud',
    defaultEndpoint: 'http://localhost:11434',
    emptyHint: 'No models installed. Run: ollama pull <model>',
    unreachableHint: 'Start with: ollama serve',
    notFoundSuffix: ' (not installed)',
  },
  'ollama-cloud': {
    label: 'Ollama Cloud', kind: 'ollama-cloud', method: 'GET',
    endpoint: '/config/ollama-cloud-catalog',
    keyField: 'cfg_ollama_cloud_api_key',
    notFoundSuffix: ' (not in catalog)',
  },
  lmstudio: {
    label: 'LM Studio', kind: 'local', method: 'GET',
    endpoint: '/config/lmstudio-status',
    defaultEndpoint: 'http://localhost:1234',
    emptyHint: 'No models loaded. Load a model in the LM Studio UI first.',
    unreachableHint: 'Enable the local server in LM Studio → Developer → Local Server',
    notFoundSuffix: ' (not loaded)',
  },
  anthropic: {
    label: 'Anthropic', kind: 'cloud', method: 'POST',
    endpoint: '/config/anthropic-models', keyField: 'cfg_anthropic_api_key',
    notFoundSuffix: ' (not in current list)',
  },
  openai: {
    label: 'OpenAI', kind: 'cloud', method: 'POST',
    endpoint: '/config/openai-models', keyField: 'cfg_openai_api_key',
    notFoundSuffix: ' (not in current list)',
  },
  google: {
    label: 'Google Gemini', kind: 'cloud', method: 'POST',
    endpoint: '/config/google-models', keyField: 'cfg_google_api_key',
    notFoundSuffix: ' (not in current list)',
  },
};

let _modelOptions = [];

function _modelMenuEl()   { return document.getElementById('llm_model_menu'); }
function _modelToggleEl() { return document.getElementById('llm_model_toggle'); }
function _modelInputEl()  { return document.getElementById('cfg_llm_model'); }

function _renderModelMenu(filter) {
  var menu = _modelMenuEl();
  menu.innerHTML = '';
  var needle = (filter || '').toLowerCase();
  var matches = _modelOptions.filter(function(m) { return !needle || m.name.toLowerCase().indexOf(needle) !== -1; });
  if (matches.length === 0) {
    var li = document.createElement('li');
    li.style.cssText = 'padding:8px 12px;color:var(--color-paper-faint);font-style:italic';
    li.textContent = _modelOptions.length === 0 ? 'No discovered models yet' : 'No matches';
    menu.appendChild(li);
    return;
  }
  matches.forEach(function(m) {
    var li = document.createElement('li');
    li.style.cssText = 'padding:8px 12px;cursor:pointer;color:var(--color-paper)';
    li.setAttribute('role', 'option');
    li.dataset.value = m.name;
    li.textContent = m.size ? (m.name + ' (' + m.size + ')') : m.name;
    li.addEventListener('mouseover', function() { li.style.background = 'var(--color-ink-600)'; });
    li.addEventListener('mouseout',  function() { li.style.background = ''; });
    li.addEventListener('mousedown', function(e) {
      e.preventDefault();
      _modelInputEl().value = m.name;
      _closeModelMenu();
    });
    menu.appendChild(li);
  });
}

function _openModelMenu() {
  if (_modelOptions.length === 0) return;
  _renderModelMenu(_modelInputEl().value);
  _modelMenuEl().style.display = 'block';
}
function _closeModelMenu() { _modelMenuEl().style.display = 'none'; }
function _toggleModelMenu() {
  if (_modelMenuEl().style.display !== 'block') _openModelMenu(); else _closeModelMenu();
}

function _setDiscoveredModels(models) {
  _modelOptions = models || [];
  _modelToggleEl().style.display = _modelOptions.length === 0 ? 'none' : 'block';
  if (_modelMenuEl().style.display === 'block') _renderModelMenu(_modelInputEl().value);
}

(function _initModelCombobox() {
  var input = _modelInputEl();
  if (!input) return;
  var toggle = _modelToggleEl();
  input.addEventListener('focus', _openModelMenu);
  input.addEventListener('input', _openModelMenu);
  input.addEventListener('keydown', function(e) { if (e.key === 'Escape') _closeModelMenu(); });
  toggle.addEventListener('click', function(e) { e.preventDefault(); input.focus(); _toggleModelMenu(); });
  document.addEventListener('click', function(e) {
    if (!e.target.closest('#llm_model_menu') && e.target !== input && e.target !== toggle) _closeModelMenu();
  });
})();

async function _fetchProvider(cfg) {
  if (cfg.method === 'POST') {
    var body = new FormData();
    var keyInput = cfg.keyField ? document.getElementById(cfg.keyField) : null;
    if (keyInput && keyInput.value) body.append('api_key', keyInput.value);
    return await fetch(cfg.endpoint, { method: 'POST', body: body });
  }
  return await fetch(cfg.endpoint);
}

async function loadLocalProviderStatus() {
  var provider = document.getElementById('cfg_llm_provider').value;
  var cfg = _PROVIDERS[provider];
  if (!cfg) return;

  var statusLine = document.getElementById('llm_local_status_line');
  var statusRow  = document.getElementById('llm_local_status_row');
  statusRow.style.display = 'flex';
  statusLine.textContent = 'Checking ' + cfg.label + '…';
  statusLine.style.color = 'var(--color-paper-faint)';
  _setDiscoveredModels([]);

  try {
    var tasks = [_fetchProvider(cfg).then(function(r) { return r.json(); })];
    if (cfg.cloudOverlay) {
      tasks.push(fetch(cfg.cloudOverlay).then(function(r) { return r.json(); }).catch(function() { return {running:false,models:[]}; }));
    }
    var results = await Promise.all(tasks);
    var data = results[0], cloud = results[1];
    var merged = [], localCount = 0, cloudCount = 0;
    if (data.running && data.models && data.models.length > 0) { merged = data.models.slice(); localCount = merged.length; }
    if (cloud && cloud.running && cloud.models && cloud.models.length > 0) {
      var suffix = cfg.cloudSuffix || '';
      var seen = new Set(merged.map(function(m) { return m.name; }));
      cloud.models.forEach(function(m) {
        var t = {name: m.name + suffix, size: '☁ ' + (m.size || 'cloud')};
        if (!seen.has(t.name)) merged.push(t);
      });
      cloudCount = cloud.models.length;
    }
    if (merged.length > 0) {
      _setDiscoveredModels(merged);
      var current = _modelInputEl().value;
      var notFound = current && !merged.find(function(m) { return m.name === current; });
      var verb = cfg.kind === 'local' ? 'running' : (cfg.kind === 'ollama-cloud' ? 'catalog (public)' : 'connected');
      var counts = cloudCount > 0 ? (localCount + ' local + ' + cloudCount + ' cloud') : (localCount + ' model' + (localCount !== 1 ? 's' : ''));
      // For ollama-cloud: warn if no key is saved and none has been typed into the field this session.
      var cloudKeyInput = document.getElementById('cfg_ollama_cloud_api_key');
      var cloudKeyMissing = cfg.kind === 'ollama-cloud' && !_ollamaCloudKeySaved && !(cloudKeyInput && cloudKeyInput.value.trim());
      statusLine.textContent = '✓ ' + cfg.label + ' ' + verb + ' · ' + counts + ' available' +
        (cloudCount > 0 ? ' · cloud models need `ollama signin`' : '') +
        (notFound ? ' · current "' + current + '"' + cfg.notFoundSuffix : '') +
        (cloudKeyMissing ? ' · no API key saved — summarize & refine will fail until you save one' : '');
      statusLine.style.color = (notFound || cloudKeyMissing) ? 'var(--color-signal-amber)' : 'var(--color-signal-green)';
    } else if (data.running) {
      statusLine.textContent = '✓ ' + cfg.label + ' running · ' + (cfg.emptyHint || 'No models returned');
      statusLine.style.color = 'var(--color-signal-amber)';
    } else {
      statusLine.textContent = '✗ ' + cfg.label + ' · ' + (cfg.kind === 'local' ? cfg.unreachableHint : (data.error || 'Unavailable'));
      statusLine.style.color = 'var(--color-signal-rose)';
    }
  } catch(e) {
    statusLine.textContent = 'Could not check ' + cfg.label + ' status';
    statusLine.style.color = 'var(--color-paper-faint)';
  }
}

function llmProviderChanged(provider) {
  var cfg = _PROVIDERS[provider];
  var isLocal = cfg && cfg.kind === 'local';
  function show(id, visible) { var el = document.getElementById(id); if (el) el.style.display = visible ? '' : 'none'; }
  show('llm_endpoint_row',     isLocal);
  show('llm_anthropic_row',    provider === 'anthropic');
  show('llm_openai_row',       provider === 'openai');
  show('llm_google_row',       provider === 'google');
  show('llm_ollama_cloud_row', provider === 'ollama-cloud');
  _setDiscoveredModels([]);
  _closeModelMenu();
  if (isLocal) {
    // The address is one setting for both local servers: swap the other one's
    // default for this one's, and leave an address the user typed.
    var endpoint = document.getElementById('cfg_llm_endpoint');
    var defaults = Object.keys(_PROVIDERS).map(function(k) { return _PROVIDERS[k].defaultEndpoint; });
    endpoint.placeholder = cfg.defaultEndpoint;
    if (!endpoint.value || defaults.indexOf(endpoint.value.replace(/\/+$/, '')) !== -1) endpoint.value = cfg.defaultEndpoint;
  }
  if (cfg) loadLocalProviderStatus();
}

(function() { var el = document.getElementById('cfg_llm_provider'); if (el) llmProviderChanged(el.value); })();

document.getElementById('cfg_llm_endpoint').addEventListener('change', function() {
  var p = _PROVIDERS[document.getElementById('cfg_llm_provider').value];
  if (p && p.kind === 'local') loadLocalProviderStatus();
});

['cfg_anthropic_api_key','cfg_openai_api_key','cfg_google_api_key','cfg_ollama_cloud_api_key'].forEach(function(id) {
  var el = document.getElementById(id);
  if (!el) return;
  el.addEventListener('change', function() {
    var p = _PROVIDERS[document.getElementById('cfg_llm_provider').value];
    if (p && p.keyField === id) loadLocalProviderStatus();
  });
});

// Discord preset manager
var _presetData = JSON.parse(document.currentScript.dataset.discordPresets);
var _presetRows = document.getElementById('preset-rows');
var _emptyMsg   = document.getElementById('preset-empty-msg');
var _inputStyle = 'background:var(--color-ink-700);border:1px solid var(--color-rule-strong);color:var(--color-paper);padding:6px 10px;border-radius:4px;font-size:12px;font-family:var(--font-mono)';

function _escAttr(s) { return (s||'').replace(/&/g,'&amp;').replace(/"/g,'&quot;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }

function _makePresetRow(p) {
  var row = document.createElement('div');
  row.style.cssText = 'display:flex;align-items:center;gap:8px';
  row.innerHTML =
    '<input type="text" name="preset_name"       value="'+_escAttr(p.name)+'"       placeholder="Label (e.g. Weekly D&amp;D)" style="'+_inputStyle+';flex:1"/>' +
    '<input type="text" name="preset_guild_id"   value="'+_escAttr(p.guild_id)+'"   placeholder="Guild ID"   style="'+_inputStyle+';width:160px"/>' +
    '<input type="text" name="preset_channel_id" value="'+_escAttr(p.channel_id)+'" placeholder="Channel ID" style="'+_inputStyle+';width:160px"/>' +
    '<button type="button" onclick="this.parentElement.remove();_refreshPresetEmpty()" style="background:none;border:none;color:var(--color-signal-rose);cursor:pointer;font-size:13px;padding:0 4px;line-height:1">✕</button>';
  return row;
}
function addPresetRow() { _presetRows.appendChild(_makePresetRow({name:'',guild_id:'',channel_id:''})); _emptyMsg.textContent=''; }
function _refreshPresetEmpty() { _emptyMsg.textContent = _presetRows.children.length === 0 ? 'No presets saved yet.' : ''; }

if (_presetData.length === 0) { _emptyMsg.textContent = 'No presets saved yet.'; }
else { _presetData.forEach(function(p) { _presetRows.appendChild(_makePresetRow(p)); }); }

function wisperOpenDataDir() {
  // POST: the endpoint spawns an OS process, so it must not be a GET.
  fetch('/config/open-data-dir', {method: 'POST'})
    .then(function(r) { return r.json(); })
    .then(function(d) { if (!d.ok) console.warn('Could not open data dir:', d.error); })
    .catch(function() {});
}
