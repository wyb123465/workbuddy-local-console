"""Cooperative shutdown for Python services; requests are tied to exact PID."""
import json
import os
from pathlib import Path
from state_store import atomic_json


def request(base, service, pid):
    atomic_json(Path(base) / f"{service}-stop-state.json", {"pid": pid})


def requested(base, service):
    path = Path(base) / f"{service}-stop-state.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("pid") == os.getpid():
            path.unlink(missing_ok=True)
            return True
    except (OSError, ValueError):
        pass
    return False
