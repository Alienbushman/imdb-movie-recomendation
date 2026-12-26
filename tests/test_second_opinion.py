"""The optional file with a language model's ratings (app/services/second_opinion.py) and the
script that writes the question and reads the answer."""

import os

import numpy as np
import pytest
from pydantic import ValidationError

from app import second_opinion as script
from app.core.config import RankingConfig, get_settings
from app.models.schemas import CandidateTitle, RatedTitle
from app.services import recommend, scored_store, second_opinion
from app.services.features import candidate_to_features
from app.services.second_opinion import blend_second_opinion, load_second_opinions


@pytest.fixture
def path(tmp_path, monkeypatch):
    monkeypatch.setattr(second_opinion, "PATH", tmp_path / "second_opinion.csv")
    monkeypatch.setattr(second_opinion, "_memo", None)
    return second_opinion.PATH


def _candidate(imdb_id: str, **changes) -> CandidateTitle:
    values = {
        "imdb_id": imdb_id,
        "title": f"Title {imdb_id}",
        "original_title": f"Title {imdb_id}",
        "title_type": "movie",
        "year": 2001,
        "genres": ["Drama"],
        "imdb_rating": 7.0,
        "num_votes": 50_000,
        "directors": ["A", "B", "C"],
    }
    return CandidateTitle(**(values | changes))


def _rated(imdb_id: str, rating: int, date: str) -> RatedTitle:
    return RatedTitle(
        imdb_id=imdb_id,
        title=f"Title {imdb_id}",
        original_title=f"Title {imdb_id}",
        user_rating=rating,
        date_rated=date,
        title_type="Movie",
        imdb_rating=7.5,
        runtime_mins=100,
        year=1999,
        genres=["Drama"],
        num_votes=120_000,
        release_date="",
        directors=["A"],
        url="",
    )


# ---- the file ----


def test_without_a_file_nothing_changes(path):
    assert load_second_opinions() == {}
    assert blend_second_opinion(["tt1", "tt2"], [6.0, 7.0]) == [6.0, 7.0]


def test_only_titles_in_the_file_are_mixed(path):
    path.write_text("imdb_id,rating,pick\ntt1,9.0,5\n", encoding="utf-8")
    weight = get_settings().ranking.second_opinion_weight
    mixed = blend_second_opinion(["tt1", "tt2"], [6.0, 7.0])
    assert mixed == pytest.approx([weight * 9.0 + (1 - weight) * 6.0, 7.0])


def test_a_strict_file_does_not_cost_the_judged_titles_their_place(path):
    """400 judged titles, all two points stricter than the taste model but in its own order."""
    ids = [f"tt{i}" for i in range(400)]
    own = [6 + i / 100 for i in range(400)]
    rows = "".join(f"{i},{rating - 2:.2f},5\n" for i, rating in zip(ids, own))
    path.write_text("imdb_id,rating,pick\n" + rows, encoding="utf-8")
    shown = blend_second_opinion([*ids, "new"], [*own, 8.0])
    order = blend_second_opinion([*ids, "new"], [*own, 8.0], on_one_level=True)
    assert shown[-1] == order[-1] == 8.0  # nobody judged it
    assert sum(rating > 8.0 for rating in shown) < 100  # half of them were above it
    assert sum(rating > 8.0 for rating in order) == pytest.approx(199, abs=10)


def test_a_few_rows_keep_their_say_in_the_order(path):
    """Both are higher than the taste model. That is an opinion, not yet another level."""
    path.write_text("imdb_id,rating,pick\ntt1,9.5,5\ntt2,9.0,5\n", encoding="utf-8")
    ids, own = ["tt1", "tt2", "tt3"], [6.0, 7.5, 7.0]
    first, second, other = blend_second_opinion(ids, own, on_one_level=True)
    assert first > 8 and second > 8 and other == 7.0


def test_the_card_keeps_the_strict_rating_and_the_order_does_not(path, monkeypatch):
    ids = [f"tt{i}" for i in range(60)]
    rows = "".join(f"{i},6.0,5\n" for i in ids)
    path.write_text("imdb_id,rating,pick\n" + rows, encoding="utf-8")
    monkeypatch.setattr(recommend, "candidate_to_features", lambda c, taste: c)
    monkeypatch.setattr(recommend, "predict_scores", lambda m, n, f: [8.0] * 60 + [7.5])
    monkeypatch.setattr(get_settings().mmr, "enabled", False)
    ranked = recommend.score_and_rank_candidates(
        object(), [], [_candidate(i) for i in [*ids, "new"]]
    )
    card = {c.imdb_id: score for c, _, score in ranked}
    assert card["tt0"] < 7 < card["new"] == 7.5
    assert ranked[-1][0].imdb_id == "new" and ranked[-1][0].rank_score == 7.5
    assert ranked[0][0].rank_score > 7.5


