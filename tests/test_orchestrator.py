import json

from devsquad import llm
from devsquad.agents.orchestrator import Orchestrator
from devsquad.config import Settings
from devsquad.registry import Registry


def make(tmp_path):
    reg = Registry(tmp_path)
    return reg.create("Login App", "login page"), Settings(workspace=tmp_path, model="x")


def test_spec_written_directly(tmp_path, monkeypatch):
    project, settings = make(tmp_path)
    monkeypatch.setattr(llm, "ask", lambda *a, **k: "# Spec: Login App\n## Goal\nLogin")
    path = Orchestrator(settings).create_spec(project, "login page")
    assert path.read_text().startswith("# Spec: Login App")
    log = (tmp_path / "login-app" / ".devsquad" / "history.jsonl").read_text().splitlines()
    assert json.loads(log[-1])["event"] == "spec_written"


def test_questions_then_spec(tmp_path, monkeypatch):
    project, settings = make(tmp_path)
    replies = iter(["QUESTIONS:\n1. Need signup?", "# Spec: Login App\nNo signup"])
    monkeypatch.setattr(llm, "ask", lambda *a, **k: next(replies))
    path = Orchestrator(settings).create_spec(project, "login", ask_user=lambda _: "no")
    assert "No signup" in path.read_text()


def test_question_loop_is_capped(tmp_path, monkeypatch):
    project, settings = make(tmp_path)
    calls = []

    def fake(*a, **k):
        calls.append(1)
        return "QUESTIONS:\n1. more?" if len(calls) < 10 else "x"

    monkeypatch.setattr(llm, "ask", fake)
    Orchestrator(settings).create_spec(project, "login", ask_user=lambda _: "n", max_rounds=2)
    assert len(calls) == 3
