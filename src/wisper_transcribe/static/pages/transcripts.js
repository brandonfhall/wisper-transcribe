function wisperSelectedTranscripts() {
  return Array.prototype.slice.call(document.querySelectorAll('.transcript-select:checked'))
    .map(function(cb) { return cb.value; });
}
function wisperUpdateTranscriptSelection() {
  var selected = wisperSelectedTranscripts();
  var total = document.querySelectorAll('.transcript-select').length;
  document.getElementById('bulk-transcripts-bar').style.display = selected.length ? 'flex' : 'none';
  document.getElementById('bulk-transcripts-count').textContent = selected.length + ' selected';
  document.getElementById('select-all-transcripts').checked = total > 0 && selected.length === total;
}
function wisperToggleAllTranscripts(cb) {
  document.querySelectorAll('.transcript-select').forEach(function(el) { el.checked = cb.checked; });
  wisperUpdateTranscriptSelection();
}
function wisperSubmitIds(formId, ids, extra) {
  var form = document.getElementById(formId);
  form.innerHTML = '';
  ids.forEach(function(id) {
    var input = document.createElement('input');
    input.type = 'hidden'; input.name = 'transcript_id'; input.value = id;
    form.appendChild(input);
  });
  Object.keys(extra || {}).forEach(function(k) {
    var input = document.createElement('input');
    input.type = 'hidden'; input.name = k; input.value = extra[k];
    form.appendChild(input);
  });
  form.submit();
}
function wisperBulkDeleteTranscripts() {
  var ids = wisperSelectedTranscripts();
  if (!ids.length) return;
  if (!confirm('Delete ' + ids.length + ' transcript(s)? This removes each transcript, its summary, speaker clips, and audio copy, and takes it out of its campaign. This can\'t be undone.')) return;
  wisperSubmitIds('bulk-delete-transcripts-form', ids);
}
function wisperBulkAssignCampaign() {
  var ids = wisperSelectedTranscripts();
  if (!ids.length) return;
  wisperSubmitIds('bulk-campaign-form', ids,
                  {campaign: document.getElementById('bulk-campaign-select').value});
}
function wisperCampaignFilter(btn, slug) {
  document.querySelectorAll('.filter-pill').forEach(function(b) { b.classList.remove('active'); });
  btn.classList.add('active');
  document.querySelectorAll('.campaign-group').forEach(function(g) {
    g.style.display = (!slug || g.dataset.campaign === slug) ? '' : 'none';
  });
}
function wisperSearchTranscripts(q) {
  q = q.toLowerCase();
  document.querySelectorAll('[data-title]').forEach(function(row) {
    row.style.display = (!q || row.dataset.title.includes(q)) ? '' : 'none';
  });
}
