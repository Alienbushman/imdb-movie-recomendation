"""The seen-ID ledger keeps every title ever imported as rated out of recommendations.

IMDB's ratings page lists only the newest 2250 ratings, so the oldest drop out of
every scrape. These tests pin the exclusion-only contract: the ledger only grows,
both the run and the read path exclude what it holds, and training still uses the
import alone.
"""

import json

import pytest

import app.services.ingest as ingest
import app.services.pipeline as pl
from app.core.config import get_settings
from app.models.schemas import RatedTitle


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings.access, "open_to_everyone", False)  # the operator uploads
    monkeypatch.setattr(settings.data, "cache_dir", str(tmp_path / "cache"))
    monkeypatch.setattr(settings.data, "watchlist_path", str(tmp_path / "watchlist.csv"))
    for key in ("model", "feature_names", "taste_profile", "mae", "titles", "seen_ids"):
        monkeypatch.setitem(pl._state, key, None)
    yield tmp_path


def _ledger(tmp_path) -> list[str]:
    return json.loads((tmp_path / "cache" / "seen_ids.json").read_text(encoding="utf-8"))


def _rated(imdb_id: str) -> RatedTitle:
    return RatedTitle(
        imdb_id=imdb_id,
        title=imdb_id,
        original_title=imdb_id,
        title_type="Movie",
        user_rating=7,
        date_rated="2026-01-01",
        imdb_rating=7.0,
        runtime_mins=100,
        year=2000,
        genres=["Drama"],
        num_votes=1000,
        release_date="2000-01-01",
        directors=[],
        url=f"https://www.imdb.com/title/{imdb_id}/",
    )


# --- the ledger itself -----------------------------------------------------


def test_first_merge_writes_the_import(isolated):
    assert ingest.merge_seen_ledger({"tt1", "tt2"}) == {"tt1", "tt2"}
    assert _ledger(isolated) == ["tt1", "tt2"]


def test_a_shifted_window_keeps_the_ratings_it_dropped(isolated):
    """The real failure: the newest scrape no longer lists the oldest ratings."""
    ingest.merge_seen_ledger({"tt_old", "tt_mid"})
    merged = ingest.merge_seen_ledger({"tt_mid", "tt_new"})
    assert merged == {"tt_old", "tt_mid", "tt_new"}
    assert _ledger(isolated) == ["tt_mid", "tt_new", "tt_old"]
    assert ingest.load_seen_ledger() == merged


def test_seed_is_used_only_when_no_ledger_exists(isolated):
    assert ingest.merge_seen_ledger({"tt_now"}, seed={"tt_before"}) == {"tt_now", "tt_before"}
    # Once a ledger exists the seed is ignored: it must not resurrect anything,
    # and it must not be needed.
    assert ingest.merge_seen_ledger({"tt_now"}, seed={"tt_other"}) == {"tt_now", "tt_before"}


def test_a_damaged_ledger_is_salvaged_and_kept_aside_not_thrown_away(isolated):
    """A hand edit with a trailing comma must not cost the pre-window history."""
    path = isolated / "cache" / "seen_ids.json"
    path.parent.mkdir(parents=True)
    path.write_text('["tt_old1", "tt_old2",]'.replace("tt_old", "tt100"), encoding="utf-8")

    assert ingest.load_seen_ledger() == {"tt1001", "tt1002"}
    merged = ingest.merge_seen_ledger({"tt2000"}, seed={"tt3000"})
    assert merged == {"tt1001", "tt1002", "tt2000", "tt3000"}
    assert _ledger(isolated) == ["tt1001", "tt1002", "tt2000", "tt3000"]
    backups = [p for p in path.parent.iterdir() if ".damaged-" in p.name]
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == '["tt1001", "tt1002",]'


def test_a_ledger_that_is_not_a_list_is_salvaged(isolated):
    path = isolated / "cache" / "seen_ids.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"tt1": True}), encoding="utf-8")
    assert ingest.load_seen_ledger() == {"tt1"}


def test_a_ledger_that_cannot_be_read_is_left_untouched(isolated, monkeypatch):
    path = isolated / "cache" / "seen_ids.json"
    path.parent.mkdir(parents=True)
    path.write_text('["tt1"]', encoding="utf-8")
    real_read = type(path).read_bytes

    def locked(self, *a, **k):
        if self.name == "seen_ids.json":
            raise PermissionError("locked")
        return real_read(self, *a, **k)

    monkeypatch.setattr(type(path), "read_bytes", locked)
    assert ingest.load_seen_ledger() == set()
    assert ingest.merge_seen_ledger({"tt2"}, seed={"tt3"}) == {"tt2", "tt3"}
    monkeypatch.undo()
    assert path.read_text(encoding="utf-8") == '["tt1"]'


