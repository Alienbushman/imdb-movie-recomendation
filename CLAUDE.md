# IMDB Movie Recommendation Engine

## Architecture Overview

A personalized movie/series recommendation system that learns your taste from your IMDB ratings export and scores unseen titles using a LightGBM ML model.

**Stack**: FastAPI + LightGBM (backend), Nuxt 4 + Vuetify 4 (frontend), Docker Compose

## Project Structure

```
├── app/                    # Python backend (FastAPI)
│   ├── main.py             # FastAPI entry point, lifespan startup, CORS middleware
│   ├── api/routes.py       # All API endpoints
│   ├── core/config.py      # Settings from config.yaml
│   ├── models/schemas.py   # Pydantic request/response models
│   ├── second_opinion.py   # Command: write the question for a language model, read its answer
│   ├── services/           # Business logic
│       ├── pipeline.py     # Orchestrates the 4-step pipeline
│       ├── run_record.py   # Notes on disk how the last run went, for GET /status after a restart
│       ├── ingest.py       # Parses IMDB watchlist CSV
│       ├── model.py        # Training, held-out check, prediction, explanations
│       ├── rating_model.py # The default model: adjusted IMDb rating + LightGBM trees
│       ├── title_traits.py # What a title is like: 31 traits, 130 topics (docs/title_traits.md)
│       ├── plausibility.py # rank_score: expected rating x chance of a pick
│       ├── second_opinion.py # Mixes in a language model's ratings from a local file, if any
│       ├── features.py     # Feature engineering (genres, derived)
│       ├── candidates.py   # IMDB dataset loading & caching
│       ├── original_languages.py # The language a title was made in (docs/original_languages.md)
│       ├── recommend.py    # Scoring, filtering, ranking, explanations
│       ├── double_entries.py # Works that IMDb lists twice, so that a list shows each once
│       ├── scored_store.py # SQLite persistence for scored candidates
│       ├── dismissed.py    # Persistent dismiss list (JSON file)
│       ├── similar.py      # "Find similar titles": the model's trees, then genres and people
│       ├── scrape.py       # Fetches IMDB ratings CSV from user URL
│       ├── tmdb.py         # TMDB API integration (keywords; opt-in via TMDB_API_KEY)
│       └── omdb.py         # OMDb API integration (critic scores; opt-in via OMDB_API_KEY)
│   └── data/               # Shipped tables: title descriptions, original languages
├── eval/                   # Offline evaluation: `uv run python -m eval.run_eval` (see its README)
├── frontend/               # Nuxt 4 + Vuetify 4 web UI
├── data/                   # Runtime data (not in image, Docker-mounted)
│   ├── watchlist.csv       # User's IMDB ratings (populated via URL fetch, CSV upload, or manual placement)
│   ├── datasets/           # IMDB bulk TSV files (~1GB total, auto-downloaded)
│   │   ├── title.basics.tsv.gz      # Title metadata: type, year, runtime, genres
│   │   ├── title.ratings.tsv.gz     # IMDB vote count and average rating
│   │   ├── title.principals.tsv.gz  # Cast/crew associations per title
│   │   ├── name.basics.tsv.gz       # Person names for principal lookup
│   │   ├── title.akas.tsv.gz        # Alternate titles/regions (release languages)
│   │   └── title.crew.tsv.gz        # Director and writer IDs per title
│   ├── cache/              # Processed candidates JSON + scored SQLite DB
│   ├── taste_model.pkl     # Trained model
│   └── dismissed.json      # Dismissed title IDs
├── config.yaml             # All configuration (filters, model params, categories)
└── docker-compose.yml      # api (port 8562) + frontend (port 9137)
```

## Recommendation Pipeline

The pipeline runs 4 steps in sequence:

1. **Ingest** → Acquire ratings via one of three paths:
   - IMDB URL fetch: backend scrapes `https://www.imdb.com/user/{id}/ratings/export`
   - CSV upload: user uploads manually exported file via `POST /upload-watchlist`
   - Local file: reads `data/watchlist.csv` directly (legacy / Docker workflow)
   Then parse into `RatedTitle` objects.
