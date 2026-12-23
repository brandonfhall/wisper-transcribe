# CLI Reference

## Quick Start: Enrolling Speakers

### First session — enroll your players

Run this the first time to name the speakers interactively:

```bash
wisper transcribe session01.mp3 --enroll-speakers --num-speakers 6
```

wisper will transcribe, detect speakers, then prompt you for each one:

```
────────────────────────────────────────────────────────────
  Input  : session01.mp3
  Output : session01.md
  Model  : large-v3-turbo (cuda, float16)
────────────────────────────────────────────────────────────
  Transcribing: 100%|████████| 4823/4823s

  Found 6 speaker(s). Let's name them.

  Speaker 1 of 6 (heard at 00:00:12):
    "Welcome back everyone. Last session you had just entered the ruins..."
  Who is this? Alice
  Role (DM/Player/Guest, optional): DM
  Notes (optional):

  Speaker 2 of 6 (heard at 00:00:18):
    "Right, I want to check for traps before we go further in."
  Who is this? Bob
  Role (DM/Player/Guest, optional): Player
  ...

  Enrolled 6 speakers.
  Wrote session01.md
```

Add `--play-audio` to hear a short clip of each speaker before naming them. If you already have enrolled profiles, the prompt shows a numbered list so you can select by number instead of retyping:

```
  Speaker 1 of 6 (heard at 00:00:12):
    "Welcome back everyone..."
  [playing audio excerpt...]
  Existing speakers:
    1. Alice (DM) — 89% ★
    2. Charlie (Player) — 71%
    3. Bob (Player) — 43%
  Enter a number to select, or type a new name.
  Who is this? (or 'r' to replay): 1
  Using existing profile for Alice.
  Add this episode's audio to improve future recognition of Alice? [y/N]:
```

Entering `r` replays the clip. Entering a number reuses an existing profile. Profiles are ranked by voice similarity — `★` marks any match above the confidence threshold.

### All future sessions — fully automatic

```bash
wisper transcribe session02.mp3 --num-speakers 6
```

```
────────────────────────────────────────────────────────────
  Input  : session02.mp3
  Output : session02.md
  Model  : large-v3-turbo (cuda, float16)
────────────────────────────────────────────────────────────
  Transcribing: 100%|████████| 4901/4901s
  Speaker matches:
    SPEAKER_00 → Alice
    SPEAKER_01 → Bob
    SPEAKER_02 → Charlie
  Wrote session02.md
```

### Process a whole folder at once

```bash
wisper transcribe ./recordings/ --num-speakers 6
```

```
Processing folder: recordings/
Folder Progress:  75%|████████        | 9/12 [14:23<04:51]
Processing session10.mp3

Done. 11 transcribed, 1 skipped, 0 errors.
```

---

## Commands

### `wisper setup`

Guided first-run wizard. Run this once after installation:

```bash
wisper setup
```

Checks ffmpeg, detects your GPU (CUDA/MPS/CPU), prompts for your HuggingFace token, and pre-downloads the pyannote diarization model (~30 MB, cached permanently). Whisper models download on first transcription. When forced alignment will be on for your device (see `forced_alignment`), it also pre-downloads the word alignment model (~1.7 GB).

---

### `wisper transcribe`

