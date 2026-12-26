"""Ordering by expected rating and by whether the user would ever pick the title."""

from __future__ import annotations

import numpy as np
import pytest

from app.core.config import get_settings
from app.models.schemas import CandidateTitle, RatedTitle
from app.services.features import candidate_to_features
from app.services.plausibility import _eligible, pick_log_odds, rank_scores


def _rated(i: int, votes: int = 300_000, rating: int = 7, **changes) -> RatedTitle:
    fields = dict(
        imdb_id=f"tt1{i:06d}",
        title=f"Rated {i}",
        original_title=f"Rated {i}",
        title_type="Movie",
        user_rating=rating,
        date_rated="2020-01-01",
        imdb_rating=7.0 + (i % 5) / 5,
        runtime_mins=90 + i % 40,
        year=1990 + i % 30,
        genres=["Drama"] if i % 2 else ["Comedy"],
        num_votes=votes + 1000 * i,
        release_date="",
        directors=[],
        url="",
    )
    return RatedTitle(**{**fields, **changes})


def _candidate(i: int, votes: int, imdb: float = 7.0):
    return candidate_to_features(
        CandidateTitle(
            imdb_id=f"tt2{i:06d}",
            title=f"Candidate {i}",
            original_title=f"Candidate {i}",
            title_type="movie",
            genres=["Drama"] if i % 2 else ["Comedy"],
            imdb_rating=imdb,
            num_votes=votes,
            year=2000,
            runtime_mins=100,
        )
    )


@pytest.fixture
def catalogue():
    """2,000 titles hardly anyone voted on, then 100 well-known ones."""
    rng = np.random.default_rng(0)
    obscure = [_candidate(i, int(rng.integers(100, 3_000))) for i in range(2_000)]
    known = [_candidate(5_000 + i, int(rng.integers(150_000, 600_000))) for i in range(100)]
    return obscure + known


@pytest.fixture(autouse=True)
def fifty_realistic_titles(monkeypatch):
    monkeypatch.setattr(get_settings().ranking, "plausible_titles", 50)


RATED = [_rated(i, rating=6 + i % 3) for i in range(80)]  # average 7


def test_an_obscure_fluke_does_not_beat_a_likely_pick(catalogue):
    expected = [7.0] * len(catalogue)
    expected[0], expected[-1] = 9.8, 8.5  # nobody knows the first, everybody the last
    ranks = rank_scores(RATED, catalogue, expected)
    assert np.argmax(ranks) == len(catalogue) - 1
    assert ranks[0] < 7.2  # pulled back to the user's average, not merely below


def test_expected_rating_decides_between_equally_likely_picks(catalogue):
    twins = catalogue + [_candidate(9_000 + 2 * i, 400_000) for i in range(3)]
    expected = [7.0] * len(catalogue) + [7.6, 8.8, 8.1]
    ranks = rank_scores(RATED, twins, expected)
    assert np.argsort(ranks[-3:]).tolist() == [0, 2, 1]


def test_a_good_title_loses_at_most_its_lead_over_the_average(catalogue):
    expected = np.linspace(4, 9.5, len(catalogue))
    ranks = np.array(rank_scores(RATED, catalogue, expected.tolist()))
    average = np.mean([t.user_rating for t in RATED])
    good = expected > average
    assert (ranks[good] >= average).all() and (ranks <= expected + 1e-9).all()
    assert (ranks[~good] >= expected[~good] - (average - expected[~good]) - 1e-9).all()


@pytest.mark.parametrize("expected", [4.0, 6.5, 8.0])
def test_being_an_unlikely_pick_never_helps(catalogue, expected):
    """Pulled up towards the average, titles nobody knows came first in every list of a kind
    the user dislikes, ahead of the classics."""
    ranks = rank_scores(RATED, catalogue, [expected] * len(catalogue))
    assert max(ranks[:2_000]) < min(ranks[2_000:])


def test_zero_realistic_titles_orders_by_the_expected_rating_alone(catalogue, monkeypatch):
    monkeypatch.setattr(get_settings().ranking, "plausible_titles", 0)
    assert rank_scores(RATED, catalogue[:3], [5.0, 9.0, 7.0]) == [5.0, 9.0, 7.0]


def test_more_realistic_titles_dig_deeper(catalogue, monkeypatch):
    expected = [7.0] * len(catalogue)
    expected[0] = 9.5
    familiar = rank_scores(RATED, catalogue, expected)[0]
    monkeypatch.setattr(get_settings().ranking, "plausible_titles", 2_000)
    assert rank_scores(RATED, catalogue, expected)[0] > familiar + 0.5


def test_more_titles_asked_for_than_exist_is_fine(catalogue, monkeypatch):
    monkeypatch.setattr(get_settings().ranking, "plausible_titles", 10**9)
    assert np.isfinite(rank_scores(RATED, catalogue, [8.0] * len(catalogue))).all()


def test_with_few_ratings_votes_stand_in(catalogue):
    few = RATED[:10]
    assert pick_log_odds(few, catalogue) is None
    ranks = rank_scores(few, [_candidate(0, 25_000), _candidate(1, 75_000)], [9.0, 9.0])
    average = np.mean([t.user_rating for t in few])
    assert ranks == pytest.approx([average + (9 - average) / 2, average + (9 - average) * 0.75])


def test_without_ratings_the_expected_rating_is_the_order(catalogue):
    assert rank_scores([], catalogue[:3], [5.0, 9.0, 7.0]) == [5.0, 9.0, 7.0]
    assert rank_scores(RATED, [], []) == []


@pytest.mark.parametrize(
    ("changes", "offered"),
    [
        ({}, True),
        ({"title_type": "TV Series"}, True),
        ({"title_type": "TV Mini Series"}, True),
        ({"title_type": "TV Episode"}, False),
        ({"title_type": "Short"}, False),
        ({"num_votes": 40}, False),
        ({"imdb_rating": 3.1}, False),
        ({"imdb_rating": float("nan")}, False),
        ({"year": 1950}, False),
        ({"year": 0}, False),
    ],
)
def test_only_titles_the_catalogue_would_offer_are_examples_of_a_pick(changes, offered):
    assert _eligible(_rated(0, **changes)) is offered


def test_a_genre_missing_from_the_catalogue_does_no_harm(catalogue):
    odd = [_rated(100 + i, genres=["Western"]) for i in range(60)]
    assert np.isfinite(pick_log_odds(RATED + odd, catalogue)).all()
