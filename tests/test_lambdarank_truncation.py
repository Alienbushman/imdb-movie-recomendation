"""LambdaRank must learn the whole ordering of the user's ratings, not the top 30.

Production regression (alienbushman.com, 2026-12-17): every rated title sits in
one lambdarank query group, and LightGBM's default lambdarank_truncation_level
(30) only produces gradients for pairs involving the top 30 rows. The model
learned to separate a handful of famous titles from everything else, so after
the per-batch min-max rescale ~20 titles read 9.7-10 and the other ~146k
candidates sat on a flat 3.58, under min_predicted_score 6.5: "nearly every
movie is a very poor match". Measured on 2152 local ratings, the whole-group
setting took holdout Spearman 0.29 -> 0.58 and NDCG@10 0.44 -> 0.49.

Small and offline: synthetic ratings, a tiny forest, the model file in tmp_path.
"""

from __future__ import annotations

import pickle

import numpy as np
import pandas as pd
import pytest

import app.services.model as model_mod
from app.core.config import get_settings
from app.models.schemas import RatedTitle
from app.services.features import rated_title_to_features

GENRES = [["Drama"], ["Comedy"], ["Horror"], ["Drama", "Romance"], ["Action"]]


def _titles(n: int) -> list[RatedTitle]:
    """Ratings that follow imdb_rating with noise: a full ordering to learn."""
    rng = np.random.default_rng(7)
    out = []
    for i in range(n):
        imdb = float(rng.uniform(3.0, 9.5))
        rating = int(np.clip(round(imdb + rng.normal(scale=0.8)), 1, 10))
        out.append(
            RatedTitle(
                imdb_id=f"tt{i:07d}",
                title=f"Title {i}",
                original_title=f"Title {i}",
                title_type="movie",
                user_rating=rating,
                date_rated=f"{2010 + i // 40}-{i % 12 + 1:02d}-01",
                imdb_rating=round(imdb, 1),
                runtime_mins=80 + (i % 50),
                year=1970 + (i % 50),
                genres=GENRES[i % len(GENRES)],
                num_votes=int(rng.integers(500, 2_000_000)),
                release_date=f"{1970 + (i % 50)}-01-01",
                # No directors: a one-film director's taste score is a copy of the
                # rating (own rating in the average), which the model would learn
                # instead of the imdb_rating signal under test.
                directors=[],
                url=f"https://www.imdb.com/title/tt{i:07d}/",
            )
        )
    return out


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    c = get_settings().model
    monkeypatch.setattr(c, "objective", "lambdarank")
    # The hyperparameters lambdarank ran with. Today's defaults belong to "rating".
    for name, value in dict(
        n_estimators=60,
        learning_rate=0.05,
        max_depth=6,
        num_leaves=31,
        min_child_samples=5,
        reg_lambda=0.0,
        feature_fraction=1.0,
        bagging_fraction=1.0,
        bagging_freq=0,
    ).items():
        monkeypatch.setattr(c, name, value)
    monkeypatch.setattr(c, "lambdarank_truncation_level", None)
    monkeypatch.setattr(c.decay, "enabled", False)
    monkeypatch.setattr(c.shap, "enabled", False)
    monkeypatch.setattr(c.optuna, "enabled", False)
    monkeypatch.setattr(c.cv, "enabled", False)
    monkeypatch.setattr(model_mod, "MODEL_PATH", tmp_path / "taste_model.pkl")
    monkeypatch.setattr(model_mod, "_bundle_memo", None)
    return c


def _train(n: int = 400):
    return model_mod.train_taste_model(_titles(n), extra_training_rows=[])


def test_default_trains_on_the_whole_group(cfg):
    model, _, _, _ = _train(400)
    n_train = 400 - int(400 * cfg.test_size)
    level = model.get_params()["lambdarank_truncation_level"]
    assert level >= n_train - 1  # the whole training group, not LightGBM's 30
    assert model_mod.load_model_bundle()["lambdarank_truncation_level"] == level


def test_truncation_level_can_be_pinned(cfg, monkeypatch):
    monkeypatch.setattr(cfg, "lambdarank_truncation_level", 30)
    model, _, _, _ = _train(200)
    assert model.get_params()["lambdarank_truncation_level"] == 30


def test_fit_estimator_without_the_key_uses_the_group_size():
    """Callers (CV, Optuna, tests) that build params dicts by hand."""
    rng = np.random.default_rng(0)

    x = pd.DataFrame(rng.normal(size=(120, 3)), columns=["a", "b", "c"])
    y = np.clip(np.round(5 + 2 * x["a"].to_numpy()), 0, 10)
    params = dict(
        n_estimators=10,
        learning_rate=0.1,
        max_depth=3,
        num_leaves=7,
        min_child_samples=5,
        reg_alpha=0.0,
        reg_lambda=0.0,
        feature_fraction=1.0,
        bagging_fraction=1.0,
        bagging_freq=0,
        random_state=1,
    )
    m = model_mod._fit_estimator(x, y, np.ones(120), objective="lambdarank", params=params)
    assert m.get_params()["lambdarank_truncation_level"] == 120


