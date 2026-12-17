"""Actions on one app. The menus in cli.py call these."""
import re
import sqlite3
from pathlib import Path

from devsquad import browser, issues, runner, stages
from devsquad.agents.architect import Architect
from devsquad.agents.developer import Developer
from devsquad.agents.instructor import Instructor
from devsquad.agents.orchestrator import Orchestrator
from devsquad.agents.qa import QA
from devsquad.agents.security import Security
from devsquad.llm import LLMError
from devsquad.registry import Project, Registry

STATUS_LABELS = {
    "created": "needs a spec",
    "spec_ready": "spec ready",
    "stack_pending": "stack awaiting your approval",
    "stack_approved": "ready to build",
    "build_incomplete": "build incomplete",
    "built": "built",
    "qa_failed": "QA failed",
    "qa_passed": "QA passed",
}
BUILT = ("built", "qa_passed", "qa_failed")


def status_label(status: str) -> str:
    return STATUS_LABELS.get(status, status)


def meta_dir(project: Project) -> Path:
    return Path(project.path) / ".devsquad"


def ensure_browser(settings) -> bool:
    """Offers to set up browser testing (once). Returns True if it is ready."""
    return browser.offer_setup(browser.tools_dir(settings.workspace))


# ------------------------------------------------------------ progress and next step
def progress_line(project: Project) -> str:
    meta = meta_dir(project)
    arch = meta / "architecture"
    spec = (meta / "spec.md").is_file()
    stack = arch.is_dir() and any(arch.glob("adr-*-stack.md"))
    built = project.status in BUILT
    qa = {"qa_passed": "[x]", "qa_failed": "[!]"}.get(project.status, "[ ]")
    done = stages.load(project.path)
    security = {"passed": "[x]", "failed": "[!]"}.get(done.get("security"), "[ ]")
    mark = lambda ok: "[x]" if ok else "[ ]"  # noqa: E731
    return (f"Progress:  spec {mark(spec)}   stack {mark(stack)}   build {mark(built)}   "
            f"QA {qa}   security {security}   docs {mark(done.get('docs') == 'done')}")


def next_step(project: Project) -> tuple[str, str]:
    """The recommended next step as (label, key)."""
    if project.status in BUILT:
        open_count = len(issues.open_issues(project.path))
        if open_count:
            return f"Send your reported problems to the developer ({open_count} open)", "fix_issues"
    if project.status == "qa_passed":
        security = stages.load(project.path).get("security")
        if security == "failed":
            return "Fix the security findings (developer)", "fix_security"
        if security != "passed":
            return "Run the security review", "security"
        if stages.load(project.path).get("docs") != "done":
            return "Write the documentation (instructor)", "docs_write"
        return "All steps are done. Ask the instructor about this app", "ask"
    steps = {
        "created": ("Write the spec (orchestrator)", "spec"),
        "spec_ready": ("Choose the tech stack (architect)", "stack"),
        "stack_pending": ("Review the stack proposal (architect)", "stack"),
        "stack_approved": ("Build the app (developer)", "build"),
        "build_incomplete": ("Build the app again (developer)", "build"),
        "built": ("Run the QA test", "qa"),
        "qa_failed": ("Fix the QA findings (developer)", "fix"),
    }
    return steps.get(project.status, ("Show this app's documents", "docs"))


def do_step(key: str, registry: Registry, settings, project: Project) -> None:
    if key == "spec":
        make_spec(registry, settings, project)
    elif key == "stack":
        choose_stack(registry, settings, project)
    elif key == "build":
        build_app(registry, settings, project)
    elif key == "qa":
        qa_test(registry, settings, project)
    elif key == "qa_again":
        qa_test(registry, settings, project, regression=True)
    elif key == "fix":
        fix_findings(registry, settings, project)
    elif key == "security":
        security_review(registry, settings, project)
    elif key == "fix_security":
        fix_security(registry, settings, project)
    elif key == "fix_issues":
        fix_issues(registry, settings, project)
    elif key == "docs_write":
        write_docs(registry, settings, project)
    elif key == "ask":
        ask_instructor(registry, settings, project)
    else:
        view_documents(project)


