"""The rank score from scoring to the lists, and which list an animated title lands in."""

from __future__ import annotations

import sqlite3

import lightgbm as lgb
import pytest

import app.services.model as model_mod
import app.services.pipeline as pl
import app.services.recommend as rec
import app.services.scored_store as store
from app.core.config import get_settings
from app.models.schemas import CandidateTitle, RecommendationFilters


def _candidate(imdb_id: str, rank: float | None = None, **changes) -> CandidateTitle:
    fields = dict(
        imdb_id=imdb_id,
        title=imdb_id,
        original_title=imdb_id,
        title_type="movie",
        genres=["Drama"],
        imdb_rating=7.5,
        num_votes=100_000,
        year=2010,
        runtime_mins=100,
        rank_score=rank,
    )
    return CandidateTitle(**{**fields, **changes})


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "scored.db"
    monkeypatch.setattr(store, "_db_path", lambda: path)
    return path


def _query(**changes):
    arguments = dict(
        filters=None,
        title_types=None,
        anime_only=False,
        top_n=10,
        dismissed_ids=set(),
        min_score=1.0,
    )
    return store.query_candidates(**{**arguments, **changes})


# --- Storage --------------------------------------------------------------------------


def test_the_store_returns_titles_in_rank_order(db):
    store.save_scored([(_candidate("obscure", 7.1), 9.5), (_candidate("likely", 8.2), 8.4)])
    found = _query()
    assert [c.imdb_id for c, _ in found] == ["likely", "obscure"]
    assert [(c.rank_score, score) for c, score in found] == [(8.2, 8.4), (7.1, 9.5)]


def test_without_a_rank_the_predicted_score_is_the_order(db):
    store.save_scored([(_candidate("low"), 6.0), (_candidate("high"), 9.0)])
    assert [c.imdb_id for c, _ in _query()] == ["high", "low"]


def test_a_database_from_before_the_rank_column_is_still_read(db):
    store.save_scored([(_candidate("low", 9.9), 6.0), (_candidate("high", 1.0), 9.0)])
    conn = sqlite3.connect(db)
    conn.execute("DROP INDEX idx_rank")
    conn.execute("ALTER TABLE scored_candidates DROP COLUMN rank_score")
    conn.execute("ALTER TABLE scored_candidates DROP COLUMN second_opinion")
    conn.commit()
    conn.close()
    found = _query()
    assert [c.imdb_id for c, _ in found] == ["high", "low"]
    assert found[0][0].rank_score is None
    store.save_scored([(_candidate("new", 8.0), 7.0)])  # and the next run upgrades it
    assert _query()[0][0].rank_score == 8.0


def test_the_store_can_leave_anime_out_and_says_what_is_anime(db):
    store.save_scored([(_candidate("anime", is_anime=True), 9.0), (_candidate("film"), 8.0)])
    assert [c.imdb_id for c, _ in _query(exclude_anime=True)] == ["film"]
    assert [c.is_anime for c, _ in _query()] == [True, False]


@pytest.mark.parametrize("tab", [{"anime_only": True}, {"exclude_anime": True}])
def test_a_page_reads_a_page_and_not_the_catalogue(db, monkeypatch, tab):
    """Expected ratings put most of the catalogue above min_score: 100,000 titles read, sorted
    and turned into objects for a list of 20."""
    store.save_scored(
        [(_candidate(f"tt{i}", 5 + i / 100, is_anime=i % 2 == 0), 7.0) for i in range(400)]
    )
    made, statements = [], []
    connect, make = store._connect, store.CandidateTitle

    def traced():
        conn = connect()
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(store, "_connect", traced)
    monkeypatch.setattr(store, "CandidateTitle", lambda **kw: made.append(1) or make(**kw))
    found = _query(top_n=5, title_types=["movie"], **tab)
    first = 398 if "anime_only" in tab else 399
    assert [c.imdb_id for c, _ in found] == [f"tt{first - 2 * i}" for i in range(5)]
    assert len(made) == 5
    select = next(s for s in statements if s.startswith("SELECT * FROM scored_candidates"))
    plan = " ".join(row["detail"] for row in connect().execute("EXPLAIN QUERY PLAN " + select))
    assert "idx_rank" in plan and "TEMP B-TREE" not in plan


def test_the_rank_stays_out_of_the_candidate_cache():
    assert "rank_score" not in _candidate("tt1", 8.0).model_dump()


# --- Scoring --------------------------------------------------------------------------


