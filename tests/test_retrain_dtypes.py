"""Retraining with no dismissals or feedback rows, under pandas 3.

The empty "extra rows" frame was built with pd.DataFrame(columns=...), which is
all-object. Under pandas 3, concatenating it onto the rated rows turned every
feature column into object and LightGBM refused to fit ("pandas dtypes must be
int, float or bool"), so a retrain without extra rows failed, and every
cross-validation fold failed (and was skipped) for the same reason.

Small and offline: synthetic ratings, a tiny forest, the model file in tmp_path.
"""

from __future__ import annotations

import pytest

import app.services.model as model_mod
from app.core.config import get_settings
from app.models.schemas import RatedTitle

GENRES = [["Drama"], ["Comedy"], ["Horror"], ["Drama", "Romance"], ["Action"]]


def _titles(n: int) -> list[RatedTitle]:
    return [
        RatedTitle(
            imdb_id=f"tt{i:07d}",
            title=f"Title {i}",
            original_title=f"Title {i}",
            title_type="movie",
            user_rating=1 + (i * 7) % 10,
            date_rated=f"{2010 + i // 12}-{i % 12 + 1:02d}-01",
            imdb_rating=5.0 + (i % 5),
            runtime_mins=80 + i,
            year=1980 + i,
            genres=GENRES[i % len(GENRES)],
            num_votes=1000 * (i + 1),
            release_date=f"{1980 + i}-01-01",
            directors=[f"Director {i % 4}"],
            url=f"https://www.imdb.com/title/tt{i:07d}/",
        )
        for i in range(n)
    ]


@pytest.fixture(autouse=True)
def small_model(tmp_path, monkeypatch):
    cfg = get_settings().model
    monkeypatch.setattr(cfg, "n_estimators", 10)
    monkeypatch.setattr(cfg.shap, "enabled", False)
    monkeypatch.setattr(cfg.optuna, "enabled", False)
    monkeypatch.setattr(model_mod, "MODEL_PATH", tmp_path / "taste_model.pkl")
    monkeypatch.setattr(model_mod, "_bundle_memo", None)


def test_retrain_without_extra_rows_fits_and_saves():
    model, _, feature_names, _ = model_mod.train_taste_model(_titles(40), extra_training_rows=[])
    assert model is not None
    assert model_mod.MODEL_PATH.exists()
    assert model_mod.load_model_bundle()["feature_names"] == feature_names


def test_cross_validation_folds_fit_without_extra_rows():
    metrics = model_mod.cross_validate(_titles(12), n_folds=3)
    assert metrics.get("cv_folds_completed", 0) > 0
