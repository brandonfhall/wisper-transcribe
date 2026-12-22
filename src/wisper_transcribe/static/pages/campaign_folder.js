// Server-rendered values arrive as data-* attributes on this script's tag.
(function () {
  var sep = document.currentScript.dataset.sep;
  var selected = null;
  function update() {
    var out = document.getElementById('files-go-to');
    if (!out) return;
    var sub = (document.getElementById('subfolder-input').value || '').trim();
    if (!selected) { out.textContent = 'select a folder above'; return; }
    var parts = [selected.dataset.display.replace(/[\\/]+$/, '')];
    var extra = (document.getElementById('new-folder-input').value || '').trim();
    if (extra) parts.push(extra);
    if (sub) parts.push(sub);
    out.textContent = parts.join(sep);
  }
  window.ftreeToggle = function (btn) {
    var list = btn.closest('.ftree-item').querySelector(':scope > .ftree-children');
    var open = list.hasAttribute('hidden');
    if (open) list.removeAttribute('hidden'); else list.setAttribute('hidden', '');
    btn.innerHTML = open ? '&#9662;' : '&#9656;';
    btn.setAttribute('aria-expanded', open ? 'true' : 'false');
  };
  window.ftreeSelect = function (btn) {
    if (selected) selected.style.background = 'none';
    selected = btn;
    btn.style.background = 'var(--color-ink-600)';
    document.getElementById('pick-root-input').value = btn.dataset.root;
    document.getElementById('pick-path-input').value = btn.dataset.path;
    var use = document.getElementById('folder-use');
    if (use) use.disabled = false;
    update();
  };
  ['new-folder-input', 'subfolder-input'].forEach(function (id) {
    var el = document.getElementById(id);
    if (el) el.addEventListener('input', update);
  });
})();
