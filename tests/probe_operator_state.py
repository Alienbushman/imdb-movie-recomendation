"""Form A state probe: the operator gate and the startup cache check, observed on disk.

Run it from the repository root (the ticket's side_effect step does exactly this):

    .venv/Scripts/python.exe tests/probe_operator_state.py

It is a script, not a pytest module: nothing in it is collected. It copies ``app/``
and ``config.yaml`` into a fresh temporary directory and imports the app from
there, so ``PROJECT_ROOT`` and every path derived from it (the stores, the scored
results, the candidate cache, the model, the datasets) point into that directory.
The copied config is set to ``access.open_to_everyone: false``: that is the gate.
The checkout's own ``data/`` is never opened. It seeds a ``data/`` tree shaped like
a deployed site, drives the app in-process with Starlette's TestClient, and hashes
every file in the copy, outside ``app/``, before and after each phase:

1. Startup. The lifespan hook deletes a candidate cache that has every required
   field but no ``imdb_candidates.meta.json``, which is what every deployment
   holds before this build, and touches nothing else. A cache written by this
   build survives the next startup.
2. Refused calls. With the token unset or shorter than 24 characters (403), set
   but not sent (401), and set but wrong (401), each of the ten gated writers
   leaves the files byte-identical and never reaches the pipeline or a download.
3. The right token. The same ten calls change exactly the seven user stores
   (the six the writers own, plus the seen-ID ledger, which an upload feeds
   with the rated titles in its file) and the record of the last run. The scored
   results visitors read and the candidate cache stay as they were.

The pipeline stops at its first step (``load_watchlist`` is stubbed) and the
dataset downloads are stubbed; both are counted. No network, datasets or model
are involved. Prints FORM_A_OK when every check holds; exits 1 otherwise.
"""

from __future__ import annotations

import collections
import hashlib
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "probe-operator-token-0123456789"
WRONG = "probe-wrong-operator-token-0123456789"
SHORT = "s" * 23
SEEDED_RATINGS = "Const,Your Rating\ntt0000009,9\n"
UPLOADED_RATINGS = b"Const,Your Rating\ntt0000006,6\n"
CANDIDATE_CACHE = "data/cache/imdb_candidates.json"
CANDIDATE_META = "data/cache/imdb_candidates.meta.json"
SCORED_DB = "data/cache/scored_candidates.db"
RUN_RECORD = "data/cache/last_run.json"
USER_STORES = sorted(
    "data/" + name
    for name in (
        "watchlist.csv",
        "feedback.json",
        "dismissed.json",
        "dismissed_metadata.json",
        "watchlist_saved.json",
        "watchlist_saved_metadata.json",
        # The seen-ID ledger: an authorised upload adds the file's rated titles
        # (app/api/routes.py upload_watchlist). A refused call must not.
        "cache/seen_ids.json",
    )
)

# The ten gated writers: (method, route template, request path, request kwargs).
# Each POST adds a record that does not exist yet and each DELETE removes a seeded
# one, so every call changes a store when it is allowed: a refused call that
# leaked through could not pass for a no-op.
WRITERS = [
    ("POST", "/api/v1/download-datasets", "/api/v1/download-datasets", {}),
    ("POST", "/api/v1/recommendations", "/api/v1/recommendations?force=true", {}),
    (
        "POST",
        "/api/v1/recommendations/start",
        "/api/v1/recommendations/start?retrain=true",
        {},
    ),
    (
        "POST",
        "/api/v1/upload-watchlist",
        "/api/v1/upload-watchlist",
        {"files": {"file": ("ratings.csv", UPLOADED_RATINGS, "text/csv")}},
    ),
    (
        "POST",
        "/api/v1/feedback/{imdb_id}",
        "/api/v1/feedback/tt0000005",
        {"json": {"kind": "down"}},
    ),
    ("DELETE", "/api/v1/feedback/{imdb_id}", "/api/v1/feedback/tt0000001", {}),
    ("POST", "/api/v1/dismiss/{imdb_id}", "/api/v1/dismiss/tt0000004", {}),
    ("DELETE", "/api/v1/dismiss/{imdb_id}", "/api/v1/dismiss/tt0000002", {}),
    ("POST", "/api/v1/watchlist/{imdb_id}", "/api/v1/watchlist/tt0000004", {}),
    ("DELETE", "/api/v1/watchlist/{imdb_id}", "/api/v1/watchlist/tt0000003", {}),
]
# 404 is the stubbed first pipeline step's FileNotFoundError; 202 is the async start.
ALLOWED_CODES = [200, 404, 202, 200, 200, 200, 200, 200, 200, 200]


