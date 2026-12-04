"""Plain, low-CPU CLI. Blocking input(), no animation, no polling."""
from pathlib import Path

from devsquad import __version__
from devsquad.agents.base import PingAgent
from devsquad.agents.orchestrator import Orchestrator
from devsquad.config import load_settings
from devsquad.llm import LLMError
from devsquad.registry import Registry

MENU = """
DevSquad v{version}
  1) New project
  2) List projects
  3) View a project's spec
  4) Test LLM connection
  5) Quit
"""


def new_project(registry: Registry, settings) -> None:
    name = input("App name: ").strip()
    if not name:
        print("Name is required.")
        return
    request = input("What should it do? ").strip()
    if not request:
        print("A description is required.")
        return
    try:
        project = registry.create(name, request)
    except Exception as exc:  # e.g. duplicate name
        print(f"Could not create project: {exc}")
        return
    print(f"Created '{project.name}' at {project.path}")
    print("Orchestrator is writing the spec...")
    try:
        spec_path = Orchestrator(settings).create_spec(project, request)
    except LLMError as exc:
        print(exc)
        return
    registry.set_status(project.name, "spec_ready")
    print(f"Spec saved: {spec_path}")
    print(spec_path.read_text(encoding="utf-8"))


def list_projects(registry: Registry) -> None:
    projects = registry.list()
    if not projects:
        print("No projects yet.")
    for p in projects:
        print(f"- {p.name} [{p.status}] {p.path}")


def view_spec(registry: Registry) -> None:
    name = input("Project name: ").strip()
    project = registry.get(name)
    if not project:
        print("No such project. Use option 2 to see names.")
        return
    spec = Path(project.path) / ".devsquad" / "spec.md"
    print(spec.read_text(encoding="utf-8") if spec.is_file() else "No spec yet.")


def test_llm(settings) -> None:
    try:
        print(PingAgent(settings).run("Say hello."))
    except LLMError as exc:
        print(exc)


def main() -> None:
    settings = load_settings()
    registry = Registry(settings.workspace)
    actions = {
        "1": lambda: new_project(registry, settings),
        "2": lambda: list_projects(registry),
        "3": lambda: view_spec(registry),
        "4": lambda: test_llm(settings),
    }
    try:
        while True:
            print(MENU.format(version=__version__))
            choice = input("> ").strip()
            if choice == "5":
                break
            action = actions.get(choice)
            if action:
                action()
            else:
                print("Pick 1-5.")
    except (KeyboardInterrupt, EOFError):
        print()
    print("Bye.")
