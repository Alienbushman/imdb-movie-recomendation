"""Unit tests for app.services.candidates — crew loading, name resolution, writer lookup, cast."""

import gzip
import io

import pandas as pd
import pytest

from app.core.config import get_settings
from app.services import candidates as cand
from app.services.candidates import _build_person_dicts, _load_crew_data, _resolve_names

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_tsv_gz(rows: list[str]) -> bytes:
    """Build an in-memory gzipped TSV from a list of header + data lines."""
    content = "\n".join(rows).encode()
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as f:
        f.write(content)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# _resolve_names
# ---------------------------------------------------------------------------

class TestResolveNames:
    def test_resolves_known_nconsts(self):
        raw = {"tt001": ["nm001", "nm002"]}
        lookup = {"nm001": "Alice", "nm002": "Bob"}
        result = _resolve_names(raw, lookup)
        assert result == {"tt001": ["Alice", "Bob"]}

    def test_drops_unknown_nconsts(self):
        raw = {"tt001": ["nm001", "nm_unknown"]}
        lookup = {"nm001": "Alice"}
        result = _resolve_names(raw, lookup)
        assert result == {"tt001": ["Alice"]}

    def test_drops_title_if_all_nconsts_unknown(self):
        raw = {"tt001": ["nm_unknown"]}
        lookup = {"nm001": "Alice"}
        result = _resolve_names(raw, lookup)
        assert "tt001" not in result

    def test_empty_raw(self):
        assert _resolve_names({}, {"nm001": "Alice"}) == {}

    def test_empty_lookup(self):
        raw = {"tt001": ["nm001"]}
        result = _resolve_names(raw, {})
        assert result == {}

    def test_multiple_titles(self):
        raw = {"tt001": ["nm001"], "tt002": ["nm002", "nm003"]}
        lookup = {"nm001": "Alice", "nm002": "Bob", "nm003": "Carol"}
        result = _resolve_names(raw, lookup)
        assert result["tt001"] == ["Alice"]
        assert result["tt002"] == ["Bob", "Carol"]


# ---------------------------------------------------------------------------
# _load_crew_data — writer parsing
# ---------------------------------------------------------------------------

class TestLoadCrewData:
    def test_writers_populated_from_crew(self, tmp_path, monkeypatch):
        """Titles with writer nconsts in crew.tsv produce entries in raw_writers."""
        crew_gz = _make_tsv_gz([
            "tconst\tdirectors\twriters",
            "tt001\tnm010\tnm001,nm002",
            "tt002\tnm011\t\\N",          # no writers
            "tt003\t\\N\tnm003",
        ])
        crew_file = tmp_path / "title.crew.tsv.gz"
        crew_file.write_bytes(crew_gz)

        # Patch settings so candidates reads from tmp_path
        from app.core.config import get_settings
        settings = get_settings()
        original_crew = settings.imdb_datasets.title_crew
        settings.imdb_datasets.title_crew = str(
            crew_file.relative_to(crew_file.anchor)
        )

        # Patch PROJECT_ROOT to tmp_path's root so the path resolves
        import app.services.candidates as candidates_mod
        monkeypatch.setattr(candidates_mod, "PROJECT_ROOT", crew_file.parent.parent)

        # Also fix the relative path so PROJECT_ROOT / relative == crew_file
        rel = "title.crew.tsv.gz"
        settings.imdb_datasets.title_crew = rel
        monkeypatch.setattr(
            candidates_mod, "PROJECT_ROOT", crew_file.parent
        )

        title_ids = {"tt001", "tt002", "tt003"}
        raw_writers, raw_directors, needed_nconsts = _load_crew_data(title_ids)

        assert "tt001" in raw_writers
        assert set(raw_writers["tt001"]) == {"nm001", "nm002"}
        assert "tt003" in raw_writers
        assert raw_writers["tt003"] == ["nm003"]
        # tt002 has \\N writers — should not appear
        assert "tt002" not in raw_writers

        # needed_nconsts should include all writer + director nconsts
        assert "nm001" in needed_nconsts
        assert "nm002" in needed_nconsts
        assert "nm003" in needed_nconsts

        # Restore settings
        settings.imdb_datasets.title_crew = original_crew

    def test_missing_crew_file_returns_empty(self, tmp_path, monkeypatch):
        """If crew file doesn't exist, returns empty dicts gracefully."""
        import app.services.candidates as candidates_mod
        monkeypatch.setattr(candidates_mod, "PROJECT_ROOT", tmp_path)

        from app.core.config import get_settings
        settings = get_settings()
        settings.imdb_datasets.title_crew = "nonexistent.tsv.gz"

        raw_writers, raw_directors, needed_nconsts = _load_crew_data({"tt001"})

        assert raw_writers == {}
        assert raw_directors == {}
        assert needed_nconsts == set()

    def test_title_ids_filter_applied(self, tmp_path, monkeypatch):
        """Only rows whose tconst is in title_ids are loaded."""
        crew_gz = _make_tsv_gz([
            "tconst\tdirectors\twriters",
            "tt001\tnm010\tnm001",
            "tt002\tnm011\tnm002",   # not in title_ids
        ])
        crew_file = tmp_path / "title.crew.tsv.gz"
        crew_file.write_bytes(crew_gz)

        import app.services.candidates as candidates_mod
        monkeypatch.setattr(candidates_mod, "PROJECT_ROOT", tmp_path)

        from app.core.config import get_settings
        settings = get_settings()
        settings.imdb_datasets.title_crew = "title.crew.tsv.gz"

        raw_writers, _, _ = _load_crew_data({"tt001"})  # only tt001 requested

        assert "tt001" in raw_writers
        assert "tt002" not in raw_writers


