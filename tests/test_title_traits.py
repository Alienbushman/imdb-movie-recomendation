"""The title description table: reading it, turning it into columns, saying it in words."""

from __future__ import annotations

import gzip

import numpy as np
import pytest

from app.models.schemas import CandidateTitle
from app.services import title_traits as tt
from app.services.features import (
    candidate_to_features,
    feature_vector_to_array,
    features_to_dataframe,
)

SCI_FI = tt.TRAIT_KEYS.index("scifi")


def _digits(**values: int) -> str:
    return "".join(str(values.get(key, 5)) for key in tt.TRAIT_KEYS)


def _write(path, rows: list[tuple[str, str, str]]) -> None:
    with gzip.open(path, "wt", encoding="utf-8", newline="") as handle:
        handle.write("imdb_id,traits,topics\n")
        handle.writelines(",".join(row) + "\n" for row in rows)


@pytest.fixture
def tables(tmp_path, monkeypatch):
    shipped, extra = tmp_path / "shipped.csv.gz", tmp_path / "extra.csv.gz"
    monkeypatch.setattr(tt, "SHIPPED_PATH", shipped)
    monkeypatch.setattr(tt, "EXTRA_PATH", extra)
    monkeypatch.setattr(tt, "_memo", None)
    _write(shipped, [("tt1", _digits(scifi=9, dark=0), "heist time_travel not_a_topic")])
    return shipped, extra


def test_both_files_are_read_and_the_extra_one_is_optional(tables):
    _, extra = tables
    assert set(tt.load_title_traits()) == {"tt1"}
    _write(extra, [("tt2", _digits(), "")])
    assert set(tt.load_title_traits()) == {"tt1", "tt2"}  # picked up without a restart


def test_no_table_at_all_is_not_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(tt, "SHIPPED_PATH", tmp_path / "none.gz")
    monkeypatch.setattr(tt, "EXTRA_PATH", tmp_path / "none-either.gz")
    monkeypatch.setattr(tt, "_memo", None)
    assert np.isnan(tt.description_matrix(["tt1"])).all()


def test_malformed_rows_are_skipped(tables):
    shipped, _ = tables
    good = _digits()
    _write(shipped, [("tt1", good, ""), ("tt2", good[:-1], ""), ("tt3", "x" + good[1:], "")])
    assert set(tt.load_title_traits()) == {"tt1"}


@pytest.mark.parametrize(
    "damage", [lambda b: b[:-12], lambda b: b"imdb_id,traits,topics\n", lambda b: b""]
)
def test_a_damaged_extra_file_is_left_out(tables, damage):
    """It is copied to servers by hand. Half a copy must not stop every run."""
    _, extra = tables
    _write(extra, [(f"tt{i}", _digits(), "heist") for i in range(2, 500)])
    extra.write_bytes(damage(extra.read_bytes()))
    assert set(tt.load_title_traits()) == {"tt1"}


def test_an_unknown_title_is_missing_not_zero(tables):
    block = tt.description_matrix(["tt1", "tt404", None])
    row = dict(zip(tt.DESCRIPTION_COLUMNS, block[0]))
    assert row["trait_scifi"] == 9 and row["trait_dark"] == 0
    assert row["topic_heist"] == 1 and row["topic_dystopia"] == 0
    assert np.isnan(block[1:]).all()


def test_training_table_and_single_row_agree(tables):
    """The two code paths that build model input must give the same columns and values."""
    vectors = [
        candidate_to_features(
            CandidateTitle(
                imdb_id=imdb_id,
                title="T",
                original_title="T",
                title_type="movie",
                genres=["Drama"],
                imdb_rating=7.0,
                num_votes=1000,
                year=2000,
                runtime_mins=100,
            )
        )
        for imdb_id in ("tt1", "tt404")
    ]
    table = features_to_dataframe(vectors)
    names = list(table.columns)
    assert set(tt.DESCRIPTION_COLUMNS) <= set(names)
    for i, vector in enumerate(vectors):
        expected = table.iloc[i].to_numpy(dtype=float)
        np.testing.assert_allclose(feature_vector_to_array(vector, names), expected)


def test_descriptions_in_words(tables):
    assert tt.describe_column("tt1", "trait_scifi") == "a strong sci-fi concept"
    assert tt.describe_column("tt1", "trait_dark") == "a light tone"
    assert tt.describe_column("tt1", "trait_comedy") is None  # middling: nothing to say
    assert tt.describe_column("tt1", "topic_time_travel") == "time travel"
    assert tt.describe_column("tt1", "topic_dystopia") is None  # it is not about that
    assert tt.describe_column("tt404", "trait_scifi") is None


def test_a_missing_quality_is_not_given_as_a_reason(tables):
    shipped, _ = tables
    _write(shipped, [("tt1", _digits(scifi=0, craft=1), "")])
    assert tt.describe_column("tt1", "trait_scifi") is None
    assert tt.describe_column("tt1", "trait_craft") is None


def test_the_shipped_table_is_well_formed():
    with gzip.open(tt.SHIPPED_PATH, "rt", encoding="utf-8") as handle:
        lines = handle.read().splitlines()[1:]
    table = tt._read(tt.SHIPPED_PATH)
    assert len(table) == len(lines) > 8000  # nothing malformed, no title twice
    assert set().union(*(topics for _, topics in table.values())) <= set(tt.TOPICS)
    assert np.mean([traits[SCI_FI] for traits, _ in table.values()]) < 5
