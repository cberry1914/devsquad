"""Developer: builds the app in <project>/app using file and command tools."""
import hashlib
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

from devsquad import browser, llm, procutil, runner, stages, webchecks
from devsquad.agents.base import Agent
from devsquad.history import log_event
from devsquad.registry import Project, Registry
from devsquad.webchecks import placeholder_reason  # noqa: F401  (also used by tests)

SKIP_DIRS = {"node_modules", ".git", "__pycache__", ".venv", "dist"}
MAX_FILE_BYTES = 200_000
MAX_READ_CHARS = 20_000
MAX_OUTPUT_CHARS = 4_000

SERVER_RE = re.compile(
    r"\b(npm|yarn|pnpm)\s+(run\s+)?(start|dev|serve)(\s|$)"
    r"|\b(expo|react-native|next|nuxt|ng)\s+(start|dev|serve)\b"
    r"|http\.server|\bflask\s+run\b|\buvicorn\b|\bgunicorn\b|\bnodemon\b|\bnpx\s+serve\b|\blive-server\b"
)


def _fence(line: str):
    match = re.match(r"^\s*(`{3,}|~{3,})", line)
    return (match.group(1)[0], len(match.group(1))) if match else None


def _find_close(lines: list, start: int, fence) -> int | None:
    for k in range(start, len(lines)):
        stripped = lines[k].strip()
        if stripped and set(stripped) == {fence[0]} and len(stripped) >= fence[1]:
            return k
    return None


DIRECTIVE_RE = re.compile(r"^[\W_]*(FILE|RUN|START|READ|LIST)\s*:\s*(.*?)\s*$", re.IGNORECASE)


def parse_directives(text: str) -> tuple[list, list]:
    """Turns a FILE:/RUN:/START:/READ:/LIST: reply into [(tool_name, args)] and a list of problems.
    Directives inside ordinary code blocks are treated as examples and ignored."""
    lines = text.splitlines()
    calls, problems = [], []
    i = 0
    while i < len(lines):
        match = DIRECTIVE_RE.match(lines[i])
        if not match:
            fence = _fence(lines[i])
            if fence:
                end = _find_close(lines, i + 1, fence)
                i = end + 1 if end is not None else len(lines)
            else:
                i += 1
            continue
        kind, arg = match.group(1).upper(), match.group(2)
        i += 1
        if kind == "FILE":
            path = arg.strip("`*'\" ")
            if not path:
                problems.append("A FILE: line had no path.")
                continue
            j = i
            while j < len(lines) and not lines[j].strip():
                j += 1
            fence = _fence(lines[j]) if j < len(lines) else None
            if not fence:
                problems.append(f"FILE: {path} was not followed by a code block (```).")
                continue
            end = _find_close(lines, j + 1, fence)
            if end is None:
                problems.append(f"Your reply was cut off while writing {path}, so that file was NOT written. "
                                "Write it again and keep files small.")
                break
            calls.append(("write_file", {"path": path, "content": "\n".join(lines[j + 1:end]) + "\n"}))
            i = end + 1
        elif kind in ("RUN", "START"):
            command = arg.strip("`*").strip()
            if not command:
                problems.append(f"{kind}: had no command.")
            elif kind == "RUN":
                calls.append(("run_command", {"command": command, "reason": "requested by the developer"}))
            else:
                calls.append(("set_run_command", {"command": command}))
        elif kind == "READ":
            path = arg.strip("`*'\" ")
            if path:
                calls.append(("read_file", {"path": path}))
            else:
                problems.append("READ: had no path.")
        else:
            calls.append(("list_files", {"path": arg.strip("`*'\" ") or "."}))
    return calls, problems


def looks_like_server(command: str) -> bool:
    """True for commands that start a long-running server and never exit."""
    return bool(SERVER_RE.search(command))