```
wisper transcribe <path>

  path                     Audio or video file, or folder of files
                           Audio: mp3 wav m4a m4b flac ogg
                           Video: mp4 mkv mov avi webm m4v flv ts mts m2ts
                           (video: first audio track extracted automatically)

  -o, --output DIR         Output directory (default: same as input)
  -m, --model SIZE         tiny / base / small / medium / large-v3 / large-v3-turbo
                           (default: from config — `model` key, itself defaulting
                           to large-v3-turbo. An explicit --model always wins over
                           config, even if it happens to match config's own value.)
  -l, --language LANG      Language code, e.g. en, fr, de
                           (default: from config — `language` key, itself
                           defaulting to en). Use 'auto' to detect automatically —
                           this is a distinct explicit marker, not the "unset" default.
  --device auto|cpu|cuda|mps  Compute device (default: auto-detect; mps = Apple Silicon GPU)
  -n, --num-speakers INT   Expected speaker count — improves accuracy. Pinning this
                           suppresses the min/max-speakers config fallback below.
  --min-speakers INT       Minimum speaker count (default: from config —
                           `min_speakers` key — when neither this, --max-speakers,
                           nor --num-speakers is passed)
  --max-speakers INT       Maximum speaker count (default: from config —
                           `max_speakers` key — same fallback rule as above)
  --enroll-speakers        Interactively name speakers (use on first run)
  --play-audio             Play each speaker's sample clip during enrollment
  --no-diarize             Skip speaker detection (single-speaker output)
  --timestamps             Include timestamps
  --no-timestamps          Omit timestamps
                           (default: from config — `timestamps` key, itself
                           defaulting to on, when neither flag is passed)
  --compute-type TYPE      CTranslate2 dtype: auto|float16|int8_float16|int8|float32
                           (default: auto → float16 on CUDA, int8 on CPU)
  --vad / --no-vad         Voice activity detection — skips silence before transcription
                           (default: from config, on; improves speed and accuracy on
                           audio with pauses)
  --forced-align / --no-forced-align
                           Re-time words against the audio before speaker assignment
                           (default: from config; auto = on when diarizing on a GPU)
  --vocab-file FILE        Text file of custom words/names (one per line) to boost accuracy.
                           Useful for character names, locations, and game-specific terms
                           that Whisper might not recognize (e.g. "Kyra", "Golarion").
                           Lines starting with # are ignored.
                           Added to the campaign's vocabulary (with --campaign) and
                           the hotwords stored in config.
  --initial-prompt TEXT    Text prepended as prior context to guide transcription style
                           and vocabulary. Alternative to --vocab-file for short hints.
  --overwrite              Re-process files that already have output. Without it an existing
                           transcript is skipped ("already processed (in campaign 'x')"); with it
                           the transcript keeps its campaign place, and a folded journal is
                           marked as needing a rebuild. The old session's audio
                           is unlinked but stays on disk. With --campaign, replaces a same-named
                           session in the campaign's folder, keeping its identity.
  --keep-both              With --campaign: a name already in the campaign writes this run as a
                           new copy named after the run's start time, e.g.
                           `Session 3 (2026-10-05 0142)` (a second clash adds ` (2)`).
  --workers INT            Parallel workers for folder processing — CPU only;
                           clamped to 1 on GPU (default: 1)
  --campaign SLUG          Write into the campaign's folder and use its roster. Run
                           `wisper campaigns list` for slugs. With no -o, or with -o naming the
                           transcripts folder, the transcript is written into the campaign's
                           folder; with -o elsewhere it is a roster filter only and the file
                           beside the input isn't tracked. A name already in the campaign is
                           refused unless --keep-both or --overwrite is given.
  --verbose                Show detailed progress; surfaces ML library log output
                           (pyannote, faster-whisper) on the console at DEBUG level
  --debug                  Write a full timestamped log to ./logs/wisper_<timestamp>.log
                           (status messages + Python logging at DEBUG level)
```

---

### `wisper enroll`

Add a speaker from a clean reference clip (e.g. an interview or isolated recording):

```bash
wisper enroll "Alice" --audio alice_intro.mp3
wisper enroll "Alice" --audio session01.mp3 --segment "0:30-1:15"
wisper enroll "Alice" --audio session08.mp3 --update   # blend with existing profile
wisper enroll "Alice" --audio alice_intro.mp3 --notes "DM, usually on mic 2"
```

```
Options:
  --audio PATH       Audio file to extract the voice from (required)
  --segment TEXT     Time range to use, e.g. "0:30-1:15"
  --notes TEXT       Free-text notes stored with the speaker profile
  --update           Average with the existing embedding instead of replacing it
```

`--update` on a profile enrolled with the older speaker model replaces its embedding instead of averaging, since the two can't be mixed.

---

### `wisper speakers`

```bash
wisper speakers list                    # show all enrolled profiles
wisper speakers remove "Alice"          # delete a profile
wisper speakers rename "Alice" "Alicia" # rename a profile (campaign roles and Discord bindings follow)
wisper speakers doctor                  # report likely duplicates, old-model and placeholder-named profiles
wisper speakers reset                   # delete ALL profiles and embeddings (with confirmation)
wisper speakers test session03.mp3                         # preview match results without writing output
wisper speakers test session03.mp3 --campaign d-d-mondays  # restrict to campaign roster
```

`speakers doctor` only reports; it never changes profiles. It lists pairs of profiles whose voices score above 0.95 similarity (probably one person enrolled twice), profiles from an older speaker model or with no voice sample (never matched until re-enrolled), and profiles named like a placeholder (`SPEAKER_03`, `Unknown Speaker 2`).

`speakers test` prints each label's similarity score, or for an unmatched label the closest profile and its score (e.g. `SPEAKER_03 → Unknown Speaker 1 (closest: Ben 0.48)`). Use it to tune `similarity_threshold`.

