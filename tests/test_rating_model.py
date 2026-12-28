"""The default objective: the adjusted IMDb rating plus trees, checked without leaks."""

from __future__ import annotations

import pickle

import numpy as np
import pandas as pd
import pytest

import app.services.model as model_mod
import app.services.pipeline as pl
import app.services.scored_store as store
from app.core.config import get_settings
from app.models.schemas import CandidateTitle, RatedTitle
from app.services import title_traits
from app.services.double_entries import WORKS
from app.services.features import (
    features_to_dataframe,
    rated_title_to_features,
)
from app.services.rating_model import AdjustedImdb, AnchoredRatingModel, ImdbLine
from app.services.recommend import build_recommendations

GENRES = [["Drama"], ["Comedy"], ["Horror"], ["Drama", "Romance"], ["Action"]]


def _titles(n: int, seed: int = 1) -> list[RatedTitle]:
    """Ratings that follow the IMDb rating, with horror liked less than others like it."""
    rng = np.random.default_rng(seed)
    out = []
    for i in range(n):
        imdb, genres = float(rng.uniform(4.0, 9.0)), GENRES[i % len(GENRES)]
        liking = imdb - (2.5 if genres == ["Horror"] else 0) + rng.normal(scale=0.7)
        out.append(
            RatedTitle(
                imdb_id=f"tt{seed}{i:06d}",
                title=f"Title {i}",
                original_title=f"Title {i}",
                title_type="movie",
                user_rating=int(np.clip(round(liking), 1, 10)),
                date_rated=f"{2010 + i // 40}-{i % 12 + 1:02d}-01",
                imdb_rating=round(imdb, 1),
                runtime_mins=80 + i % 50,
                year=1970 + i % 50,
                genres=genres,
                num_votes=int(rng.integers(5_000, 2_000_000)),
                release_date="",
                directors=[f"Director {i % 60}"],  # several films each, so averages can leak
                url="",
            )
        )
    return out


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    c = get_settings().model
    monkeypatch.setattr(c, "objective", "rating")
    monkeypatch.setattr(c.shap, "enabled", False)
    monkeypatch.setattr(c.optuna, "enabled", False)
    monkeypatch.setattr(c.cv, "enabled", False)
    monkeypatch.setattr(model_mod, "MODEL_PATH", tmp_path / "taste_model.pkl")
    monkeypatch.setattr(model_mod, "_bundle_memo", None)
    return c


def _train(titles, extra=()):
    model, _, names, taste = model_mod.train_taste_model(titles, extra_training_rows=list(extra))
    metrics = model_mod.load_model_bundle()["metrics"]
    return model, names, taste, metrics


# --- The line -------------------------------------------------------------------------


def test_the_line_survives_a_title_without_an_imdb_rating():
    rating = np.array([5.0, 6.0, np.nan, 7.0, 8.0])
    line = ImdbLine(rating, np.array([4.0, 5.0, 9.0, 6.0, 7.0]), np.ones(5))
    assert line.slope == pytest.approx(1.0)
    assert line.predict([6.5, np.nan]) == pytest.approx([5.5, 5.5])  # unknown reads as typical


def test_the_line_is_the_average_when_there_is_nothing_to_fit():
    line = ImdbLine(np.array([7.0, 7.0]), np.array([4.0, 8.0]), np.ones(2))
    assert line.predict([1.0, 9.0]) == pytest.approx([6.0, 6.0])


# --- The corrections to it ------------------------------------------------------------


