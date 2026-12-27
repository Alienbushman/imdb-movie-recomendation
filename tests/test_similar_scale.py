"""GET /similar/{imdb_id}: one scale for all titles, whatever the filters leave.

The trees of the model and the comparison of genres and people give different numbers, and both used
to go into one list as they were. The page asked the trees for the best titles of the whole index,
as many as the filter had left, but most of those the filter had dropped. So most titles in the list
were compared by genres and people, and one that the trees put last could come first.
"""

import numpy as np
import pytest
from fastapi.testclient import TestClient

import app.services.pipeline as pl
from app.core.config import get_settings
from app.main import app
from app.models.schemas import CandidateTitle
from app.services import leaf_similarity, similar
from app.services.scored_store import save_scored

SEED = "tt1"
POPULAR = {"min_vote_count": 1000}  # what the page always sends

# By genres and people a title of the seed's year is 0.55 like it with the same genre, 0.15 without.
SAME, OTHER = ["Crime"], ["Music"]


def _title(imdb_id: str, genres: list[str], votes: int = 5000, year: int = 2000) -> CandidateTitle:
    return CandidateTitle(
        imdb_id=imdb_id,
        title=imdb_id,
        original_title=imdb_id,
        title_type="movie",
        imdb_rating=7.0,
        year=year,
        genres=genres,
        num_votes=votes,
    )


@pytest.fixture
def similar_to_seed(tmp_path, monkeypatch):
    """similar_to_seed(titles, trees, ...) returns the page's (id, similarity) pairs.

    ``trees`` holds the titles in the index, with the part of their leaves they share with the seed.
    """
    settings = get_settings()
    monkeypatch.setattr(settings.data, "cache_dir", str(tmp_path / "cache"))
    monkeypatch.setattr(settings.similarity, "method", "leaves")
    monkeypatch.setitem(pl._state, "titles", None)

    def ask(titles, trees, undescribed=(), **query):
        save_scored([(t, 7.0) for t in [_title(SEED, SAME), *titles]])
        described = {i: () for i in [SEED, *(t.imdb_id for t in titles)] if i not in undescribed}
        monkeypatch.setattr(similar, "load_title_traits", lambda: described)
        shares = {SEED: 1.0, **trees}
        leaves = [[int(tree >= round(20 * s)) for tree in range(20)] for s in shares.values()]
        index = {"ids": np.array(list(shares), dtype=object), "leaves": np.array(leaves)}
        monkeypatch.setattr(leaf_similarity, "_get_cache", lambda: index if trees else None)
        res = TestClient(app).get(f"/api/v1/similar/{SEED}", params=query)
        assert res.status_code == 200, res.text
        return [(r["imdb_id"], r["similarity_score"]) for r in res.json()["results"]]

    return ask


def test_a_filter_does_not_change_how_similar_a_title_is(similar_to_seed):
    """The filter drops the five that the trees put first."""
    unknown = [_title(f"tt9{n}", OTHER, votes=10) for n in range(5)]
    titles = [_title("tt_far", SAME), _title("tt_close", OTHER), *unknown]
    trees = {"tt_far": 0.1, "tt_close": 0.6, **{t.imdb_id: 0.9 for t in unknown}}
    assert similar_to_seed(titles, trees)[-2:] == [("tt_close", 0.6), ("tt_far", 0.1)]
    assert similar_to_seed(titles, trees, **POPULAR) == [("tt_close", 0.6), ("tt_far", 0.1)]


@pytest.mark.parametrize(
    ("trees_say", "undescribed"),
    [
        pytest.param({}, (), id="new since the index was built"),
        pytest.param({"tt_same": 0.0, "tt_old": 0.95}, ("tt_same", "tt_old"), id="not described"),
    ],
)
def test_after_the_closest_titles_genres_and_people_decide(
    similar_to_seed, monkeypatch, trees_say, undescribed
):
    """The trees do not know titles that are new, and cannot judge those without a description."""
    monkeypatch.setattr(similar, "_CLOSEST", 2)
    titles = [
        _title("tt_old", OTHER, year=1950),
        _title("tt_third", OTHER),
        _title("tt_same", SAME),
        _title("tt_second", OTHER, votes=10),
        _title("tt_first", OTHER, votes=10),
    ]
    trees = {"tt_first": 0.9, "tt_second": 0.6, "tt_third": 0.5, **trees_say}
    closest = [("tt_first", 0.9), ("tt_second", 0.6)]
    others = [("tt_same", 0.33), ("tt_third", 0.09), ("tt_old", 0.03)]  # 0.6 x 0.55, 0.15, 0.05
    assert similar_to_seed(titles, trees, undescribed) == closest + others
    assert similar_to_seed(titles, trees, undescribed, **POPULAR) == others


def test_without_a_model_genres_and_people_decide(similar_to_seed):
    titles = [_title("tt_other", OTHER), _title("tt_same", SAME)]
    assert similar_to_seed(titles, {}) == [("tt_same", 0.55), ("tt_other", 0.15)]
