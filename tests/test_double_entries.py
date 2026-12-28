"""Works that IMDb lists twice (app/services/double_entries.py) stand in each list once."""

import re

import pytest

import app.services.model as model_mod
import app.services.pipeline as pl
import app.services.recommend as rec
import app.services.scored_store as store
from app import second_opinion
from app.core.config import get_settings
from app.models.schemas import CandidateTitle, RatedTitle, RecommendationFilters
from app.services import second_opinion as answers
from app.services.double_entries import WORKS
from app.services.similar import find_similar

AMERICAN, ORIGINAL = "tt0280249", "tt0088509"  # Dragon Ball, 1995 and 1986
OTHER = "tt0000001"


def _series(imdb_id: str, rank: float, year: int = 1990, **changes) -> CandidateTitle:
    values = {
        "imdb_id": imdb_id,
        "title": imdb_id,
        "original_title": imdb_id,
        "title_type": "tvSeries",
        "genres": ["Animation"],
        "imdb_rating": 8.0,
        "num_votes": 50_000,
        "year": year,
        "rank_score": rank,
        "is_anime": True,
    }
    return CandidateTitle(**(values | changes))


# With the rating on the card. The American version of Dragon Ball ranks first.
TITLES = [
    (_series(AMERICAN, 9.0, 1995, genres=["Animation", "Family"]), 8.0),
    (_series(ORIGINAL, 8.5, 1986), 8.6),
    (_series(OTHER, 8.0), 8.3),
]


def _rated(imdb_id: str) -> RatedTitle:
    return RatedTitle(
        imdb_id=imdb_id,
        title=imdb_id,
        original_title=imdb_id,
        user_rating=8,
        date_rated="2026-01-01",
        title_type="TV Series",
        imdb_rating=8.0,
        year=1990,
        genres=["Animation"],
        num_votes=50_000,
        runtime_mins=None,
        release_date="",
        directors=[],
        url="",
    )


@pytest.fixture
def ask(tmp_path, monkeypatch):
    """The three lists as ``{list: IDs}``, the empty ones left out, for some titles seen and some
    dismissed. After a run they have to be the same as on a page load."""
    settings = get_settings()
    monkeypatch.setattr(settings.data, "cache_dir", str(tmp_path / "cache"))
    monkeypatch.setattr(settings.similarity, "method", "jaccard")
    monkeypatch.setattr(store, "_db_path", lambda: tmp_path / "scored.db")
    monkeypatch.setattr(model_mod, "load_model_bundle", lambda: None)
    monkeypatch.setattr(model_mod, "get_feature_importances", lambda *_a: {})
    monkeypatch.setattr(pl, "load_taste_model", lambda: (object(), [], None))
    monkeypatch.setattr(pl, "_state", dict(pl._state))

    def lists(seen: set[str] = frozenset(), dismissed: set[str] = frozenset(), of=TITLES, **chosen):
        store.save_scored(of)
        scored = [(title, rec.candidate_to_features(title), rating) for title, rating in of]
        filters = RecommendationFilters(**chosen) if chosen else None
        monkeypatch.setattr("app.services.ingest.load_seen_ledger", lambda: set(seen))
        monkeypatch.setattr(pl, "load_seen_ledger", lambda: set(seen))
        monkeypatch.setattr(pl, "get_dismissed_ids", lambda: set(dismissed))
        monkeypatch.setattr("app.services.dismissed.get_dismissed_ids", lambda: set(dismissed))
        after_run, on_page_load = (
            {
                name: [r.imdb_id for r in getattr(answer, name)]
                for name in ("movies", "series", "anime")
                if getattr(answer, name)
            }
            for answer in (
                rec.build_recommendations_from_scored(scored, {}, set(seen), None, filters, []),
                pl.get_recommendations_from_db(filters),
            )
        )
        assert after_run == on_page_load
        return on_page_load

    return lists


def test_no_entry_belongs_to_two_works():
    entries = [entry for work in WORKS for entry in work]
    assert all(re.fullmatch(r"tt\d{7,8}", entry) for entry in entries)
    assert len(entries) == len(set(entries))
    assert all(len(work) > 1 for work in WORKS)


