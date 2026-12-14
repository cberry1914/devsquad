"""Project registry (SQLite). Remembers apps across restarts."""
import re
import shutil
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


@dataclass(frozen=True)
class Project:
    id: int
    name: str
    description: str
    path: str
    status: str
    created_at: str


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "app"


class Registry:
    def __init__(self, workspace: Path):
        self.workspace = workspace
        self.db_path = workspace / "registry.db"
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS projects (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE NOT NULL,
                    description TEXT NOT NULL,
                    path TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'created',
                    created_at TEXT NOT NULL)"""
            )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def create(self, name: str, description: str) -> Project:
        slug = slugify(name)
        project_dir = self.workspace / slug
        (project_dir / "app").mkdir(parents=True, exist_ok=True)
        (project_dir / ".devsquad").mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO projects (name, description, path, created_at) VALUES (?,?,?,?)",
                (slug, description, str(project_dir), now),
            )
        return self.get(slug)  # type: ignore[return-value]

    def set_status(self, name: str, status: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE projects SET status=? WHERE name=?", (status, name))

    def delete(self, name: str) -> None:
        """Deletes the app's folder and its registry entry. Refuses folders outside the workspace."""
        project = self.get(name)
        if project is None:
            return
        target = Path(project.path).resolve()
        if self.workspace.resolve() not in target.parents:
            raise ValueError("Refusing to delete a folder outside the workspace.")
        if target.exists():
            shutil.rmtree(target)
        with closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM projects WHERE name=?", (name,))

    def get(self, name: str) -> Project | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM projects WHERE name=?", (name,)).fetchone()
        return Project(**dict(row)) if row else None

    def list(self) -> list[Project]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM projects ORDER BY id").fetchall()
        return [Project(**dict(r)) for r in rows]
