"""The default taste model: expected rating = adjusted IMDb rating + boosted trees.

Why this shape. The IMDb rating alone is a hard baseline to beat with about 2,000 ratings,
and a model that has to rediscover it wastes most of its data doing so. So the first part
is a straight line on the IMDb rating with small corrections for public facts: votes, age,
length, type, genre. The trees then learn what that misses, mostly from the trait
descriptions. With nothing useful to add, both add nothing and the prediction falls back to
the line. The output is a rating on the user's own 1-10 scale, not a relative score.

The two parts are good at different things. On ratings made later than the training data
nearly all of the gain in ranking over the plain IMDb rating comes from the corrections; on
titles held out at random most of it comes from the trees. On the newest 215 ratings, the final
check, there was no gain: 0.55 for the IMDb rating and for the first part alone, 0.51 for both
parts together (rank correlation, difference within the noise).

Neither part ever sees a column built from the user's own ratings (``director_taste_score``
and friends, see ``rests_on_own_ratings``). A rated title is part of its own director's
average, so in training those columns give the answer away. In the old model one top rating
was enough to fill the list with the same director.
"""

from __future__ import annotations

from typing import Any

import lightgbm as lgb
import numpy as np
import pandas as pd

RATING_COLUMN = "imdb_rating"
# Weight of the second copy of each described title, with its description blanked out.
# Without these rows LightGBM never meets a missing trait in training and silently reads
# one as 0, i.e. "not dark, not funny, not anything" for every undescribed title.
BLANKED_COPY_WEIGHT = 0.25

# How firmly each kind of correction is held at zero (ridge penalties on standardised
# columns). They were chosen on ratings made later than the training data; half or double
# these values work about as well.
FACT_PENALTY, TYPE_PENALTY, GENRE_PENALTY, YEAR_PENALTY = 260.0, 1400.0, 1700.0, 19.0
# The slope of the line itself is held at one rating point per IMDb point, as if ten more
# ratings said so. It only matters with a handful of ratings, where chance can turn the
# line downwards and put the worst titles first.
LINE_PENALTY = 10.0


def is_description_column(name: str) -> bool:
    return name.startswith(("trait_", "topic_"))


def rests_on_own_ratings(name: str) -> bool:
    """True for columns computed from the user's ratings of a title's people, genres or keywords."""
    return (
        "_taste_" in name
        or name.startswith("has_known_")
        or name.endswith("_affinity")
        or name.startswith("keyword_")
    )


class ImdbLine:
    """The user's rating as a straight line on the IMDb rating: the baseline to beat.

    A title without an IMDb rating (a few rated shorts have none) is read as an average
    one. It must not reach the fit as NaN, where one such title would spoil the line for all.
    """

    def __init__(self, rating: np.ndarray, y: np.ndarray, weights: np.ndarray) -> None:
        rating, known = np.asarray(rating, dtype=float), np.isfinite(rating)
        self.typical = (
            float(np.average(rating[known], weights=weights[known])) if known.any() else 0.0
        )
        self.slope, self.intercept = 0.0, float(np.average(y, weights=weights))
        if known.sum() >= 2 and np.ptp(rating[known]) > 0:
            # polyfit squares its weights, hence the root.
            slope, intercept = np.polyfit(rating[known], y[known], 1, w=np.sqrt(weights[known]))
            self.slope, self.intercept = float(slope), float(intercept)

    def predict(self, rating: np.ndarray) -> np.ndarray:
        rating = np.asarray(rating, dtype=float)
        return self.intercept + self.slope * np.where(np.isfinite(rating), rating, self.typical)


