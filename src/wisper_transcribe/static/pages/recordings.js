var _recordingStatus = 'all', _recordingQuery = '';
function _applyRecordingFilters() {
  document.querySelectorAll('[data-status]').forEach(function(row) {
    var statusOk = _recordingStatus === 'all' || row.dataset.status === _recordingStatus;
    var nameOk = !_recordingQuery || row.dataset.name === undefined || row.dataset.name.includes(_recordingQuery);
    row.style.display = statusOk && nameOk ? '' : 'none';
  });
  if (document.getElementById('bulk-delete-bar')) wisperUpdateRecordingSelection();
}
function wisperFilter(btn, status) {
  document.querySelectorAll('.filter-pill').forEach(function(b) { b.classList.remove('active'); });
  btn.classList.add('active');
  _recordingStatus = status;
  _applyRecordingFilters();
}
function wisperSearchRecordings(q) {
  _recordingQuery = q.toLowerCase();
  _applyRecordingFilters();
}
// Bulk delete covers only the rows on screen: a row the filter or the search
// hides is never selected, counted, or sent.
function wisperVisibleRecordings() {
  return Array.prototype.slice.call(document.querySelectorAll('.recording-select')).filter(function(cb) {
    var row = cb.closest('[data-status]');
    return !(row && row.style.display === 'none');
  });
}
function wisperSelectedRecordings() {
  return wisperVisibleRecordings().filter(function(cb) { return cb.checked; });
}
function wisperUpdateRecordingSelection() {
  var checked = wisperSelectedRecordings();
  var total = wisperVisibleRecordings().length;
  document.getElementById('bulk-delete-bar').style.display = checked.length > 0 ? 'flex' : 'none';
  document.getElementById('bulk-delete-count').textContent = checked.length + ' selected';
  document.getElementById('select-all-recordings').checked = total > 0 && checked.length === total;
}
function wisperToggleAllRecordings(cb) {
  wisperVisibleRecordings().forEach(function(el) { el.checked = cb.checked; });
  wisperUpdateRecordingSelection();
}
function wisperBulkDeleteRecordings() {
  var checked = wisperSelectedRecordings();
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
