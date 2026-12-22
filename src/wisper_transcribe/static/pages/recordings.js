function wisperFilter(btn, status) {
  document.querySelectorAll('.filter-pill').forEach(function(b) { b.classList.remove('active'); });
  btn.classList.add('active');
  document.querySelectorAll('[data-status]').forEach(function(row) {
    row.style.display = (status === 'all' || row.dataset.status === status) ? '' : 'none';
  });
}
function wisperSearchRecordings(q) {
  q = q.toLowerCase();
  document.querySelectorAll('[data-name]').forEach(function(row) {
    row.style.display = (!q || row.dataset.name.includes(q)) ? '' : 'none';
  });
}
function wisperUpdateRecordingSelection() {
  var checked = document.querySelectorAll('.recording-select:checked');
  var total = document.querySelectorAll('.recording-select').length;
  var bar = document.getElementById('bulk-delete-bar');
  bar.style.display = checked.length > 0 ? 'flex' : 'none';
  document.getElementById('bulk-delete-count').textContent = checked.length + ' selected';
  document.getElementById('select-all-recordings').checked = total > 0 && checked.length === total;
}
function wisperToggleAllRecordings(cb) {
  document.querySelectorAll('.recording-select').forEach(function(el) { el.checked = cb.checked; });
  wisperUpdateRecordingSelection();
}
function wisperBulkDeleteRecordings() {
  var checked = document.querySelectorAll('.recording-select:checked');
  if (checked.length === 0) return;
  if (!confirm('Delete ' + checked.length + ' recording(s)? This removes audio, transcripts, and campaign notes from disk permanently.')) return;
  var form = document.getElementById('bulk-delete-form');
  form.innerHTML = '';
  checked.forEach(function(cb) {
    var input = document.createElement('input');
    input.type = 'hidden';
    input.name = 'recording_ids';
    input.value = cb.value;
    form.appendChild(input);
  });
  form.submit();
}
