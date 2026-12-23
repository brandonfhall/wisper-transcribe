# Manual Test Plan — Live Recording

Real-device and browser checks that unit tests can't cover. Everything here is
already covered by `pytest`; this list confirms it behaves on real hardware and
in a real browser.

Daily use already covers the basic local session (capture, live You/Other
preview, your name on mic lines, Transcribe hand-off), the campaign journal, combined
summaries and recaps, recording deletes, and Stop freeing the GPU on Windows.
What's left are the paths everyday use doesn't hit.

When a box fails, note: expected vs. actual, the server log at that moment, and
OS + GPU/CPU.

---

## 0. Setup

```powershell
$env:WISPER_DEBUG=1; .venv\Scripts\wisper server
```

Run with `WISPER_DEBUG=1` so a debug log exists if the missing-transcript bug
(see 3a) recurs. Open `http://localhost:8080/record`.

---

## 1. Local recording

### 1a. Switching devices mid-session

Needs two inputs, e.g. built-in mic + a USB mic or headset; on macOS,
BlackHole for system audio.

- [ ] Start a session on mic A. Mid-session, pick mic B in the active panel's
      **Switch** selects and press **Switch**: the status line says
      "Switched." and the session keeps recording (no new recording in
      `/recordings`).
- [ ] Speak on mic B: the mic level meter moves and the live ticker keeps
      producing lines. Changing only the system track leaves the mic track
      untouched (no gap in it).
- [ ] Pressing **Switch** without changing a select says "Pick a different
      device first." and does nothing.
- [ ] Unplug mic A mid-session: the session goes **DEGRADED**. Switch the mic
      to another device: it returns to recording. If instead you switch only
      the *system* track, it stays degraded.
- [ ] After stop, `combined.flac` plays through the switch with a short gap at
      most, and the transcript covers speech from both mics.

### 1b. Live ticker edge cases

- [ ] Rename a speaker profile to `<b>Ann</b>` and record with it bound: the
      live ticker shows the name as literal text `<b>Ann</b>`, not bold.
- [ ] Reloading `/record` mid-session puts earlier markers back into the
      ticker, between the lines spoken before and after each one.
- [ ] Starting a Discord recording while a local session is active is rejected.
- [ ] Levels read on the 0–100 scale: silence near 0, normal speech roughly
      40–70. Moving the slider moves the rose marker on both gauges, and a
      reload mid-session keeps the slider where you left it.

### 1c. Live speaker names

Needs at least two enrolled profiles, ideally in the recording's campaign.

- [ ] Play a call or video where an enrolled speaker talks. Within a few lines
      their system-audio lines show their name instead of "Other".
- [ ] A voice nobody enrolled stays "Other".
- [ ] Set the mic to **Detect voices** and have two enrolled people talk around
      it: each one's lines show their own name, and a guest shows "Other".
- [ ] Pin a person to each input: every line shows the pinned name for its
      input, and the server log shows no speaker-model load.
- [ ] The next session starts with the same **Who's on it** choices.
- [ ] Start a session with a campaign whose roster leaves that speaker out:
      their lines stay "Other".
- [ ] With no enrolled profiles at all, the session behaves as before and the
      server log shows no speaker-model load.
- [ ] With `hotwords` set, the live preview spells those names as Transcribe
      does, and the session starts normally.

---

## 2. Discord channel picker

- [ ] With a bot token set, the Record page's Discord form shows a **Guild**
      select, then a **Voice channel** select filtered to that guild. Starting
      a recording uses the chosen channel.
- [ ] A preset or the configured default guild/channel is pre-selected.
- [ ] **Enter IDs manually** shows the raw ID fields; **Show channel list**
      switches back.
- [ ] Remove the bot token (or set a wrong one): the form says so and shows the
      raw ID fields, with no way to the (empty) list. Save-as-preset still
      picks up typed IDs.

### 2a. Discord live preview

- [ ] With 2+ people talking, lines appear on the Record page's ticker and the
      recording's page, each named after the speaker: a bound user by profile
      name, an unbound one as **Speaker N** (same number all session).
- [ ] The Record page shows the **Noise floor** slider (no mic/system meters).
      Raising it high stops new lines; lowering it brings them back.
- [ ] Stop the session from Discord's side (kick the bot): the live job ends
      on its own and the draft stays on the recording's page.
- [ ] Start a Discord session while another job runs: the Record page shows the
      busy-queue notice and the preview starts when that job finishes.

---

## 3. Cross-feature

### 3a. Missing transcript file (unresolved — watch for it)

A local-recording Transcribe job once reported COMPLETED ("Wrote `<id>.md`")
but the file never existed on disk. It could not be root-caused afterwards.

- [ ] If it recurs, **don't restart the server**. Save the job's log from its
      job page and the `WISPER_DEBUG` log first.

### 3b. Live transcript on a busy queue

- [ ] Start a long job (e.g. **Rebuild journal**, or a long transcription).
- [ ] Start a local session while it runs. The Record page shows an amber
      "another job is already running" notice.
- [ ] Stop before the other job finishes. The live-transcript job shows
      **FAILED** ("job queue was busy for the whole session"), not COMPLETED.
