"""What a title is like, as numbers: 31 traits scored 0-9 and a fixed list of topic tags.

IMDb's own metadata says a film is "Comedy, Crime". It does not say the film is a dry,
talky con story with a dark ending, and that is what taste hangs on. The table read here
adds it. A language model wrote each row once from general knowledge of the title. It never
saw a rating by the user, or any rating at all.

Two files are merged:

- ``app/data/title_traits.csv.gz``, shipped with the code: every title that clears a public
  popularity bar (films 30k votes, series 20k, anime 2k; released 1970 or later, IMDb 5.0+).
- ``data/title_traits_extra.csv.gz``, optional and git-ignored: anything else, such as rated
  titles below that bar. It stays out of the repository because its contents would show
  what the user has rated.

A title in neither file gets NaN everywhere, which the model is trained to handle.
``docs/title_traits.md`` holds the exact instructions, for describing more titles later.
"""

import csv
import gzip
import logging
import threading
import zlib
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path

import numpy as np

from app.core.config import PROJECT_ROOT

logger = logging.getLogger(__name__)

SHIPPED_PATH = PROJECT_ROOT / "app" / "data" / "title_traits.csv.gz"
EXTRA_PATH = PROJECT_ROOT / "data" / "title_traits_extra.csv.gz"

# Column order of the digit string in the files: (key, phrase for a high value, phrase for a
# low one). None where the absence of something is no reason worth showing.
TRAITS: tuple[tuple[str, str, str | None], ...] = (
    ("dark", "a dark tone", "a light tone"),
    ("comedy", "plenty of comedy", None),
    ("crude", "crude humour", None),
    ("absurd", "satire and absurdity", None),
    ("talk", "sharp dialogue", None),
    ("cerebral", "big ideas and puzzles", None),
    ("twist", "mystery and twists", None),
    ("tension", "strong suspense", None),
    ("scare", "real scares", None),
    ("gore", "graphic violence", None),
    ("action", "plenty of action", None),
    ("pace", "a fast pace", "a slow pace"),
    ("sentiment", "an emotional story", "little sentimentality"),
    ("romance", "a love story", None),
    ("psych", "psychological depth", None),
    ("antihero", "a morally grey lead", None),
    ("scifi", "a strong sci-fi concept", None),
    ("fantasy", "a fantasy world", None),
    ("real", "a grounded, realistic story", None),
    ("prestige", "a strong critical reputation", None),
    ("cult", "a cult following", None),
    ("blockbuster", "mainstream appeal", "off the beaten track"),
    ("family", "family viewing", None),
    ("art", "an arthouse style", None),
    ("message", "a social message", None),
    ("sequel", "part of a known series or brand", "an original story"),
    ("polarising", "a title that splits audiences", "a title most people agree on"),
    ("teen", "a teenage focus", None),
    ("fun", "an easy, entertaining watch", "a demanding watch"),
    ("craft", "high craft", None),
    ("known", "a well-known title", None),
)
# Every topic tag the files may use.
# fmt: off
TOPICS: tuple[str, ...] = (
    "time_travel", "dystopia", "post_apocalypse", "space_opera", "aliens", "ai_robots",
    "virtual_reality", "parallel_worlds", "memory_identity", "superhero", "superpowers",
    "chosen_one", "power_fantasy", "magic_school", "sword_sorcery", "fairy_tale", "mythology",
    "vampires", "zombies", "ghosts", "demons_possession", "creature", "slasher", "serial_killer",
    "body_horror", "torture", "found_footage", "psychological_breakdown", "unreliable_narrator",
    "twist_ending", "conspiracy", "heist", "con_artist", "gangster", "drugs", "prison",
    "courtroom", "detective", "spy", "assassin", "revenge", "vigilante", "western",
    "martial_arts", "war", "ww2", "politics", "journalism", "business_finance", "biography",
    "sports", "music_scene", "musical", "dance", "food", "road_trip", "coming_of_age",
    "high_school", "college", "stoner", "sex_comedy", "romcom", "love_story", "erotic", "lgbtq",
    "family_drama", "parenthood", "marriage", "grief", "mental_illness", "addiction", "religion",
    "social_justice", "female_lead", "buddy_duo", "ensemble", "misfit_outsider", "genius_lead",
    "villain_lead", "workplace", "hospital", "police", "military", "small_town", "survival",
    "disaster", "animals", "kids_adventure", "christmas", "parody", "mockumentary", "sketch",
    "sitcom", "adult_animation", "stop_motion", "anthology", "isekai", "shonen_battle",
    "slice_of_life", "harem_ecchi", "mecha", "death_game", "game_adaptation", "comic_adaptation",
    "novel_adaptation", "remake", "late_sequel", "prequel", "spin_off", "documentary_argument",
    "true_crime", "period_piece", "british_humour", "deadpan", "dark_comedy", "gross_out",
    "whimsical", "nihilistic", "uplifting", "nostalgic", "one_location", "nonlinear",
    "mind_bending", "slow_burn", "low_budget", "visually_striking", "cult_classic",
    "critics_hated", "critics_loved", "fans_disappointed",
)
# fmt: on
TRAIT_KEYS: tuple[str, ...] = tuple(key for key, _, _ in TRAITS)
DESCRIPTION_COLUMNS: tuple[str, ...] = tuple(
    [f"trait_{key}" for key in TRAIT_KEYS] + [f"topic_{topic}" for topic in TOPICS]
)
_TOPIC_POSITION = {topic: len(TRAIT_KEYS) + i for i, topic in enumerate(TOPICS)}

