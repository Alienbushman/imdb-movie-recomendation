# Who may change things: everyone, or one operator

The API serves one person's recommendations on a public website.
`access.open_to_everyone` in `config.yaml` says who may start runs, upload
ratings and change the lists:

- `true`, as shipped: everyone. No token is involved.
- `false`, or no such setting: only the operator, who has a token. Everyone else
  can only read.

`config.yaml` is part of the Docker image, so a change arrives with the next
deployment. This page is for whoever deploys the API and for clients that drive
it (the imdb-web frontend follows it).

## Open to everyone

Whoever opens the site may train the model, upload ratings, hide and save titles
and give thumbs, and everybody sees the result. What that means:

- **The ratings stay one person's.** The app keeps one set of ratings, so another
  person's would replace it and the lists with it. A list, uploaded or fetched
  from an IMDb address, is taken only if at least half of the ratings kept here
  are in it, with the same score (`check_whose_ratings` in
  `app/services/ingest.py`). Otherwise nothing changes: the upload answers 422,
  and a run that fetched the list ends with the reason in `pipeline_error`. As
  long as the app has no ratings, it takes the first list it gets.
- **To hand the app to another person,** start it with an empty `data/` folder.
  Only `data/datasets/` can stay.
- **Anybody can keep the server busy.** A training run takes up to 20 minutes and
  4.7 GB of memory. There is one run at a time, and the cooldown between heavy
  runs (see below) counts for everybody together.
- **Hidden titles are hidden for everybody,** and like thumbs they count a little
  in the next training (`dismissal_weight` and `feedback_weight` in
  `config.yaml`).

The token, the list of gated routes and the answers 401 and 403 below matter only on a deployment
with an operator. The rest applies to both.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `IMDB_OPERATOR_TOKEN` | unset | The operator token. At least 24 characters after trimming whitespace. Unset, blank or shorter means operator actions are **disabled** on this deployment. |
| `IMDB_RETRAIN_COOLDOWN_S` | `900` | Minimum seconds between heavy pipeline runs (see below). `0` turns the cooldown off. A value that is not a whole number >= 0 is ignored with a warning, and 900 applies. |

Both are read from the API process's environment whenever they are needed, not
cached at startup. On a deployment, set them in the API container's environment
and restart the container. Generate a token with:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

The API never logs the token, never echoes it, and never reports it. Keep it
out of URLs (query strings end up in access logs) and out of git.

## The gate fails closed

Without a usable `IMDB_OPERATOR_TOKEN`, every gated route answers **403**
`{"detail": "operator actions are disabled on this deployment"}`, even when the
request carries a token. Deploying this build before the token is configured
therefore disables every operator action, while everything visitors read keeps
working. The startup log says which case applies (`... is not set`, `... is
shorter than 24 characters`, or `operator actions enabled`).

## Sending the token

Either header works; send one of them:

```
X-Operator-Token: <token>
Authorization: Bearer <token>
```

The `Bearer` scheme name is case-insensitive.

## Gated routes

Every non-GET route except `POST /api/v1/recommendations/filter`:

| Method | Route |
|---|---|
| POST | `/api/v1/download-datasets` |
| POST | `/api/v1/recommendations` |
| POST | `/api/v1/recommendations/start` |
| POST | `/api/v1/upload-watchlist` |
| POST, DELETE | `/api/v1/dismiss/{imdb_id}` |
| POST, DELETE | `/api/v1/watchlist/{imdb_id}` |
| POST, DELETE | `/api/v1/feedback/{imdb_id}` |

Plus `GET /api/v1/operator/check`, which only validates the token.

## Status codes

