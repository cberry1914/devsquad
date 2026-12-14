from devsquad import llm
from devsquad.agents.architect import Architect
from devsquad.config import Settings
from devsquad.registry import Registry

PROPOSAL = "RECOMMENDED STACK: Python + tkinter, no storage, runs locally\n# Stack Proposal: Calc"


def setup(tmp_path, monkeypatch):
    reg = Registry(tmp_path)
    project = reg.create("Calc", "calculator")
    (tmp_path / "calc" / ".devsquad" / "spec.md").write_text("# Spec: Calc\n")
    monkeypatch.setattr(llm, "ask", lambda *a, **k: PROPOSAL)
    return reg, project, Architect(Settings(workspace=tmp_path, model="x"))


def inputs(*values):
    it = iter(values)
    return lambda _="": next(it)


def test_recommended_parse():
    assert Architect.recommended(PROPOSAL) == "Python + tkinter, no storage, runs locally"


def test_approve_writes_adr(tmp_path, monkeypatch):
    reg, project, arch = setup(tmp_path, monkeypatch)
    adr = arch.run_gate(project, reg, ask_user=inputs("1"))
    assert "Python + tkinter" in adr.read_text()
    assert reg.get("calc").status == "stack_approved"


def test_question_is_saved_in_adr(tmp_path, monkeypatch):
    reg, project, arch = setup(tmp_path, monkeypatch)
    adr = arch.run_gate(project, reg, ask_user=inputs("3", "Why not Flask?", "1"))
    assert "Why not Flask?" in adr.read_text()


def test_defer_keeps_pending(tmp_path, monkeypatch):
    reg, project, arch = setup(tmp_path, monkeypatch)
    assert arch.run_gate(project, reg, ask_user=inputs("5")) is None
    assert reg.get("calc").status == "stack_pending"


def test_override_needs_confirmation(tmp_path, monkeypatch):
    reg, project, arch = setup(tmp_path, monkeypatch)
    adr = arch.run_gate(project, reg, ask_user=inputs("2", "Rust + egui", "n", "2", "Rust + egui", "y"))
    assert "Rust + egui" in adr.read_text()


def test_revision_cap(tmp_path, monkeypatch):
    reg, project, arch = setup(tmp_path, monkeypatch)
    answers = inputs("4", "a", "4", "b", "4", "c", "4", "d", "5")
    arch.run_gate(project, reg, ask_user=answers, max_revisions=3)
