# Common Scenarios

## New player joins mid-campaign

They'll appear as `Unknown Speaker N` in the output. Fix and enroll them:

```bash
wisper fix session05.md --speaker "Unknown Speaker 1" --name "Frank"
wisper enroll "Frank" --audio session05.mp3 --segment "5:00-6:30"
```

Future sessions will recognize Frank automatically.

---

## Speaker sounds different (sick, new mic, remote)

Re-enroll with recent audio to blend it into their profile:

```bash
wisper enroll "Alice" --audio session08.mp3 --update
```

The `--update` flag averages the new sample with the existing profile using an exponential moving average, making recognition more robust over time.

---

## Player absent from a session

No problem — their profile is simply ignored for that file. Unused profiles never cause errors.

---

## Same unknown guest across several sessions

Put the sessions in a campaign and run **Re-match speakers** on the Campaign page (or `wisper campaigns relabel <slug>`). A voice that isn't enrolled but shows up in two or more sessions gets one shared name, `Recurring Speaker N`, in all of them. Name them in any one session's speaker wizard; the other sessions are renamed automatically.

---

## Re-enrolling after the speaker-model upgrade

Voice profiles enrolled before the switch to `speaker-diarization-community-1` came from a different embedding model and can't be compared with new sessions. They are skipped during matching (the job log names them), and the **Speakers** page marks them **NEEDS RE-ENROLL**.

Re-enroll each one by naming them again, which replaces the old voice data:

- **Web:** open a transcript they appear in, click **Name speakers**, and pick their existing name.
- **CLI:** `wisper enroll "Alice" --audio session08.mp3 --update`

Enrolling from a long session gives a better profile than from a short clip.

---

## Wrong automatic match

```bash
wisper fix session03.md --speaker "Alice" --name "Diana"
```

---

## Re-run a session with a different model

1. Change the model in **Config**.
2. Open the session's transcript page and click **Re-transcribe**.

The rerun reuses the session's speaker counts, language, and post-processing choices, and takes the model, device, VAD, and word alignment from the current config. The transcript is replaced in place and keeps its name and campaign place. Speaker names you set by hand are reset.

---

## Improve transcription accuracy for character names and locations

Pass a custom word list to boost recognition of proper nouns Whisper doesn't know:

```bash
wisper transcribe session01.mp3 --vocab-file characters.txt
```

`characters.txt` — one word per line, `#` comments ignored:
```
# Glass Cannon characters
Kyra
Golarion
Zeldris
Korvosa
```

Better, keep them with the campaign: on the Campaign page, put names and places in the **Vocabulary** box and each player's character in their **Character** field. Every transcription in that campaign, its live preview, and Refine use them.

