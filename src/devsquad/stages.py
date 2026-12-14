"""Results of review stages (such as security) kept per app, separate from the build status."""
import json
from pathlib import Path


def _path(project_dir) -> Path:
    return Path(project_dir) / ".devsquad" / "stages.json"


def load(project_dir) -> dict:
    try:
        data = json.loads(_path(project_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def set_result(project_dir, stage: str, result: str) -> None:
    data = load(project_dir)
    data[stage] = result
    path = _path(project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def clear(project_dir) -> None:
    """Called when the code changes: earlier review results no longer apply."""
    _path(project_dir).unlink(missing_ok=True)
