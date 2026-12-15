"""The operator gate, single-flight runs and the heavy-run cooldown.

Every non-GET route except POST /recommendations/filter needs the operator
token (IMDB_OPERATOR_TOKEN, at least 24 characters), sent as X-Operator-Token or
as Authorization: Bearer. Without a usable token configured the gate fails
closed with 403. Public GETs never start pipeline work, a run in progress turns
the next one away with 409, and a heavy run inside the cooldown gets 429 with
Retry-After.

All offline: no datasets, no network, and every file written lands in tmp_path.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

import app.services.dismissed as dismissed_mod
import app.services.feedback as feedback_mod
import app.services.pipeline as pl
import app.services.watchlist as watchlist_mod
from app.api import routes
from app.core.auth import OPERATOR_DISABLED_DETAIL, require_operator
from app.core.config import get_settings
from app.main import app

TOKEN = "gate-test-operator-token-0123456789"
WRONG = "gate-test-wrong-token-0123456789"
X_TOKEN = {"X-Operator-Token": TOKEN}
BEARER = {"Authorization": f"Bearer {TOKEN}"}

RATINGS_CSV = b"Const,Your Rating\ntt0000001,8\n"
SYNC_RUN = "/api/v1/recommendations"
ASYNC_RUN = "/api/v1/recommendations/start"
PUBLIC_NON_GET = {("POST", "/api/v1/recommendations/filter")}
EXPECTED_GATED = {
    ("POST", "/api/v1/download-datasets"),
    ("POST", "/api/v1/recommendations"),
    ("POST", "/api/v1/recommendations/start"),
    ("POST", "/api/v1/upload-watchlist"),
    *(
        (m, f"/api/v1/{r}/{{imdb_id}}")
        for m in ("POST", "DELETE")
        for r in ("dismiss", "watchlist", "feedback")
    ),
}


def _non_get_routes() -> list[tuple[str, str]]:
    return sorted(
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in route.methods - {"GET", "HEAD"}
    )


def _uses_require_operator(route: APIRoute) -> bool:
    stack = list(route.dependant.dependencies)
    while stack:
        dep = stack.pop()
        if dep.call is require_operator:
            return True
        stack.extend(dep.dependencies)
    return False


GATED_ROUTES = [r for r in _non_get_routes() if r not in PUBLIC_NON_GET]


def _call(client: TestClient, method: str, path: str, headers: dict | None = None):
    """Send a well-formed request to a mutating route, so only the gate can refuse it."""
    kwargs: dict = {}
    if path.endswith("/upload-watchlist"):
        kwargs["files"] = {"file": ("ratings.csv", RATINGS_CSV, "text/csv")}
    elif "{imdb_id}" in path and method == "POST":
        kwargs["json"] = {"kind": "up"}
    url = path.replace("{imdb_id}", "tt0000001")
    return client.request(method, url, headers=headers or {}, **kwargs)


def _wait_idle(timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while pl.get_progress()["running"]:
        assert time.monotonic() < deadline, "the pipeline run never finished"
        time.sleep(0.02)


def _no_datasets(*args, **kwargs):
    raise FileNotFoundError("test stub: no datasets")


def _no_network(*args, **kwargs):
    raise AssertionError("a test reached the IMDb fetch")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Keep the stores, the scored DB and the run state inside tmp_path, offline."""
    monkeypatch.delenv("IMDB_OPERATOR_TOKEN", raising=False)
    monkeypatch.delenv("IMDB_RETRAIN_COOLDOWN_S", raising=False)
    settings = get_settings()
    monkeypatch.setattr(settings.data, "cache_dir", str(tmp_path / "cache"))
    monkeypatch.setattr(settings.data, "watchlist_path", str(tmp_path / "watchlist.csv"))
    monkeypatch.setattr(dismissed_mod, "DISMISSED_PATH", tmp_path / "dismissed.json")
    monkeypatch.setattr(
        dismissed_mod, "DISMISSED_METADATA_PATH", tmp_path / "dismissed_metadata.json"
    )
    monkeypatch.setattr(watchlist_mod, "WATCHLIST_PATH", tmp_path / "watchlist_saved.json")
    monkeypatch.setattr(
        watchlist_mod, "WATCHLIST_METADATA_PATH", tmp_path / "watchlist_saved_metadata.json"
    )
    monkeypatch.setattr(feedback_mod, "FEEDBACK_PATH", tmp_path / "feedback.json")
    monkeypatch.setattr(pl, "load_watchlist", _no_datasets)
    monkeypatch.setattr(pl, "fetch_imdb_ratings_csv", _no_network)
    monkeypatch.setattr(routes, "ensure_datasets", lambda: "Datasets ready.")
    monkeypatch.setattr(pl, "_last_heavy_start", None)
    for key in ("running", "step", "step_label", "error", "started_at", "finished_at"):
        monkeypatch.setitem(pl._progress, key, False if key == "running" else None)
    yield
    _wait_idle()  # an async run must not outlive the test that started it


