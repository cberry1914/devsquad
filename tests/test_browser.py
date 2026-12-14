import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from devsquad import actions, browser, llm, runner, tools
from devsquad.agents.qa import QA
from devsquad.config import Settings
from devsquad.registry import Registry

PY = f'"{sys.executable}"'
SERVE = f"{PY} -m http.server {{port}} --bind 127.0.0.1"
FENCE = "```"


def real_tools():
    """A folder with jsdom installed, if there is one. The integration tests are skipped without it."""
    for candidate in (os.environ.get("DEVSQUAD_TEST_TOOLS"), "workspace/.tools"):
        if candidate and browser.jsdom_ready(Path(candidate)):
            return Path(candidate)
    return None


needs_jsdom = pytest.mark.skipif(real_tools() is None, reason="jsdom is not installed (Tools and settings > Set up browser testing)")

BUTTONS = ["7", "8", "3", "+", "×", "=", "c"]


# ---------------------------------------------------------------- scenarios
def test_parse_scenarios_accepts_aliases_and_spaces():
    text = ("SCENARIO: seven plus three\nCLICK: 7, +, 3, =\nEXPECT: 10\n\n"
            "SCENARIO: times\nCLICK: 7 x 3 =\nEXPECT: 21\n\n"
            "SCENARIO: words\nCLICK: 7, plus, 3, equals\nEXPECT: 10")
    scenarios, discarded = browser.parse_scenarios(text, BUTTONS, [])
    assert discarded == 0 and [s["name"] for s in scenarios] == ["seven plus three", "times", "words"]
    assert scenarios[0]["steps"] == [{"click": "7"}, {"click": "+"}, {"click": "3"}, {"click": "="}]
    assert [s["click"] for s in scenarios[1]["steps"]] == ["7", "x", "3", "="]  # "x" is an alias of ×
    assert scenarios[2]["expect"] == "10"


def test_parse_scenarios_discards_invented_buttons_and_incomplete_blocks():
    text = ("SCENARIO: uses a button that is not there\nCLICK: 7, sqrt, =\nEXPECT: 3\n\n"
            "SCENARIO: no expectation\nCLICK: 7\n\n"
            "SCENARIO: nothing to do\nEXPECT: 5\n\n"
            "SCENARIO: fine\nCLICK: 7\nEXPECT: 7")
    scenarios, discarded = browser.parse_scenarios(text, BUTTONS, [])
    assert [s["name"] for s in scenarios] == ["fine"] and discarded == 3


def test_parse_scenarios_with_fields():
    text = "SCENARIO: add a task\nTYPE: new task = Buy milk\nCLICK: add\nEXPECT: Buy milk"
    scenarios, _ = browser.parse_scenarios(text, ["add"], ["new-task", "new task"])
    assert scenarios[0]["steps"] == [{"field": "new task", "text": "Buy milk"}, {"click": "add"}]
    unknown, discarded = browser.parse_scenarios(text, ["add"], ["email"])
    assert unknown == [] and discarded == 1


def test_parse_scenarios_is_capped():
    text = "\n\n".join(f"SCENARIO: s{i}\nCLICK: 7\nEXPECT: 7" for i in range(20))
    assert len(browser.parse_scenarios(text, ["7"], [])[0]) == browser.MAX_SCENARIOS


def test_describe_and_is_dead():
    healthy = {"clickables": 5, "changed": 3, "loadErrors": [], "clickErrors": []}
    assert not browser.is_dead(healthy) and browser.describe(healthy) == []
    dead = {"clickables": 16, "changed": 0, "loadErrors": [], "clickErrors": []}
    assert browser.is_dead(dead) and "changes nothing" in browser.describe(dead)[0]
    assert not browser.is_dead({"clickables": 2, "changed": 0})  # too few buttons to judge
    broken = {"clickables": 4, "changed": 1, "loadErrors": ["Uncaught [ReferenceError: x is not defined] (a.js:3)"],
              "clickErrors": ['clicking "=": TypeError: nope']}
    lines = browser.describe(broken)
    assert "JavaScript error when the page loads" in lines[0] and "a.js:3" in lines[0]
    assert lines[1].startswith('JavaScript error when clicking "="')