def test_scores_spread_instead_of_collapsing_onto_one_floor(cfg, monkeypatch):
    """The production symptom: almost every candidate on one identical score.

    The whole-group model must order the bulk of unseen titles, and order them
    better than the truncated one (rank correlation with the true taste).
    """

    def spread(level):
        monkeypatch.setattr(cfg, "lambdarank_truncation_level", level)
        monkeypatch.setattr(model_mod, "_bundle_memo", None)
        model, _, feature_names, taste = _train(400)
        cands = _titles(1400)[400:]  # unseen, same taste
        feats = [rated_title_to_features(t, taste) for t in cands]
        scores = np.array(model_mod.predict_scores(model, feature_names, feats))
        truth = np.array([t.imdb_rating for t in cands])
        modal_share = np.unique(np.round(scores, 2), return_counts=True)[1].max() / len(scores)
        rho = np.corrcoef(np.argsort(np.argsort(scores)), np.argsort(np.argsort(truth)))[0, 1]
        return modal_share, rho

    share_full, rho_full = spread(None)
    share_30, rho_30 = spread(30)
    # Measured: whole group ~4% on the modal score, truncation 30 ~26% (and a
    # median score of ~1.0), the shape production showed.
    assert share_full < 0.05, f"{share_full:.0%} of candidates share one score"
    assert share_30 > 2 * share_full
    assert rho_full > 0.5
    assert rho_full >= rho_30 - 0.02


def test_model_saved_before_the_fix_is_flagged_stale(cfg):
    _train(120)
    bundle = model_mod.load_model_bundle()
    assert not model_mod.taste_model_predates_truncation_fix(bundle)

    old = dict(bundle)
    del old["lambdarank_truncation_level"]  # what every pre-fix pickle looks like
    assert model_mod.taste_model_predates_truncation_fix(old)
    # Also when the pre-refactor pickle has no "objective" key at all.
    del old["objective"]
    assert model_mod.taste_model_predates_truncation_fix(old)
    assert not model_mod.taste_model_predates_truncation_fix(None)


def test_regression_models_are_never_flagged(cfg, monkeypatch):
    monkeypatch.setattr(cfg, "objective", "regression")
    _train(120)
    bundle = model_mod.load_model_bundle()
    assert bundle["lambdarank_truncation_level"] is None
    old = dict(bundle)
    del old["lambdarank_truncation_level"]
    assert not model_mod.taste_model_predates_truncation_fix(old)


def test_heavy_run_retrains_a_stale_model_instead_of_reusing_it(cfg, monkeypatch, tmp_path):
    """force=true / imdb_url runs must not rescore with a pre-fix model."""
    from app.core.config import get_settings
    from app.services import pipeline

    # The run reads the stored rated set and writes the seen-ID ledger under
    # cache_dir; keep both out of the real data/cache, where test IDs would be
    # excluded from recommendations for good.
    monkeypatch.setattr(get_settings().data, "cache_dir", str(tmp_path / "cache"))
    _train(120)
    bundle = model_mod.load_model_bundle()
    del bundle["lambdarank_truncation_level"]
    with open(model_mod.MODEL_PATH, "wb") as f:
        pickle.dump(bundle, f)
    monkeypatch.setattr(model_mod, "_bundle_memo", None)

    trained = []

    class _StopError(Exception):
        pass

    def fake_train(*args, **kwargs):
        trained.append(True)
        raise _StopError

    titles = _titles(120)
    monkeypatch.setattr(pipeline, "train_taste_model", fake_train)
    monkeypatch.setattr(pipeline, "load_watchlist", lambda *a, **k: titles)
    monkeypatch.setattr(pipeline, "get_dismissed_ids", lambda: set())
    monkeypatch.setattr(
        pipeline, "load_candidates_from_datasets", lambda excluded: ([], {}, {}, {}, {})
    )
    monkeypatch.setattr(
        "app.services.implicit_signals.build_implicit_training_rows", lambda taste: []
    )
    monkeypatch.setattr(pipeline, "_claim_run_slot", lambda heavy: None)
    monkeypatch.setattr(pipeline, "_release_run_slot", lambda error: None)
    with pytest.raises(_StopError):
        pipeline.run_pipeline(force=True)
    assert trained, "a pre-fix model was reused instead of retrained"
