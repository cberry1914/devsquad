"""Architect: proposes a tech stack, runs the approval gate, records an ADR."""
from datetime import date
from pathlib import Path
from typing import Callable

from devsquad import llm
from devsquad.agents.base import Agent
from devsquad.history import log_event
from devsquad.registry import Project, Registry

PROPOSAL_PROMPT = """You are the Architect of a software dev team.
Read the spec and propose a tech stack. No code. Be impartial: do not favor a
stack just because it is popular. Prefer the simplest stack that runs locally on a Linux or
Windows desktop and installs with project-local dependencies only (no global installs). Do not
propose a mobile framework unless the spec asks for mobile. Reply with ONLY this Markdown, and make the
FIRST line exactly 'RECOMMENDED STACK: <one line: language, framework, storage, how it runs>'.

# Stack Proposal: <app name>
## Requirements Considered   (mark assumptions as assumptions)
## Decision Criteria   (list these BEFORE comparing options)
## Options   (2-3 real alternatives including the recommended one; pros and cons against the criteria; why each was not chosen)
## Recommendation   (include what the user gives up by choosing it)
## Toolchain   (test runner, linter, dependency audit, security scanner, start command, required runtime versions)
## Risks and Unknowns   (you have no web access: mark every claim about versions, maintenance or security history as 'unverified')
## Reversibility   (how costly it is to change this later)

Scale depth to the app: for a small app keep each section to a few lines."""

ASSESS_PROMPT = """You are the Architect. The user wants a stack different from your
recommendation. Assess it honestly in under 200 words: fit for the spec, risks,
tooling coverage, and what changes downstream. You have no web access: mark
version or maintenance claims as unverified. Do not refuse; the user decides."""

ANSWER_PROMPT = """You are the Architect. Answer the user's question using only the
spec and stack proposal given. If they do not cover it, say so and say what you would
need to check. Keep it under 150 words. Mark unverifiable claims as unverified."""

GATE_MENU = """
Stack approval gate
  1) Approve the recommendation
  2) Use a different stack (type it; I will assess it first)
  3) Ask the architect a question
  4) Send back with new constraints (revise the proposal)
  5) Decide later (save and return to the menu)
"""


class Architect(Agent):
    role = "architect"
    system_prompt = PROPOSAL_PROMPT
    max_tokens = 3000

    # ---- paths -------------------------------------------------------
    @staticmethod
    def arch_dir(project: Project) -> Path:
        path = Path(project.path) / ".devsquad" / "architecture"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @staticmethod
    def spec_text(project: Project) -> str:
        spec = Path(project.path) / ".devsquad" / "spec.md"
        return spec.read_text(encoding="utf-8") if spec.is_file() else ""

    def _preferences(self) -> str:
        prefs = self.settings.workspace / "preferences.md"
        return prefs.read_text(encoding="utf-8") if prefs.is_file() else ""

    # ---- proposal ----------------------------------------------------
    def propose(self, project: Project, constraints: str = "") -> str:
        prompt = f"SPEC:\n{self.spec_text(project)}"
        prefs = self._preferences()
        if prefs:
            prompt += f"\n\nUSER'S STANDING PREFERENCES (consider and cite):\n{prefs}"
        if constraints:
            prompt += f"\n\nNEW CONSTRAINTS FROM USER (revise accordingly):\n{constraints}"
        text = self.run(prompt).strip()
        (self.arch_dir(project) / "stack-proposal.md").write_text(text + "\n", encoding="utf-8")
        log_event(Path(project.path), self.role, "proposal_written", constraints)
        return text

    @staticmethod
    def recommended(proposal: str) -> str:
        first = proposal.strip().splitlines()[0] if proposal.strip() else ""
        prefix = "RECOMMENDED STACK:"
        return first[len(prefix):].strip() if first.startswith(prefix) else "(see proposal)"

    # ---- gate --------------------------------------------------------
    def run_gate(
        self,
        project: Project,
        registry: Registry,
        ask_user: Callable[[str], str] = input,
        max_revisions: int = 3,
    ) -> Path | None:
        """Returns the ADR path if approved, or None if deferred."""
        adir = self.arch_dir(project)
        proposal_path = adir / "stack-proposal.md"
        if not proposal_path.is_file():
            self.propose(project)
        registry.set_status(project.name, "stack_pending")
        revisions = 0
        while True:
            proposal = proposal_path.read_text(encoding="utf-8")
            print(proposal)
            print(GATE_MENU)
            choice = ask_user("> ").strip()
            if choice == "1":
                return self._approve(project, registry, self.recommended(proposal), "Approved recommendation.")
            if choice == "2":
                custom = ask_user("Stack you want: ").strip()
                if not custom:
                    continue
                assessment = llm.ask(
                    self.settings, ASSESS_PROMPT,
                    f"SPEC:\n{self.spec_text(project)}\n\nPROPOSAL:\n{proposal}\n\nUSER WANTS: {custom}",
                    600,
                )
                print(assessment)
                if ask_user("Use it? (y/n): ").strip().lower().startswith("y"):
                    return self._approve(project, registry, custom, f"User override. Assessment:\n\n{assessment}")
            elif choice == "3":
                question = ask_user("Question: ").strip()
                if not question:
                    continue
                answer = llm.ask(
                    self.settings, ANSWER_PROMPT,
                    f"SPEC:\n{self.spec_text(project)}\n\nPROPOSAL:\n{proposal}\n\nQUESTION: {question}",
                    500,
                )
                print(answer)
                with (adir / "qa-log.md").open("a", encoding="utf-8") as f:
                    f.write(f"**Q:** {question}\n\n**A:** {answer}\n\n")
                log_event(Path(project.path), self.role, "question_answered", question)
            elif choice == "4":
                if revisions >= max_revisions:
                    print("Revision limit reached. Approve, override, or decide later.")
                    continue
                constraints = ask_user("New constraints: ").strip()
                if constraints:
                    revisions += 1
                    self.propose(project, constraints)
            elif choice == "5":
                log_event(Path(project.path), self.role, "gate_deferred")
                return None
            else:
                print("Pick 1-5.")

    # ---- decision record --------------------------------------------
    def _approve(self, project: Project, registry: Registry, stack: str, note: str) -> Path:
        adir = self.arch_dir(project)
        number = len(list(adir.glob("adr-*.md"))) + 1
        qa_path = adir / "qa-log.md"
        qa = qa_path.read_text(encoding="utf-8") if qa_path.is_file() else "None."
        adr = (
            f"# ADR-{number:03d}: Tech stack\n\n"
            f"- Date: {date.today().isoformat()}\n"
            f"- Status: Accepted (decided by the user)\n\n"
            f"## Decision\n{stack}\n\n"
            f"## Notes\n{note}\n\n"
            f"## Basis\nSee stack-proposal.md and ../spec.md in this project.\n\n"
            f"## Questions asked at the gate\n{qa}\n"
        )
        path = adir / f"adr-{number:03d}-stack.md"
        path.write_text(adr, encoding="utf-8")
        registry.set_status(project.name, "stack_approved")
        log_event(Path(project.path), self.role, "stack_approved", stack)
        return path