# ------------------------------------------------------------------ creating
def create_app(registry: Registry, settings) -> str | None:
    name = input("App name: ").strip()
    if not name:
        print("A name is required.")
        return None
    request = input("What should it do? ").strip()
    if not request:
        print("A description is required.")
        return None
    try:
        project = registry.create(name, request)
    except sqlite3.IntegrityError:
        print("An app with that name already exists. Choose 'Open an app' to continue with it.")
        return None
    print(f"Created '{project.name}' at {project.path}")
    make_spec(registry, settings, project)
    return project.name


def make_spec(registry: Registry, settings, project: Project) -> None:
    print("The orchestrator is writing the spec...")
    try:
        spec_path = Orchestrator(settings).create_spec(project, project.description)
    except LLMError as exc:
        print(exc)
        print("You can try again from this app's menu.")
        return
    registry.set_status(project.name, "spec_ready")
    print(f"Spec saved: {spec_path}")
    print(spec_path.read_text(encoding="utf-8"))


def choose_stack(registry: Registry, settings, project: Project) -> None:
    if not (meta_dir(project) / "spec.md").is_file():
        print("This app has no spec yet.")
        return
    if project.status not in ("spec_ready", "stack_pending"):
        print(f"The stack step is already done (status: {status_label(project.status)}).")
        return
    try:
        adr = Architect(settings).run_gate(project, registry)
    except LLMError as exc:
        print(exc)
        return
    print(f"Decision recorded: {adr}" if adr else "Saved. Come back to this step when you are ready to decide.")


# -------------------------------------------------------------------- building
def build_app(registry: Registry, settings, project: Project) -> None:
    allowed = ("stack_approved", "build_incomplete") + BUILT
    if project.status not in allowed:
        print(f"Not ready to build (status: {status_label(project.status)}). Approve a stack first.")
        return
    if project.status in BUILT:
        if not input("This app is already built. Rebuild and overwrite its files? (y/n): ").lower().startswith("y"):
            return
    ensure_browser(settings)
    print("The developer is building. You will be asked before any command runs.")
    try:
        summary, completed = Developer(settings).build(project, registry)
    except LLMError as exc:
        print(exc)
        return
    print(f"\n{'Build finished' if completed else 'Build incomplete'}:\n{summary}")
    print(f"Details: {meta_dir(project) / 'history.jsonl'}")
    if completed and not runner.current_run_command(project.path):
        print("Warning: the developer did not save a run command, so the app cannot be run yet.")


def qa_test(registry: Registry, settings, project: Project, regression: bool | None = None) -> None:
    if project.status not in BUILT:
        print(f"Build the app first (status: {status_label(project.status)}).")
        return
    saved = (Path(project.path) / "qa" / "test_acceptance.py").is_file()
    if regression is None and saved:
        answer = input("Saved QA tests found. Re-run them as regression tests (r) or write new ones (n)? [r/n]: ")
        regression = answer.strip().lower().startswith("r")
    regenerate = not (regression and saved)
    ensure_browser(settings)
    try:
        result = QA(settings).test_app(project, registry, regenerate=regenerate)
    except LLMError as exc:
        print(exc)
        return
    print(f"\nQA verdict: {result.verdict}")
    for finding in result.findings:
        print(f"  - {finding}")
    print(f"Full report: {result.report_path}")


def fix_findings(registry: Registry, settings, project: Project) -> None:
    path = meta_dir(project) / "reports" / "qa-findings.md"
    findings = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
    if not findings:
        print("There are no QA findings to fix. Run the QA test first.")
        return
    print("The developer will fix these findings:\n" + findings)
    print("You will be asked before any command runs.")
    ensure_browser(settings)
    try:
        summary, completed = Developer(settings).build(project, registry, findings=findings)
    except LLMError as exc:
        print(exc)
        return
    print(f"\n{'Fix finished' if completed else 'Fix incomplete'}:\n{summary}")
    print("Run the QA test again to check the result.")


def security_review(registry: Registry, settings, project: Project) -> None:
    if project.status not in BUILT:
        print(f"Build the app first (status: {status_label(project.status)}).")
        return
    answer = input("Also check dependencies against the online vulnerability database "
                   "(npm audit / pip-audit)? It needs internet. [y/N]: ")
    try:
        result = Security(settings).review_app(project, registry, run_audit=answer.strip().lower().startswith("y"))
    except LLMError as exc:
        print(exc)
        return
    print(f"\nSecurity verdict: {result.verdict}")
    for f in result.findings:
        if f.severity in ("critical", "high", "medium"):
            tag = " (AI second opinion)" if f.source == "model" else ""
            print(f"  - [{f.severity.upper()}] {f.location or '(whole app)'}: {f.title}{tag}")
    print(f"Full report: {result.report_path}")


