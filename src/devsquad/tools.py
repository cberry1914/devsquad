"""Machine-wide tools and settings (not tied to one app)."""
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

from devsquad import __version__, browser, llm
from devsquad.config import ROLES
from devsquad.llm import LLMError

DEFAULT_PREFERENCES = [
    "Apps run on a Linux or Windows desktop, in a web browser.",
    "Prefer simple stacks with no global installs.",
    "No mobile frameworks (React Native, Expo) unless I ask.",
]


# --------------------------------------------------------------- LLM and settings
def test_llm(settings) -> None:
    print("Provider and model per agent:")
    pairs = {}
    for role in ROLES:
        cfg = settings.for_role(role)
        print(f"  {role}: {cfg.provider} / {cfg.model}")
        pairs[(cfg.provider, cfg.model)] = cfg
    for (provider, model), cfg in pairs.items():
        print(f"\nTesting {provider} / {model} ...")
        try:
            print(llm.check(cfg))
            print("Reply:", llm.ask(cfg, "Reply with one short sentence.", "Say hello.", 50))
        except LLMError as exc:
            print(exc)


def show_settings(settings) -> None:
    print("\nCurrent settings (they come from the .env file in the folder where you start DevSquad):")
    for role in ROLES:
        cfg = settings.for_role(role)
        print(f"  {role:<14}{cfg.provider} / {cfg.model}")
    env_file = Path.cwd() / ".env"
    print(f"  {'tool mode':<14}{settings.tool_mode}")
    print(f"  {'Ollama address':<14} {settings.ollama_url}")
    print(f"  {'context size':<14}{settings.ollama_num_ctx}")
    print(f"  {'timeout':<14}{settings.ollama_timeout:.0f}s of silence from the model")
    print(f"  {'developer cap':<14}{settings.developer_max_tokens} tokens per turn")
    print(f"  {'workspace':<14}{settings.workspace}")
    print(f"  {'.env file':<14}{'found' if env_file.is_file() else 'NOT found'} ({env_file})")


def setup_browser(settings) -> None:
    tools = browser.tools_dir(settings.workspace)
    if browser.jsdom_ready(tools):
        print("Browser testing is already set up.")
        return
    (tools / "browser-declined").unlink(missing_ok=True)
    print("Installing jsdom (about 25 MB) into the DevSquad workspace. This can take a minute...")
    print(browser.install_jsdom(tools)[1])


# ------------------------------------------------------------------ machine check
def _version(command: str) -> str | None:
    exe = shutil.which(command)
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, errors="replace", timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return "found (version unknown)"
    lines = (out.stdout or out.stderr).strip().splitlines()
    return lines[0] if lines else "found"


def _ollama_state(settings) -> tuple[bool, str]:
    try:
        data = llm._ollama_request(settings, "/api/tags")
    except LLMError as exc:
        return False, str(exc)
    return True, f"running at {settings.ollama_url}, {len(data.get('models', []))} model(s) installed"


def machine_report(settings) -> list[tuple[str, str, str]]:
    """Rows of (status, name, detail). Status is ok, missing, problem or note."""
    rows = []
    py_ok = sys.version_info >= (3, 10)
    rows.append(("ok" if py_ok else "problem", "Python", sys.version.split()[0] + ("" if py_ok else " (3.10 or newer is required)")))
    git = _version("git")
    rows.append(("ok", "Git", git) if git else ("missing", "Git", "needed to save your work to GitHub (git-scm.com)"))
    for name, command in (("Node.js", "node"), ("npm", "npm")):
        found = _version(command)
        rows.append(("ok", name, found) if found else ("note", name, "only needed for apps that use it (nodejs.org, current LTS)"))
    providers = {settings.for_role(r).provider for r in ROLES}
    if "ollama" in providers:
        running, detail = _ollama_state(settings)
        if running:
            rows.append(("ok", "Ollama", detail))
        elif shutil.which("ollama"):
            rows.append(("problem", "Ollama", detail))
        else:
            rows.append(("missing", "Ollama", "not installed (ollama.com)"))
    if "anthropic" in providers:
        has_key = bool(os.environ.get("ANTHROPIC_API_KEY"))
        rows.append(("ok" if has_key else "problem", "Anthropic API key", "found" if has_key else "ANTHROPIC_API_KEY is not set"))
    tools = browser.tools_dir(settings.workspace)
    if browser.jsdom_ready(tools):
        rows.append(("ok", "Browser testing (jsdom)", "set up"))
    else:
        rows.append(("note", "Browser testing (jsdom)",
                     "not set up. It lets DevSquad click the app's buttons (Tools and settings > Set up browser testing)"))
    docker = _version("docker")
    rows.append(("ok", "Docker", docker) if docker else ("note", "Docker", "not found (only needed later, for packaging)"))
    writable = os.access(settings.workspace, os.W_OK)
    rows.append(("ok" if writable else "problem", "Workspace folder", f"{settings.workspace}" + ("" if writable else " is not writable")))
    return rows


def check_machine(settings) -> None:
    print("\nChecking this machine...")
    rows = machine_report(settings)
    label = {"ok": "OK     ", "missing": "MISSING", "problem": "PROBLEM", "note": "NOTE   "}
    for status, name, detail in rows:
        print(f"  {label[status]} {name}: {detail}")
    if any(r[0] in ("missing", "problem") for r in rows):
        print("Fix the items marked MISSING or PROBLEM.")
    else:
        print("Everything DevSquad needs is ready.")


# -------------------------------------------------------------------- preferences
def prefs_path(settings) -> Path:
    return settings.workspace / "preferences.md"


def read_preferences(settings) -> list[str]:
    path = prefs_path(settings)
    if not path.is_file():
        return []
    items = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith(("- ", "* ")):
            line = line[2:].strip()
        if line:
            items.append(line)
    return items


def write_preferences(settings, items: list[str]) -> None:
    prefs_path(settings).write_text("".join(f"- {item}\n" for item in items), encoding="utf-8")


def preferences_menu(settings) -> None:
    while True:
        items = read_preferences(settings)
        print("\nMy preferences (the architect reads these before proposing a stack)")
        if not items:
            print("  (none yet)")
        for i, item in enumerate(items, 1):
            print(f"  {i}. {item}")
        print("  a) Add one   r) Remove one   d) Add the suggested defaults   b) Back")
        choice = input("> ").strip().lower()
        if choice in ("b", ""):
            return
        if choice == "a":
            text = input("Preference: ").strip()
            if text:
                write_preferences(settings, items + [text])
        elif choice == "r":
            number = input("Number to remove: ").strip()
            if number.isdigit() and 1 <= int(number) <= len(items):
                write_preferences(settings, items[: int(number) - 1] + items[int(number):])
            else:
                print("Not a valid number.")
        elif choice == "d":
            write_preferences(settings, items + [d for d in DEFAULT_PREFERENCES if d not in items])
        else:
            print("Pick a, r, d or b.")


# ----------------------------------------------------------------------- about
def about(settings, registry) -> None:
    print(f"\nDevSquad v{__version__}")
    print(f"  Python      {sys.version.split()[0]} on {platform.system()}")
    print(f"  Workspace   {settings.workspace}")
    print(f"  Registry    {registry.db_path}")
    print(f"  Apps        {len(registry.list())}")
    print(f"  Preferences {prefs_path(settings)}")
