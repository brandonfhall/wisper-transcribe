# wisper-transcribe — Architecture Reference

Current-state technical reference: what each part does and why it is built that way. History lives in git; open work lives in `plan.md` (this folder).

---

## Tech Stack

| Component | Library | Purpose |
|-----------|---------|---------|
| Transcription | `faster-whisper` (CTranslate2) | Lazy-cached Whisper model; `hotwords` and `initial_prompt` for vocabulary guidance; default model `large-v3-turbo` |
| Transcription (macOS) | `mlx-whisper` (optional `[macos]` extra) | Apple Silicon GPU/ANE backend, dispatched on MPS when `use_mlx` allows |
| Diarization | `pyannote-audio 4.x` | Speaker segmentation + voice embeddings |
| Word alignment | `transformers` (Qwen3-ForcedAligner-0.6B) | Re-times Whisper's words against the audio before speaker assignment |
| Audio loading (diarizer) | `scipy.io.wavfile` via `load_wav_as_tensor()` | Bypasses `torchcodec` (see [Known Constraints](#known-constraints)) |
| Audio conversion | ffmpeg (streaming) | Any audio/video → 16 kHz mono WAV |
| CLI | `click` | `setup`, `server`, `transcribe`, `enroll`, `speakers`, `campaigns`, `transcripts`, `search`, `fix`, `refine`, `summarize`, `record`, `config`, `db` |
| Web UI | FastAPI + Jinja2 + HTMX + Tailwind v4 | See [Web Interface](#web-interface) |
| LLM post-processing | `llm/` package (httpx + optional provider SDKs) | Ollama, Ollama Cloud, LM Studio, Anthropic, OpenAI, Google |
| Live capture | `soundcard` (core dependency; unusable in Docker, which has no host audio devices) | Local mic + system-audio loopback |
| Config | `platformdirs` + TOML | OS-native user data dir, overridable with `WISPER_DATA_DIR` |
| Storage | stdlib `sqlite3` (≥ 3.43, FTS5) | `wisper.db`: profiles, campaigns, transcript registry, speakers, journals, recordings, job history, search index (see [Database](#database-dbpy)) |
| Progress display | `tqdm` | Nested bars: folder (position 0), transcription (position 1) |
| Device detection | `torch.cuda` / `torch.backends.mps` | Auto-selects CUDA → MPS → CPU |

---

## Module Map

```
src/wisper_transcribe/
├── cli/                 Click entry points; delegate to pipeline/managers. One module per command group, registered on `main` by `cli/__init__.py`
│   ├── _root.py         `main` group, UTF-8 stdio, database errors as clean messages
│   ├── _llm.py          LLM client and model listing shared by commands; call as `_llm.<name>()` so one patch target covers them all
│   └── *_cmd(s).py      transcribe, server, setup, config, speaker (+ enroll), campaign, transcript (+ fix), llm (refine/summarize), record, search, db, storage
├── pipeline.py          Orchestrator: process_file(), process_folder(), CLI enrollment prompts
├── transcriber.py       faster-whisper wrapper, lazy model cache, CUDA DLL path fix, MLX dispatch
├── ml_worker.py         Warm spawned child for the four GPU functions; thread-local delegation and Stop → terminate (see "Job cancellation / ML worker")
├── diarizer.py          pyannote pipeline wrapper, lazy pipeline cache
├── word_alignment.py    Forced word alignment: re-time Whisper words with Qwen3-ForcedAligner (see "Forced word alignment")
├── aligner.py           Merge transcription words with diarization turns (see "Alignment")
├── speaker_manager.py   Profile CRUD (table profiles, embeddings as BLOBs), embedding extraction, cosine matching, EMA updates, rename, doctor checks
├── speaker_registry.py  Campaign-wide relabel pass from per-transcript sidecar embeddings
├── frontmatter.py       split(text) → (metadata, body); the reader for journals and web pages
├── formatter.py         Markdown + YAML frontmatter output; per-block parse/rewrite for speaker edits
├── audio_utils.py       validate_audio(), convert_to_wav(), encode_flac(), encode_listen_flac() (filtered playback copy), get_duration(), load_wav_for_whisper(), load_wav_as_tensor()
├── time_utils.py        format_timestamp(), format_duration(), parse_timestamp()
├── path_utils.py        validate_path_component() (CodeQL-safe guard), get_output_dir()
├── atomic_files.py      atomic_write_text() (temp file, fsync, replace), replace_file() (Windows sharing-violation retry), file-name comparison (nfc, existing_form, is_case_insensitive)
├── transcript_store.py  Transcript registry rows, register(), delete_transcript() (the only delete path), save_transcript()/save_summary(), audio, companion folders, session names (validate_new_stem, stem_from_title, next_free_stem)
├── transcript_locations.py  Where a transcript's files are and belong: Located, locate(), locate_many(), locate_path(), find_by_stem(), dir_campaign(), safe_path(), owner_for_path() (see "Locations")
├── transcript_moves.py  check_move(), move_transcript(), rename_transcript(), move_files_home(), rename_companions(), relink(): rows first, then files
├── transcript_sidecar.py  Diarization data: read_sidecar()/write_sidecar(), set_speaker_names(), set_speaker_embeddings()
├── transcript_reconcile.py  reconcile(): the registry vs. the .md files on disk
├── transcript_attention.py  needs_attention(): what wisper can't resolve on its own; delete_unowned_file()
├── search_index.py      Full-text search: FTS5 index over transcript blocks and summary sections, freshness, backfill worker, search() (see "Search index")
├── file_registry.py     The `files` table: one row per file wisper owns (owner, kind, path, last-seen stats); add/forget/move/unlink helpers and `sync()` against the disk; `Roots` resolves a stored `(root, rel_path)` under the output root, the data dir, or a campaign root (see "Database")
├── legacy_import.py     Frozen importers for the JSON-era stores (run inside their migration)
├── db.py                SQLite: connect()/transaction(), migrations, capability/dev-data/runtime guards, to_rel()/from_rel() (see "Database")
├── config.py            Config load/save, device detection, HF token and LLM key lookup, provider metadata
├── models.py            Dataclasses shared across modules (segments, profiles, campaigns, recordings, LLM results)
├── vocabulary.py        Merges a transcription's hotwords: job terms, campaign vocabulary and member characters, global `hotwords`
├── campaign_manager.py  Campaign CRUD, rosters, Discord ID binding, character names, vocabulary, transcript association and order (tables campaigns, campaign_members; a transcript's `campaign_id`/`position`)
├── campaign_paths.py    Where a campaign's folder is (`folder_path`, `campaign_dir`: `<output root>/<folder>`, or `<root_path>/<subfolder>` for a campaign root) and what it and its documents are called; reserved-name and clutter checks; the folder errors; `LOCATION_LOCK`
├── campaign_folders.py  Claiming a folder (`ensure_folder`, `claim_folder`), `check_available`, `finish_folder_rename`
├── campaign_rename.py   `rename_campaign` (display name, slug, folder, documents) and `finish_pending_renames`
├── folder_dialog.py     The OS "choose a folder" dialog for the web UI's Browse… (`available`, `choose_folder`): osascript on macOS, zenity/kdialog/Tk on Linux, Tk on Windows, each in a child process, one at a time
├── campaign_roots.py    Setting a campaign's root (`set_root`, `validate_root`): the copy-verify-delete move of its files, `finish_pending_root_moves` at startup, `describe()` for the folder's state, and the web picker's `resolve_pick`/`list_subfolders`
├── storage_trim.py      `wisper storage trim`: plan() reads, apply() moves sessions into campaign folders, converts audio and legacy recording WAVs to FLAC, and deletes redundant copies (see "Storage trim")
├── recording_manager.py Recording CRUD, segment manifest, markers, crash recovery, denoised listening copy (ensure_listen_copy/start_listen_copy)
├── refine.py            LLM vocabulary correction + unknown-speaker suggestions
├── summarize.py         LLM session notes → Obsidian-ready `.summary.md` sidecar
├── journal_files.py     Where a legacy journal is, the pending/adopted suffixes, and parse_journal()
├── journal.py           Rolling campaign journal; whole-campaign rebuild
├── campaign_digest.py   Campaign combined-summary and recap paths, session discovery, digest rows, staleness
├── progress.py          Where status lines, tqdm bars, and LLM status go (terminal, web job, worker queue), and how a Stop reaches them (see "Progress and cancellation")
├── debug_log.py         Logger for --debug (file tee) and --verbose (console)
├── _noise_suppress.py   Third-party warning/logging suppression; safe to call in subprocesses
├── tailwind.py          Pinned Tailwind build (TAILWIND_VERSION, build_css()); `python -m wisper_transcribe.tailwind`
├── llm/                 Provider-agnostic LLM clients
│   ├── base.py          LLMClient ABC: complete() + complete_json(schema)
│   ├── cancel.py        Thread-local cancel scope: cancel_scope()/current_cancel_event()/raise_if_cancelled()
│   ├── errors.py        LLMUnavailableError (provider unreachable / key rejected) / LLMResponseError
│   ├── streaming.py     StreamingClient: the cancellable httpx stream both local servers' clients share
│   ├── ollama.py        StreamingClient for Ollama (/api/chat, NDJSON)
│   ├── ollama_cloud.py  OllamaClient subclass for ollama.com with Bearer auth
│   ├── lmstudio.py      StreamingClient for LM Studio (/v1/chat/completions, SSE)
│   ├── anthropic.py     Anthropic SDK; JSON via structured outputs (output_config.format)
│   ├── openai.py        OpenAI SDK; JSON via strict json_schema
│   └── google.py        google-genai SDK; JSON via response_schema
├── static/              Vendored assets (htmx, fonts, tailwind.min.css), app.js (shared), pages/ (one script per page), logo
└── web/
    ├── app.py           App factory, lifespan (managers, cleanup, Tailwind rebuild), security headers
    ├── jobs/            In-memory job queue and the job runners (see "Job Queue")
    │   ├── queue.py         JobQueue: submit, cancel, history, the worker loop, dispatch
    │   ├── model.py         Job, job states and types, generic error messages
    │   ├── reporter.py      _JobReporter and the ML-worker delegation for a job's thread
    │   ├── artifacts.py     Kept audio, speaker excerpts, enrollment sidecar, upload cleanup
    │   ├── transcription.py Transcription jobs
    │   ├── llm.py           Refine, summarize, journal, combined summary, recap; chained post-processing
    │   ├── enroll.py        Enrollment (wizard, standalone, recording) and campaign relabel
    │   └── live.py          Live transcription of a recording session
    ├── enroll_shared.py Enrollment-wizard logic shared by the transcript and job routes
    ├── audio_writer.py  SegmentedWavWriter, resampling helpers, WAV concatenation
    ├── origin_guard.py      Refuses cross-site writes and outside host names
    ├── temp_uploads.py      Per-data-dir names for upload temp files
    ├── discord_bot.py   BotManager: Discord recording sessions via the JDA sidecar
    ├── local_capture.py LocalCaptureManager: local mic + system-audio recording (jitter buffer, soft limiter, discontinuity counters)
    ├── live_transcribe.py Near-real-time transcription for local and Discord sessions
    ├── discord_live.py  DiscordLiveBuffer: live-preview buffer that names lines by Discord user
    ├── live_speakers.py Best-effort profile names for live lines on a detected input (voice pool + profile match)
    ├── _responses.py    Shared 400 / error-redirect helpers; EarlyResponse (see "Route lookups")
    └── routes/
        ├── __init__.py      Jinja setup, urlencode filter, static_mtime(), app.state accessors
        ├── dashboard.py     Dashboard, jobs partial, sidebar status
        ├── transcribe.py    Upload form, job pages, job SSE, job-based enrollment wizard
        ├── transcripts.py   Transcript list/detail/edit/delete by id, enrollment wizard, LLM actions, awaiting-transcription list
        ├── speakers.py      Speaker list, enroll, rename, remove
        ├── campaigns.py     Campaign CRUD, rosters, transcript order, journal
        ├── record.py        Record page, recordings list/detail, recording JSON API, transcribe hand-off
        ├── search.py        /search page (see "Search index")
        └── config.py        Settings page, provider status and model discovery
```

Outside the package, `scripts/` holds maintainer tools: `vendor.py` (refresh vendored web assets) and `alignment_eval.py` (measure forced alignment on real audio; see "Forced word alignment" and `docs/scenarios.md`).

---

## Processing Pipeline

```
Audio file
    │
    ▼
1. VALIDATE    audio_utils.validate_audio() — exists + supported extension, else ValueError
    │
    ▼
2. CONVERT     audio_utils.convert_to_wav()
               • ffmpeg -map 0:a:0 -ac 1 -ar 16000 -vn → first audio track, 16 kHz mono WAV
               • Streamed, so multi-hour inputs avoid pydub's 4 GB limit
               • A 16 kHz mono WAV is returned unchanged (header check only)
               • The input file is never modified
    │
    ├───────────────────────────────────────────────┐
    ▼                                               ▼
3. TRANSCRIBE  transcriber.transcribe()      4. DIARIZE   diarizer.diarize()
   • faster-whisper, or MLX on Apple Silicon    • pyannote Pipeline (lazy, cached)
   • word_timestamps=True on both backends      • Audio passed as a preloaded tensor dict
   • → list[TranscriptionSegment] (+ words)     • → list[DiarizationSegment]
   Steps 3 and 4 run concurrently when parallel_stages=True
    │                                               │
    └──────────────────┬────────────────────────────┘
                       ▼
               5. ALIGN      word_alignment.align_words() — re-time words (when forced_alignment
                             resolves on; see "Forced word alignment")
                             aligner.align() — words → speaker runs (see "Alignment")
                       ▼
               6. IDENTIFY   speaker_manager.match_speakers() — labels → names
                       ▼
               7. FORMAT     formatter.to_markdown() — frontmatter, merged speaker lines, timestamps
                       ▼
               8. WRITE      <stem>.md in the output dir (atomic), then register it: transcripts
                             row and campaign, search index (transcript_store.register)
```

`pipeline.process_file()` deletes the converted WAV in a `finally` once it is no longer needed (never when it is the original input).

### Optional LLM post-processing

```
<stem>.md ──► wisper refine              ──► dry-run diff, or <stem>.md.bak + updated <stem>.md
          ──► wisper summarize           ──► <stem>.summary.md
          ──► wisper summarize --refine  ──► refine in place, then summarize
```

---

## Alignment

`aligner.align()` produces one `AlignedSegment` per same-speaker run of words.

- **Word-level assignment.** Each word takes the diarization turn with the greatest time overlap, or the nearest turn by midpoint distance if none overlaps. A whisper segment spanning a speaker change therefore splits at the turn boundary.
- **Micro-run smoothing** (`_smooth_word_speakers()`). A run of ≤2 words or <1.0 s sandwiched between two runs of the same *other* speaker is absorbed into them. Diarization boundaries jitter by a word or two, and without this a single sentence splits across speakers; it still fixes such flips with forced-aligned words. The thresholds are parameters so `scripts/alignment_eval.py` can compare variants. Runs at a segment edge, or between two *different* speakers, are kept (they are real interjections). Repeats to a fixpoint.
- **Sweep, not brute force.** `_assign_word_speakers()` sorts turns once and sweeps words against an active window, avoiding an O(words × turns) scan (~60M overlap checks for a 3-hour session). The sweep requires time-ordered words; out-of-order input is routed to `_assign_word_speakers_bruteforce()`. Ties break on original turn order, so both paths return identical output.
- **Fallback.** Segments with no word data use whole-segment max overlap (`_best_overlap_speaker()`).
- Unmatched words or segments are labelled `UNKNOWN`.

### Forced word alignment (`word_alignment.py`)

Whisper's word timestamps are a by-product of decoding, and at speaker changes they drift into the neighbouring turn. `align_words()` re-times each already-transcribed word with Qwen3-ForcedAligner-0.6B (`config.FORCED_ALIGNMENT_MODEL`, Apache-2.0, ungated) through native `transformers`. Only `Word.start`/`Word.end` change; the text is Whisper's.

- **One crop per segment, no padding.** Each segment is aligned against exactly `[seg.start, seg.end]`. The model places words anywhere in its crop, so padding lets a segment's words claim its neighbour's audio, which shows up as word-order inversions and words moved early in `scripts/alignment_eval.py` audits.
- **Exact word mapping.** Each Whisper word is split with the processor's own `split_words_for_alignment()` (letters, digits and `'` kept; CJK per character), so every alignment item belongs to a known word. A word with no alignable characters keeps its Whisper times, clamped between its re-timed neighbours. If the processor's split of the joined tokens doesn't reproduce the per-word split, that segment keeps Whisper times.
- **Batching.** Segments are sorted by length and batched (8 on CUDA/MPS, 4 on CPU). An out-of-memory batch is split in half and retried.
- **Never fails the job.** Any failure (model load, OOM at batch 1, a crop over the model's 180 s limit, an unsupported language, a non-16 kHz WAV) keeps Whisper times for the affected segments. `InterruptedError` is re-raised so web cancellation still works; the "Aligning" tqdm bar is what gives cancellation a check point.
- **Ordering.** Items within a crop are monotonic (the processor repairs out-of-order bins); across segments, a segment's first word is clamped to start no earlier than the previous word's end.
- **Dtype.** bf16 on CUDA, fp16 on MPS (matched fp32 exactly and ran faster than bf16), fp32 on CPU.
- **When it runs.** `process_file()` calls it right before `align()`, in the main process on both the sequential and `parallel_stages` paths (it needs only the WAV and the segments). `config.forced_alignment_enabled()` resolves the `forced_alignment` setting: `auto` = CUDA or MPS, since on CPU it adds minutes per hour of audio (estimate for your hardware with `scripts/alignment_eval.py`). Never without diarization; timing only matters for speaker attribution.
- **Measurement.** `scripts/alignment_eval.py` runs the production path on an excerpt and compares arms (Whisper vs aligned timing, smoothing variants, regular vs exclusive turns) by an automatic proxy, a re-transcription audit of >1 s shifts, and a blind labelling sheet scored per arm.
- **Language.** The model never sees the language; it only picks the word splitter. `auto`/empty uses the default splitter; an explicit language outside the 11 supported ones skips alignment. Japanese and Korean need `nagisa`/`soynlp`; without them alignment is skipped for that job.

---

## Speaker Identification

### Matching

`speaker_manager.match_speakers()`:

1. Extract an embedding for each diarization label.
2. Cosine-score every (label, profile) pair.
3. **Exclusive pass:** consume pairs highest-first, assigning when both the label and the profile are free and the score clears `similarity_threshold` (default `DEFAULT_SIMILARITY_THRESHOLD`, 0.55). A label whose first choice is taken falls through to its next-best unused profile.
4. **Many-to-one pass** (`allow_many_to_one=True`, used when `num_speakers` isn't pinned): a still-unassigned label may claim an already-used profile above threshold. This absorbs pyannote splitting one person into two labels. Pinning `num_speakers` asserts one label per person, so this pass is skipped.
5. Anything left becomes `Unknown Speaker N`, numbered by sorted label order so numbering is deterministic.

Ties sort by label then profile name for determinism.

- **Why 0.55:** in the WeSpeaker space it sits between where the same person across sessions and two different people score; raise it if strangers get matched, lower it if returning players don't. `load_config()` migrates a saved `0.65` (the old model's default, persisted verbatim by `save_config()`) to the new default.
- **Scores are surfaced:** `match_speakers(scores=...)` fills `label -> (closest profile, similarity)`. The job log and `wisper speakers test` print the score of each match, or the closest profile for a miss, so near-misses are visible when tuning.

### Campaign scoping

Campaigns are an **additive roster layer** over one global profile store. Embeddings (the `profiles.embedding` column) stay global so the same person is recognized across campaigns without re-enrolling. Passing `campaign=<slug>` restricts `match_speakers()` candidates to that roster via `profile_filter`; `None` matches globally. Deleting a campaign never touches profiles or embeddings.

A campaign also carries vocabulary for its transcriptions: the `campaigns.vocabulary` list (the Campaign page's **Vocabulary** box, `POST /campaigns/{slug}/vocabulary`) and each member's `character` (`POST /campaigns/{slug}/members/{key}/character`, or the Add member form). Both feed `vocabulary.hotwords_for()`.

### Campaign relabel (`speaker_registry.py`)

Diarization labels are scoped to one run, so cross-session identity comes only from embeddings. Web transcription jobs store each label's embedding and each name's provenance (`auto` from matching, `manual` from the wizard) as `transcript_speakers` rows. `relabel_campaign()`:

1. Loads every campaign transcript's diarization data (`read_sidecar()`). Missing or old-space embeddings are backfilled from the transcript's kept audio (`audio_path()`) when it still exists (`backfill=True`) and saved with `set_speaker_embeddings()`; otherwise the transcript is skipped.
2. Re-matches each transcript's labels against the campaign roster with `assign_labels()` (many-to-one on).
3. Clusters the still-unknown labels across transcripts (greedy centroid, same threshold). A cluster heard in two or more transcripts becomes `Recurring Speaker N`; single-session voices keep per-transcript `Unknown Speaker N` numbering.
4. Renames only labels that are relabelable, through `apply_renames(source="auto")`, the same single-pass block rewrite the wizard uses.

- **Manual names are never overwritten.** A label with a recorded provenance follows it. Labels imported without one (older runs) treat only pipeline-shaped names (`AUTO_NAME_RE`: raw labels, `Unknown/Recurring Speaker N`) as automatic, since a real name there may have been typed.
- **Pipeline-shaped names never become profiles.** `apply_renames()` excludes `AUTO_NAME_RE` names from enrollment, so a prefilled `Unknown Speaker 1` submitted unchanged can't create a junk profile that competes in every match.
- **Propagation:** a wizard enroll job for a campaign transcript runs `relabel_campaign(backfill=False)` after enrolling, so a newly named person is renamed in the campaign's other sessions from stored embeddings without re-reading audio. The full pass (with backfill) is `wisper campaigns relabel` or the campaign page's **Re-match speakers** (`JOB_SPEAKER_RELABEL`).
- **`wisper fix` is a manual rename.** `enroll_shared.rename_speaker()` runs `apply_renames(source="manual")` when the transcript has diarization data, so the speaker rows follow the `.md` and the relabel pass skips the label; a bare `.md` gets a text replace only.
- **Profiles aren't updated from auto matches**, only from wizard or explicit enrollment, so a wrong match can't reinforce itself.
- `speaker_registry` imports `apply_renames`/`AUTO_NAME_RE` lazily from `web/enroll_shared.py` (pure Python, no FastAPI) rather than duplicating the block-rewrite logic.

### Embedding extraction

`extract_embedding()` slices the WAV to a speaker's segments and runs the WeSpeaker ResNet34 model bundled in the diarization repo (`DIARIZATION_MODEL`, subfolder `EMBEDDING_SUBFOLDER`; 256-dim). Each segment's embedding is L2-normalized before averaging and the mean is normalized again, so long segments don't dominate and stored vectors are unit length. A segment whose embedding isn't finite (a too-short excerpt can come back all NaN) is skipped; with none left, extraction raises and the label stays Unknown. `_cosine_similarity()` scores a non-finite vector 0.0, because NaN never falls below the match threshold. Segments are chosen by `_select_embedding_segments()` with `max_count=EMBEDDING_SEGMENTS` (30):

1. Up to 30 **solo** segments (no overlap with another speaker) of 2–20 s, longest first.
2. Else all solo segments, longest first.
3. Else the plain longest segments.

Solo segments are preferred because cross-talk and background music bleed into the longest turns. Excerpt clips reuse the same selector with `max_count=1`.

- **Why the diarizer's own embedding model:** profiles and diarization clusters share one embedding space and one gated license. It also separates same-person from different-person pairs more widely than `pyannote/embedding`.
- **Why 30 segments:** raised same-person similarity across sessions by 0.05–0.10 over 5, at a few extra seconds of GPU time per speaker.

### Embedding spaces

Embeddings from different models aren't comparable (and differ in dimension), so each profile records `embedding_space`. `config.EMBEDDING_SPACE` is the current tag; an empty tag means the old 512-dim `pyannote/embedding`. A profile with no embedding at all loads with an empty tag too, so it is listed as needing re-enrollment.

- `load_profile_embedding()` returns `None` for any profile not in the current space; `match_speakers()` and the CLI ranking only compare through it.
- `stale_profile_keys()` lists old-space profiles. The pipeline logs them as skipped, the Speakers page badges them, and the CLI ranking lists them unscored.
- `update_embedding()` replaces an old-space vector outright and retags the profile instead of averaging, so any re-enroll path (wizard, standalone upload, `wisper enroll`, CLI pick) migrates a profile.
- A recording's **Enroll** (an unbound Discord speaker) under a name that already has a profile links that profile: `enroll_speaker_from_audio_dir()` blends the track in with `update_embedding()` and keeps the profile's display name, role, and notes, then the job binds the Discord ID. Only a new name creates a profile.

### CLI enrollment (`--enroll-speakers`)

1. After diarization, each `SPEAKER_XX` label is shown with a sample quote; `--play-audio` plays a clip via `ffplay` (ships with ffmpeg; no Python audio backend needed). `r` replays.
2. Existing profiles are ranked by cosine similarity to this label, with `★` above threshold.
3. The user picks a number to reuse a profile (optionally blending this episode in via EMA) or types a new name.
4. New profiles are one `profiles` row (embedding included) plus a `profiles/embeddings/<key>.mp3` reference clip cut from the audio.

`_interactive_enroll()` caches each label's embedding for the pass, since ranking, EMA update, and new-profile enrollment would otherwise extract it up to three times.

### Profiles on disk

- A profile is one `profiles` row: display name, role, notes, enrollment metadata, and the embedding as a float32 BLOB (~1 KB) with its `embedding_space`. `load_profiles()` returns them in one query, so `SpeakerProfile.embedding` is always loaded and `load_profile_embedding()` does no I/O. The Speakers page's Sessions and Last heard come from `profile_activity()`: transcripts (with their `.md` present) that have a `transcript_speakers` row carrying the profile's display name.
- `profiles/embeddings/<key>.mp3` is the ~12 s reference clip for playback on the Speakers page (`reference_clip_path()`). `enroll_speaker()` cuts it from audio, or copies an existing clip (`clip_source`; the wizard passes the speaker's transcript excerpt), and registers it either way. A profile enrolled with neither has no clip. It is the only per-profile file; the folder keeps its `embeddings/` name so existing data dirs need no move.
- Removal and reset delete the row(s) first, then the clip, so the play button never dangles. Memberships cascade.
- **EMA update** (`--update`): `stored = unit(0.7 * unit(stored) + 0.3 * unit(new))`, a read-blend-write in one transaction because it may also retag the profile.
- Profile key: `profile_key_for(name, profiles)` returns an enrolled speaker's own key, else a new, free one: lower case, spaces as `_`, other characters outside letters, digits, `_`, `-` dropped, and `_2` added when taken. It is both clip filename and URL slug. Keys from older versions can hold quotes, dots, or slashes, so routes accept a key that matches a stored one exactly, and `reference_clip_path()` keeps every clip inside its folder. It is an alternate key; campaign memberships reference the row id.
- `wisper speakers doctor` reports likely duplicates (`find_duplicate_profiles()`, cosine above 0.95), old-model profiles, and placeholder-named profiles (`AUTO_NAME_RE`). It changes nothing.

### Rename

`speaker_manager.rename_profile(old_key, new_name)` is the single implementation behind `wisper speakers rename` and `POST /speakers/{name}/rename`:

1. Derives the new key and validates it with `validate_path_component()` (it becomes a filename; this also breaks the CodeQL taint chain for the web route).
2. Rejects a collision with a different existing key.
3. One `UPDATE` of the key and display name. Campaign memberships reference the profile id, so roles, characters, and Discord bindings follow without being touched.
4. After the commit, moves the `.mp3` clip (row first, then file). A same-key rename (case tweak) moves nothing.

Recording speakers reference the profile id too, so they follow a rename. Not rekeyed: display names already written into transcripts.

---

## Key Design Decisions

### scipy audio pre-loading (torchcodec bypass)
pyannote 4.x reads audio via `torchcodec`, which on Windows needs FFmpeg's full-shared build. Instead, `diarize()` and `extract_embedding()` pass `audio_utils.load_wav_as_tensor()`'s `{'waveform', 'sample_rate'}` dict; pyannote skips torchcodec when a waveform is supplied. Input is always the 16 kHz mono WAV from `convert_to_wav()`.

### speechbrain LazyModule shim
speechbrain 1.0's guard against lazy-loading optional integrations checks for `"/inspect.py"`, which never matches Windows backslash paths, so every missing integration raises `ImportError`. `diarizer.py` patches `LazyModule.ensure_module` at import to return stub modules instead. It is the only compatibility shim.

### Module-level imports for mock patching
`pyannote.audio.Pipeline` (in `diarizer.py`) and `pydub.AudioSegment` (in `audio_utils.py`) are imported at module top so tests can patch `wisper_transcribe.diarizer.Pipeline` etc. Imports inside functions can't be patched at the module path.

### CUDA DLL path (Windows)
`transcriber.load_model()` finds `cublas64_12.dll` in PyTorch's `nvidia-cublas` package or the CUDA Toolkit and adds it via `os.add_dll_directory()`; CTranslate2 can't load without it.

### UTF-8 stdio
`cli/_root.py` (at import) and `web/app.py` reconfigure `sys.stdout`/`stderr` to UTF-8 with `errors="replace"`. Legacy Windows code pages can't encode the box-drawing and arrow characters written via `progress.log()`, which otherwise crashes a successful job. `app.py` repeats it because `uvicorn --reload` imports the app in a fresh subprocess that never runs `cli.py`.

### tqdm monitor thread
`tqdm.monitor_interval = 0` is set in `app.py`. Otherwise tqdm's `TMonitor` daemon thread hangs Ctrl+C on Python 3.14.

### Third-party warning suppression
`_noise_suppress.suppress_third_party_noise()` must run before pyannote/Lightning are imported in any process. It is called at the top of `diarizer.py`, the top of `speaker_manager.py` (`wisper enroll` never imports `diarizer.py`), and as the first line of `_diarize_worker()` (fresh subprocess interpreters).

It uses two mechanisms:
- `warnings.filterwarnings("ignore", ...)` for `warnings.warn()` messages, with no category restriction.
- `_silence_logger(name)` for `logging` messages: an always-false `logging.Filter` plus `propagate=False`. `setLevel(ERROR)` alone doesn't hold because Lightning resets its loggers to INFO during import, and torch's import resets `torch`. So every call reasserts the level and `propagate` (children such as `torch.utils.flop_counter` inherit it), and only the filter and handler are added once.

Silenced: the `lightning`/`pytorch_lightning` logger family and `torch`. Also sets `HF_HUB_DISABLE_SYMLINKS_WARNING=1` and `absl.logging.set_verbosity(ERROR)` (absl has its own logging system). Everything is skipped when `WISPER_DEBUG` is set.

### Logging (`--debug` / `--verbose`)
`debug_log.Logger`, created once by `setup_logging(debug=, verbose=)`:
- **`--debug`** (`transcribe`, `server`): sets `WISPER_DEBUG=1`, creates `./logs/wisper_<ts>.log`, tees `progress.log()` lines into it, and routes root-logger records through the same file handle via `_LoggingBridge` (two independent handles on one file interleave writes).
- **`--verbose`** (`transcribe`): a console DEBUG handler on the root logger; no file, no `WISPER_DEBUG`.

### Progress and cancellation (`progress`)
`progress.py` decides where output goes. Code calls `progress.log(line)`, draws an ordinary `tqdm` bar, or writes piecewise LLM status to `progress.status_stream()`. With no reporter these reach the terminal; `progress.set_tee()` copies status lines into the `--debug` log.

- **A web job** runs inside `progress.reporting(_JobReporter(job))`. The reporter is thread-local, so a request thread's output never lands in the job. It fills `job.log_lines` and `job.progress`.
- **A worker process** (`parallel_stages`, the `ml_worker` child) calls `progress.set_process_reporter(QueueReporter(queue, channel))`, which covers every thread because libraries draw bars from their own.
- **Cancellation:** `_JobReporter.check()` raises `InterruptedError` when the job is cancelled. It runs before each status line and after each bar step, so **an in-process job stops at the next thing it reports**; a long silent call can't be interrupted until then. `ml_worker` and the LLM clients' `cancel_scope` cover the long calls.
- **Library bars:** mlx-whisper and huggingface_hub draw their own `tqdm` bars, so `tqdm.__init__` and `tqdm.update` carry one hook each, installed once and never removed, that use the current reporter. With none the bar is unchanged. `Reporter.bar()` must not raise: tqdm calls it holding a process-wide lock it doesn't release on an exception, and the next job would hang on its first line. Nothing else in `tqdm` or `sys` is replaced.
- A helper thread doesn't inherit the reporter: pass `progress.current()` to it, as the parallel drain thread does.

### Storage layers

The storage modules form a strict order, and each imports only from modules below it, including imports inside functions. `tests/test_layers.py` holds the order (`LAYERS`) and fails on an upward import. From the bottom: file primitives (`atomic_files`, `journal_files`, `db`), where things are (`campaign_paths`, `file_registry`, `transcript_locations`), what reads them (`job_history`, `search_index`, `recording_manager`), then what changes them (`campaign_folders`, `transcript_store`, `transcript_sidecar`, `transcript_moves`, `transcript_reconcile`), and the campaign features on top (`vocabulary`, `campaign_manager`, `journal`, `campaign_roots`, `transcript_attention`, `campaign_rename`).

A function two layers need goes in the lower one. The one cycle is `db` ↔ `legacy_import`: a migration calls its frozen importer, which uses `db`'s migration types; `db` imports it inside the migration.

### Pipeline stages (`process_file()`)
`process_file()` only sequences the stages, each a helper in `pipeline.py`:

1. `_resolve_settings()` turns arguments plus config into a frozen `_RunSettings`; later stages never read config for a run option.
2. `_transcribe_and_diarize()` picks the sequential or `parallel_stages` path. Diarization is `None` without a HuggingFace token or with `--no-diarize`.
3. `_attribute_speakers()` runs forced alignment and `align()`, then names speakers through `_interactive_enroll()` or `_match_enrolled_speakers()`.
4. `_write_and_register()` re-checks for a clash, writes the `.md`, and registers it.

### Config resolution (`process_file()`)
`None` is the only "unset" marker: `model_size`, `language`, `include_timestamps`, and `vad_filter` fall through `None` → config → hardcoded fallback. An explicit value always wins, even one equal to the fallback.

- `language="auto"` is a separate explicit marker (auto-detect). It is resolved after the config lookup (config may itself say `auto`) and becomes `None` just before `transcribe()`.
- With diarization on and no `num_speakers`/`min_speakers`/`max_speakers`, config `min_speakers`/`max_speakers` constrain the diarizer. A pinned `num_speakers` disables this.
- `device="auto"` and `compute_type="auto"` mean hardware detection / dtype resolution, not config lookup.
- The web form only exposes `model_size` (preselected from config); `language`/`include_timestamps` default to `None` so config applies.

### Transcription options
- **VAD:** `vad_filter` goes straight to faster-whisper's bundled Silero VAD. Timestamps stay relative to the original audio.
- **Vocabulary:** `hotwords` (boosted tokens) and `initial_prompt` (fake prior context). `process_file()` builds the hotword list with `vocabulary.hotwords_for(campaign, extra=hotwords)`: the job's own terms (`--vocab-file` or an upload's vocabulary file, one per line, `#` comments) first, then the campaign's `vocabulary` and its members' `character` names, then config `hotwords`, de-duplicated case-insensitively keeping the first spelling. Whisper reads only the first ~224 prompt tokens, so that order decides what survives a long list. The live preview gets the same list at session start; Refine gets it for the transcript's current campaign (`vocabulary.refine_terms`), with character names from profile notes. The list reaches Whisper through `transcriber.hotwords_text()`, which joins it into one comma-separated string: faster-whisper's `hotwords` is a `str` (it calls `.strip()`, so a list crashes it), and MLX prefixes the same string to `initial_prompt`. `test_faster_whisper_hotwords_parameter_is_a_string` pins that contract.
- **Compute type:** `resolve_compute_type()` maps `auto` to `float16` on CUDA and `int8` on CPU; explicit values pass through.
- **MLX (Apple Silicon):** `use_mlx` = `auto` (use MLX if `mlx-whisper` imports), `true` (require it), `false` (faster-whisper CPU). Models come from `mlx-community/whisper-*-mlx` via `_MLX_MODEL_MAP`. MLX has no hotwords param, so hotwords are prefixed into `initial_prompt`; `vad_filter` is ignored. `verbose=False` is passed for its progress bar (see "Job progress display").

### Module-level model caches
`transcriber._model`, `diarizer._pipeline`, `speaker_manager._embedding_model`, and `word_alignment._fa_model`/`_fa_processor` are module globals so folder runs and the web server don't reload multi-GB models per file. Tests reset them to `None`.

- **Cache keys:** each cache records its load parameters and reloads on mismatch (`_model_key = (model_size, device, compute_type)`, `_pipeline_device`, `_embedding_device`, `_fa_device`). Without this, the web server would keep the first job's model forever.
- **No poisoned cache:** loaders build into a local and publish to the global only after device checks and `.to(device)` succeed. The old reference is dropped before loading the replacement so two models are never resident at once.
- These globals are not thread-safe, which is why the web queue runs one job at a time. With `ml_worker=true` the four GPU caches (`_model`, `_pipeline`, `_embedding_model`, `_fa_model`/`_fa_processor`) live in the warm child instead; the server process holds them only for live recording and non-delegated jobs.

### Parallel stage processing (`parallel_stages`)
With `parallel_stages=True` (default off), transcription and diarization run in `ProcessPoolExecutor(max_workers=2)`; each subprocess has its own model globals. The job's thread polls the results and checks for Stop, which terminates both processes.

Progress reaches the web UI through IPC:
1. A `multiprocessing.Manager().Queue()` is passed to each worker. A plain `multiprocessing.Queue` can't be pickled under macOS's spawn start method.
2. Workers set a `progress.QueueReporter(queue, channel)` before any ML import, sending `(channel, "log"|"bar", message)`.
3. A drain thread in the parent sends `"log"` through `progress.log()` with the calling thread's reporter and writes `"bar"` frames to stderr, de-duplicated per channel.

Worker functions are module-level so they pickle. With `--workers N`, total processes are N×2.

### Job cancellation / ML worker (`ml_worker`)
Cancel only sets `job._cancel_event`, and the job thread can't notice until it next reports progress — a long model call keeps the GPU busy until the stage ends. With `ml_worker=true` (default) the web queue proxies the four GPU functions — `transcriber.transcribe`, `diarizer.diarize`, `word_alignment.align_words`, `speaker_manager.extract_embedding` — into one warm spawned child (`multiprocessing.get_context("spawn")`, same on every OS). Stop `terminate()`s the child, freeing the GPU at once; the next job respawns it and reloads the models.

- **What moves:** only those four functions. `pipeline.process_file`, `match_speakers`, enrollment, relabel, ffmpeg, and every DB/registry/transcript write stay in the server. The worker never opens `wisper.db` and never writes files. All four take and return picklable values.
- **What doesn't:** the CLI never delegates (no `delegating()` block), live recording keeps its own in-process model, request threads and the worker child itself see `active() is None`. `ml_worker=off` runs everything in-process exactly as before.
- **Which jobs:** transcription (`run_transcription_job`), every enroll job (`run_enroll_job` and its standalone/recording/wizard paths), and relabel (`run_relabel_job`). LLM, journal, and live jobs never delegate (no GPU work), and the CLI never does.
- **Delegation is thread-local.** The job runner wraps the call in `ml_worker.delegating(worker, cancel_event, on_log, on_bar)`, cleared in `finally`. Each guarded function starts with `delegated_call(...)`: active → send to the worker and return; else → run locally.
- **Waiting stays in the job thread.** `MLWorker.call()` polls the result with a short timeout, drains the log/bar queue each pass, and checks `cancel_event` and the child's liveness. Logs go to `progress.log` so `jobs`' capture still records them; bars set `job.progress`. On cancel: `terminate()` → `join(timeout)` → `kill()` if alive → mark dead → `InterruptedError`, which the existing runner path turns into Cancelled. No helper/drain thread: `capturing_write` must run on the job's own thread, or it raises.
- **Errors:** the child sends the exception's type name and message. The parent re-raises `RuntimeError`, `ValueError`, `FileNotFoundError`, `MemoryError`, and `ImportError` by name, and a plain `RuntimeError` for anything else (torch/pyannote exceptions often don't unpickle). A child that exits without replying raises `RuntimeError("ML worker exited unexpectedly")`; the next call respawns.
- **Last log lines.** Logs and the reply use separate queues, so the child puts an end marker behind its logs and `call()` reads up to it before returning.
- **A killed server.** The child waits on its parent process in a thread and exits when it is gone.
- **Shutdown:** `JobQueue.stop()` cancels the worker task; the `asyncio.CancelledError` path in `_worker` marks an unfinished job interrupted (one that has just finished keeps its result) and sets `job._cancel_event` before `MLWorker.stop()`. The event lets an LLM job inside `cancel_scope` return on its own within ~1 s; job threads run in the default executor and are joined at interpreter exit, so an unstopped LLM stream blocks exit. `app.py`'s lifespan already calls `job_queue.stop()`, and `cli/server_cmd.py` passes `timeout_graceful_shutdown=3` to `uvicorn.run` so the open job-page SSE streams don't hold graceful shutdown open. The child never outlives the server.
- **`parallel_stages` is ignored while delegating:** the worker runs the stages one after another, and its pool would start from the server (outside the warm worker) so Stop couldn't kill it. `_transcribe_and_diarize()` checks `ml_worker.active()` before choosing the parallel path.
- **Cost:** the first delegated call after start or a cancel loads its models in the child (seconds to tens of seconds). The server process doesn't hold models for these jobs.

### Parallel folder processing (`--workers N`)
`process_folder()` uses `ProcessPoolExecutor` (model globals aren't thread-safe). `workers` is clamped to 1 unless the resolved device is `cpu`, since GPU memory can't be shared across processes. Outputs that already exist are detected up front and returned in `skipped`; the function returns `(successes, skipped, errors)`.

### torch version
`torch>=2.8.0` (pyannote 4.x minimum). The GPU image installs CUDA builds from `https://download.pytorch.org/whl/cu126` *before* the package, as `setup.ps1` does, so PyPI's CUDA 13 torch and its `nvidia-*` libraries are never installed alongside. The CPU image installs torch/torchaudio from `https://download.pytorch.org/whl/cpu` before the package for the same reason: PyPI's Linux torch wheels depend on ~3 GB of `nvidia-*` CUDA libraries.

### Database (`db.py`)
`<data dir>/wisper.db`, stdlib `sqlite3`, no ORM. It holds profiles, campaigns, the transcript registry and per-transcript speakers, journal entries, recordings, job history, and the search index. Transcripts, summaries, journals, and audio stay files (they're the product; users edit them in Obsidian). Every change is one `db.transaction()`, which also serializes other processes, so there is no file locking.
- **One way in.** Every connection comes from `db.connect()`, which sets `foreign_keys=ON` (off by default, per connection), `busy_timeout=5000`, and the rollback journal (`journal_mode=DELETE`, which works on any filesystem including Docker Desktop bind mounts, where WAL misbehaves). A test fails if any other module calls `sqlite3.connect`.
- **Connection per unit of work.** `with db.transaction() as conn:` opens, runs `BEGIN IMMEDIATE`, commits or rolls back, and closes. Connections are `autocommit=True`, so nothing commits implicitly. `BEGIN IMMEDIATE` takes the write lock up front: a deferred read-then-write gets `SQLITE_BUSY` on lock upgrade without waiting. No connection is cached, so `WISPER_DATA_DIR` changes (tests) just work. Never hold a transaction across ML or LLM work. The capture hot path passes a 500 ms busy timeout (see "Recording layer").
- **Migrations** run on first `connect()` when `PRAGMA user_version` is behind. Each is DDL plus an optional legacy-import step, applied with the version bump in one `BEGIN IMMEDIATE` transaction with `foreign_keys=OFF` (the pragma is a no-op inside a transaction, so `migrate()` sets it before `BEGIN`; a table rebuild's `DROP TABLE` would otherwise cascade-delete child rows). `PRAGMA foreign_key_check` is the only foreign-key enforcement and must be empty or everything rolls back. A second process waits on the lock, then sees the new version and does nothing. Upgrading an existing DB first snapshots it to `backups/wisper-v<N>-<time>.db` (backup API on a second connection, after the migrator holds the lock), then keeps only the newest five snapshots by their parsed timestamp. The server lifespan reads `db.schema_version()` before its first `connect()` and, when it rose, `app._report_upgrade()` logs the upgrade and the snapshot path at WARNING (no INFO handler runs outside debug mode); when the upgrade crosses v11 with a misplaced session it also points at `wisper storage trim --apply`, and after an upgrade from before v9 it runs `storage_trim.plan()` and suggests `wisper storage trim` when the plan has any action other than organizing. An import step copies its legacy files to `backups/pre-sqlite-v<N>-<time>/` first and writes `import-report.txt` there. **Shipped migrations are frozen:** a schema change is a new version.
- **Guards**, each refusing with a user-facing `db.DatabaseError` (the CLI prints it without a traceback; the server refuses to start):
  - SQLite ≥ 3.43 with FTS5 contentless-delete, checked once per process.
  - Downgrade: a DB newer than the code refuses; an old build must not write a newer schema.
  - Dev data: a branch that has to reshape unreleased migrations sets `SCHEMA_FROZEN = False`, and such a build refuses to migrate the platform-default data dir (work on a copied `WISPER_DATA_DIR`). `db.REQUIRE_OUTPUT_ENV` (true while unfrozen) also makes `connect()` refuse any data dir whose output root lies outside it unless `WISPER_OUTPUT_DIR` is set: a copied `config.toml` still names the real `output_dir`. The check reads the copy's `config.toml` through `config.resolve_output_root`, the same rules the app uses, and an unreadable config refuses too. `db status|backup|dump` skip it. A refused run leaves the disk untouched: a command that only needs the path resolves it with `config.get_output_root()` (never creates) — never `path_utils.get_output_dir()`, whose `mkdir` would run before the guard. When the guard passes, the command's own `db.connect()`/`get_output_dir()` creates what it needs. `test_schema_frozen_on_main` fails on `main` or a PR into it unless the flag is `True`.
  - Runtime lease (`runtime_leases`): a host process and a Docker Desktop container writing one DB corrupts it (file locks don't cross the VM). `connect()` records a `host` or `container` lease (container = `/.dockerenv`; `crosses_vm` = `/proc/version` contains `linuxkit`) and refreshes it at most every 30 s; the server also runs `db.Heartbeat` every 60 s. Startup refuses only when the *other* runtime's lease is under 2 minutes old and the container lease crosses the VM, so native Linux Docker is never blocked. Advisory: two processes starting in the same second could both pass.
- **Schema by version** (DDL is the `_V<N>_DDL` strings in `db.py`):
  - **v1** `migrations` (append-only log; `user_version` is authoritative), `runtime_leases`. Pins an existing install's CWD `./output` into `output_dir`.
  - **v2** `profiles`, `campaigns`, `campaign_members`, `transcripts` (the registry: one row per NFC stem under the output root, `missing_since` when its `.md` is absent), `campaign_transcripts` (one campaign per transcript, `UNIQUE(campaign_id, position)`; v11 folds it into `transcripts`). Imports `speakers.json`, `.npy` embeddings, and `campaigns.json`.
  - **v3** `journal_entries` and the stale-journal trigger (see "LLM Post-processing").
  - **v4** `transcript_speakers` (label, display name, `source` auto|manual, embedding + space). Imports every `_diar.json` (backed up under `backups/pre-sqlite-v4-*/output/`, then slimmed to its segments; an `input_path` from another machine or a host path seen from Docker is matched by file name in the output root; audio outside it is not recorded and is reported; a sidecar `campaign` whose transcript has none associates it).
  - **v5** recordings and their subtypes and children (see "Recording layer"). Imports `recordings.json` and each `metadata.json`.
  - **v6** `jobs` (see "Job Queue").
  - **v7** `search_index_state`, `search_blocks`, `search_fts` (see "Search index").
  - **v8** `transcript_titles`, an FTS5 index over `transcripts.stem` (see "Search index"), filled from the existing rows.
  - **v9** `files`: one row for every file wisper owns.
    - A row has exactly one owner (transcript, recording, profile, or campaign), and the kind decides which: `transcript`, `summary`, `sidecar`, `excerpt`, `excerpt_text`, `audio`, `backup` belong to a transcript; `combined`, `per_user`, `live_draft`, `listen` to a recording; `reference_clip` to a profile; `journal` to a campaign.
    - `root` is `output` or `data` and follows the kind: transcript-owned files and journals are under the output root, the rest under the data dir. The default output root (`<data>/output`) is inside the data dir, so the path alone can't say which root a file is under.
    - `rel_path` is the on-disk spelling, POSIX-separated, and unique per root. It is stored, not derived, because a transcript's files can move (a rename, a campaign folder). This is the one exception to "derived values aren't stored"; CHECKs pin the paths that are derivable (`combined`, `per_user`, `live_draft`, the clip) and a trigger moves a clip's row when its profile key changes.
    - `label` distinguishes the per-speaker kinds (`excerpt`, `excerpt_text`) and per-track `per_user` rows (a track is one row for its directory, with NULL `size`). A unique index per owner enforces one row per (kind, label).
    - `size` and `mtime_ns` are the last observed values, both NULL until first stat. They are kept when the file goes missing, so a file renamed outside wisper can be recognised by them.
    - Imports each non-NULL `transcripts.audio_rel_path` as an `audio` row. A value that is empty, has a subfolder, or ends in `.md` is the user's own file; a value the CHECKs reject, or one already registered to a lower-id transcript, is skipped too. Each skip is reported.
  - **v10** drops `transcripts.audio_rel_path` (DDL only). The `audio` row in `files` is the one place a transcript's audio is recorded.
  - **v11** campaign folders. A campaign owns a folder under the output root, and a transcript records its campaign.
    - `campaigns.folder` is the stored folder name, unique ignoring ASCII case; `folder_pending` is a folder rename in progress; `folder_claimed` is 1 once wisper owns the folder (it made it, or found it absent or empty). Migrated campaigns start unclaimed.
    - `transcripts.campaign_id` and `position` hold the assignment. A CHECK ties them together (both set or both NULL). Stem uniqueness is per campaign (`transcripts_stem`) and among unassigned transcripts (`transcripts_root_stem`), through two partial unique indexes, so the same name can exist in two campaigns. `transcripts_stem_any` serves lookups across campaigns. `id` is `AUTOINCREMENT`, so a deleted id is never reused.
    - `transcripts.campaign_id` has no `ON DELETE` action: a campaign is emptied before it is deleted.
    - `journal_entries` references `transcripts(campaign_id, id)`, so a journal only holds sessions of its own campaign. A trigger deletes a moved session's entry, and the existing delete trigger marks the old journal stale.
    - `files` rows for a `journal` live under the output root at `<folder>/<folder> Journal.md`; output paths are at most one folder deep.
    - Names are chosen by `_v11_import` with a frozen copy of the sanitizer (`campaign_paths.folder_name` is the live one). The import gives every transcript a stat-less `transcript` row at `<stem>.md` and moves no files.
    - `jobs_active` is a partial index on pending and running jobs.
  - **v12** rebuilds `files` only, widening the `combined` path CHECK to accept `recordings/<id>/combined.wav` or `combined.flac`. It changes no row and no file: the conversion is a storage-trim action, never a migration. The rebuild mirrors v11 (same columns, every other CHECK, FKs, indexes, and the profile-key trigger); the migration runner keeps foreign keys off across the DROP TABLE and a `foreign_key_check` runs before commit.
  - **v13** drops `recording_devices`. Device names were display-only (the detail page's `mic:`/`sys:` lines and the recordings API's `devices` field, both removed); the capture threads hold the device ids in memory, so nothing else reads the table.
  - **v14** adds the campaign digests (see "Campaign digests"): it rebuilds `files` (mirroring v12) to add the `combined_summary` and `recap` kinds, their path CHECKs, the recap-label CHECK, and the widened `files_campaign` unique index `(campaign_id, kind, coalesce(label, ''))`; adds `campaign_digests` and `campaign_digest_sessions` (both `ON DELETE CASCADE`); and rebuilds `jobs` to add the `campaign_summary` and `campaign_recap` types. No row or file changes; the rebuilds mirror v11/v12 (same columns, every other CHECK, FKs, indexes, and triggers), and the runner keeps foreign keys off across the DROP TABLE.
  - **v15** adds the recording-owned `listen` kind (`recordings/<id>/listen.flac`, path CHECK `rel_path = 'recordings/' || recording_id || '/listen.flac'`) with one more `files` rebuild mirroring v14. No row or file changes.
  - **v16** campaign roots (see "Campaign roots"). `campaigns` gains `root_path` (NULL: the folder is under the output root), `subfolder` (default `Transcripts`), and `root_path_pending`/`subfolder_pending`/`root_move_pending` for a root move; `campaigns_root` makes `(root_path, subfolder)` unique ignoring ASCII case. `files` is rebuilt (mirroring v15) with a third root, `campaign`, whose `rel_path` is `<campaign id>/<file name>` (never deeper); a campaign-owned `campaign` row must name its own campaign. The transcript-folder kinds may be `output` or `campaign`; the non-Markdown companions (`audio`, `sidecar`, `excerpt`, `excerpt_text`, `backup`) may also be `data`, only as `transcript-files/<transcript id>/<name>` (no deeper). A `BEFORE DELETE` trigger on `campaigns` refuses to delete a campaign whose folder still holds another owner's rows, so a reused campaign id can never inherit them. No row or file changes.
  - **v17** campaign vocabulary. `campaigns` gains `vocabulary` (`TEXT NOT NULL DEFAULT ''`, at most 20 000 characters): one term per line, written by `campaign_manager.set_campaign_vocabulary()`. No row or file changes.
- **File registry** (`file_registry.py`) is the only code that writes `files` besides the v9 import.
  - Write sites register with `add_if_owned()`, which never raises: no owner, or a path outside the kind's root (a CLI `--output`), registers nothing, so CLI use outside the roots keeps working.
  - `add()` looks up the path first, then the owner's slot, then inserts, because an upsert on `(root, rel_path)` can't express the owner's existing row conflicting on its own index. It returns the path it replaced.
  - Paths compare NFC, and casefolded where `is_case_insensitive(root)` is true. `rel_path` keeps the on-disk spelling.
  - Deleting an owner reads `paths_for_delete()` inside its transaction (the cascade removes the rows), then calls `unlink_paths()` after the commit. `unlink_paths()` returns what it couldn't delete, because Windows refuses to delete a file another program holds open.
  - Each write site registers right after the file exists: `register` and `save_summary` in `transcript_store`; `write_sidecar`; the excerpt clips; refine's `.md.bak`; the reference clip; the journal; and a finished capture (`recording_manager.register_capture_files()`, shared by local and Discord finalise, and `recover_recording`). `set_audio()` is the only way an `audio` row changes, and it deletes the file it replaces after its commit. `audio_path()` answers "where is this transcript's audio": its `audio` file, else its recording's combined track (`combined.flac`, or a legacy `combined.wav`).
  - `move()` runs after the owner's transaction. It moves the file first and updates the row second, and moves the file back if the update fails, so the row and the disk agree after any failure.
  - `sync()` scans the output root and each claimed campaign folder (under the output root or a campaign root) with no transaction open, then writes in batches of at most 50 rows with compare-and-set. It registers pattern files whose owner exists (the transcript whose `.md` is in that folder) and whose slot is empty, refreshes changed stats, and lists missing and unclaimed files. It never deletes and never raises. It never registers a `.flac` as audio, since that may be the user's own file; an unclaimed folder's files are never read. A row under a campaign root that isn't there right now (`Roots.reachable`) is skipped, never reported missing.
  - `reconcile()` runs `sync()` after its transaction: always at startup and in the CLI, at most every 30 s per directory pair on page loads (with a 500 ms busy timeout, so a page view never waits on a busy database). A rename forces the sync past that throttle. The last report per directory pair is cached for `last_report()`.
- **Schema principles** (tested in `test_schema.py`):
  - Normalized to 3NF/BCNF; derived values aren't stored. A recording's `transcribing`/`transcribed` status, segment paths, the combined path, marker `elapsed_s`, and unbound Discord speakers are all computed.
  - Every ordinary table is `STRICT` (FTS5's virtual and shadow tables can't be; `test_every_table_is_strict` tells them apart with `PRAGMA table_list`). Integrity lives in the DB: `NOT NULL`, `CHECK` on every enum and paired-nullable column (embedding + space), and `UNIQUE` for every one-to-one rule (one Discord account per member per campaign, one recording per transcript, campaign order positions). Discord ids are digits only.
  - Subtypes are enforced by composite FKs: Discord-only rows (`recording_discord`, speakers, rejoins) reference `recordings(id, source)`, so a local recording can't carry Discord rows and vice versa.
  - Every FK child column is indexed (an unindexed child makes a cascade a full scan). Surrogate integer ids for everything user-renamable, so a rename is one `UPDATE`; UUIDs for recordings and jobs, which are in URLs.
  - Redundancy only where a constraint pins it: `journal_entries.campaign_id` (its composite FK to `transcripts(campaign_id, id)` makes it equal the transcript's current campaign), and the subtype tables' constant `source` columns.
  - Deliberate non-derivations: `profiles.key` (alternate key: URL slug and clip filename), `transcript_speakers.display_name` (the name as written in that `.md`, which a profile rename doesn't rewrite), `recording_speakers.profile_id` (who that Discord user was when captured), and the search index.
  - `jobs` subject columns record only the job's direct subject, `ON DELETE SET NULL`, so history survives deletes. `jobs.params_json` is the one multi-valued column (an audit snapshot, never queried by field, constrained to a JSON object).
  - Timestamps are ISO-8601 UTC `TEXT` (recordings carry microseconds); booleans are `INTEGER CHECK IN (0,1)`; enum `CHECK`s mirror the Python constants (`test_enum_checks_mirror_python_constants`).
- **Legacy import** (`legacy_import.py`, frozen): files are copied to the backup dir, imported, and deleted after the commit (a leftover after a crash is deleted on the next start). Dirty data is repaired or dropped and listed in `import-report.txt`: members without a profile, duplicate or non-numeric Discord ids, a stem in two campaigns or with a path separator, missing embeddings, bad dates. An unreadable top-level file aborts the migration, naming the file.
- **File/row ordering rule:** the `.md` is the existence marker, the row follows it, and companion files follow the row. See "Output directory" for how `transcript_store` applies it. For files owned by a profile, recording, or campaign row, the same rule reads their paths (`paths_for_delete()`) inside the delete transaction, because the cascade removes the rows, and unlinks after the commit.
- **Stored paths** are relative to their `root` (the output root, the data dir, or for `campaign` the folder of the campaign named by the path's first component) and POSIX-separated. `db.to_rel()`/`from_rel()` are the only converters; they resolve symlinks on both sides and reject absolute paths, backslashes, and `..`.
- **Inspection:** `wisper db status` (read-only: never migrates or claims a lease) reports version, `integrity_check`, `foreign_key_check`, leases, and schema drift (the live schema compared with this build's DDL replayed in memory; a DB made by an unmerged branch build shows as drift). `wisper db backup`, `wisper db dump`, `wisper db reindex`.

---

## LLM Post-processing

### Shapes
- **`refine.py` — surgical.** `fix_vocabulary()` asks for `{original, corrected}` pairs in ~25-line batches and accepts only substitutions close to a known hotword or enrolled name (`difflib.get_close_matches`, cutoff 0.7); freeform rewrites are rejected with a `UserWarning`. `identify_unknown_speakers()` uses a 20-line window with 5-line overlap and keeps suggestions with confidence ≥ 0.75 that name an enrolled profile — never auto-applied.
- **`summarize.py` — generative.** One structured-JSON call → `SummaryNote` (summary, loot, NPCs, follow-ups), rendered as an Obsidian sidecar with frontmatter (`type: session-summary`, provider, model, `refined`). Names become `[[wiki-links]]` only when they match an enrolled display name or a name in its notes, to avoid orphan vault pages.
- **`journal.py` — campaign-scoped, incremental.** `update_journal()` folds **one** session at a time: `[current journal] + [one .summary.md]` → rewritten journal. Prompt size is independent of campaign length. Folded sessions are `journal_entries` rows (migration v3 imports them from a JSON-era journal's `journaled_sessions:` frontmatter). The journal file doesn't carry the list; `export_journal()` adds it back for downloads and `--export`. `unjournalled_sessions()` returns campaign transcripts with a summary and no entry. A fold never modifies session summaries.
- **Journal write rule.** Body (file) and entries (rows) are two stores. A fold runs the LLM outside any transaction, writes `<folder> Journal.md.wisper-pending` beside the journal, then in one transaction inserts the entry and sets `campaigns.journal_sha256` to the pending file's hash (the commit point), then `os.replace`s it into place. The transaction also checks that `journal_sha256` and the file on disk still have the hash the fold started from. When they don't (another fold, or an edit saved in Obsidian during the LLM call), the session is folded again from the new text, up to `_FOLD_ATTEMPTS` times, so neither is lost; a `fresh` fold replaces the file whatever it holds. `_FILE_LOCK` covers the pending file, commit, and move, so a page load's `sync_journal()` can't take the pending file for a leftover; if another process removes it, the fold writes the journal from memory. `sync_journal()` runs before every read: a pending file whose hash matches is a committed fold that crashed before its move (moved into place); any other pending file is deleted; a missing journal file in a claimed, present folder resets the entries (fresh start; an absent folder or output root means "unavailable" and changes nothing); a different hash means the user edited it, which is adopted.
- **Journal location.** The journal is `<output root>/<folder>/<folder> Journal.md` (`<root_path>/<subfolder>/<folder> Journal.md` for a campaign root: the name always comes from `campaigns.folder`, never the directory), found through `journal_path()`: the registered path, else that path when `folder_claimed = 1`, else `None`. wisper never reads, adopts, or deletes a file in a folder it hasn't claimed. A journal left at `<data>/campaigns/<slug>/journal.md` is moved by `adopt_legacy_journal()` the first time it is read, and at startup (`adopt_legacy_journals()`): it copies through a verified temp file (the data dir and output root can be different volumes), registers the target, and keeps the old file as `journal.md.v11-adopted`. A different journal already in the folder leaves both files alone (`kept`), and `update_journal()` then fails with `journal_legacy_pending`; a folder holding other files fails it with `journal_folder_taken`, an absent output root with `journal_output_unavailable`.
- **Stale journal.** `journal_entries` has a composite FK to `transcripts(campaign_id, id)`, so an entry always belongs to the campaign that holds the transcript. Moving, unassigning, or deleting a folded transcript deletes its entry (a move through a `BEFORE UPDATE OF campaign_id` trigger), and a trigger on that delete (it also fires on cascades) sets `campaigns.journal_stale_since`. Renaming a folded transcript marks it stale too. `register(origin="job")` on a folded transcript (overwrite, re-transcribe) sets it too. The journal text is never edited automatically; the Campaign and Journal pages show a banner and `wisper campaigns show` prints it. `campaign_manager._write_order()` writes positions in two steps; a row whose `campaign_id` doesn't change fires nothing, so reorders don't mark anything stale.
- **Rebuilds.** Both fold in campaign order into a journal that starts over. The reset happens inside the first successful fold, not before it: `update_journal(fresh=True)` prompts with an empty journal and, in the same transaction that records its entry, forgets the old entries and journal file row (clearing the stale flag the trigger just set); after its move it deletes the legacy journal files. So a rebuild that folds nothing leaves the old journal and its entries as they were. Only a campaign with no sessions at all is reset outright (`reset_journal()`). A missing transcript or an unusable response (`LLMResponseError`) skips that session (`RebuildResult.skipped`); `LLMUnavailableError` (provider unreachable, key rejected) stops the rebuild and propagates, since every later call would fail too. The journal job fails on it (`LLM_UNAVAILABLE_ERROR`), and fails with `NOTHING_FOLDED_ERROR` when sessions existed but none folded; the CLI exits non-zero in both cases. `refold_campaign()` (default; web **Rebuild journal**, CLI `--rebuild`) folds each session's existing `.summary.md`, summarizing only sessions without one — one call per session, and summary edits survive. `rebuild_campaign()` (web **Rebuild from transcripts**, CLI `--rebuild --resummarize`) re-summarizes everything first — two calls per session. Both run as `JOB_CAMPAIGN_JOURNAL` (`rebuild`/`resummarize` kwargs) behind a confirmation showing the call count.

Campaign fold order is `Campaign.transcripts` order — **insertion order**, not a date. `reorder_campaign_transcript()` (swap up/down) and `set_campaign_transcript_order()` (full permutation, else `ValueError`) fix it.

### Campaign digests (`campaign_digest.py`)

A digest is never written over a file registered to anything else (`_check_target_free`, before the LLM call): a session at the digest's name raises `DigestLocationError("digest_name_taken")`.
Two bounded, whole-campaign artifacts built from the same per-session `.summary.md` sidecars, in the campaign's folder (campaign-owned `files` rows, so a folder rename carries them): the **combined summary** (`<folder> Combined Summary.md`, one per campaign, overwritten on each run) and the **"Previously on…" recap** (`<folder> Recap — <stem>.md`, one per newest session, so history is kept and a rerun for the same stem replaces that one file). Both live under `output`; `recap` carries its newest session's stem in the file row's `label`, which is why the `files_campaign` unique index keys `(campaign_id, kind, coalesce(label, ''))` (v14).

- `summarized_sessions()` mirrors the journal's discovery but returns every session with a summary, in campaign order; `recap_sessions(n)` takes the last 1–3 (`clamp_recap_sessions`, default 1). `combined_summary_path()`/`recap_path()` resolve the registered path, else the derived name in a claimed folder, else None.
- Each generation records a `campaign_digests` row (campaign, kind, `file_id`, `generated_at`, provider, model) plus one `campaign_digest_sessions` link per covered session, in one transaction (LLM work is done first). Re-recording a file replaces its digest row and links.
- **Combined-summary staleness** (`combined_summary_stale_since()`): the campaign's summarized sessions differ from the digest's session set, or a covered session's summary file's mtime is later than `generated_at`.
- **Generation.** `generate_combined_summary()` runs one LLM call over every summarized session's summary; `generate_recap()` over the last 1–3. Both render YAML frontmatter (`type: campaign-combined-summary` / `campaign-recap`, campaign, generated_at, provider, model, sessions), write with `atomic_files.atomic_write_text`, register the file, and record the digest (LLM work outside any transaction). The recap system prompt fixes the shape: 200–400 words, prose, spoiler-free, player-facing. Both run as jobs (`JOB_CAMPAIGN_SUMMARY` / `JOB_CAMPAIGN_RECAP`) and CLI commands, behind a campaign folder that must exist; an LLM failure is soft-failed (generic job error, nothing written).
- A campaign delete removes the digests' rows in both modes; **Delete everything** also unlinks their files through `paths_for_delete`, while **keep the files** leaves them on disk untracked, exactly like the journal. A kept folder holding only this campaign's own documents (journal, combined summary, recaps) is re-claimed on re-create and each document is registered then (see **Campaign create**). The recap label's stem cannot collide with the journal or combined-summary name (`validate_new_stem()` refuses stems ending in `.md`; the rename refuses a stem equal to either document's name without `.md`). A folder rename renames the digests like the journal, and registers an unregistered digest before moving it.
- **Search:** the digests are not indexed. `search_index_state` keys off `transcript_id` and covers only a transcript's own `transcript`/`summary` files; journals aren't indexed either. Indexing campaign-level documents needs a new state shape (a campaign/file owner).
- **Web.** `POST /campaigns/{slug}/summarize` and `POST /campaigns/{slug}/recap` (with a `sessions` field clamped to 1–3) submit the jobs and redirect via `job.id`. The Campaign page's combined-summary panel shows both buttons (disabled with no summarized session), the stale notice, the >40-session warning, and recap links newest first. `GET /campaigns/{slug}/summaries/{file_id:int}` and `.../download` resolve the digest from the database by an integer `files.id` that must belong to the campaign (no name reaches a path) and render it as sanitized markdown, like the journal page.

### Clients (`llm/`)
- **Cut-off replies are errors.** Every client raises `LLMResponseError` when the provider reports that a length limit ended the reply, so a truncated journal or summary is never saved. OpenAI and Google get no output limit (the model's own applies); Anthropic requires one, 20,000, just under what its SDK allows without streaming.
- **Stop during an SDK call.** `base._run_cancellable()` runs the blocking call in a daemon thread and polls the cancel scope; on Stop the thread is abandoned and no further call starts.
- **Anthropic JSON replies use structured outputs** (`output_config.format`, SDK 0.77 or later), which every current Claude model accepts; several refuse a forced tool call. Claude may leave out an optional property, so `_strict_schema()` makes each one required (arrays may be empty, other values null) and `_without_nulls()` drops the nulls again, so callers see the same shape from every provider. A reply that stops with `refusal` or `schema_enforcement_failed` is an `LLMResponseError`.
- **Anthropic gets no `temperature`:** Claude 4.7 and later answer 400 to any but the default.
- **The Config page asks a provider for its models or status in a thread,** so a slow address holds up only that request.
- **`config.llm_endpoint_for(provider, config)`** resolves `llm_endpoint`, which Ollama and LM Studio share: another provider's default address counts as not set.
- One `LLMClient` ABC (`complete()`, `complete_json(schema)`); provider JSON mechanics are internal.
- SDKs are imported inside each client, so an Ollama-only install never hits an SDK import error; a missing SDK raises `LLMUnavailableError` with an install hint.
- **Local servers' streaming (`streaming.StreamingClient`):** a client supplies its URL path, payload, hints, and `_read_line()`, which turns one line into a `StreamLine` (token, error, cut off, finished). The base does the rest: `httpx.stream()` with a connect/write timeout and a per-chunk read timeout (`_STREAM_IDLE_TIMEOUT`, 600 s); prints a `·` per 50 tokens through `progress.status_stream()`. httpx applies the read timeout to each socket read, so a long response that keeps streaming never trips it, but a stream that stalls without sending bytes fails within 10 minutes with `LLMUnavailableError` ("No response from <model>…"). Errors are split into connect failure ("daemon running?"), 404 ("model not found — `ollama pull`"), read timeout, and other HTTP errors.
- **Retry on empty content:** reasoning models (Ollama, LM Studio) can stream a `thinking` field and no `content`, which reads as an empty response. `LLMClient._retry_on_empty` retries the call twice more (after 5 s, then 10 s), logging one line per retry via `progress.log` (never `job.error`), and raises `LLMResponseError` if it stays empty. Only empty content retries; a non-empty response whose JSON does not parse fails at once. The stream loop also reads a chunk's `error` field and raises `LLMUnavailableError` with the provider's message immediately, with no retry.
- **Ollama Cloud:** either keep `llm_provider = "ollama"` and pick a `-cloud` model (the local daemon proxies with `ollama signin` credentials), or use `llm_provider = "ollama-cloud"` with `OLLAMA_API_KEY`, which calls `https://ollama.com/api/chat` directly.
- **LM Studio:** OpenAI-compatible API on `:1234`, SSE streaming with the same `_STREAM_IDLE_TIMEOUT` read timeout on each chunk, `response_format: json_object`.
- **Cancellation (`cancel.py`):**
  - `cancel_scope(event)` is thread-local, nests, and restores the previous value on exit (same shape as `ml_worker.delegating()`). `raise_if_cancelled()` raises `InterruptedError` when the scoped event is set; unscoped code (CLI, request threads) never raises.
  - The LLM job runners enter `cancel_scope(job._cancel_event)`. The journal, summary, recap, refine, and summarize jobs do it through `web/jobs/llm.py`'s `_llm_job()`, which also installs the reporter and sets the job's final state and generic error.
  - The streaming clients read `httpx.stream` in a daemon thread; the caller polls the cancel event every 0.25 s and raises at once. The read is abandoned rather than woken, because a cross-thread close doesn't reliably wake a blocked `recv`; the idle timeout ends it.
  - Progress writes happen on the caller's side, so an abandoned reader can't write into a later job's log. Reader errors re-raise in the caller unchanged.
  - `_retry_on_empty` checks before each attempt and waits on the event instead of `time.sleep` when scoped.
  - A Stop during chained post-processing ends only the LLM step: the transcript is already saved, so the transcription job completes (logging "Post-processing cancelled") and its on-complete callback still runs.

### Invariants
1. YAML frontmatter is never sent to the LLM and is preserved byte-for-byte (`parse_transcript()` keeps the raw string).
2. `refine` is dry-run by default; `--apply` writes `<stem>.md.bak` first. The CLI and web jobs write through `refine.apply_edits_to_file()`, which applies the substitutions to the transcript as it is when the LLM finishes, so names and corrections saved meanwhile stay (and are in the backup). `summarize` won't overwrite a sidecar without `--overwrite`.
3. Cloud providers are opt-in; the default is local Ollama.
4. A provider failure never reports success. A standalone refine, summarize, journal, or digest job fails, with `LLM_UNAVAILABLE_ERROR` for `LLMUnavailableError` (unreachable, key rejected, missing SDK) or `LLM_RESPONSE_ERROR` for `LLMResponseError`; the CLI exits non-zero. Soft-fail is kept only where earlier work is already saved: refine/summarize chained after a transcription (`_do_llm_work(soft_fail=True)`) log the error and the transcription job completes; `fix_vocabulary()`/`identify_unknown_speakers()` return partial results when the provider drops after their first chunk (on the first call it propagates); `fix_vocabulary()` also reports and skips a chunk whose reply is unusable, and raises if every one was; `summarize --refine` still produces a summary (with `refined: false`) if refine fails.
5. API keys: env var first, then config; masked as `***` in `wisper config show`.
6. The CLI runs refine/summarize synchronously with a dry-run preview; the web runs them as queued jobs with no dry-run. The difference follows the surface, not a missing feature.

### Single sources of truth
- `config.py`'s `LLM_PROVIDERS`, `_LLM_DEFAULT_MODELS`, `_LLM_DEFAULT_ENDPOINTS`, and `_LLM_API_KEY_ENV` are the only provider tables. The CLI wizards, `llm.get_client()`, and the `--provider` choice list all derive from them.
- `config.get_output_root()` is the only output-root resolver (`WISPER_OUTPUT_DIR`, then the `output_dir` setting, then `<data dir>/output`); it never creates the root and never looks at the working directory. `path_utils.get_output_dir()` wraps it for the callers that must have it exist (a fresh install, a user-named `-o`).
- `config.MODEL_SIZES`, `DEVICES`, and `COMPUTE_TYPES` back both the CLI `click.Choice` lists and web-form validation.

---

## Data Storage

All user data lives in the OS user data dir unless `WISPER_DATA_DIR` is set. `config.get_data_dir()` is the only resolver.

| Context | Path |
|---------|------|
| Windows | `%APPDATA%\wisper-transcribe\` |
| macOS | `~/Library/Application Support/wisper-transcribe/` |
| Linux | `~/.local/share/wisper-transcribe/` |
| Docker | `/data` (`WISPER_DATA_DIR=/data`) |

```
<data dir>/
├── config.toml
├── wisper.db                        SQLite database (see "Database")
├── backups/                         pre-migration DB snapshots and legacy-file copies; `wisper db backup` default
├── server.json                      bind address of a running `wisper server` (read by `wisper record`)
├── profiles/
│   └── embeddings/
│       └── <key>.mp3                ~12 s reference clip (profiles themselves are in wisper.db)
├── campaigns/
│   └── <slug>/journal.md.v11-adopted  a journal moved into its campaign folder (kept for rolling back)
├── recordings/
│   └── <recording_id>/                recording rows are in wisper.db; paths below are fixed
│       ├── per-user/<track>/NNNN.wav  60 s segments per Discord user id, or `mic` / `system`; kept only until the combined track is verified (see Recording layer)
│       ├── combined/NNNN.wav        60 s segments of the mixed track; kept only until the combined track is verified
│       ├── combined.flac            concatenated at session end; the recording's only lasting audio (a legacy capture left combined.wav, still read)
│       └── live_transcript.md       live draft
└── output/                          transcripts (default output root; see below)
```

### Output directory

The output root is `WISPER_OUTPUT_DIR`, else the `output_dir` setting (relative values are relative to the data dir; `wisper config set` stores an absolute path), else `<data dir>/output`. The working directory is never consulted: the database records which transcripts exist, so the root must not depend on where wisper was launched. Migration v1 pins an existing install's working-directory `./output` into `output_dir` (only when the data dir already has a config or legacy store, and neither the env var nor the setting is set). Docker sets `WISPER_OUTPUT_DIR=/app/output`.

```
output/
├── <stem>.md                        transcript of a session in no campaign
├── <stem>.summary.md                LLM session notes (optional)
├── <stem>.flac                      16 kHz mono audio of an uploaded source (the track the pipeline used;
│                                    for a campaign root this and every file below the summary are in
│                                    <data>/transcript-files/<id>/ instead)
├── <stem>_diar.json                 diarization segments (speaker data is in wisper.db)
├── <stem>_excerpt_<label>.mp3       ≤12 s clip per detected speaker
├── <stem>_excerpt_<label>.txt       words audible in that clip
└── <campaign folder>/               one per campaign (`campaigns.folder`), claimed by wisper
    ├── <folder> Journal.md          the campaign's rolling journal
    └── <stem>.md, …                 its sessions, with the same companion files as above
```

**Diarization data** makes the transcript-centric enrollment wizard and the campaign relabel pass work after restarts. The wizard enrolls from the stored per-label embeddings (the same vectors extraction would produce) and reads audio only for a label without one. It is split (migration v4): `<stem>_diar.json` holds only `diarization_segments` (hundreds of KB, only ever read whole); each raw label's display name, provenance (`auto`/`manual`), and unit-length embedding are `transcript_speakers` rows, and the audio copy is the transcript's `audio` row in `files` (set by `set_audio()`; audio outside the `.md`'s folder isn't tracked): `<stem>.flac` for an upload, and none for a recording, whose audio `audio_path()` resolves to its combined track (`combined.flac`, or a legacy `combined.wav`). The campaign is the transcript's `campaign_id`, so a reassigned transcript enrolls into its current campaign. Code reads it as a dict through `transcript_sidecar.read_sidecar()` (keys `diarization_segments`, `speaker_map`, `speaker_map_source`, `speaker_embeddings`, `embedding_space`, `input_path`, `campaign`). Writes are narrow: a transcription job stores everything once with `write_sidecar()`; wizard renames change only names and provenance (`set_speaker_names()`); and the relabel backfill adds only embeddings (`set_speaker_embeddings()`). A sidecar that still carries the old fields is read as a fallback when the database has nothing for that transcript. It is kept because it is the only copy of that data when the v4 migration ran while the transcripts drive was unmounted (or the sidecar was synced from an older install), and the next write moves it into the database. `_companion_paths()` also reads an old sidecar's `input_path`. Paths built from a stored stem go through `existing_form()`, which falls back to the NFD spelling when only that exists (files synced from a Mac onto ext4). Labels imported without provenance get it by the same rule `is_relabelable()` applies (pipeline-shaped names `auto`, anything else `manual`). `read_sidecar()` takes `input_path` from `audio_path()`: the transcript's `audio` file, else its recording's `combined.wav`. Re-writing with a different audio copy deletes the old one (after the commit); `register(origin="job")` on an existing transcript clears its speaker rows and sidecar, since they describe the old text (a web job writes fresh ones straight after).

- **The stored speaker map is authoritative** (`transcript_speakers`, `speaker_map` in `read_sidecar()`'s dict) for "what does raw label X display as": it is exactly what the formatter used, and every wizard rename updates it (the `.md` is rewritten first, then the rows; interval matching repairs a crash in between). Never reconstruct it from the rendered markdown when the database has it. Transcripts without it fall back to interval matching.
- **Every transcript delete goes through `transcript_store.delete_transcript(transcript_id)`** (single and bulk delete on `/transcripts`, and purging a recording). It follows the ordering rule: read the companion paths in one read connection before any write lock, unlink the `.md`, delete the registry row in one transaction (cascading to its `files`, campaign, and speaker rows), then unlink the companions after the commit. `_companion_paths()` is the union of the transcript's `files` rows, the names derived from the stem in the transcript's own directory (summary, sidecar, excerpt clips), and an old sidecar's `input_path` (only inside that directory, so old sidecars pointing at a tempdir are left alone, and never under `<data>/recordings/`). The registry rows carry what a stem can't derive, such as an audio copy's collision suffix. A recording's combined track is never a transcript's file. If the `.md` can't be removed, the row stays. A recording that produced the transcript goes back to `completed`, because `recordings.transcript_id` is `ON DELETE SET NULL`. `test_only_transcript_store_deletes_transcripts` flags any other `.unlink()` of a transcript.
- **Transcript and summary rewrites go through `transcript_store.save_transcript()` / `save_summary()`**, which write atomically (below) and then reindex that transcript for search. `test_transcript_writes_reindex` lists every other `atomic_write_text()` call by target (journal, `.bak` backups, excerpt text, sidecars, and the pipeline's new `.md`, which `register()` indexes).
- **Every transcript, summary, sidecar, and journal write goes through `atomic_files.atomic_write_text()`**: a temp file (`.wisper-tmp-<name>.<pid>-<thread>`) in the same dir, fsync, `os.replace()`. A crash leaves the old file or the new one, never a truncated `.md`. On Windows, `os.replace()` fails with WinError 5/32/33 while Obsidian, antivirus, or the indexer holds the target open; the helper retries 8 times with doubling backoff from 10 ms (about 1.3 s), then writes in place and logs a warning. `test_file_writes_are_atomic` flags any new direct `write_text()` (allowlist: `server.json`, the append-only live draft, the migration report).
- **Reconcile** (`transcript_reconcile.reconcile()`): the registry vs. the `.md` files in the output root and each claimed campaign folder (`transcript_dirs()`). An unclaimed folder, a campaign mid-rename or mid root move, a campaign root that isn't there, and every other subfolder are never scanned, and the sessions of such a campaign are neither matched nor flagged missing. Runs at server startup with `sweep=True`, in the CLI, and cheaply (stat, insert, flag — no parsing) on `/transcripts` and the Campaign page. An unregistered `.md` gets a row in its folder's campaign; a row whose file is gone gets `missing_since` but keeps its campaign position, journal entry, and companions (the file may come back); a returning file clears the flag. Rows are never deleted automatically. Stems are NFC-normalized, so NFD filenames (macOS) map to the same row. The startup sweep deletes only atomic-write temp files older than 10 minutes from every scanned directory; a file with no transcript is listed under Needs attention, never deleted.
  - **Phases:** `_scan()` reads the disk and the registry into a frozen `_Scan` and writes nothing. `_Pass.run()` then works inside one transaction, offering each file to its steps in order (the row's own file, a case-only rename, a proven move, a returning file, a new session), then flags what is missing. Each file's changes run in a savepoint. The temp-file sweep, companion moves, file sync, and freshness check follow the commit.
  - **Which row a file belongs to:** a path registered as some transcript's `transcript` row is that transcript, whatever its campaign (a misplaced session in the root keeps its row). A `<folder> Journal.md` and any campaign-owned file are never read as sessions. A second file for a `(campaign, stem)` a present row already holds is left unclaimed.
  - **Moves and renames it can prove:** on a case-insensitive filesystem (probed once per directory) a file differing from a missing row only in case renames that row. Otherwise an unregistered `.md` whose size and modified time equal those the registry last saw for exactly one missing transcript is that transcript renamed or moved. The match updates the stem, campaign, and position (a rename within one folder keeps its place; a move appends to the new campaign), re-points the `transcript` row, and queues `rename_companions()` with `dst_dir` so its companions follow; a companion the user already dragged along is re-pointed, not moved. Both stats are read before the transaction; each match runs inside a `SAVEPOINT` so an integrity failure (a taken target name) rolls back the re-point too. Two candidates on either side mean no match, and the file is left for relink.
  - **Name and file disagree:** when a row's registered `.md` exists but its basename differs from `stem` (a crash between the update and the move), the registry wins: the stem is set from the file name, unless that name is taken in its campaign.
  - **One writer at a time in this process:** `LOCATION_LOCK` (in `campaign_paths`, one per process) covers reconcile's scan and write, a transcript move or rename, and finishing a folder rename. A page-load reconcile (`blocking=False`) skips the whole pass when the lock is held; startup and the CLI block. Another process isn't covered by the lock: inside its transaction reconcile re-reads `campaigns` and compares it with what its scan used, skipping a campaign that changed. That race settles on the next reconcile and only marks the journal stale.
  - **Order after the commit:** `rename_companions()` for each match, then `file_registry.sync()`, then `check_freshness()`. The moves run only after the transaction commits (a rollback discards them). Syncing after the moves keeps old-stem files from being cached as unclaimed. Moving before the freshness check keeps a moved summary from looking deleted.
  - A transcript renamed before its first sync has no `transcript` file row to match, so it is listed for relink.
- **Companions follow the name** (`transcript_moves.rename_companions(id, old_stem, new_stem)`): runs after the stem change commits. It registers any unregistered summary, sidecar, excerpt, or backup of the old stem, then moves every file of the transcript whose name starts with the old stem (`file_registry.move`), replacing the prefix and keeping the rest (`_excerpt_SPEAKER_00.mp3`, `.md.bak`, `_1.flac`). With a `dst_dir` (a campaign change) it also moves every other registered row of the transcript, keeping its file name; a companion the user already dragged to the target (its source gone, its target present) is re-pointed instead. A file whose new name exists, or that is held open on Windows, keeps its old name and row and is returned to the caller. An unregistered `.flac` is never claimed.
- **Relink** (`transcript_moves.relink()`, a dropdown next to a missing entry on the Campaign and Transcripts pages): the missing row takes the new file's name, keeping its links; the new name's own row (created by reconcile) is dropped. Its companions are renamed to match; the routes show a notice when some kept their old name. Refused if the target is already in a campaign or journal. `POST /campaigns/{slug}/transcripts/relink` and `POST /transcripts/relink` take transcript row ids, which index the database rather than forming a path.
- **Needs attention** (`transcript_attention.needs_attention()`): eight lists, none acted on automatically. Missing transcripts are rows with `missing_since`, each with its campaign. Missing files and unclaimed files come from the latest `file_registry.sync()` report (taken on demand when there is none) and are re-checked against the disk. Misplaced are present transcripts whose files aren't in their campaign's folder (`Located.misplaced`). Also listed: campaigns with a pending folder rename, unclaimed campaigns whose folder exists and holds files wisper doesn't own (**Use this folder** claims it), campaigns whose legacy data-dir journal couldn't be adopted, and claimed campaigns whose folder is gone (**Recreate folder** makes it again). The Transcripts page shows the panel only when a list is non-empty, and startup logs the counts at WARNING. Routes under `/transcripts/needs-attention/` are declared before every `/{transcript_id:int}/…` route.
  - **Forget** (`/transcripts/needs-attention/forget`) takes a `files.id` and removes only a row the latest report lists as missing and whose file is still gone.
  - **Delete** (`/transcripts/needs-attention/delete-file`) takes `name` or `folder/name` (each a plain component; `folder` must be a current campaign's folder) and calls `delete_unowned_file()`, which deletes a regular file in the output root or one folder deep that no `files` row names. An unregistered `.flac` may be the user's own file, so the user decides. Files outside those directories, such as an unowned `combined.wav`, are listed only.
  - **Use this folder** (`/transcripts/needs-attention/claim-folder`) claims an existing non-empty folder (`campaign_folders.claim_folder`) after warning that every `.md` in it becomes a session; the next reconcile registers them. **Recreate folder** (`/transcripts/needs-attention/recreate-folder`) makes a claimed campaign's vanished folder again. Both take an integer `campaign_id` and redirect, refusing an id in no such state with `error=not_found`.
- **Campaign create** (`campaign_manager.create_campaign`): the folder name is the sanitized display name (`campaign_paths.folder_name`), refused with a `CampaignError` code when another campaign's `folder`/`folder_pending` folds to it (`taken`) or the output root already holds an entry of that name (`folder_exists`), unless that entry is a folder holding only this campaign's own documents (left by a keep-files delete): its journal, combined summary, and recaps, any other file or subfolder still refusing. It is re-claimed and each document registered with its kind (`journal`, `combined_summary`, `recap` with the stem as `label`); the `campaign_digests` rows are not recreated. The row commits, then `ensure_folder` claims the folder; an absent output root or a folder taken meanwhile leaves the campaign existing and unclaimed, to be claimed on first write. `campaign_folders.check_available` is the shared pre-check.
- **Campaign rename** (`campaign_rename.rename_campaign`): the display name and slug change with one compare-and-swap on the row; a claimed campaign's folder moves on disk and the row's `folder` follows, with `folder_pending` carrying the target across a crash or a locked folder. `finish_folder_rename` completes it: the folder is moved (or found already moved: it holds at least one file registered under the old name, whatever else the user keeps there), then one `RETURNING` compare-and-swap on both columns rewrites every `files.rel_path` under the old prefix and asserts the rename byte-for-byte; a failure renames the folder back. Startup (`finish_pending_renames`), `ensure_folder`, and the scanning CLI commands finish a pending rename; Needs attention offers **Retry** and, when both directories are gone, **Finish without folder** (which commits database-only and drops the claim). A legacy journal's data-dir directory moves with the slug. A campaign root's directory never moves on a rename: `folder` commits directly and the journal and digests are renamed in place; the rename is refused (`unavailable`) while that root is offline.
- **Campaign delete** (`campaign_manager.delete_campaign(slug, delete_transcripts=False)`): returns a `DeleteOutcome` (`deleted`, `busy`, `kept`, `delete_incomplete`). Both ways first refuse while a job holds the campaign. By default each session moves to the output root through `move_transcript(clash="keep_both")` (a clash becomes ` (2)`); the campaign's own documents (journal, combined summary, recaps) stay on disk untracked, and its folder with them. With `delete_transcripts` (web **Delete campaign and everything in it**, CLI `--delete-transcripts`) each session goes through `delete_transcript()`, then the campaign row and every own file (`paths_for_delete()` inside the transaction, unlink after). Either way a claimed folder left empty is removed (for a campaign root, only the subfolder, never the root). Any session that can't be deleted or moved stops the delete: the campaign stays with what's left (`kept`, naming them). An `IntegrityError` from the final delete returns `delete_incomplete`. wisper never removes a folder holding files it doesn't own.
- **Name collisions:** an upload never replaces or reuses a transcript silently. `GET /transcribe/name-check?filename=&campaign=` tells the page when you pick a file, which offers **Overwrite** / **Keep both** / **Cancel** before uploading; `POST /transcribe` refuses a taken name without `clash=overwrite` or `clash=keep_both` (`?error=name_exists`). It looks in the campaign's folder and among that campaign's rows; a name equal to the folder's journal is `reserved`, and an unclaimed non-empty folder is `folder_taken`. Overwrite is offered only for an existing wisper transcript (`overwrite_allowed` false for a stray `.flac` with no transcript, a missing one, or a reserved name). Web jobs call `process_file(skip_existing=False)`, which raises `TranscriptExistsError` instead of the CLI's skip, and every run re-checks immediately before writing. After `process_file()` returns, the job checks the `.md` exists, else fails with "Transcript file missing after write" and logs the job's output dir. A recording hand-off passes `overwrite=True` (the output is the recording's own transcript) behind a confirmation. The CLI refusal names the campaign.
  - **The prompt covers three clashes.** `name-check` returns `{"exists", "campaign", "modified", "missing", "clashes"}`; `clashes` holds `md` (`<stem>.md` exists), `flac` (`<stem>.flac` exists and isn't that transcript's registered `audio`) and `missing` (a transcript row of that name whose file is gone: a new job would reuse its row, audio and speakers). `modified` is the clashing file's mtime (the `.md`'s when both clash), so the user can choose by date. `POST /transcribe` refuses any clash without `clash=overwrite` or `clash=keep_both`.
  - **A `<stem>.flac` registered to a different transcript is never overwritten**, even with Overwrite: it's another transcript's audio. One wisper doesn't own is replaced only on Overwrite, because the output root can be a user's own folder.
- **Registration:** `process_file()` writes the `.md`, then calls `transcript_store.register(out_path, origin="job")` when `dir_campaign(out_path.parent)` says the directory is the root or a claimed campaign folder. The folder decides the campaign — there is no separate association step — and an existing row keeps its id and campaign position (overwrite, re-transcribe); a row flagged missing is un-flagged. `source`, the audio the text was made from, decides which audio stays linked: a recording is unlinked unless `source` is its own track, and a CLI run (which keeps no audio copy) drops an `audio` row for any other file, leaving the file on disk. `_write_and_register` reports progress, and so honours Stop, only before the write: a cancelled job leaves no transcript. An output outside the transcripts folder is not tracked.

### Where new transcripts are written
A new transcript's campaign is the folder it is written into (a claimed campaign folder, or the output root). All four write paths resolve their target through `campaign_folders.ensure_folder()` (which never creates the output root) when a campaign is involved, and through `config.get_output_root()` otherwise:
- **Web upload:** the route resolves the campaign and calls `ensure_folder` before spooling the upload, so an unknown campaign, a taken folder, or an absent output root refuses without leaving a temp file. It passes `output_dir` to the job; `keep_both` names the new copy `<name> (2)` via `next_free_stem`, and `overwrite` writes to the existing session's `loc.dir`/`loc.stem`.
- **Recording hand-off:** a first run writes into `ensure_folder(campaign)` (or the root), named after the session (`routes/record.py:_first_transcript_stem`): `transcript_store.stem_from_title(recording.name)` repairs the free-text name into a valid stem (separators and control characters become `-`, cut to the length limits, a device name gets `_`), a recording with no name (stored before blank names got a default) uses `recording_manager.default_recording_name()`, and `next_free_stem()` (with the queue's `queued_stems()`) picks the first free variant, so the hand-off's `overwrite=True` never replaces another session. It never uses `recording.id`, because the campaign thread lists sessions by stem; a re-transcribe writes where its linked transcript's `.md` is (`locate(recording.transcript_id)`), under its current stem.
- **Re-transcribe:** `output_dir = loc.dir`, `original_stem = loc.stem`, so a misplaced session is replaced where it is.
- **CLI `wisper transcribe --campaign`:** with no `-o`, or `-o` naming the output root, writes into the campaign's folder; a name already there is refused unless `--keep-both` (named after the run's start time, e.g. `Session 3 (2026-10-05 0142)`) or `--overwrite` is given. With `-o` elsewhere the campaign is a roster filter only.

The target transcript is recorded at submit: `JobQueue.submit()` resolves `locate_path(output_dir/<original_stem>.md)` into `Job.transcript_id` (or `None` for a new name), so a pending or running re-transcribe or overwrite is found by the busy guard and job history. `job_history._params` records the job's actual `output_dir` as `output_root`.
- Excerpt clip globs are `glob.escape()`-d so a stem like `mix*` can't match another transcript's clips.

### Campaign roots (folders outside the output root)
A campaign can keep its folder outside the output root: `campaigns.root_path` is
that folder (for example a campaign's folder in an Obsidian vault) and
`campaigns.subfolder` (default `Transcripts`) is the one directory wisper owns
inside it. The campaign's folder is then `<root_path>/<subfolder>`; everything
else under `root_path` is the user's and is never read, scanned, or written.

- **One resolver.** `campaign_paths.folder_path()`/`campaign_dir()` and
  `file_registry.Roots.campaign_dir()` decide where a campaign's folder is;
  nothing else joins `output / folder`. Documents (journal, combined summary,
  recaps) and the journal-name reservation are named after `campaigns.folder`,
  which for a campaign root is not the directory's name.
- **Stored as `campaign` rows.** A file there is stored as
  `root='campaign'`, `rel_path='<campaign id>/<name>'`, resolved through the
  campaign's current root, so a root move rewrites one column, not every row.
  A path naming a campaign that has no root resolves under
  `<data>/.wisper-no-campaign-root/` (never exists), so it reads as
  unreachable, never as someone else's file.
- **A campaign root holds only Markdown.** A session's `.md` and
  `.summary.md` live in the subfolder; its audio, `_diar.json`, excerpt clips,
  and `.md.bak` (`file_registry.DETACHED_KINDS`) live in
  `<data>/transcript-files/<transcript id>/`, under their usual names
  (`<stem>.flac`, `<stem>_diar.json`, ...). Writers get the folder from
  `transcript_store.companion_dir_for(md)` (`companion_target`,
  `audio_target`, `backup_target`; `enroll_shared.clip_dir` for readers by
  path), decided by the `.md`'s directory: a vault `.md` with no row yet gets
  None, and the caller writes nothing rather than write into the vault.
  `Located.companion_dir` is the same for a located transcript, and
  `Located.companion()` falls back to it. Those rows' `Located` keys are
  `detached`, so they never make the session misplaced; the same kinds left
  in a vault folder are `strays`, which do. The folder is removed when a
  delete, move, or rename empties it.
- **Unavailable is not missing.** `ensure_folder()` creates only the
  subfolder and raises `RootUnavailableError` when the root isn't a directory
  (an unplugged drive, a sync client offline, a host path not mounted in a
  container). While that holds, reconcile and sync skip the campaign's
  sessions and files, Needs attention lists nothing for it, moves and uploads
  into it are refused, and a rename is refused, so nothing is flagged missing or
  recreated.
- **Setting a root moves the campaign** (`campaign_roots.set_root`, CLI
  `wisper campaigns set-folder`). `validate_root` requires an absolute path
  that is not inside or containing the output root or the data dir, a
  directory (created only when the caller allows it), a `<root>/<subfolder>`
  not inside or containing another campaign's folder, and a subfolder that is
  a valid folder name and absent, empty, or wisper-only. Moving back
  (`root=None`) needs `<output root>/<folder>` absent or wisper-only.
  1. Commit `root_move_pending` with `root_path_pending`/`subfolder_pending`.
     The campaign then owns neither folder: it isn't scanned, claimed, or
     renamed.
  2. Copy every file of the campaign and of its sessions that is in the old
     folder, plus each session's files in the data dir, with
     `file_registry.copy_verified` (a temp file beside the target, fsync,
     size and SHA-256 checked). For a root the non-Markdown companions go to
     `transcript-files/<id>/` (between two roots they stay there); without
     one they come back beside the transcript. A misplaced session's files
     elsewhere stay put.
  3. One transaction re-points every row (`repoint_stored`) and commits the
     root: the commit point, compare-and-swapped on the pending value and
     re-checking busy. A file whose size or modified time changed since it was
     copied is copied again first, so an edit saved during the move isn't lost.
  4. Delete the old files (each checked once more for a late edit), then the
     old folder if empty (never a root). `RootMove.kept` names what stays:
     originals that couldn't be deleted, and notes added during the move.

  `set_root` reconciles first, so notes added since the last scan move too.

  A failure before step 3 deletes the copies and clears the pending columns.
  A crash leaves them for `finish_pending_root_moves` (run by
  `finish_pending_renames` at startup and in the scanning CLI commands),
  which re-runs the move (a copy already in place with the same contents is
  kept, and one that matches the row's recorded size and time is an older copy,
  so it is replaced) or rolls it back when the new root is gone. When another
  process finishes a move first, only copies no row names are deleted.
- **The web picker never takes a path.** Two ways to pick, neither reading a
  path from the request:
  - **Browse…** (`POST /campaigns/{slug}/folder/browse`) opens the OS folder
    dialog on the server's screen (`folder_dialog.choose_folder`), offered
    only when the client is loopback and `folder_dialog.available()` (a
    display, the tool for the platform; `WISPER_NO_FOLDER_DIALOG` turns it
    off). The path comes from the person at the machine, so it may be outside
    `campaign_roots`; it goes straight to `set_root`. The dialog runs in a
    child process (Tk and AppKit want the main thread), under a lock: a
    second request gets `browse_busy`.
  - **The tree** (`GET /campaigns/{slug}/folder/children`, an HTMX partial
    per level; `POST /campaigns/{slug}/folder` to move) takes an index into
    `campaign_roots` (`config.get_campaign_roots`, set only from the CLI or
    `config.toml`) and folder names joined by `/`.
  `campaign_roots.resolve_pick` puts each name through `os.path.basename` and
  `valid_subfolder` (no separators, `..`, null bytes, leading dots, or device
  names), checks the joined path with `abspath`/`startswith`, and checks the
  `realpath` too, so a link or junction can't lead out. `list_subfolders`
  returns folder names only (no files, dot folders, links, or junctions),
  capped at `PICK_LIMIT`. A new folder named in the form is `resolve_pick`'s
  last component, checked the same way, and created by
  `set_root(create=True)`. Refusals redirect with
  `set_root`'s status as the error code.
- **Files cross volumes by copying.** `file_registry.move_file` renames, and
  on `EXDEV`/`ERROR_NOT_SAME_DEVICE` copies, verifies, and deletes.
  `file_registry.move` (every session move and rename) uses it, so a session
  can move between a vault on one drive and the output root on another.
  The non-Markdown companions follow `transcript_store.companion_home`:
  into the data dir when the `.md` goes under a campaign root, back beside it
  otherwise. `Located.strays` marks those left in a vault folder as
  misplaced, so Needs attention and storage trim move them.
- **Ids can't inherit files.** Campaign ids are reused after a delete, so the
  `campaigns_files_bd` trigger refuses to delete a campaign while `campaign`
  rows under its id belong to another owner.

### Locations (`transcript_locations`)

Where a transcript's files are versus where they belong. The `files` registry
is the source of truth for *where*: a transcript's `transcript` row (and its
other rows) give each file's path, so a misplaced or partially moved session is
still found. `transcripts.campaign_id` is the source of truth for *where it
belongs*: the output root, or the campaign's folder (`<root>/<campaigns.folder>`, or `<root_path>/<subfolder>`).

- `Located` is the resolved view of one transcript: its id, stem, campaign,
  `expected_dir`, the registered `.md` (or the expected `<stem>.md`), whether it
  is flagged missing, its registered companions, whether the target folder is
  currently blocked, and the output root's case-folding. `dir` is the `.md`'s
  folder; `misplaced` is true when `dir`, or a registered companion, is not
  under `expected_dir` (a `detached` companion, a campaign root's data-dir audio, never counts), and false when the target is blocked; `companion(suffix)`
  prefers the registered row over the name derived from the stem.
- `locate(transcript_id)` resolves one session, and `locate_many(ids)` any
  number of them with the same few queries. A list page, a count, or a scan
  uses `locate_many()` (or `list_transcripts(limit=…)`, `count_transcripts()`),
  never `locate()` in a loop: a test fails when the number of queries grows
  with the number of sessions. `locate_path(md_path)` resolves
  the session a `.md` on disk belongs to: first by its registered `transcript`
  row, then, for a file in a transcript folder, by that campaign's row with the
  same stem when that row has no `.md` of its own (otherwise the file is a
  newcomer).
- `dir_campaign(directory)` maps a directory back to its campaign, or to the
  root `(True, None)`; a folder rename's `folder_pending` counts only while the
  old folder is gone or the two are the same directory.
- `find_by_stem(stem, campaign_id=ANY)` is the reverse lookup once a stem can be
  ambiguous across campaigns (`ANY` means any, `None` means the root);
  `expected_dir(campaign_id)` is where a session belongs.
- `check_move(transcript_id, campaign_slug, new_stem=…)` is the pure read a
  move or rename consults before changing anything: no `mkdir` and no writes.
  It validates `new_stem` (`validate_new_stem`, then `safe_path`) before any
  disk access, so a name from a query string is a path guard too. It returns a
  `MoveCheck` with the status (`ok`, `unchanged`, `invalid`, `busy`,
  `folder_taken`, `reserved` (the campaign's journal, combined-summary, or a
  recap name: `_is_digest_name`), `clash`), the destination directory and stem, the
  clashing file's modified time, whether Overwrite is offered (only when the
  clashing file is a registered transcript), that transcript's id, and
  `files_move` (false when the session is flagged missing or the `.md` is
  already in the destination under the same stem, so the move is a database
  change only). A clash excludes the session itself (the registered `.md`, by
  `samefile` or path), so a misplaced session moved home or a case-only rename
  isn't a clash with itself. `validate_new_stem(name)` returns the cleaned NFC
  name or None: non-empty, at most 100 characters and 180 UTF-8 bytes (`MAX_STEM_BYTES`), no path separators or
  control characters, no leading dot, no trailing dot or space, not ending
  `.summary`/`.md`, and not a Windows device name.
- `move_transcript(transcript_id, campaign_slug, clash=…)` moves a session
  between campaigns (or to the root) and its files. The rule is *rows first,
  then files*: `check_move` runs read-only, the assignment is written in one
  transaction, and only after the commit does the `.md` (`file_registry.move`)
  and then `rename_companions` follow. `LOCATION_LOCK` is held from before the
  first write until the files have moved, so no reconcile races the swap. A
  `clash` may be asked (returned), kept as `<name> (2)` (`keep_both`), or
  replaced (`overwrite`, offered only for a registered transcript). When the `.md` can't move (held open on Windows),
  the whole assignment is reverted with a compare-and-swap on what was written,
  the journal entry the assignment dropped is put back, and the result is `locked`; if the revert loses a race or the old name is
  taken, the row is left as written and the result is `partial`. A companion
  that can't move stays registered and the result is `partial`, so the session
  reads misplaced until `move_files_home` finishes it.
- **Overwrite never deletes first** (`transcript_moves._overwrite`, for moves
  and renames). The old session is renamed to `<name> (being overwritten)`,
  files and all (`_rename_session`), then the move runs, and only a move that
  succeeded deletes it. Any other outcome renames it back. It stays a normal
  registered session throughout, so a crash loses nothing:
  `restore_set_aside()` (`reconcile(sweep=True)`, at startup) renames it back
  when its name is free, and otherwise leaves it for the user to delete. The
  temporary name doesn't mark the journal stale. A session whose own `.md` is
  gone can't overwrite another (`locked`, detail `source_missing`).
- **Offline means kept.** `delete_transcript` returns `kept` and deletes
  nothing when the `.md` is out of reach because its campaign root or the
  output root isn't there, and `delete_campaign` refuses before touching any
  session. A `.md` missing from a folder that is there is deleted as usual.
- `move_files_home(transcript_id)` puts a misplaced session's files into the
  folder its campaign names, without changing the assignment. A name already in
  the target folder is a `clash`: it is never overwritten or renamed
  automatically. A missing session changes nothing. Used by Needs attention and
  `storage trim`.
- `rename_transcript(transcript_id, new_name, clash=…)` renames the `.md` and
  every companion together, with the same clash rule and the same revert: a
  failed `.md` move restores the old stem (compare-and-swapped). Case-only
  renames are allowed.
- The busy guard (`job_history.active_jobs`) refuses a move, rename, or
  campaign delete while a job is pending or running for that transcript, its
  source or target campaign, or an upload into either, or while a recording of
  either campaign is capturing. `move_transcript`, `rename_transcript`,
  `move_files_home`, and the campaign page's remove all check it inside the
  write transaction, so a job submitted between check and write can't be
  missed; `_enqueue` records the guard's job types through
  `job_history.record_required` before queueing.
- `transcript_moves._assign` is the one primitive that writes a session's
  assignment; only `move_transcript` moves a session between campaigns.
  `set_campaign_transcript_order` and `_write_order` reorder a campaign's
  existing members only: a session that isn't already in the campaign is
  refused, and a session is never unassigned by a reorder.

The read functions (`locate`, `locate_path`, `dir_campaign`, `find_by_stem`,
`check_move`) never create the output root or a campaign folder. A move claims
the target folder through `campaign_folders.ensure_folder` when it has files to
move; the output root and a campaign root are never created here, and an absent
one means "unavailable" (`RootUnavailableError`, a `FileNotFoundError`, for a
campaign root; routes show `campaign_root_unavailable`).

### Storage trim (`storage_trim.py`)
`plan()` only reads: it never reconciles or writes the registry, and takes the Needs-attention list from `file_registry.sync(scan_only=True)`. `apply()` runs, in order:
1. `reconcile(sweep=True)`, so renames are matched before anything is moved or converted.
2. Finish any pending campaign folder rename, then for each misplaced session (`transcript_attention.needs_attention().misplaced`) move its files into its campaign's folder with `move_files_home`, and adopt each journal still at `<data>/campaigns/<slug>/journal.md` with `journal.adopt_legacy_journal`. A clash, a reserved name, or a blocked folder is reported and skipped; an unavailable transcripts folder stops organizing. Sessions of a campaign whose folder is taken, mid-rename, or missing aren't misplaced (they have their own Needs-attention entries), so they get no action and the plan lists a blocked-campaign line instead.
3. After a successful organize, `plan()` runs again so the conversion actions name the files' new paths. For each transcript with an `audio` row whose file exists: store the voice embeddings it lacks, then shrink the audio. The action carries the transcript's id; its `.md` and target `<stem>.flac` come from `locate(id)`.
4. Delete orphaned `<recording-id>.wav` files in the output root.
5. Convert each finished recording's legacy `combined.wav` to a verified `combined.flac` (a no-op once only the `.flac` remains).
6. `trim_recording_audio` for each finished recording.

Rules:
- **Embeddings before conversion.** Backfill reads the original audio, so it runs first. A failed backfill is reported and the conversion still proceeds.
- **Conversion.** A transcript linked to a recording whose combined track (`.flac` or a legacy `.wav`) exists drops its copy (`set_audio(None)`). A `<stem>.flac` (or, in the data dir, `<transcript id>.flac`) at 16 kHz mono (`audio_utils.probe_format`; an unprobeable file counts as wrong) is kept. Anything else is encoded to `transcript_store.audio_target()`, in place through a temp name when it already has that name. A failed encode leaves the original and its row.
- **Recording conversion.** `plan()` adds a `CONVERT_RECORDING` action for every recording not in an active capture whose combined file is a legacy `combined.wav` (a `.flac` beside it is preferred, so a re-run after a crash re-encodes). `apply()` verifies the WAV has frames, encodes to `combined.flac` (atomic replace), verifies 16 kHz mono and frame count equal to the WAV's, re-points the `combined` row (`file_registry.repoint`, path + size/mtime) in one transaction, commits, then deletes the WAV. Any failure removes the partial `.flac`, keeps the WAV and its row, appends an error, and continues. It runs before the trim, so the trim then verifies the FLAC.
- **Only files tied to a row are deleted.** Those are the replaced `audio` files, a converted recording's `combined.wav`, plus a `<uuid>.wav` whose uuid is a `recordings.id` and which no row names. A `<stem>.<ext>` beside a CLI transcript can be the user's own file, so it is never matched.
- **No server alongside `--apply`.** `db.ServerLock` is an exclusive non-blocking OS lock on `<data>/server.lock` (`flock` on POSIX, never `lockf`, whose record locks don't conflict within one process; `msvcrt.locking` on Windows). `wisper server` takes it in the parent process before its first `db.connect()`; `--apply` takes it before doing anything. The lease table can't serve here: any CLI `connect()` writes a row and never releases it.
- **Container beside a host process.** In a container that crosses the Docker Desktop VM, `--apply` refuses on a fresh `host` lease read from `db.status()`; a lease from its own runtime never blocks.

### Search index (`search_index.py`)
Full-text search over every transcript and its `.summary.md`. The index is derived from the files and disposable: `wisper db reindex` drops and rebuilds it.
- **Tables (v7).** `search_index_state` has one row per indexed file, keyed `(transcript_id, kind)` with `kind` `transcript` or `summary`, and holds the `mtime_ns` and size the file had when indexed. No `transcript` row means the transcript is unindexed or stale. `search_blocks` has one row per speaker block (`block_idx`, `speaker`, `start_s`) or summary section. Its composite FK to the state row means deleting a transcript's state rows removes its blocks, which is how "mark stale" works. `search_fts` is contentless FTS5 (`content=''`, `contentless_delete=1`, porter + `unicode61 remove_diacritics 2`) over the block text, with `rowid = search_blocks.id`. FTS tables can't hold foreign keys, so the `search_blocks_ad` trigger deletes the FTS row, and it fires on cascades: deleting a transcript clears its index.
- **Titles (v8).** A title (the stem the UI shows) isn't a block of the text, and block numbers are the `#b-<n>` anchors, so it has its own index: `transcript_titles` is FTS5 with `content='transcripts'`, `content_rowid='id'`, and the same tokenizer. Triggers on insert, delete, and `UPDATE OF stem` keep it in step, so it never needs a backfill; `rebuild()` also runs its `'rebuild'` command. `search()` adds title matches to the `hits` CTE as kind `title` (`block_idx` 0, no speaker or time), skipped when a speaker or the summary filter is set. bm25 scores from two FTS tables aren't comparable, so a title hit's score is lowered by `TITLE_BOOST`: transcripts whose title matches come first, and the title hit leads its group. It links to the top of the transcript.
- **Blocks.** Transcripts use `formatter.searchable_blocks()`, the numbering of `parse_transcript_blocks()`. A transcript with neither speakers nor timestamps falls back to one block per text line. Summaries use one section per `## ` heading, with section 0 as everything before the first heading. Frontmatter is never indexed (the title is covered by `transcript_titles`).
- **No prefix indexes.** `prefix='2 3'` would roughly double the index for a few milliseconds saved on short prefix queries. `Stra*` still works without them.
- **Freshness.**
  - The app's own writes reindex immediately: `save_transcript()`/`save_summary()`, `register(origin="job")` (new transcripts and overwrites), and `relink()`. `reindex()` stats each file *before* reading it and stores that stat, so a write landing between the two leaves a mismatch rather than fresh-looking state over old blocks. It is one short transaction: delete the state rows (cascading to the blocks), insert the new state, then the blocks.
  - Edits made elsewhere (Obsidian, sync) are caught by `check_freshness()`, which reconcile calls. It compares only `stat()`s: a changed mtime or size, a deleted summary, or a summary that appeared since indexing marks the transcript stale. A search result whose file no longer matches its state row is also shown as "changed — reindexing" and marked stale.
  - Marking stale only deletes state rows. The **backfill worker** (a daemon thread started in the server lifespan, woken by `request_backfill()`) indexes every present transcript without a `transcript` state row, one transaction each with a 50 ms pause between them (so a capture hot-path write, which waits at most 500 ms, always gets the lock), so no request parses a transcript, a big archive doesn't delay startup, and an interrupted build resumes. Undecodable bytes are replaced and an unreadable file is indexed as empty, so a bad file is indexed once rather than retried forever (and "Indexing N of M" can finish). Tests set `search_index.AUTOSTART_WORKER = False` (conftest) and call `run_backfill()` directly.
  - A reconcile-origin registration doesn't index; the backfill does. Case-fold renames in reconcile mark stale. Missing transcripts keep their index but are left out of results.
- **Queries.** `search()` quotes every word or `"phrase"` before `MATCH` (a trailing `*` stays a prefix search), so FTS5 syntax is inert, and a query FTS5 still rejects returns a generic message. The `hits` CTE applies the campaign, speaker, and kind filters before ranking and is `MATERIALIZED`, because when it is flattened `bm25()` loses the FTS context and SQLite rejects it. Results are grouped by transcript (best `bm25()` first, `transcript_id` as tie-break), paged 20 transcripts at a time, with the top 3 hits each.
- **Web** (`web/routes/search.py`, `search.html`, the sidebar form): filters are accepted only when they exactly match a dropdown value. Transcript pages wrap each block in `<span id="b-<index>" class="block-anchor">` (`_anchor_blocks()`, numbered by `searchable_blocks()`); summary pages give each `<h2>` `id="s-<n>"`, with `s-0` at the top (`_anchor_sections()`). With `?q=`, `partials/search_highlight.html` gets `highlight_pattern(q).pattern` (word characters and `|` only) through `tojson`, and marks the matches inside the target block or section.
- **Snippets** are rebuilt from the current file by `block_idx`, after checking its stat against the state row (and again after the read). Each piece of text is HTML-escaped and only the `<mark>` tags are markup. Highlighting is approximate: porter can't be reproduced in Python, so each query word is matched by prefix after dropping `-ing`, `-es`, `-ed`, or `-s`. A hit with nothing highlighted is acceptable.

### Config keys
`model`, `language`, `device`, `compute_type`, `vad_filter`, `timestamps`, `similarity_threshold`, `min_speakers`, `max_speakers`, `hf_token`, `hotwords`, `use_mlx`, `forced_alignment`, `parallel_stages`, `ml_worker`, `denoise_playback`, `denoise_filter`, `llm_provider`, `llm_model`, `llm_endpoint`, `llm_temperature`, `anthropic_api_key`, `openai_api_key`, `google_api_key`, `ollama_cloud_api_key`, `discord_bot_token`, `discord_default_guild`, `discord_default_channel`, `discord_presets`, `output_dir`, `campaign_roots`.

`default_mic_speaker` and `default_system_speaker` are also stored, written by the Record page (not in `DEFAULTS`, so not settable via `config set`). While `default_mic_speaker` is absent, the page reads the mic's default from `default_mic_profile_key`, which older versions wrote.

`wisper config set` rejects keys not in `DEFAULTS` and coerces values to the default's type: bool → int → float → comma-list → string (bool first, since `bool` subclasses `int`). Keys in `config.CONFIG_CHOICES` must be one of their values; the web Config page applies the same rule to its `str` fields with options.

`omegaconf` is declared explicitly in `pyproject.toml`: pyannote imports it but doesn't list it.

---

## Recording

Two managers write the same on-disk layout: `BotManager` (Discord, via a Java sidecar) and `LocalCaptureManager` (local mic + system audio). Only one session may be active across both (`_other_session_active()` → 409).

### Recording layer (`recording_manager.py`)
- **Tables** (migration v5; `recording_devices` dropped in v13): `recordings` (id, source, name, notes, campaign, transcript, `capture_status`, times, `recovered_at`); the `recording_discord` subtype (guild, channel) with a composite FK to `recordings(id, source)`, so a local recording can't get Discord rows and vice versa; `recording_speakers` (Discord user → profile id, NULL = unbound), `recording_segments`, `recording_markers`, `recording_rejoins`. Times are ISO-8601 UTC with microseconds, so two markers in one second are two rows. A local session's device names are not stored anywhere: the capture threads hold device ids in memory, and the detail page and recordings API don't show them.
- **Campaign:** `recordings.campaign_id` is the campaign chosen when recording started, used until the recording has a transcript. A transcribed recording's campaign is its transcript's (`transcripts.campaign_id`), derived in `recording_manager._load` with a `CASE` rather than `coalesce`, so a transcript in no campaign shows none. `save_recording` writes `campaign_id` only while `transcript_id` is NULL, so a derived value is never stored back. This keeps the Recordings filter, speaker matching, and enrollment on the transcript's current campaign with no second write to keep in sync.
- **Listening copy:** `recording_manager.ensure_listen_copy()` writes `recordings/<id>/listen.flac`: the combined track through the `denoise_filter` ffmpeg chain (default `highpass=f=90,afftdn=nr=18:nf=-40:tn=1`: a high-pass for low rumble, then spectral denoise with noise-floor tracking for steady broadband noise), 16 kHz mono s16 (`afftdn` outputs float, which FLAC would store as 24-bit) and verified to the combined track's frame count so timestamps seek to the same words. It is registered as the recording's `listen` file. `start_listen_copy()` runs it on a daemon thread at the end of both capture finalisers and from `GET /transcripts/{id}/audio` when the copy is missing (that request plays the combined track), so older recordings get one on first play; a per-recording busy set allows one encode at a time. Only the player route reads it (`transcripts._listen_copy`); `audio_path()` and every analysis path (enrollment, relabel, re-transcribe) keep the untouched combined track, because denoising can shift speaker embeddings. `denoise_playback = false` turns it off; changing `denoise_filter` affects new copies only. `LISTEN_AUTOSTART` is off in tests (conftest).
- **Derived, not stored:** `combined_path` (`recordings/<id>/combined.flac`, or a legacy `combined.wav`, if it exists; `existing_combined_path()` prefers `.flac`), `per_user_dir`, segment paths (`combined/NNNN.wav`; only the mixed stream is tracked), marker `elapsed_s` (`marked_at − started_at`), `unbound_speakers` (speakers with no profile), `recoverable`, and **status**: `transcribed` = has a transcript (`transcript_id`, `ON DELETE SET NULL`, so deleting the transcript makes the recording transcribable again), `transcribing` = the `jobs` table has a pending or running transcription job for it (`jobs.recording_id`), else the stored capture state. A restart has no active job, so nothing can be stuck in `transcribing`, and a failed or cancelled job needs no status revert. `save_recording()` raises `ValueError` for a `combined_path` or segment path off the layout, and ignores `transcribing`/`transcribed` (the stored capture state stays).
- **No lost updates:** the managers hold one long-lived `Recording` per session, whose name and notes can go stale while the user edits them. So capture code never writes the whole object: it uses targeted writers, `update_recording_status()`, `bind_recording_speaker()` (a binding is never undone), `append_rejoin()`, `append_segment()`, and `append_marker()`. `test_capture_code_uses_targeted_writers` keeps `save_recording()` out of `discord_bot.py`, `local_capture.py`, and `web/jobs/`. `save_recording()` is for creating a recording and for edits made from a freshly loaded object. It updates the recording's own fields and only *inserts* missing segment/marker/rejoin rows (a segment's `finalized` can only go up).
- **Capture hot path:** `record_completed_wav_segment()` runs whenever the combined writer rotates and once at finalise, with a 500 ms busy timeout instead of 5 s. Zero-frame or unreadable segments are skipped; `duration_s` is wall-clock-derived. It never raises: if the database stays busy the row is skipped and logged, and startup restores it. `bind_recording_speaker()` and `append_rejoin()` use the same short timeout. `append_marker()` doesn't: it runs from a web request, and a dropped marker can't be restored, so it waits the normal 5 s.
- **Trim:** `trim_recording_audio()` deletes `combined/` and the per-user tracks nothing still needs, because the combined track (`combined.flac`, or a legacy `combined.wav`) holds the same audio.
  - It changes nothing unless the combined track holds frames and, while `combined/` exists, its frame count equals the summed frames of the readable non-empty segments (what `concat_wav_segments()` joined) and no fewer segments are readable than there are segment rows. `duration_s` is wall-clock time, so it is not used. A FLAC's frame count comes from `audio_utils.probe_frames()` (ffprobe's `duration_ts` at time base `1/sample_rate`, exact for FLAC without decoding); a WAV's from its header.
  - Once `combined/` is gone an earlier trim has verified the file, so only the first check applies. That is what lets a Discord user bound later have their track deleted.
  - A local session loses all of `per-user/` and keeps `live_transcript.md`. A Discord session loses `per-user/<uid>/` for each uid bound to a profile; an unbound uid's track stays because enrollment reads it.
  - Each directory is renamed to `.wisper-trash-<n>`, its `per_user` rows are forgotten in one short transaction, then the trash is removed. This keeps the write lock short (capture uses a 500 ms busy timeout). `app._cleanup_recording_trash()` removes trash a crash left.
  - It runs after local and Discord finalise, after `recover_recording()`, and after a recording enroll job binds a speaker. Never at capture-time binding, which runs mid-session. Segment rows stay as metadata. The enroll route redirects with `error=no_audio` when the uid's track is gone.
- **Crash recovery:** `reconcile_on_startup()` marks `recording`/`degraded` sessions `failed` (audio stays on disk) and restores segment rows missing for `combined/NNNN.wav` files. A failed session with segments and no combined track is `recoverable`: **Recover recording** on its page (or `wisper record recover <id>`, via `POST /api/recordings/{id}/recover`) joins the segments with `concat_wav_segments()` off the request thread (segments are self-contained WAVs, so no repair step), stores a verified `combined.flac` (keeping the WAV if the encode fails), and marks it `completed` with `recovered_at`; the page then notes the last partial minute may be missing. A failed session that already has its combined track (a Discord session ended by a kick or a deleted channel writes one) is recoverable too: recovery skips the join and only marks it `completed`.
- **Import** (v5): `recordings.json` + each `metadata.json`, backed up and deleted after commit. `transcribing`/`transcribed` import as `completed`, active states as `failed`; `transcript_path` links by stem only under the output root (first recording keeps a shared one); an unknown campaign, a missing profile, Discord speakers on a local session, non-numeric ids, and off-layout segments are repaired or dropped and reported.
- **Ids:** `_validate_recording_id()` uses the four-step CodeQL pattern.
- **Fields:** `source` (`discord`|`local`). `name` is a display-only session title (trimmed, ≤200 chars); `id` (uuid4) backs the directory, so `name` needs no path guard.
- `delete_recording()` removes only the rows (children cascade); route-level `_purge_recording_files()` removes files (see "Record routes").

### Audio writer (`web/audio_writer.py`)
- **`SegmentedWavWriter`:** rotating self-contained 16 kHz mono 16-bit WAVs via stdlib `wave`. Rotation is by sample count (media time), so faster-than-real-time tests work. Resumes at the next index on construction. `writeframes()` rewrites header sizes on each call and `write()` flushes, so a crash leaves a readable segment.
- **Failed writes:** a disk error abandons the segment, keeps the audio in memory (up to `MAX_BACKLOG_S`, 5 min; past that it owes silence of the same length, so tracks stay aligned), and raises `OSError`. The next `write()` or `finalize()` saves it to a new segment. Both managers catch the error, mark the session `degraded`, and return it to `recording` once no writer is `failing`.
- **`downsample_48k_stereo_to_16k_mono()`:** Discord's fixed 48 kHz stereo, **big-endian** as JDA delivers it (the sidecar forwards the bytes unchanged) → average L+R, 3-tap low-pass, decimate by 3. Pure NumPy (`audioop` is gone in 3.13). ~6× less disk than raw.
- **`StreamResampler`:** local capture's arbitrary rate (e.g. 44.1 kHz) at a gcd-reduced ratio, one instance per capture thread. It keeps the filter history between blocks, so the output equals `scipy.signal.resample_poly` over the whole signal. Resampling each block alone would round every block's length up (512 frames → 171 samples, not 170.67), which drifts from the clock, and restart the filter at every edge, which distorts. Scales float [-1, 1] to int16 before rounding.
- **`concat_wav_segments()`:** frame-concatenates a writer's segments, skipping unreadable/empty ones; `None` if nothing was written. An output that can't be written raises `OSError` and leaves no partial file; the managers then mark the session `failed`, which makes it recoverable from its segments.

### File-format invariants
1. Each segment is a self-contained WAV whose header sizes match its data.
2. Segment rows are append-only (`append_segment()`), one short transaction each.
3. Segments are ≤60 s.
4. Layout is `recordings/<id>/per-user/<track>/NNNN.wav` while a session runs and until it is trimmed.
5. `Recording.status` has a distinct `recording` state; live consumers watch only `recording`/`degraded`.

### Discord (`web/discord_bot.py`)
- `_unix_socket_source` launches the JDA sidecar (Java 25, JDAVE for DAVE decryption; `_find_sidecar_jar()` locates the JAR). `_read_frame()` parses length-prefixed user_id + 48 kHz stereo PCM. It is never cancelled mid-frame while the session runs: that would lose the frame's first bytes and misread every later one.
- **Stopping the sidecar** (`_stop_sidecar`): close the connection, close stdin, wait, SIGTERM, wait, SIGKILL, then close the server. The order matters: `Server.wait_closed()` waits for open connections. A rejoin opens a new sidecar only after the old one's cleanup, which removes the socket file.
- **Why it ended:** `Main.java` sends a control frame with 4004 (token rejected), 4011 (server or channel not found), 4014 (kicked, channel deleted, permission lost) or 4015 (connection lost for good; JDA handles shorter network trouble itself). A stream that ends without one means the sidecar died, and is reported as 4015.
- **Can't start:** `sidecar_problem()` checks for Unix sockets (absent in Python on Windows), Java and the JAR before a recording is created; the start routes answer 503 or `?error=<code>`. Later failures mark the session `failed` and set `BotManager.last_error`. Both use codes from `DISCORD_ERRORS`, whose text the Record page shows.
- **Stop** cancels only the capture task, once; the finalise after it always runs to the end. `stop_session()` waits up to 30 s for it, `stop()` (server shutdown) without a limit, and a new session is refused until it is done.
- `_route_frame` downsamples and writes per-user tracks. `__mixed__` (JDA's pre-mixed track, one frame per real 20 ms tick) goes straight to the combined writer, so combined duration tracks wall-clock time regardless of speaker count.
- Known Discord ids auto-tag to profiles via `lookup_profile_by_discord_id()`; unknown ids go to `unbound_speakers`.
- `_capture` auto-rejoins with backoff `[2, 5, 15, 30, 60]` s; a connection that lasted `_GOOD_CONNECTION_S` (60 s) starts a fresh set of attempts. `_handle_disconnect` fails the session on the `_PERMANENT` codes and retries every other one.
- `_finalise()` closes writers, frame-concatenates the combined-track segments with `concat_wav_segments()` into `combined.wav`, then encodes that to `combined.flac` and verifies it (16 kHz mono, frame count equal to the WAV's) before deleting the WAV. If the encode or verification fails, the partial `.flac` is removed, one warning is logged, and the `.wav` is kept and registered, so a capture is never lost to an ffmpeg failure. A no-audio session writes none, so the derived `combined_path` is `None`. Only the status change is then written.
- `audio_source_factory` is injectable for tests. `tests/test_discord_sidecar.py` runs the real source against a stand-in `java` program.

### Local capture (`web/local_capture.py`)
- Thread-based, synchronous API mirroring `BotManager`; async callers use `asyncio.to_thread()`.
- Two capture threads only fill per-track byte FIFOs. One tick thread every ~20 ms drains a chunk from each (silence-padding a starved track; draining surplus when a FIFO passes ~2 s), writes both tracks, and int32-sums them into the combined writer through `soft_limit()` (linear to 0.8 of full scale, then a tanh knee, so loud overlap bends instead of clipping flat; the per-track WAVs stay raw).
- **Jitter buffer:** each FIFO is drained only once it holds `JITTER_S` (0.25 s) and re-primes after an underrun; `stop_session()` plays out what is left with one `_do_tick(flush=True)`. Without it, a stall that delays the capture threads and the tick thread together is followed by the wall-clock ticker's back-to-back catch-up ticks, which drain empty FIFOs and pad zeros into speech; `test_without_a_jitter_buffer_a_stall_inserts_zeros_mid_speech` reproduces it. Both tracks prime at the same depth, so their offset stays constant. `switch_device()` re-primes the switched track.
- **WASAPI buffer:** on Windows the recorder opens with `blocksize = WASAPI_BUFFER_S` (0.5 s). soundcard's default is one device period (~10 ms), so any longer stall dropped samples (its "data discontinuity" warning). On WASAPI the size is capacity only (data still arrives every period); on PulseAudio/CoreAudio `blocksize` sets latency, so they keep the default.
- **Capture health:** `_install_discontinuity_counter()` wraps `warnings.showwarning` once per process and counts `SoundcardRuntimeWarning` per track by capture-thread name instead of printing it (`catch_warnings()` isn't thread-safe). The tick thread logs discontinuities, jitter underruns, and the longest gap between ticks at debug level each minute and one INFO line when the session stops.
- `stop_session()` is the only finalizer and holds a lock, so a finished ticker, an external stop and a second stop can't all finalize. It waits `_CAPTURE_JOIN_S` (2 s) in total for the capture threads. Like Discord's `_finalise()`, it joins the combined segments into `combined.wav` and stores a verified `combined.flac`, keeping the WAV if the encode fails.
- `enumerate_devices()` returns `available: False` rather than raising when `soundcard` is missing or fails, and reports `default_microphone_id`/`default_loopback_id` so the Record page preselects the OS defaults.
- A device counts as a loopback if `isloopback` is set (WASAPI, PulseAudio/PipeWire monitors) **or** its name matches a virtual-driver hint (`blackhole`, `soundflower`, `loopback audio`). macOS has no OS-level loopback, so `isloopback` never fires there.
- `_get_microphone_by_id()` looks up all-digit ids as ints: macOS ids are CoreAudio integers that come back from the `<select>` as strings, and soundcard matches a string that isn't an exact id against device names.
- **Switch device:** `switch_device(track, device_id)` restarts one track's capture thread on a new device without disturbing the session. Each track's loop holds its own stop `Event` (a generation token) checked before every FIFO push, so a thread a switch retires can never push after the switch even if `record()` was mid-block; the old thread is joined with a short timeout and the new one starts on the same FIFO. A session gone `degraded` from that track's device dying returns to `recording` through `update_recording_status()`. `current_device_ids()` feeds the panel's pre-selection. Runs off the request thread.
- A dead capture thread marks the session `degraded` — but not a track a `switch_device()` already retired. So does a device that delivers no blocks for `DEVICE_SILENT_S` (5 s), checked by the tick thread: CoreAudio's `record()` waits forever on an unplugged device instead of raising. If it delivers again, the session returns to `recording`.
- An error in one tick is logged and marks the session `degraded`; the tick loop goes on. Degraded is a live state: `_finalise` (local and Discord, including a Discord session whose rejoins ran out) ends a `recording` or `degraded` session as `completed`; only `failed` is kept.
- `set_live_sink(callback)` taps the mixed chunks for live transcription; a failing sink disables itself.
- Level gauge: per-track peak RMS since the last read (`get_and_reset_levels()`), so transients between ~1 s polls aren't missed.
- `_active_recording` is not cleared after a session; check `.status`.
- `capture_factory` and `ticker` are injectable for tests.

### Live transcription (`web/live_transcribe.py`)
- `LiveRingBuffer` accumulates aligned mic/system/mixed PCM from the live sink.
- `find_commit_boundary()` scans only the last ~1.6 s with Silero VAD (avoids O(n²) rescans). It cuts once ≥0.6 s of silence follows speech, or force-cuts at 15 s.
- `attribute_speaker()` picks each line's input by louder track. `mic_label`/`system_label` then pin that input's lines to one name (`You` by default on the mic); None means detect, which asks the labeler (below) and shows `Other` when no profile matches. If neither track clears the noise floor (`NOISE_FLOOR_RMS`, int16 RMS; the default is level 32, about 300 RMS), the chunk is dropped, since Whisper hallucinates text over room tone.
- `transcribe_array()` reuses `transcriber._model` on an in-memory array; safe because `JOB_LIVE` holds the only queue slot.
- `get_noise_floor` is re-read every iteration so the slider applies to the next chunk.
- **Level scale.** The Record page's gauges and slider use a 0–100 scale pinned to digital full scale: `level_from_rms()` maps an int16 RMS to dBFS (`20·log10(rms / 32768)`), then −60 dBFS (`LEVEL_FLOOR_DBFS`) → 0 and 0 dBFS → 100, clamped; `rms_from_level()` inverts it, with level 0 → 0 RMS (no floor). It is logarithmic so speech (roughly 40–70) isn't squeezed into the bottom few percent, and it doesn't depend on sample rate. The conversion lives only here: the status SSE sends levels, the slider posts a level, and the job keeps RMS.
- `initial_prompt` is never chained from previous output; chaining causes repetition loops. The merged hotword list for the recording's campaign (`vocabulary.hotwords_for`) is passed on every chunk (read once at session start); they are fixed text, so they can't loop.
- Per-chunk errors go to `on_warning` (the job log) and don't end the loop.
- No pyannote diarization here: the post-session Transcribe pass is the authoritative transcript.
- An optional `attribute(start_sample, end_sample, noise_floor)` callback replaces track-RMS attribution for a buffer without mic/system tracks (Discord); it returns a name, or None to drop the line.

### Discord live preview (`web/discord_live.py`)
- The JDA sidecar sends the pre-mixed `__mixed__` track plus a stream per speaking user. `BotManager.set_live_sink(sink, on_end)` taps both after downsampling: mixed frames go to `push_mixed()`, per-user frames to `note_user_frame()` (after the speaker binding, so the name lookup sees it). A sink that raises is detached, never the session.
- `DiscordLiveBuffer` implements the ring-buffer interface `run_live_loop` uses (`snapshot`/`drop_prefix`/`len`). It keeps the mixed PCM, and per mixed frame (a ~20 ms slot) the peak RMS of each user's frames since the previous mixed frame. Per-user audio isn't kept: it arrives only while someone speaks and isn't sample-aligned with the mix.
- `attribute()` sums each user's slot energies (those at or above the noise floor) over the line's span from the last snapshot; the highest total wins, ties to the smaller id. Nobody above the floor drops the line. Lines show the bound profile's display name, else `Speaker N` by first appearance.
- `_start_discord_live_transcription()` (record routes) submits `JOB_LIVE` with a `DiscordLiveBuffer` as `ring_buffer`; `run_live_job` skips `build_labeler()` when the buffer has `attribute`. `_finalise()` (and the no-token exit) calls `_end_live()`, which detaches the sink and stops the job once, whether the user pressed Stop or the session ended on its own.
- The noise-floor slider works for Discord too: `/api/record/live-noise-floor` finds the active session through `_current_active_recording()`, and `attribute()` compares each user's frame RMS against the job's floor. The Record page shows the slider for both sources; the mic/system meters and **Switch device** stay local-only.

### Live speaker names (`web/live_speakers.py`)
- RMS attribution only says which input a line came from, and several people can share one: OS loopback is already mixed, and a table can sit around one mic. For an input set to detect, `LiveSpeakerLabeler.label()` names the line: it embeds the line's span of **that input's track** (WeSpeaker, in memory, no temp file), adds it to a per-session `VoicePool` (joins the closest running-mean centroid at cosine ≥ `POOL_THRESHOLD`, else opens a new voice), then runs `assign_labels` over every centroid against the candidate profiles at `MATCH_THRESHOLD`. Each profile names at most one voice; an unmatched voice shows "Other". Both inputs share one pool, so a profile can't name a mic voice and a different system voice. Lines on a pinned input are never embedded.
- Both thresholds are 0.35, below the offline 0.55: a live line is one short excerpt, and in `scripts/live_diarization_eval.py` the lower threshold labelled more speech correctly (more pool voices, each purer). The harness imports `VoicePool` and defaults to `POOL_THRESHOLD`, so it replays the shipped pool. It names voices once from the final centroids, though, while the live labeler re-matches on every line, so names early in a session can be worse than its figure. Re-run it before changing either threshold or the embedding model.
- Matching re-runs on every line, so a voice's name can change as its centroid grows. Lines already sent keep the label they had.
- Candidates (`candidate_profiles()`): current-model profiles with an embedding, limited to the recording's campaign roster when it has a campaign (the Transcribe pass's filter), minus anyone pinned to an input. They're read once at job start, so an enrollment made mid-session applies to the next session.
- `build_labeler()` runs once at job start, unless both inputs are pinned, on the live thread, which never delegates to `ml_worker`, so the embedding model loads in the server process beside the live Whisper model. It embeds 1 s of synthetic noise as a warm-up, so a broken call path is caught once here and the first-call latency lands at job start. It returns `None` (plain "Other") when there are no candidates, in which case the model is never loaded, or when the model load or warm-up fails (logged, plus one generic line in the job log). A failed or NaN embedding, or a line shorter than `MIN_EMBED_S` (0.5 s), keeps "Other" for that line; the first failure per session is logged at WARNING.
- A line holding two voices gets one label; the harness found that in about a fifth of live-sized utterances.

### Record routes (`web/routes/record.py`)

**JSON API**
- `GET /api/record/status` — `{"active": false}` or the active recording + `"active": true`; backs the global banner.
- `GET /api/record/devices`, `POST /api/record/start-local` / `stop-local` — device ids are held in memory, never stored.
- `POST /api/record/switch-device` — `track` (`mic`/`system`) + `device_id` (must be in that track's enumeration) restarts one local track on a new device; a Discord session and an unknown device are generic 400s.
- `POST /api/record/start` / `stop` — Discord sessions. Start also submits the live preview job; the response's `live_transcript_delayed` is true when another job holds the queue.
- `GET /api/record/channels` — guilds and voice channels the bot can see; fills the Record page's guild/voice-channel picker, with raw-ID entry as a fallback when it errors (`no_token`/`invalid_token`/`fetch_failed`).
- `POST /api/record/live-noise-floor` — `{"level": 0–100}`; updates the active session's (local or Discord) `JOB_LIVE` noise floor (stored as int16 RMS).
- `/api/recordings/*` (list, detail, transcribe, delete) back `wisper record list/show/transcribe/delete`. `_recording_to_dict()` never includes filesystem paths.
- `POST /api/recordings/{id}/delete` removes only the database rows unless `?purge=true`, because it has no confirmation step. The CLI passes `purge=true` after its own prompt.
- `_current_active_recording()` is the one resolver for "which manager has the active session".

**HTML**
- `GET /record` — start forms, active-session toolbar, live ticker, noise-floor slider (both sources), level gauges (local) on the 0–100 level scale (the bar width is the level; the slider starts at the running live job's floor, else `NOISE_FLOOR_LEVEL`), and a **Switch device** card for local sessions (per-track device selects, current device pre-selected). Speaker meters render only for Discord (local sessions have no per-participant data).
- `GET /record/sse` — status stream; local sessions include `mic_rms`/`system_rms`.
- `POST /record/marker` — `fetch()`, not a form, so the ticker keeps its scroll position. `GET /record` reads the session's markers from the database (the managers' in-memory `Recording` never sees them) into the ticker's `data-markers`, and the page replays them on load.
- `GET /recordings` — list with bulk-select delete. Active and degraded rows have no checkbox. Bulk submit uses a separate hidden form because each row already contains its own form.
- `GET /recordings/{id}` — detail; for a stopped local session without a transcript, renders `live_transcript.md` server-side as a static draft.
- `GET /recordings/{id}/live` — SSE of live lines with index resume; caches the last-seen job so a line committed as the job ends still streams; ends with a bare `{"type": "snapshot"}` when the job is gone.
- Delete routes call `_purge_recording_files()` first: removes `recordings/<id>/` and, if transcribed, the transcript and its sidecars (reusing `transcripts.py` helpers). Best-effort, and refuses while the session is active (writers still hold file handles).
- Who's on each input: the start form and `POST /api/record/start-local` take `mic_speaker` and `system_speaker`, each `detect`, `profile:<key>`, or blank for the input's default ("You" on the mic, detect on system audio). `_pinned_speaker()` resolves them, and an unknown profile gets the default. Both are remembered. The selects are hidden when nobody is enrolled.
- `_validate_recording_id()` plus a `_uid_guard` round-trip gate every id used in a path or redirect.

**Template rules**
- `{% block extra_scripts %}` must be a top-level sibling of `{% block page %}`. Nested, Jinja renders it twice under `extends`, opening duplicate SSE connections.
- An `{% if %}` around a `{% block %}` tag does not make the block conditional; put the condition inside the block.
- Page scripts are files in `static/pages/`, never inline (`test_page_scripts.py`). Load them with a plain `<script src>` (no `defer`) where the page needs them, and pass server values as `data-*` attributes on that tag; the script reads `document.currentScript.dataset` at its top level, since `currentScript` is null inside callbacks.
- Calls into `app.js` run inside a `DOMContentLoaded` listener, because `defer`red `app.js` executes after page scripts.

### Transcribe hand-off
A recording started without a name is stored with `default_recording_name()`: `<campaign display name> YYYY-MM-DD`, else `Recording YYYY-MM-DD`, in the server's local date (`create_recording()`). So pages, the banner, the live job's name, and the first transcript's stem never fall back to the id. Names needn't be unique; same-day transcripts get ` (2)` stems.

`POST /recordings/{id}/transcribe` submits the recording's combined track (`combined.flac`, or a legacy `combined.wav`) in place as a normal transcription job with `title=recording.name`, `source_name=recording.name or recording.id` and the recording's campaign. The input is not an upload, so nothing moves, renames or deletes it. `original_stem` is the stem of the recording's linked transcript when it has one (a re-transcribe replaces it in place, even after a rename), else the recording id. `title` is separate from the stem because a free-text name must never become a filename. The first run's output dir comes from `campaign_folders.ensure_folder(campaign_id)` (the root without one); a re-transcribe's comes from `locate(recording.transcript_id).dir`. A taken campaign folder refuses with `folder_taken`; an absent output root with `output_unavailable`. On success the HTML route redirects to the job page (`/transcribe/jobs/{job.id}`); the recording page links there (**View progress**) while its status is `transcribing`.

- The job carries `recording_id`, which is what makes the recording read as `transcribing` while it is pending or running. The folder the job writes into decides the transcript's campaign; `on_complete` links it (`link_transcript(recording.id, transcript_id)`), so the recording reads as `transcribed`. Nothing needs undoing on failure or cancellation.
- `overwrite=True`: the output is the recording's own transcript, so Re-transcribe (behind a confirmation) replaces it and keeps its campaign place.
- `link_transcript()` runs in `on_complete`, after the sidecar is written; until then `audio_path()` finds no recording for the transcript. `Recording.transcript_id` and `transcript_path` are filled on load from `recordings.transcript_id` (the path from `locate(id).md`); `save_recording` writes `transcript_id` as is and never creates a transcript row.
- Stopping a session never auto-queues a transcribe.

`/transcripts` lists `completed` recordings with audio on disk under "Awaiting transcription", each with a Transcribe button.

---

## Web Interface

### Stack

| Layer | Choice | Notes |
|-------|--------|-------|
| Backend | FastAPI (uvicorn) | `wisper server`; binds `127.0.0.1` unless `--host` is given |
| Templates | Jinja2 | Server-rendered; HTMX for partial updates |
| Reactive UI | HTMX 1.9 (vendored) | `static/htmx.min.js` |
| Styling | Tailwind CSS v4 | `static/tailwind.min.css` prebuilt; tokens in `static/input.css` `@theme` |
| Fonts | Newsreader, Geist, JetBrains Mono, Instrument Serif | Self-hosted woff2 (SIL OFL) |
| Icons | SVG macros | `partials/icons.html` |

No CDN or network access is needed at runtime.

### Design system
"Studio": 204 px left sidebar, near-black background (`#0b0f17`), paper-cream text (`#f3ead8`), cyan (`#5fd4e7`) reserved for live/active states.

Tokens in `input.css` `@theme`: `--color-ink-*` backgrounds, `--color-paper*` text, `--color-rule*` borders, `--color-accent*`, `--color-signal-{green,amber,rose}`, `--font-{serif,sans,mono}`. Component classes (`sidebar`, `toolbar`, `pill-*`, `btn`, …) live in `@layer components`.

### Templates and assets
- All pages extend `base.html`: sidebar, `#global-recording-banner`, and `toolbar`/`page`/`extra_scripts` blocks.
- The sidebar polls `/api/sidebar-status` every 5 s.
- `app.js`, `pages/*.js`, and `tailwind.min.css` are cache-busted with `?v={{ static_mtime(...) }}`, which stats the file on every render. The package version can't be used because static edits don't restart a `--reload` server.
- Transcript routes address a session by its database id; the legacy `/transcripts/{name}` URL redirects to the id when the name is unique. Redirect `Location` headers use server-side ids; JS uses `encodeURIComponent()`.

### Re-transcribe (`POST /transcripts/{transcript_id:int}/retranscribe`)
- A recording-linked transcript goes through the same hand-off as `POST /recordings/{id}/transcribe` (`_submit_recording_transcription`). On an error code the route redirects to the transcript page with `?error=<code>`.
- Any other transcript submits its `audio_path()` (the kept `<stem>.flac`) with `original_stem` set to its current stem, `output_dir` set to its folder, `overwrite=True`, `title` and `source_name` from its frontmatter, and `source_file` falling back to the audio's name. The input is not an upload, so nothing deletes the FLAC. `write_sidecar()` sees the same audio file and deletes nothing. That holds even when the audio is in another folder than the `.md` (a partial move). A linked recording's own track is used instead, unless the transcript has its own audio of a different length (`transcript_store.audio_is_copy`), which an upload put there; `storage trim` applies the same check before deleting a copy.
- `job_history.last_transcription_params(transcript_id)` supplies the session settings of the transcript's latest completed transcription job: language, speaker counts, `no_diarize`, `include_timestamps`, `post_refine`, `post_summarize`. Engine settings (model, device, compute type, VAD, alignment) come from the current config, so a rerun is how a better model reaches an old session. Hotwords and prompts are free text and never stored, so the rerun uses the config's vocabulary. `overwrite` and `campaign` are never returned, because the route passes its own.
- The route passes the transcript's current campaign as `campaign=`, and `output_dir = loc.dir`/`original_stem = loc.stem` so a misplaced session is replaced where its `.md` is. Speaker matching then uses that campaign's roster; the folder already decides the campaign, so the transcript keeps its position.
- The button on `transcript_detail.html` shows only when `audio_url` is set. Its confirm text goes through `|tojson` because it contains apostrophes.

### Transcript playback
- `GET /transcripts/{transcript_id:int}/audio` serves `transcript_store.audio_path()`: the transcript's `audio` file, else its recording's combined track (`combined.flac` as `audio/flac`, or a legacy `combined.wav` as `audio/wav`). It returns 404 when there is none.
- The route serves a file only under the output root, `<data dir>/recordings/`, or `<data dir>/transcript-files/`, as `audio/wav`, `audio/flac`, or the `mimetypes` guess (404 if unknown). `FileResponse` handles Range requests, which seeking needs.
- `_anchor_blocks()` adds `data-start="<seconds>"` to each block span whose timestamp `time_utils.parse_timestamp()` reads. A block without a timestamp has none, so a transcript without timestamps gets a plain player.
- `transcript_detail.html` renders the sticky player bar only when `audio_url` is set. The Follow along button needs `has_timing`.
- The page script is in `app.js`. It binary-searches the sorted `[data-start]` spans on `timeupdate` and toggles `.block-playing`.
- A marker list comes from `recording_for_transcript()`. Its `elapsed_s` is wall-clock time, so it can drift from the joined combined track.

### Global JS (`static/app.js`)
- `wisperConnectLiveStream(url, onLine, onSnapshot)` — shared SSE connector for live lines. De-dupes on `start_s|speaker|text` because the server's resume cursor is per connection, so a reconnect replays everything.
- `wisperTickerAppend()` / `wisperTickerAppendMarker()` — Record page ticker rows (markers are rose, italic, speaker-less). Rows are ordered by seconds since session start (`data-t`), newest on top, so markers replayed on load sit among the replayed lines. The ticker scrolls and never drops lines.
- `wisperPlayExcerpt` — inline audio player for the Speakers page and enrollment wizard.
- Global recording banner — polls `/api/record/status` every 4 s (except on `/record`) and shows an elapsed timer and a Stop button. The session name is HTML-escaped before `innerHTML`.

### Job Queue (`web/jobs/`)
A runner is a function that takes the `Job` (and the ML worker when it needs the GPU) and sets the job's final state; only `JobQueue` knows about the queue. `web/jobs/__init__.py` exports what the rest of the app uses.

In-memory `dict[str, Job]` drained by one asyncio task; each job runs via `asyncio.to_thread()`. **One job at a time** for every type, because the model globals aren't thread-safe. The queue itself isn't persisted: after a restart nothing resumes, but every job's record survives in job history (below).

**Job history** (`job_history.py`, migration v6 `jobs`): every job is written through at submit (`JobQueue._enqueue()`), when the worker starts it, at its terminal state, and on a pending cancel. Rows keep the generic error text (never exception text), the last 200 log lines, an allowlisted `params_json` (no paths, secrets, or free text; transcription jobs add the resolved `output_root`, which can be a campaign folder), and the job's direct subject (`transcript_id`, `campaign_id`, `recording_id`, all `ON DELETE SET NULL`, linked only to rows that exist). At startup, rows left `pending`/`running` become `failed` / "Interrupted by restart"; jobs are never resumed. A clean shutdown records the running job the same way as it happens: `stop()` cancels the worker, and `_worker` catches `asyncio.CancelledError` (a `BaseException`, so `except Exception` misses it) to mark the job failed, delete its temp upload, and set `job._cancel_event`; the `finally` would otherwise record a still-`RUNNING` job as completed. The event matters because the job thread runs in the default executor, which the interpreter joins at exit: an LLM job inside `cancel_scope` returns on its own, while a job that never sees the event blocks exit until its stream's idle timeout fires. The in-memory queue keeps its 50-job cap; the database keeps every job. A job's campaign is derived, not stored for jobs whose subject isn't a campaign: its transcript's current campaign, else its recording's, else the `campaign` it was submitted with (`params_json`). History queries (`job_history._FROM`) and the dashboard's Campaign column (`dashboard.job_campaigns()`, for jobs still in memory) apply the same rule, so a moved transcript's jobs follow it and `?campaign=` lists a campaign's transcription jobs. The dashboard merges live jobs with history (20 newest); `/jobs/history` pages all of it (50 per page, filter by type/status, or `?transcript_id=<id>`/`?campaign=` from the "Jobs" links on those pages); `/transcribe/jobs/{id}` falls back to the stored record when the job is gone from memory. A recording's `transcribing` state and job link come from `jobs.recording_id`. `test_enum_checks_mirror_python_constants` fails if a `JOB_*` type, status, capture state, or speaker source is added without a migration.
- **The busy guard's row is required, not best-effort.** `job_history.active_jobs(conn, transcript_id=, campaign_ids=, campaign_slugs=)` reads the whole source and target campaign, because journal and relabel jobs read every session of their campaign: a job counts by its `transcript_id`, its `campaign_id`, its transcript's campaign, or the `campaign` in `params_json`; a Discord or local capture (no `jobs` row) counts by its `campaign_id` or `transcript_id`. The query spells `status IN ('pending', 'running')` exactly as the `jobs_active` partial index does, so it uses the index. It takes the caller's `conn` and runs inside the write transaction, so a job submitted between check and write can't be missed. `_enqueue()` records the jobs the guard reads (transcription, `campaign_journal`, `speaker_relabel`) through `job_history.record_required()` **before** tracking and queueing them, and re-raises: a submit whose row can't be written fails, the job isn't queued, and the upload is removed. The other job types keep the swallowing `record()`, as do all status updates. Not covered, accepted: a CLI `wisper transcribe` run writes no `jobs` row, so it isn't seen; rows left pending/running by a crashed server count as busy until the next start runs `mark_interrupted`.

Job types:
- **Transcription** — `process_file()`, optionally chaining refine/summarize (`post_refine`/`post_summarize`) in the same thread.
- **`refine` / `summarize`** — `submit_llm()`. Provider output is captured by redirecting `sys.stderr` for the job thread (safe under one-job-at-a-time).
- **`JOB_CAMPAIGN_JOURNAL`** — `submit_journal()`: fold next, fold all, or rebuild.
- **`JOB_CAMPAIGN_SUMMARY` / `JOB_CAMPAIGN_RECAP`** — `submit_campaign_summary()` / `submit_campaign_recap()`: one LLM pass over every summarized session, or the last 1–3, via `campaign_digest.generate_combined_summary()` / `generate_recap()`. An LLM error soft-fails with the generic per-type message; no summarized session is a clean completion.
- **`JOB_SPEAKER_RELABEL`** — `submit_relabel()`: `relabel_campaign()` with audio backfill; logs renames and skipped sessions.
- **`JOB_ENROLL`** — `enroll_mode` selects:
  - `wizard` — embeddings for renames already applied by the wizard. Carries only the transcript path, rename groups, and device; re-reads the sidecar. `output_path` is set at submit so "View transcript" works immediately. For a campaign transcript it then propagates names with `relabel_campaign(backfill=False)`; a propagation failure is logged and doesn't fail the job.
  - `standalone` — `/speakers/enroll` upload: convert → diarize → pick the speaker with the most speech → enroll or EMA-update. The upload is renamed to `wisper_enrollsrc_<tag>_<job-id>` at submit and deleted in a `finally`, or by `cancel()` when the job is cancelled while pending.
  - `recording` — enroll an unbound Discord speaker from their per-user track, then bind the id in the recording and campaign (best-effort follow-ups). Never deletes recording audio.
- **`JOB_LIVE`** — open-ended; runs `run_live_loop()` until `stop_live()` sets `live_stop_event`, which is normal completion, not cancellation. It holds the only worker slot for the whole session. Lines go to `job.live_lines` and `recordings/<id>/live_transcript.md`.
  - `noise_floor` lives in `job.kwargs` and can be changed while running (`set_live_noise_floor()`).
  - `find_live_job_for_recording()` scans pending/running jobs instead of storing the job id on the recording.
  - If `live_stop_event` is already set when the worker reaches a `JOB_LIVE` job (the session ended while it waited behind another job), the job fails with "Live transcript never started — the job queue was busy for the whole session". `_start_live_transcription()` and `_start_discord_live_transcription()` also warn up front (`?error=live_delayed`) when another job is active.
  - `stop_all_live()` runs on shutdown before `job_queue.stop()`: a running `to_thread` can't be cancelled, and an unstopped live thread would block exit.
  - The generic cancel button routes `JOB_LIVE` through `_stop_live_transcription()` (clear the sink, then `stop_live()`); the normal cancel event is never checked by the live loop.

**Errors.** `_set_job_error()` maps exceptions to generic strings — `InterruptedError` → `"Cancelled"`, `FileNotFoundError` → `"Input file not found"`, else a per-type "see server logs" message — and logs the real traceback. `job.error` renders into HTML, so exception text (which can contain paths) is never shown.

**Progress.** `_JobReporter` (see "Progress and cancellation") feeds `job.log_lines`/`job.progress`. `GET /transcribe/jobs/{id}/stream` streams both plus status.

**Cancel.** `POST /transcribe/jobs/{id}/cancel` fails a pending job immediately; for a running job it sets `_cancel_event`. A transcription job sees it the next time it reports progress (or `MLWorker.call()` poll); the LLM job runners enter a thread-local `cancel_scope(job._cancel_event)`, and the streaming clients poll it, so journal, digest, refine, and summarize jobs on Ollama or LM Studio stop within ~0.25 s even mid-stream. A Stop during a transcription's chained post-processing skips the LLM step and the job still completes.

**Web uploads.** Each upload lives in its own `wisper_upload_<tag>_<job-id>/` folder, so the job can delete everything it made whatever the file is called.
- `JobQueue.submit()` moves the `wisper_upload_*` temp file to `<folder>/<original_stem><suffix>` (`upload<suffix>` if the filesystem refuses the name), records `Job.upload_dir` and `Job.is_web_upload`, and freezes `needs_extraction` from the original suffix so the job page's Extract step is stable. It sets `output_stem` to `original_stem` and forwards `source_name`, so the transcript is named after the job and its frontmatter `source_file` is the original filename. It resolves `Job.transcript_id` from the output dir and `original_stem`. A non-upload input (a recording's combined track) is never moved or renamed.
- The job extracts the first audio track to `<folder>/extracted/audio.wav` (a fixed name, in a subfolder, so it can never be the upload itself), deletes the upload, and runs the pipeline on the WAV. A 16 kHz mono WAV upload is used in place.
- After the pipeline: excerpts are cut from the WAV; the WAV is encoded to `transcript_store.audio_target()` (`<stem>.flac` beside the transcript; for a `.md` under a campaign root, `<data>/transcript-files/<id>/<stem>.flac`, decided by the `.md`'s directory, and no new audio at all when that `.md` has no row yet; excerpts go to the same folder); `write_sidecar()` (or `set_audio()` when there is no sidecar) records it as the `audio` row; the folder is deleted. Failure or cancel deletes the folder, and a FLAC is written only after the pipeline succeeds, so a failed job leaves nothing in the output dir.
- **No new audio never deletes the old audio.** If the encode fails, or `<stem>.flac` belongs to someone else, the job keeps the transcript's existing registered audio (such as a legacy `<stem>.mp4`) and logs it; the job still completes.
- `_write_enrollment_sidecar()` omits `input_path` for a recording job, so a recording's audio never becomes a transcript's `audio` row.

**Retention.**
- At most 50 terminal jobs are kept (`_MAX_RETAINED_JOBS`, oldest pruned first); pending/running jobs are never pruned.
- `log_lines` are capped at 1000 and `live_lines` at 2000, trimming from the front and counting drops.
- `_append_capped()` and `resume_slice()` are the shared implementations for capping and SSE resume.
- These are internal constants, not config.

### Upload progress
`transcribe.html` posts via `XMLHttpRequest` for byte-level progress on large files; the route is unchanged.
- Upload `progress` drives the bar; upload `load` switches to "Processing…" while the server spools the file.
- On completion the page navigates to `xhr.responseURL`. The route always 303s, so this covers both success and validation errors.
- Network errors re-enable the buttons and show an inline error. Both submit buttons are disabled during the request.
- `start_transcribe` validates `model_size`/`device`/`compute_type` before spooling the upload; invalid values redirect to `?error=invalid_option` without echoing the value.

### Speaker enrollment (web)
A post-job wizard replaces interactive CLI prompts. There are two entry points, both backed by `web/enroll_shared.py` so they can't drift:
- **Transcript-centric** (`/transcripts/{transcript_id:int}/enroll`) — reads `_diar.json`; restart-safe; preferred.
- **Job-based** (`/transcribe/jobs/{id}/enroll`) — uses in-memory job state; only while the server session lives.

On transcription completion, `jobs/transcription.py`:
1. `_extract_speaker_excerpts()` cuts each label's clip from its longest solo diarization turn (same selection as embedding extraction), clamped to `min(12 s, turn length)` so the clip doesn't bleed into another speaker. The `.txt` holds every aligned word run overlapping the clip. A label with no usable turn falls back to its longest aligned segment.
2. Keeps the audio as `<stem>.flac`, or in the data dir for a campaign root (see "Web uploads").
3. `_write_enrollment_sidecar()` stores the segments, the `speaker_map` the formatter used (provenance `auto`), per-label embeddings, and the audio copy's path via `transcript_sidecar.write_sidecar()`.

`enroll_shared.py`:
- **`resolve_current_names()`** — the one answer to "what does this raw label display as": the stored speaker map (`transcript_speakers`), else `build_legacy_label_map()` (interval-matching timestamps against diarization spans).
- **`template_current_names()`** — drops entries whose value is still a raw `SPEAKER_XX` label, so untouched fields start empty and can't create junk "SPEAKER_03" profiles.
- **`apply_renames()`** — fast, runs in the request. Ignores raw-label-shaped new names. Rewrites the transcript in **one pass**: each block is attributed to a raw label once: by its displayed name when exactly one label currently has that name, otherwise by timestamp among the labels sharing the name (or all labels if the name isn't in the map). The name comes first because block timestamps are whole seconds and overlapping turns put many of them inside another speaker's turn. Only renamed labels' blocks change. Changed labels get `speaker_map_source` = the caller's `source` (`manual` from the wizard); pipeline-shaped names (`AUTO_NAME_RE`) are never grouped for enrollment. This handles swaps (Alice↔Bob) and two labels sharing a display name. Frontmatter `speakers:` is rewritten via YAML round-trip (`formatter.rewrite_frontmatter_speakers()`), skipping names shared by several labels. The `.md` is written with `save_transcript()` (reindexed for search), then the names with `set_speaker_names()`. Returns eligible renames grouped by target name.
- **`enroll_profiles()`** — runs in `JOB_ENROLL`. A label's vector is its stored embedding (`stored_embeddings()`), else extracted from the audio, which is converted lazily and at most once. A group with a label that has neither is skipped whole and reported by name. Existing profiles get EMA updates (`update_embedding()`), never `enroll_speaker()`, which would overwrite metadata. New profiles get `enroll_speaker()` with the vector (averaged when several labels map to one name), the transcript's excerpt as `clip_source`, and the transcript's name as `source_name`. Adds each profile to the campaign if it isn't already a member.
- **`enrollable_labels()`** — splits labels into `(enrollable, skipped)`: a label is enrollable with a stored embedding, or when `audio_available()`. Old-space embeddings count as absent.
- **`excerpt_candidates()`** — the excerpt label spellings to try for a raw label (raw, then the legacy display-name key).
- **`find_excerpt_clip()`** — the one excerpt disk lookup + CodeQL guard, scoped to a single transcript stem (every transcript reuses `SPEAKER_00`…). The job-based excerpt route 404s once the job is gone instead of guessing.

Submit flow: rename synchronously; if nothing is eligible, redirect back; compute `enrollable_labels()` for the submitted labels from the transcript's sidecar; if any group is fully enrollable, `submit_enroll()` and redirect to the job page via `job.id`, else redirect back. Either redirect carries `?notice=enroll_audio_missing` when a label was skipped. Partial enrollment is deliberate: the labels with data still enroll. The wizard shows a banner before submit when any speaker has no saved voice data and the audio is gone.

### Startup cleanup
`app._cleanup_orphaned_uploads()` deletes `wisper_upload_*` folders and files plus `wisper_enroll_*` and `wisper_enrollsrc_*` files from the temp dir at startup. Every name carries a tag for the data dir (`web/temp_uploads.py`), and only this data dir's are swept, because servers on other data share the temp dir. A transcription upload lives in `wisper_upload_<tag>_<job-id>/` until its job ends, and the job deletes the folder on success, failure, or cancel (pending or running); an enroll upload is renamed to `wisper_enrollsrc_<tag>_<job-id>` at submit and deleted in a `finally`, or by `cancel()` for a job cancelled while pending. The sweep only covers a crash, and at startup the in-memory queue is empty.

### Route lookups
A route gets its object from a helper that returns it or raises `EarlyResponse` (`web/_responses.py`) with the 400, 404, or redirect to send; `create_app()` registers the handler. So a route body starts with an object that exists: `_require_campaign(slug)`, `_located(id)` / `_present(id)` (the `.md` is there too), `_recording_or_redirect(id)` / `_recording_or_json_error(id)`, `_finished_job(request, id)`.

### Route security
CodeQL scans every PR. The patterns (see also CLAUDE.md):
- **Path traversal (CWE-22):** `os.path.basename()` then `os.path.abspath(join(base, name)).startswith(base + os.sep)`. `validate_path_component()` checks the name with `re.fullmatch`, because `$` also matches before a trailing newline. Not `Path.resolve()` — CodeQL doesn't treat it as a sanitizer. Filenames use this guard rather than an allowlist so Unicode titles work.
  The `startswith` check must guard the very value that reaches the filesystem call (`if not target.startswith(base): return False`, then the calls). A check whose result only sets a flag, as in a search loop, is not seen as a guard; `delete_unowned_file()` finds its directory in a loop, then re-checks `target` directly.
- **Open redirect (CWE-601):** `_validate_job_id()` (regex + `os.path` round-trip), then redirect using the server-generated `job.id`, never the user value.
  The same holds for slugs: `validate_path_component()` output still counts as user input for CodeQL's redirect query, so a redirect uses the loaded object's field (`campaign.slug`, `recording.id`), never the validated request value. `error_redirect()` accepts only a same-site path (one leading `/`, then word characters, `-` and `/`) and a `[a-z0-9_]+` code; anything else falls back to `/` or drops the code.
- **Errors:** generic codes (`?error=enroll_failed`), never `str(exc)`.
- **No client-supplied paths:** the output dir is resolved internally — the campaign slug selects `campaign_folders.ensure_folder(campaign_id)`, never a path from form data.
- **XSS:** rendered transcript markdown passes through `_sanitize_html()` before `| safe`. It strips `<script>`/`<iframe>`/`<object>` with content, `<embed>`, `on*` attributes, and `javascript:`/`data:`/`vbscript:` URLs (after removing whitespace/control characters and lowercasing).
- **Headers** (`_SecurityHeadersMiddleware`): `nosniff`, `X-Frame-Options: DENY`, `strict-origin-when-cross-origin`, and a CSP that still allows `'unsafe-inline'` scripts because templates use `on*` handler attributes.
- **Trust model:** no auth (single-user tool). `web/origin_guard.py` refuses what another website could do through the user's browser: a non-GET request must carry `Sec-Fetch-Site: same-origin`/`none`, or an `Origin` equal to `Host` (or `X-Forwarded-Host`, for a proxy that replaces `Host`), or neither header (not a browser); and `Host` must be a name an outside site can't own (DNS rebinding), extended by `WISPER_ALLOWED_HOSTS`. The server binds `127.0.0.1` by default; Docker passes `--host 0.0.0.0`. State-changing endpoints are POST-only.
- **Model menus:** provider-returned model names are rendered with `textContent`, never `innerHTML`.
- **Cloud model discovery** accepts an optional typed key via POST (never in a URL), capped at 512 chars. Errors return a generic message, never exception text that could contain key fragments.

### Job progress display
The job page shows step pills and one bar split into equal per-step slices:
- Transcription: T → D (→ A) → F (→ R → S with post-processing). Refine: R. Summarize: S. Enroll: E. Journal: J.
- **Align step:** shown when `Job.will_align` is true, which mirrors `process_file()` (diarization on, a HuggingFace token, `forced_alignment_enabled()` for the job's device). `JobQueue.submit()` freezes the `forced_alignment` setting into the job's kwargs so the pill and the run agree if the config changes while queued. The "Aligning" bar and the "Aligned words" log line drive it.
- The active step is detected from log keywords; tqdm percentages fill its slice.
- **The bar never moves backwards.** `setBar()` keeps a high-water mark, so a new bar starting at 0% can't pull it back.
- **Diarize has two stages.** pyannote 4.x reports progress only for segmentation and embeddings, and `diarizer._DiarizationProgressHook` gives each its own bar, labelled `Diarizing 1/2 · segmentation` / `Diarizing 2/2 · speaker embeddings`. The hook closes a bar only on a step change, because segmentation's `completed` overshoots `total` and then reports once more for the orphan last chunk. Embeddings progress counts batches of `embedding_batch_size` (32) (chunk, local speaker) pairs, so its unit is `batch`. Each stage logs `Diarize <stage>: N chunks|batches (Xs)` when done. On the page, `diarizeProgress()` maps segmentation to 0–10% of the Diarize slice and embeddings to 10–100%. That split comes from a 2.5 h CUDA job, where segmentation took ~5% of diarize time. Both stages scale linearly with audio length. The page matches the words "segmentation" and "embedding" in the bar text, so keep them in the labels.
- `tests/test_web_routes.py` runs the page's script under Node (skipped without it) to check the bar through the diarize stages.
- With no tqdm update for ≥5 s (LLM steps, enrollment), the bar creeps ~1 %/5 s up to 90 % of the slice. The ETA and rate clear when a step starts, so a finished step's `0:00` doesn't linger.
- MLX transcription reports real progress: `_transcribe_mlx()` passes `verbose=False`, which enables mlx-whisper's frame-based tqdm bar (the default `None` disables it). It advances once per 30 s decoding window.
- The `done` event carries `summary_path`, `transcript_id`, and `job_type` so the page shows the right follow-up links (the JS links `/transcripts/<id>` and, with a summary, `…/summary`).

### Transcripts and dashboard
- `.summary.md` files are hidden from the list and shown as a notes icon on their transcript.
- Bulk actions: tick rows on `/transcripts` to delete them (`/transcripts/bulk-delete`, through `delete_transcript()`) or move them to a campaign (`/transcripts/bulk-campaign`). Both post transcript row ids.
- Missing transcripts (`missing_since`) are flagged on the Campaign page, with **Relink** and **Remove**, and listed in the Needs attention panel on `/transcripts`.
- The Dashboard System card shows Whisper state and LLM readiness. For cloud providers it shows only a boolean and a generic hint; keys never reach templates.

### Settings page (LLM)
- Provider, model, endpoint, temperature, and API keys. A blank key field never overwrites a stored key. Env vars take precedence.
- A custom model combobox is used because `<datalist>` behaves inconsistently across browsers. Options come from `/config/ollama-status`, `/config/lmstudio-status`, `/config/ollama-cloud-catalog`, and `POST /config/{anthropic,openai,google}-models` (filtered to chat models). Local endpoints are read from saved config, never from request input. Selection uses `mousedown` so it fires before `blur` closes the menu.
- `POST /config/open-data-dir` opens the data dir in the OS file manager.

### Offline assets and CI
- `static/htmx.min.js`, fonts, and `tailwind.min.css` are committed.
- Every Tailwind build goes through `tailwind.build_css()`, which pins the binary to `TAILWIND_VERSION`. Different Tailwind releases emit different CSS for the same source; with one version, Windows and Linux output is byte-identical. `pytailwindcss` defaults to "latest" and caches whatever that was on first download, so an unpinned call drifts per machine. `tests/test_tailwind.py` fails if any caller bypasses the module.
- `app._build_tailwind()` rebuilds CSS at startup when `input.css` is newer than the output (mtime check); `pytailwindcss` needs no Node.
- Tailwind v4 scans every tracked text file (Markdown, docstrings, tests), not just templates, so a class-like word anywhere can change the output.
- `scripts/vendor.py` (`--check` to audit) re-downloads HTMX/fonts and rebuilds Tailwind.
- CI rebuilds Tailwind and fails on `git diff --exit-code` if the committed CSS is stale. The Claude Code pre-commit hook (`.claude/hooks/pre_commit.py`) runs the same rebuild before each commit Claude makes.

### Docker and launchers
- `docker-compose.yml`: `wisper`/`wisper-cpu` (CLI) and `wisper-web`/`wisper-cpu-web` (port 8080), sharing `x-volumes`/`x-env` anchors (`WISPER_DATA_DIR=/data`, `WISPER_OUTPUT_DIR=/app/output`); secrets come from `.env`. CLI and web containers can share `./data` safely; a native CLI alongside a running Docker Desktop container can't (see "Database"). The `Makefile` wraps common `docker compose` commands.
- `start.command` (macOS), `start.bat` (Windows), `start.sh` (Linux) run setup on first launch, then start the server and open the browser. The shell launchers are committed executable.
- **Dependency refresh:** setup stamps `.venv/.wisper-deps` after `pip install -e .`. The launchers reinstall whenever `pyproject.toml` is newer than the stamp (or it's missing), so updating an existing install picks up new dependencies. A failed reinstall leaves the stamp stale and the server starts anyway. `word_alignment` also names the fix when `transformers` is missing, since that's how a stale install shows up.
- `setup.sh`/`setup.ps1` check Python ≥ 3.13 and then SQLite ≥ 3.43 with FTS5 contentless delete (the same probe as `db.check_sqlite_capabilities()`, inlined since the package isn't installed yet), so an old system Python fails before ~2 GB of models download rather than at first server start.
- `setup.sh`/`setup.ps1` probe Ollama (`:11434`) and LM Studio (`:1234`) and offer a model picker, and show progress for long installs.
- `setup.sh --dev` / `setup.ps1 -Dev` install `.[dev]` instead of `.`, adding the test tools. The launchers' dependency refresh (`pip install -e .`) leaves an installed extra in place.
- `setup.ps1` installs CUDA `torch`/`torchaudio` **before** `pip install -e .`. Otherwise pip resolves the CPU `torch` first and dependent packages bind to the wrong build (`torch has no attribute _utils`).

---

## Test Strategy

- Tests live in `tests/`, one `test_<module>.py` per module (routes are grouped in `test_web_routes.py`, `test_record_routes.py`, and `test_record_live_routes.py`).
- **No GPU, network, or real audio.** `WhisperModel`, pyannote `Pipeline`, and embedding extraction are mocked; `load_wav_as_tensor` returns a fake tensor dict.
- `tests/conftest.py` autouse-patches `pipeline.load_config` with a safe baseline (including `forced_alignment = false`, so no test loads the real aligner on a GPU machine) so a developer's real config can't leak in, and points `WISPER_DATA_DIR` at a fresh temp dir (and clears `WISPER_OUTPUT_DIR`) so no test reads or writes the developer's real campaigns, profiles, config, or database. Each test therefore gets its own `wisper.db`, migrated on first connect. A fresh migrate is cheap enough that there is no session-scoped template DB. Enrollment tests patch `speaker_manager.load_profiles`.
- **Seeding:** `tests/_seed.py` stores data the way the app does. `seed_profile(s)`, `seed_recording`, and `seed_job` cover profiles, recordings, and jobs. `seed_sidecar` stores diarization data through `write_sidecar()`, so tests use the database path rather than the legacy sidecar fallback. `save_profiles`/`save_campaigns` are whole-store replaces used by tests only. `tests/_legacy_store.py` holds frozen JSON-era writers, used only by importer tests.
- **`test_schema.py`** pins the database itself: one violating statement per `CHECK`/`UNIQUE`/FK/subtype rule against a valid baseline, every cascade and trigger, and that every FK child column is indexed.
- **`test_e2e.py`** runs three flows through `TestClient` and the real job queue, pipeline, store, and search index, with only the ML/LLM/ffmpeg boundaries mocked: upload → transcribe → campaign → summarize → journal → rename → search → delete; a JSON-era data dir imported on first start, then used; and Discord recording → transcribe → delete the transcript → the recording is transcribable again.
- The aligner's tests (`test_word_alignment.py`) use a fake processor/model but the real `split_words_for_alignment()` from transformers, so word-mapping rules are tested against the actual splitter. `scripts/alignment_eval.py`'s pure logic is tested in `test_alignment_eval.py`.
- Real LLM HTTP calls are blocked for the whole suite; clients are tested with mocked httpx and fake SDK modules injected via `sys.modules`.
- Web tests use `TestClient`. Live-recording tests use a `JobQueue` that is never started, and inject jobs directly, so no real worker loads a model.
- Infinite SSE endpoints are tested by pulling one chunk from the `StreamingResponse` body iterator, not over HTTP.
- Recording managers are tested through injected fake sources (`tests/_discord_fakes.py`) and a scripted `capture_factory` + instant `ticker`.
- `test_db.py` covers the migration runner (rollback, `foreign_key_check`, snapshot, cross-process race under spawn), every guard, lease scenarios with `detect_runtime` mocked, and Windows path conversion via `PureWindowsPath`. Thread and process tests use `join(timeout)` so a lock bug fails instead of hanging the suite.
- Security controls have regression tests in `test_path_traversal.py` (null bytes, regex-busting ids, open-redirect/CRLF) and `test_owasp.py` (XSS sanitizer, headers, no stack traces).
- There is no JS test harness; client-only behavior (e.g. ticker de-dupe) is verified manually via `live-audio-test-plan.md` (this folder).

**CI** (`.github/workflows/ci.yml`):
- Python 3.13 and 3.14, both blocking — the versions shipped (Docker `python:3.14-slim`; `requires-python >= 3.13`).
- A `windows-latest` job (3.13) runs the storage tests (`test_db.py`, `test_path_utils.py`, `test_legacy_import.py`, `test_speaker_manager.py`, `test_campaign_manager.py`, `test_transcript_store.py` with a real locked-file `os.replace`, `test_journal.py`, `test_recording_manager.py`, `test_job_history.py`, `test_search_index.py`, `test_schema.py`, `test_file_registry.py`, `test_audio_utils.py`, `test_web_jobs.py`, `test_storage_trim.py`, `test_e2e.py`, `test_layers.py`) on a real Windows filesystem.
- Weekly cron adds a `latest-deps` job (`pip install --upgrade`, 3.14) to catch upstream breakage early.
- Lint: `ruff check .` with the rules in `pyproject.toml`, which look for mistakes and dead code, not layout. The version is pinned in the `dev` extra. There is no auto-formatter: reformatting would bury each line's history.
- Tailwind staleness check; CodeQL (GitHub default setup; the `Default_rule` ruleset blocks a merge on error-level or high-severity alerts).
- `docker.yml` smoke-builds the CPU image on push and PR to `main` when the Dockerfile, compose file, `pyproject.toml` or `src/` change. It builds without pushing and holds no secrets.
- Third-party actions (`docker/*`) are pinned to a full commit SHA with the release in a comment (`@<sha> # v4.4.1`); Dependabot's `github-actions` updates rewrite both. GitHub's own `actions/*` stay on major tags.
- Dependabot watches `pip`, `docker`, and `github-actions` weekly.

---

## Known Constraints

| Constraint | Detail |
|-----------|--------|
| torchcodec on Windows | Needs FFmpeg's full-shared build; bypassed by scipy pre-loading |
| faster-whisper gets samples, not a path | `transcribe()` reads the 16 kHz mono WAV with `load_wav_for_whisper()` and passes the array, so faster-whisper never decodes with PyAV. PyAV 19 removed the `av.open(metadata_errors=…)` argument faster-whisper 1.2.1 passes, which broke path input. The whole session is held as float32 (~230 MB per hour), as faster-whisper's own decoder would |
| MPS on Apple Silicon | CTranslate2 has no MPS backend. With `[macos]`, transcription uses MLX; otherwise CPU. Diarization, embeddings, and word alignment use MPS |
| Forced alignment scope | 11 languages (others keep Whisper times); `auto` skips CPU-only machines (slow on CPU; `scripts/alignment_eval.py` measures it); no confidence score, so a misplaced word can't be filtered; one timeline can't represent overlapped speech |
| Thread safety | Model globals aren't thread-safe: the web queue runs one job at a time; folder mode uses processes |
| pyannote license | HF token + one-time model license acceptance |
| A campaign delete needs empty campaigns | `transcripts.campaign_id` has no `ON DELETE` action, so a campaign with sessions can't be deleted; `delete_campaign` moves its sessions to the output root (or deletes them with `--delete-transcripts`) first, and keeps the campaign with what's left when any session can't be moved or deleted |
| Campaign roots stay local | A campaign root is any folder the host can see (an Obsidian vault, a synced folder). In Docker it must be mounted at the same path; otherwise the campaign reads as unavailable and nothing in it is touched. Only Markdown goes in the subfolder; a session's audio, `_diar.json`, clips, and `.md.bak` are in the data dir, so they aren't in the vault's backups or sync |
| No web auth | Recording and all other endpoints are unauthenticated; the server assumes localhost or a trusted network |
| Long recording sessions | Sessions run until stopped; disk grows ~1.9 MB/min per track (16 kHz mono 16-bit) |
| Combined audio format | New captures store the joined track as `combined.flac`; a legacy `combined.wav` stays readable (readers prefer `.flac`). `storage trim --apply` converts a `.flac`-less recording. Verification compares the FLAC's frame count to the WAV's, so a failed or truncated conversion keeps the WAV |
| Local recording is native-only | `soundcard` needs host audio devices, so it never works in Docker; the Local capture card hides when unavailable |
| Local capture latency | Each track buffers `JITTER_S` (0.25 s) before it is written, so a stall shorter than that inserts no silence; a longer one pads and re-primes (counted as an underrun). On Windows a stall over `WASAPI_BUFFER_S` (0.5 s) still drops device samples (counted as a discontinuity) |
| Playback denoise is steady-noise only | The default `denoise_filter` (high-pass + `afftdn`) removes fans, HVAC, and rumble, not chatter or keyboard clicks; DeepFilterNet is the documented manual option. Only the transcript player uses the copy, never transcription or speaker matching |
| Live session holds the queue | `JOB_LIVE` occupies the only worker slot for the session. A job already running when a session starts delays live transcription until it finishes (the Record page warns); the preview then starts from the last minute (`MAX_BUFFER_S`), not the start of the session. The combined track and the post-Stop transcript are unaffected |
| Live speaker names are per line | `live_speakers` gives each line on a detected input one name, so a line holding two voices is partly wrong, and a voice not yet matched to a profile shows "Other". Profiles are read at job start; a mid-session enrollment applies to the next session. The post-Stop transcript is unaffected |
| Discord live preview is per line | Each line gets the one Discord user loudest over its span, so crosstalk can put a line under the wrong name. The post-Stop transcript is unaffected |
| Uploads keep one audio track | The original upload (video, extra audio tracks) isn't kept, only the 16 kHz mono FLAC of its first audio track. To transcribe a file again with a different track, export that track and upload it |
| Cooperative cancellation | With `ml_worker` on (default), Stop terminates the worker child: the GPU is freed at once and the next job respawns and reloads models. With it off, or for the CLI/live recording, cancel is checked on tqdm writes only, so the GPU finishes its current batch |
| SDK providers cancel only between calls | The Anthropic, OpenAI, and Google clients are non-streaming SDK calls, so Stop takes effect once the in-flight call returns (bounded by the SDK's own timeout), not mid-call. The Ollama/LM Studio streaming clients poll the cancel scope and stop within ~0.25 s |
| Host + Docker Desktop container on one DB | File locks don't cross Docker Desktop's VM, so both writing `wisper.db` at once corrupts it. The runtime lease refuses the second one; use Docker for everything or the native CLI with a local `wisper server`. Container + container is safe; native Linux Docker is unaffected |
| SQLite requirement | SQLite ≥ 3.43 with FTS5 (contentless delete). Shipped Pythons and Docker have it; an old Linux system Python (e.g. Ubuntu 22.04's 3.37) is refused at startup |
| Search highlighting | Matching uses porter stemming; highlighting approximates it by prefix, so a hit can show no highlighted word |
| Ticker order after reload | Markers stored for the session return to the live ticker on reload, ordered among the replayed lines by time. A marker's time is wall clock and a line's is audio time, so a marker can land a line off |

---

## HuggingFace Models

Downloaded on first use to `~/.cache/huggingface/hub/`; later runs are offline.

| Model | Purpose | Size |
|-------|---------|------|
| `openai/whisper-*` (via faster-whisper) | Transcription | 75 MB – 1.5 GB |
| `Qwen/Qwen3-ForcedAligner-0.6B-hf` | Forced word alignment (Apache-2.0, ungated) | ~1.7 GB |
| `pyannote/speaker-diarization-community-1` | Diarization pipeline (segmentation + WeSpeaker embedding + VBx clustering bundled); its `embedding/` subfolder also produces profile embeddings | ~32 MB |

License acceptance (free, one-time): [speaker-diarization-community-1](https://huggingface.co/pyannote/speaker-diarization-community-1). The model id lives in `config.DIARIZATION_MODEL`.

- **Why community-1 over 3.1:** on multi-hour 5–8-speaker sessions 3.1 produced one catch-all cluster plus several fragments of the same person; community-1 produced one cluster per person at the same runtime.
- **`diarize()` uses `speaker_diarization`, not `exclusive_speaker_diarization`:** solo-segment selection for embeddings and excerpts needs the overlap information the exclusive view removes.
- **Gated-model errors:** `load_pipeline()` and `_load_embedding_model()` turn `GatedRepoError` into a message naming the terms URL, since community-1's terms are accepted separately from other pyannote models.
