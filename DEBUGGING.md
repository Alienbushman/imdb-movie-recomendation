# Debugging Guide

## Filter issues

### Quickest check: browser console

In dev mode (`npm run dev`), every API call logs its inputs:

```
[api] POST /recommendations/filter { min_year: 2020 }
[api] POST /recommendations/start { retrain: false }
```

If a filter you set is missing from that line, the problem is in `buildFilters()` — the condition for
that field evaluated to falsy. See the rules below.

If the line is correct but results don't change, the problem is in the backend.

---

### `buildFilters()` rules — when each filter is sent

| Field | Sent when |
|---|---|
| `min_year` | truthy (`> 0`, not `undefined`/`null`/`NaN`) |
| `max_year` | truthy |
| `genres` | array is non-empty |
| `exclude_genres` | array is non-empty |
| `languages` | array is non-empty |
| `exclude_languages` | array is non-empty |
| `min_imdb_rating` | `> 0` (default is `0`) |
| `max_runtime` | `< 300` (default is `300`) |
| `min_predicted_score` | `!== 6.5` (default is `6.5`) |

**Common gotcha:** If you set a slider to its default value after changing it, the filter is dropped
and the backend uses its own config default (`min_predicted_score: 6.5` in `config.yaml`). This is
intentional — but means "reset to 6.5" and "never touched" are indistinguishable.

---

### Where the lists on the page come from

`applyFilters()` calls `POST /recommendations/filter`, which reads the scores of the last run. It
never starts a run. If there are no scores yet, it answers `409`, and visitors who may not start a run
read that the recommendations are being prepared. Only the buttons at the top start one and, while
there are no scores, *Get Started* and an upload.

**How to spot it:** The operation badge says what the page has just done:

| Badge | Meaning |
|-------|---------|
| `⚡ from cache` | The scores of the last run were read. *Generate* does no more than that when there are scores: nothing is calculated and the model stays as it is. With an IMDb address under *Data Source* it does more: it fetches the ratings and scores every title |
| `🔄 lists recalculated` | A run scored every title with the model there was |
| `🔄 model retrained` | A run trained the model on your ratings and scored every title with it |

A run that failed or was cut off by a restart of the server gets no badge. There is a message
instead, also on later visits until a run completes. It comes from `unfinished_run` in
`GET /status`, which the server keeps in `data/cache/last_run.json`. Everyone who may start runs sees
it (`docs/operator.md`), all others just see the lists of the run before. Why the ratings could not
be fetched from an IMDb address is told only to whoever started that run. They also read it if they
come back later, unless somebody else has started a run or the server has restarted in the meantime.

**Backend log to look for:** the first line is a changed filter, the second *Generate* without
anything to do, the third a run.
```
INFO app.api.routes — POST /recommendations/filter — filters={'min_year': 2020}
INFO app.services.pipeline — Scored DB already populated and no new data — returning cached results
# vs
INFO app.services.pipeline — Pipeline started (retrain=False, filters=True)
```

---

### Reproducing a filter bug

Provide these details in your ticket:

1. **Filter values set** — e.g. "min year = 2020, genres = Action"
2. **Expected** — e.g. "results should all be from 2020 or later"
3. **Actual** — e.g. "results unchanged, includes titles from 2005"
4. **Operation badge** — `⚡ from cache`, `🔄 lists recalculated` or `🔄 model retrained`
5. **Console output** — paste the `[api] POST /recommendations/filter` line

---

## Backend pipeline issues

### Check server logs

```bash
# Docker
docker compose logs api --tail=50

# Local
uv run uvicorn app.main:app --reload --port 8562
```

Key log lines to look for:

```
Step 4/4: Scoring and ranking N candidates           ← scoring happened
Filter min_year>=2020: 11234 → 4210 candidates       ← filter was applied
Min predicted score threshold: 6.50                  ← what threshold was used
Recommendations built in 0.12s — 20 movies, 10 series, 10 animation
```

These lines come from a run. A filter changed on the page does not start one and writes only
`POST /recommendations/filter — filters={...}`: what is missing between the braces did not arrive.

### Cache invalidation

The server deletes the candidate cache at `data/cache/imdb_candidates.json` at startup when another
version of the code built it (`_CATALOGUE_VERSION` in `app/services/candidates.py`). The next forced
or training run rebuilds it. The scored results in `data/cache/scored_candidates.db` stay as they are
until that run has finished.

```bash
# Rebuild the candidates for any other reason: delete them, then start a forced run
rm data/cache/imdb_candidates.json
```

---

## Running frontend tests

```bash
cd frontend
npm test           # single run
npm run test:watch # watch mode
```

Tests cover `buildFilters()` and `activeFilterSummary` — run these first when suspecting a filter
logic regression.
