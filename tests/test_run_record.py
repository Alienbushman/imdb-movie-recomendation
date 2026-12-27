"""What /status says about a run after a restart, a failure or a success (run_record).

A run lives in memory. When the server restarted in the middle of one, because of a deployment or
because it ran out of memory, nothing was left of it, and the page called it a finished run.
"""

import json
import logging
import time

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import app
from app.models.schemas import CandidateTitle, RecommendationResponse
from app.services import implicit_signals, ingest, leaf_similarity, pipeline, run_record, scrape

FILM = CandidateTitle(
    imdb_id="tt0000001",
    title="A Film",
    original_title="A Film",
    title_type="movie",
    genres=["Drama"],
    imdb_rating=7.5,
    num_votes=100_000,
    year=2010,
    runtime_mins=100,
)
USER = "ur0000001"
OTHER_NUMBER = "p.madeup00number00of00a00user"


@pytest.fixture(autouse=True)
def record(tmp_path, monkeypatch):
    """The file with the record, on a server that has just started for the first time."""
    monkeypatch.setenv("IMDB_RETRAIN_COOLDOWN_S", "0")
    monkeypatch.setattr(get_settings().data, "cache_dir", str(tmp_path / "cache"))
    monkeypatch.setattr(get_settings().data, "watchlist_path", str(tmp_path / "watchlist.csv"))
    monkeypatch.setattr(pipeline, "_progress", dict(pipeline._progress))
    monkeypatch.setattr(pipeline, "_last_heavy_start", None)
    _restart(monkeypatch)
    return tmp_path / "cache" / "last_run.json"


def _restart(monkeypatch):
    """A new process knows nothing except what is on disk."""
    monkeypatch.setattr(run_record, "_current", None)
    monkeypatch.setattr(pipeline, "_state", dict.fromkeys(pipeline._state))
    pipeline._progress.update({key: None for key in pipeline._progress} | {"running": False})


@pytest.fixture
def run(monkeypatch):
    """Do a run whose steps are stand-ins."""
    monkeypatch.setattr(pipeline, "load_watchlist", lambda **_k: [])
    monkeypatch.setattr(pipeline, "fetch_imdb_ratings_csv", lambda url: "")
    monkeypatch.setattr(pipeline, "save_ratings_csv", lambda *_a: None)
    monkeypatch.setattr(pipeline, "get_dismissed_ids", set)
    monkeypatch.setattr(
        pipeline, "load_candidates_from_datasets", lambda _excluded: ([FILM], {}, {}, {}, {})
    )
    monkeypatch.setattr(pipeline, "load_taste_model", lambda: ("model", [], None))
    monkeypatch.setattr(pipeline, "load_model_bundle", lambda: {})
    monkeypatch.setattr(pipeline, "taste_model_needs_retraining", lambda _bundle: False)
    monkeypatch.setattr(pipeline, "train_taste_model", lambda *_a, **_k: ("new", 0.5, [], None))
    monkeypatch.setattr(implicit_signals, "build_implicit_training_rows", lambda _taste: [])
    monkeypatch.setattr(
        pipeline,
        "build_recommendations",
        lambda *_a, **_k: (RecommendationResponse(), [(FILM, None, 9.0)], {}),
    )
    monkeypatch.setattr(leaf_similarity, "index_is_older_than_model", lambda: False)
    monkeypatch.setattr(leaf_similarity, "invalidate_leaf_cache", lambda: None)
    return pipeline.run_pipeline


def _status() -> dict:
    return TestClient(app).get("/api/v1/status").json()


def _fails(*_a, **_k):
    raise RuntimeError("Out of disk space.")


class _KilledError(BaseException):
    """Stands for the end of the process: nothing after it is executed."""


def _cut_off(monkeypatch, run, step: str, **how):
    """The server is killed while the run is in this step, and starts again."""

    def killed(*_a, **_k):
        raise _KilledError

    with monkeypatch.context() as dying:
        dying.setattr(pipeline, step, killed)
        dying.setattr(pipeline, "_release_run_slot", lambda _error: None)
        with pytest.raises(_KilledError):
            run(**how)
    _restart(monkeypatch)


def test_a_server_without_any_run_reports_none(record):
    status = _status()
    assert (status["last_run"], status["unfinished_run"]) == (None, None)
    assert not record.exists()


@pytest.mark.parametrize(
    ("how", "result"), [({"retrain": True}, "trained"), ({"force": True}, "scored")]
)
def test_a_complete_run_is_known_after_a_restart(run, monkeypatch, how, result):
    run(**how)
    status = _status()
    assert status["pipeline_result"] == result
    assert status["last_run"] > status["pipeline_started_at"]
    assert status["unfinished_run"] is None

    _restart(monkeypatch)
    after = _status()
    assert after["last_run"] == status["last_run"]
    assert (after["unfinished_run"], after["pipeline_result"]) == (None, None)