def test_scenario_rows():
    rows = browser.scenario_rows([
        {"name": "adds", "expect": "10", "ok": True, "got": ["10"]},
        {"name": "wrong", "expect": "10", "ok": False, "got": ["7"], "error": None},
        {"name": "missing", "expect": "10", "ok": False, "got": [], "error": 'no button labeled "+"'},
    ])
    assert [r["status"] for r in rows] == ["pass", "fail", "fail"]
    assert "expected '10', but the page showed: 7" in rows[1]["message"]
    assert 'no button labeled "+"' in rows[2]["message"] and rows[0]["doc"] == "[browser] adds"


# -------------------------------------------------------------------- setup
def test_offer_setup_when_ready_does_not_ask(tmp_path, monkeypatch):
    monkeypatch.setattr(browser, "jsdom_ready", lambda t: True)
    assert browser.offer_setup(tmp_path, ask=lambda _: pytest.fail("must not ask")) is True


def test_offer_setup_yes_no_and_remembered_decline(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(browser.shutil, "which", lambda c: "/usr/bin/" + c)
    installs = []
    monkeypatch.setattr(browser, "install_jsdom", lambda t: installs.append(t) or (True, "Browser testing is ready."))
    assert browser.offer_setup(tmp_path, ask=lambda _: "y") is True and installs == [tmp_path]
    assert browser.offer_setup(tmp_path / "other", ask=lambda _: "n") is False
    assert (tmp_path / "other" / "browser-declined").exists()
    # a remembered "no" is not asked again
    assert browser.offer_setup(tmp_path / "other", ask=lambda _: pytest.fail("must not ask again")) is False


def test_offer_setup_without_node_stays_quiet(tmp_path, monkeypatch):
    monkeypatch.setattr(browser.shutil, "which", lambda c: None)
    assert browser.offer_setup(tmp_path, ask=lambda _: pytest.fail("must not ask")) is False


def test_install_jsdom_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(browser.shutil, "which", lambda c: None)
    ok, message = browser.install_jsdom(tmp_path)
    assert not ok and "Node.js" in message
    monkeypatch.setattr(browser.shutil, "which", lambda c: "/usr/bin/" + c)
    monkeypatch.setattr(browser, "_run", lambda cmd, cwd, timeout: (1, "npm ERR! network"))
    ok, message = browser.install_jsdom(tmp_path)
    assert not ok and "npm ERR! network" in message and (tmp_path / "package.json").is_file()

    def fake_install(cmd, cwd, timeout):
        assert f"jsdom@{browser.JSDOM_VERSION}" in cmd
        (cwd / "node_modules" / "jsdom").mkdir(parents=True)
        (cwd / "node_modules" / "jsdom" / "package.json").write_text("{}")
        return 0, ""

    monkeypatch.setattr(browser, "_run", fake_install)
    (tmp_path / "browser-declined").write_text("declined")
    ok, _ = browser.install_jsdom(tmp_path)
    assert ok and browser.jsdom_ready(tmp_path) and not (tmp_path / "browser-declined").exists()


def test_probe_failure_modes(tmp_path, monkeypatch):
    monkeypatch.setattr(browser.shutil, "which", lambda c: None)
    assert "Node.js was not found" in browser.probe("http://x", tmp_path)["fatal"]
    monkeypatch.setattr(browser.shutil, "which", lambda c: "/usr/bin/node")

    def crash(*a, **k):
        return subprocess.CompletedProcess(a, 1, stdout="", stderr="Error: Cannot find module 'jsdom'")

    monkeypatch.setattr(browser.subprocess, "run", crash)
    assert "Cannot find module" in browser.probe("http://x", tmp_path)["fatal"]

    def timeout(*a, **k):
        raise subprocess.TimeoutExpired("node", 1)

    monkeypatch.setattr(browser.subprocess, "run", timeout)
    assert "did not finish" in browser.probe("http://x", tmp_path)["fatal"]
    monkeypatch.setattr(browser.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="PROBE_JSON:{bad", stderr=""))
    assert "crashed" in browser.probe("http://x", tmp_path)["fatal"]


