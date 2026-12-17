import builtins
import json
import re

import pytest

from devsquad import actions, cli, knowledge, llm, runner, stages
from devsquad.agents.instructor import Instructor, verify_citations
from devsquad.config import Settings
from devsquad.llm import LLMError
from devsquad.registry import Registry

SPEC = ("# Spec: Calc\n## Goal\nA simple calculator.\n## Requirements\n- Digits and operators\n"
        "## Acceptance Criteria\n- 7 + 3 shows 10\n")
PROPOSAL = ("RECOMMENDED STACK: plain HTML\n# Stack Proposal\n## Recommendation\nPlain HTML, CSS and JavaScript because it needs no server.\n"
            "## Toolchain\nNone\n## Risks and Unknowns\nUnverified: browser support\n## Reversibility\nEasy to change.\n")
ADR = "# ADR-001\n\n## Decision\nPlain HTML, CSS and JavaScript served by python http.server\n\n## Notes\nApproved recommendation.\n"
HTML = '<html><body>\n<input id="display">\n<button id="equals">=</button>\n<script src="script.js"></script>\n</body></html>\n'
JS = "function calculate(a, b) {\n  return a + b;\n}\ndocument.getElementById('equals').onclick = () => calculate(7, 3);\n"
RUN = "python3 -m http.server {port} --bind 127.0.0.1"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVSQUAD_WORKSPACE", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    reg = Registry(tmp_path)
    reg.create("Calc", "a web calculator")
    root = tmp_path / "calc"
    meta = root / ".devsquad"
    (meta / "spec.md").write_text(SPEC)
    (meta / "architecture").mkdir()
    (meta / "architecture" / "stack-proposal.md").write_text(PROPOSAL)
    (meta / "architecture" / "adr-001-stack.md").write_text(ADR)
    (meta / "reports").mkdir()
    (meta / "reports" / "qa-report.md").write_text("# QA report: calc\n\n## Verdict: PASS\n\n- PASS  Main page loads\n")
    (meta / "reports" / "security-report.md").write_text("# Security report\n\n## Verdict: PASS WITH WARNINGS\n\n- Missing CSP header\n")
    (root / "app" / "index.html").write_text(HTML)
    (root / "app" / "script.js").write_text(JS)
    runner.save_run_command(root, RUN)
    reg.set_status("calc", "qa_passed")
    settings = Settings(workspace=tmp_path, model="m")
    return reg, reg.get("calc"), Instructor(settings), root, settings


def feed(monkeypatch, *values):
    it = iter(values)
    monkeypatch.setattr(builtins, "input", lambda *a: next(it))


def labels(prompt):
    return re.findall(r"^\[([^\]]+:\d+-\d+)\]$", prompt, re.MULTILINE)


def scripted(monkeypatch, make_reply):
    prompts = []

    def ask(settings, system, prompt, max_tokens=None):
        prompts.append(prompt)
        return make_reply(prompt)

    monkeypatch.setattr(llm, "ask", ask)
    return prompts


def cite(prompt, fragment):
    return next(label for label in labels(prompt) if fragment in label)


# ------------------------------------------------------------------ knowledge
def test_chunks_cover_the_project_and_skip_junk(env):
    _, _, _, root, _ = env
    (root / "app" / "node_modules" / "lib").mkdir(parents=True)
    (root / "app" / "node_modules" / "lib" / "x.js").write_text("junk")
    (root / "app" / "package-lock.json").write_text("{}")
    (root / "app" / "huge.js").write_text("x\n" * 70_000)
    (root / "app" / "logo.png").write_bytes(b"\x89PNG")
    paths = {c.path for c in knowledge.collect_chunks(root)}
    assert {".devsquad/spec.md", ".devsquad/architecture/stack-proposal.md", ".devsquad/architecture/adr-001-stack.md",
            ".devsquad/reports/qa-report.md", ".devsquad/reports/security-report.md", "app/index.html", "app/script.js"} <= paths
    assert not any("node_modules" in p or "package-lock" in p or "huge" in p or "logo" in p for p in paths)