SYSTEM_PROMPT = """You are the Developer on a software dev team.
Build the app described by the SPEC using exactly the stack in the approved ADR.
Rules:
- Work only inside the app folder using your tools. Paths are relative to it, and it is already the project root. Write 'package.json', never 'app/package.json'.
- Do not choose a different stack. If the stack cannot work, stop and explain why.
- Keep it simple and small. Do not add features that are not in the spec.
- Write secure code: never use eval() or run text as code, never write passwords or keys in files, never insert user input as HTML, and use parameterized queries for databases.
- Write the app code and the files needed to install and run it. The QA agent writes the full test suite later.
- Call tools through the tool interface. Never write tool calls out as text.
- Never start the app or a dev server with run_command, because it never exits. Use set_run_command for that.
- The run command must work on a machine that has only the stack's runtime installed. Install dependencies first (npm install, pip install -r ...) and use the project's own scripts (npm run ..., npx ...), never globally installed tools.
- DevSquad will start your app with the run command and check that it answers on its port. If it does not, you get the error log back and must fix it.
- Run commands only when needed (install, build). Each command needs the user's approval, so batch them sensibly.
- The app must listen on 127.0.0.1 only, on the port given by the PORT environment variable (DevSquad sets it). When it works, call set_run_command with the command that starts it from the project root, for example 'node index.js'. You may also write {port} in the command.
- Never point the run command at a file that does not exist yet (for example dist/ before a successful build).
- Verify your work (for example a build or type-check) before finishing.
- When done, reply with a short summary: what you built, how to run it, anything the user should check. No tool call in that reply."""

BLOCKS_PROMPT = """You are the Developer on a software dev team.
Build the app described by the SPEC using exactly the stack in the approved ADR.

Answer with these directives, each on its own line, and nothing else that looks like one:

FILE: <path>
```
<the complete file content>
```
   Writes a file. The path is relative to the project root: write package.json, never app/package.json.
   Always give the whole file. Never put triple backticks inside a file.
RUN: <command>
   Runs a command that finishes by itself (install, build, test). Never use it to start a server.
   The user approves each command.
START: <command>
   The command that starts the finished app, run from the project root, for example
   START: node index.js   or, for a plain static site,
   START: python3 -m http.server {port} --bind 127.0.0.1
   The app must listen on 127.0.0.1 on the port in the PORT environment variable.
   If the command takes the port as an argument, write {port} where the number goes.
READ: <path>
   Shows you a file.
LIST:
   Lists the files.

Rules:
- Write the files right away. Do not READ or LIST first in an empty project.
- Implement every requirement of the SPEC. A placeholder such as "Hello World" is a failure.
- Keep it small and simple. Do not add features that are not in the spec.
- Write secure code: never use eval() or run text as code, never write passwords or keys in files, never insert user input as HTML, and use parameterized queries for databases.
- Prefer the simplest approach the ADR allows. Install dependencies with RUN before using them.
- Never point START at a file that does not exist yet.
- DevSquad starts your app and checks the main page. If that fails you get the error back and must fix it.
- After your directives you receive the results. When everything is written and works, reply with a
  short summary and no directives."""


TOOLS = [
    {
        "name": "list_files",
        "description": "List files in the app folder (skips node_modules and .git).",
        "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
    },
    {
        "name": "read_file",
        "description": "Read a text file in the app folder.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": "Create or overwrite a text file. The path is relative to the project root, for example package.json or src/main.js. Do not prefix it with app/. Parent folders are created.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
    },
    {
        "name": "run_command",
        "description": "Run a shell command in the app folder that finishes on its own (install, build, test). Never use it to start a server. The user must approve it.",
        "input_schema": {
            "type": "object",
            "properties": {"command": {"type": "string"}, "reason": {"type": "string"}},
            "required": ["command", "reason"],
        },
    },
    {
        "name": "set_run_command",
        "description": "Save the command that starts the finished app, run from the project root. DevSquad sets the PORT environment variable and replaces {port} in the command.",
        "input_schema": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        },
    },
]


class ToolError(Exception):
    pass


