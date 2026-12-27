"""IMDB bulk dataset loading, filtering, and candidate cache management.

Downloads, parses, and merges the six IMDB TSV files into a list of
``CandidateTitle`` objects representing unseen titles eligible for scoring.
The merged result is cached to ``data/cache/imdb_candidates.json`` to avoid
reprocessing ~1 GB of data on every pipeline run.

IMDB dataset files (stored in ``data/datasets/``):
- ``title.basics.tsv.gz``      — title metadata: type, year, runtime, genres
- ``title.ratings.tsv.gz``     — IMDB vote count and average rating
- ``title.principals.tsv.gz``  — cast/crew associations per title
- ``name.basics.tsv.gz``       — person names for principal lookup
- ``title.akas.tsv.gz``        — alternate titles/regions (used for language inference)
- ``title.crew.tsv.gz``        — director and writer IDs per title

IMDb uses quotation marks in these files as plain text, so every ``read_csv`` here
needs ``quoting=csv.QUOTE_NONE``. With pandas' default, a title that opens a
quotation mark and never closes it swallows all rows up to the next one.

Cache invalidation: raise ``_CATALOGUE_VERSION`` with every change to what this module
reads from those files or makes of it, such as the language rules or the cast.
``invalidate_stale_cache()`` (called at server startup) deletes the cache when
``imdb_candidates.meta.json`` beside it does not record the current version, or when a
known set of required fields is missing. The next forced or training run rebuilds it.

Key functions:
- ``download_datasets`` — fetch all six TSV files from datasets.imdbws.com
- ``load_candidates`` — load from cache or rebuild from raw TSVs
- ``invalidate_stale_cache`` — delete cache if schema is outdated
"""

import csv
import gc
import json
import logging
import subprocess
import time
from pathlib import Path

import pandas as pd

from app.core.config import PROJECT_ROOT, get_settings
from app.models.schemas import CandidateTitle
from app.services import original_languages
from app.services.original_languages import LANGUAGE_NAMES, guess, simplified

logger = logging.getLogger(__name__)

DATASET_URLS = {
    "title.basics.tsv.gz": "https://datasets.imdbws.com/title.basics.tsv.gz",
    "title.ratings.tsv.gz": "https://datasets.imdbws.com/title.ratings.tsv.gz",
    "title.principals.tsv.gz": "https://datasets.imdbws.com/title.principals.tsv.gz",
    "title.akas.tsv.gz": "https://datasets.imdbws.com/title.akas.tsv.gz",
    "name.basics.tsv.gz": "https://datasets.imdbws.com/name.basics.tsv.gz",
    "title.crew.tsv.gz": "https://datasets.imdbws.com/title.crew.tsv.gz",
}

ANIME_LIST_URL = "https://raw.githubusercontent.com/Fribb/anime-lists/master/anime-list-mini.json"

# The language of a release, where IMDb's files name the country alone. Not complete, and countries
# that release films in several languages are left out on purpose: India, Belgium, Switzerland,
# Canada, the Emirates.
_REGION_TO_LANG: dict[str, str] = {
    "US": "English",
    "GB": "English",
    "AU": "English",
    "NZ": "English",
    "IE": "English",
    "ZA": "English",
    "FR": "French",
    "DE": "German",
    "AT": "German",
    "ES": "Spanish",
    "MX": "Spanish",
    "AR": "Spanish",
    "CO": "Spanish",
    "CL": "Spanish",
    "PE": "Spanish",
    "VE": "Spanish",
    "IT": "Italian",
    "PT": "Portuguese",
    "BR": "Portuguese",
    "JP": "Japanese",
    "KR": "Korean",
    "CN": "Chinese",
    "TW": "Chinese",
    "HK": "Chinese",
    "RU": "Russian",
    "TR": "Turkish",
    "SE": "Swedish",
    "DK": "Danish",
    "NO": "Norwegian",
    "FI": "Finnish",
    "NL": "Dutch",
    "PL": "Polish",
    "CZ": "Czech",
    "HU": "Hungarian",
    "TH": "Thai",
    "IL": "Hebrew",
    "IR": "Persian",
    "EG": "Arabic",
    "SA": "Arabic",
    "GR": "Greek",
    "RO": "Romanian",
    "UA": "Ukrainian",
    "PH": "Filipino",
    "ID": "Indonesian",
    "MY": "Malay",
    "VN": "Vietnamese",
    "XWW": "English",
}

