"""A run's results replace the previous ones in one step (scored_store.replacing_database).

Saving in place locked the database for a minute or more. Every list answered 409 "nothing has been
generated yet" until it was done, and a run that failed on the way left a mixture behind.
"""

import gzip
import os
import shutil
import sqlite3
from contextlib import closing

import pytest

from app.core.config import get_settings
from app.models.schemas import CandidateTitle, RatedTitle, RecommendationResponse
from app.services import implicit_signals, leaf_similarity, model, pipeline
from app.services import scored_store as store


def _candidate(imdb_id: str, title: str | None = None, **changes) -> CandidateTitle:
    fields = dict(
        imdb_id=imdb_id,
        title=title or imdb_id,
        original_title=title or imdb_id,
        title_type="movie",
        genres=["Drama"],
        imdb_rating=7.5,
        num_votes=100_000,
        year=2010,
        runtime_mins=100,
    )
    return CandidateTitle(**{**fields, **changes})


def _rated(imdb_id: str) -> RatedTitle:
    return RatedTitle(
        imdb_id=imdb_id,
        title=imdb_id,
        original_title=imdb_id,
        title_type="Movie",
        user_rating=8,
        date_rated="2026-01-01",
        imdb_rating=7.0,
        runtime_mins=100,
        year=2000,
        genres=["Drama"],
        num_votes=1000,
        release_date="2000-01-01",
        directors=[],
        url="",
    )


def _listed() -> list[str]:
    """What visitors get to read."""
    found = store.query_candidates(None, None, False, 50, set(), 0.0)
    return [candidate.imdb_id for candidate, _ in found]


def _people(*rows: tuple[str, str, str]) -> tuple[list[dict], list[dict]]:
    """(title, role, name) triples as write_people takes them."""
    people = [{"name_id": name.lower(), "name": name} for name in {n for _, _, n in rows}]
    links = [{"imdb_id": i, "name_id": n.lower(), "role": role} for i, role, n in rows]
    return people, links


@pytest.fixture
def db(tmp_path, monkeypatch):
    """A live database that holds the results of a first run."""
    path = tmp_path / "cache" / "scored_candidates.db"
    monkeypatch.setattr(get_settings().data, "cache_dir", str(path.parent))
    with store.replacing_database() as new:
        store.save_scored([(_candidate("tt_old"), 8.0)], new)
        store.write_rated_titles([_rated("tt_rated")], new)
        store.write_people(*_people(("tt_old", "actor", "Ann Old")), new)
    return path


def _refuse(src, dst):
    """os.replace on Windows, for a file that somebody has open."""
    raise PermissionError(13, "The process cannot access the file")


def _leftovers(db) -> list[str]:
    return sorted(p.name for p in db.parent.iterdir() if p != db)


def test_the_first_run_needs_no_database(db):
    assert store.has_scored_results()
    assert _listed() == ["tt_old"]
    assert _leftovers(db) == []


def test_the_old_lists_are_readable_until_the_new_ones_are_complete(db):
    with store.replacing_database() as new:
        store.save_scored([(_candidate("tt_new"), 9.0)], new)
        with closing(sqlite3.connect(new)) as writing:  # still in the middle of it
            writing.execute("DELETE FROM people")
            assert store.has_scored_results()
            assert _listed() == ["tt_old"]
            assert store.search_people("Ann")[0]["name"] == "Ann Old"
            writing.rollback()
    assert _listed() == ["tt_new"]
    assert _leftovers(db) == []


def test_a_failed_run_changes_nothing(db):
    with pytest.raises(RuntimeError), store.replacing_database() as new:
        store.save_scored([(_candidate("tt_new"), 9.0)], new)
        raise RuntimeError("out of memory")
    assert _listed() == ["tt_old"]
    assert store.get_person("ann old") is not None
    assert _leftovers(db) == []


def test_people_of_titles_that_left_are_gone(db):
    with store.replacing_database() as new:
        store.save_scored([(_candidate("tt_new"), 9.0)], new)
        store.write_people(*_people(("tt_new", "actor", "Bea New")), new)
    assert store.search_people("Ann") == []
    assert store.search_people("Bea")[0]["title_count"] == 1


def test_names_of_titles_that_left_are_kept_and_new_names_win(db):
    with store.replacing_database() as new:
        store.save_scored([(_candidate("tt_old", "Old Name"), 8.0), (_candidate("tt_2"), 7.0)], new)
    with store.replacing_database() as new:
        store.save_scored([(_candidate("tt_2", "Corrected Name"), 7.0)], new)
    names = store.get_titles_from_lookup(["tt_old", "tt_2"])
    assert {i: row["title"] for i, row in names.items()} == {
        "tt_old": "Old Name",
        "tt_2": "Corrected Name",
    }