def test_machine_report_and_menu_setup(tmp_path, monkeypatch, capsys):
    settings = Settings(workspace=tmp_path, model="m")
    monkeypatch.setattr(tools, "_ollama_state", lambda s: (True, "running"))
    monkeypatch.setattr(browser, "jsdom_ready", lambda t: False)
    rows = {name: (status, detail) for status, name, detail in tools.machine_report(settings)}
    assert rows["Browser testing (jsdom)"][0] == "note" and "Set up browser testing" in rows["Browser testing (jsdom)"][1]
    monkeypatch.setattr(browser, "install_jsdom", lambda t: (True, "Browser testing is ready (jsdom installed)."))
    (tmp_path / ".tools").mkdir()
    (tmp_path / ".tools" / "browser-declined").write_text("x")
    tools.setup_browser(settings)
    assert "ready" in capsys.readouterr().out and not (tmp_path / ".tools" / "browser-declined").exists()
    monkeypatch.setattr(browser, "jsdom_ready", lambda t: True)
    tools.setup_browser(settings)
    assert "already set up" in capsys.readouterr().out


# ------------------------------------------------------- real jsdom checks
CALC = """<html><body><input id="display" value="0" readonly>
<button>7</button><button>8</button><button>3</button><button>+</button><button>×</button><button>=</button><button>C</button>
<script>
let left = "", op = "", typed = "";
const d = document.getElementById("display");
document.querySelectorAll("button").forEach((b) => b.addEventListener("click", () => {
  const t = b.textContent;
  if (t === "C") { left = op = typed = ""; d.value = "0"; }
  else if (t === "+" || t === "\\u00d7") { left = typed; op = t; typed = ""; }
  else if (t === "=") { d.value = String(op === "+" ? Number(left) + Number(typed) : Number(left) * Number(typed)); }
  else { typed += t; d.value = typed; }
}));
</script></body></html>"""
DEAD = '<html><body><input id="display" value="0"><button>7</button><button>3</button><button>+</button><button>=</button></body></html>'
BROKEN = '<html><body><button>7</button><script src="calculator.js"></script><script>undefinedFunction();</script></body></html>'
THROWS = '<html><body><button>1</button><button>2</button><button>3</button><script>document.querySelectorAll("button").forEach(b => b.onclick = () => { throw new Error("boom"); });</script></body></html>'
TODO = """<html><body><input id="new-task" placeholder="New task"><button id="add">Add</button><ul id="list"></ul>
<script>document.getElementById("add").addEventListener("click", () => {
  const li = document.createElement("li"); li.textContent = document.getElementById("new-task").value;
  document.getElementById("list").appendChild(li); });</script></body></html>"""


@pytest.fixture
def page_server(tmp_path):
    handler = lambda *a, **k: http.server.SimpleHTTPRequestHandler(*a, directory=str(tmp_path), **k)  # noqa: E731
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.RequestHandlerClass.log_message = lambda *a: None
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def url(name, html):
        (tmp_path / name).write_text(html, encoding="utf-8")
        return f"http://127.0.0.1:{server.server_port}/{name}"

    yield url
    server.shutdown()
    server.server_close()


def scenario(name, clicks, expect):
    return {"name": name, "steps": [{"click": c} for c in clicks], "expect": expect}


@needs_jsdom
def test_working_calculator(page_server):
    result = browser.probe(page_server("calc.html", CALC), real_tools(), scenarios=[
        scenario("seven plus three", ["7", "+", "3", "="], "10"),
        scenario("times uses an alias", ["8", "*", "3", "="], "24"),  # "*" finds the × button
        scenario("wrong on purpose", ["7"], "99"),
    ])
    assert result["loadErrors"] == [] and result["clickErrors"] == [] and not browser.is_dead(result)
    assert result["changed"] > 0 and "7" in result["buttons"] and "display" in result["fields"]
    ok = [s["ok"] for s in result["scenarios"]]
    assert ok == [True, True, False] and result["scenarios"][2]["got"] == ["7"]


@needs_jsdom
def test_dead_calculator_is_detected(page_server):
    result = browser.probe(page_server("dead.html", DEAD), real_tools(), scenarios=[scenario("add", ["7", "+", "3", "="], "10")])
    assert browser.is_dead(result) and result["clickables"] == 4 and result["changed"] == 0
    assert result["scenarios"][0]["ok"] is False and result["scenarios"][0]["got"] == ["0"]


@needs_jsdom
def test_script_errors_and_missing_script_are_reported(page_server):
    result = browser.probe(page_server("broken.html", BROKEN), real_tools())
    joined = " | ".join(result["loadErrors"])
    assert "Could not load script" in joined and "calculator.js" in joined
    assert "ReferenceError: undefinedFunction is not defined" in joined and "broken.html:1" in joined


