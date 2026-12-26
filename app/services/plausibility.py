"""Order titles by expected rating *and* by whether the user would ever pick them.

The rating model learns from titles the user chose to watch, and those look nothing like
the catalogue: the median rated title has over 100,000 votes, the median candidate a few
hundred. Sorted by predicted rating alone, a catalogue of 140,000 titles puts its flukes
at the top. Replayed at five dates in the past, 200 titles in that order contained 6 that the
user went on to rate 8 or higher, in this order 35. (The titles with the most votes do as
well: 34. This step makes the lists realistic, it is no proof of knowing the user's taste.)

    rank = average + (expected - average) * weight,  weight = odds / (odds + threshold)

This is IMDb's own Top-250 formula with "enough votes" replaced by "likely to be picked by
this user". Below the average the weight becomes ``2 - weight``: there an unlikely pick goes
further down, not up. ``average`` is the user's mean rating, ``odds`` comes from a logistic
regression that tells rated titles from unrated ones by votes, IMDb rating, type, genre
and length, and ``threshold`` is the odds of the ``ranking.plausible_titles``-th most
pickable candidate. A lower number keeps the lists familiar, a higher one digs deeper.

The pick model never sees the ratings themselves or the title descriptions. Rated titles
are described more often than unrated ones, so a description would give the answer away.
"""

import logging

import numpy as np
from sklearn.linear_model import LogisticRegression

from app.core.config import get_settings
from app.models.schemas import FeatureVector, RatedTitle
from app.services.features import rated_title_to_features

logger = logging.getLogger(__name__)

# Below this many usable ratings, votes stand in for the pick model.
MIN_RATED = 50
VOTES_HALFWAY = 25_000  # m in IMDb's formula: with this many votes a title keeps half its lead


def _design(features: list[FeatureVector]) -> np.ndarray:
    """Facts that are known in the same way for rated and unrated titles."""
    votes = np.array([max(fv.num_votes, 1) for fv in features], dtype=float)
    rating = np.array([fv.imdb_rating for fv in features], dtype=float)
    length = np.array([fv.runtime_mins for fv in features], dtype=float)
    length = np.where(length > 0, np.clip(length, 1, 300), 90.0)
    anime = np.array([fv.is_anime for fv in features], dtype=float)
    lv = np.log10(votes)
    series = np.array([fv.type_flags.get("type_tvseries", 0) for fv in features], dtype=float)
    columns = [
        lv,
        np.maximum(lv - 4, 0),
        np.maximum(lv - 5, 0),
        rating,
        (rating - 7) ** 2,
        (lv - 4) * (rating - 7),
        np.log(length),
        anime,
        anime * (lv - 4),
        series,
        series * (lv - 4),
        *(
            [fv.type_flags.get(name, 0) for fv in features]
            for name in ("type_tvminiseries", "type_tvmovie")
        ),
        *([fv.genre_flags[name] for fv in features] for name in features[0].genre_flags),
    ]
    return np.column_stack(columns).astype(float)


def _eligible(title: RatedTitle) -> bool:
    """Whether the catalogue would have offered this rated title at all."""
    limits = get_settings().imdb_datasets
    types = {t.lower() for t in limits.include_title_types}
    return (
        title.title_type.lower().replace(" ", "") in types
        and title.num_votes >= limits.min_vote_count
        and title.imdb_rating >= limits.min_rating
        and (title.year or 0) >= limits.min_year
    )


def pick_log_odds(rated: list[RatedTitle], candidates: list[FeatureVector]) -> np.ndarray | None:
    """Fitted log-odds that the user would pick each candidate, or None with too few ratings.

    The candidates double as the examples of titles not picked. Some of them would have
    been, which lowers every odds alike and leaves the order intact.
    """
    picked = [rated_title_to_features(t) for t in rated if _eligible(t)]
    if len(picked) < MIN_RATED:
        return None
    x_picked, x_left = _design(picked), _design(candidates)
    x = np.vstack([x_picked, x_left])
    y = np.r_[np.ones(len(x_picked)), np.zeros(len(x_left))]
    # Scaled by the larger of the two spreads, so a genre that is rare in the catalogue
    # but common among the picks is not blown up. Constant columns stay harmless.
    scale = np.maximum(x.std(axis=0), x_picked.std(axis=0))
    scale[scale < 0.05] = 0.05
    centre = x.mean(axis=0)
    model = LogisticRegression(C=0.1, max_iter=400, tol=1e-5).fit((x - centre) / scale, y)
    return model.decision_function((x_left - centre) / scale)


def rank_scores(
    rated: list[RatedTitle], candidates: list[FeatureVector], expected: list[float]
) -> list[float]:
    """Expected ratings, lowered for titles the user would hardly pick.

    A good title loses its lead over the user's average. One below the average falls further
    behind: pulling it up to the average would put the titles nobody knows first in a list
    of, say, 1970s horror for a user who dislikes horror.
    """
    if not rated or not candidates or get_settings().ranking.plausible_titles <= 0:
        return list(expected)
    average = sum(t.user_rating for t in rated) / len(rated)
    log_odds = pick_log_odds(rated, candidates)
    if log_odds is None:
        votes = np.array([fv.num_votes for fv in candidates], dtype=float)
        weight = votes / (votes + VOTES_HALFWAY)
    else:
        k = min(get_settings().ranking.plausible_titles, len(log_odds))
        threshold = np.partition(log_odds, len(log_odds) - k)[len(log_odds) - k]
        weight = 1 / (1 + np.exp(np.clip(threshold - log_odds, -50, 50)))
    lead = np.asarray(expected, dtype=float) - average
    ranks = average + lead * np.where(lead > 0, weight, 2 - weight)
    logger.info(
        "Rank scores: user average %.2f, %s, top %.2f",
        average,
        "votes only (too few ratings)" if log_odds is None else "pick model",
        float(ranks.max()),
    )
    return ranks.tolist()
