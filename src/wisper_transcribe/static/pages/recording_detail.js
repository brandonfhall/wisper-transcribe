// Server-rendered values arrive as data-* attributes on this script's tag.
// Live transcript pane via wisperConnectLiveStream.
// Wait for DOMContentLoaded: deferred app.js runs after page scripts.
(function(){
  var recordingId = document.currentScript.dataset.recordingId;
  var container = document.getElementById('live-transcript');
  var empty = document.getElementById('live-transcript-empty');
  if (!container) return;

  function appendLine(speaker, text) {
    if (empty) { empty.remove(); empty = null; }
    var row = document.createElement('div');
    row.style.cssText = 'display:flex;gap:10px;padding:6px 0;border-bottom:1px solid var(--color-rule);font-size:12.5px;line-height:1.5';
    var tag = document.createElement('span');
    tag.textContent = speaker;
    tag.style.cssText = 'flex-shrink:0;width:44px;font-family:var(--font-mono);font-size:10px;letter-spacing:0.08em;color:' +
      // Compare against 'Other': the mic label may be a profile name, not 'You'.
      (speaker !== 'Other' ? 'var(--color-accent)' : 'var(--color-paper-dim)');
    var body = document.createElement('span');
    body.textContent = text;
    body.style.color = 'var(--color-paper)';
    row.appendChild(tag);
    row.appendChild(body);
    container.appendChild(row);
    container.scrollTop = container.scrollHeight;
  }

  document.addEventListener('DOMContentLoaded', function() {
    window.wisperConnectLiveStream && window.wisperConnectLiveStream(
      '/recordings/' + recordingId + '/live',
      function(payload) { appendLine(payload.speaker, payload.text); },
      function() { if (empty) empty.textContent = 'Session ended.'; }
    );
  });
})();
