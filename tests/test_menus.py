import builtins
import json
import sqlite3

import pytest

from devsquad import actions, cli, tools
from devsquad.config import Settings
from devsquad.registry import Registry


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVSQUAD_WORKSPACE", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    for var in ("DEVSQUAD_PROVIDER", "DEVSQUAD_MODEL", "DEVSQUAD_TOOL_MODE"):
        monkeypatch.delenv(var, raising=False)
    reg = Registry(tmp_path)
    settings = Settings(workspace=tmp_path, model="m", provider="ollama")
    return reg, settings, tmp_path


def feed(monkeypatch, *values):
    it = iter(values)
    monkeypatch.setattr(builtins, "input", lambda *a: next(it))


def make(reg, tmp, name="Calc", status="spec_ready", spec=True):
    project = reg.create(name, "a calculator")
    reg.set_status(project.name, status)
    if spec:
        (tmp / project.name / ".devsquad" / "spec.md").write_text("# Spec\n")
    return reg.get(project.name)


# ------------------------------------------------------------------ home menu
def test_home_menu_is_short(env, monkeypatch, capsys):
    feed(monkeypatch, "4")
    cli.main()
    out = capsys.readouterr().out
    for item in ("1) New app", "2) Open an app", "3) Tools and settings", "4) Quit", "Bye."):
        assert item in out
    assert "QA test" not in out and "Build an app" not in out


def test_invalid_choice_is_handled(env, monkeypatch, capsys):
    feed(monkeypatch, "9", "4")
    cli.main()
    assert "Pick 1-4." in capsys.readouterr().out


def test_open_with_no_apps(env, monkeypatch, capsys):
    feed(monkeypatch, "2", "4")
    cli.main()
    assert "No apps yet" in capsys.readouterr().out


def test_open_app_lists_newest_first_and_shows_screen(env, monkeypatch, capsys):
    reg, _, tmp = env
    make(reg, tmp, "First", "built")
    make(reg, tmp, "Second", "spec_ready")
    feed(monkeypatch, "2", "1", "7", "4")  # open list, pick #1 (newest), back, quit
    cli.main()
    out = capsys.readouterr().out
    assert out.index("1) second") < out.index("2) first")
    assert "second   status: spec ready" in out
    assert "Continue: Choose the tech stack (architect)   (recommended)" in out
    assert "Progress:" in out and "(2)" in out


def test_open_app_by_typing_its_name(env, monkeypatch, capsys):
    reg, _, tmp = env
    make(reg, tmp, "Calc", "built")
    feed(monkeypatch, "2", "calc", "7", "4")
    cli.main()
    assert "calc   status: built" in capsys.readouterr().out


# ----------------------------------------------------- progress and next steps
@pytest.mark.parametrize("status,expected", [
    ("created", "make_spec"), ("spec_ready", "choose_stack"), ("stack_pending", "choose_stack"),
    ("stack_approved", "build_app"), ("build_incomplete", "build_app"), ("built", "qa_test"),
    ("qa_failed", "fix_findings"), ("qa_passed", "security_review"), ("something_else", "view_documents"),
])
def test_continue_runs_the_right_step(env, monkeypatch, status, expected):
    reg, settings, tmp = env
    make(reg, tmp, "Calc", status)
    called = []
    for name in ("make_spec", "choose_stack", "build_app", "qa_test", "fix_findings", "security_review",
                 "fix_security", "fix_issues", "write_docs", "ask_instructor", "view_documents"):
        monkeypatch.setattr(actions, name, lambda *a, _n=name, **k: called.append(_n))
    feed(monkeypatch, "1", "7")
    cli.app_screen(reg, settings, "calc")
    assert called == [expected]