---

### `wisper campaigns`

Campaigns let you track multiple games with separate player rosters. Speaker voice embeddings stay global — adding a player to a second campaign reuses their existing voice profile with no re-enrollment required.

```bash
wisper campaigns list                                    # show all campaigns
wisper campaigns create "D&D Mondays"                   # create a campaign and its folder (prints the slug and folder)
wisper campaigns show d-d-mondays                       # roster table with the folder and its state
wisper campaigns rename d-d-mondays "D&D Tuesdays"     # rename the display name, slug, folder, and journal file
wisper campaigns set-folder d-d-mondays "C:\Vault\TTRPG\D&D Mondays"  # keep its files in <that folder>\Transcripts
wisper campaigns set-folder d-d-mondays "C:\Vault\TTRPG\D&D Mondays" --subfolder "Session logs"
wisper campaigns set-folder d-d-mondays --clear         # move it back into the transcripts folder
wisper campaigns add-member d-d-mondays alice --role DM # add a player (must be enrolled)
wisper campaigns add-member d-d-mondays bob --role Player --character "Theron"
wisper campaigns remove-member d-d-mondays charlie      # remove from roster only (keeps voice profile)
wisper campaigns delete d-d-mondays                     # delete campaign, move its sessions to the output root (with confirmation)
wisper campaigns delete d-d-mondays --delete-transcripts  # also delete its transcripts, their files, and its journal
wisper campaigns reorder d-d-mondays s02 --up           # move a session one position earlier
wisper campaigns reorder d-d-mondays s02 --down         # move a session one position later
wisper campaigns reorder d-d-mondays --set "s01,s02,s03" # replace the whole order in one shot
```

`delete` exits 1 and prints the sessions when any of them can't be deleted or moved (a file open in another program, or a drive that isn't available): the campaign is kept with what's left. Without `--delete-transcripts` the campaign's journal, combined summary, and recaps and its folder stay on disk; creating a campaign of that name again re-claims them.

`rename` changes the display name, the slug, the campaign's folder on disk, and its journal file together. A rename that can't finish (a file open in another program) prints a notice and stays pending; `wisper campaigns show` reports `Rename pending → <folder>`, and the Transcripts page's Needs attention panel offers Retry.

`set-folder` keeps a campaign somewhere other than your transcripts folder, such as next to your own notes in an Obsidian vault. wisper writes only into one subfolder of the folder you give (`Transcripts` unless you pass `--subfolder`) and never reads or changes anything else there. The folder must already exist and can't be inside your transcripts folder or wisper's data folder, or overlap another campaign's folder. The subfolder must be absent, empty, or hold only this campaign's own files. The campaign's sessions, summaries, journal, and recaps move into the subfolder, so it holds only Markdown; each session's audio, speaker data (`_diar.json`), speaker clips, and `.md.bak` backup move to wisper's data folder (`transcript-files/<id>/`). Files are copied and checked before the originals are deleted, so a folder on another drive works, and nothing changes if a copy fails. Edits saved during the move are kept; anything left in the old folder is listed. `--clear` moves everything back. A job running for the campaign refuses the move. The web UI's **Change folder** page (Campaign page) does the same: **Browse…** opens your system's folder window when the browser is on the computer running wisper, and its folder tree is limited to folders under `campaign_roots`. When the folder is unavailable (an unplugged drive, a sync app offline), `wisper campaigns show` says so and the campaign's sessions are left alone until it is back: nothing is flagged missing.

`--character` names the character a member plays in this campaign. Character names join the campaign's vocabulary, so Whisper spells them right in this campaign's transcriptions, live preview, and Refine. The rest of the campaign's vocabulary (places, NPCs) is set in the Campaign page's **Vocabulary** box; see [web-ui.md](web-ui.md#campaign-vocabulary).

`reorder` sets the order sessions are folded into the journal and numbered on the campaign page. The order is when each transcript was added to the campaign, not its date, so a late-added session can land out of place. `--set` takes every transcript stem in the campaign, comma-separated, and errors unless it is an exact permutation of the current list.

#### `wisper campaigns relabel`

Re-matches speakers across every session in a campaign, so identities stay consistent between sessions:

```bash
wisper campaigns relabel d-d-mondays --dry-run      # show what would change
wisper campaigns relabel d-d-mondays                # apply
wisper campaigns relabel d-d-mondays --no-backfill  # only use voice data already stored
```

- Automatically assigned names are matched against the campaign roster again, so a player enrolled after a session was transcribed gets named in it.
- An unknown voice heard in two or more sessions gets one shared name, `Recurring Speaker N`. Name them once in any session's wizard and the others follow.
- Names you set by hand are never changed.
- Sessions with no stored voice data have it re-extracted from the transcript's kept audio (the `<name>.flac` an upload leaves beside it, or a recording's combined track). Sessions without either are skipped and listed.