def test_chunks_have_real_line_numbers(env):
    _, _, _, root, _ = env
    long_file = "\n".join(f"line {i}" for i in range(1, 101))
    (root / "app" / "long.js").write_text(long_file)
    chunks = [c for c in knowledge.collect_chunks(root) if c.path == "app/long.js"]
    assert [(c.start, c.end) for c in chunks] == [(1, 40), (41, 80), (81, 100)]
    assert chunks[1].text.splitlines()[0] == "line 41"


def test_problems_and_history_are_searchable_sources(env):
    from devsquad import issues
    from devsquad.history import log_event

    _, _, _, root, _ = env
    issues.add(root, "The equals button does nothing")
    log_event(root, "qa", "qa_finished", "PASS")
    paths = {c.path: c.text for c in knowledge.collect_chunks(root)}
    assert "Problem #1 [open]: The equals button does nothing" in paths["problems-reported"]
    assert "qa: qa_finished PASS" in paths["history"]


@pytest.mark.parametrize("question,expected", [
    ("Why did we choose this stack?", "architecture/"),
    ("Did the QA test pass?", "qa-report"),
    ("Is the app secure?", "security-report"),
    ("Where is the equals button handled?", "app/"),
    ("What is the goal of the app?", "spec.md"),
])
def test_search_finds_the_right_file_first(env, question, expected):
    _, _, _, root, _ = env
    best = knowledge.search(knowledge.collect_chunks(root), question)[0]
    assert expected in best.path


def test_search_finds_the_runbook_for_how_to_run(env):
    _, _, instructor, root, _ = env
    (root / ".devsquad" / "docs").mkdir()
    (root / ".devsquad" / "docs" / "runbook.md").write_text("# Runbook\n## Start it\nRun devsquad and choose Run the app.\n")
    best = knowledge.search(knowledge.collect_chunks(root), "How do I start it and open it in the browser?")[0]
    assert best.path.endswith("runbook.md")


def test_search_matches_word_forms_and_respects_the_budget(env):
    _, _, _, root, _ = env
    chunks = knowledge.collect_chunks(root)
    assert knowledge.search(chunks, "which buttons exist")[0].path == "app/index.html"
    for i in range(30):
        (root / "app" / f"f{i}.js").write_text("calculator " * 150)
    chosen = knowledge.search(knowledge.collect_chunks(root), "calculator", limit_chars=3000)
    assert sum(len(c.text) for c in chosen) <= 3000


def test_search_with_no_match_falls_back_to_the_spec(env):
    _, _, _, root, _ = env
    chosen = knowledge.search(knowledge.collect_chunks(root), "xyzzy plugh")
    assert chosen and chosen[0].path == ".devsquad/spec.md"
    assert knowledge.search([], "anything") == []


def test_facts_are_computed_from_the_project(env):
    from devsquad import issues

    reg, project, _, root, _ = env
    issues.add(root, "one")
    issues.add(root, "two")
    issues.mark_fixed(root, [1])
    text = knowledge.facts(reg.get("calc"))
    for expected in ("App name: calc", "a web calculator", "Status: qa_passed", "python3 -m http.server {port}",
                     "free port that DevSquad picks", "Stack decision: Plain HTML, CSS and JavaScript served by python http.server",
                     "QA verdict: PASS", "Security verdict: PASS WITH WARNINGS", "Documentation: not written yet",
                     "1 open, 1 fixed", "app/index.html", "app/script.js"):
        assert expected in text
    runner.save_run_command(root, "node index.js", 3000)
    assert "always on port 3000" in knowledge.facts(reg.get("calc"))
    stages.set_result(root, "docs", "done")
    assert "Documentation: written" in knowledge.facts(reg.get("calc"))