@pytest.fixture()
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture()
def operator(monkeypatch) -> TestClient:
    """A client on a deployment with the gate open, sending the right token."""
    monkeypatch.setenv("IMDB_OPERATOR_TOKEN", TOKEN)
    return TestClient(app, headers=X_TOKEN)


# ---------------------------------------------------------------------------
# Which routes are gated
# ---------------------------------------------------------------------------


def test_every_non_get_route_but_filter_depends_on_require_operator():
    routes_by_key = {
        (method, route.path): route
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in route.methods
    }
    assert set(GATED_ROUTES) >= EXPECTED_GATED
    for key in GATED_ROUTES:
        assert _uses_require_operator(routes_by_key[key]), key
    for key in PUBLIC_NON_GET:
        assert not _uses_require_operator(routes_by_key[key]), key
    assert _uses_require_operator(routes_by_key[("GET", "/api/v1/operator/check")])


@pytest.mark.parametrize("method,path", GATED_ROUTES, ids=[f"{m} {p}" for m, p in GATED_ROUTES])
def test_gated_route_is_403_when_operator_actions_are_disabled(client, method, path):
    # No token configured: refused even when the request carries one in both headers.
    res = _call(client, method, path, headers={**X_TOKEN, **BEARER})
    assert res.status_code == 403
    assert res.json() == {"detail": OPERATOR_DISABLED_DETAIL}


@pytest.mark.parametrize("method,path", GATED_ROUTES, ids=[f"{m} {p}" for m, p in GATED_ROUTES])
def test_gated_route_is_401_without_the_right_token(client, monkeypatch, method, path):
    monkeypatch.setenv("IMDB_OPERATOR_TOKEN", TOKEN)
    for headers in ({}, {"X-Operator-Token": WRONG}, {"Authorization": f"Bearer {WRONG}"}):
        res = _call(client, method, path, headers=headers)
        assert res.status_code == 401, headers
        assert res.headers["WWW-Authenticate"] == "Bearer"
    assert not (feedback_mod.FEEDBACK_PATH.exists() or dismissed_mod.DISMISSED_PATH.exists())


# ---------------------------------------------------------------------------
# The token: configuration, both headers, /operator/check, /status
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "configured", [None, "", "   ", "x" * 23], ids=["unset", "empty", "blank", "23-chars"]
)
def test_operator_actions_disabled_without_a_usable_token(client, monkeypatch, configured):
    if configured is not None:
        monkeypatch.setenv("IMDB_OPERATOR_TOKEN", configured)
    sent = {"X-Operator-Token": "x" * 23, "Authorization": "Bearer " + "x" * 23}
    for headers in ({}, sent):
        res = client.get("/api/v1/operator/check", headers=headers)
        assert res.status_code == 403
        assert res.json() == {"detail": OPERATOR_DISABLED_DETAIL}
        assert client.post(f"{ASYNC_RUN}?retrain=true", headers=headers).status_code == 403
    assert client.get("/api/v1/status").json()["operator_enabled"] is False


def test_a_24_character_token_enables_operator_actions(client, monkeypatch):
    monkeypatch.setenv("IMDB_OPERATOR_TOKEN", "y" * 24)
    assert client.get("/api/v1/status").json()["operator_enabled"] is True
    assert (
        client.get("/api/v1/operator/check", headers={"X-Operator-Token": "y" * 24}).status_code
        == 204
    )
    assert (
        client.get("/api/v1/operator/check", headers={"X-Operator-Token": "y" * 23}).status_code
        == 401
    )


def test_operator_check_accepts_the_x_operator_token_header(client, monkeypatch):
    monkeypatch.setenv("IMDB_OPERATOR_TOKEN", TOKEN)
    res = client.get("/api/v1/operator/check", headers=X_TOKEN)
    assert res.status_code == 204
    assert res.content == b""
    assert res.headers["Cache-Control"] == "no-store"


def test_operator_check_accepts_an_authorization_bearer_token(client, monkeypatch):
    monkeypatch.setenv("IMDB_OPERATOR_TOKEN", TOKEN)
    assert client.get("/api/v1/operator/check", headers=BEARER).status_code == 204
    # The scheme name is case-insensitive.
    assert (
        client.get(
            "/api/v1/operator/check", headers={"Authorization": f"bearer {TOKEN}"}
        ).status_code
        == 204
    )