# Version of the catalogue as this module builds it. Recorded in imdb_candidates.meta.json
# by _save_cache; invalidate_stale_cache() drops a candidate cache recorded under any other
# version (or none), because cached titles stay what they were when the cache was built.
# Versions 1 to 3 counted changes to the languages alone, under the name "lang_rules".
# Version 4: an actor with several characters takes one of a title's three places.
# Version 5: the original languages come from a table (original_languages.py).
_CATALOGUE_VERSION = 5
_CACHE_META_NAME = "imdb_candidates.meta.json"

# Rows per chunk when streaming large TSV files. 500K rows keeps each chunk
# under ~100 MB in memory while scanning title.principals (100M+ rows total).
_CHUNK_SIZE = 500_000

# Categories we need from title.principals (directors moved to title.crew)
_PRINCIPAL_CATEGORIES = frozenset(["actor", "actress", "composer", "cinematographer"])

# Module-level download state
_datasets_downloading: bool = False


def is_datasets_downloading() -> bool:
    """Return True if IMDB datasets are currently being downloaded."""
    return _datasets_downloading


def datasets_ready() -> bool:
    """Return True if all required IMDB dataset files exist on disk."""
    dest = _dataset_dir()
    return all((dest / filename).exists() for filename in DATASET_URLS)


def _dataset_dir() -> Path:
    return PROJECT_ROOT / "data" / "datasets"


def _download_anime_list() -> None:
    """Download the Fribb/anime-lists JSON if not already present."""
    dest = _dataset_dir() / "anime-list-mini.json"
    if dest.exists():
        logger.info("Anime list already exists: %s", dest)
        return
    logger.info("Downloading anime list from Fribb/anime-lists ...")
    subprocess.run(["curl", "-L", "-o", str(dest), ANIME_LIST_URL], check=True)
    logger.info("Downloaded anime list (%d bytes)", dest.stat().st_size)


# The candidate cache keeps the marks that a broken list led to, so it has to go as well.
_ANIME_LIST_REPAIR = (
    "Delete it and data/cache/imdb_candidates.json, restart, then start a forced run."
)

_anime_ids_memo: tuple[tuple[str, int, int], set[str]] | None = None


def anime_ids() -> set[str]:
    """``_load_anime_ids`` read again only when the list file changes. Treat as read-only."""
    global _anime_ids_memo
    key = _file_signature(_dataset_dir() / "anime-list-mini.json")
    if key is None:
        return set()
    if _anime_ids_memo is None or _anime_ids_memo[0] != key:
        _anime_ids_memo = (key, _load_anime_ids())
    return _anime_ids_memo[1]


def _ids_in(field: object) -> list[str]:
    """The IDs in one entry's ``imdb_id``: text, with commas between several, or a list.

    The published file moved from text to lists in 2026, and a server can hold either.
    """
    texts = field if isinstance(field, list) else [field]
    return [i.strip() for t in texts if isinstance(t, str) for i in t.split(",") if i.strip()]


def _load_anime_ids() -> set[str]:
    """Return a set of IMDB tconst values for known anime titles."""
    path = _dataset_dir() / "anime-list-mini.json"
    if not path.exists():
        logger.warning(
            "Anime list not found — is_anime will fall back to country/language heuristic"
        )
        return set()
    try:
        with open(path) as f:
            entries = json.load(f)
    except (OSError, ValueError) as e:  # cut off by an interrupted download, say
        logger.warning("Anime list %s cannot be read (%s). %s", path, e, _ANIME_LIST_REPAIR)
        return set()
    if not isinstance(entries, list):  # a saved error message, say
        logger.warning("Anime list %s holds no list. %s", path, _ANIME_LIST_REPAIR)
        return set()
    ids = {i for e in entries if isinstance(e, dict) for i in _ids_in(e.get("imdb_id"))}
    if ids:
        logger.info("Loaded %d anime IMDB IDs from whitelist", len(ids))
    else:
        logger.warning(
            "Anime list %s has %d entries but no IMDB ID that can be read. Has its format "
            "changed? Without it, only Japanese animation counts as anime.",
            path,
            len(entries),
        )
    return ids


def download_datasets() -> None:
    """Download IMDB dataset files if they don't already exist."""
    global _datasets_downloading
    _datasets_downloading = True
    try:
        dest = _dataset_dir()
        dest.mkdir(parents=True, exist_ok=True)
        logger.info("Dataset directory: %s", dest)

        for filename, url in DATASET_URLS.items():
            filepath = dest / filename
            if filepath.exists():
                size_mb = filepath.stat().st_size / 1e6
                logger.info("Dataset already exists: %s (%.1f MB)", filepath, size_mb)
                continue

            logger.info("Downloading %s ...", url)
            t0 = time.perf_counter()
            subprocess.run(
                ["curl", "-L", "-o", str(filepath), url],
                check=True,
            )
            elapsed = time.perf_counter() - t0
            size_mb = filepath.stat().st_size / 1e6
            speed = size_mb / elapsed if elapsed > 0 else 0
            logger.info(
                "Downloaded %s (%.1f MB) in %.1fs (%.1f MB/s)",
                filename,
                size_mb,
                elapsed,
                speed,
            )

        _download_anime_list()
    finally:
        _datasets_downloading = False


