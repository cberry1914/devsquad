import json
import socket
import sys
import time
import urllib.request

import pytest

from devsquad import runner
from devsquad.registry import Registry


def test_free_port_is_bindable():
    port = runner.find_free_port()
    with socket.socket() as s:
        s.bind(("127.0.0.1", port))


def test_start_without_run_command(tmp_path):
    project = Registry(tmp_path).create("A", "a")
    with pytest.raises(runner.RunError):
        runner.start_app(project)


def test_app_that_crashes_is_reported(tmp_path):
    reg = Registry(tmp_path)
    project = reg.create("Crash", "c")
    cmd = f'"{sys.executable}" -c "raise SystemExit(1)" {{port}}'
    (tmp_path / "crash" / ".devsquad" / "run.json").write_text(json.dumps({"command": cmd}))
    app = runner.start_app(project)
    try:
        assert runner.wait_ready(app, timeout=10) is False
    finally:
        app.stop()


def test_run_interactive_starts_and_stops(tmp_path, capsys):
    reg = Registry(tmp_path)
    project = reg.create("Srv", "s")
    cmd = f'"{sys.executable}" -m http.server {{port}} --bind 127.0.0.1'
    (tmp_path / "srv" / ".devsquad" / "run.json").write_text(json.dumps({"command": cmd}))
    runner.run_interactive(project, wait=lambda _: "")
    out = capsys.readouterr().out
    assert "Running at http://localhost:" in out and "App stopped." in out


def test_save_and_read_run_command(tmp_path):
    runner.save_run_command(tmp_path, "node index.js")
    assert runner.current_run_command(tmp_path) == "node index.js"
    assert runner.current_run_command(tmp_path / "missing") is None


def test_port_environment_variable_is_set(tmp_path):
    reg = Registry(tmp_path)
    project = reg.create("Env", "e")
    (tmp_path / "env" / "app" / "serve.py").write_text(
        "import os, http.server\n"
        "http.server.test(HandlerClass=http.server.SimpleHTTPRequestHandler,"
        " port=int(os.environ['PORT']), bind='127.0.0.1')\n"
    )
    runner.save_run_command(tmp_path / "env", f'"{sys.executable}" serve.py')  # no {port} in the command
    app = runner.start_app(project)
    try:
        assert runner.wait_ready(app, timeout=20)
        assert urllib.request.urlopen(app.url, timeout=5).status == 200
    finally:
        app.stop()


def test_fixed_port_is_saved_and_used(tmp_path):
    reg = Registry(tmp_path)
    project = reg.create("Fixed", "f")
    (tmp_path / "fixed" / "app" / "serve.py").write_text(
        "import os, http.server\n"
        "http.server.test(HandlerClass=http.server.SimpleHTTPRequestHandler,"
        " port=int(os.environ['PORT']), bind='127.0.0.1')\n"
    )
    port = runner.find_free_port()
    runner.save_run_command(tmp_path / "fixed", f'"{sys.executable}" serve.py', port)
    assert runner.current_run_settings(tmp_path / "fixed")["port"] == port
    app = runner.start_app(project)
    try:
        assert app.port == port and runner.wait_ready(app, timeout=20)
    finally:
        app.stop()


def test_fixed_port_already_in_use_is_reported(tmp_path):
    reg = Registry(tmp_path)
    project = reg.create("Busy", "b")
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        port = holder.getsockname()[1]
        runner.save_run_command(tmp_path / "busy", "echo hi", port)
        with pytest.raises(runner.RunError, match=f"Port {port} is already in use"):
            runner.start_app(project)


NODE_LOG = """node:events:497
Error: listen EADDRINUSE: address already in use :::3000
    at Server.setupListenHandle [as _listen2] (node:net:1940:16)
  code: 'EADDRINUSE',
  port: 3000
}"""


