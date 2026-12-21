import io
import json
import logging
import os
import time
from collections import Counter
from pathlib import Path

import pandas as pd

from app.core.config import PROJECT_ROOT, get_settings
from app.models.schemas import RatedTitle

logger = logging.getLogger(__name__)


def _parse_list_field(value: str) -> list[str]:
    """Parse a comma-separated string field into a list of stripped strings."""
    if pd.isna(value) or not value:
        return []
    return [item.strip() for item in str(value).split(",") if item.strip()]


def load_watchlist(
    path: Path | None = None,
    csv_content: str | None = None,
) -> list[RatedTitle]:
    """Load and parse the IMDB watchlist CSV export into typed models."""
    t0 = time.perf_counter()
    if csv_content is not None:
        logger.info("Loading watchlist from CSV content string")
        df = pd.read_csv(io.StringIO(csv_content))
    elif path is None:
        settings = get_settings()
        path = PROJECT_ROOT / settings.data.watchlist_path
        logger.info("Loading watchlist from %s", path)
        df = pd.read_csv(path)
    else:
        logger.info("Loading watchlist from %s", path)
        df = pd.read_csv(path)
    logger.info(
        "Read CSV: %d rows, %d columns in %.2fs",
        len(df),
        len(df.columns),
        time.perf_counter() - t0,
    )

    column_map = {
        "Const": "imdb_id",
        "Your Rating": "user_rating",
        "Date Rated": "date_rated",
        "Title": "title",
        "Original Title": "original_title",
        "URL": "url",
        "Title Type": "title_type",
        "IMDb Rating": "imdb_rating",
        "Runtime (mins)": "runtime_mins",
        "Year": "year",
        "Genres": "genres",
        "Num Votes": "num_votes",
        "Release Date": "release_date",
        "Directors": "directors",
    }
    df = df.rename(columns=column_map)

    titles = []
    skipped = 0
    for _, row in df.iterrows():
        try:
            title = RatedTitle(
                imdb_id=row["imdb_id"],
                title=row["title"],
                original_title=row["original_title"],
                title_type=row["title_type"],
                user_rating=int(row["user_rating"]),
                date_rated=row["date_rated"],
                imdb_rating=float(row["imdb_rating"]),
                runtime_mins=int(row["runtime_mins"]) if pd.notna(row["runtime_mins"]) else None,
                year=int(row["year"]),
                genres=_parse_list_field(row["genres"]),
                num_votes=int(row["num_votes"]),
                release_date=str(row["release_date"]),
                directors=_parse_list_field(row.get("directors", "")),
                url=row["url"],
            )
            titles.append(title)
        except Exception:
            skipped += 1
            logger.warning("Skipping row with imdb_id=%s: parse error", row.get("imdb_id"))

    type_counts = Counter(t.title_type for t in titles)
    rating_avg = sum(t.user_rating for t in titles) / len(titles) if titles else 0
    year_range = (min(t.year for t in titles), max(t.year for t in titles)) if titles else (0, 0)
    logger.info(
        "Loaded %d rated titles (%d skipped) in %.2fs — types: %s, avg rating: %.1f, years: %d–%d",
        len(titles),
        skipped,
        time.perf_counter() - t0,
        dict(type_counts),
        rating_avg,
        year_range[0],
        year_range[1],
    )
    return titles


def get_seen_imdb_ids(titles: list[RatedTitle]) -> set[str]:
    """Extract the set of IMDB IDs the user has already rated."""
    return {t.imdb_id for t in titles}


# The seen-ID ledger: every IMDB ID that has ever appeared in a ratings import,
# kept in data/cache/seen_ids.json and only ever added to.
#
# It exists because a single import is not the whole history. IMDB's paginated
# ratings page stops at 2250 entries while reporting the real total, so as new
# ratings arrive the oldest drop out of every scrape. Before the ledger, a title
# that fell out of that window was treated as never watched and could be
# recommended back: on 2026-12-17 production was showing The Sixth Sense, Saving
# Private Ryan and The Prestige, all rated in 2012-13.
#
# Exclusion only, by the owner's decision: the ledger decides what is never
# recommended. It does not feed training or features, which use the import as
# before.


def _seen_ledger_path() -> Path:
    return PROJECT_ROOT / get_settings().data.cache_dir / "seen_ids.json"


def _read_ledger(path: Path) -> set[str] | None:
    """The ledger's IDs, or None if it is absent or unreadable."""
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("Seen-ID ledger at %s is unreadable", path)
        return None
    if not isinstance(data, list):
        logger.warning("Seen-ID ledger at %s is not a list", path)
        return None
    return {str(i) for i in data if i}


def load_seen_ledger() -> set[str]:
    """Every IMDB ID ever imported as rated. Empty if there is no ledger yet."""
    return _read_ledger(_seen_ledger_path()) or set()


def merge_seen_ledger(current: set[str], seed: set[str] | None = None) -> set[str]:
    """Add ``current`` to the ledger and return everything it now holds.

    ``seed`` is used only when no readable ledger exists yet (the first run, or
    a corrupt file): pass the IDs the previous run knew about, so a ledger that
    starts today does not start from a window that has already moved.

    The file is replaced atomically, so a crash mid-write leaves the old ledger
    rather than half a list. A write failure is logged and the merged set still
    returned: this run excludes correctly either way.
    """
    path = _seen_ledger_path()
    known = _read_ledger(path)
    if known is None:
        known = set(seed or ())
        rewrite = True
    else:
        rewrite = False

    merged = known | current
    if rewrite or merged != known:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(sorted(merged)), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as e:
            logger.warning("Could not write the seen-ID ledger at %s: %s", path, e)

    dropped = known - current
    if dropped:
        logger.warning(
            "%d previously rated titles are missing from this import (IMDB's "
            "2250-entry pagination window, or an un-rating); still excluding them",
            len(dropped),
        )
    logger.info("Seen IDs: %d in this import, %d in the ledger", len(current), len(merged))
    return merged
