import builtins
import sys

import pytest

from devsquad import actions, cli, issues, llm, runner
from devsquad.agents.qa import QA
from devsquad.config import Settings
from devsquad.registry import Registry

PY = f'"{sys.executable}"'
SERVE = f"{PY} -m http.server {{port}} --bind 127.0.0.1"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVSQUAD_WORKSPACE", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    reg = Registry(tmp_path)
    project = reg.create("Calc", "a calculator")
    reg.set_status("calc", "built")
    (tmp_path / "calc" / ".devsquad" / "spec.md").write_text("# Spec\n")
    return reg, Settings(workspace=tmp_path, model="m"), reg.get("calc"), tmp_path / "calc"


def feed(monkeypatch, *values):
    it = iter(values)
    monkeypatch.setattr(builtins, "input", lambda *a: next(it))


# ------------------------------------------------------------------ storage
def test_add_list_and_ids_are_never_reused(tmp_path):
    a = issues.add(tmp_path, "first")
    b = issues.add(tmp_path, "second")
    assert (a["id"], b["id"]) == (1, 2) and a["status"] == "open"
    assert issues.remove(tmp_path, 2)
    assert issues.add(tmp_path, "third")["id"] == 3  # 2 is not handed out again
    assert issues.remove(tmp_path, 99) is False
    assert [i["text"] for i in issues.load(tmp_path)] == ["first", "third"]


def test_fixed_and_reopen(tmp_path):
    issues.add(tmp_path, "one")
    issues.add(tmp_path, "two")
    issues.mark_fixed(tmp_path, [1])
    assert [i["id"] for i in issues.open_issues(tmp_path)] == [2]
    assert [i["id"] for i in issues.fixed_issues(tmp_path)] == [1] and "fixed" in issues.load(tmp_path)[0]
    assert issues.reopen(tmp_path, 1) and len(issues.open_issues(tmp_path)) == 2
    assert issues.reopen(tmp_path, 42) is False


def test_corrupt_file_is_treated_as_empty(tmp_path):
    (tmp_path / ".devsquad").mkdir()
    (tmp_path / ".devsquad" / "issues.json").write_text("not json")
    assert issues.load(tmp_path) == []
    assert issues.add(tmp_path, "works again")["id"] == 1


def test_text_is_trimmed_and_capped(tmp_path):
    assert issues.add(tmp_path, "  hello  \n")["text"] == "hello"
    assert len(issues.add(tmp_path, "x" * 5000)["text"]) == issues.MAX_TEXT


def test_text_for_developer_and_qa(tmp_path):
    issues.add(tmp_path, "Pressing = shows nothing\nI expected 10")
    issues.add(tmp_path, "Clear button missing")
    text = issues.for_developer(issues.open_issues(tmp_path))
    assert "reported by the user" in text and "Problem #1: Pressing = shows nothing\n  I expected 10" in text
    assert "Problem #2: Clear button missing" in text
    assert issues.fixed_text(tmp_path) == ""
    issues.mark_fixed(tmp_path, [1])
    qa_text = issues.fixed_text(tmp_path)
    assert "Pressing = shows nothing I expected 10" in qa_text and "Clear button" not in qa_text
    assert issues.first_line({"text": "a" * 100}, 20) == "a" * 17 + "..."


# ------------------------------------------------------------------ reporting
def test_report_multi_line_problem(env, monkeypatch, capsys):
    reg, settings, project, path = env
    feed(monkeypatch, "The = button does nothing", "I expected the answer", "", "n")
    actions.report_problem(reg, settings, project)
    assert issues.load(path)[0]["text"] == "The = button does nothing\nI expected the answer"
    assert "Saved as problem #1" in capsys.readouterr().out


def test_report_can_be_cancelled(env, monkeypatch, capsys):
    reg, settings, project, path = env
    feed(monkeypatch, "")
    actions.report_problem(reg, settings, project)
    assert issues.load(path) == [] and "Nothing saved" in capsys.readouterr().out


def test_report_then_send_now(env, monkeypatch):
    reg, settings, project, path = env
    sent = []
    monkeypatch.setattr(actions, "fix_issues", lambda r, s, p: sent.append(p.name))
    feed(monkeypatch, "Broken", "", "y")
    actions.report_problem(reg, settings, project)
    assert sent == ["calc"]


# --------------------------------------------------------------------- fixing
def fake_build(monkeypatch, completed=True):
    calls = []

    def build(self, project, registry, ask_user=input, max_turns=30, findings=""):
        calls.append(findings)
        return "Fixed the button.", completed

    monkeypatch.setattr(actions.Developer, "build", build)
    return calls


def test_fix_sends_open_problems_and_marks_them_fixed(env, monkeypatch, capsys):
    reg, settings, project, path = env
    issues.add(path, "Pressing = shows nothing")
    calls = fake_build(monkeypatch)
    actions.fix_issues(reg, settings, project)
    assert "Pressing = shows nothing" in calls[0] and "reported by the user" in calls[0]
    assert issues.open_issues(path) == [] and len(issues.fixed_issues(path)) == 1
    assert "marked as fixed" in capsys.readouterr().out