@pytest.mark.parametrize("weight", [-0.1, 1.2, 67])
def test_an_impossible_weight_is_refused(weight):
    """It would store ratings outside 1-10, and every list with such a title would fail."""
    with pytest.raises(ValidationError):
        RankingConfig(second_opinion_weight=weight)


def test_weight_zero_ignores_the_file(path, monkeypatch):
    path.write_text("imdb_id,rating,pick\ntt1,9.0,5\n", encoding="utf-8")
    monkeypatch.setattr(get_settings().ranking, "second_opinion_weight", 0.0)
    assert blend_second_opinion(["tt1"], [6.0]) == [6.0]
    assert load_second_opinions() == {}  # so the explanations do not mention it either


def test_a_file_saved_by_excel_is_read(path):
    path.write_text("imdb_id,rating,pick\ntt1,8.5,5\n", encoding="utf-8-sig")
    assert load_second_opinions() == {"tt1": 8.5}


@pytest.mark.parametrize(
    "content", [b"title,rating\nA film,9\n", "imdb_id\n".encode("utf-16"), b""]
)
def test_some_other_file_changes_nothing(path, content):
    path.write_bytes(content)
    assert load_second_opinions() == {}


def test_broken_lines_are_skipped(path):
    path.write_text(
        "imdb_id,rating,pick\ntt1,8.5,5\ntt2,,3\ntt3,good,3\ntt4,85,3\ntt5\n", encoding="utf-8"
    )
    assert load_second_opinions() == {"tt1": 8.5}


def test_a_file_without_usable_rows_is_reported(path, caplog):
    path.write_text("imdb_id;rating;pick\ntt1;8,5;5\n", encoding="utf-8")  # decimal commas
    assert load_second_opinions() == {}
    assert "no usable row" in caplog.text


def test_a_file_that_cannot_be_read_does_not_stop_a_run(path):
    path.write_text("imdb_id,rating,pick\ntt1," + "9" * 200_000, encoding="utf-8")
    assert load_second_opinions() == {}  # csv.Error: field larger than field limit
    path.unlink()
    path.mkdir()
    assert load_second_opinions() == {}  # OSError
    path.rmdir()
    path.write_text("imdb_id,rating,pick\ntt1,8.5,5\n", encoding="utf-8")
    assert load_second_opinions() == {"tt1": 8.5}


def test_a_failed_read_is_tried_again(path, monkeypatch):
    """The file itself has not changed: it was only locked for a moment."""
    path.write_text("imdb_id,rating,pick\ntt1,8.5,5\n", encoding="utf-8")
    with monkeypatch.context() as locked:
        locked.setattr(second_opinion, "_read", lambda: open(path / "locked"))
        assert load_second_opinions() == {}
    assert load_second_opinions() == {"tt1": 8.5}


def test_a_new_file_is_read_without_a_restart(path):
    path.write_text("imdb_id,rating,pick\ntt1,8.5,5\n", encoding="utf-8")
    assert load_second_opinions() == {"tt1": 8.5}
    path.write_text("imdb_id,rating,pick\ntt1,3.5,5\n", encoding="utf-8")
    os.utime(path, ns=(1, 1))  # same size: only the time tells the files apart
    assert load_second_opinions() == {"tt1": 3.5}
    path.unlink()
    assert load_second_opinions() == {}


def test_the_file_moves_a_title_up_the_list(path, monkeypatch):
    path.write_text("imdb_id,rating,pick\ntt2,9.5,5\n", encoding="utf-8")
    monkeypatch.setattr(recommend, "candidate_to_features", lambda c, taste: c)
    monkeypatch.setattr(recommend, "predict_scores", lambda m, n, f: [7.0, 6.0])
    monkeypatch.setattr(get_settings().mmr, "enabled", False)
    ranked = recommend.score_and_rank_candidates(
        object(), [], [_candidate("tt1"), _candidate("tt2")]
    )
    assert [c.imdb_id for c, _, _ in ranked] == ["tt2", "tt1"]
    assert ranked[0][2] > 8


def test_the_page_quotes_the_opinion_the_run_used(path, tmp_path, monkeypatch):
    """The file may have changed since. What it says now had no part in the stored scores."""
    monkeypatch.setattr(scored_store, "_db_path", lambda: tmp_path / "scored.db")
    monkeypatch.setattr(recommend, "predict_scores", lambda m, n, f: [7.0, 6.0])
    path.write_text("imdb_id,rating,pick\ntt2,9.5,5\n", encoding="utf-8")
    ranked = recommend.score_and_rank_candidates(
        object(), [], [_candidate("tt1"), _candidate("tt2")]
    )
    scored_store.save_scored([(c, score) for c, _, score in ranked])
    path.write_text("imdb_id,rating,pick\ntt1,2.0,0\ntt2,3.0,0\n", encoding="utf-8")

    quoted = {}
    for candidate, _ in scored_store.query_candidates(None, None, False, 10, set(), 1.0):
        lines = recommend._explain_prediction(
            candidate_to_features(candidate), {}, candidate, [], []
        )
        quoted[candidate.imdb_id] = [line for line in lines if "Second opinion" in line]
    assert quoted == {"tt1": [], "tt2": ["Second opinion from a language model: 9.5"]}


