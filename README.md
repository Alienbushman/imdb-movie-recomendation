# IMDB Movie Recommendation Engine

![Screenshot](image.png)

Personalized movie, series, and anime recommendations based on your IMDB rating history. Uses a LightGBM taste model trained on your ratings, with candidates sourced from IMDB's public bulk datasets. Includes a Nuxt 4 + Vuetify 4 web frontend.

## Running with Docker (recommended)

### 1. Provide your IMDB ratings

You have three options (choose one):

- **IMDB URL** (easiest): pass `imdb_url` to `POST /recommendations` — the backend fetches your ratings automatically
- **CSV upload**: Export your ratings from IMDB and send the file to `POST /upload-watchlist`
- **Manual placement**: Download the CSV from [IMDB ratings export](https://www.imdb.com/list/ratings/export) and place it at `data/watchlist.csv`

The first two work for everyone who can open the app, unless you close it
(step 3). The app keeps one person's ratings: once it has some, it refuses
another person's.

### 2. Build and start

```bash
docker compose up --build
```

| Service | URL |
|---------|-----|
| API (Swagger docs) | http://localhost:8562/docs |
| Frontend | http://localhost:9137 |

### 3. Decide who may change things

As shipped, everyone who can open the app may start runs, upload ratings and
change the lists. To keep that to yourself, set `open_to_everyone: false` in
`config.yaml`. Then everything that changes state or starts work (downloads,
pipeline runs, uploads, dismiss / watchlist / feedback) needs an operator token,
and everybody else gets a read-only view. Without a token of at least 24
characters those routes answer 403. Generate one and give it to the API process:

```bash
export IMDB_OPERATOR_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
```

The bundled `docker-compose.yml` does not pass it through yet; add
`IMDB_OPERATOR_TOKEN` to the `api` service's `environment` (for example in a
`docker-compose.override.yml`). Then build again with `docker compose up --build`,
because `config.yaml` is part of the image. Send the token as `X-Operator-Token: <token>`
or `Authorization: Bearer <token>`. In the bundled frontend, open the page with
`?operator` and paste it: the frontend keeps it in the browser's localStorage
until you press Lock. What either setting means in full (status codes, the
retrain cooldown) is in [docs/operator.md](docs/operator.md).

### 4. Download IMDB datasets (first time only)

```bash
curl -X POST http://localhost:8562/api/v1/download-datasets
```

This fetches ~1 GB of IMDB bulk data into `data/datasets/` on your host (mounted as a volume, so it persists across container restarts). Includes title metadata, ratings, cast/crew, and person names.

### 5. Generate recommendations

```bash
curl -X POST http://localhost:8562/api/v1/recommendations
```

Or use the bundled frontend at http://localhost:9137: *Generate*, *Retrain Model*
and *Data Source* are at the top.

If you closed the app in step 3, add `-H "X-Operator-Token: $IMDB_OPERATOR_TOKEN"` to
both commands, and unlock the frontend with `?operator` as in step 3.

---

## Running locally (without Docker)

### Prerequisites

