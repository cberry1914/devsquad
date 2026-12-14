import http.server
import json
import subprocess
import sys
import threading

import pytest

from devsquad import llm, qa_runner, runner, webchecks
from devsquad.agents.qa import QA, extract_test_code
from devsquad.config import Settings
from devsquad.registry import Registry

PY = f'"{sys.executable}"'
SERVE = f"{PY} -m http.server {{port}} --bind 127.0.0.1"
FENCE = "```"
PAGE = "<html><body><h1>Calculator</h1><button>7</button><button>+</button><button>=</button></body></html>"

GOOD_TEST = '''import os, unittest, urllib.request


class T(unittest.TestCase):
    def test_has_buttons(self):
        """The page shows buttons."""
        body = urllib.request.urlopen(os.environ["APP_URL"], timeout=5).read().decode()
        self.assertIn("<button", body)
'''

FAILING_TEST = '''import os, unittest, urllib.request


class T(unittest.TestCase):
    def test_has_clear(self):
        """The page has a clear button."""
        body = urllib.request.urlopen(os.environ["APP_URL"], timeout=5).read().decode()
        self.assertIn(">C<", body)
'''

ERROR_TEST = '''import unittest


class T(unittest.TestCase):
    def test_x(self):
        """Something."""
        undefined_name
'''

NOT_TESTABLE_TEST = '"""\nNOT_TESTABLE: Pressing 7 then + then 3 shows 10\n"""\n' + GOOD_TEST


def reply(code):
    return f"FILE: qa/test_acceptance.py\n{FENCE}python\n{code}\n{FENCE}\n"


def make_app(tmp_path, html=PAGE, serve=SERVE):
    reg = Registry(tmp_path)
    project = reg.create("Calc", "calculator")
    (tmp_path / "calc" / ".devsquad" / "spec.md").write_text("# Spec: Calc\n## Acceptance Criteria\n- Shows buttons\n")
    if html is not None:
        (tmp_path / "calc" / "app" / "index.html").write_text(html)
    runner.save_run_command(tmp_path / "calc", serve)
    reg.set_status("calc", "built")
    qa = QA(Settings(workspace=tmp_path, model="x"))
    qa.stress_total = 12
    qa.startup_timeout = 20
    qa.browser_enabled = False  # the browser tests have their own file
    return reg, project, qa


def script(monkeypatch, *replies):
    calls = []
    it = iter(replies)

    def fake(*args, **kwargs):
        calls.append(1)
        return next(it)

    monkeypatch.setattr(llm, "ask", fake)
    return calls