@needs_jsdom
def test_errors_thrown_by_click_handlers_are_reported(page_server):
    result = browser.probe(page_server("throws.html", THROWS), real_tools())
    assert result["clickErrors"] and "boom" in result["clickErrors"][0]


@needs_jsdom
def test_typing_into_fields(page_server):
    steps = [{"field": "new task", "text": "Buy milk"}, {"click": "add"}]
    result = browser.probe(page_server("todo.html", TODO), real_tools(), explore=False,
                           scenarios=[{"name": "add", "steps": steps, "expect": "Buy milk"},
                                      {"name": "missing field", "steps": [{"field": "email", "text": "x"}], "expect": "x"}])
    assert result["scenarios"][0]["ok"] is True
    assert "no field named" in result["scenarios"][1]["error"]


# ------------------------------------------------------- QA with the browser
def make_app(tmp_path, html="<html><body><button>7</button><button>+</button><button>=</button></body></html>"):
    reg = Registry(tmp_path)
    project = reg.create("Calc", "calculator")
    (tmp_path / "calc" / ".devsquad" / "spec.md").write_text("# Spec: Calc\n## Acceptance Criteria\n- 7 + 3 shows 10\n")
    (tmp_path / "calc" / "app" / "index.html").write_text(html)
    runner.save_run_command(tmp_path / "calc", SERVE)
    reg.set_status("calc", "built")
    qa = QA(Settings(workspace=tmp_path, model="x"))
    qa.stress_total, qa.startup_timeout = 8, 20
    return reg, project, qa


GOOD_HTTP_TEST = ('import os, unittest, urllib.request\n\n\nclass T(unittest.TestCase):\n    def test_x(self):\n'
                  '        """The page shows buttons."""\n        body = urllib.request.urlopen(os.environ["APP_URL"], timeout=5).read().decode()\n'
                  '        self.assertIn("<button", body)\n')
HTTP_REPLY = f"FILE: qa/test_acceptance.py\n{FENCE}python\n{GOOD_HTTP_TEST}\n{FENCE}\n"
SCENARIO_REPLY = "SCENARIO: seven plus three\nCLICK: 7, +, 3, =\nEXPECT: 10\n"


def healthy(**changes):
    result = {"title": "", "loadErrors": [], "clickables": 5, "changed": 3, "clickErrors": [],
              "buttons": ["7", "3", "+", "="], "fields": ["display"], "scenarios": []}
    result.update(changes)
    return result


def fake_browser(monkeypatch, explore_result, scenario_results=None):
    monkeypatch.setattr(browser, "jsdom_ready", lambda tools: True)
    calls = []

    def fake_probe(url, tools, scenarios=None, explore=True, timeout=None):
        calls.append((explore, scenarios))
        if explore:
            return explore_result
        return {"scenarios": scenario_results if scenario_results is not None else []}

    monkeypatch.setattr(browser, "probe", fake_probe)
    return calls


def scripted_llm(monkeypatch, *replies):
    seen, it = [], iter(replies)

    def ask(settings, system, prompt, max_tokens=None):
        seen.append(prompt)
        return next(it)

    monkeypatch.setattr(llm, "ask", ask)
    return seen


def test_dead_page_fails_qa_and_skips_scenarios(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path)
    calls = fake_browser(monkeypatch, healthy(changed=0, clickables=16))
    scripted_llm(monkeypatch, HTTP_REPLY)  # only the HTTP tests are written, not browser scenarios
    result = qa.test_app(project, reg)
    assert result.verdict == "FAIL" and len(calls) == 1
    assert any("Buttons respond to clicks" in f and "0 of 16 clicks" in f and "The buttons do nothing" in f for f in result.findings)
    assert "Browser scenarios were skipped" in result.text


def test_script_errors_fail_qa(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path)
    fake_browser(monkeypatch, healthy(loadErrors=["Uncaught [ReferenceError: add is not defined] (script.js:4)"]))
    scripted_llm(monkeypatch, HTTP_REPLY)
    result = qa.test_app(project, reg)
    assert result.verdict == "FAIL" and any("script.js:4" in f for f in result.findings)


def test_click_errors_fail_qa(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path)
    fake_browser(monkeypatch, healthy(clickErrors=['clicking "=": TypeError: x is not a function']))
    scripted_llm(monkeypatch, HTTP_REPLY)
    assert qa.test_app(project, reg).verdict == "FAIL"