def test_progress_line_reflects_the_app(env):
    reg, _, tmp = env
    project = make(reg, tmp, "Calc", "spec_ready")
    assert actions.progress_line(project) == "Progress:  spec [x]   stack [ ]   build [ ]   QA [ ]   security [ ]   docs [ ]"
    arch = tmp / "calc" / ".devsquad" / "architecture"
    arch.mkdir(parents=True)
    (arch / "adr-001-stack.md").write_text("x")
    reg.set_status("calc", "qa_failed")
    assert actions.progress_line(reg.get("calc")) == "Progress:  spec [x]   stack [x]   build [x]   QA [!]   security [ ]   docs [ ]"
    reg.set_status("calc", "qa_passed")
    assert "QA [x]" in actions.progress_line(reg.get("calc"))


# ------------------------------------------------------------------ more menu
def test_delete_needs_the_exact_name(env, monkeypatch, capsys):
    reg, settings, tmp = env
    make(reg, tmp, "Calc", "built")
    feed(monkeypatch, "6", "8", "nope", "9", "7")  # more, delete, wrong name, back, back
    cli.app_screen(reg, settings, "calc")
    assert reg.get("calc") is not None and (tmp / "calc").exists()
    assert "Cancelled" in capsys.readouterr().out


def test_delete_removes_files_and_leaves_the_screen(env, monkeypatch):
    reg, settings, tmp = env
    make(reg, tmp, "Calc", "built")
    feed(monkeypatch, "6", "8", "calc")  # no more input needed: the screen closes itself
    cli.app_screen(reg, settings, "calc")
    assert reg.get("calc") is None and not (tmp / "calc").exists()