def test_helpers_for_missing_files(tmp_path):
    assert knowledge.verdict_of(tmp_path / "none.md") == "not run yet"
    assert knowledge.stack_decision(tmp_path) == "not decided yet"
    assert knowledge.md_section("# T\n## A\nbody\n## B\nother\n", "A") == "body"
    assert knowledge.md_section("# T\n", "A") == ""


# ------------------------------------------------------------------ citations
def test_verify_citations():
    chunks = [knowledge.Chunk("app/index.html", 1, 40, "x"), knowledge.Chunk("spec.md", 1, 7, "y")]
    text = "Uses a button [app/index.html:5-9], a library [app/redis.js:1-3], and a goal [spec.md:3]. Range [spec.md:20-30]."
    cleaned, sources, removed = verify_citations(text, chunks)
    assert sources == ["app/index.html:5-9", "spec.md:3"] and removed == 2
    assert "a library" in cleaned and "redis" not in cleaned and "[spec.md:20-30]" not in cleaned
    assert verify_citations("see [app/index.html:30-60]", chunks)[1] == ["app/index.html:30-60"]  # overlaps the excerpt


# ------------------------------------------------------------------ answering
def test_answer_with_verified_sources_is_saved(env, monkeypatch):
    reg, project, instructor, root, _ = env
    prompts = scripted(monkeypatch, lambda p: f"It is a simple calculator [{cite(p, 'spec.md')}].")
    answer = instructor.ask(project, "What is this app for?")
    assert answer.found and answer.notes == [] and answer.sources == [cite(prompts[0], "spec.md")]
    assert "FACTS" in prompts[0] and "FILE EXCERPTS" in prompts[0] and "QUESTION: What is this app for?" in prompts[0]
    assert "Status: qa_passed" in prompts[0]
    saved = [json.loads(line) for line in (root / ".devsquad" / "instructor" / "chat.jsonl").read_text().splitlines()]
    assert saved[0]["question"] == "What is this app for?" and saved[0]["sources"] == answer.sources


def test_the_decision_record_is_given_for_why_questions(env, monkeypatch):
    _, project, instructor, _, _ = env
    prompts = scripted(monkeypatch, lambda p: "Because it needs no server.")
    instructor.ask(project, "Why did we choose this stack?")
    assert "python http.server" in prompts[0] and "Plain HTML, CSS and JavaScript because it needs no server" in prompts[0]


def test_invented_references_are_removed_with_a_note(env, monkeypatch):
    _, project, instructor, _, _ = env
    scripted(monkeypatch, lambda p: f"It stores data in Redis [app/redis.conf:1-5] and is a calculator [{cite(p, 'spec.md')}].")
    answer = instructor.ask(project, "What does it store?")
    assert "redis.conf" not in answer.text and len(answer.sources) == 1
    assert any("1 reference(s) were removed" in n for n in answer.notes)


def test_unsourced_answers_are_flagged(env, monkeypatch):
    _, project, instructor, _, _ = env
    scripted(monkeypatch, lambda p: "It is a calculator.")
    assert any("No source could be verified" in n for n in instructor.ask(project, "What is it?").notes)


def test_facts_can_be_cited(env, monkeypatch):
    _, project, instructor, _, _ = env
    scripted(monkeypatch, lambda p: "The app is at status qa_passed [facts].")
    answer = instructor.ask(project, "Where does the app stand?")
    assert answer.text.endswith("[facts].") and answer.notes == [] and answer.sources == []


def test_not_found_is_passed_through(env, monkeypatch):
    _, project, instructor, _, _ = env
    scripted(monkeypatch, lambda p: "NOT FOUND IN THE PROJECT FILES. Nothing says where it is hosted.")
    answer = instructor.ask(project, "Where is it hosted?")
    assert not answer.found and answer.notes == []


