// Server-rendered values arrive as data-* attributes on this script's tag.
// ── Record live UI ──
// The status SSE stream drives speaker meters and level gauges; rendering
// helpers live in app.js.
(function(){
  var startTs = Number(document.currentScript.dataset.startedAt);
  function pad(n) { return String(n).padStart(2, '0'); }
  function tick() {
    if (!startTs) return;
    var s = Math.floor(Date.now() / 1000 - startTs);
    var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), ss = s % 60;
    var el = document.getElementById('elapsed-timer');
    if (el) el.textContent = pad(h) + ':' + pad(m) + ':' + pad(ss);
  }
  tick(); setInterval(tick, 1000);

  // Level gauge. `currentNoiseFloor` is shared with the slider script below,
  // so it lives in window scope.
  // Levels arrive already on the 0-100 scale (live_transcribe.level_from_rms),
  // so a level is its own bar width in percent.
  function levelPct(v) { return Math.max(0, Math.min(100, v)); }
  function updateThresholdMarkers(v) {
    ['mic', 'system'].forEach(function(track) {
      var m = document.getElementById('level-threshold-' + track);
      if (m) m.style.left = levelPct(v) + '%';
    });
  }
  function updateLevelGauge(track, level) {
    var fill = document.getElementById('level-fill-' + track);
    var val = document.getElementById('level-value-' + track);
    if (fill) {
      fill.style.width = levelPct(level) + '%';
      fill.style.background = level >= (window.currentNoiseFloor || 0)
        ? 'var(--color-signal-green)' : 'var(--color-rule-strong)';
    }
    if (val) val.textContent = Math.round(level);
  }
  window.updateThresholdMarkers = updateThresholdMarkers;

  // Status SSE -- segment count only (voice_activity/segment_sealed meters
  // have no producer yet -- Discord-path speaker meters are unbuilt).
  try {
    var src = new EventSource('/record/sse');
    src.addEventListener('segment_sealed', function(e) {
      var c = document.getElementById('live-seg-count');
      if (c) c.textContent = parseInt(c.textContent||'0') + 1;
    });
    src.onmessage = function(e) {
      try {
        var payload = JSON.parse(e.data);
        if (payload.type === 'status' && 'mic_level' in payload) {
          updateLevelGauge('mic', payload.mic_level);
          updateLevelGauge('system', payload.system_level);
        }
      } catch (ex) {}
    };
    src.onerror = function() { src.close(); };
  } catch(ex) {}

  // Add marker via fetch (any source) so the ticker keeps its scroll position.
  var markerBtn = document.getElementById('add-marker-btn');
  if (markerBtn) {
    markerBtn.addEventListener('click', function() {
      markerBtn.disabled = true;
      fetch('/record/marker', {method: 'POST'})
        .then(function(r) { return r.ok ? r.json() : Promise.reject(r); })
        .then(function(data) {
          window.wisperTickerAppendMarker && window.wisperTickerAppendMarker(data.elapsed_s);
        })
        .catch(function() {})
        .finally(function() { markerBtn.disabled = false; });
    });
  }

  // Markers added before this page load: the stream replays only transcript
  // lines, so put the session's stored markers back into the ticker.
  // Deferred app.js defines the ticker helpers, so wait for DOMContentLoaded.
  document.addEventListener('DOMContentLoaded', function() {
    var ticker = document.getElementById('live-ticker');
    if (!ticker || !window.wisperTickerAppendMarker) return;
    var stored = [];
    try { stored = JSON.parse(ticker.dataset.markers || '[]'); } catch (ex) {}
    stored.forEach(function(s) { window.wisperTickerAppendMarker(s); });
  });
})();

// Live-transcript ticker (local and Discord sessions) via wisperConnectLiveStream.
// Wait for DOMContentLoaded: deferred app.js runs after page scripts.
(function(){
  var recordingId = document.currentScript.dataset.recordingId;
  function fmtElapsed(s) {
    s = Math.max(0, Math.floor(s || 0));
    var m = Math.floor(s / 60), ss = s % 60;
    return m + ':' + String(ss).padStart(2, '0');
  }
  document.addEventListener('DOMContentLoaded', function() {
    window.wisperConnectLiveStream && window.wisperConnectLiveStream(
      '/recordings/' + recordingId + '/live',
      function(payload) {
        window.wisperTickerAppend && window.wisperTickerAppend({
          timestamp: fmtElapsed(payload.start_s),
          t: payload.start_s,
          speaker: payload.speaker,
          text: payload.text,
        });
      }
    );
  });
})();

// Noise-floor slider (0-100 level): debounced POST to
// /api/record/live-noise-floor, applied to the running live job. A reload
// starts the slider at the job's current floor; a new session uses the default.
(function(){
  var slider = document.getElementById('noise-floor-slider');
  var valueEl = document.getElementById('noise-floor-value');
  if (!slider) return;

  window.currentNoiseFloor = parseFloat(slider.value);
  window.updateThresholdMarkers && window.updateThresholdMarkers(window.currentNoiseFloor);

  var debounceTimer = null;
  function send(v) {
    fetch('/api/record/live-noise-floor', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({level: v}),
    }).catch(function() {});
  }

  slider.addEventListener('input', function() {
    var v = parseFloat(slider.value);
    if (valueEl) valueEl.textContent = v;
    window.currentNoiseFloor = v;
    window.updateThresholdMarkers && window.updateThresholdMarkers(v);
    clearTimeout(debounceTimer);
    debounceTimer = setTimeout(function() { send(v); }, 200);
  });
})();

// Switch a track's input device mid-session via POST /api/record/switch-device.
// The session keeps recording; the selected track restarts on the new device.
(function(){
  var btn = document.getElementById('switch-device-btn');
  if (!btn) return;
  var statusEl = document.getElementById('switch-device-status');

  // Only a track whose selection changed is switched: a switch restarts that
  // track's capture and leaves a short gap in it.
  var current = {};
  ['mic', 'system'].forEach(function(track) {
    var sel = document.getElementById('switch-select-' + track);
    if (sel) current[track] = sel.value;
  });

  btn.addEventListener('click', function() {
    var requests = [];
    ['mic', 'system'].forEach(function(track) {
      var sel = document.getElementById('switch-select-' + track);
      if (sel && sel.value && sel.value !== current[track]) {
        var chosen = sel.value;
        requests.push(fetch('/api/record/switch-device', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({track: track, device_id: chosen}),
        }).then(function(r) {
          if (r.ok) current[track] = chosen;
          return r.ok;
        }));
      }
    });
    if (!requests.length) {
      if (statusEl) statusEl.textContent = 'Pick a different device first.';
      return;
    }
    btn.disabled = true;
    Promise.all(requests)
      .then(function(oks) {
        if (statusEl) {
          statusEl.textContent = oks.every(function(ok) { return ok; })
            ? 'Switched.' : 'Couldn\'t switch — try again.';
        }
      })
      .catch(function() {
        if (statusEl) statusEl.textContent = 'Couldn\'t switch — try again.';
      })
      .finally(function() { btn.disabled = false; });
  });
})();