- Python 3.13+
- [uv](https://docs.astral.sh/uv/)
- Node.js 22+ and npm
- `curl`

### Backend

```bash
uv sync
uv run uvicorn app.main:app --port 8562 --reload
```

### Frontend

```bash
cd frontend
npm install
npm run dev
```

The frontend dev server runs on http://localhost:3000 and proxies API requests to `localhost:8562`.

Then follow steps 4 and 5 above to download datasets and generate recommendations.

---

## API reference

Interactive docs (Swagger UI) are at `/docs`. ReDoc is at `/redoc`. Routes marked
*operator* need the operator token where `open_to_everyone` is `false` in
`config.yaml` (see [docs/operator.md](docs/operator.md)).

| Method | Endpoint | Tag | Description |
|--------|----------|-----|-------------|
| GET | `/health` | Setup | Health check |
| POST | `/api/v1/download-datasets` | Setup | *operator* — Download IMDB dataset files (~1 GB, run once) |
| GET | `/api/v1/status` | Setup | Pipeline state: titles loaded, model trained, last run, a run that did not finish, `open_to_everyone`, `operator_enabled` |
| GET | `/api/v1/operator/check` | Setup | *operator* — 204 if the token is valid, 401 if not, 403 if disabled |
| POST | `/api/v1/recommendations` | Recommendations | *operator* — Run full pipeline, return all categories |
| POST | `/api/v1/recommendations?retrain=true` | Recommendations | *operator* — Force-retrain the taste model (cooldown: 429 + `Retry-After`) |
| POST | `/api/v1/recommendations/start` | Recommendations | *operator* — Start the pipeline in the background (202) |
| GET | `/api/v1/recommendations/movies` | Recommendations | Movie recommendations only (409 until generated) |
| GET | `/api/v1/recommendations/series` | Recommendations | Series recommendations only (409 until generated) |
| GET | `/api/v1/recommendations/anime` | Recommendations | Anime recommendations only (409 until generated) |
| POST | `/api/v1/recommendations/filter` | Recommendations | Re-filter cached scores (no pipeline re-run; public) |
| POST | `/api/v1/upload-watchlist` | Setup | *operator* — Upload IMDB ratings CSV manually |
| POST | `/api/v1/dismiss/{imdb_id}` | Dismiss | *operator* — Dismiss a title permanently |
| DELETE | `/api/v1/dismiss/{imdb_id}` | Dismiss | *operator* — Restore a dismissed title |
| GET | `/api/v1/dismissed` | Dismiss | List all dismissed IDs |

### Filtering

All recommendation endpoints accept optional query parameters:

| Parameter | Type | Description |
|-----------|------|-------------|
| `min_year` | int | Exclude titles before this year |
| `max_year` | int | Exclude titles after this year |
| `genres` | list[str] | Only include titles matching any of these genres |
| `exclude_genres` | list[str] | Exclude titles matching any of these genres |
| `languages` | list[str] | Only include titles in any of these languages |
| `exclude_languages` | list[str] | Exclude titles in any of these languages |
| `min_imdb_rating` | float | Minimum IMDB community rating (0-10) |
| `max_runtime` | int | Maximum runtime in minutes |
| `min_predicted_score` | float | Override the config minimum predicted score (1-10) |
| `top_n_movies` | int | Override number of movie recommendations (0-100) |
| `top_n_series` | int | Override number of series recommendations (0-100) |
| `top_n_anime` | int | Override number of anime recommendations (0-100) |
| `country_code` | str | Only include titles from this country (e.g. `US`, `JP`) |
| `min_vote_count` | int | Minimum IMDB vote count |

Example:

```bash
curl "http://localhost:8562/api/v1/recommendations/movies?min_year=2010&genres=Sci-Fi&genres=Thriller&min_imdb_rating=7.5"
```

### Enriched recommendations

Each recommendation includes:

- **actors** — top 3 billed actors
- **director** — primary director
- **similar_to** — up to 3 titles from your ratings that are similar (by genre overlap)
- **explanation** — human-readable reasons (genre match, director match, actor info, similar titles)

---

## Configuration

Edit `config.yaml` — no code changes needed:

| Section | Key | Default | Description |
|---------|-----|---------|-------------|
| `imdb_datasets` | `min_vote_count` | `100` | Filter out titles with fewer votes |
| `imdb_datasets` | `min_year` | `1970` | Exclude titles released before this year |
| `imdb_datasets` | `min_rating` | `5.0` | IMDB community rating floor |
| `recommendations` | `top_n_movies` | `20` | How many movie recommendations to return |
| `recommendations` | `top_n_series` | `10` | How many series recommendations to return |
| `recommendations` | `top_n_anime` | `10` | How many anime recommendations to return |
| `recommendations` | `min_predicted_score` | `6.5` | Lowest expected rating (on your own 1-10 scale) that is shown |
| `ranking` | `plausible_titles` | `500` | How adventurous the lists are: 500 familiar, 2500 further off, 20000 obscure |
| `ranking` | `second_opinion_weight` | `0.67` | Share of a language model's rating, for titles in `data/second_opinion.csv` ([how to make it](docs/second_opinion.md)) |
| `model` | `objective` | `rating` | What the model predicts: your rating. `lambdarank` and `regression` are the older objectives, for comparison |

After changing `config.yaml`, restart the server and call `POST /recommendations?retrain=true`.
In Docker the file is part of the image: build it again with `docker compose up --build`.

---

## Architecture

```
app/                            # Python backend (FastAPI)
  api/routes.py                 # All API endpoints
  core/config.py                # Pydantic settings + YAML config loader
  models/schemas.py             # Typed request/response models
  services/
    pipeline.py                 # Orchestrator (4-step pipeline)
    run_record.py               # Note on disk how the last run went
    ingest.py                   # Parse IMDB CSV export
    features.py                 # Feature engineering (genres, derived)
    candidates.py               # Load + cache candidates from IMDB bulk datasets
    original_languages.py       # The language a title was made in
    model.py                    # Train/load/predict with LightGBM
    rating_model.py             # The default model: adjusted IMDb rating + LightGBM trees
    title_traits.py             # What a title is like: traits and topics
    plausibility.py             # Order by expected rating x chance of a pick
    second_opinion.py           # Mix in a language model's ratings from a local file
    recommend.py                # Score, filter, rank, and explain recommendations
    double_entries.py           # Works that IMDb lists twice, shown once
    scored_store.py             # SQLite persistence for scored candidates
    dismissed.py                # Persistent dismiss list (JSON file)
    scrape.py                   # Fetches IMDB ratings CSV from user URL
    tmdb.py                     # TMDB API integration (keywords; opt-in)
    omdb.py                     # OMDb API integration (critic scores; opt-in)
frontend/                       # Nuxt 4 + Vuetify 4 web UI
  app/pages/index.vue           # Recommendations (tabs, filters, cards)
  app/pages/dismissed.vue       # Manage dismissed titles
  app/components/               # RecommendationCard, FilterDrawer
  app/composables/              # useApi (API client)
data/                           # Runtime data (Docker-mounted, gitignored)
  watchlist.csv                 # Your IMDB export
  datasets/                     # IMDB bulk TSV files
  cache/                        # Processed candidates JSON + scored SQLite DB
  taste_model.pkl               # Trained model
  dismissed.json                # Dismissed title IDs
config.yaml                     # All configuration
docker-compose.yml              # api (8562) + frontend (9137)
```