def test_conversation_history_is_included(env, monkeypatch):
    _, project, instructor, _, _ = env
    prompts = scripted(monkeypatch, lambda p: "ok")
    instructor.ask(project, "And how do I stop it?", history=[("How do I run it?", "Choose Run the app.")])
    assert "CONVERSATION SO FAR" in prompts[0] and "Q: How do I run it?" in prompts[0] and "A: Choose Run the app." in prompts[0]


def test_when_the_model_is_down_the_instructor_still_shows_the_files(env, monkeypatch):
    _, project, instructor, root, _ = env

    def down(*a, **k):
        raise LLMError("Cannot reach Ollama")

    monkeypatch.setattr(llm, "ask", down)
    answer = instructor.ask(project, "What is the goal of the app?")
    assert answer.text.startswith("I could not reach the language model") and "A simple calculator." in answer.text
    assert answer.notes == ["Cannot reach Ollama"] and answer.sources
    assert (root / ".devsquad" / "instructor" / "chat.jsonl").is_file()


# --------------------------------------------------------------- documentation
def doc_reply(prompt):
    return f"Open the page and press the buttons [{cite(prompt, 'app/index.html')}]."


def test_write_docs_creates_four_documents(env, monkeypatch):
    reg, project, instructor, root, _ = env
    scripted(monkeypatch, doc_reply)
    paths = instructor.write_docs(project, reg)
    docs = root / ".devsquad" / "docs"
    assert sorted(p.name for p in paths) == ["architecture.md", "overview.md", "runbook.md", "user-guide.md"]
    overview = (docs / "overview.md").read_text()
    for expected in ("# calc", "a web calculator", "Status: qa_passed", "- index.html (", "- script.js (",
                     "QA verdict: PASS", str(root / "app")):
        assert expected in overview
    runbook = (docs / "runbook.md").read_text()
    for expected in ("PORT=5000 python3 -m http.server 5000 --bind 127.0.0.1", "$env:PORT=5000;", "set PORT=5000 &&",
                     "http://localhost:5000", "app.log", "Open an app", "address already in use"):
        assert expected in runbook
    arch = (docs / "architecture.md").read_text()
    for expected in ("Plain HTML, CSS and JavaScript served by python http.server", "Recommendation (from the architect's proposal)",
                     "Reversibility", "How the code fits together", "Sources: app/index.html:"):
        assert expected in arch
    guide = (docs / "user-guide.md").read_text()
    assert "Open the page and press the buttons" in guide and "Sources:" in guide
    assert "Written by the DevSquad instructor" in guide
    assert stages.load(root)["docs"] == "done"
    assert "docs_written" in (root / ".devsquad" / "history.jsonl").read_text()


def test_runbook_uses_the_fixed_port(env, monkeypatch):
    reg, project, instructor, root, _ = env
    runner.save_run_command(root, "node index.js", 3000)
    scripted(monkeypatch, doc_reply)
    instructor.write_docs(project, reg)
    runbook = (root / ".devsquad" / "docs" / "runbook.md").read_text()
    assert "always uses port 3000" in runbook and "PORT=3000 node index.js" in runbook


def test_docs_still_get_written_when_the_model_is_down(env, monkeypatch):
    reg, project, instructor, root, _ = env

    def down(*a, **k):
        raise LLMError("Cannot reach Ollama")

    monkeypatch.setattr(llm, "ask", down)
    instructor.write_docs(project, reg)
    docs = root / ".devsquad" / "docs"
    guide = (docs / "user-guide.md").read_text()
    assert "could not write this guide" in guide and "A simple calculator." in guide and "Digits and operators" in guide
    assert "could not write this section" in (docs / "architecture.md").read_text()
    assert "PORT=5000" in (docs / "runbook.md").read_text()  # the factual parts do not need the model
    assert stages.load(root)["docs"] == "done"


