"""Plain, low-CPU CLI. Blocking input(), no animation, no polling."""
from devsquad import __version__
from devsquad.agents.base import PingAgent
from devsquad.config import load_settings
from devsquad.llm import LLMError
from devsquad.registry import Registry

MENU = """
DevSquad v{version}
  1) New project
  2) List projects
  3) Test LLM connection
  4) Quit
"""


def new_project(registry: Registry) -> None:
    name = input("App name: ").strip()
    if not name:
        print("Name is required.")
        return
    description = input("What should it do? ").strip()
    try:
        project = registry.create(name, description)
    except Exception as exc:  # e.g. duplicate name
        print(f"Could not create project: {exc}")
        return
    print(f"Created '{project.name}' at {project.path}")
    print("(The agent pipeline arrives in the next step.)")


def list_projects(registry: Registry) -> None:
    projects = registry.list()
    if not projects:
        print("No projects yet.")
    for p in projects:
        print(f"- {p.name} [{p.status}] {p.path}")


def test_llm(settings) -> None:
    try:
        print(PingAgent(settings).run("Say hello."))
    except LLMError as exc:
        print(exc)


def main() -> None:
    settings = load_settings()
    registry = Registry(settings.workspace)
    actions = {
        "1": lambda: new_project(registry),
        "2": lambda: list_projects(registry),
        "3": lambda: test_llm(settings),
    }
    try:
        while True:
            print(MENU.format(version=__version__))
            choice = input("> ").strip()
            if choice == "4":
                break
            action = actions.get(choice)
            if action:
                action()
            else:
                print("Pick 1-4.")
    except (KeyboardInterrupt, EOFError):
        print()
    print("Bye.")
