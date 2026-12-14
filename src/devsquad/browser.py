"""Browser behavior checks using jsdom, a browser simulator that runs inside Node.js.

It loads the running app, reports JavaScript errors, clicks the buttons to see whether anything
changes, and runs scenarios such as "click 7, +, 3, = and expect 10". jsdom is installed once into
<workspace>/.tools and only with the user's permission.
"""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from devsquad import procutil, runner

SCRIPT = Path(__file__).parent / "assets" / "browser_probe.js"
JSDOM_VERSION = "26.1.0"
ALIAS_GROUPS = [
    ["*", "×", "x", "✕", "multiply", "times"],
    ["/", "÷", "divide", "divided by"],
    ["-", "−", "–", "minus", "subtract"],
    ["+", "plus", "add"],
    ["=", "equals", "equal"],
    ["c", "clear", "ac", "cls", "reset"],
]
MAX_SCENARIOS = 8
SCENARIO_RE = re.compile(r"SCENARIO:\s*(.+?)\s*\n(.*?)(?=\n\s*SCENARIO:|\Z)", re.IGNORECASE | re.DOTALL)


# ------------------------------------------------------------------ setup
def tools_dir(workspace) -> Path:
    return Path(workspace) / ".tools"


def jsdom_ready(tools: Path) -> bool:
    return bool(shutil.which("node")) and (Path(tools) / "node_modules" / "jsdom" / "package.json").is_file()


