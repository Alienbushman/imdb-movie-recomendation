"""The language a title was made in: the shipped table, the guess for titles it does not have, and
how both reach the catalogue.

Rules on IMDb's release titles alone once made Life Is Beautiful (tt0118799) Japanese and most
Indian films English. Those releases now only help to guess, next to what the people worked in.

Catalogues built by another version of the code are thrown away, because cached titles keep the
language they had.
"""

from __future__ import annotations

import csv
import gzip
import json
import re

import pandas as pd
import pytest

from app.core.config import PROJECT_ROOT, get_settings
from app.services import candidates as cand
from app.services import original_languages as ol

N = "\\N"
LIFE, SAMURAI = "tt0118799", "tt0047478"
VITA = "La vita \u00e8 bella"
SHICHININ = "Shichinin no samurai"
# Japan's release title for Life Is Beautiful
LIFE_JP = "\u30e9\u30a4\u30d5\u30fb\u30a4\u30ba\u30fb\u30d3\u30e5\u30fc\u30c6\u30a3\u30d5\u30eb"

# (titleId, title, region, language, isOriginalTitle), as in title.akas
LIFE_AKAS = [
    (LIFE, VITA, N, N, 1),
    (LIFE, VITA, "IT", N, 0),
    (LIFE, VITA, "AE", N, 0),
    (LIFE, LIFE_JP, "JP", "ja", 0),
    (LIFE, "Life Is Beautiful", "US", N, 0),
    (LIFE, "Life Is Beautiful", "XWW", "en", 0),
    (LIFE, "Alhayat jamilah", "EG", "ar", 0),
    (LIFE, "Hayat G\u00fczeldir", "TR", "tr", 0),
]
SAMURAI_AKAS = [
    (SAMURAI, SHICHININ, N, N, 1),
    (SAMURAI, "Shichi-nin no samurai", "JP", N, 0),
    (SAMURAI, "Seven Samurai", "US", N, 0),
    (SAMURAI, "\u4e03\u6b66\u58eb", "CN", "cmn", 0),
    (SAMURAI, "Haft samurai", "IR", "fa", 0),
]
ORIGINAL = {LIFE: VITA, SAMURAI: SHICHININ}


@pytest.fixture()
def akas_file(tmp_path, monkeypatch):
    """Write rows (titleId, title, region, language, isOriginalTitle) as title.akas."""
    path = tmp_path / "title.akas.tsv.gz"
    monkeypatch.setattr(get_settings().imdb_datasets, "title_akas", str(path))

    def write(rows):
        with gzip.open(path, "wt", encoding="utf-8", newline="") as f:
            f.write(
                "titleId\tordering\ttitle\tregion\tlanguage\ttypes\tattributes\tisOriginalTitle\n"
            )
            for i, (tid, title, region, lang, orig) in enumerate(rows):
                f.write(f"{tid}\t{i}\t{title}\t{region}\t{lang}\t{N}\t{N}\t{orig}\n")

    return write


@pytest.fixture()
def table(tmp_path, monkeypatch):
    """Write a table of original languages, and have the app read that one."""
    path = tmp_path / "languages.csv.gz"
    monkeypatch.setattr(ol, "TABLE_PATH", path)

    def write(rows: dict[str, str]):
        with gzip.open(path, "wt", encoding="utf-8", newline="") as f:
            f.write("imdb_id,language\n" + "".join(f"{i},{c}\n" for i, c in rows.items()))
        return path

    return write


# ---------------------------------------------------------------------------
# The table
# ---------------------------------------------------------------------------


def test_names_come_from_the_table(table):
    table({LIFE: "it", SAMURAI: "ja", "tt0011130": ol.NO_SPEECH})
    assert ol.load() == {LIFE: "it", SAMURAI: "ja", "tt0011130": "zxx"}
    # Unknown titles and titles without speech have no name
    assert ol.names([LIFE, "tt0011130", "tt9999999"]) == {LIFE: "Italian"}


@pytest.mark.parametrize("damage", ["missing", "not compressed", "cut off", "other columns"])
def test_a_table_that_cannot_be_read_counts_as_empty(table, damage):
    path = table({f"tt{i:07}": "it" for i in range(5000)})
    if damage == "missing":
        path.unlink()
    elif damage == "not compressed":
        path.write_text("imdb_id,language\n")
    elif damage == "cut off":
        path.write_bytes(path.read_bytes()[:-2000])
    else:
        path.write_bytes(gzip.compress(b"id;code\ntt1;it\n"))
    assert ol.load() == {}
    assert ol.names([LIFE]) == {}