def _cache_path() -> Path:
    settings = get_settings()
    cache_dir = PROJECT_ROOT / settings.data.cache_dir
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / "imdb_candidates.json"


def _load_cache() -> list[dict] | None:
    path = _cache_path()
    if path.exists():
        t0 = time.perf_counter()
        logger.info("Loading cached candidates from %s (%.1f MB)", path, path.stat().st_size / 1e6)
        with open(path) as f:
            data = json.load(f)
        logger.info("Cache loaded: %d candidates in %.2fs", len(data), time.perf_counter() - t0)
        return data
    logger.info("No candidate cache found at %s", path)
    return None


def _cache_meta_path() -> Path:
    return _cache_path().with_name(_CACHE_META_NAME)


def _save_cache(data: list[dict]) -> None:
    path = _cache_path()
    with open(path, "w") as f:
        json.dump(data, f)
    # Written after the cache: a crash in between leaves a cache without a meta
    # file, which invalidate_stale_cache() rebuilds rather than trusts.
    _cache_meta_path().write_text(json.dumps({"version": _CATALOGUE_VERSION}))
    logger.info("Cached %d candidates to %s", len(data), path)


def _cached_version() -> int | None:
    """The catalogue version recorded beside the cache, or None if unknown."""
    try:
        meta = json.loads(_cache_meta_path().read_text())
    except (OSError, ValueError):
        return None
    version = meta.get("version") if isinstance(meta, dict) else None
    return version if isinstance(version, int) else None


def _delete_cache(path: Path) -> None:
    path.unlink(missing_ok=True)
    _cache_meta_path().unlink(missing_ok=True)


_REQUIRED_CACHE_FIELDS = {
    "language",
    "languages",
    "writers",
    "composers",
    "cinematographers",
    "is_anime",
    "keywords",
}


def _attach_tmdb_keywords(candidates: list[CandidateTitle]) -> int:
    """Populate ``CandidateTitle.keywords`` from the TMDB metadata cache.

    Reads ``data/cache/tmdb_metadata.json`` once and attaches keywords to any
    candidate whose imdb_id is in the cache. No-op if the cache is missing.
    Returns the number of candidates that received keywords.
    """
    from app.services.tmdb import _load_tmdb_cache

    cache = _load_tmdb_cache()
    if not cache:
        return 0
    enriched = 0
    for c in candidates:
        entry = cache.get(c.imdb_id)
        if entry:
            kws = entry.get("keywords") or []
            if kws:
                c.keywords = list(kws)
                enriched += 1
    return enriched


def invalidate_stale_cache() -> bool:
    """Delete the candidate cache if it is stale.

    Stale means built by another version of this module (``imdb_candidates.meta.json``
    missing, unreadable or recording a version other than ``_CATALOGUE_VERSION``),
    missing required fields, or corrupt. Reads only the first 16 KB to inspect
    the first object — avoids loading hundreds of MB just to check a single
    entry's keys.

    Returns True if the cache was deleted, False if it was already up to date or absent.
    """
    path = _cache_path()
    if not path.exists():
        return False
    version = _cached_version()
    if version != _CATALOGUE_VERSION:
        _delete_cache(path)
        logger.info(
            "Deleted candidate cache of catalogue version %s (current: %d)",
            version if version is not None else "unknown",
            _CATALOGUE_VERSION,
        )
        return True
    try:
        with open(path) as f:
            chunk = f.read(16384)
        start = chunk.find("{")
        if start == -1:
            raise ValueError("no JSON object found")
        first, _ = json.JSONDecoder().raw_decode(chunk, start)
        missing = _REQUIRED_CACHE_FIELDS - set(first.keys())
        if missing:
            _delete_cache(path)
            logger.info("Deleted stale candidate cache (missing fields: %s)", sorted(missing))
            return True
    except (json.JSONDecodeError, ValueError, KeyError):
        _delete_cache(path)
        logger.info("Deleted corrupt candidate cache")
        return True
    return False


def _imdb_type_to_category(title_type: str) -> str:
    """Map IMDB dataset titleType values to our internal types."""
    return title_type


