"""QA: starts the built app, checks it against its spec, saves a report."""
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from devsquad import browser, issues, llm, qa_runner, runner, webchecks
from devsquad.agents.base import Agent
from devsquad.agents.developer import parse_directives
from devsquad.history import log_event
from devsquad.registry import Project, Registry

TEST_PROMPT = """You are the QA engineer on a software dev team. Write black-box acceptance
tests for a web app that is already running.

You get the SPEC and the app's main page and files. Write ONE Python file using only the
standard library (unittest, urllib.request, html.parser, re, json).

Rules:
- The app's address is in the environment variable APP_URL. Read it with os.environ["APP_URL"].
- Every request must have a timeout, for example urllib.request.urlopen(url, timeout=5).
- Write one test method per acceptance criterion that can be checked over HTTP. The first line of
  each test's docstring must be the acceptance criterion it checks, in plain words.
- Only test what you can see in the page and files you were given. Do not invent endpoints.
- If a criterion needs a real browser (clicking, typing, seeing a result), do NOT write a test for it.
  Instead add a line to the module docstring: NOT_TESTABLE: <criterion>
- Keep it short.

Reply with ONLY this, no other text:
FILE: qa/test_acceptance.py
```python
<the complete test file>
```"""

SCENARIO_PROMPT = """You are the QA engineer on a software dev team. Write browser test scenarios for a web app.
Each scenario clicks buttons (and can type into fields), then checks what the page shows.

Rules:
- Use only the buttons and fields you are given, spelled exactly as listed.
- Write 3 to 6 scenarios that match the SPEC's acceptance criteria. Keep each one short.
- Only expect results you are sure about from the spec (for example 7 + 3 = 10).

Format, one block per scenario, and nothing else:
SCENARIO: <short name>
TYPE: <field> = <text>      (optional, before CLICK; may repeat)
CLICK: <button>, <button>, <button>
EXPECT: <text the page should show>"""

NOT_COVERED = [
    "How the page looks, and differences between real browsers (the browser test uses jsdom, a simulator that draws nothing).",
    "The app's own unit tests (they depend on the stack and are not supported yet).",
    "Security review (that is the security agent's job).",
]


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class QAResult:
    verdict: str
    findings: list
    report_path: Path
    text: str


def extract_test_code(reply: str) -> str | None:
    calls, _ = parse_directives(reply)
    for name, args in calls:
        if name == "write_file":
            return args["content"]
    match = re.search(r"```(?:python|py)?\s*\n(.*?)\n```", reply, re.DOTALL)
    return match.group(1) + "\n" if match else None


