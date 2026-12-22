function wisperFileSelected(input) {
  var f = input.files[0];
  if (!f) return;
  var el = document.getElementById('selected-file');
  if (el) {
    el.style.display = 'grid';
    document.getElementById('sel-name').textContent = f.name;
    document.getElementById('sel-size').textContent = f.name;
    document.getElementById('sel-mb').textContent = (f.size / 1048576).toFixed(1) + ' MB';
  }
  wisperPendingFile = f.name;
  wisperCheckName(f.name);
}
// Name collision: ask before uploading, not after. The server refuses a
// taken name without clash=overwrite or clash=keep_both (?error=name_exists).
var wisperNameTaken = false;
var wisperClashChoice = '';
var wisperPendingFile = null;
var wisperClashInfo = {};
function wisperCheckName(filename) {
  wisperNameTaken = false;
  wisperClashChoice = '';
  wisperShowCollision(false, {});
  var campaign = document.getElementById('campaign-select');
  var campaignSlug = campaign ? campaign.value : '';
  fetch('/transcribe/name-check?filename=' + encodeURIComponent(filename)
        + '&campaign=' + encodeURIComponent(campaignSlug))
    .then(function(r) { return r.ok ? r.json() : {exists: false}; })
    .then(function(data) {
      wisperClashInfo = data;
      wisperNameTaken = !!data.exists;
      wisperShowCollision(wisperNameTaken, data);
    })
    .catch(function() {});
}
function wisperCampaignChanged(select) {
  if (wisperPendingFile) wisperCheckName(wisperPendingFile);
}
function wisperChooseClash(choice) {
  wisperClashChoice = choice;
  var input = document.getElementById('clash-input');
  if (input) input.value = choice;
  var form = document.getElementById('transcribe-form');
  if (form) form.requestSubmit();
}
function wisperShowCollision(show, info) {
  var box = document.getElementById('name-collision');
  if (!box) return;
  box.style.display = show ? 'block' : 'none';
  var text = document.getElementById('name-collision-text');
  if (!text) return;
  info = info || {};
  var clashes = info.clashes || [];
  var when = info.modified ? ', last modified ' + info.modified : '';
  var where = info.campaign ? ' (in campaign "' + info.campaign + '")' : '';
  var overwriteBtn = document.getElementById('overwrite-btn');
  var keepBothBtn = document.getElementById('keep-both-btn');
  var allowed = info.overwrite_allowed !== false;
  if (overwriteBtn) overwriteBtn.style.display = allowed ? '' : 'none';
  var keepBothName = document.getElementById('keep-both-name');
  if (keepBothName) keepBothName.textContent = (info.stem || 'Name') + ' (2)';
  if (keepBothBtn) keepBothBtn.style.display = (clashes.indexOf('reserved') !== -1
      || clashes.indexOf('folder_taken') !== -1) ? 'none' : '';
  if (clashes.indexOf('reserved') !== -1) {
    text.textContent = 'That name is reserved for the campaign journal. Rename the file.';
  } else if (clashes.indexOf('folder_taken') !== -1) {
    text.textContent = "This campaign's folder exists and isn't wisper's. Rename the campaign, or use this folder from the Transcripts page.";
  } else if (clashes.indexOf('md') !== -1) {
    text.textContent = 'A transcript with this name already exists' + where + when + '.';
  } else if (clashes.indexOf('missing') !== -1) {
    text.textContent = 'A transcript with this name is missing (renamed or deleted outside wisper). ' +
      'Overwriting replaces its audio and speakers; relinking it first keeps them.';
  } else {
    text.textContent = 'An audio file with this name already exists in the transcripts folder' + when + '.';
  }
}
function wisperClearFile() {
  document.getElementById('file-input').value = '';
  var el = document.getElementById('selected-file');
  if (el) el.style.display = 'none';
  wisperNameTaken = false;
  wisperClashChoice = '';
  wisperPendingFile = null;
  var input = document.getElementById('clash-input');
  if (input) input.value = '';
  wisperShowCollision(false, {});
}
function wisperModelSelect(radio) {
  document.querySelectorAll('.model-label').forEach(function(s) {
    s.style.color = s.dataset.model === radio.value ? 'var(--color-accent)' : 'var(--color-paper-dim)';
  });
}

// Toggle switch interactivity
function wisperToggle(wrap, evt) {
  if (evt) evt.stopPropagation();
  var cb = wrap.querySelector('input[type="checkbox"]');
  if (!cb) return;
  var isOn = !cb.checked;
  cb.checked = isOn;
  wrap.className = 'toggle-wrap ' + (isOn ? 'on' : 'off');
}
function wisperSetSpeakers(n) {
  // n === 0 → Auto (let the diarizer detect speaker count); n > 0 → pinned
  // speaker count. Empty num_speakers round-trips to None on the backend.
  // Off (skip diarization entirely) is handled by wisperToggleDiarize.
  var isAuto = (n === 0);
  document.getElementById('num-speakers-val').value = isAuto ? '' : n;
  document.getElementById('speaker-count-display').textContent = isAuto ? 'Auto' : n;
  document.querySelectorAll('.speaker-bar').forEach(function(el) {
    var bn = parseInt(el.dataset.n);
    var filled = isAuto ? (bn === 0) : (bn > 0 && bn <= n);
    var selected = (bn === n);
    el.style.background = filled ? 'var(--color-ink-700)' : 'var(--color-ink-900)';
    el.style.borderTop = selected ? '1px solid var(--color-accent)' : 'none';
    el.style.color = selected ? 'var(--color-accent)' : 'var(--color-paper-faint)';
  });
}