def _run(command: str, cwd: Path, timeout: int) -> tuple[int | None, str]:
    proc = procutil.popen(command, cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        procutil.kill_tree(proc)
        return None, f"timed out after {timeout}s"
    return proc.returncode, out or ""


def install_jsdom(tools: Path, timeout: int = 300) -> tuple[bool, str]:
    tools = Path(tools)
    if not shutil.which("node") or not shutil.which("npm"):
        return False, "Node.js and npm are needed for browser testing. Install the current LTS from nodejs.org."
    tools.mkdir(parents=True, exist_ok=True)
    package = tools / "package.json"
    if not package.is_file():
        package.write_text(json.dumps({"name": "devsquad-tools", "private": True}), encoding="utf-8")
    code, output = _run(f"npm install jsdom@{JSDOM_VERSION} --no-audit --no-fund --loglevel=error", tools, timeout)
    if code == 0 and jsdom_ready(tools):
        (tools / "browser-declined").unlink(missing_ok=True)
        return True, "Browser testing is ready (jsdom installed)."
    return False, f"jsdom could not be installed: {output.strip()[-300:] or 'unknown error'}"


def offer_setup(tools: Path, ask=input) -> bool:
    """Asks once whether to install jsdom. Remembers a 'no' so it does not nag. Returns True if ready."""
    tools = Path(tools)
    if jsdom_ready(tools):
        return True
    if (tools / "browser-declined").exists() or not shutil.which("node") or not shutil.which("npm"):
        return False
    answer = ask("Browser testing lets DevSquad click the app's buttons and catch script errors.\n"
                 "It needs jsdom (about 25 MB, installed once into the DevSquad workspace). Install it now? (y/n): ")
    if answer.strip().lower().startswith("y"):
        ok, message = install_jsdom(tools)
        print(message)
        return ok
    tools.mkdir(parents=True, exist_ok=True)
    (tools / "browser-declined").write_text("declined", encoding="utf-8")
    print("Skipped. You can set it up later under Tools and settings.")
    return False


# ------------------------------------------------------------------ probing
def probe(url: str, tools: Path, scenarios: list | None = None, explore: bool = True, timeout: int | None = None) -> dict:
    """Runs the browser probe. Returns its JSON result, or {"fatal": "..."} if it could not run."""
    node = shutil.which("node")
    if not node:
        return {"fatal": "Node.js was not found."}
    scenarios = scenarios or []
    payload = {"url": url, "aliases": ALIAS_GROUPS, "explore": explore, "scenarios": scenarios}
    timeout = timeout or 60 + 15 * len(scenarios)
    env = {**os.environ, "NODE_PATH": str(Path(tools) / "node_modules")}
    try:
        proc = subprocess.run([node, str(SCRIPT)], input=json.dumps(payload), capture_output=True, text=True,
                              errors="replace", timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return {"fatal": f"the browser test did not finish within {timeout}s"}
    except OSError as exc:
        return {"fatal": str(exc)}
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("PROBE_JSON:"):
            try:
                return json.loads(line[len("PROBE_JSON:"):])
            except ValueError:
                break
    return {"fatal": "the browser test crashed: " + (proc.stderr or proc.stdout)[-300:].strip()}


def is_dead(result: dict) -> bool:
    """The page has several buttons and clicking all of them changed nothing."""
    return result.get("clickables", 0) >= 3 and result.get("changed", 0) == 0


CODE_EXTENSIONS = {".js", ".mjs", ".cjs", ".html", ".htm"}
SKIP_DIRS = {"node_modules", ".git", "dist", "build", "vendor", "__pycache__"}
GUESSES = [
    (r"reading '(\w+)'", lambda n: rf"\.\s*{n}\b"),
    (r"setting '(\w+)'", lambda n: rf"\.\s*{n}\s*="),
    (r"(\w+) is not a function", lambda n: rf"\b{n}\s*\("),
    (r"(\w+) is not defined", lambda n: rf"\b{n}\b"),
]


def _source_files(app_dir: Path):
    for current, dirs, files in os.walk(app_dir):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(files):
            path = Path(current) / name
            if path.suffix.lower() in CODE_EXTENSIONS and not name.endswith(".min.js"):
                yield path


def source_context(message: str, app_dir, limit: int = 4) -> list[str]:
    """Lines of the app's own code that an error message points at ("file:line: code").

    Uses the location in the message when there is one, otherwise looks for the property or name the
    error talks about. This gives a small model (and you) something concrete to fix.
    """
    app_dir = Path(app_dir).resolve()
    located = re.search(r"\(([^():\s]*):(\d+)\)\s*$", message)
    if located:
        rel, number = located.group(1), int(located.group(2))
        path = (app_dir / (rel or "index.html")).resolve()
        if app_dir in path.parents and path.is_file():
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            if 1 <= number <= len(lines):
                return [f"{rel or 'index.html'}:{number}: {lines[number - 1].strip()[:120]}"]
    pattern = None
    for regex, build in GUESSES:
        found = re.search(regex, message)
        if found:
            pattern = re.compile(build(re.escape(found.group(1))))
            break
    if pattern is None:
        return []
    out: list[str] = []
    for path in _source_files(app_dir):
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for number, line in enumerate(lines, 1):
            if pattern.search(line) and not line.strip().startswith(("//", "*", "/*")):
                out.append(f"{path.relative_to(app_dir).as_posix()}:{number}: {line.strip()[:120]}")
                if len(out) >= limit:
                    return out
    return out


def annotate(errors: list[str], app_dir=None) -> list[str]:
    """Each error message followed by the code lines it points at."""
    if not app_dir:
        return list(errors)
    return [e + "".join(f"\n    code: {c}" for c in source_context(e, app_dir)) for e in errors]


def describe(result: dict, app_dir=None) -> list[str]:
    """Plain-English problems found by a probe (empty if none)."""
    lines = [f"JavaScript error when the page loads: {e}" for e in annotate(result.get("loadErrors", [])[:5], app_dir)]
    lines += [f"JavaScript error when {e}" for e in annotate(result.get("clickErrors", [])[:3], app_dir)]
    if is_dead(result):
        lines.append(f"The page has {result['clickables']} buttons, but clicking them changes nothing on the page. "
                     "Check that the script file is loaded (the <script src> path must match a real file) "
                     "and that every button has a click handler.")
    return lines


def evidence(project, tools: Path, startup_timeout: int = 45) -> str:
    """Starts the app and returns what the browser check sees, for the developer. Empty if jsdom is not set up."""
    if not jsdom_ready(tools):
        return ""
    try:
        app = runner.start_app(project)
    except runner.RunError:
        return ""
    try:
        if not runner.wait_ready(app, timeout=startup_timeout):
            return ""
        result = probe(app.url, tools)
    finally:
        app.stop()
    if "fatal" in result:
        return ""
    problems = describe(result, Path(project.path) / "app")
    if problems:
        return "Automatic browser check of the running app found:\n" + "\n".join(f"- {p}" for p in problems)
    return ("Automatic browser check of the running app: no script errors, and clicking the buttons does change the "
            f"page ({result['changed']} of {result['clickables']} clicks). The problem is probably in the app's logic.")


# --------------------------------------------------------------- scenarios
def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text)).strip().lower()