2. **Candidates** → Load IMDB datasets (basics, ratings, principals, names), merge, filter, cache to JSON
3. **Model** → Train or load the taste model (`rating_model.py`): the IMDb rating with small, firmly restrained corrections for votes, age, length, type and genre, plus LightGBM trees for what that misses. The trees read IMDb metadata and 161 description columns (31 traits, 130 topics, `title_traits.py`), never a column computed from the user's own ratings. The output is an expected rating on the 1-10 scale. A held-out check next to the plain IMDb rating is logged and stored, then the model is fitted on every rating
4. **Score & Rank** → Predict a rating for all candidates, order them by `rank_score` (expected rating weighed by how likely the user is to pick the title, `plausibility.py`), write to `scored_candidates.db`, build top-N response with explanations

## API Endpoints (prefix: `/api/v1`)

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/download-datasets` | Download IMDB bulk files |
| POST | `/recommendations` | Run full pipeline; optional `imdb_url` query param to fetch ratings from IMDB |
| POST | `/upload-watchlist` | Accept manually exported IMDB ratings CSV |
| GET | `/recommendations/movies` | Movie recommendations (with filters) |
| GET | `/recommendations/series` | Series recommendations (with filters) |
| GET | `/recommendations/anime` | Anime recommendations (with filters) |
| GET | `/status` | Pipeline state |
| GET | `/health` | Liveness check (used by Docker healthcheck) |
| GET | `/search` | Search titles by name |
| GET | `/similar/{imdb_id}` | Find titles similar to a given title |
| GET | `/people/search` | Search directors and actors by name |
| GET | `/people/{name_id}` | Get all titles for a person |
| POST | `/recommendations/filter` | Re-filter cached results without re-running pipeline |
| POST | `/dismiss/{imdb_id}` | Dismiss a title permanently |
| DELETE | `/dismiss/{imdb_id}` | Restore a dismissed title |
| GET | `/dismissed` | List all dismissed IDs |

## Startup Sequence

`app/main.py` is the FastAPI entry point. On startup (via the `lifespan` context manager):

1. **Cache invalidation** — `invalidate_stale_cache()` runs synchronously. It reads the
   first 16 KB of `data/cache/imdb_candidates.json` and deletes the file if any required
   field (e.g. `is_anime`, `languages`) is absent from the first record, or if
   `imdb_candidates.meta.json` next to it records another `_CATALOGUE_VERSION`. This prevents
   silent stale-cache bugs after schema changes without loading hundreds of MB.

2. **Background dataset download** — a daemon thread starts `download_datasets()`, which
   fetches any missing IMDB TSV files from `datasets.imdbws.com`. The server is fully
   responsive during this download; the thread's state is exposed via the
   `datasets_downloading` flag on `GET /status`.

The server is ready to handle requests immediately after step 1, even while datasets are
still downloading.

## Key Design Decisions

- **The IMDb rating is the baseline to beat** — with about 2,000 noisy ratings it is a strong one. Measured without leaks, the lambdarank model that ran until December 2026 ordered held-out ratings worse than the IMDb rating alone. On the newest 215 ratings, the final check, its successor did not beat it either (0.51 against 0.55, `eval/README.md`). Any change to the model goes through `eval.run_eval`, which always shows both.
- **No column computed from the user's own ratings reaches the model** — each rated title is part of its own director's average, so such columns give the answer away in training and mislead afterwards (one top rating was enough to fill the list with the same director). They remain on `FeatureVector` for explanations and the legacy objectives.
- **Expected rating and order are two things** — `predicted_score` is what the user would probably give a title. `rank_score` is what the lists are sorted by: it pulls the expected rating towards the user's average for titles they are unlikely ever to pick. Sorting 140,000 titles by expected rating alone puts flukes on top. `ranking.plausible_titles` (500) sets how adventurous the lists are.
- **A language model's ratings come from a file, never from a call** — the app reads the optional `data/second_opinion.csv` and mixes it into the expected rating (`docs/second_opinion.md`). It is made from the whole rating history, so `eval.run_eval` must never read it.
- **Anime and animation are different things** — the anime tab holds the titles on the anime list, and Japanese animation that the list misses (about one in eight). Other animation (Coco, Arcane) belongs with films and series, and until December 2026 appeared nowhere.

- **Find similar never sorts two scales together** — the model's trees and the comparison of genres and people give different numbers. So the 200 titles that the trees put closest to the seed come first, and all others follow by genres and people, scaled to stay below them (`similar.py`). The trees must not judge the others: they tell titles apart by descriptions, which nineteen in twenty lack, and their index (`data/cache/leaf_indices.npz`) leaves out titles that are new since it was built. Under a narrow filter such titles are most of the list, and an animated family film then got dramas. The 200 are chosen before any filter, so a filter only takes titles away and never changes how similar one is.
- **SQLite scored store** — `data/cache/scored_candidates.db` persists LightGBM scores after every `POST /recommendations`. GET endpoints query SQLite instead of holding all candidates in memory — keeps post-pipeline RAM under ~500 MB. `force=true` rescores everything. A run writes a new file and swaps it in when it is complete (`replacing_database`): rewriting the live one locks it, and every list answers 409 meanwhile.
- **`/profile` shows what the last run stored** (`load_rated_titles`, `load_crew`) — reading the cast from `title.principals` and `name.basics` takes minutes, and a proxy gives up on a request after one. So new ratings appear there with the next run.
- **Candidate JSON cache** — `data/cache/imdb_candidates.json` avoids reprocessing ~1GB of IMDB TSV files on every run. Delete it to force a rebuild (needed when `CandidateTitle` schema changes).
- **Lightweight `_state`** — after a pipeline run, `_state` holds only the model, feature names, taste profile, and rated titles (~10 MB total). Large collections (`candidates`, `scored`) are not retained.
- **Runtime filters** — scalar filters applied in SQL; genre filters applied in Python on the small result set.
- **Works that IMDb lists twice** — Dragon Ball has an entry from 1986 and a second one from 1995 for the American version, and IMDb's files do not link the two. `double_entries.py` names the entries that belong together, as found among the titles with 100 votes or more in April 2026. Each of the three recommendation lists and *Find similar* show a work once, under the entry that ranks first among those that pass the filters, so a filter that fits only one entry still finds the work. A work with entries in two of the lists can stand in both. The lists leave out a work that was rated or dismissed under any of its entries; *Find similar* leaves out a dismissed one and marks a rated one as seen. A person's page filters by genre, language and role in the browser. So it gets all entries except those of works that were dismissed or that only the seen list (`seen_ids.json`) knows as rated, and `onePerWork` picks one after the filters. Every rated entry stays, and the other entries of a rated work count as seen, with that rating. Title search, the watchlist and the list of dismissed titles go by entry on purpose. The rule works when a list is read, so a new pair needs no run. Add a pair only for the same episodes or the same film (also dubbed, shortened for television or under another title), never for a remake, a sequel, a part, a cut of its own, a film shot again in another language or a new show made of old footage. Never add one because the owner has rated it: this repository is public, and the table would show what they rated.
- **Dismissed IDs** — excluded at query time in `scored_store.query_candidates()` so dismissals take effect immediately without a re-run.
- **Everyone may train, nobody can put other ratings in place** — the owner wants no operator token (decided on 2026-12-27), so `access.open_to_everyone` in `config.yaml` is true and every route works without one. The app still keeps one person's ratings, so `check_whose_ratings` (`ingest.py`) refuses a list unless at least half of the kept ratings are in it with the same score. The refusal must not say how many matched: that would give away single ratings. With `false` the token gate is back (`docs/operator.md`). Tests of the gate set it to `False` themselves.
- **Watchlist acquisition** — Three supported paths: IMDB URL (server-side HTTP fetch to the user's public export endpoint), CSV upload (multipart POST), or pre-placed local file. The URL fetch saves the result to `data/watchlist.csv` so subsequent runs without a URL still work.

## Development

```bash
# Backend
uv sync
uv run uvicorn app.main:app --reload --port 8080

