"""Instructor: answers questions about an app from its own files, and writes its documentation."""
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from devsquad import knowledge, runner, stages
from devsquad.agents.base import Agent
from devsquad.history import log_event
from devsquad.llm import LLMError
from devsquad.registry import Project, Registry

INSTRUCTOR_PROMPT = """You are the Instructor on a software dev team. You answer questions about ONE app,
using only the FACTS and FILE EXCERPTS you are given.

Rules:
- Use only the given material. Never guess about code, commands, ports, hosting or decisions that are not shown.
- Cite what you say with the file and lines it came from, written exactly like [app/index.html:1-40],
  using the labels shown before each excerpt. Facts can be cited as [facts].
- If the material does not answer the question, begin your reply with: NOT FOUND IN THE PROJECT FILES
  Then say what the project would need to contain, and what the user can do.
- Write in plain, friendly language for someone who is not a programmer. Short paragraphs.
  When asked how to do something, give the exact steps or commands."""

CITE_RE = re.compile(r"\[([^\[\]:]+?):(\d+)(?:\s*[-\u2013]\s*(\d+))?\]")
NOT_FOUND = "NOT FOUND IN THE PROJECT FILES"


@dataclass
class Answer:
    text: str
    sources: list = field(default_factory=list)
    found: bool = True
    notes: list = field(default_factory=list)
    offline: bool = False  # True when the model could not be reached and the answer is just file excerpts


def verify_citations(text: str, chunks: list) -> tuple[str, list, int]:
    """Keeps only citations that match an excerpt the model was actually given.
    Returns (text without invalid citations, valid sources, number removed)."""
    removed = 0
    sources: list[str] = []

    def check(match: re.Match) -> str:
        nonlocal removed
        path, start = match.group(1).strip(), int(match.group(2))
        end = int(match.group(3) or start)
        for chunk in chunks:
            if chunk.path == path and start <= chunk.end and end >= chunk.start:
                label = f"{path}:{start}-{end}" if end != start else f"{path}:{start}"
                if label not in sources:
                    sources.append(label)
                return match.group(0)
        removed += 1
        return ""

    cleaned = CITE_RE.sub(check, text)
    return re.sub(r"[ \t]{2,}", " ", cleaned).replace(" .", ".").replace(" ,", ","), sources, removed


