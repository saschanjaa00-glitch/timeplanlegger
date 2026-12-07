"""Live solver progress per generation run, polled by the frontend while it waits."""

from __future__ import annotations

import threading
import time
from contextvars import ContextVar
from typing import Any, Dict, Optional

# Set by the API for the duration of one /generate-schedule call.
current_key: ContextVar[Optional[str]] = ContextVar("progress_key", default=None)

_MAX_RUNS = 20
_lock = threading.Lock()
_runs: Dict[str, Dict[str, Any]] = {}


def start(key: str) -> None:
    with _lock:
        _runs.pop(key, None)
        _runs[key] = {"stage": None, "objective": None, "bound": None, "solutions": 0, "done": False, "updated": time.time()}
        while len(_runs) > _MAX_RUNS:
            _runs.pop(next(iter(_runs)))


def report(key: Optional[str], **fields: Any) -> None:
    if not key:
        return
    with _lock:
        run = _runs.get(key)
        if run is not None:
            run.update(fields, updated=time.time())


def get(key: str) -> Optional[Dict[str, Any]]:
    with _lock:
        run = _runs.get(key)
        return dict(run) if run is not None else None