def canon(label: str) -> str:
    n = _norm(label)
    for group in ALIAS_GROUPS:
        if n in [_norm(g) for g in group]:
            return _norm(group[0])
    return n


def parse_scenarios(text: str, buttons: list, fields: list) -> tuple[list, int]:
    """Reads SCENARIO/CLICK/TYPE/EXPECT blocks. Scenarios that name buttons or fields the page does not
    have are discarded. Returns (scenarios, number discarded)."""
    known = {canon(b) for b in buttons}
    scenarios, discarded = [], 0
    for match in SCENARIO_RE.finditer(text):
        name, block = match.group(1).strip(), match.group(2)
        click = re.search(r"^\s*CLICK:\s*(.+)$", block, re.IGNORECASE | re.MULTILINE)
        expect = re.search(r"^\s*EXPECT:\s*(.+)$", block, re.IGNORECASE | re.MULTILINE)
        types = re.findall(r"^\s*TYPE:\s*(.+?)\s*=\s*(.*)$", block, re.IGNORECASE | re.MULTILINE)
        if not expect or not (click or types):
            discarded += 1
            continue
        steps, valid = [], True
        for field, value in types:
            wanted = _norm(field.strip("`'\""))
            if any(wanted and (wanted in _norm(f) or _norm(f) in wanted) for f in fields):
                steps.append({"field": field.strip("`'\" "), "text": value.strip("`'\" ")})
            else:
                valid = False
        if click:
            tokens = [t.strip().strip("`'\"") for t in click.group(1).split(",") if t.strip()]
            if len(tokens) == 1 and canon(tokens[0]) not in known and " " in tokens[0]:
                tokens = tokens[0].split()  # "7 + 3 =" written without commas
            for token in tokens:
                if canon(token) in known:
                    steps.append({"click": token})
                else:
                    valid = False
        if valid and steps:
            scenarios.append({"name": name, "steps": steps, "expect": expect.group(1).strip().strip("`'\"")})
        else:
            discarded += 1
    return scenarios[:MAX_SCENARIOS], discarded


def describe_steps(scenario: dict) -> str:
    parts = [f"type '{s['text']}' into {s['field']}" if "field" in s else f"click {s['click']}" for s in scenario["steps"]]
    return ", ".join(parts)


def scenario_rows(outcomes: list) -> list[dict]:
    """Turns probe scenario results into rows like the ones QA's acceptance tests produce."""
    rows = []
    for i, item in enumerate(outcomes, 1):
        shown = ", ".join(item.get("got", [])) or "nothing readable"
        if item.get("ok"):
            status, message = "pass", ""
        elif item.get("error"):
            status, message = "fail", f"{item['error']} (expected {item['expect']!r}, the page showed: {shown})"
        else:
            status, message = "fail", f"expected {item['expect']!r}, but the page showed: {shown}"
        rows.append({"id": f"browser_{i}", "doc": f"[browser] {item['name']}", "status": status, "message": message})
    return rows