# Frontend
cd frontend && npm install && npm run dev

# Docker (both services)
docker compose up --build
```

## Optional Environment Variables

| Variable | Service | Effect |
|----------|---------|--------|
| `TMDB_API_KEY` | `tmdb.py` | Enables TMDB keyword features (`keyword_affinity_score`, `has_known_keywords`, `keyword_overlap_count`). Fetches and caches to `data/cache/tmdb_metadata.json`. Skipped with an info log when absent. |
| `OMDB_API_KEY` | `omdb.py` | Enables critic score features (`rt_score`, `metacritic_score`, `imdb_rt_gap`, `imdb_metacritic_gap`). Fetches and caches to `data/cache/omdb_scores.json`. Skipped with an info log when absent. |

Both APIs are free-tier. Without keys the model trains and predicts normally — those feature columns are `NaN` and the model handles them as missing.

## Ticket System

### Quick Status

Read `tickets/index.yaml` for the full machine-readable index with all subtask statuses and dependency graphs.

| Ticket | Title | Status |
|--------|-------|--------|
| 001 | Improve prediction model features | **Done** |
| 002 | Replace CSV with IMDB URL | **Done** |
| 003 | Improve frontend UX | **Done** |
| 004 | Animation → Anime rename | **Done** |
| 005 | Persist scored candidates (SQLite) | **Done** |
| 006 | Fast initial page load (skip rescore) | **Done** |
| 007 | Improve language data | **Done** |
| 008 | Client-side sorting + UX polish | **Done** |
| 009 | Find similar movies | **Done** |
| 010 | Frontend component modularization | **Done** |
| 011 | Browse by director or actor | **Done** |
| 012 | Improve startup process | **Done** |
| 013 | Clean clone smoke test + Docker fix | **Done** |
| 014 | Documentation audit | **Done** |
| 015 | Code quality and correctness fixes | **Done** |
| 016 | Search and browse index gaps | **Open** |
| 017 | Card popup navigation (find similar + click person) | **Done** |
| 019 | Seen filter no effect on Similar page | **Open** |
| 021 | FTS5 full-text search for people and title search | **Open** |

### Ticket File Format

All ticket and subtask files use **YAML frontmatter** for machine-parseable metadata:

**Parent tickets** (`tickets/NNN-*.md`):
```yaml
---
id: "NNN"
title: "..."
status: open | in_progress | done
priority: high | medium | low
component: backend | frontend | full_stack | docs
files_affected: [...]
---
```

**Subtask files** (`tickets/NNN-slug/ST-NNN-*.md`):
```yaml
---
id: ST-NNN
ticket: "NNN"
title: "..."
priority: High | Medium | Low
risk: zero | low | medium | high
status: Open | In Progress | Blocked | Done | Won't Do
dependencies: []       # e.g. ["ST-001", "ST-002"]
subsystems: []         # e.g. [backend, frontend]
---
```

### Agent Workflow for Tickets

1. **Orient** — Read `tickets/PROTOCOL.md` (once per session), then `tickets/index.yaml`
2. **Claim** — In `index.yaml`, set the subtask (and parent ticket if `open`) to `in_progress`
3. **Plan** — Read the parent ticket `.md` for context, the ticket's `AGENT.md` for execution order, then the target `ST-NNN-*.md`
4. **Check deps** — Verify all dependencies are `done` in `index.yaml`
5. **Pre-conditions** — Run any `## Pre-conditions` checks in the subtask file
6. **Execute** — Implement per the `## Fix` steps and acceptance criteria
7. **Post-conditions** — Run any `## Post-conditions` checks
8. **Test** — Run the `## Tests` section commands
9. **Update status** — Update status in three places (do NOT commit yet):
    - Subtask file frontmatter: `status: Done`
    - `tickets/NNN-slug/PROGRESS.md`: Status column → `Done`
    - `tickets/index.yaml`: subtask status → `done`; ticket status → `done` if all subtasks done
