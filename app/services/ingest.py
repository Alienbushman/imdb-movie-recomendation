import io
import json
import logging
import os
import re
import shutil
import threading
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


# The app keeps one set of ratings. Where everyone may bring some (access.open_to_everyone), another
# person's must not replace them: the lists would become that person's, and that person's titles
# would stay in the ledger below, hidden from the first one's lists for good. Ratings count as the
# same person's when at least half of those kept here are among them, title and score alike. That
# holds for every complete export, and for a fetch from IMDB, which sees the newest 2250. A
# stranger gives the same score to about one title in five, even after rating all of these.
_SAME_PERSON_SHARE = 0.5


class ForeignRatingsError(ValueError):
    """Ratings that are not from the person whose ratings the app keeps."""


def _kept_ratings() -> dict[str, int]:
    """What an import would replace: the ratings in place or, without a file, the last run's."""
    from app.services.scored_store import load_rated_titles

    try:
        titles = load_watchlist()
    except (OSError, ValueError):  # no file, or one that nobody can read
        titles = []
    return {t.imdb_id: t.user_rating for t in titles or load_rated_titles()}


def check_whose_ratings(imported: dict[str, int]) -> None:
    """Raise ForeignRatingsError for another person's ratings, where everyone may bring some.

    With nothing kept yet, any ratings are welcome: they decide whose app this is. Behind the
    operator token there is no check either, because the operator may switch to other ratings.
    """
    if not get_settings().access.open_to_everyone:
        return
    kept = _kept_ratings()
    same = sum(imported.get(imdb_id) == score for imdb_id, score in kept.items())
    if same < _SAME_PERSON_SHARE * len(kept):
        # The numbers go to the log alone. In the answer they would tell whoever sends a list with
        # a single rating in it whether the owner gave that title the same score.
        logger.warning("Refused a list with %d of the %d ratings kept here", same, len(kept))
        raise ForeignRatingsError(
            "Most of the ratings kept here are missing from this list, so it looks like another "
            "person's. This site keeps the ratings of one person: nothing was changed."
        )


# The seen-ID ledger: every IMDB ID that has ever appeared in a ratings import,
# kept in data/cache/seen_ids.json and only ever added to.
#
# It exists because a single import is not the whole history. IMDB's paginated
# ratings page stops at 2250 entries while reporting the real total, so as new
# ratings arrive the oldest drop out of every scrape. Before the ledger, a title
# that fell out of that window was treated as never watched and could be
# recommended back, as production did on 2026-12-17 with films rated years before.
#
# Exclusion only, by the owner's decision: the ledger decides what is never
# recommended. It does not feed training or features, which use the import as
# before.


def _seen_ledger_path() -> Path:
    return PROJECT_ROOT / get_settings().data.cache_dir / "seen_ids.json"


_IMDB_ID = re.compile(r"tt\d+")

# One writer at a time: an upload (request thread) and a run (worker thread)
# would otherwise each rewrite the file from their own read, and the second
# replace would drop the first one's IDs.
_LEDGER_LOCK = threading.Lock()


def _decode(data: bytes) -> str:
    """Text of the ledger, whichever encoding a hand edit saved it in.

    Windows PowerShell 5.1 writes UTF-16 with a BOM by default, which read as
    UTF-8 hides every ID behind NUL bytes.
    """
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    return data.decode("utf-8-sig", errors="replace")


class _LedgerUnreadableError(Exception):
    """The ledger exists but could not be read at all (a lock, a permission)."""


def _read_ledger(path: Path) -> tuple[set[str] | None, bool]:
    """Return ``(ids, damaged)``. ``ids`` is None only when there is no file.

    A file that exists but is not a JSON list (a hand edit with a trailing
    comma, a truncated write) is not treated as empty: every ``tt...`` ID in
    its raw text is salvaged and ``damaged`` is True. Throwing it away would
    keep only the latest 2250-entry import and lose exactly the history the
    ledger exists to hold. Raises _LedgerUnreadableError when the file cannot be
    read at all, so nobody rewrites what they could not see.
    """
    if not path.exists():
        return None, False
    try:
        raw = _decode(path.read_bytes())
    except OSError as e:
        raise _LedgerUnreadableError(str(e)) from e
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if isinstance(data, list) and all(isinstance(i, str) for i in data):
        return {i for i in data if i}, False
    salvaged = set(_IMDB_ID.findall(raw))
    if not salvaged and raw.strip() not in ("", "[]"):
        # Content we cannot make sense of at all: rewriting it would replace
        # history we failed to read with the latest import.
        raise _LedgerUnreadableError(f"no IMDB IDs could be read from {path}")
    logger.error(
        "Seen-ID ledger at %s is not a JSON list of IDs; salvaged %d IDs from its text",
        path,
        len(salvaged),
    )
    return salvaged, True


def load_seen_ledger() -> set[str]:
    """Every IMDB ID ever imported as rated. Empty if there is no ledger yet."""
    try:
        ids, _damaged = _read_ledger(_seen_ledger_path())
    except _LedgerUnreadableError as e:
        logger.error("Could not read the seen-ID ledger: %s", e)
        return set()
    return ids or set()


def merge_seen_ledger(current: set[str], seed: set[str] | None = None) -> set[str]:
    """Add ``current`` to the ledger and return everything it now holds.

    ``seed`` is added when the ledger is new or damaged: pass the IDs the
    previous run knew about, so a ledger that starts today does not start from
    a window that has already moved.

    A damaged ledger is copied aside to ``seen_ids.json.damaged-<time>`` before
    it is rewritten with the IDs salvaged from it. One that cannot be read at
    all is left untouched, and this run excludes ``current`` and ``seed`` only.
    The file is replaced atomically, so a crash mid-write leaves the old ledger
    rather than half a list. A write failure is logged and the merged set still
    returned.
    """
    with _LEDGER_LOCK:
        return _merge_locked(_seen_ledger_path(), set(current), set(seed or ()))


def _merge_locked(path: Path, current: set[str], seed: set[str]) -> set[str]:
    try:
        known, damaged = _read_ledger(path)
    except _LedgerUnreadableError as e:
        logger.error("Could not read the seen-ID ledger, leaving it untouched: %s", e)
        return current | seed

    rewrite = known is None or damaged
    if damaged:
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        backup = path.with_name(f"{path.name}.damaged-{stamp}")
        try:
            shutil.copy2(path, backup)
            logger.error("Kept the damaged seen-ID ledger as %s", backup)
        except OSError as e:
            logger.error("Could not back up the damaged seen-ID ledger, leaving it: %s", e)
            return (known or set()) | current | seed
    if rewrite:
        known = (known or set()) | seed

    merged = known | current
    if rewrite or merged != known:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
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