def test_a_lambdarank_score_is_not_a_rating_and_is_left_alone(path, monkeypatch):
    import lightgbm as lgb

    path.write_text("imdb_id,rating,pick\ntt2,9.5,5\n", encoding="utf-8")
    monkeypatch.setattr(recommend, "candidate_to_features", lambda c, taste: c)
    monkeypatch.setattr(recommend, "predict_scores", lambda m, n, f: [7.0, 6.0])
    monkeypatch.setattr(get_settings().mmr, "enabled", False)
    ranked = recommend.score_and_rank_candidates(
        lgb.LGBMRanker(), [], [_candidate("tt1"), _candidate("tt2")]
    )
    assert [s for _, _, s in ranked] == [7.0, 6.0]


# ---- the script ----


@pytest.fixture
def folder(tmp_path, path, monkeypatch):
    monkeypatch.setattr(script, "FOLDER", tmp_path / "second_opinion")
    monkeypatch.setattr(script, "PATH", path)
    history = [_rated("tt9", 8, "2024-05-01"), _rated("tt8", 3, "2013-01-01")]
    monkeypatch.setattr(script, "load_watchlist", lambda: history)
    monkeypatch.setattr(script, "load_seen_ledger", lambda: {"tt7"})
    monkeypatch.setattr(script, "get_dismissed_ids", lambda: {"tt6"})
    asked = []

    def query(**arguments):
        asked.append(arguments)
        start = 100 * len(asked)
        return [(_candidate(f"tt{start + i}"), 7.0) for i in range(20)]

    monkeypatch.setattr(script, "query_candidates", query)
    monkeypatch.setattr(script, "has_scored_results", lambda: True)
    script.ask()
    return tmp_path / "second_opinion", asked


def test_question_holds_the_history_in_order_and_every_candidate(folder):
    text = (folder[0] / "films.txt").read_text(encoding="utf-8")
    assert text.index("3 | 2013 | Title tt8") < text.index("8 | 2024 | Title tt9")
    ids = (folder[0] / "films_ids.txt").read_text(encoding="utf-8").split()
    assert sorted(ids) == [f"tt{100 + i}" for i in range(20)]
    assert ids != sorted(ids)  # shuffled: the order must not tell what the taste model thinks
    for number, imdb_id in enumerate(ids):
        line = f"c{number:03d} | Title {imdb_id} (2001) film; Drama; IMDb 7.0/50k; A & B"
        assert line in text
    assert "c020 | " not in text
    # Series and anime share one question.
    assert len((folder[0] / "series_ids.txt").read_text(encoding="utf-8").split()) == 40


def test_rated_seen_and_dismissed_titles_are_not_asked_about(folder):
    assert all(q["dismissed_ids"] == {"tt9", "tt8", "tt7", "tt6"} for q in folder[1])
    # Anime appears once: in its own part, never among the films or series.
    assert [(q["anime_only"], q["exclude_anime"]) for q in folder[1]] == [
        (False, True),
        (False, True),
        (True, False),
    ]


def test_answers_become_the_file_the_app_reads(folder):
    films = " ".join(f"c{i:03d}:{5 + i / 10:.1f}/{i % 10}" for i in range(20))
    series = "\n".join(f"c{i:03d}:7/3" for i in range(40))
    (folder[0] / "films_answer.txt").write_text(f"Here you go:\n{films}\n", encoding="utf-8")
    (folder[0] / "series_answer.txt").write_text(series, encoding="utf-8")
    script.read()
    ratings = load_second_opinions()
    assert len(ratings) == 60
    ids = (folder[0] / "films_ids.txt").read_text(encoding="utf-8").split()
    assert np.allclose([ratings[i] for i in ids], [5 + n / 10 for n in range(20)])
    assert ratings["tt200"] == 7.0


def test_an_incomplete_answer_is_refused(folder, path):
    (folder[0] / "films_answer.txt").write_text("c000:7.0/5", encoding="utf-8")
    (folder[0] / "series_answer.txt").write_text("c000:7.0/5", encoding="utf-8")
    with pytest.raises(SystemExit, match="Nothing written"):
        script.read()
    assert not path.exists()


def test_without_scored_titles_there_is_nothing_to_ask(folder, monkeypatch):
    monkeypatch.setattr(script, "has_scored_results", lambda: False)
    before = (folder[0] / "films.txt").read_text(encoding="utf-8")
    with pytest.raises(SystemExit, match="No scored titles"):
        script.ask()
    assert (folder[0] / "films.txt").read_text(encoding="utf-8") == before


def test_asking_again_removes_the_old_answer(folder):
    answer = folder[0] / "films_answer.txt"
    answer.write_text("c000:7.0/5", encoding="utf-8")
    script.ask()
    assert not answer.exists()