class QA(Agent):
    role = "qa"
    system_prompt = TEST_PROMPT
    max_tokens = 3000
    test_timeout = 120
    startup_timeout = 60
    stress_total = 60
    stress_workers = 4
    max_fix_attempts = 2
    browser_enabled = True

    # ------------------------------------------------------------------ main
    def test_app(self, project: Project, registry: Registry, regenerate: bool = True) -> QAResult:
        project_dir = Path(project.path)
        spec_path = project_dir / ".devsquad" / "spec.md"
        spec = spec_path.read_text(encoding="utf-8") if spec_path.is_file() else ""
        log_event(project_dir, self.role, "qa_started")
        checks: list[Check] = []
        rows: list[dict] = []
        not_testable: list[str] = []
        notes: list[str] = []
        print("  [qa] starting the app...")
        try:
            app = runner.start_app(project)
        except runner.RunError as exc:
            checks.append(Check("App starts and answers", False, str(exc)))
            return self._finish(project, registry, checks, rows, not_testable, notes)
        try:
            if not runner.wait_ready(app, timeout=self.startup_timeout):
                log = runner.read_log(app.log_path)
                detail = f"Did not answer on port {app.port}. {runner.explain_failure(log)}".strip()
                tail = "\n".join(log.strip().splitlines()[-8:])
                checks.append(Check("App starts and answers", False, detail + (f"\nLog:\n{tail}" if tail else "")))
            else:
                checks.append(Check("App starts and answers", True, app.url))
                body = self._web_checks(app.url, spec, checks)
                if body is None:
                    notes.append("Acceptance tests were skipped because the main page is not a real page yet.")
                else:
                    if self.browser_enabled:
                        self._browser_checks(project_dir, app.url, spec, regenerate, checks, rows, notes)
                    http_rows, not_testable, extra = self._acceptance(project_dir, app.url, spec, body, regenerate)
                    rows += http_rows
                    notes += extra
        finally:
            app.stop()
        return self._finish(project, registry, checks, rows, not_testable, notes)

    # ------------------------------------------------------- deterministic checks
    def _web_checks(self, base_url: str, spec: str, checks: list) -> str | None:
        print("  [qa] checking the main page...")
        status, body, secs = webchecks.fetch(base_url + "/")
        checks.append(Check("Main page loads (HTTP 200)", status == 200, f"status {status}, {secs * 1000:.0f} ms"))
        if status != 200:
            return None
        reason = webchecks.placeholder_reason(body, spec)
        checks.append(Check("Main page is a real page (not a placeholder or file listing)", reason is None, reason or ""))
        refs = webchecks.local_references(body, base_url)
        broken = webchecks.broken_references(refs)
        checks.append(Check(f"Files the page loads exist ({len(refs)} checked)", not broken,
                            ", ".join(f"{u} -> {s}" for u, s in broken)))
        print(f"  [qa] load test: {self.stress_total} requests...")
        s = webchecks.stress(base_url + "/", total=self.stress_total, workers=self.stress_workers)
        ok = s["errors"] == 0 and s["p95"] <= 2.0
        checks.append(Check(
            f"Load test: {s['total']} requests, {self.stress_workers} at a time", ok,
            f"errors {s['errors']}, median {s['p50'] * 1000:.0f} ms, 95% under {s['p95'] * 1000:.0f} ms, "
            f"slowest {s['max'] * 1000:.0f} ms"))
        return body if reason is None else None

    # ----------------------------------------------------------- browser behavior
    def _browser_checks(self, project_dir, base_url, spec, regenerate, checks, rows, notes) -> None:
        tools = browser.tools_dir(self.settings.workspace)
        if not browser.jsdom_ready(tools):
            notes.append("Behavior in a browser was not tested because browser testing is not set up "
                         "(Tools and settings > Set up browser testing).")
            return
        print("  [qa] browser test: loading the page and clicking its buttons...")
        result = browser.probe(base_url, tools)
        if "fatal" in result:
            notes.append(f"The browser test could not run: {result['fatal']}")
            return
        app_dir = project_dir / "app"
        errors = result.get("loadErrors", [])
        checks.append(Check("Page scripts run without errors (browser test)", not errors,
                            "; ".join(browser.annotate(errors[:3], app_dir))))
        broken = False
        if result["clickables"] >= 3 or result.get("clickErrors"):
            dead = browser.is_dead(result)
            click_errors = result.get("clickErrors", [])
            detail = f"{result['changed']} of {result['clickables']} clicks changed the page"
            if click_errors:
                detail += "; " + "; ".join(browser.annotate(click_errors[:2], app_dir))
            if dead:
                detail += (". The buttons do nothing. Check that the script file is loaded (the <script src> path "
                           "must match a real file) and that every button has a click handler")
            checks.append(Check("Buttons respond to clicks (browser test)", not dead and not click_errors, detail))
            broken = dead or bool(click_errors)
        elif result["clickables"] == 0:
            notes.append("The page has no buttons or clickable elements, so clicking was not tested.")
        if errors or broken:
            notes.append("Browser scenarios were skipped because the page's scripts or buttons are broken.")
            return
        scenarios = self._scenarios(project_dir, spec, result, regenerate, notes)
        if not scenarios:
            return
        print(f"  [qa] browser test: running {len(scenarios)} scenario(s)...")
        outcome = browser.probe(base_url, tools, scenarios=scenarios, explore=False)
        if "fatal" in outcome:
            notes.append(f"The browser scenarios could not run: {outcome['fatal']}")
            return
        rows += browser.scenario_rows(outcome.get("scenarios", []))

    def _scenarios(self, project_dir, spec, result, regenerate, notes) -> list:
        saved = project_dir / "qa" / "browser_scenarios.json"
        if not regenerate and saved.is_file():
            try:
                notes.append("Ran the saved browser scenarios from an earlier QA run (regression).")
                return json.loads(saved.read_text(encoding="utf-8"))["scenarios"]
            except (OSError, ValueError, KeyError):
                notes.pop()
        if not result.get("buttons") and not result.get("fields"):
            return []
        prompt = (f"SPEC:\n{spec[:5000]}\n\nBUTTONS: {', '.join(result.get('buttons', [])) or '(none)'}\n"
                  f"FIELDS: {', '.join(result.get('fields', [])) or '(none)'}")
        fixed = issues.fixed_text(project_dir)
        if fixed:
            prompt += "\n\n" + fixed
        print("  [qa] writing browser scenarios...")
        try:
            reply = llm.ask(self.settings, SCENARIO_PROMPT, prompt, 1200)
        except llm.LLMError as exc:
            notes.append(f"Browser scenarios were skipped: {exc}")
            return []
        scenarios, discarded = browser.parse_scenarios(reply, result.get("buttons", []), result.get("fields", []))
        if discarded:
            notes.append(f"{discarded} browser scenario(s) were discarded because they used buttons or fields "
                         "the page does not have.")
        if not scenarios:
            notes.append("No valid browser scenarios were written, so button behavior was only checked by clicking.")
            return []
        saved.parent.mkdir(parents=True, exist_ok=True)
        saved.write_text(json.dumps({"scenarios": scenarios}, indent=1), encoding="utf-8")
        return scenarios

    # ------------------------------------------------------ written acceptance tests
    def _context(self, base_url: str, spec: str, body: str, project_dir: Path | None = None) -> str:
        parts = [f"SPEC:\n{spec[:6000]}", f"APP_URL is {base_url}", f"MAIN PAGE (GET /):\n{body[:5000]}"]
        count = 0
        for url in webchecks.local_references(body, base_url):
            if count >= 3 or not url.split("?")[0].endswith((".js", ".css", ".json")):
                continue
            _, content, _ = webchecks.fetch(url, limit=3000)
            parts.append(f"FILE {url.replace(base_url, '') or '/'}:\n{content[:2500]}")
            count += 1
        fixed = issues.fixed_text(project_dir) if project_dir else ""
        if fixed:
            parts.append(fixed)
        return "\n\n".join(parts)

    def _run_tests(self, test_path: Path, base_url: str) -> dict:
        try:
            proc = subprocess.run(
                [sys.executable, qa_runner.__file__, str(test_path)],
                cwd=str(test_path.parent.parent), env={**os.environ, "APP_URL": base_url},
                capture_output=True, text=True, errors="replace", timeout=self.test_timeout,
            )
        except subprocess.TimeoutExpired:
            return {"timeout": True}
        for line in reversed(proc.stdout.splitlines()):
            if line.startswith("QA_JSON:"):
                return json.loads(line[len("QA_JSON:"):])
        return {"load_error": "The test run crashed:\n" + (proc.stderr or proc.stdout)[-1000:]}

    def _problem(self, outcome: dict) -> str | None:
        if "load_error" in outcome:
            return "The test file failed to load:\n" + outcome["load_error"]
        if outcome.get("timeout"):
            return f"The tests did not finish within {self.test_timeout} seconds. Every request needs a timeout."
        rows = outcome.get("results", [])
        if rows and all(r["status"] == "error" for r in rows):
            return "Every test raised an error:\n" + "\n".join(r["message"] for r in rows[:3])
        return None

    def _acceptance(self, project_dir: Path, base_url: str, spec: str, body: str, regenerate: bool):
        test_path = project_dir / "qa" / "test_acceptance.py"
        notes: list[str] = []
        if not regenerate and test_path.is_file():
            print("  [qa] re-running the saved acceptance tests (regression)...")
            outcome = self._run_tests(test_path, base_url)
            notes.append("Ran the saved tests from an earlier QA run (regression).")
        else:
            context = self._context(base_url, spec, body, project_dir)
            outcome, previous, feedback = None, "", ""
            for attempt in range(self.max_fix_attempts + 1):
                print(f"  [qa] writing acceptance tests (attempt {attempt + 1})...")
                prompt = context
                if feedback:
                    prompt += (f"\n\nYOUR PREVIOUS TEST FILE:\n{previous}\n\nPROBLEM:\n{feedback}\n"
                               "Reply with the complete corrected file in the same format.")
                code = extract_test_code(self.run(prompt))
                if not code:
                    feedback, previous = "No FILE: block was found. Use the required format.", ""
                    continue
                try:
                    compile(code, "test_acceptance.py", "exec")
                except SyntaxError as exc:
                    feedback, previous = f"Syntax error: {exc}", code
                    continue
                test_path.parent.mkdir(parents=True, exist_ok=True)
                test_path.write_text(code, encoding="utf-8", newline="\n")
                print("  [qa] running the acceptance tests...")
                outcome = self._run_tests(test_path, base_url)
                problem = self._problem(outcome)
                if problem and attempt < self.max_fix_attempts:
                    feedback, previous = problem, code
                    continue
                break
            if outcome is None:
                return [], [], ["QA could not produce a valid test file, so no acceptance tests ran."]
        problem = self._problem(outcome)
        if "load_error" in outcome or outcome.get("timeout"):
            notes.append(problem or "The acceptance tests could not run.")
            return [], [], notes
        return outcome.get("results", []), outcome.get("not_testable", []), notes

    # ------------------------------------------------------------------- report
    def _finish(self, project, registry, checks, rows, not_testable, notes) -> QAResult:
        failed_checks = [c for c in checks if not c.ok]
        fails = [r for r in rows if r["status"] == "fail"]
        errors = [r for r in rows if r["status"] == "error"]
        passed = [r for r in rows if r["status"] == "pass"]
        if failed_checks or fails:
            verdict = "FAIL"
        elif errors or not_testable or not rows or notes:
            verdict = "PASS WITH GAPS"
        else:
            verdict = "PASS"
        findings = [f"{c.name}: {c.detail}".rstrip(": ") for c in failed_checks]
        findings += [f"Acceptance criterion not met: {r['doc'] or r['id']}. {r['message']}".strip() for r in fails]

        lines = [f"# QA report: {project.name}", "",
                 f"Date: {datetime.now(timezone.utc).isoformat(timespec='seconds')}", "",
                 f"## Verdict: {verdict}", "", "## Checks"]
        lines += [f"- {'PASS' if c.ok else 'FAIL'}  {c.name}" + (f" - {c.detail}" if c.detail else "") for c in checks]
        lines += ["", f"## Acceptance tests ({len(rows)} run: {len(passed)} passed, {len(fails)} failed, {len(errors)} errors)"]
        for r in rows:
            label = {"pass": "PASS", "fail": "FAIL", "error": "ERROR (may be a problem in the test itself)",
                     "skip": "SKIP"}[r["status"]]
            lines.append(f"- {label}  {r['doc'] or r['id']}" + (f" - {r['message']}" if r["message"] else ""))
        if not rows:
            lines.append("- None ran.")
        if not_testable:
            lines += ["", "## Listed by QA as not testable over HTTP"] + [f"- {item}" for item in not_testable]
        lines += ["", "## Not covered by this QA run"] + [f"- {item}" for item in NOT_COVERED]
        if notes:
            lines += ["", "## Notes"] + [f"- {n}" for n in notes]
        lines += ["", "Saved acceptance tests: qa/test_acceptance.py (re-run them any time as regression tests).", ""]
        text = "\n".join(lines)

        reports = Path(project.path) / ".devsquad" / "reports"
        reports.mkdir(parents=True, exist_ok=True)
        report_path = reports / "qa-report.md"
        report_path.write_text(text, encoding="utf-8")
        findings_path = reports / "qa-findings.md"
        if findings:
            findings_path.write_text("\n".join(f"- {f}" for f in findings) + "\n", encoding="utf-8")
        else:
            findings_path.unlink(missing_ok=True)
        registry.set_status(project.name, "qa_failed" if verdict == "FAIL" else "qa_passed")
        log_event(Path(project.path), self.role, "qa_finished", verdict)
        return QAResult(verdict, findings, report_path, text)