# ---------------------------------------------------------------------------
# Writer lookup round-trip: raw_writers → resolve → rated_writers shape
# ---------------------------------------------------------------------------

class TestWriterRoundTrip:
    def test_resolve_produces_rated_writers_shape(self):
        """After resolving, rated_writers has the shape expected by build_taste_profile."""
        raw_writers = {
            "tt001": ["nm001", "nm002"],
            "tt002": ["nm003"],
        }
        name_lookup = {"nm001": "Writer A", "nm002": "Writer B", "nm003": "Writer C"}
        seen_ids = {"tt001", "tt002"}

        writers_by_title = _resolve_names(raw_writers, name_lookup)
        rated_writers = {
            tid: writers_by_title[tid]
            for tid in seen_ids
            if tid in writers_by_title
        }

        assert rated_writers["tt001"] == ["Writer A", "Writer B"]
        assert rated_writers["tt002"] == ["Writer C"]

    def test_rated_writers_feeds_taste_profile(self):
        """rated_writers dict produces non-empty writer_avg in TasteProfile."""
        from app.models.schemas import RatedTitle
        from app.services.features import build_taste_profile

        titles = [
            RatedTitle(
                imdb_id="tt001", title="Film A", original_title="Film A",
                title_type="movie", user_rating=9, date_rated="2024-01-01",
                imdb_rating=8.0, runtime_mins=120, year=2020,
                genres=["Drama"], num_votes=50000,
                release_date="2020-01-01", directors=[], url="",
            ),
            RatedTitle(
                imdb_id="tt002", title="Film B", original_title="Film B",
                title_type="movie", user_rating=6, date_rated="2024-01-01",
                imdb_rating=7.0, runtime_mins=90, year=2019,
                genres=["Comedy"], num_votes=30000,
                release_date="2019-01-01", directors=[], url="",
            ),
        ]
        rated_writers = {
            "tt001": ["Writer A", "Writer B"],
            "tt002": ["Writer A"],
        }

        profile = build_taste_profile(titles, rated_writers=rated_writers)

        assert "Writer A" in profile.writer_avg, "Writer A should be in taste profile"
        assert "Writer B" in profile.writer_avg, "Writer B should be in taste profile"
        # Writer A appears in a 9-rated and a 6-rated film — avg pulled toward global mean
        assert 6.0 < profile.writer_avg["Writer A"] < 9.0


# ---------------------------------------------------------------------------
# The cast: IMDb has a row per character, a title has three places for people
# ---------------------------------------------------------------------------

NAMES = {"nm1": "Ann Able", "nm2": "Bo Baker", "nm3": "Cy Cole", "nm4": "Di Dunn"}
THREE = ["Ann Able", "Bo Baker", "Cy Cole"]


def _principals(*rows: tuple[str, int, str, str]) -> pd.DataFrame:
    """Rows of title.principals: title, place in the credits, person, category."""
    frame = pd.DataFrame(rows, columns=["tconst", "ordering", "nconst", "category"])
    return frame.astype({"ordering": "Int16"})