def test_registry_refuses_to_delete_outside_the_workspace(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "precious"
    outside.mkdir()
    reg = Registry(workspace)
    with reg._connect() as conn:
        conn.execute("INSERT INTO projects (name, description, path, created_at) VALUES (?,?,?,?)",
                     ("evil", "x", str(outside), "now"))
    with pytest.raises(ValueError):
        reg.delete("evil")
    assert outside.exists()


def test_history_and_documents_views(env, monkeypatch, capsys):
    reg, _, tmp = env
    project = make(reg, tmp, "Calc", "qa_failed")
    meta = tmp / "calc" / ".devsquad"
    (meta / "history.jsonl").write_text(
        json.dumps({"time": "2026-12-09T01:02:03+00:00", "agent": "qa", "event": "qa_finished", "detail": "FAIL"}) + "\n")
    (meta / "reports").mkdir()
    (meta / "reports" / "qa-report.md").write_text("# QA report\nVerdict: FAIL\n")
    actions.view_history(project)
    assert "qa_finished" in capsys.readouterr().out
    feed(monkeypatch, "2", "0")  # 1 = Spec, 2 = QA report
    actions.view_documents(project)
    out = capsys.readouterr().out
    assert "1) Spec" in out and "2) QA report" in out and "Verdict: FAIL" in out


def test_creating_an_app(env, monkeypatch, capsys):
    reg, settings, _ = env
    made = []
    monkeypatch.setattr(actions, "make_spec", lambda r, s, p: made.append(p.name))
    feed(monkeypatch, "My Calc", "adds numbers")
    assert actions.create_app(reg, settings) == "my-calc" and made == ["my-calc"]
    feed(monkeypatch, "My Calc", "again")
    assert actions.create_app(reg, settings) is None
    assert "already exists" in capsys.readouterr().out


def test_new_app_opens_its_screen(env, monkeypatch, capsys):
    monkeypatch.setattr(actions, "make_spec", lambda r, s, p: r.set_status(p.name, "spec_ready"))
    feed(monkeypatch, "1", "Calc", "adds numbers", "7", "4")  # new app, name, text, back from app screen, quit
    cli.main()
    assert "calc   status: spec ready" in capsys.readouterr().out


# ---------------------------------------------------------------------- tools
def test_tools_menu_items(env, monkeypatch, capsys):
    feed(monkeypatch, "3", "7", "4")
    cli.main()
    out = capsys.readouterr().out
    for item in ("1) Test LLM connection", "2) Show current settings", "3) Check this machine",
                 "4) Set up browser testing", "5) Edit my preferences", "6) About", "7) Back"):
        assert item in out


def test_show_settings(env, capsys):
    _, settings, tmp = env
    tools.show_settings(settings)
    out = capsys.readouterr().out
    for role in ("orchestrator", "architect", "developer", "qa", "security", "instructor"):
        assert role in out
    assert str(tmp) in out and ".env file" in out


def test_machine_report(env, monkeypatch):
    _, settings, _ = env
    monkeypatch.setattr(tools, "_version", lambda cmd: "v1" if cmd in ("git", "npm") else None)
    monkeypatch.setattr(tools, "_ollama_state", lambda s: (True, "running, 2 model(s)"))
    rows = {name: status for status, name, _ in tools.machine_report(settings)}
    assert rows["Git"] == "ok" and rows["npm"] == "ok" and rows["Ollama"] == "ok"
    assert rows["Node.js"] == "note" and rows["Docker"] == "note" and rows["Workspace folder"] == "ok"


def test_machine_report_flags_missing_git_and_ollama(env, monkeypatch, capsys):
    _, settings, _ = env
    monkeypatch.setattr(tools, "_version", lambda cmd: None)
    monkeypatch.setattr(tools, "_ollama_state", lambda s: (False, "Cannot reach Ollama"))
    monkeypatch.setattr(tools.shutil, "which", lambda cmd: None)
    tools.check_machine(settings)
    out = capsys.readouterr().out
    assert "MISSING Git" in out and "MISSING Ollama" in out and "Fix the items" in out


def test_preferences_add_remove_and_defaults(env, monkeypatch):
    _, settings, tmp = env
    feed(monkeypatch, "a", "Prefer small apps", "a", "No databases", "r", "1", "b")
    tools.preferences_menu(settings)
    assert (tmp / "preferences.md").read_text() == "- No databases\n"
    feed(monkeypatch, "d", "d", "b")  # adding defaults twice must not duplicate
    tools.preferences_menu(settings)
    items = tools.read_preferences(settings)
    assert items[0] == "No databases" and len(items) == 1 + len(tools.DEFAULT_PREFERENCES)


def test_preferences_file_is_the_one_the_architect_reads(env):
    _, settings, tmp = env
    tools.write_preferences(settings, ["Keep it simple"])
    assert (tmp / "preferences.md").read_text() == "- Keep it simple\n"


def test_about(env, capsys):
    reg, settings, _ = env
    tools.about(settings, reg)
    out = capsys.readouterr().out
    assert "DevSquad v" in out and "Workspace" in out and "Registry" in out


def test_security_is_the_step_after_qa(env):
    reg, _, tmp = env
    make(reg, tmp, "Calc", "qa_passed")
    from devsquad import stages

    assert actions.next_step(reg.get("calc")) == ("Run the security review", "security")
    stages.set_result(tmp / "calc", "security", "failed")
    assert actions.next_step(reg.get("calc")) == ("Fix the security findings (developer)", "fix_security")
    assert "security [!]" in actions.progress_line(reg.get("calc"))
    stages.set_result(tmp / "calc", "security", "passed")
    assert actions.next_step(reg.get("calc")) == ("Write the documentation (instructor)", "docs_write")
    stages.set_result(tmp / "calc", "docs", "done")
    assert actions.next_step(reg.get("calc")) == ("All steps are done. Ask the instructor about this app", "ask")
    assert "QA [x]   security [x]" in actions.progress_line(reg.get("calc"))


def test_more_actions_lists_the_security_items(env, monkeypatch, capsys):
    reg, settings, tmp = env
    make(reg, tmp, "Calc", "built")
    feed(monkeypatch, "6", "9", "7")
    cli.app_screen(reg, settings, "calc")
    out = capsys.readouterr().out
    assert "3) Run the security review" in out and "4) Fix security findings (developer)" in out
