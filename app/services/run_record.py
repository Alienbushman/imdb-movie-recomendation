"""What became of the most recent pipeline run, kept on disk so that a restart cannot hide it.

The progress of a run lives in memory (``pipeline._progress``). When the server stopped in the
middle of a run, because of a deployment or because it ran out of memory, no trace of the run
was left: ``/status`` looked as if none had ever been started, and the page called it finished.

``data/cache/last_run.json`` is written when a run starts, at each of its steps and when it
ends. So a record without an end, of a run this process is not executing, is a run that was cut
off. Only runs that do real work are recorded: not a start answered with the results already
there, nor a run that did not get the ratings from the address somebody entered.

A record that cannot be read or written costs this information and nothing else.
"""

import json
import logging
import os
import threading
from datetime import UTC, datetime
from pathlib import Path

from app.core.config import PROJECT_ROOT, get_settings
from app.models.schemas import UnfinishedRun

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_current: dict | None = None  # the record of the run this process is executing
_before: dict = {}  # what the file said when that run began


def _path() -> Path:
    return PROJECT_ROOT / get_settings().data.cache_dir / "last_run.json"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _read() -> dict:
    try:
        record = json.loads(_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        logger.warning("Could not read the record of the last run: %s", e)
        return {}
    return record if isinstance(record, dict) else {}


def _write(record: dict) -> None:
    path = _path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(record), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as e:
        logger.warning("Could not write the record of this run at %s: %s", path, e)
        try:
            # What is left there says less than nothing: a run without an end that did end.
            path.unlink(missing_ok=True)
        except OSError:
            pass


def begin(retrain: bool) -> None:
    """A run starts its work."""
    global _current, _before
    with _lock:
        _before = _read()
        _current = {
            "started_at": _now(),
            "retrain": retrain,
            "step": 1,
            "step_label": None,
            "ended_at": None,
            "error": None,
            "last_success": _before.get("last_success"),
        }
        _write(_current)


def note_step(step: int, label: str) -> None:
    """The run has reached a step."""
    with _lock:
        if _current is not None:
            _current.update(step=step, step_label=label)
            _write(_current)


def end(error: str | None = None) -> None:
    """The run has put its results in place, or failed. Later calls for the same run do nothing."""
    global _current
    with _lock:
        if _current is None:
            return
        _current.update(ended_at=_now(), error=error)
        if error is None:
            _current["last_success"] = _current["ended_at"]
        _write(_current)
        _current = None


def withdraw() -> None:
    """The run does not count: the record says again what it said before."""
    global _current
    with _lock:
        if _current is None:
            return
        _write(_before)  # {} says that there has been no run
        _current = None


def last_success() -> str | None:
    """When the most recent complete run ended, whether or not the server restarted since."""
    with _lock:
        value = (_current or _read()).get("last_success")
    return value if isinstance(value, str) else None


def unfinished() -> UnfinishedRun | None:
    """The most recent run if it failed or was cut off; None if it is complete or still going."""
    with _lock:
        if _current is not None:
            return None
        record = _read()
    if not record.get("started_at") or (record.get("ended_at") and not record.get("error")):
        return None
    try:
        return UnfinishedRun(**{name: record.get(name) for name in UnfinishedRun.model_fields})
    except ValueError as e:  # pydantic's ValidationError is one
        logger.warning("The record of the last run makes no sense: %s", e)
        return None