def _load_crew_data(
    title_ids: set[str],
) -> tuple[dict[str, list[str]], dict[str, list[str]], set[str]]:
    """Load writer and director nconsts from title.crew.tsv.gz (80.9 MB compressed).

    title.crew is small enough to load in one shot. Returns raw nconst IDs —
    resolve to names after building the filtered name lookup.

    Returns (raw_writers_by_title, raw_directors_by_title, needed_nconsts).
    """
    settings = get_settings()
    crew_path = PROJECT_ROOT / settings.imdb_datasets.title_crew

    if not crew_path.exists():
        logger.warning(
            "title.crew not found — writer/director features unavailable. "
            "Run POST /api/v1/download-datasets to fetch it."
        )
        return {}, {}, set()

    t0 = time.perf_counter()
    logger.info("Loading title.crew for writer and director data (%s)", crew_path)

    crew = pd.read_csv(
        crew_path,
        sep="\t",
        na_values="\\N",
        quoting=csv.QUOTE_NONE,
        dtype={"tconst": str, "directors": str, "writers": str},
        usecols=["tconst", "directors", "writers"],
    )
    crew = crew[crew["tconst"].isin(title_ids)]

    raw_writers: dict[str, list[str]] = {}
    raw_directors: dict[str, list[str]] = {}
    needed_nconsts: set[str] = set()

    for tconst, directors_val, writers_val in zip(
        crew["tconst"], crew["directors"], crew["writers"]
    ):
        if pd.notna(writers_val):
            nconsts = [n.strip() for n in str(writers_val).split(",") if n.strip()]
            if nconsts:
                raw_writers[tconst] = nconsts
                needed_nconsts.update(nconsts)
        if pd.notna(directors_val):
            nconsts = [n.strip() for n in str(directors_val).split(",") if n.strip()]
            if nconsts:
                raw_directors[tconst] = nconsts
                needed_nconsts.update(nconsts)

    logger.info(
        "Crew data loaded in %.2fs: %d titles with writers, %d with directors",
        time.perf_counter() - t0,
        len(raw_writers),
        len(raw_directors),
    )
    return raw_writers, raw_directors, needed_nconsts


def _collect_principal_rows(principals_path: Path, title_ids: set[str]) -> pd.DataFrame:
    """Stream title.principals in chunks, returning only rows for title_ids.

    Loads one chunk (~500K rows, ~20 MB) at a time instead of the full
    ~4 GB uncompressed file. Peak memory: one chunk + accumulated matches.
    """
    t0 = time.perf_counter()
    logger.info("Streaming title.principals for actor/composer/cinematographer data")

    relevant: list[pd.DataFrame] = []
    total_rows = 0
    for chunk in pd.read_csv(
        principals_path,
        sep="\t",
        na_values="\\N",
        quoting=csv.QUOTE_NONE,
        dtype={"tconst": str, "nconst": str, "ordering": "Int16", "category": str},
        usecols=["tconst", "nconst", "ordering", "category"],
        chunksize=_CHUNK_SIZE,
    ):
        total_rows += len(chunk)
        filtered = chunk[
            chunk["tconst"].isin(title_ids) & chunk["category"].isin(_PRINCIPAL_CATEGORIES)
        ]
        if not filtered.empty:
            relevant.append(filtered)

    if not relevant:
        logger.info("  No principal rows found for our title IDs (scanned %d rows)", total_rows)
        return pd.DataFrame(columns=["tconst", "nconst", "ordering", "category"])

    result = pd.concat(relevant, ignore_index=True)
    del relevant
    gc.collect()

    logger.info(
        "  Scanned %d rows, kept %d relevant principal rows in %.2fs",
        total_rows,
        len(result),
        time.perf_counter() - t0,
    )
    return result


def _everyone(
    directors: dict[str, list[str]], writers: dict[str, list[str]], principals: pd.DataFrame
) -> pd.DataFrame:
    """One table of who worked on which title (``tconst``, ``nconst``), repeats included."""
    crew = [
        (tid, person)
        for credits in (directors, writers)
        for tid in credits
        for person in credits[tid]
    ]
    return pd.concat(
        [pd.DataFrame(crew, columns=["tconst", "nconst"]), principals[["tconst", "nconst"]]],
        ignore_index=True,
    )