def fix_security(registry: Registry, settings, project: Project) -> None:
    path = meta_dir(project) / "reports" / "security-findings.md"
    findings = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
    if not findings:
        print("There are no security findings to fix. Run the security review first.")
        return
    print("The developer will fix these findings:\n" + findings)
    print("You will be asked before any command runs.")
    ensure_browser(settings)
    try:
        summary, completed = Developer(settings).build(project, registry, findings=findings)
    except LLMError as exc:
        print(exc)
        return
    print(f"\n{'Fix finished' if completed else 'Fix incomplete'}:\n{summary}")
    print("Run the QA test again, then the security review, to check the result.")


# --------------------------------------------------------------------- instructor
def ask_instructor(registry: Registry, settings, project: Project) -> None:
    instructor = Instructor(settings)
    print("Ask me anything about this app: how it works, how to run it, why a choice was made, what a report means.")
    print("Press Enter on an empty line to finish.")
    history: list[tuple[str, str]] = []
    while True:
        question = input("\nYour question: ").strip()
        if not question:
            return
        answer = instructor.ask(registry.get(project.name) or project, question, history)
        print("\n" + answer.text)
        if answer.sources:
            print("\nSources: " + ", ".join(answer.sources))
        for note in answer.notes:
            print(f"({note})")
        history.append((question, answer.text))


def write_docs(registry: Registry, settings, project: Project) -> None:
    print("The instructor is writing the documentation. This reads your files and asks the model two questions...")
    paths = Instructor(settings).write_docs(registry.get(project.name) or project, registry)
    print("Documentation written:")
    for path in paths:
        print(f"  {path}")
    print("Choose 'View spec and reports' to read it.")


# ----------------------------------------------------------- problems you report
def report_problem(registry: Registry, settings, project: Project) -> None:
    print("Describe the problem. Say what you did, what happened, and what you expected.")
    print("Write as many lines as you need, then press Enter on an empty line to finish.")
    print("(Press Enter right away to cancel.)")
    lines: list[str] = []
    while True:
        line = input("> " if not lines else "  ").rstrip()
        if not line:
            break
        lines.append(line)
    if not lines:
        print("Nothing saved.")
        return
    item = issues.add(project.path, "\n".join(lines))
    print(f"Saved as problem #{item['id']}. It stays on the list until it is fixed.")
    if input("Send your open problems to the developer now? (y/n): ").strip().lower().startswith("y"):
        fix_issues(registry, settings, registry.get(project.name) or project)


def fix_issues(registry: Registry, settings, project: Project) -> None:
    items = issues.open_issues(project.path)
    if not items:
        print("There are no open problems.")
        return
    if project.status not in BUILT:
        print(f"Build the app first (status: {status_label(project.status)}).")
        return
    print("The developer will fix these problems you reported:")
    for item in items:
        print(f"  #{item['id']}: {issues.first_line(item)}")
    print("You will be asked before any command runs.")
    ensure_browser(settings)
    findings = issues.for_developer(items)
    seen = browser.evidence(project, browser.tools_dir(settings.workspace))
    if seen:
        findings += "\n\n" + seen
    try:
        summary, completed = Developer(settings).build(project, registry, findings=findings)
    except LLMError as exc:
        print(exc)
        return
    if completed:
        issues.mark_fixed(project.path, [i["id"] for i in items])
        print(f"\nFix finished:\n{summary}")
        print("These problems are now marked as fixed. Try the app again. If something is still wrong, "
              "reopen it from 'View all problems'. Then run the QA test.")
    else:
        print(f"\nFix incomplete:\n{summary}")
        print("Your problems are still open.")