function wisperToggleDiarize(wrap, evt) {
  // Master toggle for speaker detection. When OFF the count panel is hidden
  // and no_diarize=on is sent — the backend skips pyannote entirely.
  if (evt) evt.stopPropagation();
  var cb = wrap.querySelector('input[type="checkbox"]');
  if (!cb) return;
  var isOn = !cb.checked;
  cb.checked = isOn;
  wrap.className = 'toggle-wrap ' + (isOn ? 'on' : 'off');
  document.getElementById('no-diarize-val').value = isOn ? '' : 'on';
  var panel = document.getElementById('speaker-count-panel');
  if (panel) panel.style.display = isOn ? '' : 'none';
}
// Drag-and-drop on the dropzone label
(function(){
  var dz = document.querySelector('label[for="file-input"] > div');
  if (!dz) return;
  ['dragenter','dragover'].forEach(function(e) {
    dz.addEventListener(e, function(ev) { ev.preventDefault(); dz.style.borderColor='var(--color-accent)'; });
  });
  ['dragleave','dragend'].forEach(function(e) {
    dz.addEventListener(e, function() { dz.style.borderColor=''; });
  });
  dz.addEventListener('drop', function(ev) {
    ev.preventDefault(); dz.style.borderColor='';
    var f = ev.dataTransfer.files[0];
    if (!f) return;
    var input = document.getElementById('file-input');
    var dt = new DataTransfer(); dt.items.add(f); input.files = dt.files;
    wisperFileSelected(input);
  });
})();

// Upload via XHR so we can show byte-level progress for large files. The
// server still responds with its normal 303 redirect (success -> job detail,
// validation error -> /transcribe?error=...); XHR follows redirects itself,
// so navigating to xhr.responseURL on load reproduces a plain form submit
// for both outcomes without a separate error branch.
(function() {
  var form = document.getElementById('transcribe-form');
  if (!form) return;
  var progressWrap  = document.getElementById('upload-progress');
  var progressBar   = document.getElementById('upload-progress-bar');
  var progressLabel = document.getElementById('upload-progress-label');
  var progressPct   = document.getElementById('upload-progress-pct');
  var submitBtns    = [document.getElementById('run-job-btn-toolbar'), document.getElementById('run-job-btn-inline')];

  function setButtonsState(disabled, text) {
    submitBtns.forEach(function(btn) {
      if (!btn) return;
      btn.disabled = disabled;
      btn.textContent = text;
    });
  }

  form.addEventListener('submit', function(evt) {
    evt.preventDefault();

    if (wisperNameTaken && !wisperClashChoice) {
      var box = document.getElementById('name-collision');
      if (box) box.scrollIntoView({block: 'center'});
      return;  // don't upload a file the server will refuse
    }

    if (progressWrap)  progressWrap.style.display = 'block';
    if (progressBar)   { progressBar.style.width = '0%'; progressBar.style.background = 'var(--color-accent)'; }
    if (progressPct)   progressPct.textContent = '0%';
    if (progressLabel) { progressLabel.textContent = 'Uploading…'; progressLabel.style.color = 'var(--color-paper-dim)'; }
    setButtonsState(true, 'Uploading…');

    var xhr = new XMLHttpRequest();
    xhr.open(form.method || 'POST', form.action, true);

    xhr.upload.addEventListener('progress', function(e) {
      if (!e.lengthComputable) return;
      var pct = Math.round((e.loaded / e.total) * 100);
      if (progressBar) progressBar.style.width = pct + '%';
      if (progressPct) progressPct.textContent = pct + '%';
    });

    xhr.upload.addEventListener('load', function() {
      // All bytes are on the wire; the server still has to spool the temp
      // file and create the job before it responds, so keep the user
      // informed instead of looking stalled at 100%.
      if (progressLabel) progressLabel.textContent = 'Processing…';
      setButtonsState(true, 'Processing…');
    });

    xhr.addEventListener('load', function() {
      window.location.href = xhr.responseURL || form.action;
    });

    xhr.addEventListener('error', function() {
      if (progressLabel) {
        progressLabel.textContent = 'Upload failed — check your connection and try again.';
        progressLabel.style.color = 'var(--color-signal-rose)';
      }
      if (progressBar) progressBar.style.background = 'var(--color-signal-rose)';
      setButtonsState(false, 'Run job ↵');
    });

    xhr.send(new FormData(form));
  });
})();