def test_scenarios_pass_and_fail_are_reported(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path)
    outcomes = [{"name": "seven plus three", "expect": "10", "ok": False, "got": ["7"], "error": None}]
    calls = fake_browser(monkeypatch, healthy(), outcomes)
    seen = scripted_llm(monkeypatch, SCENARIO_REPLY, HTTP_REPLY)
    result = qa.test_app(project, reg)
    assert "BUTTONS: 7, 3, +, =" in seen[0] and "FIELDS: display" in seen[0]
    assert calls[1][0] is False and calls[1][1][0]["name"] == "seven plus three"
    assert result.verdict == "FAIL"
    assert any("[browser] seven plus three" in f and "expected '10', but the page showed: 7" in f for f in result.findings)
    assert (tmp_path / "calc" / "qa" / "browser_scenarios.json").is_file()


def test_passing_scenarios_give_a_pass(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path)
    fake_browser(monkeypatch, healthy(), [{"name": "seven plus three", "expect": "10", "ok": True, "got": ["10"], "error": None}])
    scripted_llm(monkeypatch, SCENARIO_REPLY, HTTP_REPLY)
    result = qa.test_app(project, reg)
    assert result.verdict == "PASS" and "PASS  [browser] seven plus three" in result.text


def test_regression_reuses_saved_scenarios_without_the_llm(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path)
    outcomes = [{"name": "seven plus three", "expect": "10", "ok": True, "got": ["10"], "error": None}]
    fake_browser(monkeypatch, healthy(), outcomes)
    scripted_llm(monkeypatch, SCENARIO_REPLY, HTTP_REPLY)
    qa.test_app(project, reg)
    monkeypatch.setattr(llm, "ask", lambda *a, **k: pytest.fail("the LLM must not be called"))
    result = qa.test_app(project, reg, regenerate=False)
    assert "Ran the saved browser scenarios" in result.text and "[browser] seven plus three" in result.text


def test_invented_buttons_are_discarded_with_a_note(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path)
    fake_browser(monkeypatch, healthy())
    scripted_llm(monkeypatch, "SCENARIO: root\nCLICK: 7, sqrt, =\nEXPECT: 3\n", HTTP_REPLY)
    result = qa.test_app(project, reg)
    assert "discarded because they used buttons or fields the page does not have" in result.text
    assert "No valid browser scenarios" in result.text


def test_without_jsdom_qa_says_so(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path)
    monkeypatch.setattr(browser, "jsdom_ready", lambda tools: False)
    scripted_llm(monkeypatch, HTTP_REPLY)
    result = qa.test_app(project, reg)
    assert result.verdict == "PASS WITH GAPS" and "browser testing is not set up" in result.text


def test_browser_that_cannot_run_is_a_note_not_a_failure(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path)
    fake_browser(monkeypatch, {"fatal": "the browser test crashed: boom"})
    scripted_llm(monkeypatch, HTTP_REPLY)
    result = qa.test_app(project, reg)
    assert result.verdict == "PASS WITH GAPS" and "The browser test could not run" in result.text


@needs_jsdom
def test_qa_catches_a_dead_calculator_for_real(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path, html=DEAD)
    qa.settings = Settings(workspace=tmp_path, model="x")
    tools_dir = real_tools()
    monkeypatch.setattr(browser, "tools_dir", lambda workspace: tools_dir)
    scripted_llm(monkeypatch, HTTP_REPLY)
    result = qa.test_app(project, reg)
    assert result.verdict == "FAIL" and any("The buttons do nothing" in f for f in result.findings)


@needs_jsdom
def test_qa_passes_a_working_calculator_for_real(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path, html=CALC)
    tools_dir = real_tools()
    monkeypatch.setattr(browser, "tools_dir", lambda workspace: tools_dir)
    scripted_llm(monkeypatch, "SCENARIO: add\nCLICK: 7, +, 3, =\nEXPECT: 10\n\nSCENARIO: times\nCLICK: 8, ×, 3, =\nEXPECT: 24\n", HTTP_REPLY)
    result = qa.test_app(project, reg)
    assert result.verdict == "PASS" and "[browser] add" in result.text and "[browser] times" in result.text