def test_a_list_shows_a_work_once_under_the_entry_that_ranks_first(ask):
    assert ask() == {"anime": [AMERICAN, OTHER]}


@pytest.mark.parametrize(
    "chosen", [{"max_year": 1992}, {"min_predicted_score": 8.2}, {"exclude_genres": ["Family"]}]
)
def test_a_filter_that_only_fits_the_other_entry_does_not_lose_the_work(ask, chosen):
    assert ask(**chosen) == {"anime": [ORIGINAL, OTHER]}


def test_a_work_with_entries_in_two_lists_stands_in_both(ask):
    american = (_series(AMERICAN, 9.0, 1995, is_anime=False), 8.0)
    assert ask(of=[american, *TITLES[1:]]) == {"series": [AMERICAN], "anime": [ORIGINAL, OTHER]}


@pytest.mark.parametrize("known", [AMERICAN, ORIGINAL])
def test_a_work_known_under_either_entry_is_not_suggested(ask, known):
    assert ask(seen={known}) == {"anime": [OTHER]}
    assert ask(dismissed={known}) == {"anime": [OTHER]}
    many = {f"tt9{i:06}" for i in range(600)}  # more than SQLite is asked to leave out
    assert ask(seen={known} | many) == {"anime": [OTHER]}


def test_find_similar_shows_a_work_once(ask):
    ask()

    def similar_to(seed: str, **chosen) -> list[str]:
        answer = find_similar(seed, RecommendationFilters(**chosen), 10, None)
        assert answer.total_candidates == len(answer.results)
        return [r.imdb_id for r in answer.results]

    assert similar_to(OTHER) == [ORIGINAL]  # its genres fit better
    assert similar_to(OTHER, min_year=1995) == [AMERICAN]
    for seed in (AMERICAN, ORIGINAL):  # and never as similar to itself
        assert similar_to(seed) == [OTHER]


@pytest.mark.parametrize("known", [AMERICAN, ORIGINAL])
def test_find_similar_knows_a_work_seen_under_either_entry(ask, known):
    ask(seen={known})
    assert [r.is_rated for r in find_similar(OTHER, None, 10, None).results] == [True]
    assert len(find_similar(OTHER, None, 10, True).results) == 1
    assert find_similar(OTHER, None, 10, False).results == []


@pytest.mark.parametrize("known", [AMERICAN, ORIGINAL])
def test_find_similar_leaves_out_a_work_dismissed_under_either_entry(ask, known):
    ask(dismissed={known})
    answer = find_similar(OTHER, None, 10, None)
    assert (answer.results, answer.total_candidates) == ([], 0)
    ask(dismissed={known}, seen={known})  # rated in the meantime
    assert [r.is_rated for r in find_similar(OTHER, None, 10, None).results] == [True]


def test_a_work_that_find_similar_marks_as_seen_can_be_dismissed(ask):
    ask(seen={ORIGINAL}, dismissed={AMERICAN})
    assert find_similar(OTHER, None, 10, None).results == []


def test_the_second_opinion_is_asked_about_a_work_once(ask, tmp_path, monkeypatch):
    ask()
    monkeypatch.setattr(second_opinion, "FOLDER", tmp_path)
    for nobodys in ("load_watchlist", "load_seen_ledger", "get_dismissed_ids"):
        monkeypatch.setattr(second_opinion, nobodys, set)
    second_opinion.ask()
    asked = (tmp_path / "series_ids.txt").read_text(encoding="utf-8").split()
    assert sorted(asked) == sorted([AMERICAN, OTHER])


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ({AMERICAN: 5.0, OTHER: 7.0}, {AMERICAN: 5.0, ORIGINAL: 5.0, OTHER: 7.0}),
        ({AMERICAN: 5.0, ORIGINAL: 6.0}, {AMERICAN: 5.0, ORIGINAL: 6.0}),
    ],
)
def test_its_answer_holds_for_entries_without_one(tmp_path, monkeypatch, given, expected):
    monkeypatch.setattr(answers, "PATH", tmp_path / "second_opinion.csv")
    monkeypatch.setattr(answers, "_memo", None)
    rows = [f"{imdb_id},{rating},3" for imdb_id, rating in given.items()]
    answers.PATH.write_text("\n".join(["imdb_id,rating,pick", *rows]), "utf-8")
    assert answers.load_second_opinions() == expected