class TestCast:
    def test_an_actor_with_several_characters_takes_one_place(self):
        principals = _principals(
            ("tt1", 1, "nm1", "actor"),
            ("tt1", 2, "nm1", "actor"),
            ("tt1", 3, "nm1", "actor"),
            ("tt1", 4, "nm2", "actress"),
            ("tt1", 5, "nm1", "actor"),
            ("tt1", 6, "nm3", "actor"),
            ("tt1", 7, "nm4", "actress"),
            ("tt2", 1, "nm4", "actress"),
            ("tt2", 2, "nm1", "actor"),
        )
        actors, _, _ = _build_person_dicts(principals, NAMES)
        assert actors == {"tt1": THREE, "tt2": ["Di Dunn", "Ann Able"]}

    def test_the_first_character_decides_the_place(self):
        principals = _principals(
            ("tt1", 5, "nm1", "actor"),
            ("tt1", 3, "nm3", "actor"),
            ("tt1", 2, "nm2", "actress"),
            ("tt1", 1, "nm1", "actor"),
        )
        assert _build_person_dicts(principals, NAMES)[0] == {"tt1": THREE}

    def test_two_actors_who_share_a_name_are_two_people(self):
        principals = _principals(
            ("tt1", 1, "nm1", "actor"),
            ("tt1", 2, "nm5", "actor"),
            ("tt1", 3, "nm2", "actress"),
        )
        actors, _, _ = _build_person_dicts(principals, {**NAMES, "nm5": "Ann Able"})
        assert actors == {"tt1": ["Ann Able", "Ann Able", "Bo Baker"]}

    def test_whoever_also_composes_or_films_counts_there_too(self):
        principals = _principals(
            ("tt1", 1, "nm1", "actor"),
            ("tt1", 2, "nm1", "actor"),
            ("tt1", 8, "nm1", "composer"),
            ("tt1", 9, "nm1", "cinematographer"),
        )
        one = {"tt1": ["Ann Able"]}
        assert _build_person_dicts(principals, NAMES) == (one, one, one)

    @pytest.fixture
    def imdb_files(self, tmp_path, monkeypatch):
        """IMDb's six files, holding an unrated and a rated film with the same credits."""
        films = ("tt1", "tt2")
        places = ("nm1", "nm1", "nm1", "nm2", "nm3", "nm4")
        files = {
            "title_basics": [
                "tconst\ttitleType\tprimaryTitle\toriginalTitle\tisAdult\tstartYear\tendYear"
                "\truntimeMinutes\tgenres",
                *(f"{t}\tmovie\tFilm\tFilm\t0\t2001\t\\N\t90\tAnimation" for t in films),
            ],
            "title_ratings": [
                "tconst\taverageRating\tnumVotes",
                *(f"{t}\t7.5\t5000" for t in films),
            ],
            "title_principals": [
                "tconst\tordering\tnconst\tcategory\tjob\tcharacters",
                *(
                    f'{t}\t{i}\t{nconst}\tactor\t\\N\t["Character {i}"]'
                    for t in films
                    for i, nconst in enumerate(places, start=1)
                ),
            ],
            "name_basics": [
                "nconst\tprimaryName",
                *(f"{nconst}\t{name}" for nconst, name in NAMES.items()),
            ],
            "title_akas": [
                "titleId\tordering\ttitle\tregion\tlanguage\ttypes\tattributes\tisOriginalTitle",
                *(f"{t}\t1\tFilm\tUS\ten\t\\N\t\\N\t1" for t in films),
            ],
            "title_crew": ["tconst\tdirectors\twriters", *(f"{t}\tnm4\tnm4" for t in films)],
        }
        settings = get_settings()
        for name, rows in files.items():
            path = tmp_path / f"{name}.tsv.gz"
            path.write_bytes(_make_tsv_gz(rows))
            monkeypatch.setattr(settings.imdb_datasets, name, str(path))
        monkeypatch.setattr(settings.data, "cache_dir", str(tmp_path / "cache"))
        monkeypatch.setattr(cand, "_dataset_dir", lambda: tmp_path)

    def test_unrated_and_rated_titles_name_three_different_people(self, imdb_files):
        (unrated,), rated_actors, *_ = cand.load_candidates_from_datasets({"tt2"})
        assert (unrated.imdb_id, unrated.actors) == ("tt1", THREE)
        assert rated_actors == {"tt2": THREE}
        # Next time the catalogue comes from the cache, and the rated titles' cast on its own.
        (cached,), rated_actors, *_ = cand.load_candidates_from_datasets({"tt2"})
        assert (cached.actors, rated_actors) == (THREE, None)
        assert cand.load_crew_for_rated_titles(["tt2"])[0] == {"tt2": THREE}

    @pytest.mark.parametrize(
        ("table", "language", "is_anime"),
        [
            ({"tt1": "it", "tt2": "ja"}, "Italian", False),
            ({"tt2": "ja"}, "Japanese", True),  # new, by people who worked in Japanese
        ],
    )
    def test_the_language_comes_from_the_table_or_else_from_the_people(
        self, imdb_files, monkeypatch, table, language, is_anime
    ):
        monkeypatch.setattr(cand.original_languages, "load", lambda: table)
        (unrated,), *_ = cand.load_candidates_from_datasets({"tt2"})
        assert (unrated.imdb_id, unrated.language) == ("tt1", language)
        assert unrated.is_anime == is_anime, "animated, so anime if it is in Japanese"