class Instructor(Agent):
    role = "instructor"
    system_prompt = INSTRUCTOR_PROMPT
    max_tokens = 1500

    # ------------------------------------------------------------- answering
    def ask(self, project: Project, question: str, history: list | None = None) -> Answer:
        project_dir = Path(project.path)
        chunks = knowledge.search(knowledge.collect_chunks(project_dir), question)
        excerpts = "\n\n".join(f"[{c.path}:{c.start}-{c.end}]\n{c.text}" for c in chunks) or "(no files yet)"
        recent = "\n".join(f"Q: {q}\nA: {a[:300]}" for q, a in (history or [])[-3:])
        prompt = (f"FACTS (computed by DevSquad):\n{knowledge.facts(project)}\n\n"
                  + (f"CONVERSATION SO FAR:\n{recent}\n\n" if recent else "")
                  + f"FILE EXCERPTS:\n{excerpts}\n\nQUESTION: {question}")
        notes: list[str] = []
        try:
            reply = self.run(prompt).strip()
        except LLMError as exc:
            lines = ["I could not reach the language model, so here are the most relevant parts of the project files:"]
            lines += [f"\n[{c.path}:{c.start}-{c.end}]\n{c.text[:600]}" for c in chunks[:4]]
            answer = Answer("\n".join(lines), [c.label for c in chunks[:4]], True, [str(exc)], offline=True)
            self._save(project_dir, question, answer)
            return answer
        facts_chunk = knowledge.Chunk("facts", 1, 1, "")
        text, sources, removed = verify_citations(reply.replace("[facts]", "[facts:1]"), chunks + [facts_chunk])
        text = text.replace("[facts:1]", "[facts]")
        sources = [s for s in sources if not s.startswith("facts:")]
        found = not text.upper().startswith(NOT_FOUND)
        if removed:
            notes.append(f"{removed} reference(s) were removed because they did not match any file I was given.")
        if found and not sources and "[facts]" not in text:
            notes.append("No source could be verified for this answer, so treat it with care.")
        answer = Answer(text, sources, found, notes)
        self._save(project_dir, question, answer)
        return answer

    @staticmethod
    def _save(project_dir: Path, question: str, answer: Answer) -> None:
        path = project_dir / ".devsquad" / "instructor" / "chat.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "question": question,
                 "answer": answer.text, "sources": answer.sources, "found": answer.found}
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")

    # --------------------------------------------------------- documentation
    def write_docs(self, project: Project, registry: Registry | None = None) -> list[Path]:
        project_dir = Path(project.path)
        docs = project_dir / ".devsquad" / "docs"
        docs.mkdir(parents=True, exist_ok=True)
        log_event(project_dir, self.role, "docs_started")
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        footer = f"\n---\nWritten by the DevSquad instructor on {stamp}. Rewrite it from the menu after the app changes.\n"
        written = {
            "overview.md": self._overview(project, project_dir) + footer,
            "runbook.md": self._runbook(project, project_dir) + footer,
            "architecture.md": self._architecture(project, project_dir) + footer,
            "user-guide.md": self._user_guide(project, project_dir) + footer,
        }
        paths = []
        for name, text in written.items():
            path = docs / name
            path.write_text(text, encoding="utf-8")
            paths.append(path)
        stages.set_result(project_dir, "docs", "done")
        log_event(project_dir, self.role, "docs_written", ", ".join(written))
        return paths

    @staticmethod
    def _file_tree(project_dir: Path) -> str:
        lines = []
        for path in knowledge.app_files(project_dir)[:60]:
            try:
                count = len(path.read_text(encoding="utf-8", errors="replace").splitlines())
            except OSError:
                count = 0
            lines.append(f"- {path.relative_to(project_dir / 'app').as_posix()} ({count} lines)")
        return "\n".join(lines) or "- (no files yet)"

    def _overview(self, project, project_dir: Path) -> str:
        meta = project_dir / ".devsquad"
        return "\n".join([
            f"# {project.name}", "", project.description, "",
            "## At a glance", knowledge.facts(project), "",
            "## What is in the app folder", self._file_tree(project_dir), "",
            "## Where things are kept",
            f"- The app: {project_dir / 'app'}",
            f"- Its spec: {meta / 'spec.md'}",
            f"- Decision records: {meta / 'architecture'}",
            f"- QA and security reports: {meta / 'reports'}",
            f"- The log of what each agent did: {meta / 'history.jsonl'}",
            f"- This documentation: {meta / 'docs'}", ""])

    def _runbook(self, project, project_dir: Path) -> str:
        settings = runner.current_run_settings(project_dir)
        lines = [f"# Runbook: {project.name}", ""]
        lines += ["## Start and stop it with DevSquad",
                  "1. Run `devsquad`, choose **Open an app**, and pick this app.",
                  "2. Choose **Run the app**. DevSquad prints the address to open in your browser.",
                  "3. Press Enter in the terminal to stop the app.", ""]
        if settings:
            command = settings["command"]
            port = settings.get("port") or 5000
            shown = command.replace("{port}", str(port))
            folder = project_dir / "app"
            lines += ["## Start it by hand (without DevSquad)",
                      f"Open a terminal in `{folder}`, then run one of these:", "",
                      f"- Linux or macOS: `PORT={port} {shown}`",
                      f"- Windows PowerShell: `$env:PORT={port}; {shown}`",
                      f"- Windows Command Prompt: `set PORT={port} && {shown}`", "",
                      f"Then open http://localhost:{port} in your browser. Press Ctrl+C in the terminal to stop it.", ""]
            lines += ["## Ports",
                      (f"This app always uses port {settings['port']}." if settings.get("port")
                       else "DevSquad picks a free port each time and passes it to the app in the PORT environment variable."),
                      "If you see 'address already in use', another program holds the port. "
                      "On Linux, `ss -ltnp | grep :PORT` shows which one; on Windows, `netstat -ano | findstr :PORT`.", ""]
        else:
            lines += ["## Start it by hand", "No run command is saved yet. Build the app first, or set one under "
                      "**More actions > Set the run command**.", ""]
        meta = project_dir / ".devsquad"
        lines += ["## Logs and records",
                  f"- What the app printed on its last run: {meta / 'app.log'}",
                  f"- What each agent did: {meta / 'history.jsonl'}", "",
                  "## Check the app again",
                  "- **QA test:** More actions > Run the QA test. It writes `.devsquad/reports/qa-report.md`.",
                  "- **Security review:** More actions > Run the security review. It writes `.devsquad/reports/security-report.md`.",
                  "- **Found a problem?** Choose **Report or fix problems** on the app screen and describe what went wrong.", "",
                  "## If something goes wrong",
                  "- *The app does not start:* read the last lines of the app log above. DevSquad also prints a likely cause.",
                  "- *A page loads but the buttons do nothing:* the page's script has an error. Run the QA test; with browser "
                  "testing set up it shows the error and the line of code.",
                  "- *'Command not found':* the program in the run command is not installed on this machine.", ""]
        return "\n".join(lines)

    def _architecture(self, project, project_dir: Path) -> str:
        arch = project_dir / ".devsquad" / "architecture"
        lines = [f"# Architecture: {project.name}", ""]
        adrs = sorted(arch.glob("adr-*-stack.md")) if arch.is_dir() else []
        proposal = arch / "stack-proposal.md"
        if adrs:
            text = adrs[-1].read_text(encoding="utf-8", errors="replace")
            lines += ["## The stack decision", knowledge.md_section(text, "Decision"), "",
                      "Decided by you at the approval gate. The full record is " + str(adrs[-1]), ""]
        else:
            lines += ["## The stack decision", "No stack has been approved yet.", ""]
        if proposal.is_file():
            text = proposal.read_text(encoding="utf-8", errors="replace")
            for heading in ("Recommendation", "Toolchain", "Risks and Unknowns", "Reversibility"):
                body = knowledge.md_section(text, heading)
                if body:
                    lines += [f"## {heading} (from the architect's proposal)", body, ""]
        lines += ["## Files", self._file_tree(project_dir), ""]
        answer = self._answer_for_doc(
            project, "Explain how the code in this app is organized and how its pieces fit together. "
                     "Name the important files and what each one does.")
        lines += ["## How the code fits together (written by the AI instructor; check it against the code)",
                  answer or "(The AI instructor could not write this section. Ask it about the code from the app screen.)", ""]
        return "\n".join(lines)

    def _user_guide(self, project, project_dir: Path) -> str:
        lines = [f"# User guide: {project.name}", ""]
        answer = self._answer_for_doc(
            project, "Explain step by step how to use this app, for someone who is not a programmer: how to start it, "
                     "what the page shows, and what each feature does.")
        if answer:
            lines += [answer, ""]
        else:
            spec = project_dir / ".devsquad" / "spec.md"
            text = spec.read_text(encoding="utf-8", errors="replace") if spec.is_file() else ""
            lines += ["The AI instructor could not write this guide, so here is what the spec says the app should do.", ""]
            for heading in ("Goal", "Requirements", "Acceptance Criteria"):
                body = knowledge.md_section(text, heading)
                if body:
                    lines += [f"## {heading}", body, ""]
            lines += ["To start the app, see the runbook in this folder.", ""]
        return "\n".join(lines)

    def _answer_for_doc(self, project, question: str) -> str:
        """An answer with verified sources, formatted for a document. Empty string if there is nothing reliable."""
        answer = self.ask(project, question)
        if not answer.found or answer.offline:
            return ""
        text = answer.text
        if answer.sources:
            text += "\n\nSources: " + ", ".join(answer.sources)
        return text
