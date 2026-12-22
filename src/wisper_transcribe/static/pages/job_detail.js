// Server-rendered values arrive as data-* attributes on this script's tag.
(function() {
  const page = document.currentScript.dataset;
  const JOB_ID = page.jobId;

  const terminal     = document.getElementById('log-terminal');
  const cursor       = document.getElementById('log-cursor');
  const badge        = document.getElementById('status-badge');
  const actions      = document.getElementById('job-actions');
  const progressBar  = document.getElementById('progress-bar');
  const progressPct  = document.getElementById('progress-pct');
  const stepLabel    = document.getElementById('step-label');
  const progressEta  = document.getElementById('progress-eta');
  const progressRate = document.getElementById('progress-rate');

  // Rendered server-side so the "View journal" link doesn't depend on the SSE payload.
  const JOURNAL_SLUG = page.journalSlug || null;
  // Same for the other campaign jobs, which finish with a link back to the campaign.
  const CAMPAIGN_SLUG = page.campaignSlug || null;

  const STEPS = page.steps.split(/\s+/).filter(Boolean);

  const N = STEPS.length;
  const sliceWidth = 100 / N;
  let activeIdx = -1;

  function parsePercent(msg) { const m = msg.match(/(\d+)%\s*[|│]/); return m ? parseInt(m[1], 10) : null; }
  function parseETA(msg)     { const m = msg.match(/<(\d+:\d{2}(?::\d{2})?)/); return m ? m[1] : null; }
  function parseRate(msg)    { const m = msg.match(/,\s*([\d.]+\s*[kMG]?\w+\/\w+)\s*\]/); return m ? m[1].trim() : null; }

  // colors
  const C_PENDING = 'var(--color-paper-faint)';
  const C_ACTIVE  = 'var(--color-accent)';
  const C_DONE    = 'var(--color-signal-green)';

  function setStepState(id, state) {
    const dot = document.getElementById('step_dot_' + id);
    const lbl = document.getElementById('step_lbl_' + id);
    if (!dot || !lbl) return;
    if (state === 'active') {
      dot.style.cssText = 'width:6px;height:6px;border-radius:50%;background:var(--color-accent);box-shadow:0 0 6px var(--color-accent);flex-shrink:0';
      lbl.style.color = C_ACTIVE;
    } else if (state === 'done') {
      dot.style.cssText = 'width:5px;height:5px;border-radius:50%;background:var(--color-signal-green);flex-shrink:0';
      lbl.style.color = C_DONE;
    } else {
      dot.style.cssText = 'width:5px;height:5px;border-radius:50%;border:1px solid var(--color-paper-faint);flex-shrink:0';
      lbl.style.color = C_PENDING;
    }
  }

  function activateStep(idx) {
    if (idx <= activeIdx) return;
    for (let i = activeIdx + 1; i < idx; i++) setStepState(STEPS[i], 'done');
    activeIdx = idx;
    setStepState(STEPS[idx], 'active');
    if (stepLabel) stepLabel.textContent = {
      extract: 'Extracting audio…', transcribe: 'Transcribing…',
      diarize: 'Diarizing…', align: 'Aligning words…', format: 'Formatting…',
      refine: 'Refining…', summarize: 'Summarizing…',
      enroll: 'Enrolling voices…',
    }[STEPS[idx]] || STEPS[idx] + '…';
    setBar(idx * sliceWidth);
    // A new step's bar hasn't reported yet; don't show the last one's ETA.
    if (progressEta)  progressEta.textContent  = '';
    if (progressRate) progressRate.textContent = '';
  }

  // High-water mark: the bar never moves backwards, whatever reports next
  // (a new stage's bar starting at 0%, parallel channels interleaving).
  let barPct = 0;
  function setBar(pct) {
    if (!progressBar || pct < barPct) return;
    barPct = pct;
    progressBar.style.width = pct + '%';
    if (progressPct) progressPct.textContent = Math.round(pct) + '%';
  }

  function stepPctToBar(idx, within) { return idx * sliceWidth + within * sliceWidth / 100; }

  // Diarize runs two pyannote stages, each with its own 0-100% bar. Map them
  // onto one slice weighted by measured cost (segmentation ~5% of the time
  // on a 2.5 h CUDA job): 0-10% segmentation, 10-100% speaker embeddings.
  // Returns false for a bar that isn't a diarize stage. `activate` is false
  // for the parallel-mode channel, which runs while Transcribe is still the
  // active step.
  const DIARIZE_STAGES = [
    { key: 'segmentation', from: 0,  span: 10, label: 'Diarizing (1/2: segmentation)…' },
    { key: 'embedding',    from: 10, span: 90, label: 'Diarizing (2/2: speaker embeddings)…' },
  ];
  function diarizeProgress(lo, pct, activate) {
    const stage = DIARIZE_STAGES.find(s => lo.includes(s.key));
    const i = STEPS.indexOf('diarize');
    if (!stage || i < 0) return false;
    if (activate) activateStep(i);
    if (stepLabel && activeIdx === i) stepLabel.textContent = stage.label;
    setBar(stepPctToBar(i, stage.from + pct * stage.span / 100));
    return true;
  }

  function allDone() {
    STEPS.forEach(id => setStepState(id, 'done'));
    setBar(100);
    if (stepLabel)    stepLabel.textContent    = 'Complete';
    if (progressEta)  progressEta.textContent  = '';
    if (progressRate) progressRate.textContent = '';
    if (progressPct)  progressPct.textContent  = '100%';
    if (progressBar)  progressBar.style.boxShadow = 'none';
  }

  function detectPhase(msg) {
    const lo = msg.toLowerCase();
    if (lo.includes('extracting audio') || lo.includes('audio extraction')) { const i = STEPS.indexOf('extract'); if (i>=0) activateStep(i); }
    else if (lo.includes('transcrib') || lo.includes('whisper') || lo.includes('loading model')) activateStep(STEPS.indexOf('transcribe'));
    else if (lo.includes('align') && STEPS.includes('align')) activateStep(STEPS.indexOf('align'));
    else if (lo.includes('diariz') || lo.includes('pyannote') || lo.includes('align')) activateStep(STEPS.indexOf('diarize'));
    else if (lo.includes('wrote') || lo.includes('format') || lo.includes('speaker match')) activateStep(STEPS.indexOf('format'));
    else if (lo.includes('refin') || lo.includes('fix_vocabulary')) { const i = STEPS.indexOf('refine'); if (i>=0) activateStep(i); }
    else if (lo.includes('summariz') || lo.includes('generating')) { const i = STEPS.indexOf('summarize'); if (i>=0) activateStep(i); }
    else if (lo.includes('converting audio') || lo.includes('extracting embedding')) { const i = STEPS.indexOf('enroll'); if (i>=0) activateStep(i); }
  }

  const es = new EventSource(`/transcribe/jobs/${JOB_ID}/stream?after=${page.logAfter}`);

  es.onmessage = function(e) {
    const evt = JSON.parse(e.data);

    if (evt.type === 'log') {
      const line = document.createElement('div');
      line.textContent = evt.message;
      terminal.insertBefore(line, cursor);
      terminal.scrollTop = terminal.scrollHeight;
      detectPhase(evt.message);
      if (evt.message.includes('Model  :')) activateStep(STEPS.indexOf('transcribe'));
    }

    if (evt.type === 'progress') {
      const pct = parsePercent(evt.message), eta = parseETA(evt.message), rate = parseRate(evt.message);
      const lo = evt.message.toLowerCase();
      if (pct !== null && !diarizeProgress(lo, pct, true)) {
        let idx = activeIdx;
        if (lo.includes('extracting audio')) { idx = STEPS.indexOf('extract'); if (idx>=0) activateStep(idx); }
        else if (lo.includes('transcrib')) { idx = STEPS.indexOf('transcribe'); if (idx>=0) activateStep(idx); }
        else if (lo.includes('aligning')) { idx = STEPS.indexOf('align'); if (idx>=0) activateStep(idx); }
        if (idx >= 0) setBar(stepPctToBar(idx, pct));
      }
      if (progressEta  && eta)  progressEta.textContent  = 'ETA ' + eta;
      if (progressRate && rate) progressRate.textContent = rate;
    }

    if (evt.type === 'channel_progress') {
      const pct = parsePercent(evt.message), lo = evt.message.toLowerCase();
      if (evt.channel === 'transcribe' && pct !== null) { const i = STEPS.indexOf('transcribe'); if (i>=0) setBar(stepPctToBar(i, pct)); }
      if (evt.channel === 'diarize' && pct !== null) diarizeProgress(lo, pct, false);
      const eta = parseETA(evt.message), rate = parseRate(evt.message);
      if (progressEta  && eta)  progressEta.textContent  = 'ETA ' + eta;
      if (progressRate && rate) progressRate.textContent = rate;
    }

    if (evt.type === 'status') {
      const map = {
        pending:   '<span class="pill pill-dim">PENDING</span>',
        running:   '<span class="pill pill-cyan">RUNNING</span>',
        completed: '<span class="pill pill-green">COMPLETED</span>',
        failed:    '<span class="pill pill-amber">FAILED</span>',
      };
      if (map[evt.status] && badge) badge.innerHTML = map[evt.status];
    }

    if (evt.type === 'done') {
      cursor.style.display = 'none';
      es.close();
      if (evt.status === 'completed') {
        allDone();
        if (JOURNAL_SLUG) {
          actions.innerHTML = `<a href="/campaigns/${encodeURIComponent(JOURNAL_SLUG)}/journal" class="btn btn-primary">View journal</a><a href="/" class="btn btn-secondary">← Dashboard</a>`;
        } else if (evt.transcript_id) {
          const enrollBtn  = evt.job_type === 'transcription' ? `<a href="/transcribe/jobs/${JOB_ID}/enroll" class="btn btn-secondary">Name speakers</a>` : '';
          const summaryBtn = evt.summary_path ? `<a href="/transcripts/${evt.transcript_id}/summary" class="btn btn-secondary">View Summary</a>` : '';
          actions.innerHTML = `<a href="/transcripts/${evt.transcript_id}" class="btn btn-primary">View transcript</a>${enrollBtn}${summaryBtn}<a href="/" class="btn btn-secondary">← Dashboard</a>`;
        } else if (CAMPAIGN_SLUG) {
          actions.innerHTML = `<a href="/campaigns/${encodeURIComponent(CAMPAIGN_SLUG)}" class="btn btn-primary">Back to campaign</a><a href="/" class="btn btn-secondary">← Dashboard</a>`;
        } else {
          // Every finished job drops the Stop button, link or not.
          actions.innerHTML = `<a href="/" class="btn btn-secondary">← Dashboard</a>`;
        }
      } else if (evt.status === 'failed') {
        if (progressBar) { progressBar.style.background = 'var(--color-signal-rose)'; progressBar.style.boxShadow = 'none'; }
        if (stepLabel) stepLabel.textContent = 'Failed';
        // The error text is set as text, never markup: some job errors carry provider messages.
        actions.innerHTML = `<div id="job-error-box" style="padding:12px 14px;background:#e88b8b15;border:1px solid #e88b8b40;border-radius:4px;font-size:12.5px;color:var(--color-signal-rose);width:100%"></div><a href="/" class="btn btn-secondary">← Dashboard</a>`;
        const box = document.getElementById('job-error-box');
        if (evt.error === 'Cancelled') {
          box.textContent = 'Job was cancelled.';
        } else {
          const label = document.createElement('strong');
          label.textContent = 'Error: ';
          box.appendChild(label);
          box.appendChild(document.createTextNode(evt.error || 'Unknown error'));
        }
      }
    }
  };

  es.onerror = function() { es.close(); };

  // Estimated progress tick
  let lastRealUpdate = Date.now();
  es.addEventListener('message', function() { lastRealUpdate = Date.now(); });
  setInterval(function() {
    if (activeIdx < 0 || Date.now() - lastRealUpdate < 5000) return;
    const cur = parseFloat(progressBar?.style.width || '0') || 0;
    const cap = (activeIdx + 1) * sliceWidth * 0.9;
    if (cur < cap) setBar(Math.min(cur + 1, cap));
  }, 5000);

})();