def test_a_card_names_a_liked_work_once():
    liked = [_rated(AMERICAN), _rated(ORIGINAL), _rated(OTHER)]
    named = [ref.imdb_id for ref in rec._find_similar_rated(["Animation"], liked)]
    assert named == [AMERICAN, OTHER]


def _page_of_a_person_in(entries: list[str], **chosen) -> tuple[int, list[dict]]:
    roles = [{"imdb_id": i, "name_id": "toriyama", "role": "writer"} for i in entries]
    store.write_people([{"name_id": "toriyama", "name": "Akira Toriyama"}], roles)
    return store.query_titles_by_person("toriyama", **chosen)


@pytest.mark.parametrize(
    ("scored", "rated", "dismissed", "works"),
    [
        # The page still filters by genre, language and role, so it gets both entries
        ([AMERICAN, ORIGINAL, OTHER], [], set(), [ORIGINAL, ORIGINAL, OTHER]),
        ([AMERICAN], [], set(), [ORIGINAL]),  # who only spoke in the American version
        ([ORIGINAL], [AMERICAN], set(), [AMERICAN, AMERICAN]),  # it prefers the rated one
        ([AMERICAN], [ORIGINAL], {ORIGINAL}, [ORIGINAL, ORIGINAL]),
        ([], [AMERICAN, ORIGINAL], set(), [ORIGINAL, AMERICAN]),  # both ratings stay
        ([AMERICAN], [AMERICAN], set(), [AMERICAN]),  # still scored, although rated
        ([AMERICAN, OTHER], [], {ORIGINAL}, [OTHER]),
    ],
)
def test_a_persons_page_can_show_a_work_once(ask, scored, rated, dismissed, works):
    store.save_scored([(_series(i, 8.0), 9.0 - n) for n, i in enumerate(scored)])
    store.write_rated_titles([_rated(i) for i in rated])
    total, rows = _page_of_a_person_in(scored + rated, dismissed_ids=dismissed)
    assert sorted(row["work"] for row in rows) == sorted(works)
    assert total == len(set(works))
    one = _page_of_a_person_in(scored + rated, dismissed_ids=dismissed, limit=1)
    assert one == (total, rows[:1])


@pytest.mark.parametrize(
    ("entries", "chosen", "shown"),
    [
        ([AMERICAN], {}, {AMERICAN}),
        ([AMERICAN, ORIGINAL], {}, {AMERICAN, ORIGINAL}),
        ([AMERICAN, ORIGINAL], {"min_year": 1992}, {AMERICAN}),  # the rated entry is from 1990
    ],
)
def test_all_entries_of_a_rated_work_count_as_seen_on_a_persons_page(ask, entries, chosen, shown):
    store.save_scored([(_series(AMERICAN, 8.0, 1995), 8.4)])
    store.write_rated_titles([_rated(ORIGINAL)])
    total, rows = _page_of_a_person_in(entries, dismissed_ids={ORIGINAL}, **chosen)
    assert total == 1
    assert {row["imdb_id"] for row in rows} == shown
    assert all((row["is_rated"], row["predicted_score"]) == (1, 8) for row in rows)


@pytest.mark.parametrize("ratings", [(5, 9), (9, 5)])
def test_an_unrated_entry_has_the_rating_of_the_entry_it_stands_for(ask, ratings):
    first, second, third = next(work for work in WORKS if len(work) == 3)
    given = dict(zip((first, second), ratings, strict=True))
    store.save_scored([(_series(third, 8.0), 8.4)])
    store.write_rated_titles(
        [_rated(i).model_copy(update={"user_rating": rating}) for i, rating in given.items()]
    )
    total, rows = _page_of_a_person_in([first, second, third])
    assert (total, len(rows)) == (2, 3)  # both ratings stay
    assert all(row["predicted_score"] == given[row["work"]] for row in rows)
