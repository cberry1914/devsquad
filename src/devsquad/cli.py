"""Plain, low-CPU menus. Blocking input(), no animation, no polling."""
from devsquad import __version__, actions, issues, stages, tools
from devsquad.config import load_settings
from devsquad.registry import Registry


def choose(prompt: str = "> ") -> str:
    return input(prompt).strip()


def more_actions(registry: Registry, settings, project) -> bool:
    """Rarely used actions. Returns True if the app was deleted."""
    while True:
        print(f"\nMore actions for {project.name}")
        print("  1) Run the QA test")
        print("  2) Fix QA findings (developer)")
        print("  3) Run the security review")
        print("  4) Fix security findings (developer)")
        print("  5) Set the run command (manual fix)")
        print("  6) Rebuild the app (developer)")
        print("  7) View history log")
        print("  8) Delete this app")
        print("  9) Back")
        choice = choose()
        project = registry.get(project.name) or project
        if choice == "1":
            actions.qa_test(registry, settings, project)
        elif choice == "2":
            actions.fix_findings(registry, settings, project)
        elif choice == "3":
            actions.security_review(registry, settings, project)
        elif choice == "4":
            actions.fix_security(registry, settings, project)
        elif choice == "5":
            actions.set_run_command(registry, settings, project)
        elif choice == "6":
            actions.build_app(registry, settings, project)
        elif choice == "7":
            actions.view_history(project)
        elif choice == "8":
            if actions.delete_app(registry, project):
                return True
        elif choice == "9":
            return False
        else:
            print("Pick 1-9.")


def problems_menu(registry: Registry, settings, name: str) -> None:
    while True:
        project = registry.get(name)
        if project is None:
            return
        open_count = len(issues.open_issues(project.path))
        print(f"\nProblems for {project.name}   ({open_count} open)")
        print("  1) Report a new problem")
        print("  2) Send the open problems to the developer" + (f"   ({open_count})" if open_count else ""))
        print("  3) View all problems")
        print("  4) Back")
        choice = choose()
        if choice == "1":
            actions.report_problem(registry, settings, project)
        elif choice == "2":
            actions.fix_issues(registry, settings, project)
        elif choice == "3":
            actions.view_problems(project)
        elif choice == "4":
            return
        else:
            print("Pick 1-4.")


def instructor_menu(registry: Registry, settings, name: str) -> None:
    while True:
        project = registry.get(name)
        if project is None:
            return
        written = stages.load(project.path).get("docs") == "done"
        print(f"\nInstructor for {project.name}   (documentation: {'written' if written else 'not written yet'})")
        print("  1) Ask a question")
        print("  2) Write or refresh the documentation")
        print("  3) Back")
        choice = choose()
        if choice == "1":
            actions.ask_instructor(registry, settings, project)
        elif choice == "2":
            actions.write_docs(registry, settings, project)
        elif choice == "3":
            return
        else:
            print("Pick 1-3.")


def app_screen(registry: Registry, settings, name: str) -> None:
    while True:
        project = registry.get(name)
        if project is None:
            return
        label, key = actions.next_step(project)
        open_count = len(issues.open_issues(project.path))
        print(f"\n{project.name}   status: {actions.status_label(project.status)}")
        print(actions.progress_line(project))
        if open_count:
            print(f"Open problems you reported: {open_count}")
        print(f"  1) Continue: {label}   (recommended)")
        print("  2) Run the app")
        print("  3) Ask the instructor")
        print("  4) Report or fix problems")
        print("  5) View spec and reports")
        print("  6) More actions...")
        print("  7) Back")
        choice = choose()
        if choice == "1":
            actions.do_step(key, registry, settings, project)
        elif choice == "2":
            actions.run_app(registry, settings, project)
        elif choice == "3":
            instructor_menu(registry, settings, project.name)
        elif choice == "4":
            problems_menu(registry, settings, project.name)
        elif choice == "5":
            actions.view_documents(project)
        elif choice == "6":
            if more_actions(registry, settings, project):
                return
        elif choice == "7":
            return
        else:
            print("Pick 1-7.")


def open_app(registry: Registry, settings) -> None:
    projects = list(reversed(registry.list()))  # newest first
    if not projects:
        print("No apps yet. Choose 'New app' from the main menu.")
        return
    print("\nYour apps:")
    for i, p in enumerate(projects, 1):
        print(f"  {i}) {p.name}   {actions.status_label(p.status)}")
    print("  0) Back")
    choice = choose()
    if choice in ("", "0"):
        return
    if choice.isdigit() and 1 <= int(choice) <= len(projects):
        project = projects[int(choice) - 1]
    else:
        project = registry.get(choice)
    if project is None:
        print("No such app.")
        return
    app_screen(registry, settings, project.name)


def tools_menu(registry: Registry, settings) -> None:
    while True:
        print("\nTools and settings")
        print("  1) Test LLM connection")
        print("  2) Show current settings")
        print("  3) Check this machine")
        print("  4) Set up browser testing")
        print("  5) Edit my preferences")
        print("  6) About")
        print("  7) Back")
        choice = choose()
        if choice == "1":
            tools.test_llm(settings)
        elif choice == "2":
            tools.show_settings(settings)
        elif choice == "3":
            tools.check_machine(settings)
        elif choice == "4":
            tools.setup_browser(settings)
        elif choice == "5":
            tools.preferences_menu(settings)
        elif choice == "6":
            tools.about(settings, registry)
        elif choice == "7":
            return
        else:
            print("Pick 1-7.")


def main() -> None:
    try:
        settings = load_settings()
    except ValueError as exc:
        print(f"There is a problem with your settings: {exc}")
        return
    registry = Registry(settings.workspace)
    try:
        while True:
            count = len(registry.list())
            print(f"\nDevSquad v{__version__}")
            print("  1) New app")
            print("  2) Open an app" + (f"   ({count})" if count else ""))
            print("  3) Tools and settings")
            print("  4) Quit")
            choice = choose()
            if choice == "1":
                name = actions.create_app(registry, settings)
                if name:
                    app_screen(registry, settings, name)
            elif choice == "2":
                open_app(registry, settings)
            elif choice == "3":
                tools_menu(registry, settings)
            elif choice == "4":
                break
            else:
                print("Pick 1-4.")
    except (KeyboardInterrupt, EOFError):
        print()
    print("Bye.")