@pytest.mark.parametrize("held_open", [False, True])
def test_a_database_that_cannot_be_replaced_is_copied_into(db, monkeypatch, held_open):
    monkeypatch.setattr(store.os, "replace", _refuse)
    with closing(sqlite3.connect(db)) as reader:
        if held_open:
            reader.execute("SELECT COUNT(*) FROM scored_candidates").fetchone()
        with store.replacing_database() as new:
            store.save_scored([(_candidate("tt_new"), 9.0)], new)
        assert _listed() == ["tt_new"]
        # A connection from before sees the new results too: it is the same file.
        assert reader.execute("SELECT imdb_id FROM scored_candidates").fetchall() == [("tt_new",)]
    assert _leftovers(db) == []


def test_a_run_gives_up_on_a_database_that_stays_locked(db, monkeypatch):
    connect = store._connect

    def impatient(path=None):
        conn = connect(path)
        conn.execute("PRAGMA busy_timeout=50")
        return conn

    monkeypatch.setattr(store, "_connect", impatient)
    monkeypatch.setattr(store.os, "replace", _refuse)
    with closing(sqlite3.connect(db)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM scored_candidates").fetchone()
        with pytest.raises(sqlite3.OperationalError), store.replacing_database() as new:
            store.save_scored([(_candidate("tt_new"), 9.0)], new)
    assert _listed() == ["tt_old"]
    assert _leftovers(db) == []


def test_a_full_disk_while_names_are_carried_over_changes_nothing(db, monkeypatch):
    with store.replacing_database() as new:
        store.save_scored([(_candidate(f"tt_old{n}", "x" * 500), 8.0) for n in range(300)], new)
    connect = store._connect

    def full(path=None):
        conn = connect(path)
        if path is not None:
            conn.execute("PRAGMA max_page_count=1")  # may not grow any more
        return conn

    with pytest.raises(sqlite3.OperationalError), store.replacing_database() as new:
        store.save_scored([(_candidate("tt_new"), 9.0)], new)
        monkeypatch.setattr(store, "_connect", full)
    assert "tt_new" not in _listed()
    assert len(store.get_titles_from_lookup([f"tt_old{n}" for n in range(300)])) == 300
    assert _leftovers(db) == []


def test_what_a_killed_process_left_does_not_get_into_the_new_database(db, tmp_path, monkeypatch):
    """A half-finished write leaves a journal, which SQLite applies to the file next to it."""
    old = [(_candidate(f"tt_old{n}", "x" * 500), 8.0) for n in range(300)]
    with store.replacing_database() as new:
        store.save_scored(old, new)
    killed = tmp_path / "killed"
    killed.mkdir()
    with closing(sqlite3.connect(db)) as writing:
        writing.execute("PRAGMA cache_size=1")  # so it reaches the disk before the commit
        writing.execute("UPDATE title_lookup SET title = 'half-written'")
        for name in (db.name, f"{db.name}-journal"):
            shutil.copy(db.parent / name, killed / name)
        writing.rollback()

    monkeypatch.setattr(get_settings().data, "cache_dir", str(killed))
    with store.replacing_database() as new:
        store.save_scored([(_candidate("tt_new"), 9.0)], new)
    assert _listed() == ["tt_new"]
    assert [p.name for p in killed.iterdir()] == [db.name]
    with closing(sqlite3.connect(killed / db.name)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        # The half-finished write was undone before the names were carried over.
        names = {title for (title,) in conn.execute("SELECT title FROM title_lookup")}
        assert names == {"tt_old", "tt_new", "x" * 500}


def test_the_file_of_a_killed_run_is_removed_but_not_one_in_use(db):
    killed, in_use = (db.with_name(f"{db.name}.{run}.tmp") for run in ("a", "b"))
    for path in (killed, in_use):
        path.write_bytes(b"half a database")
    os.utime(killed, (0, 0))
    with store.replacing_database() as new:
        store.save_scored([(_candidate("tt_new"), 9.0)], new)
    assert _leftovers(db) == [in_use.name]


def test_a_lookup_that_a_run_overtakes_still_answers(db, monkeypatch):
    """Resolving names reads a big file, and the database may be another one afterwards."""

    def overtaken(imdb_ids):
        with store.replacing_database() as new:
            store.save_scored([(_candidate("tt_new"), 9.0)], new)
        return [
            {"imdb_id": i, "title": "T", "year": 1, "title_type": "movie", "genres": []}
            for i in imdb_ids
        ]

    monkeypatch.setattr(store, "_resolve_from_basics", overtaken)
    names = store.get_titles_from_lookup(["tt_old", "tt_elsewhere"])
    assert sorted(names) == ["tt_elsewhere", "tt_old"]
    assert _listed() == ["tt_new"]
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)


# --- a whole run ---------------------------------------------------------------------------


@pytest.fixture
def run(db, monkeypatch):
    """run(...) executes a forced run whose data and model are made up."""
    monkeypatch.setattr(pipeline, "_state", dict(pipeline._state))
    monkeypatch.setattr(pipeline, "_claim_run_slot", lambda heavy: None)
    monkeypatch.setattr(pipeline, "_release_run_slot", lambda error: None)
    monkeypatch.setattr(pipeline, "load_watchlist", lambda *a, **k: [_rated("tt_rated")])
    monkeypatch.setattr(pipeline, "get_dismissed_ids", lambda: set())
    monkeypatch.setattr(pipeline, "load_taste_model", lambda: ("model", [], None))
    monkeypatch.setattr(pipeline, "load_model_bundle", lambda: {})
    monkeypatch.setattr(pipeline, "taste_model_needs_retraining", lambda bundle: False)
    monkeypatch.setattr(pipeline, "train_taste_model", lambda *a, **k: ("new model", 0.5, [], None))
    monkeypatch.setattr(implicit_signals, "build_implicit_training_rows", lambda taste: [])
    new = _candidate("tt_new", actors=["Bea New"])
    monkeypatch.setattr(
        pipeline,
        "load_candidates_from_datasets",
        lambda excluded: (
            [new],
            {"tt_rated": ["Cy Rated", "Cy Rated"]},
            {"tt_rated": ["Wes"], "tt_dismissed": ["Wes"]},
            {},
            {},
        ),
    )
    monkeypatch.setattr(
        pipeline,
        "build_recommendations",
        lambda *a, **k: (RecommendationResponse(), [(new, None, 9.0)], {}),
    )
    model_file, index = db.parent.parent / "taste_model.pkl", db.parent / "leaf_indices.npz"
    model_file.write_bytes(b"the old model")
    index.write_bytes(b"made with the old model")
    os.utime(model_file, (1000, 1000))
    os.utime(index, (2000, 2000))
    monkeypatch.setattr(model, "MODEL_PATH", model_file)
    monkeypatch.setattr(leaf_similarity, "_CACHE_PATH", index)
    monkeypatch.setattr(leaf_similarity, "_cache", {"ids": ["tt_old"]})
    return lambda retrain=False: pipeline.run_pipeline(force=True, retrain=retrain)


@pytest.mark.parametrize("retrain", [False, True])
def test_a_run_replaces_everything_at_once(db, run, monkeypatch, retrain):
    seen = []
    write_people = store.write_people

    def watched(*args):
        seen.append((_listed(), store.has_scored_results(), leaf_similarity._cache is not None))
        write_people(*args)

    monkeypatch.setattr(store, "write_people", watched)
    run(retrain)
    assert seen == [(["tt_old"], True, True)]
    assert _listed() == ["tt_new"]
    # The index behind Find similar goes with the model it was made with.
    assert (leaf_similarity._cache is None) == retrain
    assert ("leaf_indices.npz" in _leftovers(db)) != retrain
    assert store.load_crew(["tt_rated", "tt_new"]) == {
        "actor": {"tt_new": ["Bea New"], "tt_rated": ["Cy Rated"]},
        "writer": {"tt_rated": ["Wes"]},
    }


def test_the_index_goes_with_the_run_after_one_that_trained_and_failed(db, run, monkeypatch):
    with monkeypatch.context() as failing:
        failing.setattr(pipeline, "build_recommendations", lambda *a, **k: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            run(retrain=True)
    assert leaf_similarity._cache is not None  # it still fits the lists that visitors get
    os.utime(model.MODEL_PATH, (3000, 3000))  # training has replaced the file
    run()
    assert leaf_similarity._cache is None


def test_new_lists_get_the_new_model_before_the_index_is_dropped(db, run, monkeypatch):
    """Dropping it waits for a request that is building one, which can take a minute."""
    seen = []
    monkeypatch.setattr(
        leaf_similarity,
        "invalidate_leaf_cache",
        lambda: seen.append((_listed(), pipeline._state["model"])),
    )
    run(retrain=True)
    assert seen == [(["tt_new"], "new model")]


def test_a_run_keeps_the_names_it_does_not_know(db, run, monkeypatch):
    """The ratings have named nobody for a series so far, and may mean its creators if they do.
    The other people need IMDb's files."""
    film = _rated("tt_rated").model_copy(update={"directors": ["Di"]})
    series = _rated("tt_series").model_copy(update={"title_type": "TV Series"})
    created = series.model_copy(update={"imdb_id": "tt_created", "directors": ["Creator"]})
    ratings = [film, series, created]
    monkeypatch.setattr(pipeline, "load_watchlist", lambda *a, **k: ratings)
    roles = ("director", "writer", "actor", "composer")
    stored = [(t.imdb_id, role, f"Old {role}") for t in ratings for role in roles]
    store.write_people(*_people(*stored))
    run()
    both = {role: {i: [f"Old {role}"] for i in ("tt_series", "tt_created")} for role in roles}
    assert store.load_crew([t.imdb_id for t in ratings]) == {
        "director": {
            "tt_rated": ["Di"],
            "tt_series": ["Old director"],
            "tt_created": ["Creator", "Old director"],
        },
        "writer": {"tt_rated": ["Wes"], **both["writer"]},
        "actor": {"tt_rated": ["Cy Rated"], **both["actor"]},
        "composer": {"tt_rated": ["Old composer"], **both["composer"]},
    }
    # The profile and the reasons on the cards go by the ratings alone, before and after a restart.
    assert pipeline._state["titles"] == ratings
    assert [t.directors for t in store.load_rated_titles()] == [["Di"], [], ["Creator"]]


def test_a_run_with_the_catalogue_from_its_cache(db, run, monkeypatch, tmp_path):
    """It reads the cast of rated titles from IMDb's files. Their writers are the stored ones."""
    cached = ([_candidate("tt_new")], None, None, None, None)
    monkeypatch.setattr(pipeline, "load_candidates_from_datasets", lambda excluded: cached)
    files = {
        "title_principals": "tconst\tordering\tnconst\tcategory\ntt_rated\t1\tnm1\tactor\n",
        "name_basics": "nconst\tprimaryName\nnm1\tCy Rated\n",
    }
    for name, content in files.items():
        path = tmp_path / f"{name}.tsv.gz"
        path.write_bytes(gzip.compress(content.encode()))
        monkeypatch.setattr(get_settings().imdb_datasets, name, str(path))
    store.write_people(*_people(("tt_rated", "actor", "Al Gone"), ("tt_rated", "writer", "Wes")))
    run()
    assert store.load_crew(["tt_rated"]) == {
        "actor": {"tt_rated": ["Cy Rated"]},
        "writer": {"tt_rated": ["Wes"]},
    }


def test_a_list_request_does_not_bring_back_the_ratings_of_the_run_before(db, run, monkeypatch):
    load, old = store.load_rated_titles, store.load_rated_titles()

    def overtaken():
        monkeypatch.setattr(store, "load_rated_titles", load)
        run()
        return old

    monkeypatch.setattr(model, "get_feature_importances", lambda *a: {})
    monkeypatch.setattr(model, "load_model_bundle", lambda: None)
    monkeypatch.setattr(store, "load_rated_titles", overtaken)
    monkeypatch.setattr(pipeline, "load_watchlist", lambda *a, **k: [_rated("tt_just_rated")])
    pipeline._state["titles"] = None  # after a restart
    pipeline.get_recommendations_from_db()
    assert [t.imdb_id for t in pipeline._state["titles"]] == ["tt_just_rated"]


@pytest.mark.parametrize("after", ["a restart", "a run without training"])
def test_the_lists_still_tell_how_far_off_the_saved_model_was(db, run, monkeypatch, after):
    monkeypatch.setattr(model, "get_feature_importances", lambda *a: {})
    monkeypatch.setattr(model, "load_model_bundle", lambda: {"metrics": {"mae": 1.1174}})
    run()
    if after == "a restart":
        pipeline._state.update(dict.fromkeys(pipeline._state))
    assert pipeline.get_recommendations_from_db().model_accuracy == 1.117


def test_a_run_that_fails_while_saving_keeps_the_old_results(db, run, monkeypatch):
    def full(*args):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(store, "write_people", full)
    with pytest.raises(sqlite3.OperationalError):
        run()
    assert _listed() == ["tt_old"]
    assert leaf_similarity._cache is not None
    assert _leftovers(db) == ["last_run.json", "leaf_indices.npz", "seen_ids.json"]
