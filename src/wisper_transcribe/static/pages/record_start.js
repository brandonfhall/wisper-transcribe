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
  // A preset's channel wins over the configured default when both are set.
  function wanted(guild, field) {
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
    if (defaultGuild) guildSel.value = defaultGuild;
    var selected = guilds.find(function(g) { return g.id === guildSel.value; }) || guilds[0];
    if (selected) {
      guildSel.value = selected.id;
      guildInput.value = selected.id;
      syncField(guildInput);
      fillChannels(selected, wanted(selected.id, defaultChannel));
    }
  }
  guildSel.addEventListener('change', function() {
    guildInput.value = guildSel.value;
    syncField(guildInput);
    var g = (guildSel._guilds || []).filter(function(x) { return x.id === guildSel.value; })[0];
    fillChannels(g || { voice_channels: [] }, wanted(guildSel.value, defaultChannel));
  });
  chanSel.addEventListener('change', function() {
    chanInput.value = chanSel.value;
    syncField(chanInput);
  });
  if (toggle) {
    toggle.addEventListener('click', function() {
      if (manual.hidden) { showManual(false); toggle.textContent = 'Show channel list'; }
      else { showPicker(); toggle.textContent = 'Enter IDs manually'; }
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