# -------------------------------------------------- evidence for the developer
def test_evidence_describes_problems_or_reassures(tmp_path, monkeypatch):
    reg = Registry(tmp_path)
    project = reg.create("Calc", "c")
    (tmp_path / "calc" / "app" / "index.html").write_text("<html>ok</html>")
    runner.save_run_command(tmp_path / "calc", SERVE)
    assert browser.evidence(project, tmp_path / "no-tools") == ""  # jsdom missing: nothing to say
    monkeypatch.setattr(browser, "jsdom_ready", lambda t: True)
    monkeypatch.setattr(browser, "probe", lambda url, tools, **k: healthy(changed=0, clickables=9))
    text = browser.evidence(project, tmp_path)
    assert text.startswith("Automatic browser check") and "changes nothing" in text
    monkeypatch.setattr(browser, "probe", lambda url, tools, **k: healthy())
    assert "probably in the app's logic" in browser.evidence(project, tmp_path)
    monkeypatch.setattr(browser, "probe", lambda url, tools, **k: {"fatal": "x"})
    assert browser.evidence(project, tmp_path) == ""


# ------------------------------------------------- pointing at the code
CALC_JS = """let expr = "";
const d = document.getElementById("d");
document.querySelectorAll("button").forEach(function (b) {
  b.addEventListener("click", function () {
    const t = b.textContent;
    if (t === "=") {
      const parts = window.parts;
      d.value = parts.substr(0, 2);
    } else {
      expr += t;
      d.value = expr;
    }
  });
});
"""
ERR_HTML = '<html><body><input id="d" value="0"><button>7</button><button>3</button><button>+</button><button>=</button><script src="calc.js"></script></body></html>'


def test_source_context_uses_the_location_in_the_message(tmp_path):
    (tmp_path / "calc.js").write_text(CALC_JS)
    message = "clicking \"=\": Uncaught [TypeError: Cannot read properties of undefined (reading 'substr')] (calc.js:8)"
    assert browser.source_context(message, tmp_path) == ["calc.js:8: d.value = parts.substr(0, 2);"]


def test_source_context_guesses_when_there_is_no_location(tmp_path):
    (tmp_path / "calc.js").write_text(CALC_JS)
    (tmp_path / "index.html").write_text("<script>\n  // old code used .substr(1)\n  var s = text.substr(2);\n</script>\n")
    (tmp_path / "node_modules" / "lib").mkdir(parents=True)
    (tmp_path / "node_modules" / "lib" / "x.js").write_text("a.substr(1)")
    found = browser.source_context("Uncaught [TypeError: Cannot read properties of undefined (reading 'substr')]", tmp_path)
    assert found == ["calc.js:8: d.value = parts.substr(0, 2);", "index.html:3: var s = text.substr(2);"]  # comments and node_modules are skipped
    assert browser.source_context("Uncaught [ReferenceError: total is not defined]", tmp_path) == []
    (tmp_path / "calc.js").write_text("show(total);\n")
    assert browser.source_context("Uncaught [ReferenceError: total is not defined]", tmp_path) == ["calc.js:1: show(total);"]
    assert browser.source_context("Uncaught [TypeError: render is not a function]", tmp_path) == []
    assert browser.source_context("something unrelated happened", tmp_path) == []


def test_source_context_ignores_paths_outside_the_app(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    (tmp_path / "secret.js").write_text("top secret line")
    assert browser.source_context("boom (../secret.js:1)", app) == []


def test_describe_adds_the_relevant_code(tmp_path):
    (tmp_path / "calc.js").write_text(CALC_JS)
    result = {"clickables": 4, "changed": 2, "loadErrors": [],
              "clickErrors": ["clicking \"=\": Uncaught [TypeError: Cannot read properties of undefined (reading 'substr')]"]}
    plain = browser.describe(result)
    assert "code:" not in plain[0]
    helped = browser.describe(result, tmp_path)
    assert "\n    code: calc.js:8: d.value = parts.substr(0, 2);" in helped[0]


@needs_jsdom
def test_real_click_error_points_at_the_line(page_server, tmp_path):
    (tmp_path / "calc.js").write_text(CALC_JS)
    result = browser.probe(page_server("err.html", ERR_HTML), real_tools())
    assert len(result["clickErrors"]) == 1 and "reading 'substr'" in result["clickErrors"][0]
    assert "calc.js:8" in browser.describe(result, tmp_path)[0]