def _x_token(token: str) -> dict[str, str]:
    return {"X-Operator-Token": token}


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# (label, IMDB_OPERATOR_TOKEN or None for unset, headers to try, expected status).
REFUSED = [
    ("token unset", None, [{}, _x_token(TOKEN), _bearer(TOKEN)], 403),
    ("token of 23 chars, same one sent", SHORT, [{}, _x_token(SHORT), _bearer(SHORT)], 403),
    ("token set, none sent", TOKEN, [{}], 401),
    ("token set, wrong one sent", TOKEN, [_x_token(WRONG), _bearer(WRONG)], 401),
]


def _snapshot(root: Path) -> dict[str, str]:
    """sha256 (first 12 hex digits) of every file under root, except the copied code."""
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()[:12]
        for path in sorted(root.rglob("*"))
        if path.is_file() and path.relative_to(root).parts[0] != "app"
    }


def _changed(before: dict[str, str], after: dict[str, str]) -> list[str]:
    return sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))


def main() -> int:
    if "app" in sys.modules:
        print("FAIL: app is already imported; run this file as a script")
        return 1
    tmp = Path(tempfile.mkdtemp(prefix="operator-state-probe-")).resolve()
    try:
        shutil.copytree(ROOT / "app", tmp / "app", ignore=shutil.ignore_patterns("__pycache__"))
        config_text = (ROOT / "config.yaml").read_text(encoding="utf-8")
        closed = config_text.replace("open_to_everyone: true", "open_to_everyone: false")
        (tmp / "config.yaml").write_text(closed, encoding="utf-8")
        os.environ.pop("IMDB_OPERATOR_TOKEN", None)
        os.environ["IMDB_RETRAIN_COOLDOWN_S"] = "0"
        sys.path.insert(0, str(tmp))
        os.chdir(tmp)
        return _probe(tmp)
    finally:
        os.chdir(ROOT)
        shutil.rmtree(tmp, ignore_errors=True)