To apply terms to every transcription in any campaign, save them to config (or the Config page's vocabulary field):

```bash
wisper config set hotwords "Kyra, Golarion, Zeldris, Korvosa"
```

All sources are combined: `--vocab-file` terms, then the campaign's, then the config list. Duplicates keep the first spelling.

---

## Checking word alignment on your own audio

Forced alignment re-times each word before it's given to a speaker. To see what it changes on one of your recordings, run the measurement script on a short excerpt with crosstalk (output goes to `alignment-eval/`, which is gitignored):

```bash
python scripts/alignment_eval.py run session.mp3 --start 1800 --duration 180 --out alignment-eval/s1
python scripts/alignment_eval.py audit alignment-eval/s1   # re-listens to words moved >1 s
python scripts/alignment_eval.py sheet alignment-eval/s1   # blind labelling sheet
# listen to alignment-eval/s1/clip.wav and fill correct_speaker in sheet.csv
python scripts/alignment_eval.py score alignment-eval/*/
```

`run` prints an automatic proxy for each variant (Whisper vs aligned timing, smoothing on/off, regular vs exclusive diarization). `score` reports how often each variant gave the words around speaker changes to the right person, according to your labels.

The sheet lists rows marked `discriminating` first: those are the words where the variants disagree, and they decide the result. The proxy is only a sanity check; trust the labels. Live-table recordings are the best test audio, since edited podcasts have little timing drift to fix.

---

## Measuring live per-speaker labeling offline

On an input set to **Detect voices**, the live preview names speakers by embedding each committed utterance, assigning it to a per-session voice pool (cosine against running-mean centroids), and matching pool voices to enrolled profiles. `scripts/live_diarization_eval.py` replays a recorded transcript in live-sized utterances through that same pool and scores it against the transcript's final pyannote pass (output goes to `live-diarization-eval/`, which is gitignored). Its default threshold is the one the live preview ships with:

```bash
python scripts/live_diarization_eval.py run <transcript-id-or-stem>
python scripts/live_diarization_eval.py run <stem> --threshold 0.45 --out live-diarization-eval/<stem>-45
python scripts/live_diarization_eval.py score live-diarization-eval/*/
```

`run` cuts each ground-truth turn into utterances no longer than the live loop's 15 s force-cut, times `extract_embedding` on each, and reports per-utterance latency (mean/p50/p95/max), label accuracy as the fraction of utterance-seconds a pool voice explains under the best one-to-one voice-to-speaker mapping, the pool's voice count vs the true speaker count, and how often an utterance spans two speakers. With enrolled profiles it also reports name accuracy against the transcript's final `speaker_map`. `score` compares thresholds in one table. Run it before changing the live thresholds in `web/live_speakers.py`; the post-session pass stays the authoritative transcript.

---

## Finding a moment across sessions

"When did we first meet the Baron?" Type it into the search box at the top of the sidebar (or run `wisper search "Baron"`). Results come grouped by session, best match first, each with the speaker, timestamp, and the matching line; clicking one opens the transcript at that line with the words highlighted.

- Narrow it down with the campaign, speaker, and transcripts-or-summaries filters (`--campaign`, `--speaker`, `--kind` on the CLI).
- Put a phrase in `"double quotes"`; end a word with `*` for anything that starts with it (`Barov*` finds Barovia and Barovian).
- Edits you make in Obsidian are picked up automatically. If search ever looks out of date, `wisper db reindex` rebuilds it from the files.

---

## Free up disk space used by older transcripts

Older uploads keep the whole original file (often a video), and older recordings keep several copies of their audio. The server reminds you once, on the start that upgrades the database, when there is something to trim or existing sessions to move into their campaign folders.

1. Stop the web server.
2. Run `wisper storage trim` and review the list. Nothing is changed.
3. Run `wisper storage trim --apply`.

Each session moves into its campaign's folder with its summary, speaker data, clips, and audio, each transcript keeps one compact `<name>.flac`, and each recording keeps its combined track (`combined.flac`, or a legacy `combined.wav`, which `wisper storage trim --apply` converts). See [cli-reference.md](cli-reference.md#wisper-storage).

---

## A transcript was renamed or deleted outside wisper

wisper keeps a record of every transcript in the transcripts folder. If a file vanishes (deleted or renamed in Finder or Obsidian, a sync that hasn't finished, a drive that isn't connected), its campaign entry stays in place and shows **MISSING** instead of being dropped.

- **It comes back** (sync finishes, drive reconnected): nothing to do; the flag clears the next time you open the Campaign or Transcripts page.
- **It was renamed:** see "I renamed a transcript outside wisper" below. The session keeps its place in the episode order, its journal entry, and its speaker names. Renaming only the capitalization (e.g. `session 1` → `Session 1`) is picked up automatically on macOS and Windows.
- **It's really gone:** remove it from the campaign with ✕. If it had been folded into the journal, the journal is marked as needing a rebuild.

`wisper transcripts list` shows missing entries too.

---

## I renamed a transcript outside wisper

Rename it in Explorer, Finder, or Obsidian. On the next start (or when you open the Transcripts page), wisper recognises the file by its size and modified time, gives the transcript its new name, and renames its summary, speaker clips, backup, and audio to match. It keeps its campaign place, journal entry, and speaker names.

If wisper can't be sure (you also edited the file, or two files look alike), the old name appears under **Needs attention** on the Transcripts page. Choose the new name in its **Relink** dropdown; relinking renames the other files for you. If a file with the new name already exists, that one keeps its old name and you're told so.

---

## Keep a campaign in my Obsidian vault

To keep a campaign's transcripts next to your own notes, give the campaign a folder in your vault. wisper writes only into one subfolder there (`Transcripts` unless you choose another name) and never reads or changes your notes.

1. On the Campaign page, click **Change folder**, then **Browse…** and pick the campaign's folder in the vault. Browse opens your system's folder window, so it works only in a browser on the computer running wisper.
2. From another device, or in Docker, allow the vault once (`wisper config set campaign_roots "D:\Obsidian\Vault"`); **Change folder** then shows it as a folder tree: expand to the campaign's folder (or type a new folder's name), select it, and click **Use selected folder**. The New campaign dialog has a box to go straight there. From the CLI: `wisper campaigns set-folder <slug> "D:\Obsidian\Vault\TTRPG\My Game"`.