def test_the_write_leaves_no_temp_file(isolated):
    ingest.merge_seen_ledger({"tt1"})
    assert sorted(p.name for p in (isolated / "cache").iterdir()) == ["seen_ids.json"]


def test_a_failed_write_still_returns_the_merged_set(isolated, monkeypatch):
    def refuse(*_a, **_k):
        raise OSError("read-only")

    monkeypatch.setattr(ingest.os, "replace", refuse)
    assert ingest.merge_seen_ledger({"tt1"}) == {"tt1"}


# --- the run ---------------------------------------------------------------


class _StopError(Exception):
    pass


def test_the_run_excludes_ledger_ids_and_trains_on_the_import_alone(isolated, monkeypatch):
    ingest.merge_seen_ledger({"tt_old"})  # rated before the window moved
    imported = [_rated("tt_new")]
    monkeypatch.setattr(pl, "load_watchlist", lambda **_k: imported)
    monkeypatch.setattr(pl, "get_dismissed_ids", lambda: {"tt_dismissed"})
    monkeypatch.setattr(
        "app.services.implicit_signals.build_implicit_training_rows", lambda taste: []
    )
    seen = {}

    def candidates(excluded):
        seen["excluded"] = set(excluded)
        return [], {}, {}, {}, {}

    def train(titles, *_a, **_k):
        seen["trained_on"] = [t.imdb_id for t in titles]
        raise _StopError

    monkeypatch.setattr(pl, "load_candidates_from_datasets", candidates)
    monkeypatch.setattr(pl, "train_taste_model", train)
    with pytest.raises(_StopError):
        pl._execute_pipeline(retrain=True)

    assert seen["excluded"] == {"tt_old", "tt_new", "tt_dismissed"}
    # Exclusion only: the ledger's tt_old never reaches training.
    assert seen["trained_on"] == ["tt_new"]
    assert _ledger(isolated) == ["tt_new", "tt_old"]


def test_a_first_run_seeds_the_ledger_from_the_stored_rated_set(isolated, monkeypatch):
    from app.services import scored_store

    scored_store.write_rated_titles([_rated("tt_stored")])
    monkeypatch.setattr(pl, "load_watchlist", lambda **_k: [_rated("tt_new")])
    monkeypatch.setattr(pl, "get_dismissed_ids", set)
    monkeypatch.setattr(
        pl, "load_candidates_from_datasets", lambda _e: (_ for _ in ()).throw(_StopError())
    )
    with pytest.raises(_StopError):
        pl._execute_pipeline(force=True)
    assert _ledger(isolated) == ["tt_new", "tt_stored"]


# --- the read path ---------------------------------------------------------


@pytest.fixture()
def read_path(monkeypatch):
    """get_recommendations_from_db with the model and store stubbed out."""
    import app.services.model as model_mod
    import app.services.scored_store as store

    calls = []

    def fake_query(**kwargs):
        calls.append(set(kwargs["dismissed_ids"]))
        return []

    monkeypatch.setattr(store, "query_candidates", fake_query)
    monkeypatch.setattr(store, "load_rated_titles", lambda: [_rated("tt_stored")])
    monkeypatch.setattr(pl, "load_taste_model", lambda: (object(), [], None))
    monkeypatch.setattr(pl, "get_dismissed_ids", lambda: {"tt_dismissed"})
    monkeypatch.setattr(model_mod, "get_feature_importances", lambda *_a: {})
    monkeypatch.setattr(model_mod, "load_model_bundle", lambda: None)
    return calls


def test_a_cold_start_excludes_the_ledger_and_the_stored_rated_set(read_path):
    """After a restart _state is empty; this path used to exclude only dismissals."""
    ingest.merge_seen_ledger({"tt_old"})
    pl.get_recommendations_from_db()
    assert read_path  # movies, series, anime
    for excluded in read_path:
        assert excluded == {"tt_old", "tt_stored", "tt_dismissed"}


def test_the_read_path_works_with_no_ledger(read_path):
    pl.get_recommendations_from_db()
    for excluded in read_path:
        assert excluded == {"tt_stored", "tt_dismissed"}