```
Options:
  --dry-run       Show what would change without writing anything
  --no-backfill   Don't re-read source audio for sessions without stored voice data
  --device        Device for voice extraction (auto, cpu, cuda, mps)
```

#### `wisper campaigns journal`

Maintains a **rolling campaign journal** — a single living document the LLM rewrites as each new session is folded in. It reads the per-session `.summary.md` sidecars (from `wisper summarize`) and accumulates them into `<campaign folder>/<campaign folder> Journal.md` in the transcripts folder, tracking story arcs, open plot threads, NPCs, party decisions, and a running loot ledger. Context stays bounded: each fold sends only the current journal plus one new session summary.

```bash
wisper campaigns journal d-d-mondays                  # fold the next unjournalled session
wisper campaigns journal d-d-mondays --all            # fold every pending session (oldest first)
wisper campaigns journal d-d-mondays --session s05    # fold a specific session stem
wisper campaigns journal d-d-mondays --provider openai --model gpt-4o-mini
wisper campaigns journal d-d-mondays --rebuild        # start over from the existing summaries (asks to confirm)
wisper campaigns journal d-d-mondays --rebuild --yes  # same, skip the confirmation prompt
wisper campaigns journal d-d-mondays --rebuild --resummarize  # re-summarize every transcript first
wisper campaigns journal d-d-mondays --export         # print it with the folded-session list
wisper campaigns journal d-d-mondays --export -o journal.md
```

A session is "pending" once it has a `.summary.md`. With no flags the command folds the single oldest unjournalled session; re-run (or use `--all`) to catch up the rest. Sessions already folded are tracked in wisper's database and skipped. `--export` adds that list back as `journaled_sessions:` in the frontmatter (`journal.md` itself doesn't carry it).

`--rebuild` starts the journal over from each session's existing `.summary.md`, in campaign order — one LLM call per session, plus one for any session that has no summary yet. Your edits to summaries are kept. Add `--resummarize` to re-summarize every transcript first, overwriting the summaries (two calls per session) — for when the summaries themselves are bad. Both ask for confirmation, showing the call count, unless `--yes` is passed. Sessions whose transcript is missing or whose LLM response is unusable are skipped and reported. If the provider can't be reached or rejects the API key, the rebuild stops and exits non-zero. The old journal is replaced only once the first session folds, so a rebuild that folds nothing leaves it unchanged (and exits non-zero). `--session`, `--all`, `--rebuild`, and `--export` are mutually exclusive.

**Stale journal:** moving a folded session to another campaign, removing it from the campaign, deleting it, or re-transcribing it never edits the journal text; it marks the journal stale instead. `wisper campaigns show <slug>` prints `Journal: STALE since …` with the rebuild command. Deleting the journal file by hand starts a fresh journal (every session becomes pending again); editing it by hand is fine, and later folds build on your edits.

#### `wisper campaigns summarize`

Writes a **combined summary** of a campaign — one LLM pass over every session's `.summary.md`, in campaign order, to `<campaign folder>/<campaign folder> Combined Summary.md`. It is overwritten on each run (one per campaign), so it is a self-contained retrospective for onboarding or a campaign wiki. Context is the whole campaign at once: roughly 20 sessions ≈ 20k input tokens; the Campaign page warns above ~40 sessions.

```bash
wisper campaigns summarize d-d-mondays
wisper campaigns summarize d-d-mondays --provider openai --model gpt-4o-mini
```

It refuses cleanly ("no summarized sessions") when no session has a `.summary.md`. The Campaign page shows a stale notice when a session was summarized, re-summarized, added, or removed since the summary was generated.

#### `wisper campaigns recap`

Writes a player-facing **"Previously on…" recap** — 200–400 words, spoiler-free, from the last 1–3 summarized sessions (default 1) — to `<campaign folder>/<campaign folder> Recap — <newest session>.md`. History is kept: each run writes one file, and re-running for the same newest session replaces that one file.

```bash
wisper campaigns recap d-d-mondays              # recap the latest session
wisper campaigns recap d-d-mondays --sessions 3 # recap the last three
```