def test_operator_check_is_401_for_a_missing_or_wrong_token(client, monkeypatch):
    monkeypatch.setenv("IMDB_OPERATOR_TOKEN", TOKEN)
    for headers in (
        {},
        {"X-Operator-Token": ""},
        {"X-Operator-Token": WRONG},
        {"X-Operator-Token": TOKEN[:-1]},
        {"X-Operator-Token": TOKEN + "0"},
        {"Authorization": f"Bearer {WRONG}"},
        {"Authorization": f"Basic {TOKEN}"},
        {"Authorization": TOKEN},
    ):
        res = client.get("/api/v1/operator/check", headers=headers)
        assert res.status_code == 401, headers
        assert TOKEN not in res.text


def test_configured_token_is_trimmed(client, monkeypatch):
    monkeypatch.setenv("IMDB_OPERATOR_TOKEN", f"  {TOKEN}\n")
    assert client.get("/api/v1/operator/check", headers=X_TOKEN).status_code == 204


def test_status_reports_operator_enabled_but_never_the_token(client, monkeypatch):
    assert client.get("/api/v1/status").json()["operator_enabled"] is False
    monkeypatch.setenv("IMDB_OPERATOR_TOKEN", TOKEN)
    res = client.get("/api/v1/status", headers=X_TOKEN)
    assert res.status_code == 200
    assert res.json()["operator_enabled"] is True
    assert TOKEN not in res.text


def test_tokens_never_reach_the_logs(client, monkeypatch, caplog):
    monkeypatch.setenv("IMDB_OPERATOR_TOKEN", TOKEN)
    with caplog.at_level(logging.DEBUG):
        client.get("/api/v1/operator/check", headers=X_TOKEN)
        client.get("/api/v1/operator/check", headers={"Authorization": f"Bearer {WRONG}"})
        client.post("/api/v1/feedback/tt0000001", json={"kind": "up"}, headers=BEARER)
        client.post(
            "/api/v1/feedback/tt0000002", json={"kind": "up"}, headers={"X-Operator-Token": WRONG}
        )
        client.post(f"{ASYNC_RUN}?retrain=true", headers=X_TOKEN)
        _wait_idle()
    logged = "\n".join([caplog.text, *(r.getMessage() for r in caplog.records)])
    assert TOKEN not in logged
    assert WRONG not in logged


# ---------------------------------------------------------------------------
# A valid token reaches the handlers
# ---------------------------------------------------------------------------


def test_valid_token_reaches_the_store_routes(operator):
    assert operator.post("/api/v1/feedback/tt0000001", json={"kind": "up"}).status_code == 200
    assert operator.delete("/api/v1/feedback/tt0000001").status_code == 200
    assert operator.post("/api/v1/dismiss/tt0000002").status_code == 200
    assert operator.delete("/api/v1/dismiss/tt0000002").status_code == 200
    assert operator.post("/api/v1/watchlist/tt0000003").status_code == 200
    assert operator.delete("/api/v1/watchlist/tt0000003").status_code == 200


def test_valid_bearer_token_reaches_the_setup_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("IMDB_OPERATOR_TOKEN", TOKEN)
    bearer = TestClient(app, headers=BEARER)
    assert bearer.post("/api/v1/download-datasets").json() == {"status": "Datasets ready."}
    res = bearer.post(
        "/api/v1/upload-watchlist", files={"file": ("ratings.csv", RATINGS_CSV, "text/csv")}
    )
    assert res.status_code == 200
    assert (tmp_path / "watchlist.csv").read_text(encoding="utf-8") == RATINGS_CSV.decode()


def test_valid_token_starts_a_run(operator):
    res = operator.post(ASYNC_RUN)
    assert res.status_code == 202
    assert res.json() == {"status": "started"}
    _wait_idle()
    assert "no datasets" in pl.get_progress()["error"]


# ---------------------------------------------------------------------------
# Public reads never start work
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("category", ["movies", "series", "anime"])
def test_category_get_is_409_when_nothing_is_generated(client, monkeypatch, category):
    def must_not_run(*args, **kwargs):
        raise AssertionError("a public GET started the pipeline")

    monkeypatch.setattr(pl, "_execute_pipeline", must_not_run)
    monkeypatch.setattr(routes, "run_pipeline", must_not_run)
    res = client.get(f"/api/v1/recommendations/{category}")
    assert res.status_code == 409
    assert res.json()["detail"].startswith("No scored results available.")
    assert pl.get_progress()["running"] is False