def _probe(tmp: Path) -> int:
    from fastapi.routing import APIRoute
    from fastapi.testclient import TestClient

    import app.api.routes as routes
    import app.core.config as config
    import app.main as app_main
    import app.services.candidates as candidates
    import app.services.pipeline as pipeline
    from app.models.schemas import CandidateTitle
    from app.services.scored_store import save_scored

    if config.PROJECT_ROOT.resolve() != tmp:
        print("FAIL: the app was not imported from the temporary copy:", config.PROJECT_ROOT)
        return 1
    logging.getLogger().setLevel(logging.WARNING)
    failures: list[str] = []

    def check(ok: bool, what: str) -> None:
        if not ok:
            failures.append(what)
            print("FAIL:", what)

    gated = {
        (method, route.path)
        for route in app_main.app.routes
        if isinstance(route, APIRoute)
        for method in route.methods - {"GET", "HEAD"}
        if route.path != "/api/v1/recommendations/filter"
    }
    covered = {(method, template) for method, template, _, _ in WRITERS}
    check(
        gated == covered, f"the writers probed are not the gated non-GET routes: {gated ^ covered}"
    )

    # Stubs: the pipeline stops at its first step, nothing is downloaded, and
    # every entry is counted.
    calls: collections.Counter[str] = collections.Counter()

    def counted(name, fn):
        def wrapper(*args, **kwargs):
            calls[name] += 1
            return fn(*args, **kwargs)

        return wrapper

    def first_step(*args, **kwargs):
        raise FileNotFoundError("probe stub: the pipeline stops at its first step")

    def no_download(*args, **kwargs):
        return "probe stub: nothing downloaded"

    routes.run_pipeline = counted("pipeline", routes.run_pipeline)
    routes.start_pipeline_async = counted("pipeline", routes.start_pipeline_async)
    pipeline.load_watchlist = counted("pipeline work", first_step)
    routes.ensure_datasets = counted("download", no_download)
    pipeline.download_datasets = counted("download", no_download)
    app_main.download_datasets = counted("startup download", no_download)

    startup_done = threading.Event()
    real_startup_downloads = app_main._startup_downloads

    def startup_downloads():
        try:
            real_startup_downloads()
        finally:
            startup_done.set()

    app_main._startup_downloads = startup_downloads

    def boot() -> dict[str, str]:
        startup_done.clear()
        with TestClient(app_main.app):
            if not startup_done.wait(30):
                raise RuntimeError("the startup thread did not finish")
        return _snapshot(tmp)

    # A deployed site: user stores with records in them, scored results, and a
    # candidate cache built before this build (every field, no meta file).
    data = tmp / "data"
    title = "Scored title"
    save_scored(
        [
            (
                CandidateTitle(
                    imdb_id="tt0000004",
                    title=title,
                    original_title=title,
                    title_type="movie",
                    imdb_rating=7.0,
                    year=2000,
                    genres=["Drama"],
                ),
                8.0,
            )
        ]
    )
    cache_row = dict.fromkeys(["imdb_id", *sorted(candidates._REQUIRED_CACHE_FIELDS)])
    seeded = {
        "watchlist.csv": SEEDED_RATINGS,
        "feedback.json": {"tt0000001": {"kind": "up", "at": "2026-01-01T00:00:00+00:00"}},
        "dismissed.json": ["tt0000002"],
        "dismissed_metadata.json": {"tt0000002": {"title": "Dismissed title", "genres": []}},
        "watchlist_saved.json": ["tt0000003"],
        "watchlist_saved_metadata.json": {"tt0000003": {"title": "Saved title", "genres": []}},
        "cache/imdb_candidates.json": [cache_row],
    }
    for name, value in seeded.items():
        text = value if isinstance(value, str) else json.dumps(value)
        (data / name).write_text(text, encoding="utf-8")

    # 1. Startup.
    seeded_state = _snapshot(tmp)
    print("seeded:", seeded_state)
    after_first_boot = boot()
    changed = _changed(seeded_state, after_first_boot)
    print(
        "startup 1, cache with every field and no meta file: changed",
        changed,
        "| cache still there:",
        CANDIDATE_CACHE in after_first_boot,
        "| download stub calls:",
        calls["startup download"],
    )
    check(changed == [CANDIDATE_CACHE], "startup 1 must change exactly the candidate cache")
    check(CANDIDATE_CACHE not in after_first_boot, "startup 1 must delete the candidate cache")
    candidates._save_cache([cache_row])
    before_second_boot = _snapshot(tmp)
    meta_file = tmp / CANDIDATE_META
    meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.exists() else None
    after_second_boot = boot()
    changed = _changed(before_second_boot, after_second_boot)
    print("startup 2, cache written by this build, meta", meta, ": changed", changed)
    check(changed == [], "startup 2 must keep a cache written by this build")
    check(calls["startup download"] == 2, "each startup must run the (stubbed) download once")
    calls.clear()

    # 2. Refused calls.
    client = TestClient(app_main.app)

    def call_all(headers: dict[str, str]) -> list[int]:
        return [
            client.request(method, path, headers=headers, **kwargs).status_code
            for method, _, path, kwargs in WRITERS
        ]

    baseline = _snapshot(tmp)
    for label, configured, header_sets, expected in REFUSED:
        if configured is None:
            os.environ.pop("IMDB_OPERATOR_TOKEN", None)
        else:
            os.environ["IMDB_OPERATOR_TOKEN"] = configured
        codes = collections.Counter(c for headers in header_sets for c in call_all(headers))
        changed = _changed(baseline, _snapshot(tmp))
        print(
            f"refused, {label}: {sum(codes.values())} calls -> {dict(codes)}"
            f" | changed {changed} | calls {dict(calls)}"
        )
        check(codes == {expected: len(WRITERS) * len(header_sets)}, f"{label}: status codes")
        check(changed == [], f"{label}: files changed")
        check(not calls, f"{label}: the pipeline or a download was reached")

    # 3. The right token, sent in each header style in turn.
    os.environ["IMDB_OPERATOR_TOKEN"] = TOKEN
    codes = []
    for i, (method, _, path, kwargs) in enumerate(WRITERS):
        headers = (_x_token if i % 2 else _bearer)(TOKEN)
        codes.append(client.request(method, path, headers=headers, **kwargs).status_code)
        # The run started in the background has to end first: no upload is taken during a run.
        deadline = time.monotonic() + 15
        while pipeline.get_progress()["running"] and time.monotonic() < deadline:
            time.sleep(0.05)
    changed = _changed(baseline, _snapshot(tmp))
    print("right token:", codes, "| calls", dict(calls), "| changed", changed)
    check(codes == ALLOWED_CODES, "right token: status codes")
    check(
        dict(calls) == {"pipeline": 2, "pipeline work": 2, "download": 1},
        "right token: each run reaches the pipeline once and the download route downloads once",
    )
    check(
        changed == sorted([*USER_STORES, RUN_RECORD]),
        "right token: exactly the seven user stores and the record of the last run change",
    )
    check(SCORED_DB in baseline and CANDIDATE_CACHE in baseline, "baseline holds the read path")

    if failures:
        print(f"{len(failures)} check(s) failed")
        return 1
    print("FORM_A_OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