`--sessions` is clamped to 1–3. Like `summarize`, it refuses cleanly when no session is summarized.

**Scoping transcription to a campaign:**

```bash
wisper transcribe session12.mp3 --campaign d-d-mondays --num-speakers 5
```

With `--campaign`, speaker matching is restricted to that campaign's enrolled members — players from other campaigns won't appear in the output — and, when the output lands in the transcripts folder (no `-o`, or `-o` naming it), the transcript is written into the campaign's folder. A name already in the campaign is refused unless `--keep-both` or `--overwrite` is passed. With `-o` elsewhere the campaign is a roster filter only and the file beside the input isn't tracked.

**Voice transfer between campaigns:** Because embeddings are stored globally, adding an existing speaker profile to a new campaign automatically gives that campaign the benefit of all previously recorded voice data. No re-enrollment needed.

**Binding Discord IDs to campaign members:**

When using the Discord recording bot, you can link each campaign member to their Discord user ID so their audio track is automatically labelled without manual intervention.

1. Go to **Campaigns → [your campaign]** in the web UI.
2. Under **At this table**, paste the member's Discord user ID (a numeric snowflake, e.g. `123456789012345678`) into their **Discord user ID** field and click **Save**. Save it empty to unlink.
3. When the bot records a session and that user speaks, their per-user track is automatically tagged with their wisper profile name.

To find a Discord user ID: enable Developer Mode in Discord → right-click the user → *Copy User ID*. Each ID can only be bound to one roster member per campaign; saving it on another member moves it.

---

### `wisper transcripts`

`list` shows each campaign's transcripts in fold order; an entry whose file isn't in the transcripts folder is marked `(missing — file not found)` (relink it on the web Campaign page, or remove it). Listing also registers `.md` files you added to the folder yourself.

Organize and view transcript-to-campaign associations from the command line:

```bash
wisper transcripts list                          # list all transcripts, grouped by campaign
wisper transcripts list --campaign d-d-mondays  # show only transcripts for a specific campaign
wisper transcripts move session12 --campaign d-d-mondays   # move a transcript into a campaign
wisper transcripts move session12 --no-campaign            # move a transcript to the root
wisper transcripts move session12 --campaign d-d-mondays --from old-campaign  # disambiguate
wisper transcripts move session12 --campaign d-d-mondays --keep-both          # on a name clash
wisper transcripts rename session12 session-13              # rename a transcript and its files
```

- `session12` is the transcript stem (filename without `.md`).
- `move` and `rename` move the `.md` and its companion files (summary, sidecar, excerpts, audio, backup) together. A clash with an existing file prints its last-modified time and exits 1 unless `--keep-both` (`<name> (2)`) or `--overwrite` is given; `--overwrite` is offered only for a registered session, which is deleted once the new one is in place; if the move fails, both sessions stay.
- A name in several campaigns is refused unless `--from <slug>` (for `move`) or `--campaign <slug>` (for `rename`) picks the source.
- A transcript can belong to at most one campaign at a time.
- When a transcript or file needs a decision (a missing transcript, a file gone from disk, a file with no transcript), the listing ends with "N items need attention; see the Transcripts page".

---

### `wisper search`

Search every transcript's title and text, and every session summary, in the transcripts folder:

```bash
wisper search strahd                               # every block that mentions Strahd
wisper search "fights the dragon"                  # all three words in one block
wisper search '"take your mask off"'               # an exact phrase
wisper search 'Stra*' --campaign curse-of-strahd   # prefix, one campaign
wisper search loot --kind summary                  # session summaries only
wisper search castle --speaker "Alice" --limit 20  # one speaker, up to 20 transcripts
```