The campaign's sessions, summaries, journal, combined summary, and recaps move into the subfolder; files are copied and checked before the originals are deleted, so a vault on another drive works. Only Markdown goes in the vault: each session's audio, speaker data, speaker clips, and `.md.bak` backup go to wisper's data folder instead (`transcript-files/<id>/`), so the vault doesn't sync them. Back up wisper's data folder as well as the vault.

If the vault isn't available (a drive unplugged, a sync app offline), the campaign shows **Unavailable**: its sessions aren't flagged missing and nothing is moved or recreated until it's back. **Move back to the transcripts folder** on the same page (or `set-folder <slug> --clear`) undoes it.

---

## I moved a session to another campaign's folder in Obsidian

Drag the session's `.md` (and its summary, speaker data, clips, and audio) from one campaign's folder to another's in Obsidian, or out to the transcripts root. On the next start or page load, wisper recognises the files by size and modified time, moves the session into that campaign (or out of all of them), keeps its place in the folder it stayed in, and brings its companion files along. Its journal entry is dropped and the old campaign's journal is marked for a rebuild.

A `.md` you copy or drop into a campaign folder becomes a session of that campaign, exactly as one in the root belongs to no campaign.

---

## A session's files didn't all move

Moving a session between campaigns, or renaming it, moves its `.md` and every registered companion (summary, speaker data, excerpt clips, audio, backup) together. If one of those files is open in another program — Obsidian, a player, Explorer, a sync client — Windows won't let it move. The `.md` is the exception: if it can't move, the whole move is undone, and nothing changes.

When only a companion is left behind, the session still works everywhere: it reads as **misplaced** under **Needs attention** on the Transcripts page, because a file isn't in the session's folder. Close the program holding it and click **Move files** for that session (or run `wisper storage trim --apply`) to finish the move. The file keeps its registered name and is found wherever it is in the meantime.

A move or rename is refused while a job is pending or running for the session, its campaign, or a recording of it; finish or cancel the job and try again. The clash prompt (when a name is already taken) offers **Overwrite** only for a session wisper owns; a file it doesn't own can only be kept as a new copy. The old session is deleted only once the new one is in place. If wisper stops halfway, the old one may show as `<name> (being overwritten)`: the next start gives it its name back, or leaves it for you to delete if the new session has that name.

---

## Renaming a campaign says the folder is busy

Renaming a campaign changes its display name, its page URL, its folder on disk, and its journal file. If a file in the folder is open in another program, Windows won't let the folder move, so the rename stays pending: the name and folder are unchanged, and the Campaign's **Needs attention** entry on the Transcripts page offers **Retry**. Close the program holding the file and Retry; `wisper campaigns show` reports the pending rename in the meantime.

If both the old and the new folder are gone from the transcripts folder (you moved or deleted it outside wisper), the entry offers **Finish without folder**: the new name and folder are committed in the database and the folder is made on the next write.

---

## I renamed or deleted a campaign folder outside wisper

wisper owns a campaign's folder only when it claimed it. Renaming the folder in Finder or Obsidian doesn't rename the campaign: the campaign's folder reads as missing under **Needs attention**, offering **Recreate folder**, or rename the campaign to match the folder you made. Deleting the folder is never recreated silently.

---

## A recording stopped unexpectedly

If wisper crashes or the machine loses power mid-session, the recording shows **FAILED** after the restart, but everything captured up to the last minute is still on disk. Open the recording and click **Recover recording** (or run `wisper record recover <recording_id>` while `wisper server` runs). The saved pieces are joined into one file, the recording becomes **COMPLETED**, and **Transcribe** works as usual. Expect up to the final minute to be missing.

---

## Starting the campaign journal over