def view_problems(project: Project) -> None:
    while True:
        items = issues.load(project.path)
        if not items:
            print("No problems reported yet.")
            return
        print("\nProblems:")
        for item in items:
            print(f"  #{item['id']} [{item['status']}] {issues.first_line(item)}")
        print("Type a number to read one, r<number> to reopen it, d<number> to delete it, or press Enter to go back.")
        choice = input("> ").strip().lower().lstrip("#")
        if not choice:
            return
        match = re.fullmatch(r"([rd]?)\s*#?(\d+)", choice)
        if not match:
            print("Type a number, r3 to reopen problem #3, or d3 to delete it.")
            continue
        action, number = match.group(1), int(match.group(2))
        found = next((i for i in items if i["id"] == number), None)
        if found is None:
            print(f"There is no problem #{number}.")
        elif action == "r":
            issues.reopen(project.path, number)
            print(f"Problem #{number} is open again.")
        elif action == "d":
            issues.remove(project.path, number)
            print(f"Problem #{number} was deleted.")
        else:
            print(f"\n#{found['id']} [{found['status']}]\n{found['text']}")


# ------------------------------------------------------------------- running
def run_app(registry: Registry, settings, project: Project) -> None:
    try:
        runner.run_interactive(project)
    except runner.RunError as exc:
        print(exc)


def set_run_command(registry: Registry, settings, project: Project) -> None:
    print(f"Current run command: {runner.current_run_command(project.path) or '(none)'}")
    print("It runs inside the app's folder. DevSquad sets the PORT environment variable")
    print("and replaces {port} in the command. Press Enter to keep the current one.")
    command = input("New run command: ").strip()
    if not command:
        return
    raw_port = input("Fixed port, only if the app ALWAYS uses one (Enter if it reads PORT): ").strip()
    port = None
    if raw_port:
        if not raw_port.isdigit() or not 1 <= int(raw_port) <= 65535:
            print("Not a valid port. Nothing saved.")
            return
        port = int(raw_port)
    runner.save_run_command(Path(project.path), command, port)
    print("Saved.")


# ----------------------------------------------------------- documents and history
def view_documents(project: Project) -> None:
    meta = meta_dir(project)
    arch = meta / "architecture"
    candidates = [("Spec", meta / "spec.md"), ("Stack proposal", arch / "stack-proposal.md")]
    if arch.is_dir():
        candidates += [(f"Decision record ({p.name})", p) for p in sorted(arch.glob("adr-*.md"))]
    docs = meta / "docs"
    candidates += [(f"Documentation: {p.stem}", p) for p in sorted(docs.glob("*.md"))] if docs.is_dir() else []
    candidates += [("QA report", meta / "reports" / "qa-report.md"),
                   ("Security report", meta / "reports" / "security-report.md"),
                   ("QA findings", meta / "reports" / "qa-findings.md"),
                   ("Build notes", meta / "build-notes.md")]
    docs = [(name, path) for name, path in candidates if path.is_file()]
    if not docs:
        print("No documents yet.")
        return
    while True:
        print("\nDocuments:")
        for i, (name, _) in enumerate(docs, 1):
            print(f"  {i}) {name}")
        print("  0) Back")
        choice = input("> ").strip()
        if choice in ("", "0"):
            return
        if choice.isdigit() and 1 <= int(choice) <= len(docs):
            name, path = docs[int(choice) - 1]
            print(f"\n--- {name} ({path}) ---")
            print(path.read_text(encoding="utf-8"))
        else:
            print(f"Pick 0-{len(docs)}.")


def view_history(project: Project, limit: int = 20) -> None:
    import json

    path = meta_dir(project) / "history.jsonl"
    if not path.is_file():
        print("No history yet.")
        return
    lines = path.read_text(encoding="utf-8").splitlines()[-limit:]
    print(f"Last {len(lines)} events ({path}):")
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        print(f"  {e.get('time', '')[:19]}  {e.get('agent', ''):<12} {e.get('event', ''):<16} {str(e.get('detail', ''))[:60]}")


def delete_app(registry: Registry, project: Project) -> bool:
    print(f"This permanently deletes '{project.name}' and all of its files at {project.path}.")
    typed = input(f"Type the app name ({project.name}) to confirm, or press Enter to cancel: ").strip()
    if typed != project.name:
        print("Cancelled. Nothing was deleted.")
        return False
    try:
        registry.delete(project.name)
    except (ValueError, OSError) as exc:
        print(f"Could not delete it: {exc}")
        return False
    print("Deleted.")
    return True