def _facts(n: int, seed: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    return pd.DataFrame(
        {
            "imdb_rating": rng.uniform(5, 9, n),
            "log_votes": rng.uniform(3, 6, n),
            "title_age": rng.integers(0, 50, n),
            "year": 2020,
            "runtime_mins": rng.uniform(80, 180, n),
            "type_tvseries": rng.integers(0, 2, n),
            "is_anime": rng.integers(0, 2, n),
            "genre_horror": rng.integers(0, 2, n),
        }
    )


def _adjusted(table: pd.DataFrame, y: np.ndarray, rated_in=None) -> AdjustedImdb:
    rated_in = np.full(len(y), np.nan) if rated_in is None else rated_in
    return AdjustedImdb(table, y, np.ones(len(y)), rated_in)


def test_corrections_find_what_is_there_and_leave_out_what_is_not():
    table = _facts(3000)
    y = (
        table["imdb_rating"]
        - 1.5 * table["genre_horror"]
        + np.random.default_rng(1).normal(size=3000)
    )
    moved = _adjusted(table, y.to_numpy()).contributions(table)
    horror = moved["genre_horror"][table["genre_horror"] == 1].mean()
    other = moved["genre_horror"][table["genre_horror"] == 0].mean()
    assert -1.5 < horror - other < -0.8  # restrained, not absent
    assert moved["is_anime"].abs().max() < 0.1 and moved["runtime_mins"].abs().max() < 0.2


def test_contributions_add_up_to_the_prediction():
    table = _facts(300)
    y = table["imdb_rating"] + table["log_votes"] - 0.02 * table["title_age"]
    base = _adjusted(table, y.to_numpy())
    np.testing.assert_allclose(
        base.average + base.contributions(table).sum(axis=1), base.predict(table)
    )


@pytest.mark.parametrize("ratings", [[(8.0, 5)], [(8.0, 5), (6.0, 7), (7.0, 6)]])
def test_a_few_odd_ratings_do_not_turn_the_order_upside_down(ratings):
    imdb, y = zip(*ratings)
    model = AnchoredRatingModel.fit(
        pd.DataFrame({"imdb_rating": imdb}), np.array(y, dtype=float), np.ones(len(y)), PARAMS
    )
    low, high = model.predict(pd.DataFrame({"imdb_rating": [5.0, 9.0]}))
    assert high > low + 1


def test_a_strict_year_is_not_blamed_on_what_was_watched_in_it():
    """Comedy in a generous year, horror in a strict one. Neither genre is liked less."""
    table = _facts(2000)
    rng = np.random.default_rng(2)
    strict = rng.random(2000) < 0.5
    table["genre_horror"] = (rng.random(2000) < np.where(strict, 0.8, 0.2)).astype(int)
    y = (table["imdb_rating"] - 1.5 * strict + rng.normal(size=2000)).to_numpy()

    def horror_effect(rated_in):
        by_genre = _adjusted(table, y, rated_in).contributions(table)["genre_horror"]
        return by_genre.max() - by_genre.min()

    assert horror_effect(None) > 0.3
    assert horror_effect(np.where(strict, 2020.0, 2013.0)) < 0.1


@pytest.fixture
def one_generous_year():
    """Three quarters of the ratings from 2013, a point higher than those of the next years."""
    rated_in = np.repeat([2013.0, *range(2014, 2026)], [900] + [25] * 12)
    table = _facts(len(rated_in))
    noise = np.random.default_rng(4).normal(size=len(rated_in))
    return table, (table["imdb_rating"] + (rated_in == 2013) + noise).to_numpy(), rated_in


def test_the_average_prediction_is_the_average_rating(one_generous_year):
    """Levels that average zero over the years, however many ratings each has, put every
    prediction below what the user usually gives."""
    table, y, rated_in = one_generous_year
    base = _adjusted(table, y, rated_in)
    assert base.level(rated_in).mean() == pytest.approx(0.0, abs=1e-9)
    assert base.predict(table).mean() == pytest.approx(y.mean())


def test_dismissals_weigh_what_they_are_given(one_generous_year):
    """400 dismissals of weight 0.02 count for 8 ratings, not for ten times as many."""
    table, y, rated_in = one_generous_year
    base = AdjustedImdb(
        pd.concat([table, _facts(400, seed=5)], ignore_index=True),
        np.concatenate([y, np.full(400, 3.0)]),
        np.concatenate([np.ones(len(y)), np.full(400, 0.02)]),
        np.concatenate([rated_in, np.full(400, np.nan)]),
    )
    assert y.mean() - 0.05 < base.predict(table).mean() < y.mean()


def test_a_title_without_votes_is_not_the_least_popular_one():
    """Read as one vote, it alone decided what was expected of every little-known title."""
    table = _facts(600)
    y = table["imdb_rating"].to_numpy(copy=True)
    little_known = _facts(50, seed=6).assign(log_votes=3.0)
    before = _adjusted(table, y).predict(little_known)
    table.loc[0, "log_votes"], y[0] = 0.0, 1.0
    base = _adjusted(table, y)
    assert base.low["votes"] > 3
    np.testing.assert_allclose(base.predict(little_known), before, atol=0.1)


def test_corrections_are_not_extrapolated():
    table = _facts(400)
    base = _adjusted(table, (table["imdb_rating"] + (table["log_votes"] - 4.5) ** 2).to_numpy())
    probe = table.iloc[:2].copy()
    probe["log_votes"] = [table["log_votes"].max(), 9.0]
    for column in ("imdb_rating", "title_age", "runtime_mins", "genre_horror", "is_anime"):
        probe[column] = probe[column].iloc[0]
    probe["type_tvseries"] = 0
    at_the_edge, far_out = base.predict(probe)
    assert at_the_edge == pytest.approx(far_out)


# --- Trees on what that misses --------------------------------------------------------


def _described_table(n: int = 600):
    rng = np.random.default_rng(3)
    imdb, dark = rng.uniform(5, 9, n), rng.integers(0, 10, n).astype(float)
    y = 6 + 0.5 * (imdb - 7) + 0.6 * (dark - 4.5) + rng.normal(scale=0.5, size=n)
    return pd.DataFrame({"imdb_rating": imdb, "trait_dark": dark}), y


PARAMS = dict(
    n_estimators=150, learning_rate=0.05, num_leaves=7, random_state=0, n_jobs=1, verbose=-1
)


def test_trees_learn_what_the_first_part_misses():
    table, y = _described_table()
    model = AnchoredRatingModel.fit(table[:400], y[:400], np.ones(400), PARAMS)
    test, truth = table[400:], y[400:]
    base_error = np.mean((model.base.predict(test) - truth) ** 2)
    assert np.mean((model.predict(test) - truth) ** 2) < 0.4 * base_error


def test_a_title_without_a_description_is_not_read_as_zeros():
    """Trait 0 means a rating near 3.3 here. "Not described" has to mean an average title."""
    table, y = _described_table()
    model = AnchoredRatingModel.fit(table, y, np.ones(len(y)), PARAMS)
    zero, unknown = model.predict(
        pd.DataFrame({"imdb_rating": [7.0, 7.0], "trait_dark": [0.0, np.nan]})
    )
    assert zero < 4.2
    assert unknown == pytest.approx(6.0, abs=0.7)


# --- Columns --------------------------------------------------------------------------


def test_nothing_computed_from_own_ratings_reaches_the_model():
    titles = _titles(80)
    taste = model_mod.build_taste_profile(titles)
    table = features_to_dataframe([rated_title_to_features(t, taste) for t in titles])
    names = model_mod._model_columns(table, "rating")
    leaky = [n for n in names if "taste" in n or "affinity" in n or "known_" in n]
    assert leaky == []
    assert "imdb_rating" in names and "genre_horror" in names
    assert "genre_western" not in names  # never varies among these titles
    assert model_mod._model_columns(table, "lambdarank") == list(table.columns)


# --- The held-out check ---------------------------------------------------------------


def _flip_the_newest(titles: list[RatedTitle], share: float) -> list[RatedTitle]:
    n_kept = len(titles) - int(len(titles) * share)
    return [
        t if i < n_kept else t.model_copy(update={"user_rating": 11 - t.user_rating})
        for i, t in enumerate(sorted(titles, key=lambda t: t.date_rated))
    ]


def _thumbs(titles: list[RatedTitle], n_known: int) -> list[model_mod.ExtraTrainingRow]:
    """What pipeline.py passes in: rows for unrated titles, and for some of the newest rated
    ones, which got their thumb before their rating. Made with the profile of all ratings."""
    taste = model_mod.build_taste_profile(titles)
    newest = sorted(titles, key=lambda t: t.date_rated)[-n_known:]
    rows = [(t, 6.0) for t in _titles(60, seed=5)] + [(t, float(t.user_rating)) for t in newest]
    return [
        model_mod.ExtraTrainingRow(rated_title_to_features(t, taste), label, 1.0, "feedback_up")
        for t, label in rows
    ]


@pytest.mark.parametrize("objective", ["rating", "lambdarank", "regression"])
def test_the_check_never_sees_the_held_out_ratings(cfg, monkeypatch, objective):
    """Turn the held-out ratings upside down: a check model that does not know them predicts
    the same as before, so its rank correlation changes sign exactly.

    It did not with a taste profile built from all titles, where a held-out film was part of
    its own director's average, nor with thumbs on titles that are rated by now.
    """
    monkeypatch.setattr(cfg, "objective", objective)
    titles = _titles(300)
    flipped = _flip_the_newest(titles, cfg.test_size)
    before = _train(titles, _thumbs(titles, 40))[3]
    after = _train(flipped, _thumbs(flipped, 40))[3]
    assert abs(before["spearman"]) > 0.05
    assert after["spearman"] == pytest.approx(-before["spearman"], abs=1e-9)


def test_thumbs_on_unrated_titles_do_reach_the_model(cfg):
    titles = _titles(300)
    rows = _thumbs(titles, 1)[:60]
    assert _train(titles, rows)[3]["spearman"] != _train(titles)[3]["spearman"]


def test_a_rating_replaces_the_dismissal_of_the_other_entry_of_a_work(cfg):
    titles = _titles(300)
    first, second = (
        [t.model_copy(update={"imdb_id": work[n]}) for t, work in zip(titles, WORKS)]
        for n in (0, 1)
    )
    rated = first + titles[len(WORKS) :]
    rows = [
        model_mod.ExtraTrainingRow(rated_title_to_features(t), 1.0, 1.0, "dismissal")
        for t in second
    ]
    assert _train(rated, rows)[3]["spearman"] == _train(rated)[3]["spearman"]


def test_a_held_out_title_has_no_description_that_only_rated_titles_get(monkeypatch):
    """Rated titles too obscure for the shipped table are described in a local file. No such
    title in the catalogue is, so "described" would tell the check that somebody picked it."""
    described = ((5,) * len(title_traits.TRAIT_KEYS), frozenset())
    titles = _titles(3)
    known, shipped, local = (t.imdb_id for t in titles)
    monkeypatch.setattr(
        title_traits, "load_title_traits", lambda: dict.fromkeys([known, shipped, local], described)
    )
    monkeypatch.setattr("app.services.features.shipped_ids", lambda: frozenset({shipped}))
    table = model_mod._features_knowing(titles, [0], [])
    assert table["trait_dark"].isna().tolist() == [False, False, True]


def test_tuning_never_sees_the_held_out_ratings(cfg, monkeypatch):
    pytest.importorskip("optuna")
    monkeypatch.setattr(cfg.optuna, "enabled", True)
    monkeypatch.setattr(cfg.optuna, "n_trials", 4)
    titles = _titles(300)
    _train(titles)
    before = model_mod.load_model_bundle()["best_params"]
    _train(_flip_the_newest(titles, cfg.test_size))
    assert before and model_mod.load_model_bundle()["best_params"] == before


def test_cross_validation_rebuilds_the_profile_for_each_fold(cfg, monkeypatch):
    monkeypatch.setattr(cfg, "objective", "regression")
    known = []
    build = model_mod.build_taste_profile
    monkeypatch.setattr(
        model_mod, "build_taste_profile", lambda t, *a: known.append(len(t)) or build(t, *a)
    )
    assert model_mod.cross_validate(_titles(200), n_folds=3)["cv_folds_completed"] == 3
    assert known == [200, 50, 100, 150]  # all titles for the column names, then the folds


def test_the_plain_imdb_rating_is_reported_next_to_the_model(cfg):
    metrics = _train(_titles(300))[3]
    assert {"imdb_spearman", "imdb_mae", "imdb_ndcg_at_10"} <= set(metrics)
    assert metrics["spearman"] > metrics["imdb_spearman"]  # horror is there to be learned


def test_the_saved_model_learns_from_the_newest_ratings_too(cfg):
    titles = sorted(_titles(300), key=lambda t: t.date_rated)
    changed = titles[:-40] + [t.model_copy(update={"user_rating": 1}) for t in titles[-40:]]
    model, names, taste, _ = _train(titles)
    model_2, names_2, taste_2, _ = _train(changed)
    unseen = _titles(100, seed=2)
    mean = np.mean(
        model_mod.predict_scores(model, names, [rated_title_to_features(t, taste) for t in unseen])
    )
    mean_2 = np.mean(
        model_mod.predict_scores(
            model_2, names_2, [rated_title_to_features(t, taste_2) for t in unseen]
        )
    )
    assert mean_2 < mean - 0.3


# --- What the scores mean --------------------------------------------------------------


class _PackagesUsed(pickle.Unpickler):
    def __init__(self, file):
        super().__init__(file)
        self.names: set[str] = set()

    def find_class(self, module, name):
        self.names.add(module.partition(".")[0])
        return super().find_class(module, name)


def test_the_saved_model_does_not_depend_on_pandas(cfg, monkeypatch):
    """A pandas object in the file stops it from loading where that pandas, or the package it
    keeps its texts with, is missing. Then every list answers with an error."""
    monkeypatch.setattr(cfg.shap, "enabled", True)  # the explainer is in the file, too
    model_mod.train_taste_model(_titles(60))
    with open(model_mod.MODEL_PATH, "rb") as file:
        saved = _PackagesUsed(file)
        assert saved.load()["shap_explainer"] is not None
    assert {"app", "lightgbm", "shap"} <= saved.names
    assert not saved.names & {"pandas", "pyarrow"}


def test_scores_are_expected_ratings_not_a_stretched_scale(cfg):
    titles = _titles(300)
    model, names, taste, _ = _train(titles)
    unseen = _titles(200, seed=2)
    features = [rated_title_to_features(t, taste) for t in unseen]
    scores = np.array(model_mod.predict_scores(model, names, features))
    truth = np.array([t.user_rating for t in unseen])
    assert abs(scores.mean() - truth.mean()) < 0.4
    assert np.abs(scores - truth).mean() < 1.0
    # The old min-max stretch gave the best of any batch a 10 and the worst a 1.
    few = np.array(model_mod.predict_scores(model, names, features[:5]))
    np.testing.assert_allclose(few, scores[:5])


def test_a_large_catalogue_is_scored_in_slices(cfg):
    titles = _titles(120)
    model, names, taste, _ = _train(titles)
    features = [rated_title_to_features(t, taste) for t in titles]
    whole = np.concatenate([model.predict(x) for x in model_mod._feature_chunks(features, names)])
    parts = [model.predict(x) for x in model_mod._feature_chunks(features, names, size=7)]
    assert len(parts) == 18
    np.testing.assert_allclose(np.concatenate(parts), whole)


def test_an_explanation_covers_both_halves_of_the_prediction(cfg, monkeypatch):
    """SHAP sees only the trees. Alone it could praise a genre that the other half marks down."""
    pytest.importorskip("shap")
    monkeypatch.setattr(cfg.shap, "enabled", True)
    titles = _titles(300)
    model, names, taste, _ = _train(titles)
    features = [rated_title_to_features(t, taste) for t in _titles(20, seed=2)]
    bundle = model_mod.load_model_bundle()
    explained = model_mod.explain_predictions(bundle, features, top_k=len(names))
    start = model.base.average + np.ravel(bundle["shap_explainer"].expected_value)[0]
    totals = [start + sum(value for _, value in row) for row in explained]
    np.testing.assert_allclose(totals, model.predict(features_to_dataframe(features)[names]))


# --- Hardly any ratings ---------------------------------------------------------------


@pytest.mark.parametrize("split", ["temporal", "random"])
@pytest.mark.parametrize("objective", ["rating", "lambdarank", "regression"])
@pytest.mark.parametrize("n_rated", [1, 2])
def test_one_or_two_ratings_are_enough_to_train(cfg, monkeypatch, n_rated, objective, split):
    monkeypatch.setattr(cfg, "objective", objective)
    monkeypatch.setattr(cfg.split, "mode", split)
    titles = _titles(n_rated)
    model, names, taste, _ = _train(titles)
    features = [rated_title_to_features(t, taste) for t in _titles(5, seed=2)]
    assert np.isfinite(model_mod.predict_scores(model, names, features)).all()


def test_no_ratings_at_all_says_what_to_do(cfg):
    with pytest.raises(ValueError, match="Import your IMDb ratings"):
        _train([])


# --- From training to the page --------------------------------------------------------


@pytest.mark.parametrize("n_rated", [1, 12, 200])
def test_the_page_shows_what_the_run_computed(cfg, tmp_path, monkeypatch, n_rated):
    monkeypatch.setattr(store, "_db_path", lambda: tmp_path / "scored.db")
    monkeypatch.setattr(get_settings().data, "cache_dir", str(tmp_path))
    monkeypatch.setattr(get_settings().mmr, "enabled", False)  # reorders the run's own answer
    monkeypatch.setattr(pl, "get_dismissed_ids", lambda: set())
    monkeypatch.setattr(pl, "load_taste_model", lambda: (model, names, taste))
    titles = _titles(n_rated)
    model, names, taste, _ = _train(titles)
    catalogue = [
        CandidateTitle(
            **{k: v for k, v in t.model_dump().items() if k in CandidateTitle.model_fields},
            is_anime=i % 7 == 0,
        ).model_copy(update={"title_type": "tvSeries" if i % 3 == 0 else "movie"})
        for i, t in enumerate(_titles(300, seed=9))
    ]
    response, scored, _ = build_recommendations(
        model, names, catalogue, set(), None, rated_titles=titles, taste=taste
    )
    store.save_scored([(c, score) for c, _, score in scored])
    page = pl.get_recommendations_from_db(None)
    for name in ("movies", "series", "anime"):
        run_list, page_list = getattr(response, name), getattr(page, name)
        assert run_list
        assert [(r.imdb_id, r.predicted_score) for r in run_list] == [
            (r.imdb_id, r.predicted_score) for r in page_list
        ]
    imdb = [c.imdb_rating for c, _, _ in scored]
    assert np.mean(imdb[:30]) > np.mean(imdb[-30:]) + 1  # best first, even after one rating


# --- Reusing a saved model ------------------------------------------------------------


def test_a_model_from_before_objectives_were_saved_is_not_reused(cfg, monkeypatch):
    """The oldest files hold a regression model and do not say so."""
    _train(_titles(120))
    saved = model_mod.load_model_bundle()
    old = {key: saved[key] for key in ("model", "feature_names", "taste_profile")}
    assert model_mod.taste_model_needs_retraining(old)
    monkeypatch.setattr(cfg, "objective", "regression")
    assert not model_mod.taste_model_needs_retraining(old)


def test_a_model_saved_for_another_objective_is_not_reused(cfg, monkeypatch):
    _train(_titles(120))
    bundle = model_mod.load_model_bundle()
    assert not model_mod.taste_model_needs_retraining(bundle)
    assert not model_mod.taste_model_needs_retraining(None)
    monkeypatch.setattr(cfg, "objective", "lambdarank")
    assert model_mod.taste_model_needs_retraining(bundle)
