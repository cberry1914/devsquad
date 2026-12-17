"""Finds the parts of an app's files that matter for a question, and computes the app's facts.

Standard library only: no embeddings, no index to keep in sync. It reads the files fresh on every
question, so answers never go stale when the code or the reports change.
"""
import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path

from devsquad import issues, runner, stages

CHUNK_LINES = 40
MAX_CHUNK_CHARS = 1800
MAX_FILE_BYTES = 60_000
SKIP_DIRS = {"node_modules", ".git", "__pycache__", ".venv", "venv", "dist", "build", ".next", "vendor", "coverage"}
SKIP_FILES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock"}
TEXT_EXTENSIONS = {".html", ".htm", ".css", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".py", ".json", ".md",
                   ".txt", ".yml", ".yaml", ".toml", ".sh", ".cfg", ".ini"}
STOPWORDS = set("""a an the is are was were be been am do does did how what why when where which who whom can could should would
will shall may might must i me my we our you your it its this that these those to of in on at for from by with about as and or
but if then so not no yes there their they them he she his her us please tell explain show give""".split())

# (words in the question, text that must appear in the source's name, boost)
INTENTS = [
    (("why", "chose", "choose", "stack", "decision", "decide", "framework", "language", "technology", "alternative",
      "tradeoff", "architecture"), "architecture/", 6.0),
    (("run", "start", "launch", "open", "port", "url", "browser", "stop", "server", "install", "command", "runbook"),
     "runbook", 5.0),
    (("test", "qa", "quality", "verdict", "pass", "fail", "regression"), "qa-report", 6.0),
    (("secur", "vulnerab", "safe", "risk", "attack", "secret", "eval", "scan"), "security-report", 6.0),
    (("problem", "bug", "issue", "broken", "reported", "wrong"), "problems-reported", 5.0),
    (("history", "happened", "when", "who", "built"), "history", 3.0),
    (("feature", "requirement", "spec", "goal", "purpose", "criteria", "supposed", "about", "overview",
      "describe", "summar", "app for", "what is", "what does"), "spec.md", 4.0),
    (("doc", "guide", "usage", "use"), "docs/", 3.0),
]


@dataclass
class Chunk:
    path: str   # label such as "app/index.html" or ".devsquad/spec.md"
    start: int
    end: int
    text: str

    @property
    def label(self) -> str:
        return f"{self.path}:{self.start}-{self.end}"


# ------------------------------------------------------------------ reading files
def _split(path_label: str, text: str) -> list[Chunk]:
    lines = [line[:300] for line in text.splitlines()]
    chunks, i = [], 0
    while i < len(lines):
        j = min(i + CHUNK_LINES, len(lines))
        while j > i + 1 and sum(len(line) + 1 for line in lines[i:j]) > MAX_CHUNK_CHARS:
            j -= 1
        chunks.append(Chunk(path_label, i + 1, j, "\n".join(lines[i:j])))
        i = j
    return chunks


def _read(path: Path) -> str | None:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def app_files(project_dir: Path) -> list[Path]:
    base = Path(project_dir) / "app"
    found = []
    for current, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(files):
            path = Path(current) / name
            if name not in SKIP_FILES and not name.endswith(".min.js") and path.suffix.lower() in TEXT_EXTENSIONS:
                found.append(path)
    return found


def collect_chunks(project_dir: Path) -> list[Chunk]:
    project_dir = Path(project_dir)
    meta = project_dir / ".devsquad"
    arch = meta / "architecture"
    wanted = [meta / "spec.md", arch / "stack-proposal.md", *sorted(arch.glob("adr-*.md")), arch / "qa-log.md",
              meta / "reports" / "qa-report.md", meta / "reports" / "security-report.md", meta / "build-notes.md",
              *sorted((meta / "docs").glob("*.md"))]
    chunks: list[Chunk] = []
    for path in wanted + app_files(project_dir):
        text = _read(path) if path.is_file() else None
        if text:
            chunks += _split(path.relative_to(project_dir).as_posix(), text)
    items = issues.load(project_dir)
    if items:
        lines = [f"Problem #{i['id']} [{i['status']}]: {i['text']}".replace("\n", " ") for i in items]
        chunks += _split("problems-reported", "\n".join(lines))
    history = meta / "history.jsonl"
    if history.is_file():
        rows = []
        for line in history.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            rows.append(f"{e.get('time', '')[:19]} {e.get('agent', '')}: {e.get('event', '')} {str(e.get('detail', ''))[:80]}".strip())
        if rows:
            chunks += _split("history", "\n".join(rows))
    return chunks