def _load_name_lookup_for_nconsts(names_path: Path, nconsts: set[str]) -> dict[str, str]:
    """Stream name.basics in chunks, returning only names for the requested nconsts.

    Avoids loading all 15M rows (~750 MB dict) when we only need a small fraction.
    """
    if not nconsts:
        return {}

    t0 = time.perf_counter()
    logger.info("Building name lookup for %d nconsts from %s", len(nconsts), names_path)

    result: dict[str, str] = {}
    remaining = set(nconsts)

    for chunk in pd.read_csv(
        names_path,
        sep="\t",
        na_values="\\N",
        quoting=csv.QUOTE_NONE,
        dtype={"nconst": str, "primaryName": str},
        usecols=["nconst", "primaryName"],
        chunksize=_CHUNK_SIZE,
    ):
        filtered = chunk[chunk["nconst"].isin(remaining)]
        if not filtered.empty:
            batch = dict(zip(filtered["nconst"], filtered["primaryName"]))
            result.update(batch)
            remaining -= batch.keys()
        if not remaining:
            break  # found all needed nconsts

    logger.info(
        "  Resolved %d / %d names in %.2fs",
        len(result),
        len(nconsts),
        time.perf_counter() - t0,
    )
    return result


def _build_person_dicts(
    principals: pd.DataFrame, name_lookup: dict[str, str]
) -> tuple[dict[str, list[str]], dict[str, list[str]], dict[str, list[str]]]:
    """Resolve names and build actors, composers, cinematographers dicts.

    An actor has a row per character, so somebody with three characters used to be all three
    of a title's actors. Everyone counts once, by number: two people can share a name.
    Composers and cinematographers have one row per person.
    """
    principals = principals.copy()
    principals["name"] = principals["nconst"].map(name_lookup)
    principals = principals.dropna(subset=["name"])

    actors_by_title: dict[str, list[str]] = {}
    is_actor = principals["category"].isin(["actor", "actress"])
    actors_df = principals[is_actor].sort_values("ordering").drop_duplicates(["tconst", "nconst"])
    for tconst, group in actors_df.groupby("tconst"):
        actors_by_title[str(tconst)] = group["name"].head(3).tolist()

    composers_by_title: dict[str, list[str]] = {}
    composers_df = principals[principals["category"] == "composer"].sort_values("ordering")
    for tconst, group in composers_df.groupby("tconst"):
        composers_by_title[str(tconst)] = group["name"].tolist()

    cinematographers_by_title: dict[str, list[str]] = {}
    cine_df = principals[principals["category"] == "cinematographer"].sort_values("ordering")
    for tconst, group in cine_df.groupby("tconst"):
        cinematographers_by_title[str(tconst)] = group["name"].tolist()

    return actors_by_title, composers_by_title, cinematographers_by_title


def _resolve_names(raw: dict[str, list[str]], name_lookup: dict[str, str]) -> dict[str, list[str]]:
    """Resolve a dict of tconst → [nconst, ...] to tconst → [name, ...]."""
    resolved: dict[str, list[str]] = {}
    for tconst, nconsts in raw.items():
        names = [name_lookup[n] for n in nconsts if n in name_lookup]
        if names:
            resolved[tconst] = names
    return resolved


def _load_language_data(
    title_ids: set[str],
    original_titles: dict[str, str] | None = None,
    known: dict[str, str] | None = None,
    people: dict[str, dict[str, float]] | None = None,
) -> tuple[dict[str, str], dict[str, str], dict[str, list[str]]]:
    """Name the original language, the country and the release languages of titles.

    The original language comes from ``known``, the table in original_languages.py. Titles it does
    not have get the best guess from ``people`` (see ``original_languages.of_people``) and from the
    releases in title.akas, which is streamed in chunks: it is about 2 GB uncompressed.

    Returns (lang_by_title, country_by_title, all_langs_by_title).
    """
    t0 = time.perf_counter()
    known = known or {}
    codes = {tid: known[tid] for tid in title_ids if tid in known}
    unknown = title_ids - codes.keys()
    original = {tid: simplified((original_titles or {}).get(tid)) for tid in unknown}

    akas_path = PROJECT_ROOT / get_settings().imdb_datasets.title_akas
    country_by_title: dict[str, str] = {}
    released_in: dict[str, set[str]] = {}
    releases: list[tuple[str, str, bool]] = []
    if akas_path.exists():
        logger.info("Streaming title.akas for language data (%s)", akas_path)
        for chunk in pd.read_csv(
            akas_path,
            sep="\t",
            na_values="\\N",
            quoting=csv.QUOTE_NONE,
            dtype=str,
            usecols=["titleId", "region", "language", "isOriginalTitle", "title"],
            chunksize=_CHUNK_SIZE,
        ):
            rows = chunk[chunk["titleId"].isin(title_ids)]
            is_original = rows["isOriginalTitle"] == "1"
            countries = rows[is_original & rows["region"].notna()]
            for tid, region in zip(countries["titleId"], countries["region"]):
                country_by_title.setdefault(tid, region)

            # An explicit language code counts more than the country
            language = rows["language"].map(LANGUAGE_NAMES)
            language = language.fillna(rows["region"].map(_REGION_TO_LANG))
            named = pd.DataFrame({"tid": rows["titleId"], "language": language}).dropna()
            for tid, name in named.drop_duplicates().itertuples(index=False):
                released_in.setdefault(tid, set()).add(name)

            listed = rows[~is_original & rows["region"].notna() & rows["titleId"].isin(unknown)]
            for tid, region, title in zip(listed["titleId"], listed["region"], listed["title"]):
                releases.append((tid, region, simplified(title) == original[tid]))
    else:
        logger.warning(
            "title.akas not found — titles outside the language table are judged by their people. "
            "Run POST /api/v1/download-datasets to fetch it."
        )

    codes.update(guess(unknown, people or {}, releases))
    lang_by_title = {
        tid: LANGUAGE_NAMES[code] for tid, code in codes.items() if code in LANGUAGE_NAMES
    }
    all_langs_by_title = {tid: sorted(languages) for tid, languages in released_in.items()}

    logger.info(
        "Named the language of %d / %d titles in %.2fs: %d from the table, %d guessed",
        len(lang_by_title),
        len(title_ids),
        time.perf_counter() - t0,
        len(title_ids) - len(unknown),
        len(codes.keys() & unknown),
    )
    return lang_by_title, country_by_title, all_langs_by_title