def test_explain_failure():
    assert "Port 3000 is already in use" in runner.explain_failure(NODE_LOG)
    assert "not installed" in runner.explain_failure("/bin/sh: 1: expo: command not found")
    assert "npm install" in runner.explain_failure("Error: Cannot find module '/x/dist/index.js'")
    assert "package.json" in runner.explain_failure("npm error enoent Could not read package.json")
    assert "pip install" in runner.explain_failure("ModuleNotFoundError: No module named 'flask'")
    assert runner.explain_failure("everything is fine") == ""


def test_crash_prints_log_and_cause(tmp_path, capsys):
    reg = Registry(tmp_path)
    project = reg.create("Crash2", "c")
    (tmp_path / "crash2" / "app" / "crash.py").write_text(
        "import sys\nsys.stderr.write('Error: listen EADDRINUSE: address already in use :::3000\\n')\nsys.exit(1)\n"
    )
    runner.save_run_command(tmp_path / "crash2", f'"{sys.executable}" crash.py')
    runner.run_interactive(project, wait=lambda _: "", ready_timeout=10)
    out = capsys.readouterr().out
    assert "The app did not start." in out and "Last lines of its log" in out
    assert "Likely cause: Port 3000 is already in use" in out


def test_app_running_on_wrong_port_is_explained(tmp_path, capsys):
    reg = Registry(tmp_path)
    project = reg.create("Wrong", "w")
    (tmp_path / "wrong" / "app" / "idle.py").write_text("import time\ntime.sleep(60)\n")
    runner.save_run_command(tmp_path / "wrong", f'"{sys.executable}" idle.py')
    runner.run_interactive(project, wait=lambda _: "", ready_timeout=2)
    out = capsys.readouterr().out
    assert "running but did not answer on port" in out and "PORT environment variable" in out


def test_app_that_dies_by_itself_is_reported(tmp_path, capsys):
    reg = Registry(tmp_path)
    project = reg.create("Flaky", "f")
    (tmp_path / "flaky" / "app" / "flaky.py").write_text(
        "import os, socket, sys, time\n"
        "s = socket.socket()\n"
        "s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
        "s.bind(('127.0.0.1', int(os.environ['PORT'])))\n"
        "s.listen()\n"
        "time.sleep(1.5)\n"
        "sys.stderr.write('Error: boom happened\\n')\n"
        "sys.exit(2)\n"
    )
    runner.save_run_command(tmp_path / "flaky", f'"{sys.executable}" flaky.py')
    runner.run_interactive(project, wait=lambda _: time.sleep(4), ready_timeout=10)
    out = capsys.readouterr().out
    assert "Running at" in out
    assert "The app stopped by itself (exit code 2)" in out and "boom happened" in out


def test_no_false_report_when_user_stops_the_app(tmp_path, capsys):
    reg = Registry(tmp_path)
    project = reg.create("Calm", "c")
    cmd = f'"{sys.executable}" -m http.server {{port}} --bind 127.0.0.1'
    runner.save_run_command(tmp_path / "calm", cmd)
    runner.run_interactive(project, wait=lambda _: "", ready_timeout=20)
    time.sleep(0.5)
    assert "stopped by itself" not in capsys.readouterr().out


def test_internal_address_is_numeric_so_windows_does_not_wait_for_ipv6(tmp_path):
    """Regression: with 'localhost', Windows tried ::1 first and every request took ~2 seconds."""
    reg = Registry(tmp_path)
    project = reg.create("Addr", "a")
    runner.save_run_command(tmp_path / "addr", f'"{sys.executable}" -m http.server {{port}} --bind 127.0.0.1')
    app = runner.start_app(project)
    try:
        assert app.url == f"http://127.0.0.1:{app.port}"
        assert app.display_url == f"http://localhost:{app.port}"  # still friendly for people
        assert runner.wait_ready(app, timeout=20)
        assert urllib.request.urlopen(app.url, timeout=5).status == 200
    finally:
        app.stop()


def test_default_ollama_address_is_numeric(tmp_path):
    from devsquad.config import Settings

    assert Settings(workspace=tmp_path, model="m").ollama_url == "http://127.0.0.1:11434"