# -------------------------------------------------------------------------- facts
def md_section(text: str, heading: str) -> str:
    """The body of a '## Heading' section in a markdown file ('' if missing)."""
    match = re.search(rf"^##\s+{re.escape(heading)}[^\n]*\n(.*?)(?=^##\s|\Z)", text, re.IGNORECASE | re.MULTILINE | re.DOTALL)
    return match.group(1).strip() if match else ""


def verdict_of(report: Path) -> str:
    if not report.is_file():
        return "not run yet"
    match = re.search(r"^##\s*Verdict:\s*(.+)$", report.read_text(encoding="utf-8", errors="replace"), re.MULTILINE)
    return match.group(1).strip() if match else "unknown"


def stack_decision(project_dir: Path) -> str:
    adrs = sorted((Path(project_dir) / ".devsquad" / "architecture").glob("adr-*-stack.md"))
    if not adrs:
        return "not decided yet"
    return md_section(adrs[-1].read_text(encoding="utf-8", errors="replace"), "Decision") or "see the decision record"


def facts(project, project_dir: Path | None = None) -> str:
    """Facts computed by DevSquad from the project's state (not written by a language model)."""
    project_dir = Path(project_dir or project.path)
    settings = runner.current_run_settings(project_dir)
    if settings:
        port = f", always on port {settings['port']}" if settings.get("port") else ", on a free port that DevSquad picks"
        run = f"`{settings['command']}`{port}"
    else:
        run = "no run command saved yet"
    done = stages.load(project_dir)
    reports = project_dir / ".devsquad" / "reports"
    files = [p.relative_to(project_dir).as_posix() for p in app_files(project_dir)][:25]
    open_n, fixed_n = len(issues.open_issues(project_dir)), len(issues.fixed_issues(project_dir))
    return "\n".join([
        f"- App name: {project.name}",
        f"- What it should do (as you described it): {project.description}",
        f"- Status: {project.status}",
        f"- App folder: {project_dir / 'app'}",
        f"- Stack decision: {stack_decision(project_dir)}",
        f"- How it runs: {run}",
        f"- QA verdict: {verdict_of(reports / 'qa-report.md')}",
        f"- Security verdict: {verdict_of(reports / 'security-report.md')}",
        f"- Documentation: {'written' if done.get('docs') == 'done' else 'not written yet'}",
        f"- Problems reported by the user: {open_n} open, {fixed_n} fixed",
        f"- Files in the app folder: {', '.join(files) if files else '(none yet)'}",
    ])


# ----------------------------------------------------------------------- searching
def _stem(word: str) -> str:
    for suffix in ("ing", "ed", "es", "s"):
        if len(word) > len(suffix) + 2 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


def tokens(text: str) -> list[str]:
    return [_stem(w) for w in re.findall(r"[a-z0-9_]+", text.lower()) if w not in STOPWORDS and len(w) > 1]


def search(chunks: list[Chunk], question: str, limit_chars: int = 9000, max_chunks: int = 12) -> list[Chunk]:
    """The chunks most useful for the question, best first, within a size budget."""
    if not chunks:
        return []
    terms = set(tokens(question))
    lowered = question.lower()
    docs = [tokens(c.text + " " + c.path.replace("/", " ").replace(".", " ")) for c in chunks]
    freq: dict[str, int] = {}
    for words in docs:
        for w in set(words):
            freq[w] = freq.get(w, 0) + 1
    scored = []
    for chunk, words in zip(chunks, docs):
        score = 0.0
        counts: dict[str, int] = {}
        for w in words:
            counts[w] = counts.get(w, 0) + 1
        for term in terms:
            if term in counts:
                score += math.log(1 + len(chunks) / (1 + freq[term])) * (1 + math.log(counts[term]))
        for keywords, where, boost in INTENTS:
            if any(k in lowered for k in keywords) and where in chunk.path:
                score += boost
        scored.append((score, chunk))
    scored.sort(key=lambda item: (-item[0], item[1].path, item[1].start))
    if scored[0][0] <= 0:  # nothing matched: give the model the spec so it has something real to say
        return [c for c in chunks if c.path.endswith("spec.md")][:1] or chunks[:1]
    chosen, used = [], 0
    for score, chunk in scored:
        if score <= 0:
            break
        if len(chosen) >= max_chunks or used + len(chunk.text) > limit_chars:
            continue
        chosen.append(chunk)
        used += len(chunk.text)
    # The spec says what the app is for, so it is always part of the context (when it fits).
    spec = next((c for c in chunks if c.path.endswith("spec.md")), None)
    if spec and spec not in chosen and used + len(spec.text) <= limit_chars:
        chosen.append(spec)
    return chosen
