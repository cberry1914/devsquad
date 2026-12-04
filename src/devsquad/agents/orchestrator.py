"""Orchestrator: turns a plain-English request into a spec file."""
from pathlib import Path
from typing import Callable

from devsquad.agents.base import Agent
from devsquad.history import log_event
from devsquad.registry import Project

SYSTEM_PROMPT = """You are the Orchestrator of a software dev team.
Turn the user's request into a clear spec for the team. Do NOT choose a tech
stack: the Architect proposes that later and the user approves it.

If the request is too vague to spec well, reply with ONLY:
QUESTIONS:
1. ...
2. ...
(at most 3 short questions, only ones that change what gets built)

Otherwise reply with ONLY the spec in Markdown, using these sections:
# Spec: <app name>
## Goal
## Assumptions   (mark anything the user did not say)
## Requirements
## Acceptance Criteria   (testable, as a checklist)
## Tasks   (ordered; each names an owner role: architect, developer, qa, security, instructor)
## Out of Scope
Keep it concise. Scale detail to the size of the app."""

FORCE_SPEC = "\n\nWrite the spec now. Do not ask more questions; state assumptions instead."


class Orchestrator(Agent):
    role = "orchestrator"
    system_prompt = SYSTEM_PROMPT
    max_tokens = 3000

    def create_spec(
        self,
        project: Project,
        request: str,
        ask_user: Callable[[str], str] = input,
        max_rounds: int = 2,
    ) -> Path:
        """Ask up to `max_rounds` rounds of questions, then write spec.md."""
        project_dir = Path(project.path)
        log_event(project_dir, self.role, "started", request)
        transcript = f"User request: {request}"
        for round_no in range(max_rounds + 1):
            last = round_no == max_rounds
            reply = self.run(transcript + (FORCE_SPEC if last else "")).strip()
            if reply.startswith("QUESTIONS:") and not last:
                print(reply)
                answers = ask_user("Your answers: ").strip()
                transcript += f"\n\n{reply}\n\nUser answers: {answers}"
                log_event(project_dir, self.role, "clarified", answers)
                continue
            spec = reply.removeprefix("SPEC:").strip()
            spec_path = project_dir / ".devsquad" / "spec.md"
            spec_path.parent.mkdir(parents=True, exist_ok=True)
            spec_path.write_text(spec + "\n", encoding="utf-8")
            log_event(project_dir, self.role, "spec_written", str(spec_path))
            return spec_path
        raise RuntimeError("unreachable")
