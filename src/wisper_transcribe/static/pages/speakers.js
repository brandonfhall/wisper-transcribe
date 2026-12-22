function wisperRenameSpeaker(key) {
  var disp = document.getElementById('name-display-' + key);
  var form = document.getElementById('name-edit-' + key);
  if (!disp || !form) return;
  disp.style.display = 'none';
  form.style.display = 'flex';
  var input = form.querySelector('input[name="new_name"]');
  if (input) { input.focus(); input.select(); }
}
function wisperRenameCancel(key) {
  var disp = document.getElementById('name-display-' + key);
  var form = document.getElementById('name-edit-' + key);
  if (!disp || !form) return;
  form.style.display = 'none';
  disp.style.display = '';
}