| Code | When | What a client should do |
|---|---|---|
| 204 | `GET /api/v1/operator/check` with a valid token | Store the token; show operator controls. |
| 401 | Gate enabled, token missing or wrong (`WWW-Authenticate: Bearer`) | Ask for the token again. |
| 403 | Operator actions are disabled on this deployment | Hide operator controls; no token will help. |
| 400 | An `imdb_url` that names no user of IMDb, or an upload that is no `.csv` file. No run was started. `POST /recommendations` also answers 400 after a run that was refused because the address leads to no ratings or to another person's; that run counts for the cooldown | Show the `detail`. |
| 422 | An upload that is no IMDb ratings export or, where everyone may upload, holds another person's ratings | Show the `detail`. |
| 409 | A pipeline run (sync or async) is already in progress: no second one is started, and an upload is not taken; or, on a read route, nothing has been generated yet | Poll `GET /api/v1/status` until `pipeline_running` is false; for reads, show "not generated yet". |
| 429 | A heavy run inside the cooldown; `Retry-After: <seconds>` (an integer, at least 1) | Wait `Retry-After` seconds before retrying. |

The gate runs before the route itself, so 403 and 401 come first. Among the
pipeline answers, 409 (busy) wins over 429 (cooldown).

## `GET /api/v1/operator/check`

Changes nothing. **204** with an empty body (and `Cache-Control: no-store`) when
the token is valid, **401** when it is missing or wrong, **403** when operator
actions are disabled. Use it to validate a token before storing it.

## `open_to_everyone` and `operator_enabled` in `GET /api/v1/status`

`GET /api/v1/status` is public and includes both:

- `"open_to_everyone": true|false`: whether everyone may use every route. If so, a
  client shows its controls to everybody and needs no token.
- `"operator_enabled": true|false`: whether a usable token is configured on this
  deployment. It says nothing about the token itself. If both are false, a client
  can hide its controls.

## Runs in `GET /api/v1/status`

The `pipeline_*` fields describe the run that is going on or the last one since the server started.
A restart of the server ends a run and clears them, whether the restart comes from a deployment or
because the server ran out of memory. Two fields outlive it. The server keeps them in
`data/cache/last_run.json`:

- `last_run`: when the most recent complete run ended.
- `unfinished_run`: the most recent run if it failed or was cut off, with its start, the step it had
  reached and the error. If `error` is null, the server restarted in the middle of it. The lists are
  then still those of the run before. It is null while a run is going on and after a complete one.

