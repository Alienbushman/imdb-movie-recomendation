"""The evaluation has to stay honest: no future, no memory, no giveaway descriptions."""

from __future__ import annotations

import lightgbm as lgb
import numpy as np
import pytest

from app.core.config import get_settings
from app.models.schemas import CandidateTitle, RatedTitle
from app.services.features import candidate_to_features, held_out_to_features
from eval import run_eval


def _rated(imdb_id: str = "tt1") -> RatedTitle:
    return RatedTitle(
        imdb_id=imdb_id,
        title="T",
        original_title="T",
        title_type="Movie",
        user_rating=8,
        date_rated="2020-01-01",
        imdb_rating=7.0,
        runtime_mins=100,
        year=2000,
        genres=["Drama"],
        num_votes=1000,
        release_date="",
        directors=[],
        url="",
    )


def test_forward_splits_only_learn_from_the_past():
    splits = run_eval.forward_splits(203)
    for train, test in splits:
        assert max(train) < min(test)
        assert train == list(range(len(train)))
    assert [i for _, test in splits for i in test] == list(range(101, 203))


def test_random_splits_hold_out_every_title_once():
    splits = run_eval.random_splits(101)
    assert sorted(i for _, test in splits for i in test) == list(range(101))
    for train, test in splits:
        assert not set(train) & set(test)
        assert len(train) + len(test) == 101


def test_a_description_that_exists_because_of_the_rating_is_hidden(monkeypatch):
    """The local extra table covers rated titles only, so having a row there means "rated"."""
    monkeypatch.setattr("app.services.features.shipped_ids", lambda: frozenset({"tt_public"}))
    assert held_out_to_features(_rated("tt_public")).imdb_id == "tt_public"
    assert held_out_to_features(_rated("tt_extra")).imdb_id == ""


def _pool(size: int, *kinds: tuple[str, bool]):
    return [
        candidate_to_features(
            CandidateTitle(
                imdb_id=f"tt{i}",
                title="T",
                original_title="T",
                title_type=kinds[i % len(kinds)][0],
                is_anime=kinds[i % len(kinds)][1],
                genres=["Drama"],
                imdb_rating=7.0,
                num_votes=1000,
                year=2000,
                runtime_mins=100,
            )
        )
        for i in range(size)
    ]


def test_the_replayed_lists_have_the_sizes_of_the_real_ones():
    pool = _pool(
        40, ("movie", False), ("tvSeries", False), ("movie", True), ("tvMiniSeries", False)
    )
    scores = np.arange(40, dtype=float)
    assert run_eval._tabs(pool, scores, (2, 3, 1)) == [36, 32, 39, 37, 35, 38]


def test_equal_scores_do_not_favour_the_titles_that_can_count():
    """They come first in the pool, and the best scores are often cut off at the same 10."""
    shown = run_eval._tabs(_pool(200, ("movie", False)), np.full(200, 10.0), (20, 0, 0))
    assert len(shown) == 20
    assert sum(i < 100 for i in shown) == pytest.approx(10, abs=5)


def test_the_rating_check_compares_with_the_imdb_rating(monkeypatch):
    """A model that knows the answer scores 1.0, whatever the IMDb rating manages."""
    rng = np.random.default_rng(0)
    titles = [
        _rated(f"tt{i}").model_copy(
            update={"user_rating": int(r), "imdb_rating": float(rng.uniform(5, 9)), "year": int(r)}
        )
        for i, r in enumerate(rng.integers(1, 11, 200))
    ]
    titles[3] = titles[3].model_copy(update={"imdb_rating": float("nan")})
    monkeypatch.setattr(run_eval, "fit_titles", lambda known: ({t.imdb_id for t in known}, [], 0))
    monkeypatch.setattr(run_eval, "held_out_to_features", lambda title, _taste: title)

    def answer(known: set[str], _names, held_out):
        assert len(known) == 160 and not known & {t.imdb_id for t in held_out}
        return [t.year for t in held_out]

    monkeypatch.setattr(run_eval, "predict_scores", answer)
    result = run_eval.rating_check(titles, run_eval.random_splits(200))
    assert result["spearman"] == pytest.approx(1.0)
    assert abs(result["imdb_spearman"]) < 0.3
    assert result["gain_low"] > 0.5 and result["rmse"] == 0.0


def test_the_replay_counts_the_next_step_and_lets_the_rest_compete(monkeypatch):
    """Ten steps of history, one list of two films per date. Titles rated later than the step
    after the date used to be missing from the pool, which cleared the way for the others."""
    recommendations = get_settings().recommendations
    monkeypatch.setattr(recommendations, "top_n_movies", 2)
    monkeypatch.setattr(recommendations, "top_n_series", 0)
    monkeypatch.setattr(recommendations, "top_n_anime", 0)
    # Ratings 0-9 are history. Then one title per step; 13 has the most votes of all.
    votes = {10: 5000, 11: 6000, 12: 7000, 13: 90_000, 14: 8000}
    titles = [
        _rated(f"tt{i}").model_copy(
            update={"num_votes": votes.get(i, 2000), "user_rating": 5 if i == 12 else 9}
        )
        for i in range(15)
    ]
    reserved = [_rated("tt99").model_copy(update={"num_votes": 80_000, "user_rating": 10})]
    unrated = CandidateTitle(
        imdb_id="tt50", title="T", original_title="T", title_type="movie", genres=["Drama"],
        imdb_rating=7.0, num_votes=1500, year=2000, runtime_mins=100,
    )  # fmt: skip
    asked = []
    monkeypatch.setattr(
        run_eval, "load_candidates_from_datasets", lambda ids: asked.append(ids) or ([unrated],)
    )
    monkeypatch.setattr(
        run_eval, "forward_splits", lambda _n: [(list(range(i)), [i]) for i in range(10, 15)]
    )
    monkeypatch.setattr(run_eval, "fit_titles", lambda _titles: (None, [], None))
    monkeypatch.setattr(run_eval, "predict_scores", lambda _m, _n, pool: [7.0] * len(pool))
    picked = []
    monkeypatch.setattr(
        run_eval, "rank_scores", lambda _past, _pool, scores: picked.append(1) or list(scores)
    )
    rows = run_eval.replay(titles, reserved)
    assert asked == [{t.imdb_id for t in titles + reserved}]
    # Before 14, titles 13 and 99 take both places. Then 13 counts at its own date, and at the
    # last date 14 shares the list with 99, whose rating nobody reads.
    assert rows["most votes"] == {"shown": 10, "watched": 2, "loved": 2, "disliked": 0}
    # The pick step works on ratings. As on the page, a lambdarank model goes without it, and
    # only the order by IMDb rating, which has no model, still asks for it.
    assert len(picked) == 10
    monkeypatch.setattr(run_eval, "fit_titles", lambda _titles: (lgb.LGBMRanker(), [], None))
    run_eval.replay(titles, reserved)
    assert len(picked) == 15
