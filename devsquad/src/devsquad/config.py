"""Settings. Standard library only; reads env vars and an optional .env file."""
import os
from dataclasses import dataclass
from pathlib import Path


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass(frozen=True)
class Settings:
    workspace: Path
    model: str
    max_tokens: int = 1000


def load_settings() -> Settings:
    _load_dotenv(Path.cwd() / ".env")
    workspace = Path(os.environ.get("DEVSQUAD_WORKSPACE", "workspace")).resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    model = os.environ.get("DEVSQUAD_MODEL", "claude-sonnet-5-5")
    return Settings(workspace=workspace, model=model)