def test_filter_stays_public(client, monkeypatch):
    monkeypatch.setenv("IMDB_OPERATOR_TOKEN", TOKEN)
    res = client.post("/api/v1/recommendations/filter")
    assert res.status_code == 409  # nothing generated yet; neither 401 nor 403
    assert res.json()["detail"].startswith("No scored results available.")


# ---------------------------------------------------------------------------
# Single flight: a run in progress means 409 at once
# ---------------------------------------------------------------------------


@pytest.fixture()
def blocked_pipeline(monkeypatch):
    """Make the next run block inside the pipeline until released."""
    entered, release = threading.Event(), threading.Event()

    def blocking_watchlist(*args, **kwargs):
        entered.set()
        release.wait(30)
        raise FileNotFoundError("test stub: no datasets")

    monkeypatch.setattr(pl, "load_watchlist", blocking_watchlist)
    yield entered, release
    release.set()


def test_sync_run_in_progress_turns_the_next_run_away_with_409(
    operator, monkeypatch, blocked_pipeline
):
    monkeypatch.setenv("IMDB_RETRAIN_COOLDOWN_S", "0")
    entered, release = blocked_pipeline
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = pool.submit(operator.post, f"{SYNC_RUN}?force=true")
            assert entered.wait(15), "the sync run never reached the pipeline"
            assert pl.get_progress()["running"] is True
            for url in (f"{SYNC_RUN}?force=true", SYNC_RUN, f"{ASYNC_RUN}?retrain=true"):
                res = pool.submit(operator.post, url).result(timeout=10)
                assert res.status_code == 409, url
            release.set()
            assert first.result(timeout=30).status_code == 404  # the stub's missing datasets
        finally:
            release.set()
    assert pl.get_progress()["running"] is False


def test_async_run_in_progress_turns_the_next_run_away_with_409(operator, blocked_pipeline):
    entered, release = blocked_pipeline
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            assert operator.post(f"{ASYNC_RUN}?retrain=true").status_code == 202
            assert entered.wait(15), "the async run never reached the pipeline"
            # 409 (busy) wins over 429 (cooldown) while the run is still going.
            for url in (f"{SYNC_RUN}?retrain=true", f"{ASYNC_RUN}?retrain=true", ASYNC_RUN):
                res = pool.submit(operator.post, url).result(timeout=10)
                assert res.status_code == 409, url
        finally:
            release.set()
    _wait_idle()


# ---------------------------------------------------------------------------
# Cooldown: 429 + Retry-After for a heavy run too soon after the last one
# ---------------------------------------------------------------------------


def test_heavy_run_inside_the_cooldown_gets_429_with_retry_after(operator, monkeypatch):
    monkeypatch.setenv("IMDB_RETRAIN_COOLDOWN_S", "3600")
    assert operator.post(f"{ASYNC_RUN}?retrain=true").status_code == 202
    _wait_idle()
    assert pl.get_progress()["error"], "the stubbed run should have failed, and still counts"
    for url in (
        f"{ASYNC_RUN}?retrain=true",
        f"{ASYNC_RUN}?force=true",
        f"{SYNC_RUN}?retrain=true",
        f"{SYNC_RUN}?imdb_url=https://www.imdb.com/user/ur0000001/ratings",
        f"{SYNC_RUN}?imdb_url=",
    ):
        res = operator.post(url)
        assert res.status_code == 429, url
        assert 1 <= int(res.headers["Retry-After"]) <= 3600
    # A plain run is not heavy, so the cooldown does not apply to it.
    assert operator.post(ASYNC_RUN).status_code == 202
    _wait_idle()


def test_retry_after_is_rounded_up_to_at_least_one_second(operator, monkeypatch):
    monkeypatch.setenv("IMDB_RETRAIN_COOLDOWN_S", "900")
    monkeypatch.setattr(pl, "_last_heavy_start", time.monotonic() - 899.9)
    res = operator.post(f"{ASYNC_RUN}?force=true")
    assert res.status_code == 429
    assert res.headers["Retry-After"] == "1"


def test_cooldown_of_zero_turns_the_throttle_off(operator, monkeypatch):
    monkeypatch.setenv("IMDB_RETRAIN_COOLDOWN_S", "0")
    for _ in range(2):
        assert operator.post(f"{ASYNC_RUN}?retrain=true").status_code == 202
        _wait_idle()


@pytest.mark.parametrize(
    "raw,seconds",
    [(None, 900), ("", 900), ("60", 60), ("0", 0), ("-1", 900), ("abc", 900), ("1.5", 900)],
)
def test_cooldown_setting(monkeypatch, raw, seconds):
    if raw is not None:
        monkeypatch.setenv("IMDB_RETRAIN_COOLDOWN_S", raw)
    assert pl.retrain_cooldown_seconds() == seconds