def no_llm(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("the LLM must not be called")

    monkeypatch.setattr(llm, "ask", boom)


# ---------------------------------------------------------------- full runs
def test_passing_app_gets_pass_and_saved_report(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path)
    script(monkeypatch, reply(GOOD_TEST))
    result = qa.test_app(project, reg)
    assert result.verdict == "PASS" and result.findings == []
    assert reg.get("calc").status == "qa_passed"
    assert (tmp_path / "calc" / "qa" / "test_acceptance.py").is_file()
    report = (tmp_path / "calc" / ".devsquad" / "reports" / "qa-report.md").read_text()
    assert "Verdict: PASS" in report and "The page shows buttons" in report and "Not covered" in report
    assert not (tmp_path / "calc" / ".devsquad" / "reports" / "qa-findings.md").exists()


def test_failed_criterion_fails_and_creates_findings(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path)
    script(monkeypatch, reply(FAILING_TEST))
    result = qa.test_app(project, reg)
    assert result.verdict == "FAIL" and reg.get("calc").status == "qa_failed"
    assert any("The page has a clear button" in f for f in result.findings)
    findings = (tmp_path / "calc" / ".devsquad" / "reports" / "qa-findings.md").read_text()
    assert "clear button" in findings


def test_syntax_error_is_fed_back_and_fixed(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path)
    calls = script(monkeypatch, reply("def broken(:\n"), reply(GOOD_TEST))
    result = qa.test_app(project, reg)
    assert result.verdict == "PASS" and len(calls) == 2


def test_all_tests_erroring_is_fed_back(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path)
    calls = script(monkeypatch, reply(ERROR_TEST), reply(GOOD_TEST))
    assert qa.test_app(project, reg).verdict == "PASS" and len(calls) == 2


def test_tests_that_never_work_give_gaps_not_a_false_pass(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path)
    calls = script(monkeypatch, reply(ERROR_TEST), reply(ERROR_TEST), reply(ERROR_TEST))
    result = qa.test_app(project, reg)
    assert len(calls) == 3 and result.verdict == "PASS WITH GAPS"
    assert "ERROR" in result.text


def test_no_valid_test_file_is_reported(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path)
    script(monkeypatch, "I cannot do that", "still no", "nope")
    result = qa.test_app(project, reg)
    assert result.verdict == "PASS WITH GAPS" and "could not produce a valid test file" in result.text


def test_not_testable_items_are_listed(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path)
    script(monkeypatch, reply(NOT_TESTABLE_TEST))
    result = qa.test_app(project, reg)
    assert result.verdict == "PASS WITH GAPS" and "Pressing 7 then + then 3 shows 10" in result.text


def test_regression_run_reuses_saved_tests(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path)
    script(monkeypatch, reply(GOOD_TEST))
    qa.test_app(project, reg)
    no_llm(monkeypatch)
    result = qa.test_app(project, reg, regenerate=False)
    assert "regression" in result.text and result.verdict == "PASS WITH GAPS"  # note about reuse is shown


def test_app_that_does_not_start_fails_without_calling_the_llm(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path, serve="no_such_command_xyz {port}")
    qa.startup_timeout = 5
    no_llm(monkeypatch)
    result = qa.test_app(project, reg)
    assert result.verdict == "FAIL" and "App starts and answers" in result.findings[0]
    assert reg.get("calc").status == "qa_failed"


def test_file_listing_instead_of_a_page_fails(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path, html=None)  # no index.html: http.server shows a directory listing
    no_llm(monkeypatch)
    result = qa.test_app(project, reg)
    assert result.verdict == "FAIL" and any("file listing" in f for f in result.findings)


def test_hello_world_page_fails(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path, html="<h1>Hello World!</h1>")
    no_llm(monkeypatch)
    assert qa.test_app(project, reg).verdict == "FAIL"


def test_broken_reference_fails(tmp_path, monkeypatch):
    reg, project, qa = make_app(tmp_path, html='<html><script src="missing.js"></script><button>1</button></html>')
    script(monkeypatch, reply(GOOD_TEST))
    result = qa.test_app(project, reg)
    assert result.verdict == "FAIL" and any("missing.js" in f for f in result.findings)


# ----------------------------------------------------------------- helpers
def test_extract_test_code_variants():
    assert "class T" in extract_test_code(reply(GOOD_TEST))
    assert extract_test_code(f"Here:\n{FENCE}python\nx = 1\n{FENCE}\n") == "x = 1\n"
    assert extract_test_code("no code here") is None


def test_qa_runner_reports_each_outcome(tmp_path):
    test_file = tmp_path / "t.py"
    test_file.write_text(
        '"""\nNOT_TESTABLE: needs a browser\n"""\nimport unittest\n\n\n'
        "class T(unittest.TestCase):\n"
        "    def test_ok(self):\n        '''Passing one.'''\n        self.assertTrue(True)\n"
        "    def test_bad(self):\n        '''Failing one.'''\n        self.assertEqual(1, 2)\n"
        "    def test_err(self):\n        '''Erroring one.'''\n        raise ValueError('boom')\n"
    )
    out = subprocess.run([sys.executable, qa_runner.__file__, str(test_file)], capture_output=True, text=True).stdout
    data = json.loads(out.strip().splitlines()[-1][len("QA_JSON:"):])
    by_name = {r["id"]: r for r in data["results"]}
    assert by_name["test_ok"]["status"] == "pass" and by_name["test_ok"]["doc"] == "Passing one."
    assert by_name["test_bad"]["status"] == "fail" and by_name["test_err"]["status"] == "error"
    assert data["not_testable"] == ["needs a browser"]


def test_qa_runner_reports_load_errors(tmp_path):
    test_file = tmp_path / "t.py"
    test_file.write_text("def broken(:\n")
    out = subprocess.run([sys.executable, qa_runner.__file__, str(test_file)], capture_output=True, text=True).stdout
    assert "load_error" in json.loads(out.strip().splitlines()[-1][len("QA_JSON:"):])


# -------------------------------------------------------------- webchecks
def test_directory_listing_and_cannot_get_are_not_real_pages():
    assert "file listing" in webchecks.placeholder_reason("<h1>Directory listing for /</h1>", "")
    assert "Cannot GET" in webchecks.placeholder_reason("Cannot GET /", "")
    assert webchecks.placeholder_reason(PAGE, "# Spec") is None


def test_local_references_ignore_external_and_anchors():
    html = ('<script src="app.js"></script><link href="/css/style.css" rel="stylesheet">'
            '<a href="#top">t</a><a href="https://example.com/x">x</a><a href="mailto:a@b.c">m</a>'
            '<img src="data:image/png;base64,AAA"><a href="page2.html#s">p</a>')
    refs = webchecks.local_references(html, "http://localhost:5000")
    assert refs == ["http://localhost:5000/app.js", "http://localhost:5000/css/style.css",
                    "http://localhost:5000/page2.html"]


def test_stress_and_fetch_against_a_real_server(tmp_path):
    (tmp_path / "index.html").write_text("ok")
    handler = lambda *a, **k: http.server.SimpleHTTPRequestHandler(*a, directory=str(tmp_path), **k)  # noqa: E731
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.RequestHandlerClass.log_message = lambda *a: None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/"
        assert webchecks.fetch(url)[:2] == (200, "ok")
        result = webchecks.stress(url, total=20, workers=4)
        assert result["total"] == 20 and result["errors"] == 0 and result["p95"] < 2
        assert webchecks.fetch(url + "nope")[0] == 404
        assert webchecks.broken_references([url, url + "nope"])[0][1] == 404
    finally:
        server.shutdown()
        server.server_close()


def test_fetch_unreachable_returns_none():
    assert webchecks.fetch(f"http://127.0.0.1:{runner.find_free_port()}/", timeout=1)[0] is None
