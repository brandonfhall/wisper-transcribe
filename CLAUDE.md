# wisper-transcribe — Claude Instructions

> **Full references:** [README.md](README.md) (overview + quickstart) · [docs/](docs/) (full user docs) · [docs/dev/architecture.md](docs/dev/architecture.md) (technical deep-dive) · [docs/dev/plan.md](docs/dev/plan.md) (open work)

---

## Documentation Rules (always apply)

Keep docs in sync with code as part of every task; it's step 2 of the Definition of Done.

| Doc | Update when |
|-----|-------------|
| `docs/dev/architecture.md` | Any new module, pipeline change, design decision, or config key change. Update: module map entry, relevant design-decision section, config key list, Known Constraints table. |
| `README.md` | Only when the **one-paragraph description** or **Option A quickstart** changes, or the docs table of contents needs a new entry. README is a ~60-line landing page: what it does, Option A quick start, and links to `docs/`. Do not add detail here — put it in the right `docs/` file instead. |
| `docs/setup.md` | New install path, changed requirements, HF token flow, model size guide, or anything about first-time setup. |
| `docs/cli-reference.md` | New or changed CLI command, flag, or output format. |
| `docs/web-ui.md` | New web UI page, changed UI behaviour, or new job management feature. |
| `docs/docker.md` | Docker, Makefile targets, volume layout, or Discord bot setup changes. |
| `docs/configuration.md` | New or changed env var, data storage location, or debugging flag. |
| `docs/scenarios.md` | New common scenario, known limitation added or resolved. |
| `docs/dev/plan.md` | All active plans, research findings, and open design decisions live here. When work is completed, remove it from `plan.md` — unless the context directly informs a remaining action item, in which case keep only the relevant excerpt. |

Doc updates go **in the same commit** as the code change, not as a follow-up.