# --- the other places a rated title could surface --------------------------

RATINGS_HEADER = (
    "Const,Your Rating,Date Rated,Title,Original Title,URL,Title Type,IMDb Rating,"
    "Runtime (mins),Year,Genres,Num Votes,Release Date,Directors\n"
)


def test_an_upload_adds_its_titles_to_the_ledger_without_a_run(isolated, monkeypatch):
    """IMDB's own CSV export is the only source of pre-window ratings, and the
    page follows an upload with a non-heavy Generate that never reaches the run.
    """
    from fastapi.testclient import TestClient

    from app.main import app

    token = "t" * 32
    monkeypatch.setenv("IMDB_OPERATOR_TOKEN", token)
    ingest.merge_seen_ledger({"tt0000009"})
    body = (
        "\ufeff" + RATINGS_HEADER + "tt0000011,8,2020-01-02,First Film,x,u,movie,7.1,100,"
        "2001,Drama,1,2001,D\ntt0000012,6,2020-01-03,Second Film,x,u,movie,6.2,110,"
        "2002,Drama,1,2002,D\nnot-an-id,5,,,,,,,,,,,,\n"
        # A watchlist/list export row: same columns, no rating. Never rated, so
        # it must not be excluded for good.
        "tt0000013,,,Third Film,x,u,movie,7.3,120,2003,Drama,1,2003,D\n"
    )
    res = TestClient(app, headers={"X-Operator-Token": token}).post(
        "/api/v1/upload-watchlist", files={"file": ("ratings.csv", body.encode(), "text/csv")}
    )
    assert res.status_code == 200, res.text
    assert res.json()["rated_titles"] == 2
    assert res.json()["newly_excluded"] == 2
    assert ingest.load_seen_ledger() == {"tt0000009", "tt0000011", "tt0000012"}
    ratings = isolated / "watchlist.csv"
    saved = ratings.read_bytes()

    unrated = "".join(line for line in body.splitlines(True) if not line.startswith("tt000001"))
    unrated += "tt0000013,,,Third Film,x,u,movie,7.3,120,2003,Drama,1,2003,D\n"
    res = TestClient(app, headers={"X-Operator-Token": token}).post(
        "/api/v1/upload-watchlist", files={"file": ("list.csv", unrated.encode(), "text/csv")}
    )
    assert res.status_code == 422, res.text
    assert "no ratings" in res.json()["detail"]
    assert ratings.read_bytes() == saved, "a file without ratings replaced the ratings"


def _scored(n: int, genres=("Drama",)):
    from app.models.schemas import CandidateTitle

    return CandidateTitle(
        imdb_id=f"tt{n:07d}",
        title=f"Title {n}",
        original_title=f"Title {n}",
        title_type="movie",
        imdb_rating=7.0,
        year=2000,
        genres=list(genres),
        num_votes=1000,
        directors=["nm0000001"],
    )


def test_person_browse_excludes_a_large_ledger(isolated, monkeypatch):
    """The old exclusion was skipped entirely above 500 IDs; the ledger is ~2250+."""
    from app.services import scored_store

    scored_store.save_scored([(_scored(1), 9.0), (_scored(2), 8.0)])
    conn = scored_store._connect()
    try:
        scored_store._ensure_schema(conn)
        conn.executemany(
            "INSERT INTO title_people (imdb_id, name_id, role) VALUES (?,?,?)",
            [("tt0000001", "nm0000001", "director"), ("tt0000002", "nm0000001", "director")],
        )
        conn.commit()
    finally:
        conn.close()

    excluded = {f"tt9{n:06d}" for n in range(3000)} | {"tt0000001"}
    total, rows = scored_store.query_titles_by_person(
        name_id="nm0000001", limit=10, dismissed_ids=excluded
    )
    assert [r["imdb_id"] for r in rows] == ["tt0000002"]
    assert total == 1