TitleDescription = tuple[tuple[int, ...], frozenset[str]]

_lock = threading.Lock()
_memo: tuple[tuple, dict[str, TitleDescription]] | None = None


def _read(path: Path) -> dict[str, TitleDescription]:
    """Read one table. A malformed row is skipped and counted, never guessed at.

    A file that cannot be read at all (cut off, not compressed) counts as empty: titles
    without a description still get a prediction, a crash would stop every run.
    """
    rows: dict[str, TitleDescription] = {}
    bad = 0
    try:
        with gzip.open(path, "rt", encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                digits = (row.get("traits") or "").strip()
                if len(digits) != len(TRAIT_KEYS) or not digits.isdigit() or not row.get("imdb_id"):
                    bad += 1
                    continue
                topics = frozenset((row.get("topics") or "").split())
                rows[row["imdb_id"].strip()] = (tuple(int(d) for d in digits), topics)
    except (OSError, EOFError, UnicodeDecodeError, zlib.error, csv.Error) as e:
        logger.warning("Title traits: %s cannot be read (%s), using nothing from it", path, e)
        return {}
    if bad:
        logger.warning("Title traits: skipped %d malformed rows in %s", bad, path)
    return rows


def load_title_traits() -> dict[str, TitleDescription]:
    """Return ``{imdb_id: (traits, topics)}``, reading the files again only when they change."""
    global _memo
    paths = [p for p in (SHIPPED_PATH, EXTRA_PATH) if p.exists()]
    key = tuple((str(p), p.stat().st_mtime_ns, p.stat().st_size) for p in paths)
    with _lock:
        if _memo is not None and _memo[0] == key:
            return _memo[1]
        table: dict[str, TitleDescription] = {}
        for path in paths:
            table.update(_read(path))
        if not table:
            logger.warning("Title traits: no table found, the model will use IMDb metadata only")
        else:
            logger.info("Title traits: %d titles described", len(table))
        _memo = (key, table)
        return table


@lru_cache(maxsize=1)
def shipped_ids() -> frozenset[str]:
    """Titles described in the shipped table alone, which does not depend on the ratings."""
    return frozenset(_read(SHIPPED_PATH)) if SHIPPED_PATH.exists() else frozenset()


def description_matrix(imdb_ids: Sequence[str | None]) -> np.ndarray:
    """One row per title in ``DESCRIPTION_COLUMNS`` order: traits 0-9, topics 0/1.

    A title that nothing describes is NaN all along the row, not 0.
    """
    table = load_title_traits()
    block = np.full((len(imdb_ids), len(DESCRIPTION_COLUMNS)), np.nan, dtype=np.float32)
    for row, imdb_id in enumerate(imdb_ids):
        description = table.get(imdb_id or "")
        if description is None:
            continue
        traits, topics = description
        block[row, : len(traits)] = traits
        block[row, len(traits) :] = 0.0
        for topic in topics:
            position = _TOPIC_POSITION.get(topic)
            if position is not None:
                block[row, position] = 1.0
    return block


def describe_column(imdb_id: str | None, column: str) -> str | None:
    """What a description column says about this title, in words, or None if nothing clear.

    A trait in the middle of its scale and a topic the title does not have both give None:
    "you would like it for its moderate darkness" explains nothing.
    """
    description = load_title_traits().get(imdb_id or "")
    if description is None:
        return None
    traits, topics = description
    kind, _, name = column.partition("_")
    if kind == "topic":
        return name.replace("_", " ") if name in topics else None
    value = traits[TRAIT_KEYS.index(name)]
    _, high, low = TRAITS[TRAIT_KEYS.index(name)]
    return high if value >= 6 else low if value <= 2 else None
