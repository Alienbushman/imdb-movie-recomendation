"""GET /similar/{imdb_id} for seeds in the scored DB and in the ratings CSV.

find_similar imported get_settings inside the "seed not in the DB" branch, which
made the name local to the whole function: for every seed that *was* in the
scored DB, the later get_settings() call raised UnboundLocalError and the route
answered 500.

Offline: the scored DB and the ratings CSV live in tmp_path, and the Jaccard
method is used because the leaf engine reads data/cache directly.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import app.services.pipeline as pl
from app.core.config import get_settings
from app.main import app
from app.models.schemas import CandidateTitle
from app.services import similar
from app.services.scored_store import save_scored

RATINGS_HEADER = (
    "Const,Your Rating,Date Rated,Title,Original Title,URL,Title Type,IMDb Rating,"
    "Runtime (mins),Year,Genres,Num Votes,Release Date,Directors\n"
)


def _candidate(n: int, genres: list[str]) -> CandidateTitle:
    return CandidateTitle(
        imdb_id=f"tt{n:07d}",
        title=f"Title {n}",
        original_title=f"Title {n}",
        title_type="movie",
        imdb_rating=7.0,
        year=2000,
        genres=genres,
    )


@pytest.fixture()
def client(tmp_path, monkeypatch) -> TestClient:
    settings = get_settings()
    monkeypatch.setattr(settings.data, "cache_dir", str(tmp_path / "cache"))
    monkeypatch.setattr(settings.data, "watchlist_path", str(tmp_path / "watchlist.csv"))
    monkeypatch.setattr(settings.similarity, "method", "jaccard")
    monkeypatch.setitem(pl._state, "titles", None)
    save_scored(
        [
            (_candidate(1, ["Drama"]), 8.0),
            (_candidate(2, ["Drama"]), 7.5),
            (_candidate(3, ["Comedy"]), 7.0),
        ]
    )
    return TestClient(app)


def test_seed_in_the_scored_db_is_200_not_500(client):
    res = client.get("/api/v1/similar/tt0000001")
    assert res.status_code == 200, res.text
    ids = [r["imdb_id"] for r in res.json()["results"]]
    assert ids == ["tt0000002", "tt0000003"]  # the seed is left out; same genre first


def test_seed_only_in_the_ratings_csv_is_200(client, tmp_path):
    (tmp_path / "watchlist.csv").write_text(
        RATINGS_HEADER + "tt0000009,9,2020-01-01,Rated,Rated,u,movie,7.5,100,2000,"
        "Comedy,1000,2000-01-01,D\n"
    )
    res = client.get("/api/v1/similar/tt0000009")
    assert res.status_code == 200, res.text
    assert [r["imdb_id"] for r in res.json()["results"]][0] == "tt0000003"


def test_the_trees_compare_only_titles_that_are_described(client, monkeypatch):
    """All titles without a description end up in the same leaves, whatever their genre."""
    monkeypatch.setattr(get_settings().similarity, "method", "leaves")
    monkeypatch.setattr(similar, "load_title_traits", lambda: {"tt0000001": ()})
    monkeypatch.setattr(
        "app.services.leaf_similarity.find_similar_by_leaves",
        lambda _id, top_n: [("tt0000003", 0.9), ("tt0000002", 0.1), ("tt0000001", 0.1)],
    )

    def nearest(seed: str) -> str:
        return client.get(f"/api/v1/similar/{seed}").json()["results"][0]["imdb_id"]

    assert nearest("tt0000001") == "tt0000003"  # described: the trees decide
    assert nearest("tt0000002") == "tt0000001"  # not described: the one of the same genre


def test_unknown_seed_is_404(client):
    assert client.get("/api/v1/similar/tt0000099").status_code == 404
