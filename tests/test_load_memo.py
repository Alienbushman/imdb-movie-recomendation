"""Memoised loads: the model bundle and the /profile crew lookup.

load_model_bundle() used to unpickle the model and its SHAP explainer on every
call (POST /recommendations/filter calls it per request); GET /profile used to
stream title.principals and name.basics (about 1 GB of gzip) per request. Both
now load once per change of the files (or of the rated IDs) they depend on.
"""

from __future__ import annotations

import gzip
import os
import pickle

import pytest
from fastapi.testclient import TestClient

import app.services.candidates as cand
import app.services.model as model_mod
import app.services.pipeline as pl
import app.services.profile as prof_mod
from app.core.config import get_settings
from app.main import app


def _bump_mtime(path, seconds: int = 2) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + seconds * 10**9))


# ---------------------------------------------------------------------------
# load_model_bundle
# ---------------------------------------------------------------------------


@pytest.fixture()
def model_path(tmp_path, monkeypatch):
    path = tmp_path / "taste_model.pkl"
    monkeypatch.setattr(model_mod, "MODEL_PATH", path)
    monkeypatch.setattr(model_mod, "_bundle_memo", None)
    return path


def _write_bundle(path, version: str) -> None:
    path.write_bytes(pickle.dumps({"model": version, "feature_names": []}))


def test_model_bundle_is_unpickled_once_per_file_version(model_path, monkeypatch):
    loads = []
    real_load = pickle.load

    def counting_load(f):
        loads.append(1)
        return real_load(f)

    monkeypatch.setattr(model_mod.pickle, "load", counting_load)
    assert model_mod.load_model_bundle() is None
    _write_bundle(model_path, "v1")
    first = model_mod.load_model_bundle()
    assert first["model"] == "v1"
    assert model_mod.load_model_bundle() is first
    assert len(loads) == 1
    _write_bundle(model_path, "v2")  # a retrain rewrites the file
    _bump_mtime(model_path)
    assert model_mod.load_model_bundle()["model"] == "v2"
    assert len(loads) == 2


def test_rewrite_that_keeps_mtime_and_size_is_not_noticed(model_path):
    # The memo key is (path, mtime, size): documents the trade-off.
    _write_bundle(model_path, "v1")
    st = model_path.stat()
    assert model_mod.load_model_bundle()["model"] == "v1"
    _write_bundle(model_path, "v2")
    os.utime(model_path, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert model_mod.load_model_bundle()["model"] == "v1"


def test_deleted_model_drops_the_memo(model_path):
    _write_bundle(model_path, "v1")
    assert model_mod.load_model_bundle() is not None
    model_path.unlink()
    assert model_mod.load_model_bundle() is None
    assert model_mod._bundle_memo is None


# ---------------------------------------------------------------------------
# The /profile crew lookup
# ---------------------------------------------------------------------------


@pytest.fixture()
def crew_files(tmp_path, monkeypatch):
    principals, names = tmp_path / "title.principals.tsv.gz", tmp_path / "name.basics.tsv.gz"
    with gzip.open(principals, "wt", encoding="utf-8") as f:
        f.write("tconst\tordering\tnconst\tcategory\tjob\tcharacters\n")
        f.write("tt0000001\t1\tnm0000001\tactor\t\\N\t\\N\n")
        f.write("tt0000002\t1\tnm0000002\tcomposer\t\\N\t\\N\n")
    with gzip.open(names, "wt", encoding="utf-8") as f:
        f.write("nconst\tprimaryName\nnm0000001\tActor One\nnm0000002\tComposer Two\n")
    datasets = get_settings().imdb_datasets
    monkeypatch.setattr(datasets, "title_principals", str(principals))
    monkeypatch.setattr(datasets, "name_basics", str(names))
    monkeypatch.setattr(cand, "_crew_memo", None)
    return principals, names


@pytest.fixture()
def crew_loads(monkeypatch):
    calls: list[list[str]] = []
    real = cand.load_crew_for_rated_titles

    def counting(rated_ids):
        calls.append(sorted(rated_ids))
        return real(rated_ids)

    monkeypatch.setattr(cand, "load_crew_for_rated_titles", counting)
    return calls


def test_crew_is_loaded_once_per_ratings_or_dataset_change(crew_files, crew_loads):
    principals, names = crew_files
    first = cand.load_crew_for_rated_titles_cached(["tt0000001", "tt0000002"])
    assert first[0] == {"tt0000001": ["Actor One"]}
    assert cand.load_crew_for_rated_titles_cached(["tt0000002", "tt0000001"]) is first
    assert len(crew_loads) == 1
    cand.load_crew_for_rated_titles_cached(["tt0000001"])  # the ratings changed
    assert len(crew_loads) == 2
    _bump_mtime(names)  # a dataset refresh
    cand.load_crew_for_rated_titles_cached(["tt0000001"])
    assert len(crew_loads) == 3


def test_a_failed_crew_load_is_not_retried_per_request(crew_files, monkeypatch):
    calls = []

    def broken(rated_ids):
        calls.append(1)
        raise OSError("truncated gzip")

    monkeypatch.setattr(cand, "load_crew_for_rated_titles", broken)
    for _ in range(3):
        assert cand.load_crew_for_rated_titles_cached(["tt0000001"]) == (None, None, None)
    assert len(calls) == 1
    _bump_mtime(crew_files[0])  # a fixed file is picked up
    cand.load_crew_for_rated_titles_cached(["tt0000001"])
    assert len(calls) == 2


def test_crew_is_not_read_while_datasets_download(crew_files, crew_loads, monkeypatch):
    monkeypatch.setattr(cand, "_datasets_downloading", True)
    assert cand.load_crew_for_rated_titles_cached(["tt0000001"]) == (None, None, None)
    assert crew_loads == []
    monkeypatch.setattr(cand, "_datasets_downloading", False)
    assert cand.load_crew_for_rated_titles_cached(["tt0000001"])[0] == {"tt0000001": ["Actor One"]}


def test_profile_get_streams_the_crew_once(tmp_path, monkeypatch, crew_files, crew_loads):
    ratings = tmp_path / "watchlist.csv"
    ratings.write_text(
        "Const,Your Rating,Date Rated,Title,Original Title,URL,Title Type,IMDb Rating,"
        "Runtime (mins),Year,Genres,Num Votes,Release Date,Directors\n"
        "tt0000001,8,2020-01-01,T1,T1,u,movie,7.5,100,2000,Drama,1000,2000-01-01,D\n"
    )
    settings = get_settings()
    monkeypatch.setattr(settings.data, "watchlist_path", str(ratings))
    monkeypatch.setattr(settings.data, "cache_dir", str(tmp_path / "cache"))
    monkeypatch.setitem(pl._state, "titles", None)
    monkeypatch.setattr(prof_mod, "load_model_bundle", lambda: None)
    client = TestClient(app)
    for _ in range(3):
        res = client.get("/api/v1/profile")
        assert res.status_code == 200
        assert res.json()["rated_count"] == 1
    assert crew_loads == [["tt0000001"]]
