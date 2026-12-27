"""The language a title was made in: a table for the titles it covers, a small rule for the rest.

IMDb's files do not say in which language a title was made. They only list the titles it was
released under, country by country, and many countries keep the original title of a foreign film.
Rules on that list alone were right for two titles in three and called most Indian films English.

- ``app/data/original_languages.csv.gz``, shipped with the code, holds every film and series that
  had 100 votes in April 2026. ``docs/original_languages.md`` says how it was made and how often
  it is right.
- ``guess`` settles titles the table does not have, mostly newer ones. The best sign is the work
  of the people: whoever made or played in Telugu films so far has probably done so again.
"""

import csv
import gzip
import logging
import re
import zlib
from collections.abc import Iterable

import pandas as pd

from app.core.config import PROJECT_ROOT

logger = logging.getLogger(__name__)

TABLE_PATH = PROJECT_ROOT / "app" / "data" / "original_languages.csv.gz"

# ISO 639 codes, in the table and in IMDb's files. All kinds of Chinese share a name, and so do both
# kinds of Norwegian: the table cannot tell them apart. It has the one code ``sh`` for Bosnian,
# Croatian, Montenegrin and Serbian titles; only IMDb's files name those separately.
LANGUAGE_NAMES: dict[str, str] = {
    "ab": "Abkhazian",
    "ach": "Acholi",
    "af": "Afrikaans",
    "am": "Amharic",
    "ar": "Arabic",
    "arc": "Aramaic",
    "as": "Assamese",
    "ay": "Aymara",
    "az": "Azerbaijani",
    "bem": "Bemba",
    "bg": "Bulgarian",
    "bho": "Bhojpuri",
    "bm": "Bambara",
    "bn": "Bengali",
    "bo": "Tibetan",
    "bs": "Bosnian",
    "ca": "Catalan",
    "cak": "Kaqchikel",
    "chy": "Cheyenne",
    "cmn": "Chinese",
    "cnr": "Montenegrin",
    "crh": "Crimean Tatar",
    "cs": "Czech",
    "cy": "Welsh",
    "da": "Danish",
    "de": "German",
    "djb": "Djinba",
    "dz": "Dzongkha",
    "el": "Greek",
    "en": "English",
    "eo": "Esperanto",
    "es": "Spanish",
    "et": "Estonian",
    "eu": "Basque",
    "fa": "Persian",
    "ff": "Fula",
    "fi": "Finnish",
    "fo": "Faroese",
    "fr": "French",
    "ga": "Irish",
    "gl": "Galician",
    "glk": "Gilaki",
    "gu": "Gujarati",
    "guc": "Wayuu",
    "hai": "Haida",
    "haw": "Hawaiian",
    "he": "Hebrew",
    "hi": "Hindi",
    "hr": "Croatian",
    "hu": "Hungarian",
    "hy": "Armenian",
    "id": "Indonesian",
    "ig": "Igbo",
    "is": "Icelandic",
    "isv": "Interslavic",
    "it": "Italian",
    "iu": "Inuktitut",
    "ja": "Japanese",
    "jv": "Javanese",
    "ka": "Georgian",
    "kea": "Cape Verdean Creole",
    "kk": "Kazakh",
    "km": "Khmer",
    "kn": "Kannada",
    "ko": "Korean",
    "ku": "Kurdish",
    "ky": "Kyrgyz",
    "la": "Latin",
    "lb": "Luxembourgish",
    "lg": "Luganda",
    "ln": "Lingala",
    "lo": "Lao",
    "lt": "Lithuanian",
    "lv": "Latvian",
    "mi": "Maori",
    "mk": "Macedonian",
    "ml": "Malayalam",
    "mn": "Mongolian",
    "mos": "Mossi",
    "mr": "Marathi",
    "ms": "Malay",
    "mt": "Maltese",
    "my": "Burmese",
    "nb": "Norwegian",
    "ne": "Nepali",
    "nl": "Dutch",
    "nn": "Norwegian",
    "no": "Norwegian",
    "nso": "Northern Sotho",
    "nwi": "Tanna",
    "ny": "Chichewa",
    "om": "Oromo",
    "or": "Odia",
    "os": "Ossetian",
    "pa": "Punjabi",
    "pdt": "Plautdietsch",
    "pl": "Polish",
    "pov": "Guinea-Bissau Creole",
    "ps": "Pashto",
    "pt": "Portuguese",
    "qu": "Quechua",
    "ro": "Romanian",
    "rom": "Romani",
    "ru": "Russian",
    "rw": "Kinyarwanda",
    "sah": "Yakut",
    "se": "Sami",
    "sh": "Serbo-Croatian",
    "si": "Sinhala",
    "sk": "Slovak",
    "sl": "Slovenian",
    "sq": "Albanian",
    "sr": "Serbian",
    "st": "Sotho",
    "sv": "Swedish",
    "sva": "Svan",
    "sw": "Swahili",
    "ta": "Tamil",
    "tcy": "Tulu",
    "te": "Telugu",
    "tg": "Tajik",
    "th": "Thai",
    "tl": "Filipino",
    "tpw": "Tupi",
    "tr": "Turkish",
    "trv": "Seediq",
    "uk": "Ukrainian",
    "ukl": "Ukrainian Sign Language",
    "ur": "Urdu",
    "uz": "Uzbek",
    "vi": "Vietnamese",
    "wbp": "Warlpiri",
    "wo": "Wolof",
    "xh": "Xhosa",
    "xrr": "Rhaetic",
    "yi": "Yiddish",
    "yo": "Yoruba",
    "yua": "Maya",
    "yue": "Chinese",
    "zh": "Chinese",
    "zu": "Zulu",
}