def test_docs_for_an_app_that_is_not_built_yet(tmp_path, monkeypatch):
    reg = Registry(tmp_path)
    project = reg.create("Empty", "nothing yet")
    monkeypatch.setattr(llm, "ask", lambda *a, **k: "NOT FOUND IN THE PROJECT FILES. Nothing is built.")
    Instructor(Settings(workspace=tmp_path, model="m")).write_docs(project, reg)
    docs = tmp_path / "empty" / ".devsquad" / "docs"
    assert "(no files yet)" in (docs / "overview.md").read_text()
    assert "No run command is saved yet" in (docs / "runbook.md").read_text()
    assert "No stack has been approved yet" in (docs / "architecture.md").read_text()


# ---------------------------------------------------------------- menus
def test_ask_instructor_loop(env, monkeypatch, capsys):
    reg, project, _, _, settings = env
    seen = []

    def fake_ask(self, project, question, history=None):
        seen.append((question, list(history or [])))
        return actions.Instructor.__mro__[0] and __import__("devsquad.agents.instructor", fromlist=["Answer"]).Answer(
            f"Answer to {question}", ["app/index.html:1-5"], True, ["a note"])

    monkeypatch.setattr(actions.Instructor, "ask", fake_ask)
    feed(monkeypatch, "What does it do?", "How do I run it?", "")
    actions.ask_instructor(reg, settings, project)
    out = capsys.readouterr().out
    assert "Answer to What does it do?" in out and "Sources: app/index.html:1-5" in out and "(a note)" in out
    assert seen[0] == ("What does it do?", []) and seen[1][1] == [("What does it do?", "Answer to What does it do?")]
    feed(monkeypatch, "")
    actions.ask_instructor(reg, settings, project)  # an empty first question ends the session
    assert len(seen) == 2


def test_instructor_menu_and_docs_flow(env, monkeypatch, capsys):
    reg, _, _, root, settings = env
    scripted(monkeypatch, lambda p: "NOT FOUND IN THE PROJECT FILES. Nothing there.")
    feed(monkeypatch, "2", "1", "", "9", "3")  # write docs, ask (empty question), invalid choice, back
    cli.instructor_menu(reg, settings, "calc")
    out = capsys.readouterr().out
    assert "documentation: not written yet" in out and "documentation: written" in out and "Documentation written:" in out
    assert "Pick 1-3." in out and "overview.md" in out and "runbook.md" in out


def test_docs_are_listed_among_the_documents(env, monkeypatch, capsys):
    reg, project, instructor, root, _ = env
    scripted(monkeypatch, lambda p: "NOT FOUND IN THE PROJECT FILES. Nothing.")
    instructor.write_docs(project, reg)
    feed(monkeypatch, "0")
    actions.view_documents(project)
    out = capsys.readouterr().out
    assert "Documentation: overview" in out and "Documentation: runbook" in out and "Security report" in out


def test_app_screen_offers_the_instructor_and_docs_step(env, monkeypatch, capsys):
    reg, _, _, root, settings = env
    stages.set_result(root, "security", "passed")
    feed(monkeypatch, "7")
    cli.app_screen(reg, settings, "calc")
    out = capsys.readouterr().out
    assert "3) Ask the instructor" in out and "Continue: Write the documentation (instructor)" in out
    assert "docs [ ]" in out


def test_write_docs_action_prints_the_paths(env, monkeypatch, capsys):
    reg, project, _, root, settings = env
    scripted(monkeypatch, lambda p: "NOT FOUND IN THE PROJECT FILES. Nothing.")
    actions.write_docs(reg, settings, project)
    out = capsys.readouterr().out
    assert "Documentation written:" in out and str(root / ".devsquad" / "docs" / "overview.md") in out


def test_the_spec_is_always_part_of_the_context(env):
    _, _, _, root, _ = env
    chosen = knowledge.search(knowledge.collect_chunks(root), "Where is the equals button handled?")
    assert any(c.path == ".devsquad/spec.md" for c in chosen)
