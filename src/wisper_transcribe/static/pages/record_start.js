// Discord channel picker on the Record page. Fetches the bot's guilds and
// voice channels (GET /api/record/channels) and fills a guild + channel
// <select> pair, writing into the same guild_id/voice_channel_id form
// fields so the start route and "Save as preset" are unchanged. Raw-ID
// entry stays available as a fallback on any error, or behind a toggle.
(function(){
  var form = document.getElementById('discord-start-form');
  if (!form) return;
  var picker = document.getElementById('discord-picker');
  var statusEl = document.getElementById('discord-picker-status');
  var fields = document.getElementById('discord-picker-fields');
  var guildSel = document.getElementById('discord-guild-select');
  var chanSel = document.getElementById('discord-channel-select');
  var manual = document.getElementById('discord-manual-ids');
  var guildInput = document.getElementById('discord-guild-input');
  var chanInput = document.getElementById('discord-channel-input');
  var toggle = document.getElementById('discord-manual-toggle');
  if (!picker || !fields || !manual) return;

  var defaultGuild = form.dataset.defaultGuild || '';
  var defaultChannel = form.dataset.defaultChannel || '';
  var presets = [];
  try { presets = JSON.parse(form.dataset.presets || '[]') || []; } catch (e) { presets = []; }

  var radios = form.querySelectorAll('input[name="preset_index"]');
  var chosen = null;  // the quick-connect preset picked, until the user changes a field

  // After an error there is no list to go back to, so the toggle hides;
  // when the user chose manual entry it stays, to switch back.
  function showManual(fromError) {
    picker.hidden = true;
    manual.hidden = false;
    if (toggle) toggle.hidden = !!fromError;
  }
  function showPicker() {
    picker.hidden = false;
    manual.hidden = true;
    if (toggle) toggle.hidden = false;
  }
  function syncField(input) {
    // Let the preset-sync script see the new value as if typed.
    input.dispatchEvent(new Event('input', {bubbles: true}));
  }
  // A preset's channel wins over the configured default when both are set,
  // and the picked preset wins over the others for its guild.
  function wanted(guild, field) {
    if (chosen && chosen.guild_id === guild) return chosen.channel_id;
    for (var i = 0; i < presets.length; i++) {
      if (presets[i] && presets[i].guild_id === guild && presets[i].channel_id) {
        return presets[i].channel_id;
      }
    }
    return field;
  }
  function fillChannels(guild, wantChannel) {
    while (chanSel.firstChild) chanSel.removeChild(chanSel.firstChild);
    var channels = (guild && guild.voice_channels) || [];
    channels.forEach(function(c) {
      chanSel.appendChild(new Option(c.name || c.id, c.id));
    });
    if (wantChannel) chanSel.value = wantChannel;
    if (chanSel.value) { chanInput.value = chanSel.value; syncField(chanInput); }
  }
  function fillGuilds(guilds) {
    while (guildSel.firstChild) guildSel.removeChild(guildSel.firstChild);
    guilds.forEach(function(g) {
      guildSel.appendChild(new Option(g.name || g.id, g.id));
    });
    if (chosen) {
      applyPreset();
      return;
    }
    if (defaultGuild) guildSel.value = defaultGuild;
    var selected = guilds.find(function(g) { return g.id === guildSel.value; }) || guilds[0];
    if (selected) {
      guildSel.value = selected.id;
      guildInput.value = selected.id;
      syncField(guildInput);
      fillChannels(selected, wanted(selected.id, defaultChannel));
    }
  }
  function clearPreset() {
    chosen = null;
    radios.forEach(function(r) { r.checked = false; });
  }
  // Fill the form fields from the picked preset and show it in the picker.
  // A guild or channel the bot can't list still records by ID, so the ID
  // fields are shown instead of a list that would name another channel.
  function applyPreset() {
    var preset = chosen;
    guildInput.value = preset.guild_id || '';
    chanInput.value = preset.channel_id || '';
    var guilds = guildSel._guilds;
    if (guilds) {
      var g = guilds.filter(function(x) { return x.id === preset.guild_id; })[0];
      var listed = g && (g.voice_channels || []).some(function(c) { return c.id === preset.channel_id; });
      if (listed) {
        guildSel.value = g.id;
        fillChannels(g, preset.channel_id);
      } else {
        showManual(false);
        if (toggle) toggle.textContent = 'Show channel list';
      }
    }
    syncField(guildInput);
    syncField(chanInput);
  }
  radios.forEach(function(r) {
    r.addEventListener('change', function() {
      chosen = presets[Number(r.value)] || null;
      if (chosen) applyPreset();
    });
  });
  // Typing an ID by hand leaves the preset; syncField's events aren't trusted.
  [guildInput, chanInput].forEach(function(input) {
    input.addEventListener('input', function(e) { if (e.isTrusted) clearPreset(); });
  });
  guildSel.addEventListener('change', function() {
    clearPreset();
    guildInput.value = guildSel.value;
    syncField(guildInput);
    var g = (guildSel._guilds || []).filter(function(x) { return x.id === guildSel.value; })[0];
    fillChannels(g || { voice_channels: [] }, wanted(guildSel.value, defaultChannel));
  });
  chanSel.addEventListener('change', function() {
    clearPreset();
    chanInput.value = chanSel.value;
    syncField(chanInput);
  });
  if (toggle) {
    toggle.addEventListener('click', function() {
      if (manual.hidden) { showManual(false); toggle.textContent = 'Show channel list'; }
      else {
        showPicker();
        toggle.textContent = 'Enter IDs manually';
        // The list decides again, so the fields must match what it shows.
        if (guildSel.value) guildInput.value = guildSel.value;
        if (chanSel.value) chanInput.value = chanSel.value;
        if (chosen && (chosen.guild_id !== guildInput.value || chosen.channel_id !== chanInput.value)) clearPreset();
        syncField(guildInput);
        syncField(chanInput);
      }
    });
  }

  fetch('/api/record/channels')
    .then(function(r) { return r.json(); })
    .then(function(data) {
      if (data.error === 'no_token') {
        statusEl.textContent = 'No bot token — set one on the Config page, or enter IDs manually.';
        showManual(true);
        return;
      }
      if (data.error === 'invalid_token') {
        statusEl.textContent = 'Discord rejected the bot token — check it on the Config page.';
        showManual(true);
        return;
      }
      if (data.error || !data.guilds || !data.guilds.length) {
        statusEl.textContent = 'Couldn\'t load channels — enter IDs manually.';
        showManual(true);
        return;
      }
      guildSel._guilds = data.guilds;
      fields.hidden = false;
      showPicker();
      fillGuilds(data.guilds);
    })
    .catch(function() {
      statusEl.textContent = 'Couldn\'t load channels — enter IDs manually.';
      showManual(true);
    });
})();

// Sync guild/channel from start form into the preset hidden fields
(function(){
  function sync() {
    var g = document.querySelector('input[name="guild_id"]');
    var c = document.querySelector('input[name="voice_channel_id"]');
    var pg = document.getElementById('preset-guild');
    var pc = document.getElementById('preset-channel');
    if (g && pg) pg.value = g.value;
    if (c && pc) pc.value = c.value;
  }
  document.addEventListener('input', sync);
  sync();
})();