# In the table: nobody speaks in it. Such a title has no language, and there is nothing to guess.
NO_SPEECH = "zxx"

# The countries that make films in a language, by the region codes in IMDb's files. XWW is the
# worldwide English title. SUHH is the Soviet Union, XWG and DDDE the two Germanys, CSHH
# Czechoslovakia, XYU, YUCS and CSXX Yugoslavia and what came after, XSA Latin America, XKV Kosovo.
# Where the signs draw level, the language further up wins.
_MADE_IN: dict[str, str] = {
    "en": "US GB AU CA NZ IE XWW",
    "fr": "FR BE CA CH LU",
    "es": "ES MX AR CO CL PE VE UY CU EC BO CR GT DO PR PA PY HN NI SV XSA",
    "de": "DE AT CH XWG DDDE LU",
    "it": "IT CH",
    "pt": "PT BR AO MZ",
    "ja": "JP",
    "ko": "KR KP",
    "zh": "CN TW HK SG MO MY",
    "ru": "RU SUHH KZ BY",
    "uk": "UA SUHH",
    "tr": "TR",
    "fa": "IR AF",
    "ar": "EG LB SA AE MA TN DZ SY IQ JO KW PS",
    "he": "IL",
    "fi": "FI",
    "sv": "SE FI",
    "da": "DK",
    "no": "NO",
    "is": "IS",
    "nl": "NL BE",
    "pl": "PL",
    "cs": "CZ CSHH",
    "sk": "SK CSHH",
    "hu": "HU",
    "ro": "RO MD",
    "bg": "BG",
    "el": "GR CY",
    "sh": "XYU RS HR BA ME YUCS CSXX",
    "sl": "SI XYU",
    "mk": "MK XYU",
    "sq": "AL XKV",
    "lt": "LT SUHH",
    "lv": "LV SUHH",
    "et": "EE SUHH",
    "ka": "GE SUHH",
    "hy": "AM SUHH",
    "az": "AZ SUHH",
    "kk": "KZ SUHH",
    "uz": "UZ SUHH",
    "mn": "MN",
    "th": "TH",
    "vi": "VN",
    "id": "ID",
    "ms": "MY SG",
    "tl": "PH",
    "km": "KH",
    "my": "MM",
    "lo": "LA",
    "hi": "IN",
    "te": "IN",
    "si": "LK",
    "ta": "IN LK",
    "ml": "IN",
    "kn": "IN",
    "mr": "IN",
    "ur": "PK IN",
    "pa": "IN PK",
    "gu": "IN",
    "bn": "IN BD",
    "as": "IN",
    "or": "IN",
    "ne": "NP",
    "sw": "KE TZ",
    "af": "ZA",
    "zu": "ZA",
    "ca": "ES",
    "gl": "ES",
    "eu": "ES",
    "ga": "IE",
    "cy": "GB",
    "ku": "TR IQ IR",
}
_RANK = {code: rank for rank, code in enumerate(_MADE_IN)}
_LANGUAGES_OF: dict[str, list[str]] = {}
for _code, _countries in _MADE_IN.items():
    for _country in _countries.split():
        _LANGUAGES_OF.setdefault(_country, []).append(_code)

