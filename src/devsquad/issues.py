"""Problems the user reports about a built app. Kept per app until they are fixed."""
import json
from datetime import datetime, timezone
from pathlib import Path

MAX_TEXT = 2000


def _path(project_dir) -> Path:
    return Path(project_dir) / ".devsquad" / "issues.json"


def _read(project_dir) -> dict:
    try:
        data = json.loads(_path(project_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"next_id": 1, "items": []}
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return {"next_id": 1, "items": []}
    ids = [i.get("id", 0) for i in data["items"] if isinstance(i, dict)]
    data["next_id"] = max(int(data.get("next_id", 1)), max(ids, default=0) + 1)
    return data


def _write(project_dir, data: dict) -> None:
    path = _path(project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load(project_dir) -> list[dict]:
    return _read(project_dir)["items"]


def add(project_dir, text: str) -> dict:
    data = _read(project_dir)
    item = {"id": data["next_id"], "text": text.strip()[:MAX_TEXT], "status": "open", "created": _now()}
    data["items"].append(item)
    data["next_id"] += 1
    _write(project_dir, data)
    return item


def open_issues(project_dir) -> list[dict]:
    return [i for i in load(project_dir) if i.get("status") == "open"]


def fixed_issues(project_dir) -> list[dict]:
    return [i for i in load(project_dir) if i.get("status") == "fixed"]


def mark_fixed(project_dir, ids) -> None:
    data = _read(project_dir)
    for item in data["items"]:
        if item["id"] in ids:
            item["status"], item["fixed"] = "fixed", _now()
    _write(project_dir, data)


def reopen(project_dir, issue_id: int) -> bool:
    data = _read(project_dir)
    for item in data["items"]:
        if item["id"] == issue_id:
            item["status"] = "open"
            item.pop("fixed", None)
            _write(project_dir, data)
            return True
    return False


def remove(project_dir, issue_id: int) -> bool:
    data = _read(project_dir)
    kept = [i for i in data["items"] if i["id"] != issue_id]
    if len(kept) == len(data["items"]):
        return False
    data["items"] = kept
    _write(project_dir, data)
    return True


def first_line(item: dict, width: int = 70) -> str:
    line = item["text"].splitlines()[0] if item["text"] else ""
    return line if len(line) <= width else line[: width - 3] + "..."


def for_developer(items: list[dict]) -> str:
    """Text for the developer. These come from the person who tried the app, so they are authoritative."""
    lines = ["These problems were reported by the user who tried the app. Fix exactly what they describe."]
    for item in items:
        body = item["text"].replace("\n", "\n  ")
        lines.append(f"- Problem #{item['id']}: {body}")
    return "\n".join(lines)


def fixed_text(project_dir, limit: int = 5) -> str:
    """Text for QA: earlier problems that were fixed, so tests can guard against them coming back."""
    items = fixed_issues(project_dir)[-limit:]
    if not items:
        return ""
    lines = ["PROBLEMS THE USER REPORTED THAT WERE FIXED (write one test for each that can be checked over HTTP; "
             "otherwise list it under NOT_TESTABLE):"]
    lines += [f"- {i['text'].replace(chr(10), ' ')}" for i in items]
    return "\n".join(lines)