- **Rebuild journal** (web) or `wisper campaigns journal <slug> --rebuild` re-folds every session's existing summary: one LLM call per session, and your edits to summaries are kept.
- **Rebuild from transcripts** / `--rebuild --resummarize` re-summarizes every session first (two calls per session). Use it after switching LLM model or when the summaries are poor.
- Deleting the journal file (`<campaign folder> Journal.md`, in the campaign's folder in the transcripts folder) also starts over: every summarized session becomes pending again. Editing it by hand is fine; later folds build on your version.

---

## Recording playback is noisy

A recording's transcript plays a denoised copy (see `denoise_playback` / `denoise_filter` in [configuration.md](configuration.md)). The default filter suits steady room noise: fans, HVAC, and the low rumble a desk mic picks up.

- **Still too noisy:** raise `nr` in `denoise_filter` (e.g. `afftdn=nr=24`), then delete that recording's `recordings/<id>/listen.flac` so it's re-made on the next play.
- **Voices sound watery or thin:** lower `nr` (e.g. 12), or lower the high-pass (`highpass=f=70`).
- **Mains hum (a steady 50/60 Hz tone):** add notch filters before `afftdn`, e.g. `highpass=f=90,bandreject=f=120:w=10,bandreject=f=180:w=10,afftdn=nr=18:nf=-40:tn=1`.
- **Chatter, keyboard, or other changing noise:** ffmpeg's filters only handle steady noise. [DeepFilterNet](https://github.com/Rikorose/DeepFilterNet) (a neural denoiser on PyTorch, which wisper already installs) handles these much better. It isn't bundled; run it by hand on `combined.flac` and save the result as that recording's `listen.flac`.

The transcript itself is never affected: transcription and speaker matching read the original audio.

---

## Known Limitations

- **Only the first audio track of an uploaded file is transcribed and kept.** To use a different track, export it from the original and upload that.
- **One recording at a time.** Starting a Discord or local recording while either kind is active is rejected.
- **One voice channel per Discord session.** No multi-guild or multi-channel recording.
- **Discord recording needs Java.** Discord encrypts voice end-to-end (DAVE); the Java JDA + JDAVE sidecar decrypts it, since no stable Python library supports DAVE receive. It doesn't run on native Windows; use Docker or WSL.
- **The live preview is a draft.** On a local session, lines are labelled "You" or "Other" by comparing mic and system-audio volume (an enrolled voice on system audio can show its name); on Discord, each line goes to the user loudest during it, so crosstalk can mislabel a line. The diarized transcript from **Transcribe** is the real one. On CPU-only machines, use `base` or `small` so the preview keeps up.
- **Local recording starts about a quarter second late.** Each track buffers 0.25 s before it's written, so a moment when the computer is busy doesn't leave tiny gaps or clicks. The buffer's last fraction of a second is written when you stop. With `wisper server --debug`, the log file in `logs/` gets a capture-health line every minute, and every session logs one summary line when it stops. A non-zero `discontinuities` count means Windows dropped samples.
- **Live preview waits for other jobs.** Jobs run one at a time, so a job already running when a session starts delays the preview until it finishes.
- **Word alignment needs a GPU by default.** On CPU-only machines `forced_alignment = auto` leaves it off because it's slow there (`scripts/alignment_eval.py` measures it on your machine); set it to `true` to use it anyway. It supports 11 languages (English, Chinese, Cantonese, French, German, Italian, Japanese, Korean, Portuguese, Russian, Spanish); others keep Whisper's word timing. It can't split words when two people talk at once.
- **Cancelling is best-effort.** With **Run GPU work in a separate process** on (default), a cancelled transcription, enroll, or relabel job terminates the model worker at once and frees the GPU. With it off, or for the CLI and live recording, a cancelled job stops at its next progress update and the GPU may finish its current batch first.
- **Search highlighting is approximate.** Matching understands word forms ("fights" finds "fight"), but the highlighter only guesses at them, so occasionally a result shows no highlighted word.
- **One way of running per data folder on Mac/Windows.** Don't run the native CLI or server against a data folder that a Docker Desktop container is using at the same time; wisper refuses the second one (see [docker.md](docker.md#one-way-of-running-at-a-time)).
- **No web authentication.** `wisper server` binds `127.0.0.1` by default. With `--host 0.0.0.0`, anyone who can reach the port has full control, including recording — see the [trust model](web-ui.md#trust-model).
- **Your own domain name needs a setting.** Behind a reverse proxy, every page answers "This address isn't one wisper answers to" until the name is in [`WISPER_ALLOWED_HOSTS`](configuration.md).
