"""Memoised load of the model bundle.

load_model_bundle() used to unpickle the model and its SHAP explainer on every
call (POST /recommendations/filter calls it per request). It now loads once per
change of the file.
"""

from __future__ import annotations

import os
import pickle

import pytest

import app.services.model as model_mod


def _bump_mtime(path, seconds: int = 2) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + seconds * 10**9))


# ---------------------------------------------------------------------------
# load_model_bundle
# ---------------------------------------------------------------------------


@pytest.fixture()
def model_path(tmp_path, monkeypatch):
    path = tmp_path / "taste_model.pkl"
    monkeypatch.setattr(model_mod, "MODEL_PATH", path)
    monkeypatch.setattr(model_mod, "_bundle_memo", None)
    return path


def _write_bundle(path, version: str) -> None:
    path.write_bytes(pickle.dumps({"model": version, "feature_names": []}))


def test_model_bundle_is_unpickled_once_per_file_version(model_path, monkeypatch):
    loads = []
    real_load = pickle.load

    def counting_load(f):
        loads.append(1)
        return real_load(f)

    monkeypatch.setattr(model_mod.pickle, "load", counting_load)
    assert model_mod.load_model_bundle() is None
    _write_bundle(model_path, "v1")
    first = model_mod.load_model_bundle()
    assert first["model"] == "v1"
    assert model_mod.load_model_bundle() is first
    assert len(loads) == 1
    _write_bundle(model_path, "v2")  # a retrain rewrites the file
    _bump_mtime(model_path)
    assert model_mod.load_model_bundle()["model"] == "v2"
    assert len(loads) == 2


def test_rewrite_that_keeps_mtime_and_size_is_not_noticed(model_path):
    # The memo key is (path, mtime, size): documents the trade-off.
    _write_bundle(model_path, "v1")
    st = model_path.stat()
    assert model_mod.load_model_bundle()["model"] == "v1"
    _write_bundle(model_path, "v2")
    os.utime(model_path, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert model_mod.load_model_bundle()["model"] == "v1"


def test_requests_read_the_old_model_until_the_new_one_is_complete(model_path, monkeypatch):
    _write_bundle(model_path, "v1")
    seen = []
    real_dump = pickle.dump

    def slow_dump(bundle, f):
        f.write(b"half of it")
        f.flush()
        seen.append(model_mod.load_model_bundle()["model"])
        f.seek(0)
        real_dump(bundle, f)

    monkeypatch.setattr(model_mod.pickle, "dump", slow_dump)
    model_mod._save_model_bundle({"model": "version 2"})
    assert seen == ["v1"]
    assert model_mod.load_model_bundle()["model"] == "version 2"
    assert list(model_path.parent.iterdir()) == [model_path]


def test_a_model_file_that_cannot_be_replaced_is_overwritten(model_path, monkeypatch):
    """Windows refuses to replace a file that somebody is reading."""

    def refuse(src, dst):
        raise PermissionError(13, "The process cannot access the file")

    monkeypatch.setattr(model_mod.os, "replace", refuse)
    _write_bundle(model_path, "v1")
    with open(model_path, "rb"):
        model_mod._save_model_bundle({"model": "version 2"})
    assert model_mod.load_model_bundle()["model"] == "version 2"
    assert list(model_path.parent.iterdir()) == [model_path]


def test_deleted_model_drops_the_memo(model_path):
    _write_bundle(model_path, "v1")
    assert model_mod.load_model_bundle() is not None
    model_path.unlink()
    assert model_mod.load_model_bundle() is None
    assert model_mod._bundle_memo is None
