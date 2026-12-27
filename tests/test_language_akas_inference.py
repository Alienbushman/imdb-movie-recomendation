"""Original-language inference from title.akas (_load_language_data, rules v2).

Life Is Beautiful (tt0118799) used to read Japanese: its isOriginalTitle row has
no region or language, Italy lists it under the original title with no explicit
language, and the explicit-language rows are dubbed releases, Japan's in
katakana, which scored +2 for "script matches language". Seven Samurai
(tt0047478) must stay Japanese. Candidate caches built by another version of the
code are thrown away, because cached titles keep their old language.

Each test streams a tiny gzipped akas fixture from tmp_path.
"""

from __future__ import annotations

import gzip
import json

import pytest

from app.core.config import get_settings
from app.services import candidates as cand

N = "\\N"
LIFE, SAMURAI = "tt0118799", "tt0047478"
VITA = "La vita \u00e8 bella"
SHICHININ = "Shichinin no samurai"
# Japan's release title for Life Is Beautiful, in katakana.
LIFE_JP = "\u30e9\u30a4\u30d5\u30fb\u30a4\u30ba\u30fb\u30d3\u30e5\u30fc\u30c6\u30a3\u30d5\u30eb"

LIFE_AKAS = [
    (LIFE, VITA, N, N, 1),
    (LIFE, VITA, "IT", N, 0),
    (LIFE, VITA, "AE", N, 0),
    (LIFE, LIFE_JP, "JP", "ja", 0),
    (LIFE, "Life Is Beautiful", "US", N, 0),
    (LIFE, "Life Is Beautiful", "XWW", "en", 0),
    (LIFE, "Alhayat jamilah", "EG", "ar", 0),
    (LIFE, "Hayat G\u00fczeldir", "TR", "tr", 0),
    (LIFE, "\u7f8e\u4e3d\u4eba\u751f", "CN", "cmn", 0),
    (LIFE, "La vie est belle", "FR", N, 0),
]
SAMURAI_AKAS = [
    (SAMURAI, SHICHININ, N, N, 1),
    (SAMURAI, "\u4e03\u4eba\u306e\u4f8d", "JP", "ja", 0),
    (SAMURAI, "Shichi-nin no samurai", "JP", N, 0),
    (SAMURAI, "Seven Samurai", "US", N, 0),
    (SAMURAI, "Seven Samurai", "XWW", "en", 0),
    (SAMURAI, "\u4e03\u6b66\u58eb", "CN", "cmn", 0),
    (SAMURAI, "Haft samurai", "IR", "fa", 0),
]
ORIGINAL = {LIFE: VITA, SAMURAI: SHICHININ}
PRIMARY = {LIFE: "Life Is Beautiful", SAMURAI: "Seven Samurai"}


@pytest.fixture()
def akas_file(tmp_path, monkeypatch):
    """Write akas rows (titleId, title, region, language, isOriginalTitle) as title.akas."""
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


def test_life_is_beautiful_is_italian_and_seven_samurai_japanese(akas_file):
    akas_file(LIFE_AKAS + SAMURAI_AKAS)
    lang, _, all_langs = cand._load_language_data(
        {LIFE, SAMURAI}, original_titles=ORIGINAL, primary_titles=PRIMARY
    )
    assert lang[LIFE] == "Italian"
    assert lang[SAMURAI] == "Japanese"
    # AE lists foreign films under their original title, so it no longer says Arabic.
    assert "Italian" in all_langs[LIFE]


def test_original_title_without_a_language_is_matched_to_its_region(akas_file):
    # Step 2b on its own: the original title appears only in Italy (no explicit
    # language), against two explicit dubbed releases.
    akas_file(
        [
            (LIFE, VITA, N, N, 1),
            (LIFE, VITA, "IT", N, 0),
            (LIFE, LIFE_JP, "JP", "ja", 0),
            (LIFE, "Alhayat jamilah", "EG", "ar", 0),
        ]
    )
    lang, _, _ = cand._load_language_data({LIFE}, original_titles=ORIGINAL, primary_titles=PRIMARY)
    assert lang[LIFE] == "Italian"


def test_a_katakana_release_title_no_longer_outscores_the_other_releases(akas_file):
    # No original-title match, so step 3 decides. The katakana JP row used to earn
    # +3 (region +1, script +2) and win; now it scores +1 like the Turkish and the
    # Italian rows, and the three-way tie is left to step 4, whose mode is Italian.
    akas_file(
        [
            (LIFE, VITA, N, N, 1),
            (LIFE, LIFE_JP, "JP", "ja", 0),
            (LIFE, "Hayat G\u00fczeldir", "TR", "tr", 0),
            (LIFE, "La vita e bella", "IT", N, 0),
            (LIFE, "La vita e bella!", "IT", "it", 0),
        ]
    )
    lang, _, _ = cand._load_language_data(
        {LIFE}, original_titles={LIFE: "Life, Beautiful"}, primary_titles=PRIMARY
    )
    assert lang[LIFE] == "Italian"


def test_a_step_3_tie_is_not_settled_alphabetically(akas_file):
    # Arabic and Turkish tie at +1. idxmax used to take the alphabetically first
    # (Arabic); now the tie falls through to step 4, where Italy's two rows win.
    akas_file(
        [
            (LIFE, VITA, N, N, 1),
            (LIFE, "Alhayat jamilah", "EG", "ar", 0),
            (LIFE, "Hayat G\u00fczeldir", "TR", "tr", 0),
            (LIFE, "La vita e bella", "IT", N, 0),
            (LIFE, "Vita bella", "IT", N, 0),
        ]
    )
    lang, _, _ = cand._load_language_data(
        {LIFE}, original_titles={LIFE: "Life, Beautiful"}, primary_titles=PRIMARY
    )
    assert lang[LIFE] == "Italian"


def test_kanji_and_kana_release_title_still_confirms_japanese(akas_file):
    # Step 3 again (no aka equals the original title): the JP title is kanji and
    # hiragana, not katakana, so it keeps its +2 and Seven Samurai stays Japanese.
    rows = [r for r in SAMURAI_AKAS if r[4] == 0 and r[1] != "Shichi-nin no samurai"]
    akas_file(rows)
    lang, _, _ = cand._load_language_data(
        {SAMURAI}, original_titles=ORIGINAL, primary_titles=PRIMARY
    )
    assert lang[SAMURAI] == "Japanese"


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


def test_mostly_katakana():
    assert cand._mostly_katakana(LIFE_JP)
    assert not cand._mostly_katakana("\u4e03\u4eba\u306e\u4f8d")
    assert not cand._mostly_katakana("Seven Samurai")
    assert not cand._mostly_katakana(None)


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
    assert cand._CATALOGUE_VERSION == 4
    assert cand.invalidate_stale_cache() is False
    assert cand._cache_path().exists()


@pytest.mark.parametrize(
    # Servers hold the first one until this version reaches them: it had actors twice.
    "meta",
    ['{"lang_rules": 3}', '{"version": 3}', '{"version": "4"}', "not json", "[]"],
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