RatedPersonData = dict[str, list[str]] | None


def load_crew_for_rated_titles(
    rated_ids: list[str],
) -> tuple[RatedPersonData, RatedPersonData, RatedPersonData]:
    """Load actors, composers, and cinematographers for already-rated titles.

    Called when the candidate cache is hit and load_candidates_from_datasets
    returns None for the rated person dicts. Streams title.principals and
    name.basics filtering only for the given rated title IDs, so it's much
    faster than a full build.

    Returns (rated_actors, rated_composers, rated_cinematographers), each a
    dict of imdb_id → [name, ...], or None if principals data is unavailable.
    """
    if not rated_ids:
        return None, None, None

    settings = get_settings()
    principals_path = PROJECT_ROOT / settings.imdb_datasets.title_principals
    names_path = PROJECT_ROOT / settings.imdb_datasets.name_basics

    if not principals_path.exists():
        logger.warning("title.principals not found — actor crew for rated titles unavailable")
        return None, None, None

    rated_id_set = set(rated_ids)
    principals_df = _collect_principal_rows(principals_path, rated_id_set)
    if principals_df.empty:
        return {}, {}, {}

    nconsts = set(principals_df["nconst"].dropna().tolist())
    if not nconsts or not names_path.exists():
        return {}, {}, {}

    name_lookup = _load_name_lookup_for_nconsts(names_path, nconsts)
    actors_by_title, composers_by_title, cinematographers_by_title = _build_person_dicts(
        principals_df, name_lookup
    )
    logger.info(
        "Loaded rated-title crew: %d actors, %d composers, %d cinematographers",
        len(actors_by_title),
        len(composers_by_title),
        len(cinematographers_by_title),
    )
    return actors_by_title, composers_by_title, cinematographers_by_title


def _file_signature(path: Path) -> tuple[str, int, int] | None:
    """(path, mtime_ns, size) of a file, or None if it cannot be read."""
    try:
        st = path.stat()
    except OSError:
        return None
    return str(path), st.st_mtime_ns, st.st_size


