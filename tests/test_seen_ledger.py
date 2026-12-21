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


def test_an_unreadable_ledger_is_rebuilt_not_fatal(isolated):
    path = isolated / "cache" / "seen_ids.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    assert ingest.load_seen_ledger() == set()
    assert ingest.merge_seen_ledger({"tt1"}, seed={"tt0"}) == {"tt0", "tt1"}
    assert _ledger(isolated) == ["tt0", "tt1"]


def test_a_ledger_that_is_not_a_list_is_treated_as_unreadable(isolated):
    path = isolated / "cache" / "seen_ids.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"tt1": True}), encoding="utf-8")
    assert ingest.load_seen_ledger() == set()


def test_the_write_leaves_no_temp_file(isolated):
    ingest.merge_seen_ledger({"tt1"})
    assert sorted(p.name for p in (isolated / "cache").iterdir()) == ["seen_ids.json"]


def test_a_failed_write_still_returns_the_merged_set(isolated, monkeypatch):
    def refuse(*_a, **_k):
        raise OSError("read-only")

    monkeypatch.setattr(ingest.os, "replace", refuse)
    assert ingest.merge_seen_ledger({"tt1"}) == {"tt1"}


# --- the run ---------------------------------------------------------------


class _Stop(Exception):
    pass


def test_the_run_excludes_ledger_ids_and_trains_on_the_import_alone(isolated, monkeypatch):
    ingest.merge_seen_ledger({"tt_old"})  # rated before the window moved
    imported = [_rated("tt_new")]
    monkeypatch.setattr(pl, "load_watchlist", lambda **_k: imported)
    monkeypatch.setattr(pl, "get_dismissed_ids", lambda: {"tt_dismissed"})
    seen = {}

    def capture(excluded):
        seen["excluded"] = set(excluded)
        raise _Stop

    monkeypatch.setattr(pl, "load_candidates_from_datasets", capture)
    with pytest.raises(_Stop):
        pl._execute_pipeline(force=True)

    assert seen["excluded"] == {"tt_old", "tt_new", "tt_dismissed"}
    assert _ledger(isolated) == ["tt_new", "tt_old"]


def test_a_first_run_seeds_the_ledger_from_the_stored_rated_set(isolated, monkeypatch):
    from app.services import scored_store

    scored_store.write_rated_titles([_rated("tt_stored")])
    monkeypatch.setattr(pl, "load_watchlist", lambda **_k: [_rated("tt_new")])
    monkeypatch.setattr(pl, "get_dismissed_ids", set)
    monkeypatch.setattr(
        pl, "load_candidates_from_datasets", lambda _e: (_ for _ in ()).throw(_Stop())
    )
    with pytest.raises(_Stop):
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