def test_incomplete_fix_keeps_problems_open(env, monkeypatch, capsys):
    reg, settings, project, path = env
    issues.add(path, "Broken")
    fake_build(monkeypatch, completed=False)
    actions.fix_issues(reg, settings, project)
    assert len(issues.open_issues(path)) == 1 and "still open" in capsys.readouterr().out


def test_fix_with_nothing_open_or_unbuilt_app(env, monkeypatch, capsys):
    reg, settings, project, path = env
    calls = fake_build(monkeypatch)
    actions.fix_issues(reg, settings, project)
    assert calls == [] and "no open problems" in capsys.readouterr().out
    issues.add(path, "Broken")
    reg.set_status("calc", "spec_ready")
    actions.fix_issues(reg, settings, reg.get("calc"))
    assert calls == [] and "Build the app first" in capsys.readouterr().out


def test_only_open_problems_are_sent(env, monkeypatch):
    reg, settings, project, path = env
    issues.add(path, "old one")
    issues.mark_fixed(path, [1])
    issues.add(path, "new one")
    calls = fake_build(monkeypatch)
    actions.fix_issues(reg, settings, project)
    assert "new one" in calls[0] and "old one" not in calls[0]


# ----------------------------------------------------------------- viewing
def test_view_read_reopen_delete(env, monkeypatch, capsys):
    reg, settings, project, path = env
    issues.add(path, "First problem\nwith detail")
    issues.add(path, "Second problem")
    issues.mark_fixed(path, [1])
    feed(monkeypatch, "1", "r1", "d2", "x", "9", "")
    actions.view_problems(project)
    out = capsys.readouterr().out
    assert "#1 [fixed] First problem" in out and "with detail" in out
    assert "Problem #1 is open again." in out and "Problem #2 was deleted." in out
    assert "Type a number" in out and "There is no problem #9" in out
    assert [i["id"] for i in issues.load(path)] == [1] and issues.load(path)[0]["status"] == "open"


def test_view_with_no_problems(env, capsys):
    _, _, project, _ = env
    actions.view_problems(project)
    assert "No problems reported yet" in capsys.readouterr().out


# ---------------------------------------------------------------------- menus
def test_open_problems_become_the_recommended_step(env):
    reg, _, project, path = env
    assert actions.next_step(project)[1] == "qa"
    issues.add(path, "Broken")
    assert actions.next_step(reg.get("calc")) == ("Send your reported problems to the developer (1 open)", "fix_issues")
    issues.mark_fixed(path, [1])
    assert actions.next_step(reg.get("calc"))[1] == "qa"


def test_app_screen_shows_open_count_and_problems_item(env, monkeypatch, capsys):
    reg, settings, _, path = env
    issues.add(path, "Broken")
    issues.add(path, "Also broken")
    feed(monkeypatch, "7")
    cli.app_screen(reg, settings, "calc")
    out = capsys.readouterr().out
    assert "Open problems you reported: 2" in out and "4) Report or fix problems" in out
    assert "Continue: Send your reported problems to the developer (2 open)" in out


def test_problems_menu_flow(env, monkeypatch, capsys):
    reg, settings, _, path = env
    calls = fake_build(monkeypatch)
    # report one (no immediate send), view the list, send to the developer, back
    feed(monkeypatch, "1", "Clear button missing", "", "n", "3", "", "2", "4")
    cli.problems_menu(reg, settings, "calc")
    out = capsys.readouterr().out
    assert "Problems for calc   (0 open)" in out and "(1 open)" in out and "Clear button missing" in calls[0]
    assert issues.open_issues(path) == []


def test_problems_menu_invalid_choice(env, monkeypatch, capsys):
    reg, settings, _, _ = env
    feed(monkeypatch, "7", "4")
    cli.problems_menu(reg, settings, "calc")
    assert "Pick 1-4." in capsys.readouterr().out


# ------------------------------------------------------- QA regression link
def test_qa_is_told_to_test_fixed_problems(env, monkeypatch):
    reg, settings, project, path = env
    (path / "app" / "index.html").write_text("<html><button>7</button></html>")
    runner.save_run_command(path, SERVE)
    issues.add(path, "Clear button did nothing")
    issues.mark_fixed(path, [1])
    prompts = []

    def fake_ask(settings, system, prompt, max_tokens=None):
        prompts.append(prompt)
        return "no tests"

    monkeypatch.setattr(llm, "ask", fake_ask)
    qa = QA(settings)
    qa.stress_total, qa.startup_timeout, qa.max_fix_attempts = 5, 20, 0
    qa.browser_enabled = False
    qa.test_app(project, reg)
    assert prompts and "PROBLEMS THE USER REPORTED THAT WERE FIXED" in prompts[0]
    assert "Clear button did nothing" in prompts[0]


def test_fix_sends_browser_evidence_with_the_problem(env, monkeypatch):
    from devsquad import browser

    reg, settings, project, path = env
    issues.add(path, "Nothing happens when I press buttons")
    calls = fake_build(monkeypatch)
    monkeypatch.setattr(browser, "evidence", lambda project, tools: "Automatic browser check of the running app found:\n- JavaScript error: x")
    actions.fix_issues(reg, settings, project)
    assert "Nothing happens when I press buttons" in calls[0] and "Automatic browser check" in calls[0]