def load_candidates_from_datasets(
    seen_ids: set[str],
) -> tuple[list[CandidateTitle], RatedPersonData, RatedPersonData, RatedPersonData]:
    """Load candidate titles from IMDB bulk dataset files.

    Merges title.basics with title.ratings, filters by quality thresholds
    and excludes titles the user has already rated.

    All large files (title.principals, name.basics, title.akas) are streamed
    in chunks to keep peak memory well under 1 GB.

    Returns (candidates, rated_actors, rated_writers, rated_composers, rated_cinematographers).
    All four dicts are None on a cache hit — taste profile comes from the saved model.
    """
    settings = get_settings()
    ds_cfg = settings.imdb_datasets

    t_total = time.perf_counter()

    # Check cache first
    cached = _load_cache()
    if cached is not None:
        candidates = [CandidateTitle(**c) for c in cached]
        before = len(candidates)
        candidates = [c for c in candidates if c.imdb_id not in seen_ids]
        kw_enriched = _attach_tmdb_keywords(candidates)
        logger.info(
            "Using cached candidates: %d total, %d after excluding %d seen IDs "
            "(%d with TMDB keywords, %.2fs)",
            before,
            len(candidates),
            len(seen_ids),
            kw_enriched,
            time.perf_counter() - t_total,
        )
        return candidates, None, None, None, None

    basics_path = PROJECT_ROOT / ds_cfg.title_basics
    ratings_path = PROJECT_ROOT / ds_cfg.title_ratings

    if not basics_path.exists() or not ratings_path.exists():
        raise FileNotFoundError(
            f"IMDB dataset files not found. Run the download first.\n"
            f"  Expected: {basics_path}\n"
            f"  Expected: {ratings_path}\n"
            f"  Use: POST /api/v1/download-datasets or run download_datasets()"
        )

    # Load title.basics — only columns we need, with type filtering
    logger.info("Loading title.basics from %s", basics_path)
    t0 = time.perf_counter()
    basics = pd.read_csv(
        basics_path,
        sep="\t",
        na_values="\\N",
        quoting=csv.QUOTE_NONE,
        dtype={
            "tconst": str,
            "titleType": str,
            "primaryTitle": str,
            "originalTitle": str,
            "isAdult": str,
            "startYear": str,
            "runtimeMinutes": str,
            "genres": str,
        },
        usecols=[
            "tconst",
            "titleType",
            "primaryTitle",
            "originalTitle",
            "isAdult",
            "startYear",
            "runtimeMinutes",
            "genres",
        ],
    )

    logger.info("  Read title.basics: %d rows in %.2fs", len(basics), time.perf_counter() - t0)

    # Filter: non-adult, desired title types, minimum year
    pre = len(basics)
    basics = basics[basics["isAdult"] != "1"]
    logger.info("  After adult filter: %d → %d", pre, len(basics))
    pre = len(basics)
    basics = basics[basics["titleType"].isin(ds_cfg.include_title_types)]
    logger.info("  After type filter (%s): %d → %d", ds_cfg.include_title_types, pre, len(basics))
    if ds_cfg.min_year > 0:
        pre = len(basics)
        basics["_year"] = pd.to_numeric(basics["startYear"], errors="coerce")
        basics = basics[basics["_year"] >= ds_cfg.min_year]
        basics = basics.drop(columns=["_year"])
        logger.info("  After year filter (>=%d): %d → %d", ds_cfg.min_year, pre, len(basics))

    # Load title.ratings
    logger.info("Loading title.ratings from %s", ratings_path)
    t0 = time.perf_counter()
    ratings = pd.read_csv(
        ratings_path,
        sep="\t",
        na_values="\\N",
        quoting=csv.QUOTE_NONE,
        dtype={"tconst": str, "averageRating": float, "numVotes": int},
    )

    logger.info("  Read title.ratings: %d rows in %.2fs", len(ratings), time.perf_counter() - t0)

    # Filter by vote count and rating thresholds
    pre = len(ratings)
    ratings = ratings[ratings["numVotes"] >= ds_cfg.min_vote_count]
    logger.info("  After vote filter (>=%d): %d → %d", ds_cfg.min_vote_count, pre, len(ratings))
    pre = len(ratings)
    ratings = ratings[ratings["averageRating"] >= ds_cfg.min_rating]
    logger.info("  After rating filter (>=%.1f): %d → %d", ds_cfg.min_rating, pre, len(ratings))

    # Merge
    merged = basics.merge(ratings, on="tconst", how="inner")
    del basics, ratings
    gc.collect()
    logger.info("Merged basics+ratings: %d titles", len(merged))

    # Exclude already-seen titles
    merged = merged[~merged["tconst"].isin(seen_ids)]
    logger.info("After excluding seen titles: %d candidates", len(merged))

    candidate_ids = set(merged["tconst"].tolist())
    all_title_ids = candidate_ids | seen_ids

    # --- Step 1: Load crew (small file — writers + directors) ---
    raw_writers, raw_directors, crew_nconsts = _load_crew_data(all_title_ids)

    # --- Step 2: Stream title.principals for actors/composers/cinematographers ---
    principals_path = PROJECT_ROOT / ds_cfg.title_principals
    if principals_path.exists():
        principals_df = _collect_principal_rows(principals_path, all_title_ids)
        principal_nconsts = set(principals_df["nconst"].dropna().tolist())
    else:
        logger.warning(
            "title.principals not found — actor/composer/cinematographer info unavailable. "
            "Run POST /api/v1/download-datasets to fetch it."
        )
        principals_df = pd.DataFrame(columns=["tconst", "nconst", "ordering", "category"])
        principal_nconsts = set()

    # What the people of a title worked in before is the best sign of its language, for the
    # titles whose language is not in the table
    known_languages = original_languages.load()
    unknown_ids = candidate_ids - known_languages.keys()
    languages_of_people = original_languages.of_people(
        unknown_ids, known_languages, _everyone(raw_directors, raw_writers, principals_df)
    )

    # --- Step 3: Build name lookup for only the nconsts we actually need ---
    names_path = PROJECT_ROOT / ds_cfg.name_basics
    all_needed_nconsts = crew_nconsts | principal_nconsts
    if names_path.exists() and all_needed_nconsts:
        name_lookup = _load_name_lookup_for_nconsts(names_path, all_needed_nconsts)
    else:
        if not names_path.exists():
            logger.warning("name.basics not found — person names unavailable")
        name_lookup = {}

    # --- Step 4: Resolve names ---
    writers_by_title = _resolve_names(raw_writers, name_lookup)
    directors_by_title = _resolve_names(raw_directors, name_lookup)
    del raw_writers, raw_directors

    actors_by_title, composers_by_title, cinematographers_by_title = _build_person_dicts(
        principals_df, name_lookup
    )
    del principals_df, name_lookup
    gc.collect()

    # --- Step 5: Stream title.akas for language/country ---
    cand_merged = merged[merged["tconst"].isin(candidate_ids)]
    original_title_by_id = cand_merged.set_index("tconst")["originalTitle"].dropna().to_dict()
    lang_by_title, country_by_title, all_langs_by_title = _load_language_data(
        candidate_ids, original_title_by_id, known_languages, languages_of_people
    )
    del known_languages, languages_of_people

    # --- Step 6: Load anime whitelist ---
    anime_ids = _load_anime_ids()

    # --- Step 7: Build CandidateTitle objects ---
    candidates = []
    for _, row in merged.iterrows():
        year = None
        if pd.notna(row["startYear"]):
            try:
                year = int(float(row["startYear"]))
            except (ValueError, OverflowError):
                pass

        runtime = None
        if pd.notna(row["runtimeMinutes"]):
            try:
                runtime = int(float(row["runtimeMinutes"]))
            except (ValueError, OverflowError):
                pass

        genres = []
        if pd.notna(row["genres"]):
            genres = [g.strip() for g in str(row["genres"]).split(",") if g.strip()]

        tconst = row["tconst"]

        is_anime = tconst in anime_ids
        if not is_anime and "Animation" in genres:
            is_anime = (
                country_by_title.get(tconst) == "JP" or lang_by_title.get(tconst) == "Japanese"
            )

        candidates.append(
            CandidateTitle(
                imdb_id=tconst,
                title=str(row["primaryTitle"]),
                original_title=str(row["originalTitle"]),
                title_type=_imdb_type_to_category(row["titleType"]),
                imdb_rating=float(row["averageRating"]),
                runtime_mins=runtime,
                year=year,
                genres=genres,
                num_votes=int(row["numVotes"]),
                directors=directors_by_title.get(tconst, []),
                actors=actors_by_title.get(tconst, []),
                language=lang_by_title.get(tconst),
                languages=all_langs_by_title.get(tconst, []),
                country_code=country_by_title.get(tconst),
                writers=writers_by_title.get(tconst, []),
                composers=composers_by_title.get(tconst, []),
                cinematographers=cinematographers_by_title.get(tconst, []),
                is_anime=is_anime,
            )
        )

    # Attach TMDB keywords from the tmdb metadata cache (if available).
    # Done before writing to candidate cache so subsequent cache hits carry them.
    kw_enriched = _attach_tmdb_keywords(candidates)
    if kw_enriched:
        logger.info("Attached TMDB keywords to %d candidates", kw_enriched)

    # Cache for next time
    _save_cache([c.model_dump() for c in candidates])

    # Extract per-person data for rated (seen) titles — used to build taste profile
    rated_actors = {tid: actors_by_title[tid] for tid in seen_ids if tid in actors_by_title}
    rated_writers = {tid: writers_by_title[tid] for tid in seen_ids if tid in writers_by_title}
    rated_composers = {
        tid: composers_by_title[tid] for tid in seen_ids if tid in composers_by_title
    }
    rated_cinematographers = {
        tid: cinematographers_by_title[tid] for tid in seen_ids if tid in cinematographers_by_title
    }
    logger.info(
        "Loaded %d candidate titles from IMDB datasets in %.2fs "
        "(rated: %d actors, %d writers, %d composers, %d cinematographers)",
        len(candidates),
        time.perf_counter() - t_total,
        len(rated_actors),
        len(rated_writers),
        len(rated_composers),
        len(rated_cinematographers),
    )
    return candidates, rated_actors, rated_writers, rated_composers, rated_cinematographers
