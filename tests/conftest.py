"""Fixtures that apply to every test."""

import pytest

from app.services import run_record


@pytest.fixture(autouse=True)
def no_run_in_progress(monkeypatch):
    """A test that stops a run half-way must not leave the next one with a run that never ends."""
    monkeypatch.setattr(run_record, "_current", None)
