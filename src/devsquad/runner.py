"""Runs a built app on localhost. Blocking; no busy loops."""
import json
import os
import re
import socket
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from devsquad import procutil
from devsquad.registry import Project


class RunError(RuntimeError):
    pass


@dataclass
class RunningApp:
    proc: object
    url: str  # used by DevSquad's own checks: the numeric address, see start_app
    port: int
    log_path: Path
    _log: object

    @property
    def display_url(self) -> str:
        """The address to show people and open in a browser."""
        return f"http://localhost:{self.port}"

    def stop(self) -> None:
        procutil.kill_tree(self.proc)
        self._log.close()


# ---------------------------------------------------------------- settings
def save_run_command(project_dir: Path, command: str, port: int | None = None) -> None:
    """port is optional: set it only for apps that always listen on one fixed port."""
    path = Path(project_dir) / ".devsquad" / "run.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"command": command}
    if port:
        data["port"] = int(port)
    path.write_text(json.dumps(data), encoding="utf-8")


def current_run_settings(project_dir: Path) -> dict | None:
    path = Path(project_dir) / ".devsquad" / "run.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("command") else None


def current_run_command(project_dir: Path) -> str | None:
    settings = current_run_settings(project_dir)
    return settings["command"] if settings else None


# ------------------------------------------------------------------- ports
def find_free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def port_in_use(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


# ---------------------------------------------------------------- diagnosis
def read_log(log_path: Path, max_chars: int = 6000) -> str:
    try:
        return Path(log_path).read_text(encoding="utf-8", errors="replace")[-max_chars:]
    except OSError:
        return ""


def explain_failure(log_text: str) -> str:
    """Plain-English likely cause for common startup errors. Empty string if unknown."""
    if "EADDRINUSE" in log_text or "address already in use" in log_text.lower():
        match = (re.search(r"address already in use[^\n]*?(\d{2,5})", log_text, re.I)
                 or re.search(r"port:\s*(\d{2,5})", log_text))
        port = match.group(1) if match else "the port"
        return (f"Port {port} is already in use. Either another program holds it "
                f"(Linux: ss -ltnp | grep :{port}), or the app ignores the PORT environment variable "
                f"and always uses {port}. Make the app listen on process.env.PORT, or set a fixed port "
                "with the 'Set a project's run command' menu option.")
    if "command not found" in log_text or "is not recognized as an internal or external command" in log_text:
        return "A program in the run command is not installed or not on PATH."
    if "MODULE_NOT_FOUND" in log_text or "Cannot find module" in log_text:
        return ("The app is missing a file or a dependency. Run npm install in the app folder, "
                "and check that the run command points to a file that exists.")
    if "enoent" in log_text.lower() and "package.json" in log_text:
        return "package.json was not found in the app folder."
    if "ModuleNotFoundError" in log_text:
        return "A Python package is missing. Install the dependencies (for example pip install -r requirements.txt)."
    return ""


# ------------------------------------------------------------------ running
def start_app(project: Project) -> RunningApp:
    """Starts the app in <project>/app. The port is passed as the PORT environment variable
    and replaces {port} in the run command. Apps with a fixed port use the saved one."""
    meta = Path(project.path) / ".devsquad"
    settings = current_run_settings(project.path)
    if not settings:
        raise RunError("No run command saved. Build the app first, or set one with the menu option.")
    fixed = settings.get("port")
    if fixed:
        if port_in_use(int(fixed)):
            raise RunError(
                f"Port {fixed} is already in use by another program. Stop it and try again. "
                f"Linux: ss -ltnp | grep :{fixed}    Windows: netstat -ano | findstr :{fixed}"
            )
        port = int(fixed)
    else:
        port = find_free_port()
    log_path = meta / "app.log"
    log = log_path.open("w", encoding="utf-8")
    proc = procutil.popen(
        settings["command"].replace("{port}", str(port)),
        Path(project.path) / "app",
        stdout=log,
        stderr=log,
        env={**os.environ, "PORT": str(port)},
    )
    # Internal checks use 127.0.0.1, not "localhost". On Windows "localhost" tries IPv6 (::1) first, and
    # the app only listens on IPv4, so every new connection waited about 2 seconds before falling back.
    return RunningApp(proc, f"http://127.0.0.1:{port}", port, log_path, log)


def wait_ready(app: RunningApp, timeout: float = 30.0) -> bool:
    """Checks twice a second whether the port accepts connections."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if app.proc.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", app.port), timeout=1):
                return True
        except OSError:
            time.sleep(0.5)
    return False


def _report_exit(app: RunningApp, code) -> None:
    text = read_log(app.log_path)
    print(f"\nThe app stopped by itself (exit code {code}).")
    tail = "\n".join(text.strip().splitlines()[-15:])
    if tail:
        print("Last lines of its log:\n" + tail)
    hint = explain_failure(text)
    if hint:
        print("Likely cause: " + hint)
    print(f"Full log: {app.log_path}")
    print("Press Enter to return to the menu.")


def run_interactive(project: Project, wait: Callable[[str], str] = input, ready_timeout: float = 30.0) -> None:
    app = start_app(project)
    stopping = threading.Event()
    try:
        if wait_ready(app, timeout=ready_timeout):
            print(f"Running at {app.display_url}")
        else:
            still_running = app.proc.poll() is None
            text = read_log(app.log_path)
            if still_running:
                print(f"The app is running but did not answer on port {app.port}.")
            else:
                print("The app did not start.")
            tail = "\n".join(text.strip().splitlines()[-15:])
            if tail:
                print("Last lines of its log:\n" + tail)
            hint = explain_failure(text)
            if not hint and still_running:
                hint = (f"It probably ignores the PORT environment variable (DevSquad uses port {app.port}). "
                        "Make it listen on process.env.PORT, or set a fixed port with the "
                        "'Set a project's run command' menu option.")
            if hint:
                print("Likely cause: " + hint)
            print(f"Full log: {app.log_path}")
            return
        def watch() -> None:  # blocks on the process; no CPU use while the app runs
            code = app.proc.wait()
            if not stopping.is_set():
                _report_exit(app, code)

        threading.Thread(target=watch, daemon=True).start()
        wait("Press Enter to stop the app. ")
    except KeyboardInterrupt:
        print()
    finally:
        stopping.set()
        app.stop()
        print("App stopped.")