# What speaks for a language, in points. Found on titles whose language was looked at one by one.
# Other numbers do as well, as long as the people count for the most.
_PEOPLE_POINTS = 8.0  # times the share of the language in what these people did before
_SAME_TITLE_POINTS = 4.0  # a country that makes films in it lists the title by its original name
_OTHER_TITLE_POINTS = 2.0  # such a country lists it by another name only
_ENGLISH_POINTS = 1.0  # when little is known, the best guess is English


def load() -> dict[str, str]:
    """Read the table: ``{imdb_id: code}``. Empty if it cannot be read, so that a run can go on."""
    try:
        with gzip.open(TABLE_PATH, "rt", encoding="utf-8", newline="") as handle:
            return {row["imdb_id"]: row["language"] for row in csv.DictReader(handle)}
    except (OSError, EOFError, UnicodeDecodeError, zlib.error, csv.Error, KeyError) as e:
        logger.warning("Original languages: %s cannot be read (%s), guessing all", TABLE_PATH, e)
        return {}


def names(imdb_ids: Iterable[str]) -> dict[str, str]:
    """The languages of these titles by name, as far as the table has them."""
    table = load()
    codes = {imdb_id: table.get(imdb_id) for imdb_id in imdb_ids}
    return {i: LANGUAGE_NAMES[code] for i, code in codes.items() if code in LANGUAGE_NAMES}


def simplified(title: object) -> str:
    """A title without case, spacing and punctuation, for telling whether two are the same."""
    return re.sub(r"[\W_]+", "", title.casefold()) if isinstance(title, str) else ""


def of_people(
    imdb_ids: set[str], known: dict[str, str], people: pd.DataFrame
) -> dict[str, dict[str, float]]:
    """In which languages the people of these titles have worked: ``{imdb_id: {code: share}}``.

    ``people`` has a row for everyone who worked on a title (``tconst``, ``nconst``), repeats
    allowed. Everybody with a title in ``known`` counts the same, for two titles or for two hundred.
    """
    here = people.loc[people["tconst"].isin(imdb_ids), ["tconst", "nconst"]].drop_duplicates()
    work = people.loc[people["nconst"].isin(here["nconst"]), ["tconst", "nconst"]].drop_duplicates()
    # A title in question is not in ``known``, so nobody is judged by the title itself.
    work = work.assign(code=work["tconst"].map(known))
    work = work[work["code"].notna() & (work["code"] != NO_SPEECH)]
    if work.empty:
        return {}
    shares = work.groupby("nconst")["code"].value_counts(normalize=True).rename("share")
    pairs = here.merge(shares.reset_index(), on="nconst")
    counted = pairs.groupby("tconst")["nconst"].nunique()
    result: dict[str, dict[str, float]] = {}
    for (imdb_id, code), total in pairs.groupby(["tconst", "code"])["share"].sum().items():
        result.setdefault(imdb_id, {})[code] = float(total / counted[imdb_id])
    return result


def guess(
    imdb_ids: Iterable[str],
    people: dict[str, dict[str, float]],
    releases: Iterable[tuple[str, str, bool]],
) -> dict[str, str]:
    """The most likely language of titles the table does not have: ``{imdb_id: code}``.

    ``people`` comes from ``of_people``. ``releases`` has the ID, the country, and whether the title
    there is the original one, for each listing. Titles without any sign are left out.
    """
    points: dict[str, dict[str, float]] = {}
    for imdb_id, country, same_title in releases:
        for code in _LANGUAGES_OF.get(country, ()):
            found = points.setdefault(imdb_id, {})
            found[code] = max(
                found.get(code, 0.0), _SAME_TITLE_POINTS if same_title else _OTHER_TITLE_POINTS
            )
    result: dict[str, str] = {}
    for imdb_id in imdb_ids:
        total = dict(points.get(imdb_id, {}))
        for code, share in people.get(imdb_id, {}).items():
            total[code] = total.get(code, 0.0) + _PEOPLE_POINTS * share
        if total:
            total["en"] = total.get("en", 0.0) + _ENGLISH_POINTS
            result[imdb_id] = min(total, key=lambda c: (-total[c], _RANK.get(c, len(_RANK)), c))
    return result
