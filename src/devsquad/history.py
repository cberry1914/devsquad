"""Append-only log of what each agent did, stored per project."""
import json
from datetime import datetime, timezone
from pathlib import Path


def log_event(project_dir: Path, agent: str, event: str, detail: str = "") -> None:
    path = project_dir / ".devsquad" / "history.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "agent": agent,
        "event": event,
        "detail": detail,
    }
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