def test_a_model_that_has_to_be_replaced_counts_as_trained(run, monkeypatch):
    monkeypatch.setattr(pipeline, "taste_model_needs_retraining", lambda _bundle: True)
    run(force=True)
    assert _status()["pipeline_result"] == "trained"


def test_a_run_answered_with_the_old_results_is_not_recorded(run, record, monkeypatch):
    run(force=True)
    before = record.read_bytes()
    monkeypatch.setattr(pipeline, "get_recommendations_from_db", lambda **_k: None)
    run()
    assert _status()["pipeline_result"] == "unchanged"
    assert record.read_bytes() == before

    monkeypatch.setattr(pipeline, "get_recommendations_from_db", _fails)
    with pytest.raises(RuntimeError):
        run()
    assert (_status()["pipeline_result"], _status()["pipeline_error"]) == (
        None,
        "Out of disk space.",
    )
    assert record.read_bytes() == before


@pytest.mark.parametrize(
    ("step", "number", "label"),
    [
        ("load_watchlist", 1, "Loading your watchlist…"),
        ("load_candidates_from_datasets", 2, "Loading candidates from IMDB datasets…"),
        ("train_taste_model", 3, "Training taste model…"),
        ("build_recommendations", 4, "Scoring and ranking titles…"),
    ],
)
def test_a_restart_in_the_middle_leaves_a_trace(run, monkeypatch, step, number, label):
    run(force=True)
    completed = _status()["last_run"]
    _cut_off(monkeypatch, run, step, retrain=True)

    status = _status()
    assert status["pipeline_running"] is False
    assert (status["pipeline_error"], status["pipeline_started_at"]) == (None, None)
    assert status["last_run"] == completed  # the lists are still those of that run
    unfinished = status["unfinished_run"]
    assert unfinished.pop("started_at") > completed
    assert unfinished == {"retrain": True, "step": number, "step_label": label, "error": None}

    run(retrain=True)
    assert _status()["unfinished_run"] is None


def test_a_restart_while_tidying_up_after_the_new_lists_is_no_failure(run, monkeypatch):
    def killed():
        raise _KilledError

    monkeypatch.setattr(leaf_similarity, "invalidate_leaf_cache", killed)
    monkeypatch.setattr(pipeline, "_release_run_slot", lambda _error: None)
    with pytest.raises(_KilledError):
        run(retrain=True)
    _restart(monkeypatch)
    assert _status()["last_run"] is not None
    assert _status()["unfinished_run"] is None


def test_a_run_that_is_still_going_on_is_not_unfinished(run, monkeypatch):
    seen = []
    scored = pipeline.build_recommendations

    def watched(*args, **kwargs):
        seen.append(_status())
        return scored(*args, **kwargs)

    monkeypatch.setattr(pipeline, "build_recommendations", watched)
    run(force=True)
    assert [(s["pipeline_running"], s["unfinished_run"]) for s in seen] == [(True, None)]


def test_a_failed_run_is_known_after_a_restart_too(run, monkeypatch):
    with monkeypatch.context() as failing:
        failing.setattr(pipeline, "build_recommendations", _fails)
        with pytest.raises(RuntimeError):
            run(force=True)
    status = _status()
    assert (status["pipeline_error"], status["pipeline_result"]) == ("Out of disk space.", None)
    assert status["unfinished_run"]["error"] == "Out of disk space."

    _restart(monkeypatch)
    after = _status()
    assert after["pipeline_error"] is None
    assert after["unfinished_run"] == status["unfinished_run"]


@pytest.mark.parametrize("route", ["", "/start"])
def test_an_address_without_a_user_starts_no_run(run, record, monkeypatch, route):
    """A typing error must not cost everybody the wait between two heavy runs."""
    monkeypatch.setenv("IMDB_RETRAIN_COOLDOWN_S", "900")
    before = _status()
    entered = {"imdb_url": "https://www.imdb.com/title/tt0000001/"}
    answer = TestClient(app).post(f"/api/v1/recommendations{route}", params=entered)
    assert answer.status_code == 400
    assert answer.json()["detail"] == (
        "No valid IMDB user ID found in: 'https://www.imdb.com/title/tt0000001/'. Expected an "
        "address such as https://www.imdb.com/user/ur.../ratings/ or "
        "https://www.imdb.com/user/p..../ratings/."
    )
    assert _status() == before
    assert not record.exists()
    run(imdb_url=USER)  # and not 429