**No scar tissue.** Docs, code comments, and docstrings describe how things work now and why: the mechanism, and the test or script that reproduces it. Leave out one-off incident details (a particular session's numbers, "we saw X last night"), causes nobody verified, and real user data such as session names. Those belong in commit messages and PR descriptions, which are history and fine to be dated. Tests use synthetic data.

---

## Definition of Done

A task is not complete until all four are true — in this order:

1. **Tests pass** — the full suite is green (see Commands for the per-OS invocation)
2. **Docs updated** — every doc the Documentation Rules table above calls for
3. **Tailwind rebuilt** — `tailwind.min.css` is rebuilt and committed if it changed. Any text-file change can alter it, because Tailwind v4 scans the whole repo, including Markdown and docstrings.
4. **Committed** — all changed files in a single `git commit`

A Claude Code pre-commit hook (`.claude/hooks/pre_commit.py`) runs steps 1 and 3 on every `git commit`. It blocks the commit if tests fail or time out (parallel run, ~1–2 min) or if the rebuilt `tailwind.min.css` differs and isn't staged. The hook runs before the command, so rebuild and `git add` the CSS in one step and commit in the next. It warns when `src/` changes have no doc changes. While iterating, run only the tests you need; the hook runs the full suite at commit. A blocked commit means fix and retry — never bypass it.

When a todo list reaches 100% completed, do steps 2–4 immediately without waiting to be asked.

Commits (and pushing the feature branch) are authorized as part of completing any task per the Definition of Done — no separate permission required. Opening or merging a PR is not: ask the user first.

---

## Commands

```bash
# Install / editable mode (always use .venv)
.venv/bin/pip install -e .            # Mac/Linux
.venv\Scripts\pip install -e .        # Windows

# Run tests
.venv/bin/pytest tests/              # Mac/Linux (parallel by default: addopts -n auto)
.venv\Scripts\pytest tests/          # Windows
.venv/bin/pytest tests/test_x.py -n 0 -s   # serial, for breakpoints/print debugging

# With coverage (matches CI)
.venv/bin/pytest tests/ --cov --cov-report=term-missing

# Lint (matches CI; mistakes and dead code, not layout: don't reformat)
.venv/bin/ruff check . --fix         # Mac/Linux
.venv\Scripts\ruff check . --fix     # Windows

# Run web server
wisper server --reload                # dev mode; http://localhost:8080

# Rebuild Tailwind CSS (the pre-commit hook also does this)
.venv/bin/python -m wisper_transcribe.tailwind        # Mac/Linux
.venv\Scripts\python -m wisper_transcribe.tailwind    # Windows

# Manage vendored web assets (htmx, fonts, Tailwind)
python scripts/vendor.py --check    # audit current state
python scripts/vendor.py            # re-download + rebuild all assets
# Run when bumping HTMX version or changing font subsets, then commit static/

# Measure forced word alignment on real audio (output: alignment-eval/, gitignored)
python scripts/alignment_eval.py run <audio> --start <s> --duration 180 --out alignment-eval/<name>
python scripts/alignment_eval.py audit|sheet alignment-eval/<name>
python scripts/alignment_eval.py score alignment-eval/*/
# Re-run before changing the aligner, smoothing thresholds, or the forced_alignment default

# Measure live per-speaker labeling offline (output: live-diarization-eval/, gitignored)
python scripts/live_diarization_eval.py run <transcript-id-or-stem>   # defaults to the shipped threshold
python scripts/live_diarization_eval.py score live-diarization-eval/*/
# Re-run before changing web/live_speakers.py's thresholds or the embedding model
```

---

## Git / CI Rules

- **Never push to `main` directly.** All changes go through a PR.
- **Push frequently when running in the Claude Code app** — after each commit, push the branch so work is available to pick up from another device. Use `git push -u origin <branch>`.
- **After committing a phase, pause for user review before starting the next.**
- **Branch naming:** `feat/...` or `fix/...`
- **CI matrix:** Python 3.13 and 3.14 — the versions the project ships on (Docker `python:3.14-slim`; local-`.venv` floor 3.13). Both are blocking. We deliberately do not test versions we don't ship; `requires-python = ">=3.13"` and the `setup.sh`/`setup.ps1` floor checks must stay in sync with the lowest matrix entry.
- **CI Tailwind staleness check:** CI rebuilds `tailwind.min.css` and fails on `git diff --exit-code` if the committed CSS is stale.
- **Tailwind version is pinned** in `wisper_transcribe/tailwind.py` (`TAILWIND_VERSION`). Different releases emit different CSS, so always build through `python -m wisper_transcribe.tailwind`, never `python -m pytailwindcss` directly. To upgrade, bump the constant and commit the rebuilt CSS.

---

## Testing Rules

- No GPU, no network, no real audio in tests — mock everything ML-related.
- Mock targets: `faster_whisper.WhisperModel` (imported lazily inside `transcriber`, so patching `wisper_transcribe.transcriber.WhisperModel` needs `create=True`), `wisper_transcribe.diarizer.Pipeline`, `wisper_transcribe.speaker_manager.load_profiles`.
- Web tests use `fastapi.testclient.TestClient` with all ML calls mocked.
- Seed data the way the app stores it — `tests/_seed.py` (`seed_profile`, `seed_recording`, `seed_job`, `seed_sidecar`) — rather than writing JSON-era files; `tests/_legacy_store.py` is for importer tests only. Schema rules belong in `test_schema.py`, whole-flow checks in `test_e2e.py`.
- Every new module needs a `tests/test_<module>.py`.

---

## Security (public repo)

- **No secrets in source.** HF token lives in `platformdirs` user data dir or `HUGGINGFACE_TOKEN` env var — never in code.
- **No real audio files committed.** `example-file/` is gitignored.
- **No personal data in tests.** Synthetic/fake data only.
- If a secret is accidentally committed, treat it as compromised immediately.
- **Web route security** (path traversal, open redirect, CodeQL taint rules) lives in `.claude/rules/web-security.md` and loads when you work under `src/wisper_transcribe/web/`. Read it before adding a route.

---

## Key Conventions

| Rule | Why |
|------|-----|
| Always `pathlib.Path`, never string paths | Cross-platform (Windows backslash) |
| Always `get_data_dir()` from `config.py` for user data | Respects `WISPER_DATA_DIR` env var (Docker) |
| Link transcripts by id (`/transcripts/{{ t.id }}`); stems aren't unique across campaigns | Names repeat per campaign; an integer path parameter also removes the path-traversal surface |
| Use `os.path.basename` + `abspath/startswith` for path guards, not `Path.resolve()` | CodeQL only recognises `os.path` as a path sanitiser |
| Use `_validate_job_id()` then redirect via `job.id` (UUID) | `_validate_job_id` gates access; `job.id` (uuid4, untainted) breaks CodeQL taint chain in redirect URL |
| Redirect `Location` headers use `urllib.parse.quote(name)` | latin-1 codec rejects non-ASCII characters |
| Never put `str(exc)` in a redirect URL or error response | Information disclosure; use generic error codes |

---

## Environment Variables

Full list in `docs/configuration.md`. The ones that affect code: `WISPER_DATA_DIR` overrides the data dir (always go through `get_data_dir()`), and `get_hf_token()` accepts `HF_TOKEN` or `HUGGINGFACE_TOKEN` and propagates the value to both in `os.environ`.

---

## Non-Obvious Gotchas

- **All web assets are fully committed** — `static/htmx.min.js` (HTMX 1.9.12), `static/fonts/*.woff2` (Newsreader, Geist, JetBrains Mono, Instrument Serif), and `static/tailwind.min.css`. No download step needed. Use `python scripts/vendor.py` to refresh them when upgrading.
- **Tailwind auto-rebuilds on startup** only when `input.css` is newer than the output (mtime check in `app.py`). Tailwind v4 scans every tracked text file — docs, docstrings, and tests included — so even a prose change can add or drop a class (e.g. the word "invisible" in a docstring). Rebuild and commit `tailwind.min.css` whenever it changes.
- **Startup cleanup** — `app._cleanup_orphaned_uploads()` runs on every startup and deletes this data dir's `wisper_upload_*` folders and files plus `wisper_enroll_*` and `wisper_enrollsrc_*` temp files (names from `temp_uploads.temp_prefix()`). Each upload lives in `wisper_upload_<tag>_<job-id>/` until its job ends, and the job deletes that folder on success, failure, or cancel (pending or running), so the sweep only catches crashes; nothing is running at startup. Never point anything long-lived at these temp paths. `app._cleanup_recording_trash()` runs next to it and removes `recordings/*/.wisper-trash-*` left by an interrupted recording trim.
- **Each transcript keeps one compact audio copy** — a web job extracts the upload's first audio track to a 16 kHz mono WAV, deletes the upload, then keeps the audio as `<stem>.flac` beside the transcript (the transcript's `audio` row in `files`), deleted with the transcript. For a campaign with its own root (a vault folder) it, the `_diar.json`, excerpt clips, and `.md.bak` go to `<data>/transcript-files/<transcript id>/` instead, so a vault holds only Markdown; always get the folder from `transcript_store.companion_dir_for()` (or `audio_target()`/`backup_target()`, `Located.companion_dir`), never `md.parent`. Find a transcript's audio with `transcript_store.audio_path()`: recording transcripts have no `audio` row and resolve to `recordings/<id>/combined.flac` (or a legacy `combined.wav`), which a transcript delete must never touch. The authoritative `speaker_map` (raw label → display name) is the `transcript_speakers` table, updated on every wizard rename — never reconstruct that mapping from the rendered markdown when the table has it. Read diarization data through `transcript_sidecar.read_sidecar()`; write it with `write_sidecar()` (a job's first write), `set_speaker_names()` (renames), or `set_speaker_embeddings()` (relabel backfill). `<stem>_diar.json` holds only the segments.
- **`tqdm.monitor_interval = 0`** is set at app startup (`app.py`) to prevent `TMonitor` from spawning a daemon thread that hangs `Ctrl+C` on Python 3.14.
- **Report progress with `progress.log()`**, a plain `tqdm` bar, or `progress.status_stream()`, never `tqdm.write` or `print`. The thread's reporter sends it to the web job and is also where cancellation is checked, so an in-process job only stops when it next reports. Helper threads don't inherit the reporter. See docs/dev/architecture.md's "Progress and cancellation".
- **One job at a time.** `_model`, `_pipeline`, `_embedding_model`, and `word_alignment._fa_model`/`_fa_processor` are module-level globals — not thread-safe. `JobQueue` runs one job at a time intentionally; this covers every job type, including `JOB_LIVE`, which holds the slot for a whole live-recording session. With `ml_worker` on (default) the web queue runs the four GPU functions in one warm spawned child (`ml_worker.py`) so Stop can terminate it and free the GPU; the child holds those model caches, and delegation is thread-local (`ml_worker.delegating()`), so the CLI, live recording, and request threads never delegate.
- **Transcript output dir:** an upload goes to the output root — `WISPER_OUTPUT_DIR`, else the `output_dir` setting, else `data_dir/output/` — or, with a campaign, into that campaign's folder. Never `input_path.parent` or the working directory. Resolve it with `campaign_folders.ensure_folder(campaign_id)` for a campaign, else `config.get_output_root()`, which never creates the root. A campaign's folder can be outside the output root (`campaigns.root_path`/`subfolder`): find it with `campaign_paths.campaign_dir()`, never `output / folder`, and name its documents after `campaigns.folder`, never the directory's name. Catch `RootUnavailableError` before `FileNotFoundError`.
- **Storage modules import only downward.** `tests/test_layers.py` lists the order; add a new storage module to it, and put a function two layers need in the lower one. An import inside a function counts.
- **Look up many transcripts with `transcript_locations.locate_many()`**, never `locate()` in a loop; a test fails if a list page's query count grows with the number of sessions.
- **Routes look up their object with a shared helper** (`_require_campaign()`, `_located()`, `_present()`, `_recording_or_redirect()`, `_finished_job()`) that raises `EarlyResponse`; don't paste the validate/404 block.
- **Database access only through `db.py`.** `db.connect()` / `db.transaction()` set `foreign_keys=ON` (off by default in SQLite) and the other pragmas; a test fails on any other `sqlite3.connect`. Every load-modify-save uses `db.transaction()` (`BEGIN IMMEDIATE`), and never holds it across ML or LLM work. Stored paths go through `db.to_rel()`/`from_rel()`.
- **Rewrite a transcript or summary only with `transcript_store.save_transcript()`/`save_summary()`.** They write atomically and reindex it for search; `test_transcript_writes_reindex` lists every other `atomic_write_text()` target. Indexing is otherwise the backfill worker's job (it's disabled in tests; call `search_index.run_backfill()`).
- **Every file wisper owns is a `files` row.** Register a file right after writing it (`file_registry.add_if_owned`), move it with `file_registry.move`, and delete by reading `paths_for_delete` inside the owner's delete transaction, then `unlink_paths` after commit. `sync()` (run by reconcile) picks up files written before a crash and never deletes.
- **Delete transcripts only with `transcript_store.delete_transcript()`, and write transcript/summary/sidecar/journal files only with `atomic_files.atomic_write_text()`.** A bare `unlink()` leaves the registry row and campaign links behind; a bare `write_text()` can leave a truncated `.md`. Guard tests in `test_transcript_store.py` fail on new direct calls.
- **Migrations are frozen once merged.** Never edit a shipped migration in `db.py`; add a new version. A branch that must reshape unreleased migrations sets `db.SCHEMA_FROZEN = False`, which makes unmerged builds refuse the default data dir and refuse to start when the transcripts folder lies outside the data dir unless `WISPER_OUTPUT_DIR` is set (set `WISPER_DATA_DIR` and `WISPER_OUTPUT_DIR` both to copies); `test_schema_frozen_on_main` fails if that reaches `main`.
- **Capture code writes recordings with targeted writers** (`update_recording_status`, `bind_recording_speaker`, `append_segment`/`append_marker`/`append_rejoin`), never `save_recording()` on its long-lived `Recording`, which would revert name or notes edited mid-session. A test enforces it.
- **Speaker profile keys** come from `speaker_manager.profile_key_for(name, profiles)`: an enrolled speaker's own key, else a free one made of letters, digits, `_`, `-`. Never derive one by hand; older keys can hold quotes, dots, or slashes. They are used as both filesystem filename and URL slug.