def test_the_shipped_table_is_well_formed():
    with gzip.open(ol.TABLE_PATH, "rt", encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    assert rows[0] == ["imdb_id", "language"]
    ids = [row[0] for row in rows[1:]]
    assert len(ids) > 200_000
    assert ids == sorted(set(ids)), "sorted and without repeats"
    assert all(re.fullmatch(r"tt\d{7,}", i) for i in ids)
    codes = {row[1] for row in rows[1:]} - {ol.NO_SPEECH}
    assert codes <= ol.LANGUAGE_NAMES.keys()
    # One code per language, or the language filter would miss some of its titles
    assert not codes & {"bs", "cnr", "hr", "sr"}, "these are sh"
    names = [ol.LANGUAGE_NAMES[c] for c in codes]
    assert len(names) == len(set(names))


def test_the_page_offers_languages_by_the_names_the_app_uses():
    """Any other name, such as Tagalog for Filipino, would be a filter that finds nothing."""
    in_table = {ol.LANGUAGE_NAMES[c] for c in set(ol.load().values()) - {ol.NO_SPEECH}}
    store = (PROJECT_ROOT / "frontend/app/stores/filters.ts").read_text(encoding="utf-8")
    offered = re.findall(r"'([^']+)'", re.search(r"ALL_LANGUAGES = \[(.*?)\]", store, re.S)[1])
    assert len(offered) > 40
    assert set(offered) <= in_table


def test_the_shipped_table_knows_titles_the_old_rules_got_wrong():
    expected = {
        LIFE: "Italian",
        SAMURAI: "Japanese",
        "tt1675434": "French",  # The Intouchables, used to be Japanese
        "tt1187043": "Hindi",  # 3 Idiots, used to be English
        "tt2631186": "Telugu",  # Baahubali: The Beginning
        "tt5074352": "Hindi",  # Dangal
        "tt0245429": "Japanese",  # Spirited Away
        "tt6751668": "Korean",  # Parasite
        "tt0068646": "English",  # The Godfather
    }
    assert ol.names(expected) == expected


# ---------------------------------------------------------------------------
# The guess
# ---------------------------------------------------------------------------


def _people(*rows: tuple[str, str]) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=["tconst", "nconst"])


def test_everybody_counts_the_same_however_much_they_made():
    known = {"tt1": "te", "tt2": "te", "tt3": "hi", "tt4": "ta"}
    people = _people(
        ("new", "nm1"), ("tt1", "nm1"), ("tt2", "nm1"), ("tt3", "nm1"),  # two of three in Telugu
        ("new", "nm2"), ("tt4", "nm2"),  # one title, in Tamil
        ("new", "nm3"),  # nothing else known: no say
    )  # fmt: skip
    shares = ol.of_people({"new"}, known, people)
    assert shares == {
        "new": {"te": pytest.approx(1 / 3), "hi": pytest.approx(1 / 6), "ta": pytest.approx(1 / 2)}
    }


def test_repeats_and_silent_titles_do_not_count():
    # IMDb's files name a person once per job, and an actor once per character
    known = {"tt1": "te", "tt2": "hi", "tt3": ol.NO_SPEECH}
    people = _people(
        ("new", "nm1"), ("new", "nm1"), ("tt1", "nm1"), ("tt1", "nm1"), ("tt2", "nm1"),
        ("tt3", "nm1"),
    )  # fmt: skip
    assert ol.of_people({"new"}, known, people) == {"new": {"te": 0.5, "hi": 0.5}}
    assert ol.of_people({"new"}, {}, people) == {}
    assert ol.of_people(set(), known, people) == {}


def test_what_the_people_worked_in_decides_between_indias_languages():
    # India lists nearly every film under its original title, whatever the language
    releases = [("new", "IN", True), ("new", "US", True), ("new", "XWW", False)]
    assert ol.guess(["new"], {"new": {"te": 0.8, "hi": 0.2}}, releases) == {"new": "te"}
    # Without the people, the most common of them would be Hindi, but the US speaks for English
    assert ol.guess(["new"], {}, releases) == {"new": "en"}
    assert ol.guess(["new"], {}, releases[:1]) == {"new": "hi"}


def test_the_home_country_decides_where_nobody_is_known():
    # The US and the bonus for English come to 3 points, the original title in Italy to 4
    releases = [("new", "IT", True), ("new", "US", False), ("new", "FR", False)]
    assert ol.guess(["new"], {}, releases) == {"new": "it"}
    # A country counts once, with its best listing
    assert ol.guess(["new"], {}, [("new", "FR", False), ("new", "FR", True)]) == {"new": "fr"}
    # Finland makes films in Swedish too, Sri Lanka in Tamil and Pakistan in Punjabi
    for country, language in (("FI", "fi"), ("LK", "si"), ("PK", "ur")):
        assert ol.guess(["new"], {}, [("new", country, True)]) == {"new": language}