Each result prints the transcript name, its campaign, and the number of matches. Up to three blocks follow, each with timestamp, speaker (or `summary`, or `title` for a match on the transcript's name, listed first), and a snippet with the matched words highlighted.

- Words match their other forms ("fights" finds "fight") and ignore accents. Every word must appear in the same block. Double quotes match a phrase, and a trailing `*` matches a prefix. Other symbols and words like `OR` or `NEAR` are searched as ordinary text.
- `--speaker` is the exact name shown in the transcript. `--limit` (default 10) is the number of transcripts shown.
- Transcripts not yet indexed (added while nothing was running, or just after an upgrade) are indexed before the search runs.

---

### `wisper fix`

Fix a wrong speaker assignment in an existing transcript:

```bash
wisper fix session05.md --speaker "Unknown Speaker 1" --name "Frank"
wisper fix session03.md --speaker "Alice" --name "Diana"
```

The rename counts as a manual one, like a rename in the web **Name speakers** wizard: a campaign's **Re-match speakers** (`wisper campaigns relabel`) keeps the name instead of re-matching that speaker's voice.

`--re-enroll` prints the `wisper enroll <name> --audio <file> --update` command that updates the voice profile; it doesn't run it.

---

### `wisper refine`

LLM-assisted cleanup of an existing transcript. Two tasks:

- **`vocabulary`** *(default)* — fixes proper-noun misspellings (Whisper renders "Kyra" as "Kira"). Edits are validated against the transcript's campaign vocabulary and character names, your configured `hotwords`, and character names in profile notes — freeform rewrites are rejected.
- **`unknown`** — suggests identities for `Unknown Speaker N` labels based on surrounding dialogue. Suggestions are **never auto-applied**; confirm with `wisper fix`.

```bash
wisper refine session05.md                              # dry-run; prints coloured diff
wisper refine session05.md --apply                      # writes session05.md.bak, updates in place
wisper refine session05.md --tasks vocabulary,unknown   # run both passes
wisper refine session05.md --provider anthropic         # override default provider
```

Options: `--tasks`, `--provider {ollama,ollama-cloud,lmstudio,anthropic,openai,google}`, `--model NAME`, `--endpoint URL` (ollama/lmstudio), `--dry-run/--apply`, `--no-color`.

Safety: YAML frontmatter is never sent to the LLM and is preserved byte-for-byte. If the provider can't be reached or rejects the API key, the command exits with an error and the transcript is untouched. If it drops partway through, the edits found so far are kept, with a warning. `--apply` corrects the file as it is when the LLM finishes, so edits you save meanwhile stay.

---

### `wisper summarize`

Generate campaign notes from a transcript — a session recap, loot/inventory changes, notable NPCs, and follow-up plot hooks — written to `<stem>.summary.md` as an Obsidian-ready sidecar.

```bash
wisper summarize session05.md                        # writes session05.summary.md
wisper summarize session05.md --overwrite            # replace existing sidecar
wisper summarize session05.md --refine               # refine in place, then summarize
wisper summarize session05.md --sections summary,loot  # only these sections
wisper summarize session05.md --output recap.md      # custom output path
wisper summarize session05.md --provider openai --model gpt-4o-mini
```

Options: `--provider`, `--model`, `--endpoint`, `--output PATH`, `--sections summary,loot,npcs,followups`, `--overwrite`, `--refine`, `--refine-tasks`.

Output format:
```markdown
---
type: session-summary
source: "Episode 47.md"
refined: true
provider: anthropic
model: claude-sonnet-5
---
# Session 47 — Summary
## Summary
…
## Loot & Inventory
- [[Thorin]] gained **+120 gp** from the chest
## NPCs
- Aziel — dragon, guarding the hoard (first at 14:22)
## Follow-ups
- [ ] Who sent the letter?
```

Character names are wrapped in `[[wiki-links]]` only when they match an enrolled speaker profile — unknown names stay plain so they don't create orphan Obsidian pages.

With `--refine`, vocabulary edits are applied in place (same `.md.bak` guarantee as `wisper refine --apply`) before summarization. If the refine step fails, the summary is still written with `refined: false` in its frontmatter.

---

### `wisper config`

```bash
wisper config show                        # print all settings (API keys masked as ***)
wisper config set model large-v3          # use the big model by default
wisper config set hf_token hf_abc123...   # store HuggingFace token
wisper config set similarity_threshold 0.60  # stricter speaker matching
wisper config set min_speakers 2          # min speaker count when diarizing (int)
wisper config set max_speakers 8          # max speaker count when diarizing (int)
wisper config path                        # show where config.toml lives
wisper config set output_dir ~/Transcripts  # transcripts folder (stored as an absolute path)
wisper config set campaign_roots "D:\Obsidian\Vault"  # folders the web UI may put campaigns under (; or : between several)
wisper config llm                         # interactive wizard: provider + model + key/endpoint
```

`wisper config set` rejects unknown keys and converts the value to the key's type (bool, int, float, or a comma-separated list such as `hotwords`; `campaign_roots` is split like `PATH` instead, because a folder name may hold a comma). Choice keys (`model`, `device`, `compute_type`, `forced_alignment`) reject values outside their list. See [configuration.md](configuration.md#config-keys) for every key.

**`wisper config llm`** is the recommended way to configure `refine` / `summarize`. It walks you through the provider (Ollama / Ollama Cloud / LM Studio / Anthropic / OpenAI / Google), endpoint (local providers), model name, and API key (cloud providers) in one flow. For Ollama and LM Studio the wizard lists installed/loaded models so you can pick by number.

**Ollama Cloud — two paths:**
1. Keep `llm_provider = ollama` and pick a model with `-cloud` suffix (e.g. `gpt-oss:120b-cloud`); the local daemon proxies the call to ollama.com.
2. Set `llm_provider = ollama-cloud` and supply `OLLAMA_API_KEY`; wisper calls `https://ollama.com/api/chat` directly with no local daemon required.

Relevant keys: `llm_provider`, `llm_model`, `llm_endpoint`, `llm_temperature`, `anthropic_api_key`, `openai_api_key`, `google_api_key`, `ollama_cloud_api_key`.

---

### `wisper record`

Control recordings from the command line. A `wisper server` must be running: the CLI finds it via `server.json` in the data dir, or `WISPER_SERVER_URL` if set. `start`/`stop` control the Discord bot; `list`/`show`/`transcribe`/`delete` cover Discord and local recordings.

```bash
wisper record start --voice-channel <ID> --guild <ID>           # join a channel and start recording
wisper record start --voice-channel <ID> --guild <ID> --campaign d-d-mondays
wisper record start --preset "Weekly D&D"                       # use a saved preset
wisper record start                                             # falls back to discord_default_guild/
                                                                  # discord_default_channel from config
wisper record stop                                              # stop the active session
wisper record list                                              # list all recordings
wisper record show <recording_id>                               # show metadata for a recording
wisper record transcribe <recording_id>                         # re-queue transcription
wisper record delete <recording_id>                             # delete recording + its files on disk (permanent)
wisper record recover <recording_id>                            # rebuild a crashed session's audio so it can be transcribed
```

`record transcribe` names a recording's first transcript after its session name (characters a file name can't hold become `-`; a session started without a name is named after its campaign and date, else `Recording YYYY-MM-DD`; ` (2)` on a clash). Re-transcribing keeps the transcript's current name.