@pytest.mark.parametrize("before", ["no run", "a run that was cut off"])
@pytest.mark.parametrize(
    ("ends", "result", "told"),
    [
        ("no ratings there", "refused", "No ratings found for user (hidden)."),
        ("another person's", "refused", "Another person's."),
        ("no answer", None, "IMDB stopped answering."),
    ],
)
def test_what_somebody_entered_in_vain_is_not_told_to_everybody(
    run, monkeypatch, before, ends, result, told
):
    """Everyone may start runs on an open deployment. Without this, one visitor's wrong address
    would be on the page for all others until the next complete run."""
    if before != "no run":
        _cut_off(monkeypatch, run, "train_taste_model", retrain=True)
    known = _status()["unfinished_run"]
    assert (known is None) == (before == "no run")

    def of_nobody(_url):
        raise scrape.WrongAddressError(f"No ratings found for user {USER}.")

    def of_another_person(_ratings):
        raise ingest.ForeignRatingsError("Another person's.")

    def silent(_url):
        raise RuntimeError("IMDB stopped answering.")

    if ends == "another person's":
        monkeypatch.setattr(pipeline, "check_whose_ratings", of_another_person)
    else:
        fetch = of_nobody if ends == "no ratings there" else silent
        monkeypatch.setattr(pipeline, "fetch_imdb_ratings_csv", fetch)
    with pytest.raises((ValueError, RuntimeError)):
        run(imdb_url=USER)
    # For the one who waits for it, but /status is public.
    assert (_status()["pipeline_result"], _status()["pipeline_error"]) == (result, told)
    assert _status()["unfinished_run"] == known
    _restart(monkeypatch)
    assert _status()["unfinished_run"] == known


@pytest.mark.parametrize("in_background", [False, True])
@pytest.mark.parametrize("address", [USER, f"https://www.imdb.com/user/{USER}/ratings/?ref_=nv"])
def test_the_status_does_not_say_whose_ratings_were_fetched(
    run, record, monkeypatch, address, in_background
):
    """/status is public. The fetch puts the address or a number of the user into its errors, and
    IMDb may send the browser on to the other number it knows the user by."""

    def blocked(url):
        raise RuntimeError(f"No answer from {url!r} for {USER}, sent on to /user/{OTHER_NUMBER}/.")

    monkeypatch.setattr(pipeline, "fetch_imdb_ratings_csv", blocked)
    if in_background:  # the way the page starts a run
        pipeline.start_pipeline_async(imdb_url=address)
        deadline = time.monotonic() + 10
        while _status()["pipeline_running"] and time.monotonic() < deadline:
            time.sleep(0.01)
    else:
        with pytest.raises(RuntimeError, match=USER):  # the operator's own answer is complete
            run(imdb_url=address)
    told = "No answer from '(hidden)' for (hidden), sent on to /user/(hidden)/."
    assert _status()["pipeline_error"] == told
    assert USER not in record.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "content",
    [b"", b"[1, 2]", b"\xff\xfe", b'{"started_at": 5}', b'{"last_success": 5, "ended_at": "x"}'],
)
def test_a_record_that_makes_no_sense_is_as_good_as_none(run, record, content):
    record.parent.mkdir()
    record.write_bytes(content)
    assert (_status()["last_run"], _status()["unfinished_run"]) == (None, None)
    run(force=True)
    assert _status()["last_run"] is not None


def test_a_disk_that_fills_up_during_a_run_costs_only_the_record(run, record, monkeypatch, caplog):
    """What the record said last, a run without an end, would be wrong once the run is complete."""
    scored = pipeline.build_recommendations

    def full(_src, _dst):
        raise OSError(28, "No space left on device")

    def fills_up(*args, **kwargs):
        assert json.loads(record.read_text(encoding="utf-8"))["step"] == 4
        monkeypatch.setattr(run_record.os, "replace", full)
        return scored(*args, **kwargs)

    monkeypatch.setattr(pipeline, "build_recommendations", fills_up)
    with caplog.at_level(logging.WARNING):
        run(force=True)
    assert "Could not write the record of this run" in caplog.text
    assert (_status()["pipeline_result"], _status()["unfinished_run"]) == ("scored", None)
    assert not record.exists()


def test_the_run_slot_is_free_again_whatever_happens_to_the_record(run, monkeypatch):
    with monkeypatch.context() as broken:
        broken.setattr(run_record, "end", _fails)
        with pytest.raises(RuntimeError):
            run(force=True)
    assert _status()["pipeline_running"] is False