def test_search_tags_a_ledger_title_as_rated(isolated, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services import scored_store

    scored_store.save_scored([(_scored(1), 9.0), (_scored(2), 8.0)])
    ingest.merge_seen_ledger({"tt0000001"})
    res = TestClient(app).get("/api/v1/search", params={"q": "Title"})
    assert res.status_code == 200, res.text
    tags = {r["imdb_id"]: r["is_rated"] for r in res.json()}
    assert tags == {"tt0000001": True, "tt0000002": False}


def test_similar_counts_a_ledger_title_as_seen(isolated, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services import scored_store

    monkeypatch.setattr(get_settings().similarity, "method", "jaccard")
    scored_store.save_scored([(_scored(n), 9.0 - n / 10) for n in (1, 2, 3)])
    ingest.merge_seen_ledger({"tt0000002"})
    client = TestClient(app)
    unseen = client.get("/api/v1/similar/tt0000001", params={"seen": "false"}).json()
    assert [r["imdb_id"] for r in unseen["results"]] == ["tt0000003"]
    everything = client.get("/api/v1/similar/tt0000001").json()["results"]
    assert {r["imdb_id"]: r["is_rated"] for r in everything} == {
        "tt0000002": True,
        "tt0000003": False,
    }


def test_an_upload_to_a_new_ledger_seeds_it_from_the_stored_rated_set(isolated, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services import scored_store

    token = "t" * 32
    monkeypatch.setenv("IMDB_OPERATOR_TOKEN", token)
    scored_store.write_rated_titles([_rated("tt0000005")])
    body = RATINGS_HEADER + "tt0000011,8,2020-01-02,F,x,u,movie,7.1,100,2001,Drama,1,2001,D\n"
    res = TestClient(app, headers={"X-Operator-Token": token}).post(
        "/api/v1/upload-watchlist", files={"file": ("ratings.csv", body.encode(), "text/csv")}
    )
    assert res.status_code == 200, res.text
    assert ingest.load_seen_ledger() == {"tt0000005", "tt0000011"}


def test_person_page_keeps_rated_titles_and_drops_ledger_candidates(isolated):
    """Through the route: the ledger is the rated IDs, thousands of them."""
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services import scored_store

    rated = [_rated(f"tt8{n:06d}") for n in range(600)]
    scored_store.write_rated_titles(rated)
    # tt0000002 was rated before IMDB's window and is still in an old scored table.
    scored_store.save_scored([(_scored(1), 9.0), (_scored(2), 8.0)])
    linked = ["tt0000001", "tt0000002", "tt8000000", "tt8000001"]
    conn = scored_store._connect()
    try:
        scored_store._ensure_schema(conn)
        conn.execute("INSERT INTO people (name_id, name) VALUES ('nm0000001', 'A Director')")
        conn.executemany(
            "INSERT INTO title_people (imdb_id, name_id, role) VALUES (?, 'nm0000001', 'director')",
            [(i,) for i in linked],
        )
        conn.commit()
    finally:
        conn.close()
    ingest.merge_seen_ledger({t.imdb_id for t in rated} | {"tt0000002"})

    res = TestClient(app).get("/api/v1/people/nm0000001")
    assert res.status_code == 200, res.text
    body = res.json()
    got = {r["imdb_id"]: r["is_rated"] for r in body["results"]}
    assert got == {"tt0000001": False, "tt8000000": True, "tt8000001": True}
    assert body["total"] == 3


def test_a_utf16_ledger_is_read_not_lost(isolated):
    """Windows PowerShell 5.1 saves redirected text as UTF-16 by default."""
    path = isolated / "cache" / "seen_ids.json"
    path.parent.mkdir(parents=True)
    path.write_text('["tt0000001", "tt0000002"]', encoding="utf-16")
    assert ingest.load_seen_ledger() == {"tt0000001", "tt0000002"}
    assert ingest.merge_seen_ledger({"tt0000009"}) == {"tt0000001", "tt0000002", "tt0000009"}


def test_a_ledger_with_no_readable_ids_is_left_untouched(isolated):
    path = isolated / "cache" / "seen_ids.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\x00\x01garbage\x02")
    assert ingest.merge_seen_ledger({"tt2"}, seed={"tt3"}) == {"tt2", "tt3"}
    assert path.read_bytes() == b"\x00\x01garbage\x02"


def test_concurrent_merges_keep_every_id(isolated, monkeypatch):
    """An upload and a run can merge at once; neither may drop the other's IDs."""
    import threading
    import time as _time

    real_read = ingest._read_ledger

    def slow_read(path):
        result = real_read(path)
        _time.sleep(0.01)  # widen the read-to-replace window
        return result

    monkeypatch.setattr(ingest, "_read_ledger", slow_read)
    threads = [
        threading.Thread(target=lambda n=n: ingest.merge_seen_ledger({f"tt{n:07d}"}))
        for n in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert ingest.load_seen_ledger() == {f"tt{n:07d}" for n in range(8)}