`record start` resolves the guild and channel from: explicit flags → `--preset` → the `discord_default_guild`/`discord_default_channel` config keys (set via `wisper config discord`, also used by the web Record page).

**Managing channel presets:**

```bash
wisper config discord                                           # set bot token, default guild/channel
wisper config discord-presets add --name "Weekly D&D" --guild <ID> --channel <ID>
wisper config discord-presets list
wisper config discord-presets remove "Weekly D&D"
```

Presets are also manageable via the web UI — the Record page has an inline "Save as preset" form.

---

### `wisper db`

Inspect, back up, and reindex the database (`wisper.db` in the data directory).

```bash
wisper db status                  # schema version, integrity and foreign-key checks, runtime leases
wisper db backup                  # copy to <data dir>/backups/wisper-<time>.db
wisper db backup ~/wisper.db.bak  # copy to a chosen file (refuses to overwrite)
wisper db dump                    # whole database as SQL text
wisper db dump -o dump.sql
wisper db reindex                 # drop and rebuild the search index from the transcript files
```

`status` is read-only: it never upgrades the database, so it also works when startup refuses (for example, a database from a newer wisper). `backup` uses SQLite's backup API and is safe while the server is running. `reindex` loses nothing: the search index is built from the `.md` files, so rebuilding it fixes a stale or damaged index.

Every command that uses the database stops with a clear message, not a traceback, when it can't: a database newer than this wisper, an unmerged development build pointed at the default data directory, an SQLite older than 3.43 or without FTS5, or a native process while a Docker Desktop container is using the same data directory (see [docker.md](docker.md#one-way-of-running-at-a-time)).

---

### `wisper storage`

Move sessions into their campaign folders, and reclaim disk space used by older transcripts and recordings.

```bash
wisper storage trim                  # dry run: list what would change
wisper storage trim --apply          # do it
wisper storage trim --apply --device cpu
```

`trim` is a dry run unless you pass `--apply`. It prints one line per action (what it does, the file or session, its current size, and where a session is going), the space the deletions free, the size of the files to convert, and the Needs-attention list, and changes nothing. A recording's `combined.wav` conversion is listed under `Recordings` (its size before), the transcript conversions under `Converted`. The actions, in order:

- **Move sessions into campaign folders.** A session still in the transcripts root (or elsewhere) that a campaign holds moves into that campaign's folder, with its summary, speaker data, clips, and audio. A campaign journal still in the data dir moves into the campaign folder too. Run this once after upgrading; a campaign whose folder is taken, mid-rename, or missing is reported instead, to fix from the Transcripts page.
- **Match renames.** Transcripts renamed outside wisper are matched first, as at server start.
- **Convert transcript audio.** Each transcript's audio becomes a 16 kHz mono `<name>.flac`, the form new uploads keep. Speaker voices the transcript lacks are extracted from the original audio first. A `.flac` already at 16 kHz mono is left alone. If a conversion fails, the original stays and the failure is listed.
  - A video or a large WAV shrinks to about 90 MB per hour of audio.
  - An already-compressed audio file (MP3, M4A, Opus) can grow: a 64 kbps MP3 becomes about 3 times larger. Every transcript then keeps the same lossless format.
  - The summary reports the net change, which can be more space used.
- **Delete recording copies.** A transcript made from a recording uses the recording's combined track (`combined.flac`, or a legacy `combined.wav`), so its own copy is deleted (audio of a different length isn't a copy, and is kept). A `<recording-id>.wav` in the transcripts folder that no transcript uses is deleted too.
- **Convert recording combined audio to FLAC.** Each recording whose combined file is still a legacy `combined.wav` is encoded to `combined.flac` (about half the size, lossless) and the WAV is deleted. The WAV is verified first and the FLAC's frame count must equal it, so a truncated or unreadable WAV is left alone and reported. A second run finds nothing to convert.
- **Trim recordings.** Segment and per-user audio is removed once the recording's combined track is verified complete.

It moves only sessions a campaign holds and deletes only files wisper tracks, plus those unused `<recording-id>.wav` copies. Other files in the transcripts folder are never touched. Needs-attention items (missing transcripts, missing files, files with no transcript) are listed, never deleted.

| Flag | Meaning |
|------|---------|
| `--apply` | Make the changes. Refuses while the web server is running: stop it first. |
| `--device auto\|cpu\|cuda\|mps` | Device for extracting missing speaker voices (default `auto`). |

A second run finds nothing to do. For Docker, see [docker.md](docker.md#freeing-disk-space).

---

### `wisper server`

Start the browser-based web UI:

```bash
wisper server                   # default: http://127.0.0.1:8080 (localhost only)
wisper server --port 9000       # custom port
wisper server --host 0.0.0.0    # expose on the network — trusted networks only, see below
wisper server --reload          # dev mode — auto-reloads on code changes
```

> **Security:** the web UI has **no authentication** — anyone who can reach the
> port has full read-write control (uploads, deletions, configuration,
> recording control). The server therefore binds `127.0.0.1` by default.
> Pass `--host 0.0.0.0` only on networks you trust (the Docker setup does
> this explicitly inside the container, publishing the port via Docker).
> To open it through your own domain name, set `WISPER_ALLOWED_HOSTS`.
> See [web-ui.md](web-ui.md#trust-model) for the full trust model.

---

## Supported Formats

**Audio:** `.mp3` `.wav` `.m4a` `.m4b` `.flac` `.ogg`

**Video:** `.mp4` `.m4v` `.mkv` `.mov` `.avi` `.webm` `.flv` `.ts` `.mts` `.m2ts`

Video files are handled by extracting only the **first audio track** (`ffmpeg -map 0:a:0`). This works correctly with multi-track recordings where track 0 is a combined mix. Your original files are never modified.

All formats are converted to 16kHz mono WAV internally before transcription.

---

## Output Format

`wisper transcribe` writes one `.md` per audio file next to the input (or in `--output`, or in `--campaign`'s folder when the output lands in the transcripts folder); web uploads and recordings go to the transcripts folder — an upload or recording with a campaign into that campaign's folder ([configuration.md](configuration.md#transcripts-folder)). Timestamps are `mm:ss`, or `hh:mm:ss` past the first hour:

```markdown
---
title: Session 01 - The Dragon's Keep
source_file: session01.mp3
date_processed: '2026-04-05'
duration: 1:23:45
speakers:
- name: Alice
  role: DM
- name: Bob
  role: Player
---

# Session 01 - The Dragon's Keep

**Alice** *(00:12)*: Welcome back everyone. Last session you had just entered
the ruins of Khar'zul.

**Bob** *(00:18)*: Right, I want to check for traps before we go further in.

**Alice** *(00:23)*: Go ahead and roll a perception check.
```

The YAML frontmatter makes these files easy to ingest into NotebookLM or query with scripts.