def test_a_title_without_any_sign_gets_no_language():
    assert ol.guess(["new"], {}, []) == {}
    assert ol.guess(["new"], {}, [("new", "XX", True), ("other", "FR", True)]) == {}


# ---------------------------------------------------------------------------
# In the catalogue
# ---------------------------------------------------------------------------


def test_the_table_beats_the_releases(akas_file):
    akas_file(LIFE_AKAS + SAMURAI_AKAS)
    # Codes that are wrong on purpose, to see where the answer comes from
    lang, _, _ = cand._load_language_data({LIFE, SAMURAI}, ORIGINAL, {LIFE: "fr", SAMURAI: "ko"})
    assert lang == {LIFE: "French", SAMURAI: "Korean"}


def test_titles_without_speech_have_no_language_and_are_not_guessed(akas_file):
    akas_file(LIFE_AKAS)
    lang, _, _ = cand._load_language_data({LIFE}, ORIGINAL, {LIFE: ol.NO_SPEECH})
    assert lang == {}


def test_titles_outside_the_table_are_guessed(akas_file):
    akas_file(LIFE_AKAS + SAMURAI_AKAS)
    lang, _, released = cand._load_language_data({LIFE, SAMURAI}, ORIGINAL)
    # The Emirates list foreign films under their original title too: Italy goes first
    assert lang == {LIFE: "Italian", SAMURAI: "Japanese"}
    assert released[LIFE] == ["Arabic", "English", "Italian", "Japanese", "Turkish"]

    lang, _, _ = cand._load_language_data({LIFE}, ORIGINAL, {}, {LIFE: {"sq": 1.0}})
    assert lang == {LIFE: "Albanian"}


def test_the_table_and_the_people_do_without_the_file_of_releases(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings().imdb_datasets, "title_akas", str(tmp_path / "none.gz"))
    lang, countries, released = cand._load_language_data(
        {LIFE, SAMURAI, "tt9"}, ORIGINAL, {LIFE: "it"}, {SAMURAI: {"ja": 1.0}}
    )
    assert lang == {LIFE: "Italian", SAMURAI: "Japanese"}
    assert (countries, released) == ({}, {})


def test_an_unclosed_quotation_mark_does_not_swallow_the_next_titles(akas_file):
    # IMDb uses quotation marks as plain text. With pandas' default quoting, a title
    # that opens one and never closes it (tt10233364) read every following row up to
    # the next quotation mark as part of itself, so Vinland Saga lost its language.
    dish, vinland = "tt10233364", "tt10233448"
    akas_file(
        [
            (dish, '"Rolling in the Deep Dish', "US", N, 0),
            (vinland, "Vinland Saga", N, N, 1),
            (vinland, "Vinland Saga", "JP", "ja", 0),
            (LIFE, '"Vita" bella', "IT", N, 0),
        ]
    )
    lang, _, _ = cand._load_language_data({dish, vinland, LIFE})
    assert lang == {dish: "English", vinland: "Japanese", LIFE: "Italian"}


# ---------------------------------------------------------------------------
# Cache invalidation when the catalogue is built in another way
# ---------------------------------------------------------------------------

CACHE_ROW = {
    "imdb_id": "tt0000001",
    "language": "Japanese",
    "languages": [],
    "writers": [],
    "composers": [],
    "cinematographers": [],
    "is_anime": False,
    "keywords": [],
}


@pytest.fixture()
def cache_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings().data, "cache_dir", str(tmp_path))
    return tmp_path


def test_cache_from_before_the_first_version_is_deleted(cache_dir):
    path = cand._cache_path()
    path.write_text(json.dumps([CACHE_ROW]))  # no meta file
    assert cand.invalidate_stale_cache() is True
    assert not path.exists()


def test_cache_saved_by_the_current_version_is_kept(cache_dir):
    cand._save_cache([CACHE_ROW])
    meta = cache_dir / "imdb_candidates.meta.json"
    assert json.loads(meta.read_text()) == {"version": cand._CATALOGUE_VERSION}
    assert cand._CATALOGUE_VERSION == 5
    assert cand.invalidate_stale_cache() is False
    assert cand._cache_path().exists()


@pytest.mark.parametrize(
    # Servers hold the first one until this version reaches them: its languages came from rules.
    "meta",
    ['{"version": 4}', '{"lang_rules": 3}', '{"version": "5"}', "not json", "[]"],
)
def test_cache_of_another_or_unreadable_version_is_deleted(cache_dir, meta):
    cand._save_cache([CACHE_ROW])
    meta_path = cache_dir / "imdb_candidates.meta.json"
    meta_path.write_text(meta)
    assert cand.invalidate_stale_cache() is True
    assert not cand._cache_path().exists()
    assert not meta_path.exists()


def test_no_cache_means_nothing_to_invalidate(cache_dir):
    assert cand.invalidate_stale_cache() is False
