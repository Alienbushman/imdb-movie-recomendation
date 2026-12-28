"""Taste model training, persistence, prediction, and evaluation.

Major changes in this revision:

- **Objective** — ``rating`` (default) predicts the user's rating: the IMDb rating with
  small corrections plus trees for the rest, see ``rating_model.py``. T1.1's
  ``lambdarank`` and the older ``regression`` stay available through ``model.objective``.
  Measured without leaks, both rank later ratings worse than the plain IMDb rating does.
- **T1.3** — Temporal holdout. A check model is fitted on the oldest rated titles by
  ``date_rated`` and tested on the most recent ``test_size`` fraction, next to the plain
  IMDb rating. The model that is saved is then fitted on every rating.
- **T1.4** — Recency decay. Each training row gets a sample weight
  ``exp(-days_since / half_life)`` so old ratings stop dominating once your
  taste shifts.
- **T2.8 / T3.13** — Implicit-negative augmentation. ``extra_training_rows``
  accepts pre-built ``(FeatureVector, label, weight, source)`` rows from
  dismissals and frontend feedback so they participate in fitting.
- **T2.9** — K-fold CV (expanding-window temporal or random), a diagnostic. Also
  available on its own via ``cross_validate``.
- **T1.2** — Optuna TPE search over the LGB hyperparameter space when
  ``model.optuna.enabled``, judged on the newest part of the training titles and not on
  the held-out ones. Best params get persisted next to the model.
- **T1.5** — SHAP TreeExplainer is built at training time and pickled with
  the model so per-recommendation explanations can be re-ranked by actual
  feature contribution (see ``recommend.py``).
- **T2.7** — ``predict_leaf_indices`` returns the trained model's tree-leaf
  matrix for use in the leaf-embedding similarity engine.

The N806 ``per-file-ignores`` for uppercase ``X`` matrices (ML convention)
stays.
"""

from __future__ import annotations

import logging
import math
import os
import pickle
import shutil
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import lightgbm as lgb
import numpy as np
import pandas as pd

from app.core.config import PROJECT_ROOT, ModelConfig, get_settings
from app.models.schemas import FeatureVector, RatedTitle, TasteProfile
from app.services.double_entries import work_of
from app.services.eval_metrics import (
    average_precision_at_k,
    mrr,
    ndcg_at_k_from_scores,
    spearman_corr,
)
from app.services.features import (
    build_taste_profile,
    features_to_dataframe,
    held_out_to_features,
    rated_title_to_features,
)
from app.services.rating_model import (
    RATING_COLUMN,
    AnchoredRatingModel,
    ImdbLine,
    rests_on_own_ratings,
)

logger = logging.getLogger(__name__)

MODEL_PATH = PROJECT_ROOT / "data" / "taste_model.pkl"

# Label gain for lambdarank: 2^rating - 1 over the full 0-10 IMDB rating scale,
# so a rating of 10 weighs ~4× more than a 9 (matching the user's own intent
# when they pick a 10/10).
_LABEL_GAIN = [float(2**i - 1) for i in range(11)]


# ---------------------------------------------------------------------------
# Container types
# ---------------------------------------------------------------------------


@dataclass
class ExtraTrainingRow:
    """Auxiliary training row produced from dismissals (T2.8) or feedback (T3.13).

    These rows participate in the model fit but at a lower ``weight`` than
    explicit user ratings (which carry weight 1.0 modulo recency decay).
    """

    feature_vector: FeatureVector
    label: float
    weight: float
    source: str  # "dismissal" | "feedback_up" | "feedback_down" | "feedback_not_interested"


@dataclass
class TrainResult:
    """Bundle returned by ``train_taste_model``.

    ``model`` is whichever LGB estimator was actually fitted (Ranker or
    Regressor). ``metrics`` carries every ranking and regression metric we
    compute; ``best_params`` is non-empty when Optuna ran.
    """

    model: Any
    feature_names: list[str]
    taste: TasteProfile
    metrics: dict[str, float]
    best_params: dict[str, Any]
    has_shap: bool


# ---------------------------------------------------------------------------
# Splits
# ---------------------------------------------------------------------------


def _date_key(t: RatedTitle) -> str:
    """Date-rated extraction. Falls back to release_date / year for sorting."""
    return t.date_rated or t.release_date or (str(t.year) if t.year else "")


def _temporal_split_indices(
    titles: Sequence[RatedTitle], test_size: float
) -> tuple[list[int], list[int]]:
    """Return (train_idx, test_idx) where test is the most-recent fraction.

    Stable sort on (date_rated, imdb_id) so re-runs are deterministic even
    when several ratings share a date.
    """
    order = sorted(range(len(titles)), key=lambda i: (_date_key(titles[i]), titles[i].imdb_id))
    n_test = max(1, int(round(len(titles) * test_size)))
    n_train = len(titles) - n_test
    if n_train < 1:
        # Pathologically few ratings — give 1 row to each side
        n_train = 1
        n_test = max(1, len(titles) - 1)
    return order[:n_train], order[-n_test:]


def _random_split_indices(n: int, test_size: float, seed: int) -> tuple[list[int], list[int]]:
    if n < 2:  # as in the temporal split, the only title sits on both sides
        return [0], [0]
    rng = np.random.default_rng(seed)
    perm = rng.permutation(n)
    n_test = max(1, int(round(n * test_size)))
    return perm[:-n_test].tolist(), perm[-n_test:].tolist()