`pipeline_result` says what the last run since the server started did: `trained` (the model, and all
scores with it), `scored` (all titles, with the model there was), `unchanged` (nothing, because
scores existed and it was a plain run) or `refused` (nothing, because `imdb_url` leads to another
person's ratings or to none). It is null while the run is going on and if it failed.

The last two kinds of runs change neither `last_run` nor `unfinished_run`, and nor does a run that
could not get the ratings from `imdb_url`, for instance because IMDb did not answer. Why it brought
nothing is in `pipeline_error` until the next run starts. That is for whoever started it: the page
shows it to nobody else. It knows its own run by the start time, which is `started_at` in the answer
to `POST /recommendations/start` and `pipeline_started_at` here.

## Public routes

- Every `GET` route except `GET /api/v1/operator/check`.
- `POST /api/v1/recommendations/filter`, on purpose: it is how visitors read
  recommendations. It only queries the scored results of the last run, writes
  nothing and never starts the pipeline.

Public reads never start work. `POST /api/v1/recommendations/filter` and
`GET /api/v1/recommendations/{movies,series,anime}` answer **409** with a detail
starting `No scored results available.` when nothing has been generated yet.
A client must not react to that 409 by starting a run on a visitor's behalf:
runs are only ever started by somebody who asks for one.

## Pipeline runs: single flight and cooldown

- `POST /api/v1/recommendations` (synchronous) and
  `POST /api/v1/recommendations/start` (asynchronous, 202) share one run slot.
  While any run is in progress, both answer **409** at once instead of waiting.
- A **heavy** run is one with `retrain=true`, `force=true` or an `imdb_url`
  parameter (even an empty one). A heavy request within
  `IMDB_RETRAIN_COOLDOWN_S` seconds of the last *accepted* heavy run answers
  **429** with `Retry-After`. The time is recorded when a run is accepted, so a
  run that later fails still counts. It is kept in memory: a restart clears it.
- A plain run (none of those parameters) is never throttled; when results
  exist it just returns them.

## After deploying a change to the catalogue

The catalogue holds what IMDb's files say about each title, such as its cast, and
what the code makes of them, such as its original language. When that changes
(`_CATALOGUE_VERSION` in `app/services/candidates.py`), the candidate cache built
the old way is deleted at the next startup and rebuilt by the next forced or
training run. The scored results visitors see stay as they were until then, so
start one forced run (with `-H "X-Operator-Token: $IMDB_OPERATOR_TOKEN"` where a
token is needed):

```bash
curl -X POST "https://<host>/imdb/api/v1/recommendations/start?force=true"
```

Then poll `GET /imdb/api/v1/status` until `pipeline_running` is false. `unfinished_run` must be
null and `last_run` later than the start.

## After deploying the rating model

The saved model and the stored scores stay in use until a run replaces them. Until then visitors
see the old scores, possibly with animated films and series that the old code left out. So do this:

1. Keep a copy of `data/taste_model.pkl` and `data/cache/scored_candidates.db`, so that going back
   leaves no gap.
2. Copy `title_traits_extra.csv.gz` into the server's `data/` folder, if you have one. It holds
   descriptions of rated titles that are not in the public table (see `title_traits.md`) and cannot
   come with the code. The run works without it, with a little less to learn from. The same goes
   for the optional `second_opinion.csv` (see `second_opinion.md`).
3. Optional: delete `data/cache/imdb_candidates.json`, if it is still there. It holds the marks of
   the old anime list reader, which missed about 30 films. Without the file the run rebuilds the
   catalogue from IMDb's files first, which takes several minutes more.
4. Start one run that trains the new model. On the page: press *Retrain Model* (where a token is
   needed, open the page with `?operator` first and enter it). Or, with the token as a header where
   one is needed:

   ```bash
   curl -X POST "https://<host>/imdb/api/v1/recommendations/start?retrain=true"
   ```

   Then poll `GET /imdb/api/v1/status` until `pipeline_running` is false. `unfinished_run` must be
   null and `last_run` later than the start. If the run failed, visitors keep the old lists. A restart
   of the server, for example by another deployment, ends the run too. Then `unfinished_run` has no
   `error`: start it again.

Visitors read the old lists until the new ones are complete, also while a run saves its results: it
writes them to a second file next to `scored_candidates.db` (about 300 MB, the name ends in `.tmp`)
and then swaps the two. If a run is killed, its file stays until a forced or training run that
starts an hour later or more. Delete it by hand only while no run is going on.

### Going back to the version before it

Older code cannot read the new saved model. Its lists answer with an error, and every run that
does not retrain stops with `ModuleNotFoundError` (`app.services.rating_model`). So put the two
copies back first and delete `data/cache/leaf_indices.npz`. That is the index behind *Find
similar*, made with the new model, and it is rebuilt when needed. Then switch the code.

Without the copies, switch the code and start a run with `?retrain=true`. There are no lists until
it has finished.

## After deploying the lambdarank truncation fix

A taste model saved before `model.lambdarank_truncation_level` existed was
trained on only the top 30 of the user's ratings. It scores a handful of titles
at 9.7-10 and nearly everything else on one flat floor under
`min_predicted_score`, so visitors see a few movies, a few series and no anime.
Deploying the fix does not rescore anything by itself: visitors keep reading
the stored scores. Start one forced run (the same command as above). The
pipeline sees that the saved model predates the fix, logs `Saved taste model
was trained for another objective or predates the lambdarank truncation fix`,
retrains it and rescores every candidate. `retrain=true` does the same. The run is heavy, so it counts against
the cooldown.