@pytest.fixture
def scoring(monkeypatch):
    monkeypatch.setattr(get_settings().mmr, "enabled", False)
    monkeypatch.setattr(rec, "predict_scores", lambda *_a: [9.0, 8.0])
    monkeypatch.setattr(rec, "rank_scores", lambda *_a: [7.0, 7.9])
    return [_candidate("first"), _candidate("second")]


def test_scoring_orders_by_rank_and_keeps_the_expected_rating(scoring):
    ranked = rec.score_and_rank_candidates(object(), [], scoring, None, ["any rated title"])
    assert [(c.imdb_id, c.rank_score, score) for c, _, score in ranked] == [
        ("second", 7.9, 8.0),
        ("first", 7.0, 9.0),
    ]


def test_scores_that_are_no_ratings_are_left_in_their_own_order(scoring):
    """A lambdarank score is a position, so pulling it towards an average means nothing."""
    ranked = rec.score_and_rank_candidates(lgb.LGBMRanker(), [], scoring, None, ["any"])
    assert [(c.imdb_id, c.rank_score) for c, _, _ in ranked] == [("first", 9.0), ("second", 8.0)]


# --- Lists ----------------------------------------------------------------------------

CARTOON = {"genres": ["Animation", "Comedy"]}
TITLES = [
    _candidate("coco", 8.5, **CARTOON),
    _candidate("arcane", 8.4, title_type="tvSeries", **CARTOON),
    _candidate("akira", 8.3, is_anime=True, **CARTOON),
    _candidate("trigun", 8.2, title_type="tvSeries", is_anime=True, **CARTOON),
    _candidate("live_action", 8.1),
]


def _ids(response) -> tuple[list[str], list[str], list[str]]:
    return tuple(
        [r.imdb_id for r in part] for part in (response.movies, response.series, response.anime)
    )


@pytest.fixture
def lists(db, monkeypatch, tmp_path):
    """Both ways to build the lists: right after a run, and from the stored scores."""
    monkeypatch.setattr(get_settings().data, "cache_dir", str(tmp_path / "cache"))
    monkeypatch.setattr(model_mod, "load_model_bundle", lambda: None)
    monkeypatch.setattr(model_mod, "get_feature_importances", lambda *_a: {})
    monkeypatch.setattr("app.services.dismissed.get_dismissed_ids", lambda: set())
    monkeypatch.setattr(pl, "get_dismissed_ids", lambda: set())
    monkeypatch.setattr(pl, "load_taste_model", lambda: (object(), [], None))
    monkeypatch.setattr(pl, "_state", dict(pl._state))  # which keeps that model
    scored = [(c, rec.candidate_to_features(c), 8.0) for c in TITLES]
    store.save_scored([(c, score) for c, _, score in scored])

    def build(filters: RecommendationFilters | None = None):
        after_run = rec.build_recommendations_from_scored(scored, {}, set(), None, filters, [])
        return _ids(after_run), _ids(pl.get_recommendations_from_db(filters))

    return build


def test_western_animation_is_listed_with_films_and_series(lists):
    """Coco and Arcane used to be in no list at all: not anime, and shut out of the others."""
    expected = (["coco", "live_action"], ["arcane"], ["akira", "trigun"])
    after_run, on_page_load = lists()
    assert after_run == expected
    assert on_page_load == expected


def test_anime_beyond_its_own_list_does_not_move_to_another(lists):
    after_run, on_page_load = lists(RecommendationFilters(top_n_anime=1))
    assert after_run == on_page_load == (["coco", "live_action"], ["arcane"], ["akira"])


def test_animation_can_still_be_filtered_out(lists):
    after_run, on_page_load = lists(RecommendationFilters(exclude_genres=["Animation"]))
    assert after_run == on_page_load == (["live_action"], [], [])


# --- Explanations ----------------------------------------------------------------------


def test_explanations_name_what_the_title_is_like(monkeypatch):
    candidate = _candidate("tt1")
    phrases = {"trait_talk": "sharp dialogue", "trait_gore": "graphic violence"}
    monkeypatch.setattr(rec, "describe_column", lambda _id, column: phrases.get(column))
    lines = rec._explain_prediction(
        rec.candidate_to_features(candidate),
        {},
        candidate,
        [],
        [],
        shap_contribs=[("topic_heist", 0.4), ("trait_talk", 0.25), ("trait_gore", -0.3)],
    )
    assert lines[0] == "Sharp dialogue (+0.25)"  # no heist in it, and gore counted against it
    assert not any("heist" in line.lower() or "violence" in line.lower() for line in lines)