class AdjustedImdb:
    """A straight line on the IMDb rating plus restrained corrections for public facts.

    Ridge regression. The line itself is nearly free, everything else is held back.
    ``rated_in`` (the year each rating was given, NaN if unknown) gets a level per year: the
    user was stricter in some years than in others, and without the levels that ends up in
    the corrections for whatever they watched then. Predictions leave the levels out.
    """

    def __init__(
        self, table: pd.DataFrame, y: np.ndarray, weights: np.ndarray, rated_in: np.ndarray
    ) -> None:
        facts = _facts(table)
        # Plain numbers: a pandas object in the saved model can stop it from loading after an
        # update, or on a computer without the packages that this pandas happened to use.
        self.typical = facts.mean().fillna(0.0).to_dict()
        self.low, self.high = facts.min().to_dict(), facts.max().to_dict()
        self.sources, penalties, design = self._design(table)
        self.mean, spread = design.mean(axis=0), design.std(axis=0)
        self.spread = np.where(spread > 1e-9, spread, 1.0)
        years = np.unique(rated_in[np.isfinite(rated_in)])
        x = np.column_stack(
            [
                np.ones(len(y)),
                (design - self.mean) / self.spread,
                rated_in[:, None] == years[None, :],
            ]
        )
        penalty = np.concatenate([[0.0], penalties, np.full(len(years), YEAR_PENALTY)])
        held_at = np.zeros(len(penalty))
        held_at[1] = self.spread[0]  # the line, see LINE_PENALTY
        weighted = x * weights[:, None]
        coefficients = np.linalg.solve(
            weighted.T @ x + np.diag(penalty), weighted.T @ y + penalty * held_at
        )
        split = 1 + design.shape[1]
        self.average, self.slopes = float(coefficients[0]), coefficients[1:split]
        self.levels = dict(zip(years.tolist(), coefficients[split:].tolist()))
        # So far the levels average zero over the years. Measured against the average rating
        # instead, predictions keep the user's own average (half of the ratings can come from
        # one generous year), and light rows without a year, such as dismissals, cannot drag
        # down what everything else is expected to get.
        known = np.isfinite(rated_in)
        if known.any():
            usual = float(np.average(self.level(rated_in[known]), weights=weights[known]))
            self.average += usual
            self.levels = {year: level - usual for year, level in self.levels.items()}

    def level(self, rated_in: np.ndarray) -> np.ndarray:
        """How much higher (or lower) than usual the user rated in these years."""
        return np.array([self.levels.get(year, 0.0) for year in rated_in.tolist()])

    def _design(self, table: pd.DataFrame) -> tuple[list[str], np.ndarray, np.ndarray]:
        """(the table column behind each term, its penalty, the terms)"""
        facts = _facts(table).fillna(self.typical)
        # The corrections are not extrapolated: a title outside the range of the rated ones
        # is read as the nearest rated one, because the squares grow quickly out there.
        near = facts.clip(pd.Series(self.low), pd.Series(self.high), axis=1)
        lead, votes, age, length = (near[c].to_numpy() for c in near)
        lead = lead - 7
        terms: list[tuple[str, float, Any]] = [
            (RATING_COLUMN, LINE_PENALTY, facts["rating"]),
            (RATING_COLUMN, FACT_PENALTY, lead**2),
            (RATING_COLUMN, FACT_PENALTY, lead * (votes - 4.5)),
            ("log_votes", FACT_PENALTY, votes),
            ("log_votes", FACT_PENALTY, (votes - 4.5) ** 2),
            ("title_age", FACT_PENALTY, age),
            ("title_age", FACT_PENALTY, age**2),
            ("runtime_mins", FACT_PENALTY, length),
        ]
        for name in table.columns:
            if name.startswith("type_") or name == "is_anime":
                terms.append((name, TYPE_PENALTY, table[name]))
            elif name.startswith("genre_"):
                terms.append((name, GENRE_PENALTY, table[name]))
            if name in ("is_anime", "type_tvseries"):
                terms.append((name, TYPE_PENALTY, table[name] * lead))
        sources, penalties, columns = zip(*terms)
        return list(sources), np.array(penalties), np.column_stack(columns).astype(float)

    def contributions(self, table: pd.DataFrame) -> pd.DataFrame:
        """How far each column moves each prediction away from the average rated title."""
        sources, _, design = self._design(table)
        moved = pd.DataFrame((design - self.mean) / self.spread * self.slopes, index=table.index)
        return moved.T.groupby(np.array(sources)).sum().T

    def predict(self, table: pd.DataFrame) -> np.ndarray:
        design = self._design(table)[2]
        return self.average + (design - self.mean) / self.spread @ self.slopes


def _facts(table: pd.DataFrame) -> pd.DataFrame:
    """IMDb rating, votes (log10), age in decades and length (log minutes), NaN if unknown."""

    def column(name: str) -> pd.Series:
        if name in table:
            return table[name].astype(float)
        return pd.Series(np.nan, index=table.index)

    minutes, age, votes = column("runtime_mins"), column("title_age"), column("log_votes")
    if "year" in table:
        age = age.where(column("year") > 0)
    return pd.DataFrame(
        {
            "rating": column(RATING_COLUMN),
            "votes": votes.where(votes > 0),  # none known, or a single one
            "age": age / 10,
            "length": np.log(minutes.where(minutes > 0)),
        }
    )


class AnchoredRatingModel:
    """Fitted pair of (adjusted IMDb rating, LightGBM on what that misses).

    Quacks enough like a LightGBM estimator for the rest of the app: ``predict`` (including
    ``pred_leaf``, for the similarity engine) and ``feature_importances_``. SHAP needs the
    real LightGBM object, which is ``booster``; ``base.contributions`` is the other half.
    """

    def __init__(self, base: AdjustedImdb, booster: lgb.LGBMRegressor) -> None:
        self.base = base
        self.booster = booster

    @classmethod
    def fit(
        cls,
        table: pd.DataFrame,
        y: np.ndarray,
        weights: np.ndarray,
        params: dict[str, Any],
        rated_in: np.ndarray | None = None,
    ) -> AnchoredRatingModel:
        if rated_in is None:
            rated_in = np.full(len(y), np.nan)
        base = AdjustedImdb(table, y, weights, rated_in)
        rest = y - base.predict(table) - base.level(rated_in)

        description = [c for c in table.columns if is_description_column(c)]
        described = table[description].notna().any(axis=1).to_numpy() if description else None
        if described is not None and described.any():
            blanked = table.loc[described].copy()
            blanked[description] = np.nan
            table = pd.concat([table, blanked], ignore_index=True)
            rest = np.concatenate([rest, rest[described]])
            weights = np.concatenate([weights, weights[described] * BLANKED_COPY_WEIGHT])

        if len(table) == 1:  # LightGBM refuses a single row
            table, rest, weights = pd.concat([table, table]), np.repeat(rest, 2), np.ones(2)
        booster = lgb.LGBMRegressor(objective="regression", **params)
        booster.fit(table, rest, sample_weight=weights)
        return cls(base, booster)

    def predict(self, table: pd.DataFrame, **kwargs: Any) -> np.ndarray:
        rest = np.asarray(self.booster.predict(table, **kwargs))
        if kwargs.get("pred_leaf") or kwargs.get("pred_contrib"):
            return rest
        return self.base.predict(table) + rest

    @property
    def feature_importances_(self) -> np.ndarray:
        return self.booster.feature_importances_