class Developer(Agent):
    role = "developer"
    system_prompt = SYSTEM_PROMPT
    max_tokens = 8000
    command_timeout = 300
    files_written = 0
    verify_start = True
    browser_check = True
    startup_timeout = 90

    def __init__(self, settings):
        super().__init__(settings)
        self._warned_paths: set[str] = set()
        self.max_tokens = settings.developer_max_tokens

    # ---- tools -------------------------------------------------------
    @staticmethod
    def _normalize(rel: str) -> str:
        rel = rel.replace("\\", "/")
        while rel.startswith("./"):
            rel = rel[2:]
        return rel

    def _check_nested_app_prefix(self, path: str) -> None:
        """Weak models often write 'app/x' from inside the app folder, creating app/app/x.
        Reject the first attempt with an explanation; a repeat of the same path is allowed."""
        norm = self._normalize(path)
        if not norm.startswith("app/") or (self.app_dir / "app").exists() or path in self._warned_paths:
            return
        self._warned_paths.add(path)
        raise ToolError(
            f"'{path}' would create a nested folder app/app. Paths are relative to the app folder, "
            f"which is already the project root. Write '{norm[4:]}' instead. "
            f"If you really need a subfolder named 'app', write '{path}' again."
        )

    def _safe(self, rel: str) -> Path:
        base = self.app_dir.resolve()
        target = (base / rel).resolve()
        if target != base and base not in target.parents:
            raise ToolError(f"Path '{rel}' is outside the app folder.")
        return target

    def _list_files(self, path: str = ".") -> str:
        root = self._safe(path)
        if not root.is_dir():
            raise ToolError(f"'{path}' is not a folder.")
        base = self.app_dir.resolve()
        found: list[str] = []
        for current, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            for name in sorted(files):
                found.append((Path(current) / name).relative_to(base).as_posix())
                if len(found) >= 200:
                    found.append("... (truncated)")
                    return "\n".join(found)
        return "\n".join(found) or "(empty)"

    def _read_file(self, path: str) -> str:
        target = self._safe(path)
        if not target.is_file():
            raise ToolError(f"'{path}' does not exist.")
        text = target.read_text(encoding="utf-8", errors="replace")
        return text[:MAX_READ_CHARS] + ("\n... (truncated)" if len(text) > MAX_READ_CHARS else "")

    def _write_file(self, path: str, content: str) -> str:
        if len(content.encode("utf-8")) > MAX_FILE_BYTES:
            raise ToolError("File too large. Split it into smaller files.")
        self._check_nested_app_prefix(path)
        target = self._safe(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
        self.files_written += 1
        print(f"  [developer] wrote {path}")
        return f"Wrote {path} ({len(content)} chars)."

    def _run_command(self, command: str, reason: str = "") -> str:
        if looks_like_server(command):
            return ("REJECTED: that command starts a server that never exits. Do not run it. "
                    "Call set_run_command instead; DevSquad starts the app for you.")
        if not self.approve_all:
            print(f"\nThe developer wants to run:\n  {command}\n  Reason: {reason}")
            answer = self.ask_user("Allow? (y = yes, n = no, a = yes to all for this build): ").strip().lower()
            if answer == "a":
                self.approve_all = True
            elif not answer.startswith("y"):
                log_event(self.project_dir, self.role, "command_denied", command)
                return "DENIED by the user. Try another approach or explain what you need."
        log_event(self.project_dir, self.role, "command_run", command)
        print(f"  [developer] running: {command}")
        proc = procutil.popen(
            command, self.app_dir, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, errors="replace",
        )
        try:
            out, _ = proc.communicate(timeout=self.command_timeout)
            status = f"exit code {proc.returncode}"
        except subprocess.TimeoutExpired:
            procutil.kill_tree(proc)
            try:
                out, _ = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                out = ""
            status = f"TIMED OUT after {self.command_timeout}s and was stopped"
        out = out or ""
        if len(out) > MAX_OUTPUT_CHARS:
            out = "... (earlier output cut)\n" + out[-MAX_OUTPUT_CHARS:]
        return f"{status}\n{out}"

    def _set_run_command(self, command: str) -> str:
        command = command.strip()
        if not command:
            raise ToolError("The command is empty.")
        runner.save_run_command(self.project_dir, command)
        return "Run command saved. DevSquad sets the PORT environment variable and replaces {port} in it."

    def execute(self, name: str, args: dict) -> str:
        try:
            if name == "list_files":
                return self._list_files(args.get("path", "."))
            if name == "read_file":
                return self._read_file(args["path"])
            if name == "write_file":
                return self._write_file(args["path"], args["content"])
            if name == "run_command":
                return self._run_command(args["command"], args.get("reason", ""))
            if name == "set_run_command":
                return self._set_run_command(args["command"])
        except KeyError as exc:
            raise ToolError(f"Missing argument: {exc}") from exc
        raise ToolError(f"Unknown tool '{name}'.")

    # ---- build loop --------------------------------------------------
    @staticmethod
    def _block_to_dict(block) -> dict:
        if block.type == "tool_use":
            return {"type": "tool_use", "id": block.id, "name": block.name, "input": block.input}
        return {"type": "text", "text": getattr(block, "text", "")}

    @staticmethod
    def _directive_label(name: str, args: dict) -> str:
        labels = {"write_file": "FILE", "run_command": "RUN", "set_run_command": "START", "read_file": "READ"}
        detail = args.get("path") or args.get("command") or ""
        return f"{labels.get(name, 'LIST')} {detail}".strip()

    def _format_results(self, outcomes: list, problems: list) -> str:
        lines = [f"- {self._directive_label(c['name'], c['input'])}: {'ERROR: ' if err else ''}{out}"
                 for c, out, err in outcomes]
        text = "Results:\n" + "\n".join(lines)
        if problems:
            text += "\nProblems with your last reply:\n- " + "\n- ".join(problems)
        return text + "\nContinue. When everything is written and works, reply with a short summary and no directives."

    def _missing_work(self) -> list[str]:
        missing = []
        if self.files_written == 0:
            missing.append("you have not written any app files with write_file")
        if not (self.project_dir / ".devsquad" / "run.json").is_file():
            missing.append("you have not saved a run command with set_run_command")
        return missing

    @staticmethod
    def _fetch(url: str) -> str:
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                return resp.read(20000).decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            return exc.read(20000).decode("utf-8", errors="replace")
        except OSError:
            return ""

    def _browser_problems(self, url: str) -> list[str]:
        """Loads the page in jsdom if browser testing is set up. Never asks questions during a build."""
        tools = browser.tools_dir(self.settings.workspace)
        if not self.browser_check or not browser.jsdom_ready(tools):
            return []
        print("  [developer] checking the page in a simulated browser...")
        result = browser.probe(url, tools)
        return [] if "fatal" in result else browser.describe(result, self.app_dir)

    def _fingerprint(self) -> dict:
        """Hash of every app file (not libraries or lockfiles), to tell whether a fix changed anything."""
        base = self.app_dir.resolve()
        found = {}
        for current, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            for name in files:
                if name in ("package-lock.json", "yarn.lock", "pnpm-lock.yaml"):
                    continue
                path = Path(current) / name
                try:
                    found[path.relative_to(base).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
                except OSError:
                    pass
        return found

    def _smoke_test(self, project: Project) -> str | None:
        """Starts the app and checks it answers. Returns None if OK, else a description of the failure."""
        print("  [developer] starting the app to check that it works...")
        try:
            command = runner.current_run_command(self.project_dir)
            app = runner.start_app(project)
        except (runner.RunError, OSError) as exc:
            return f"Could not start the app: {exc}"
        try:
            ready = runner.wait_ready(app, timeout=self.startup_timeout)
            if ready:
                spec_path = self.project_dir / ".devsquad" / "spec.md"
                spec = spec_path.read_text(encoding="utf-8") if spec_path.is_file() else ""
                page = self._fetch(app.url)
                reason = placeholder_reason(page, spec)
                if reason:
                    return (f"The app starts, but: {reason}\nImplement the requirements and acceptance "
                            "criteria from the SPEC, with a real main page and the features it lists.")
                broken = webchecks.broken_references(webchecks.local_references(page, app.url))
                if broken:
                    listing = ", ".join(f"{u.replace(app.url, '') or '/'} (HTTP {s})" for u, s in broken)
                    return (f"The app starts, but the page loads files that do not exist: {listing}.\n"
                            "Create those files, or fix the paths in the HTML so they match real file names.")
                problems = self._browser_problems(app.url)
                if problems:
                    return ("The app starts, but a browser check found problems:\n"
                            + "\n".join(f"- {p}" for p in problems)
                            + "\nFix the script so the page runs without errors and the buttons do something.")
        finally:
            app.stop()
        if ready:
            return None
        try:
            tail = app.log_path.read_text(encoding="utf-8", errors="replace")[-2000:]
        except OSError:
            tail = ""
        try:
            files = self._list_files(".")
        except ToolError:
            files = "(unreadable)"
        hint = runner.explain_failure(runner.read_log(app.log_path))
        return (f"The app did not start on port {app.port}. DevSquad sets the PORT environment variable "
                f"to that port, and the app must listen on it (not on a fixed port).\n"
                f"Run command: {command}\nStartup log:\n{tail}\n"
                + (f"Likely cause: {hint}\n" if hint else "")
                + f"Files currently in the project root:\n{files}")

    @staticmethod
    def _nudge(messages: list, note: str) -> None:
        last = messages[-1]
        extra = {"type": "text", "text": note}
        if isinstance(last["content"], str):
            last["content"] = [{"type": "text", "text": last["content"]}, extra]
        else:
            last["content"].append(extra)

    def _existing_files_text(self, limit: int = 30000) -> str:
        base = self.app_dir.resolve()
        parts, total = [], 0
        for current, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            for name in sorted(files):
                if name == "package-lock.json":
                    continue
                path = Path(current) / name
                try:
                    text = path.read_text(encoding="utf-8")
                except (UnicodeDecodeError, OSError):
                    continue
                text = text[:20000] + ("\n... (truncated)" if len(text) > 20000 else "")
                if total + len(text) > limit:
                    parts.append(f"(file omitted to save space: {path.relative_to(base).as_posix()})")
                    continue
                parts.append(f"--- {path.relative_to(base).as_posix()} ---\n{text}")
                total += len(text)
        return "\n".join(parts) or "(no files)"

    def _brief(self, project: Project, findings: str = "") -> str:
        meta = Path(project.path) / ".devsquad"
        spec = (meta / "spec.md").read_text(encoding="utf-8")
        adrs = sorted((meta / "architecture").glob("adr-*-stack.md"))
        adr = adrs[-1].read_text(encoding="utf-8") if adrs else ""
        proposal_path = meta / "architecture" / "stack-proposal.md"
        proposal = proposal_path.read_text(encoding="utf-8") if proposal_path.is_file() else ""
        brief = f"SPEC:\n{spec}\n\nAPPROVED ADR:\n{adr}\n\nSTACK PROPOSAL (toolchain details):\n{proposal}"
        if findings:
            brief += (f"\n\nEXISTING APP FILES:\n{self._existing_files_text()}\n\n"
                      f"FINDINGS TO FIX (from QA, the security review, or the user):\n{findings}\n\n"
                      "Fix these problems. Change only what is needed, and give the complete content of every file you change.")
        return brief

    def build(
        self,
        project: Project,
        registry: Registry,
        ask_user: Callable[[str], str] = input,
        max_turns: int = 30,
        findings: str = "",
    ) -> tuple[str, bool]:
        """Returns (summary, completed)."""
        self.project_dir = Path(project.path)
        self.app_dir = self.project_dir / "app"
        self.app_dir.mkdir(parents=True, exist_ok=True)
        self.ask_user = ask_user
        self.approve_all = False
        self.files_written = 0
        self._warned_paths = set()
        if not findings:  # a fresh build replaces the code, so earlier review results no longer apply
            stages.clear(self.project_dir)
        previous_status = project.status
        before = self._fingerprint() if findings else None
        if not findings:  # a fix keeps the existing run command
            (self.project_dir / ".devsquad" / "run.json").unlink(missing_ok=True)
        log_event(self.project_dir, self.role, "fix_started" if findings else "build_started")
        blocks_mode = self.settings.tool_mode == "blocks"
        system = BLOCKS_PROMPT if blocks_mode else self.system_prompt
        remind = ("Write the files with FILE: directives (each followed by a code block) and set the start "
                  "command with START:." if blocks_mode else
                  "Do not describe tool calls in text. Actually call the tools.")
        messages = [{"role": "user", "content": self._brief(project, findings)}]
        summary, completed = f"Stopped: reached the {max_turns}-turn limit.", False
        empty_replies = verify_nudges = smoke_failures = 0
        for turn in range(1, max_turns + 1):
            print(f"  [developer] turn {turn}: waiting for the model...")
            resp = llm.converse(self.settings, system, messages, [] if blocks_mode else TOOLS, self.max_tokens)
            stop = getattr(resp, "stop_reason", None)
            block_types = [getattr(b, "type", "?") for b in resp.content]
            blocks = [self._block_to_dict(b) for b in resp.content]
            # The API rejects empty or whitespace-only text blocks, so drop them.
            blocks = [b for b in blocks if b["type"] != "text" or b["text"].strip()]
            text = "".join(b["text"] for b in blocks if b["type"] == "text").strip()
            problems: list[str] = []
            if blocks_mode:
                parsed, problems = parse_directives(text)
                calls = [{"type": "tool_use", "id": f"b{turn}_{n}", "name": name, "input": args}
                         for n, (name, args) in enumerate(parsed)]
                assistant_content = text
            else:
                calls = [b for b in blocks if b["type"] == "tool_use"]
                assistant_content = blocks
            if not calls and not text:
                empty_replies += 1
                print(f"  [developer] empty reply (stop_reason={stop}, blocks={block_types})")
                log_event(self.project_dir, self.role, "empty_reply", f"{stop} {block_types}")
                if empty_replies > 2:
                    summary = f"Stopped: the model returned empty replies (stop_reason={stop}, blocks={block_types})."
                    break
                self._nudge(messages, "Your last reply was empty. Continue the build. "
                                      "Write files in smaller pieces if needed.")
                continue
            messages.append({"role": "assistant", "content": assistant_content})
            if not calls:
                if problems:
                    messages.append({"role": "user", "content": (
                        "Problems with your last reply:\n- " + "\n- ".join(problems) + "\nFix them and continue.")})
                    continue
                if stop == "max_tokens":
                    messages.append({"role": "user", "content": "Your reply was cut off. Continue the build."})
                    continue
                missing = self._missing_work()
                if missing:
                    verify_nudges += 1
                    if verify_nudges > 2:
                        summary = ("Stopped: the model said it was finished, but " + " and ".join(missing)
                                   + ". Its last reply:\n" + text[:500])
                        break
                    print("  [developer] the model claimed to be done but did not finish; asking it to continue")
                    messages.append({"role": "user", "content": (
                        "You are not finished: " + "; ".join(missing) + ". " + remind)})
                    continue
                failure = self._smoke_test(project) if self.verify_start else None
                if failure:
                    smoke_failures += 1
                    if smoke_failures > 2:
                        summary = ("Stopped: the problem is still there after 3 tries.\n" if findings
                                   else "Stopped: the startup check failed.\n") + failure
                        break
                    print("  [developer] the startup check failed; sending the problem back to the model")
                    messages.append({"role": "user", "content": (
                        failure + "\nFix the problem (install missing dependencies, correct the run command), "
                        "then reply when it works.")})
                    continue
                summary, completed = text, True
                break
            outcomes = []
            for call in calls:
                try:
                    out, is_error = self.execute(call["name"], call["input"]), False
                except ToolError as exc:
                    out, is_error = str(exc), True
                outcomes.append((call, out, is_error))
            if blocks_mode:
                messages.append({"role": "user", "content": self._format_results(outcomes, problems)})
            else:
                messages.append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": c["id"], "content": out, "is_error": err}
                    for c, out, err in outcomes]})
        notes = self.project_dir / ".devsquad" / "build-notes.md"
        notes.write_text(summary + "\n", encoding="utf-8")
        changed = (self._fingerprint() != before) if findings else True
        if findings and changed:
            stages.clear(self.project_dir)
        if findings and completed and not changed:
            completed = False
            summary = ("No file was changed, so nothing was fixed. The model did not make a change for these findings. "
                       "Describe the problem in more detail (for example the exact error shown in the browser "
                       "console) and try again.")
        status = "built" if completed else (previous_status if findings else "build_incomplete")
        registry.set_status(project.name, status)
        log_event(self.project_dir, self.role, "build_finished" if completed else "build_stopped", summary[:300])
        return summary, completed