def _split_indices(titles: Sequence[RatedTitle], cfg: ModelConfig) -> tuple[list[int], list[int]]:
    """(train_idx, test_idx) as configured under ``model.split``."""
    if cfg.split.mode == "temporal":
        return _temporal_split_indices(titles, cfg.test_size)
    return _random_split_indices(len(titles), cfg.test_size, cfg.random_state)


def _expanding_window_folds(n: int, n_folds: int) -> list[tuple[list[int], list[int]]]:
    """Temporal CV: each fold predicts the next chunk after seeing prior chunks.

    Indices assume the input is already sorted ascending by date.
    """
    fold_size = max(1, n // (n_folds + 1))
    folds = []
    for f in range(n_folds):
        end_train = fold_size * (f + 1)
        end_test = min(n, end_train + fold_size)
        if end_train >= n or end_test <= end_train:
            break
        folds.append((list(range(end_train)), list(range(end_train, end_test))))
    return folds


# ---------------------------------------------------------------------------
# Recency decay (T1.4)
# ---------------------------------------------------------------------------


def _parse_date(d: str | None) -> datetime | None:
    if not d:
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d %b %Y", "%Y"):
        try:
            return datetime.strptime(d, fmt)
        except ValueError:
            continue
    return None


def _rated_in(titles: Sequence[RatedTitle]) -> np.ndarray:
    """The year each title was rated in, NaN if unknown."""
    dates = [_parse_date(t.date_rated) for t in titles]
    return np.array([d.year if d else np.nan for d in dates], dtype=float)


def _compute_recency_weights(
    titles: Sequence[RatedTitle],
    half_life_days: int,
    min_weight: float,
    fallback_weight: float,
) -> np.ndarray:
    """exp(-days_since_rated / half_life) clamped to [min_weight, 1.0]."""
    dates = [_parse_date(t.date_rated) for t in titles]
    valid = [d for d in dates if d is not None]
    if not valid:
        return np.full(len(titles), fallback_weight, dtype=float)
    ref = max(valid)
    weights = np.empty(len(titles), dtype=float)
    for i, d in enumerate(dates):
        if d is None:
            weights[i] = fallback_weight
        else:
            age_days = max(0.0, (ref - d).total_seconds() / 86400.0)
            w = math.exp(-age_days / max(1.0, half_life_days))
            weights[i] = max(min_weight, min(1.0, w))
    return weights


def _rating_weights(titles: Sequence[RatedTitle], cfg: ModelConfig) -> np.ndarray:
    """What each rating counts for in a fit on these titles: 1, or less with age (T1.4)."""
    if not cfg.decay.enabled:
        return np.ones(len(titles), dtype=float)
    return _compute_recency_weights(
        titles, cfg.decay.half_life_days, cfg.decay.min_weight, cfg.decay.fallback_weight
    )


# ---------------------------------------------------------------------------
# Core fit primitive
# ---------------------------------------------------------------------------


def lgb_params(cfg: ModelConfig) -> dict[str, Any]:
    """The configured LightGBM hyperparameters, as ``_fit_estimator`` takes them."""
    return {
        "n_estimators": cfg.n_estimators,
        "learning_rate": cfg.learning_rate,
        "max_depth": cfg.max_depth,
        "num_leaves": cfg.num_leaves,
        "min_child_samples": cfg.min_child_samples,
        "reg_alpha": cfg.reg_alpha,
        "reg_lambda": cfg.reg_lambda,
        "feature_fraction": cfg.feature_fraction,
        "bagging_fraction": cfg.bagging_fraction,
        "bagging_freq": cfg.bagging_freq,
        "random_state": cfg.random_state,
        "lambdarank_truncation_level": cfg.lambdarank_truncation_level,
    }


def fit_titles(titles: list[RatedTitle]) -> tuple[Any, list[str], TasteProfile]:
    """Fit the configured model on these titles alone and save nothing, for the evaluation."""
    cfg = get_settings().model
    taste = build_taste_profile(titles)
    table = features_to_dataframe([rated_title_to_features(t, taste) for t in titles])
    names = _model_columns(table, cfg.objective)
    labels = np.array([float(t.user_rating) for t in titles])
    model = _fit_estimator(
        table[names],
        labels,
        _rating_weights(titles, cfg),
        _rated_in(titles),
        objective=cfg.objective,
        params=lgb_params(cfg),
    )
    return model, names, taste


def _features_knowing(
    titles: list[RatedTitle], index: list[int], genre_pairs: list[str], *people: Any
) -> pd.DataFrame:
    """Every title's features as they look when only the titles in ``index`` have been rated.

    Whatever is held out must not leave a trace. With the profile of all titles, a held-out
    film sat inside its own director's average and the held-out check read 0.58 where the
    honest figure was about 0.4. (Which genre pairs exist gives no rating away.)
    """
    known = set(index)
    profile = build_taste_profile([titles[i] for i in index], *people).model_copy(
        update={"genre_pairs": genre_pairs}
    )
    return features_to_dataframe(
        [
            (rated_title_to_features if i in known else held_out_to_features)(title, profile)
            for i, title in enumerate(titles)
        ]
    )


def _model_columns(table: pd.DataFrame, objective: str) -> list[str]:
    """The columns a model with this objective may learn from.

    ``rating`` drops what is computed from the user's own ratings (each rated title sits
    inside its own director's average, so those columns hand the model the answer in
    training and mislead it afterwards) and what never varies among the rated titles.
    """
    if objective != "rating":
        return list(table.columns)
    varies = table.nunique(dropna=False) > 1
    return [
        c
        for c in table.columns
        if c == RATING_COLUMN or (varies[c] and not rests_on_own_ratings(c))
    ]


def _fit_estimator(
    X_train: pd.DataFrame,
    y_train: np.ndarray,
    weights_train: np.ndarray,
    rated_in: np.ndarray | None = None,
    *,
    objective: str,
    params: dict[str, Any],
) -> Any:
    """Build and fit the estimator. Single-group setup for ranking.

    ``rated_in`` (see ``_rated_in``) matters to the ``rating`` objective alone.
    """
    common = dict(
        n_estimators=params["n_estimators"],
        learning_rate=params["learning_rate"],
        max_depth=params["max_depth"],
        num_leaves=params["num_leaves"],
        min_child_samples=params["min_child_samples"],
        reg_alpha=params["reg_alpha"],
        reg_lambda=params["reg_lambda"],
        feature_fraction=params["feature_fraction"],
        bagging_fraction=params["bagging_fraction"],
        # From a handful of rows LightGBM may draw none at all, and then it gives up.
        bagging_freq=params["bagging_freq"] if len(X_train) >= 10 else 0,
        random_state=params["random_state"],
        # Native missing-value handling; pair with NaN feature defaults (T2.10).
        zero_as_missing=False,
        # One thread: a couple of thousand rows gain nothing from more, and on a busy
        # machine LightGBM's threads wait for each other (50 trees: 0.1 s, or 19 s with 16).
        n_jobs=1,
        verbose=-1,
    )
    if objective == "rating":
        return AnchoredRatingModel.fit(X_train, y_train, weights_train, common, rated_in)
    if objective == "lambdarank":
        model = lgb.LGBMRanker(
            objective="lambdarank",
            label_gain=_LABEL_GAIN,
            lambdarank_truncation_level=_truncation_level(params, len(X_train)),
            **common,
        )
        # All rows form a single query group (single-user system).
        model.fit(
            X_train,
            y_train.astype(int),  # lambdarank wants integer relevance
            group=[len(X_train)],
            sample_weight=weights_train,
        )
    else:
        model = lgb.LGBMRegressor(objective="regression", **common)
        model.fit(X_train, y_train, sample_weight=weights_train)
    return model


def _truncation_level(params: dict[str, Any], group_size: int) -> int:
    """How many top rows of the query group LambdaRank learns to order.

    All rated titles form one query group, so LightGBM's default (30) would only
    teach the model to tell the user's ~30 best-rated titles from the rest: the
    output collapses to a few high scores and a flat floor. None (the default)
    means the whole group.
    """
    level = params.get("lambdarank_truncation_level")
    return max(1, int(level) if level else int(group_size))


def gives_ratings(model: Any) -> bool:
    """False for lambdarank, whose scores are relative. The pick step and the second opinion
    work on ratings, so they leave those alone."""
    return not isinstance(model, lgb.LGBMRanker)


def taste_model_needs_retraining(bundle: dict | None) -> bool:
    """True for a saved model that must not be reused: another objective, or the old bug.

    Changing ``model.objective`` changes what the score means (a rating or a relative
    rank), so scoring a run with the previous model would mix the two.
    """
    if not bundle:
        return False
    # The oldest files do not name their objective. They hold a regression model.
    if bundle.get("objective", "regression") != get_settings().model.objective:
        return True
    return taste_model_predates_truncation_fix(bundle)


def taste_model_predates_truncation_fix(bundle: dict | None) -> bool:
    """True for a saved lambdarank model trained before the truncation fix.

    Such a model was trained with LightGBM's default truncation of 30 and scores
    nearly every candidate on one flat floor. It must be retrained, not reused:
    a ``force`` or IMDb-fetch run would otherwise rescore with it and rewrite
    the same collapsed scores.
    """
    if not bundle:
        return False
    is_ranker = bundle.get("objective") == "lambdarank" or isinstance(
        bundle.get("model"), lgb.LGBMRanker
    )
    return is_ranker and "lambdarank_truncation_level" not in bundle


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


def _compute_holdout_metrics(
    y_true: np.ndarray, y_pred: np.ndarray, test_ids: list[str], k: int
) -> dict[str, float]:
    """All ranking + regression metrics we surface in logs and the eval CLI."""
    if len(y_true) == 0:
        return {}
    ndcg = ndcg_at_k_from_scores(y_true.tolist(), y_pred.tolist(), k)
    by_pred = [tid for _, tid in sorted(zip(y_pred.tolist(), test_ids), reverse=True)]
    relevant = {tid for tid, y in zip(test_ids, y_true) if y >= 7.0}
    ap = average_precision_at_k(by_pred, relevant, k)
    rr = mrr(by_pred, relevant)
    sp = spearman_corr(y_true.tolist(), y_pred.tolist())
    mae = float(np.mean(np.abs(y_pred - y_true)))
    rmse = float(np.sqrt(np.mean((y_pred - y_true) ** 2)))
    return {
        f"ndcg_at_{k}": float(ndcg),
        f"map_at_{k}": float(ap),
        "mrr": float(rr),
        "spearman": float(sp),
        "mae": mae,
        "rmse": rmse,
    }


# ---------------------------------------------------------------------------
# Training entrypoint
# ---------------------------------------------------------------------------


def train_taste_model(
    titles: list[RatedTitle],
    rated_actors: dict[str, list[str]] | None = None,
    rated_writers: dict[str, list[str]] | None = None,
    rated_composers: dict[str, list[str]] | None = None,
    rated_cinematographers: dict[str, list[str]] | None = None,
    extra_training_rows: list[ExtraTrainingRow] | None = None,
) -> tuple[Any, float, list[str], TasteProfile]:
    """Train a taste model and persist it.

    Backwards-compatible return shape: ``(model, mae, feature_names, taste)``.
    The full metric dict is available on the unpickled model bundle under
    ``metrics`` (and is logged at INFO).
    """
    if not titles:
        raise ValueError("No ratings found. Import your IMDb ratings first.")
    t0 = time.perf_counter()
    settings = get_settings()
    cfg = settings.model

    taste = build_taste_profile(
        titles, rated_actors, rated_writers, rated_composers, rated_cinematographers
    )
    logger.info(
        "Taste profile: %d directors, %d actors, %d writers, %d composers",
        len(taste.director_avg),
        len(taste.actor_avg),
        len(taste.writer_avg),
        len(taste.composer_avg),
    )

    # ------- Feature extraction for rated rows -------------------------------
    logger.info("Building feature vectors for %d rated titles", len(titles))
    rated_features = [rated_title_to_features(t, taste) for t in titles]
    df_rated = features_to_dataframe(rated_features)
    rated_labels = np.array([float(t.user_rating) for t in titles], dtype=float)

    # ------- Recency-decay weights (T1.4) ------------------------------------
    rated_weights = _rating_weights(titles, cfg)
    logger.info(
        "Row weights: decay=%s mean=%.3f min=%.3f max=%.3f",
        cfg.decay.enabled,
        float(rated_weights.mean()),
        float(rated_weights.min()),
        float(rated_weights.max()),
    )

    # ------- Extra rows from dismissals + feedback (T2.8, T3.13) -------------
    # A real rating replaces what a thumb or a dismissal said about the same work. Keeping
    # both would also tell the check below about titles it holds out.
    rated_works = {work_of(t.imdb_id) for t in titles}
    extra_training_rows = [
        r for r in extra_training_rows or [] if work_of(r.feature_vector.imdb_id) not in rated_works
    ]
    if extra_training_rows:
        df_extra = features_to_dataframe([r.feature_vector for r in extra_training_rows])
        extra_labels = np.array([r.label for r in extra_training_rows], dtype=float)
        extra_weights = np.array([r.weight for r in extra_training_rows], dtype=float)
        by_source: dict[str, int] = {}
        for r in extra_training_rows:
            by_source[r.source] = by_source.get(r.source, 0) + 1
        logger.info("Extra training rows merged: %s", by_source)
    else:
        # An empty slice keeps the feature dtypes. pd.DataFrame(columns=...) is
        # all-object, and under pandas 3 concatenating it turns every column of
        # X_train into object, which LightGBM rejects ("pandas dtypes must be
        # int, float or bool"): every retrain without dismissals or feedback.
        df_extra = df_rated.iloc[0:0]
        extra_labels = np.array([], dtype=float)
        extra_weights = np.array([], dtype=float)

    # ------- Split: rated rows split temporally/randomly --------------------
    train_idx, test_idx = _split_indices(titles, cfg)
    logger.info(
        "Split (%s): %d train (%s..%s), %d test (%s..%s)",
        cfg.split.mode,
        len(train_idx),
        _date_key(titles[train_idx[0]]),
        _date_key(titles[train_idx[-1]]),
        len(test_idx),
        _date_key(titles[test_idx[0]]),
        _date_key(titles[test_idx[-1]]),
    )

    people = (rated_actors, rated_writers, rated_composers, rated_cinematographers)

    def table_knowing(index: list[int]) -> pd.DataFrame:
        return _features_knowing(titles, index, taste.genre_pairs, *people)

    feature_names = _model_columns(df_rated, cfg.objective)
    # The extra rows were made with the profile of all titles. An objective that uses those
    # columns would learn about held-out titles from them, so there they stay out of every
    # test and only join the final model.
    n_extra = len(df_extra)
    n_extra_tested = 0 if any(map(rests_on_own_ratings, feature_names)) else n_extra

    def fit(table: pd.DataFrame, index: list[int], params: dict[str, Any], n: int) -> Any:
        """The model learned from these titles and the first ``n`` extra rows."""
        part = [titles[i] for i in index]
        return _fit_estimator(
            pd.concat([table.iloc[index], df_extra.iloc[:n]], ignore_index=True)[feature_names],
            np.concatenate([rated_labels[index], extra_labels[:n]]),
            np.concatenate([_rating_weights(part, cfg), extra_weights[:n]]),
            np.concatenate([_rated_in(part), np.full(n, np.nan)]),
            objective=cfg.objective,
            params=params,
        )

    # ------- Hyperparameter base + Optuna search (T1.2) ----------------------
    base_params = lgb_params(cfg)
    best_params: dict[str, Any] = {}
    if cfg.optuna.enabled:
        # Judged on a second split inside the training titles. The best of 25 tries on the
        # held-out titles would look better on those same titles than it really is.
        inner, tune = _split_indices([titles[i] for i in train_idx], cfg)
        inner_idx, tune_idx = [train_idx[i] for i in inner], [train_idx[i] for i in tune]
        table = table_knowing(inner_idx)
        best_params = _run_optuna(
            fit=lambda params: fit(table, inner_idx, params, n_extra_tested),
            X_tune=table.iloc[tune_idx][feature_names],
            y_tune=rated_labels[tune_idx],
            base_params=base_params,
            k=cfg.ndcg_at_k,
            n_trials=cfg.optuna.n_trials,
            timeout_seconds=cfg.optuna.timeout_seconds,
        )
        base_params.update(best_params)

    # ------- Held-out check --------------------------------------------------
    df_past = table_knowing(train_idx)
    X_test, y_test = df_past.iloc[test_idx][feature_names], rated_labels[test_idx]
    test_ids = [titles[i].imdb_id for i in test_idx]
    check = fit(df_past, train_idx, base_params, n_extra_tested)
    y_pred = np.asarray(check.predict(X_test), dtype=float)
    metrics = _compute_holdout_metrics(y_test, y_pred, test_ids, cfg.ndcg_at_k)
    # The number to beat: the IMDb rating itself, put on the user's scale by a line.
    line = ImdbLine(
        df_past[RATING_COLUMN].iloc[train_idx],
        rated_labels[train_idx],
        _rating_weights([titles[i] for i in train_idx], cfg),
    )
    baseline = _compute_holdout_metrics(
        y_test, line.predict(X_test[RATING_COLUMN]), test_ids, cfg.ndcg_at_k
    )
    metrics.update({f"imdb_{name}": value for name, value in baseline.items()})
    logger.info(
        "Held-out check (model / plain IMDb rating): %s",
        ", ".join(f"{name}={metrics[name]:.4f}/{value:.4f}" for name, value in baseline.items()),
    )

    # ------- Fit on every rating ---------------------------------------------
    logger.info(
        "Training LightGBM (%s) on %d titles and %d extra rows, %d columns: n_est=%d lr=%.4f "
        "num_leaves=%d max_depth=%d",
        cfg.objective,
        len(titles),
        len(extra_training_rows),
        len(feature_names),
        base_params["n_estimators"],
        base_params["learning_rate"],
        base_params["num_leaves"],
        base_params["max_depth"],
    )
    fit_start = time.perf_counter()
    model = fit(df_rated, list(range(len(titles))), base_params, n_extra)
    logger.info("Model fitting completed in %.2fs", time.perf_counter() - fit_start)

    # ------- Cross-validation (T2.9) ----------------------------------------
    cv_metrics: dict[str, float] = {}
    if cfg.cv.enabled:
        cv_metrics = _cross_validate(
            X_all=df_rated[feature_names],
            y_all=rated_labels,
            X_extra=df_extra.iloc[:n_extra_tested][feature_names],
            y_extra=extra_labels[:n_extra_tested],
            w_extra=extra_weights[:n_extra_tested],
            titles=titles,
            objective=cfg.objective,
            params=base_params,
            n_folds=cfg.cv.n_folds,
            strategy=cfg.cv.strategy,
            k=cfg.ndcg_at_k,
            table_knowing=table_knowing,
        )
        logger.info(
            "CV metrics (%d folds, %s): %s",
            cfg.cv.n_folds,
            cfg.cv.strategy,
            ", ".join(f"{k}={v:.4f}" for k, v in cv_metrics.items()),
        )

    # ------- SHAP explainer (T1.5) ------------------------------------------
    shap_explainer = None
    if cfg.shap.enabled:
        try:
            import shap

            shap_explainer = shap.TreeExplainer(getattr(model, "booster", model))
            logger.info("SHAP TreeExplainer built (%d features).", len(feature_names))
        except Exception as e:  # noqa: BLE001
            logger.warning("SHAP explainer not available — falling back to heuristic: %s", e)

    # ------- Persist --------------------------------------------------------
    _save_model_bundle(
        {
            "model": model,
            "feature_names": feature_names,
            "taste_profile": taste.model_dump(),
            "objective": cfg.objective,
            "metrics": metrics,
            "cv_metrics": cv_metrics,
            "best_params": best_params,
            "trained_at": datetime.utcnow().isoformat() + "Z",
            "shap_explainer": shap_explainer,
            "label_gain": _LABEL_GAIN if cfg.objective == "lambdarank" else None,
            # Its presence marks a model trained after the truncation fix
            # (see taste_model_predates_truncation_fix).
            "lambdarank_truncation_level": (
                model.get_params().get("lambdarank_truncation_level")
                if cfg.objective == "lambdarank"
                else None
            ),
        }
    )
    logger.info(
        "Model saved to %s (%.1f KB) — total training time: %.2fs",
        MODEL_PATH,
        MODEL_PATH.stat().st_size / 1024,
        time.perf_counter() - t0,
    )

    # Legacy return: keep MAE as the second slot so existing callers don't
    # break, but the real signal now lives in metrics[].
    mae = metrics.get("mae", float("nan"))
    return model, mae, feature_names, taste


# ---------------------------------------------------------------------------
# Optuna (T1.2)
# ---------------------------------------------------------------------------


def _run_optuna(
    *,
    fit: Callable[[dict[str, Any]], Any],
    X_tune: pd.DataFrame,
    y_tune: np.ndarray,
    base_params: dict[str, Any],
    k: int,
    n_trials: int,
    timeout_seconds: int,
) -> dict[str, Any]:
    """TPE search for the parameters whose ``fit`` gets the best NDCG@k on the tuning titles."""
    try:
        import optuna
    except ImportError:
        logger.warning("Optuna not installed — skipping hyperparameter search.")
        return {}

    optuna.logging.set_verbosity(optuna.logging.WARNING)

    def _objective(trial: optuna.trial.Trial) -> float:
        params = dict(base_params)
        params.update(
            num_leaves=trial.suggest_int("num_leaves", 15, 127),
            learning_rate=trial.suggest_float("learning_rate", 1e-3, 0.2, log=True),
            n_estimators=trial.suggest_int("n_estimators", 100, 1000),
            min_child_samples=trial.suggest_int("min_child_samples", 3, 30),
            reg_alpha=trial.suggest_float("reg_alpha", 1e-8, 10.0, log=True),
            reg_lambda=trial.suggest_float("reg_lambda", 1e-8, 10.0, log=True),
            feature_fraction=trial.suggest_float("feature_fraction", 0.6, 1.0),
            bagging_fraction=trial.suggest_float("bagging_fraction", 0.6, 1.0),
        )
        try:
            preds = np.asarray(fit(params).predict(X_tune), dtype=float)
            return float(ndcg_at_k_from_scores(y_tune.tolist(), preds.tolist(), k))
        except Exception:
            return 0.0

    logger.info("Running Optuna TPE search: %d trials, timeout=%ds", n_trials, timeout_seconds)
    study = optuna.create_study(direction="maximize", sampler=optuna.samplers.TPESampler(seed=42))
    study.optimize(_objective, n_trials=n_trials, timeout=timeout_seconds, show_progress_bar=False)
    logger.info(
        "Optuna best NDCG@%d=%.4f after %d trials. Best params: %s",
        k,
        study.best_value,
        len(study.trials),
        study.best_params,
    )
    return study.best_params


# ---------------------------------------------------------------------------
# Cross-validation (T2.9)
# ---------------------------------------------------------------------------


def _cross_validate(
    *,
    X_all: pd.DataFrame,
    y_all: np.ndarray,
    X_extra: pd.DataFrame,
    y_extra: np.ndarray,
    w_extra: np.ndarray,
    titles: list[RatedTitle],
    objective: str,
    params: dict[str, Any],
    n_folds: int,
    strategy: str,
    k: int,
    table_knowing: Callable[[list[int]], pd.DataFrame] | None = None,
) -> dict[str, float]:
    """Return mean/std NDCG@k across folds.

    ``table_knowing(rows)`` gives the features as they look when only those titles have been
    rated. Without it every fold uses ``X_all``, which is only honest if no column in there
    was computed from the ratings.
    """
    if strategy == "temporal":
        order = sorted(range(len(titles)), key=lambda i: (_date_key(titles[i]), titles[i].imdb_id))
        folds = _expanding_window_folds(len(titles), n_folds)
    else:  # random
        rng = np.random.default_rng(params.get("random_state", 42))
        order = rng.permutation(len(titles)).tolist()
        fold_size = max(1, len(titles) // n_folds)
        folds = [
            (
                list(range(0, f * fold_size)) + list(range((f + 1) * fold_size, len(titles))),
                list(range(f * fold_size, (f + 1) * fold_size)),
            )
            for f in range(n_folds)
        ]
    rated_in = _rated_in(titles)

    scores: list[float] = []
    for fi, (train, test) in enumerate(folds):
        if not train or not test:
            continue
        tr, te = [order[i] for i in train], [order[i] for i in test]
        weights = _rating_weights([titles[i] for i in tr], get_settings().model)
        try:
            table = X_all if table_knowing is None else table_knowing(tr)[X_all.columns]
            m = _fit_estimator(
                pd.concat([table.iloc[tr], X_extra], ignore_index=True),
                np.concatenate([y_all[tr], y_extra]),
                np.concatenate([weights, w_extra]),
                np.concatenate([rated_in[tr], np.full(len(y_extra), np.nan)]),
                objective=objective,
                params=params,
            )
            preds = np.asarray(m.predict(table.iloc[te]), dtype=float)
            score = ndcg_at_k_from_scores(y_all[te].tolist(), preds.tolist(), k)
            scores.append(float(score))
            logger.info("CV fold %d/%d: NDCG@%d=%.4f", fi + 1, len(folds), k, score)
        except Exception as e:  # noqa: BLE001
            logger.warning("CV fold %d failed: %s", fi + 1, e)

    if not scores:
        return {}
    return {
        f"cv_ndcg_at_{k}_mean": float(np.mean(scores)),
        f"cv_ndcg_at_{k}_std": float(np.std(scores)),
        "cv_folds_completed": float(len(scores)),
    }


def cross_validate(
    titles: list[RatedTitle],
    rated_actors: dict[str, list[str]] | None = None,
    n_folds: int = 5,
    strategy: str = "temporal",
) -> dict[str, float]:
    """Public CV entry point. Builds features, then dispatches to _cross_validate.

    For fewer than 100 ratings a leave-one-out schedule is used automatically
    (each fold tests a single title) regardless of the requested n_folds.
    """
    settings = get_settings()
    cfg = settings.model
    taste = build_taste_profile(titles, rated_actors)

    def table_knowing(index: list[int]) -> pd.DataFrame:
        return _features_knowing(titles, index, taste.genre_pairs, rated_actors)

    df = features_to_dataframe([rated_title_to_features(t, taste) for t in titles])
    y = np.array([float(t.user_rating) for t in titles], dtype=float)
    params = lgb_params(cfg)
    # LOO fallback: with fewer than 100 ratings, each fold tests a single title
    # so every data point is evaluated exactly once.
    effective_n_folds = max(1, len(titles) - 1) if len(titles) < 100 else n_folds
    if effective_n_folds != n_folds:
        logger.info(
            "LOO CV fallback: %d ratings < 100, using %d folds instead of %d",
            len(titles),
            effective_n_folds,
            n_folds,
        )
    df = df[_model_columns(df, cfg.objective)]
    return _cross_validate(
        X_all=df,
        y_all=y,
        X_extra=df.iloc[0:0],  # keeps the dtypes; see train_taste_model
        y_extra=np.array([]),
        w_extra=np.array([]),
        titles=titles,
        objective=cfg.objective,
        params=params,
        n_folds=effective_n_folds,
        strategy=strategy,
        k=cfg.ndcg_at_k,
        table_knowing=table_knowing,
    )


# ---------------------------------------------------------------------------
# Persistence + prediction
# ---------------------------------------------------------------------------


def _save_model_bundle(bundle: dict) -> None:
    """Replace the model file in one step: visitors' requests read it while a run is saving."""
    MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    new = MODEL_PATH.with_name(f"{MODEL_PATH.name}.{os.getpid()}.tmp")
    try:
        with open(new, "wb") as f:
            pickle.dump(bundle, f)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.replace(new, MODEL_PATH)
        except OSError:  # Windows replaces no file that is open
            shutil.copyfile(new, MODEL_PATH)
    finally:
        with suppress(OSError):
            new.unlink(missing_ok=True)


def load_taste_model() -> tuple[Any, list[str], TasteProfile] | None:
    """Load a previously trained model and taste profile from disk.

    Backwards compatible with the pre-refactor pickle format that did not
    contain ``objective`` / ``metrics`` / ``shap_explainer`` keys.
    """
    if not MODEL_PATH.exists():
        logger.info("No saved model found at %s", MODEL_PATH)
        return None
    t0 = time.perf_counter()
    with open(MODEL_PATH, "rb") as f:
        data = pickle.load(f)  # noqa: S301
    taste_data = data.get("taste_profile")
    taste = TasteProfile(**taste_data) if taste_data else TasteProfile()
    logger.info(
        "Loaded model from %s in %.2fs — objective=%s, %d features, NDCG=%.4f",
        MODEL_PATH,
        time.perf_counter() - t0,
        data.get("objective", "regression"),
        len(data["feature_names"]),
        data.get("metrics", {}).get(
            f"ndcg_at_{get_settings().model.ndcg_at_k}",
            data.get("metrics", {}).get("ndcg_at_10", float("nan")),
        ),
    )
    return data["model"], data["feature_names"], taste


# load_model_bundle memo: ((path, mtime_ns, size), bundle) of the last load.
_bundle_lock = threading.Lock()
_bundle_memo: tuple[tuple[str, int, int], dict] | None = None


def load_model_bundle() -> dict | None:
    """Return the full pickle dict (model, metrics, shap_explainer, ...).

    Used by recommend.py for SHAP-based explanations and by the eval CLI.

    Memoised on the model file's (path, mtime, size): POST /recommendations/filter
    calls this on every request, and it used to unpickle the model and its SHAP
    explainer each time. A retrain rewrites the file, which moves its mtime and
    reloads it. The returned dict is shared between callers: treat it as read-only.
    """
    global _bundle_memo
    path = MODEL_PATH
    try:
        st = path.stat()
    except FileNotFoundError:
        with _bundle_lock:
            _bundle_memo = None
        return None
    key = (str(path), st.st_mtime_ns, st.st_size)
    with _bundle_lock:
        if _bundle_memo is not None and _bundle_memo[0] == key:
            return _bundle_memo[1]
        with open(path, "rb") as f:
            bundle = pickle.load(f)  # noqa: S301
        _bundle_memo = (key, bundle)
        return bundle


def _feature_chunks(
    features: list[FeatureVector], feature_names: list[str], size: int = 20_000
) -> Iterator[pd.DataFrame]:
    """Model input for many titles, a slice at a time.

    The whole catalogue as one table is 140,000 rows by some 260 columns.
    """
    for start in range(0, len(features), size):
        table = features_to_dataframe(features[start : start + size])
        missing = [c for c in feature_names if c not in table.columns]
        if missing:
            logger.debug("Adding %d missing columns: %s", len(missing), missing)
            table = table.assign(**{c: float("nan") for c in missing})
        yield table[feature_names]


def predict_scores(
    model: Any,
    feature_names: list[str],
    features: list[FeatureVector],
) -> list[float]:
    """Predict scores on the 1-10 scale for a list of feature vectors.

    For ``rating`` and ``regression`` the output is an expected rating, clipped to [1, 10].
    For ``lambdarank``, the model output is an unbounded relevance score (not
    a 1-10 rating). We rescale to the 1-10 display range using min-max over
    the batch so the UI score chips stay comparable to the legacy pipeline.
    """
    if not features:
        return []
    t0 = time.perf_counter()
    raw = np.concatenate(
        [
            np.asarray(model.predict(X), dtype=float)
            for X in _feature_chunks(features, feature_names)
        ]
    )

    is_ranker = isinstance(model, lgb.LGBMRanker)
    if is_ranker and raw.size > 1:
        lo, hi = float(np.nanmin(raw)), float(np.nanmax(raw))
        if hi > lo:
            scores_arr = 1.0 + 9.0 * (raw - lo) / (hi - lo)
        else:
            scores_arr = np.full_like(raw, 5.0)
    else:
        scores_arr = np.clip(raw, 1.0, 10.0)

    scores = [float(s) for s in scores_arr]
    threshold = get_settings().recommendations.min_predicted_score
    logger.info(
        "Predicted scores for %d candidates in %.2fs — mean=%.2f median=%.2f min=%.2f "
        "max=%.2f, %d at or above min_predicted_score %.1f (ranker=%s)",
        len(scores),
        time.perf_counter() - t0,
        float(np.mean(scores_arr)),
        float(np.median(scores_arr)),
        float(np.min(scores_arr)),
        float(np.max(scores_arr)),
        int(np.count_nonzero(scores_arr >= threshold)),
        threshold,
        is_ranker,
    )
    return scores


def predict_leaf_indices(
    model: Any,
    feature_names: list[str],
    features: list[FeatureVector],
) -> np.ndarray:
    """T2.7: Return the tree-leaf assignment matrix for similarity work.

    Shape is (n_candidates, n_trees), dtype=int32. Two titles ending in the
    same leaf in many trees are similar in a richer sense than the legacy
    Jaccard overlap.
    """
    if not features:
        return np.zeros((0, 0), dtype=np.int32)
    # Every model class here exposes pred_leaf.
    return np.concatenate(
        [
            np.asarray(model.predict(X, pred_leaf=True), dtype=np.int32)
            for X in _feature_chunks(features, feature_names)
        ]
    )


def get_feature_importances(
    model: Any,
    feature_names: list[str],
) -> dict[str, float]:
    """Return feature importances as a name→fraction dict.

    Works for both LGBMRegressor and LGBMRanker (same attribute name).
    """
    importances = model.feature_importances_
    total = float(sum(importances))
    if total == 0:
        return {}
    return {
        name: float(imp / total)
        for name, imp in sorted(zip(feature_names, importances), key=lambda x: x[1], reverse=True)
    }


# ---------------------------------------------------------------------------
# SHAP-based per-row explanations (T1.5)
# ---------------------------------------------------------------------------


def explain_predictions(
    bundle: dict,
    features: list[FeatureVector],
    top_k: int = 3,
) -> list[list[tuple[str, float]]]:
    """Return per-row top-k (feature_name, signed_contribution) tuples.

    Falls back to feature_importance-weighted heuristic if no SHAP explainer
    is available (e.g. the model was trained before T1.5).
    """
    if not features:
        return []
    explainer = bundle.get("shap_explainer")
    feature_names = bundle["feature_names"]
    df = features_to_dataframe(features)
    missing = [c for c in feature_names if c not in df.columns]
    if missing:
        df = df.assign(**{c: float("nan") for c in missing})
    df = df[feature_names]

    if explainer is None:
        # Fallback: use global importances weighted by feature value
        importances = get_feature_importances(bundle["model"], feature_names)
        out: list[list[tuple[str, float]]] = []
        for _, row in df.iterrows():
            scored = [
                (name, float(row[name]) * importances.get(name, 0.0))
                for name in feature_names
                if name in row
            ]
            scored.sort(key=lambda x: abs(x[1]), reverse=True)
            out.append(scored[:top_k])
        return out

    try:
        shap_values = explainer.shap_values(df)
    except Exception as e:  # noqa: BLE001
        logger.warning("SHAP shap_values() failed, falling back: %s", e)
        return explain_predictions({**bundle, "shap_explainer": None}, features, top_k)

    out: list[list[tuple[str, float]]] = []
    sv = np.asarray(shap_values)
    if sv.ndim == 3:
        # Multi-output (shouldn't happen for ranking/regression but defend)
        sv = sv[:, :, 0]
    if isinstance(bundle["model"], AnchoredRatingModel):
        # SHAP only knows the trees. The other half of the prediction is a sum of terms.
        facts = bundle["model"].base.contributions(df)
        sv = sv + facts.reindex(columns=feature_names, fill_value=0.0).to_numpy()
    for row_idx in range(sv.shape[0]):
        contribs = list(zip(feature_names, [float(x) for x in sv[row_idx]]))
        contribs.sort(key=lambda x: abs(x[1]), reverse=True)
        out.append(contribs[:top_k])
    return out