10. **Record decisions** — Log non-obvious choices in `tickets/NNN-slug/decisions.md`
11. **Commit (ticket end only)** — After all subtasks are done, stage all changed files across all subtasks (plus `index.yaml` and `PROGRESS.md`) and create a single commit. Do NOT ask for confirmation before committing.

## Linting

```bash
uv run ruff check app/          # Python lint
uv run ruff format app/         # Python format
cd frontend && npx nuxt typecheck  # Frontend types
```

The 5 remaining `N806` warnings in `model.py` are intentional (ML convention for uppercase `X` matrix variable).

## Definition of Done

A subtask is complete when **all** of the following are true:

1. All acceptance criteria checkboxes in the subtask file are satisfied
2. Lint passes: `uv run ruff check app/` (backend files) or `cd frontend && npx nuxt typecheck` (frontend files)
3. Smoke tests pass: `uv run pytest tests/ -q`
4. Status updated to `Done` in the ticket's `PROGRESS.md`
5. Any non-obvious implementation choices recorded in the ticket's `decisions.md`

## Gotchas

- **Candidate cache invalidation** — Raise `_CATALOGUE_VERSION` in `app/services/candidates.py` with any change to what the catalogue holds: fields on `CandidateTitle`, language rules, cast. Every server then drops its cache at the next startup, and the next forced or training run rebuilds it. Without that, a stale cache silently keeps the old titles.
- **Cast from `title.principals`** — it has a row per character, not per person: `_build_person_dicts` counts an actor once per title, by `nconst`, because two people can share a name. Composers and cinematographers have one row each.
- **Scored store invalidation** — After any change that affects scoring, start a run with `retrain=true`, or with `force=true` if the model stays the same. Do not delete `data/cache/scored_candidates.db` where people visit: without it there are no lists, and no cast on `/profile`, until a run has finished.
- **Title descriptions and privacy** — `app/data/title_traits.csv.gz` covers every title above a public popularity bar. A description of a rated title below that bar belongs in `data/title_traits_extra.csv.gz`, which is git-ignored: this repository is public and the file would show what was rated.
- **Original languages and privacy** — `app/data/original_languages.csv.gz` holds every film and series that had 100 votes in April 2026 (`docs/original_languages.md`). Never add a title because it was rated: this repository is public. Unrated titles outside the table are guessed at every rebuild of the catalogue, and keep that language when they are rated. `RatedTitle.language` stays empty on purpose: the model was trained without it.
- **LightGBM threads** — keep `n_jobs=1` in `_fit_estimator`. With about 2,000 rows more threads only wait for each other: 50 trees took 0.1 s on one thread and 19 s on 16 on a busy machine.
- **Feature array ordering** — `feature_vector_to_array()` must produce columns in the exact same order for both training and inference. Any new field added to `FeatureVector` must appear in both `features_to_dataframe()` and `feature_vector_to_array()`, and the model must be retrained before predictions are valid.
- **N806 lint warnings in model.py** — The 5 `N806` warnings (uppercase `X` variable) are intentional ML convention. Do not rename them or add `# noqa` elsewhere to suppress new warnings.
- **httpx is used synchronously** — The pipeline runs synchronously. Use `httpx.Client` (not `AsyncClient`) for any new HTTP calls in services.
- **Playwright for IMDB scraping** — `scrape.py` uses Playwright with headed Chrome to bypass IMDB's AWS WAF bot detection. The browser must run with `headless=False` and `--disable-blink-features=AutomationControlled`. Headless mode is detected and blocked. IMDB rate-limits after many rapid requests — the scraper adds delays between pages.
- **`data/` is volume-mounted, not in the image** — Any path referencing `data/` must work whether running locally or in Docker. Use `PROJECT_ROOT / settings.data.*` rather than hardcoded paths.
- **lambdarank truncation** — All rated titles are one query group, so LightGBM's default `lambdarank_truncation_level` (30) only learns the top 30 ratings. Scores then collapse into a few titles at 9.7-10 and a flat floor below `min_predicted_score`, which broke production on 2026-12-17. `model.lambdarank_truncation_level: null` (the whole group) is the default. A pickle without the `lambdarank_truncation_level` key is treated as stale and retrained on the next heavy run (see docs/operator.md).
- **The seen-ID ledger** (`data/cache/seen_ids.json`, `ingest.merge_seen_ledger`) holds every IMDB ID ever imported as rated and only grows. It exists because IMDB's ratings page lists only the newest 2250 ratings while reporting the real total, so every scrape is missing the oldest; before it, those titles were recommended back as unseen (production, 2026-12-17). It is **exclusion only**, by the owner's decision (the September version in bbdec99 also changed features and was reverted in a3ac1d4): runs, the fast read path and the Similar page's seen filter use it, training does not. A new ledger is seeded from the stored `rated_titles`, so it can only recover titles some import has seen: to bring back ratings older than the window, upload IMDB's full CSV export once via `POST /upload-watchlist`, which adds every title in it that carries a rating to the ledger immediately (no run needed for exclusion; rows with a blank rating, as in a watchlist or list export, are ignored). A ledger that is not a JSON list is copied aside as `seen_ids.json.damaged-<time>` and rebuilt from the IDs salvaged from its text, never thrown away; UTF-8, UTF-8 with a BOM and UTF-16 (PowerShell 5.1's default) are all read, and a file with no readable IDs at all is left untouched. Un-rating a title on IMDB does not remove it: delete its ID from the file by hand, then delete `data/cache/imdb_candidates.json` and its `.meta.json` and run a heavy run, because the candidate cache was built without it. Tests must point `settings.data.cache_dir` at `tmp_path`, or a run writes test IDs into the real ledger for good.
- **Model retraining required after feature changes** — After expanding `FeatureVector`, start a run with `retrain=true` to get valid predictions. Do not delete `data/taste_model.pkl` where people visit: the run does not read it, and without it the lists fail after a restart until a run has finished.
