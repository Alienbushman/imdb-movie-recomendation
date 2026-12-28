"""A language model's ratings for the best candidates, read from a local file.

A large language model can read the whole rating history and rate a shortlist. In two replays of
the past, blending its ratings in put 6 and 3.5 more titles that the user went on to love among
160 shown, which can be chance, and 10 and 9 more among 360, which is borderline. The two replays
overlap, so they are not two separate confirmations.

The app never calls a language model. It reads ``data/second_opinion.csv``
(``imdb_id,rating,pick``) if there is one, and works as before if there is none. The file is
personal and git-ignored. ``docs/second_opinion.md`` tells how to make or refresh it.
"""

import csv
import logging
from collections.abc import Sequence

from app.core.config import PROJECT_ROOT, get_settings
from app.services.double_entries import WORKS

logger = logging.getLogger(__name__)

PATH = PROJECT_ROOT / "data" / "second_opinion.csv"

# With this many titles in the file, half of the difference in level between the two raters is
# believed. A handful of rows says little about it.
LEVEL_HALFWAY = 20

_memo: tuple[tuple[str, int, int], dict[str, float]] | None = None


def load_second_opinions() -> dict[str, float]:
    """``{imdb_id: expected rating}``, read again only when the file changes.

    Empty without a file and when ``ranking.second_opinion_weight`` is 0.
    """
    global _memo
    if get_settings().ranking.second_opinion_weight <= 0 or not PATH.exists():
        return {}
    try:
        stat = PATH.stat()
        key = (str(PATH), stat.st_mtime_ns, stat.st_size)
        if _memo is None or _memo[0] != key:
            _memo = (key, _read())
    except (OSError, csv.Error) as e:  # open in another program, say
        # The file is optional, so it never stops a run.
        logger.warning("Second opinion: %s cannot be read (%s), going on without it", PATH, e)
        return {}
    return _memo[1]


def _read() -> dict[str, float]:
    ratings: dict[str, float] = {}
    # utf-8-sig: Excel puts a byte-order mark in front of the first column's name.
    with open(PATH, encoding="utf-8-sig", errors="replace", newline="") as handle:
        for row in csv.DictReader(handle):
            try:
                imdb_id, rating = row["imdb_id"], float(row["rating"])
            except (KeyError, TypeError, ValueError):
                continue
            if 1 <= rating <= 10:
                ratings[imdb_id] = rating
    if ratings:
        logger.info("Second opinion: %d titles", len(ratings))
    else:
        logger.warning("Second opinion: %s has no usable row (imdb_id,rating,pick)", PATH)
    # The question names a work once, so the answer holds for all entries that IMDb has of it.
    for work in WORKS:
        answers = [ratings[entry] for entry in work if entry in ratings]
        if answers:
            ratings.update({entry: answers[0] for entry in work if entry not in ratings})
    return ratings


def blend_second_opinion(
    imdb_ids: Sequence[str], expected: Sequence[float], *, on_one_level: bool = False
) -> list[float]:
    """Mix the file's ratings into the model's expected ratings, where the file has one.

    ``on_one_level`` is for ordering. A language model rates more strictly than the taste
    model (0.5 to 0.9 points in the replays). In the rating on the card that is welcome, but in
    the order every judged title would fall behind the ones nobody judged, such as new releases.
    So for the order, the file's ratings are moved to the taste model's level first.

    For real recommendations only. The file was written knowing every rating, so an evaluation
    on held-out ratings that used it would be cheating.
    """
    weight = get_settings().ranking.second_opinion_weight
    ratings = load_second_opinions()
    level = 0.0
    if on_one_level:
        apart = [own - ratings[i] for i, own in zip(imdb_ids, expected) if i in ratings]
        level = sum(apart) / (len(apart) + LEVEL_HALFWAY)
    return [
        weight * (ratings[imdb_id] + level) + (1 - weight) * own if imdb_id in ratings else own
        for imdb_id, own in zip(imdb_ids, expected)
    ]
