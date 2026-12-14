"""Security: scanners first, then a quote-checked AI review, then a report."""
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from devsquad import procutil, runner, scanners, stages, webscan
from devsquad.agents.base import Agent
from devsquad.history import log_event
from devsquad.llm import LLMError
from devsquad.registry import Project, Registry
from devsquad.scanners import SEVERITIES, Finding

REVIEW_PROMPT = """You are the Security engineer on a software dev team. Review the app's code for vulnerabilities.

Rules:
- Report only real, specific vulnerabilities that you can point to in the code: injection, cross-site
  scripting, running text as code, hardcoded secrets, insecure randomness, path traversal, unsafe
  deserialization, missing input validation, insecure CORS, and similar.
- Every finding must quote the exact vulnerable line from the code (without the line number).
  A finding whose quote is not found in the code is thrown away.
- Do not report style issues, missing features, or anything that is not in the code you were given.
- If there is nothing to report, reply exactly: NO FINDINGS

Format, one block per finding, and nothing else:
FINDING: <critical|high|medium|low> | <file path> | <short title>
QUOTE: <the exact line>
WHY: <one sentence on how it could be exploited>
FIX: <one sentence>"""

NOT_COVERED = [
    "Real attack testing (penetration testing).",
    "Hosting, network and deployment settings (nothing is deployed yet).",
    "Business-logic flaws, and anything the scanners and the AI review missed. A clean report is not a guarantee.",
]
CODE_EXTENSIONS = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".py", ".html", ".htm", ".php", ".rb", ".go", ".java", ".cs"}
FINDING_RE = re.compile(
    r"FINDING:\s*(critical|high|medium|low)\s*\|\s*([^|\n]+?)\s*\|\s*([^\n]+)\n\s*QUOTE:\s*(.+?)\n\s*WHY:\s*(.+?)\n\s*FIX:\s*(.+?)\s*(?=\n\s*FINDING:|\Z)",
    re.IGNORECASE | re.DOTALL,
)


@dataclass
class SecurityResult:
    verdict: str
    findings: list
    to_fix: list
    report_path: Path
    text: str


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def parse_model_findings(reply: str) -> list[dict]:
    items = []
    for match in FINDING_RE.finditer(reply):
        severity, file, title, quote, why, fix = (g.strip() for g in match.groups())
        quote = "\n".join(re.sub(r"^\s*\d+\s*[:|]\s?", "", line) for line in quote.strip("`'\" ").splitlines())
        items.append({"severity": severity.lower(), "file": file.strip("`'\" "), "title": title, "quote": quote.strip(),
                      "why": why, "fix": fix})
    return items


def verify_quote(app_dir: Path, file: str, quote: str) -> tuple[str, int] | None:
    """Returns (relative file, line number) if the quoted code really is in the file, else None."""
    root = Path(app_dir).resolve()
    path = (root / file).resolve()
    if root not in path.parents or not path.is_file() or not quote.strip():
        return None
    text = path.read_text(encoding="utf-8", errors="replace")
    if _norm(quote) not in _norm(text):
        return None
    first = _norm(quote.splitlines()[0])
    for number, line in enumerate(text.splitlines(), 1):
        if first and first in _norm(line):
            return path.relative_to(root).as_posix(), number
    return path.relative_to(root).as_posix(), 0


class Security(Agent):
    role = "security"
    system_prompt = REVIEW_PROMPT
    max_tokens = 2500
    audit_timeout = 90
    startup_timeout = 60
    context_limit = 12000

    # ------------------------------------------------------------------ main
    def review_app(self, project: Project, registry: Registry, use_llm: bool = True,
                   run_audit: bool = False, check_runtime: bool = True) -> SecurityResult:
        project_dir = Path(project.path)
        app_dir = project_dir / "app"
        log_event(project_dir, self.role, "security_started")
        findings: list[Finding] = []
        notes: list[str] = []
        ran: list[str] = []

        print("  [security] scanning the code...")
        static, count = scanners.scan_tree(app_dir)
        findings += static
        ran.append(f"Code scan: {count} files checked against {len(scanners.RULES)} rules (secrets, dangerous code, insecure HTML)")
        findings += scanners.check_dependencies(app_dir)
        ran.append("Dependency files: pinned versions and lockfile")

        if run_audit:
            print("  [security] checking dependencies against the online vulnerability database...")
            audit_findings, audit_notes = self._audit(app_dir)
            findings += audit_findings
            notes += audit_notes
            ran.append("Online dependency audit (npm audit / pip-audit)")
        else:
            notes.append("Dependencies were not checked against the online vulnerability database (needs internet). "
                         "You can turn this on when you start the review.")

        if check_runtime:
            self._runtime(project, app_dir, findings, notes, ran)
        else:
            notes.append("Runtime checks were skipped.")

        if use_llm:
            self._model_review(app_dir, findings, notes, ran)
        else:
            notes.append("The AI code review was skipped.")
        return self._finish(project, findings, notes, ran)

    # --------------------------------------------------------------- runtime
    def _runtime(self, project, app_dir, findings, notes, ran) -> None:
        print("  [security] starting the app to check headers, cookies and exposed files...")
        try:
            app = runner.start_app(project)
        except runner.RunError as exc:
            notes.append(f"Runtime checks were skipped: {exc}")
            return
        try:
            if runner.wait_ready(app, timeout=self.startup_timeout):
                findings += webscan.check_runtime(app.url, app_dir)
                ran.append("Runtime checks: security headers, cookies, exposed files, error pages")
            else:
                notes.append("Runtime checks were skipped because the app did not start.")
        finally:
            app.stop()

    # ----------------------------------------------------------------- audit
    def _run(self, command: str, cwd: Path) -> tuple[int | None, str]:
        proc = procutil.popen(command, cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace")
        try:
            out, err = proc.communicate(timeout=self.audit_timeout)
        except subprocess.TimeoutExpired:
            procutil.kill_tree(proc)
            return None, f"timed out after {self.audit_timeout}s"
        return proc.returncode, out if out.strip() else err

    def _audit(self, app_dir: Path) -> tuple[list[Finding], list[str]]:
        findings: list[Finding] = []
        notes: list[str] = []
        if (app_dir / "package.json").is_file():
            if not shutil.which("npm"):
                notes.append("npm audit was skipped: npm is not installed.")
            elif not (app_dir / "package-lock.json").is_file():
                notes.append("npm audit was skipped: there is no package-lock.json (run npm install first).")
            else:
                code, output = self._run("npm audit --json", app_dir)
                try:
                    data = json.loads(output)
                    vulns = data.get("vulnerabilities", {})
                except (ValueError, AttributeError):
                    notes.append(f"npm audit could not run: {str(output)[-200:].strip()}")
                    vulns = {}
                mapping = {"critical": "critical", "high": "high", "moderate": "medium", "low": "low", "info": "info"}
                ranked = sorted(vulns.items(), key=lambda kv: SEVERITIES.index(mapping.get(kv[1].get("severity"), "info")))
                for name, info in ranked[:15]:
                    severity = mapping.get(info.get("severity"), "medium")
                    fix = info.get("fixAvailable")
                    advice = ("Update the package (npm audit fix)." if fix else "No fix is published yet. Consider another library.")
                    findings.append(Finding("dep-npm", severity, f"Vulnerable dependency: {name}", "package.json", 0,
                                            f"{name} ({info.get('severity')})", advice, source="audit"))
                if not vulns and "could not run" not in " ".join(notes):
                    notes.append("npm audit found no known vulnerable dependencies.")
        if (app_dir / "requirements.txt").is_file():
            if not shutil.which("pip-audit"):
                notes.append("pip-audit is not installed (pip install pip-audit), so Python dependencies were not audited.")
            else:
                code, output = self._run("pip-audit -r requirements.txt -f json --progress-spinner off", app_dir)
                try:
                    deps = json.loads(output).get("dependencies", [])
                except (ValueError, AttributeError):
                    notes.append(f"pip-audit could not run: {str(output)[-200:].strip()}")
                    deps = []
                for dep in deps:
                    for vuln in dep.get("vulns", []):
                        fixes = ", ".join(vuln.get("fix_versions", [])) or "no fix published"
                        findings.append(Finding("dep-pip", "medium", f"Vulnerable dependency: {dep.get('name')} ({vuln.get('id')})",
                                                "requirements.txt", 0, f"{dep.get('name')} {dep.get('version')}",
                                                f"Upgrade to: {fixes}.", source="audit"))
        if not (app_dir / "package.json").is_file() and not (app_dir / "requirements.txt").is_file():
            notes.append("The online dependency audit was skipped: no package.json or requirements.txt found.")
        return findings, notes

    # ----------------------------------------------------------- model review
    def _code_context(self, app_dir: Path) -> str:
        parts, total = [], 0
        for current, dirs, files in os.walk(app_dir):
            dirs[:] = sorted(d for d in dirs if d not in scanners.SKIP_DIRS)
            for name in sorted(files):
                path = Path(current) / name
                if path.suffix.lower() not in CODE_EXTENSIONS or name.endswith(".min.js"):
                    continue
                try:
                    if path.stat().st_size > scanners.MAX_FILE_BYTES:
                        continue
                    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    continue
                body = "\n".join(f"{i}: {line}" for i, line in enumerate(lines, 1))
                block = f"--- {path.relative_to(app_dir).as_posix()} ---\n{body}\n"
                if total + len(block) > self.context_limit:
                    parts.append(f"--- {path.relative_to(app_dir).as_posix()} --- (omitted to save space)\n")
                    continue
                parts.append(block)
                total += len(block)
        return "\n".join(parts)

    def _model_review(self, app_dir, findings, notes, ran) -> None:
        code = self._code_context(app_dir)
        if not code.strip():
            notes.append("The AI review was skipped: no source files were found.")
            return
        print("  [security] AI code review (a second opinion)...")
        try:
            reply = self.run(code)
        except LLMError as exc:
            notes.append(f"The AI review was skipped: {exc}")
            return
        ran.append("AI code review (second opinion; every finding must quote real code)")
        if "NO FINDINGS" in reply.upper() and not FINDING_RE.search(reply):
            return
        discarded = 0
        seen = {(f.file, f.line) for f in findings if f.line}
        for item in parse_model_findings(reply)[:10]:
            located = verify_quote(app_dir, item["file"], item["quote"])
            if located is None:
                discarded += 1
                continue
            file, line = located
            if (file, line) in seen:
                continue  # a scanner already reported this line
            severity = "high" if item["severity"] == "critical" else item["severity"]
            findings.append(Finding("model-review", severity, item["title"], file, line, item["quote"][:120],
                                    item["fix"], source="model", why=item["why"]))
        if discarded:
            notes.append(f"{discarded} AI-reported finding(s) were discarded because the quoted code was not found in the files.")

    # ---------------------------------------------------------------- report
    def _finish(self, project, findings, notes, ran) -> SecurityResult:
        project_dir = Path(project.path)
        confirmed = [f for f in findings if f.source != "model"]
        model = [f for f in findings if f.source == "model"]
        order = {s: i for i, s in enumerate(SEVERITIES)}
        confirmed.sort(key=lambda f: (order[f.severity], f.file, f.line))
        model.sort(key=lambda f: (order[f.severity], f.file, f.line))
        counts = {s: sum(1 for f in confirmed if f.severity == s) for s in SEVERITIES}
        if counts["critical"] or counts["high"]:
            verdict = "FAIL"
        elif findings:
            verdict = "PASS WITH WARNINGS"
        else:
            verdict = "PASS"

        def block(f: Finding) -> list[str]:
            lines = [f"### {f.severity.upper()} - {f.title}"]
            if f.location:
                lines.append(f"- Where: {f.location}")
            if f.snippet:
                lines.append(f"- Code: `{f.snippet}`")
            if f.why:
                lines.append(f"- Why it matters: {f.why}")
            if f.fix:
                lines.append(f"- Fix: {f.fix}")
            return lines + [""]

        lines = [f"# Security report: {project.name}", "",
                 f"Date: {datetime.now(timezone.utc).isoformat(timespec='seconds')}", "",
                 f"## Verdict: {verdict}", "",
                 "Confirmed findings: " + ", ".join(f"{counts[s]} {s}" for s in SEVERITIES)
                 + f". AI second-opinion findings: {len(model)} (they do not change the verdict).", ""]
        lines.append("## Findings")
        if confirmed:
            for f in confirmed:
                lines += block(f)
        else:
            lines += ["None from the scanners.", ""]
        lines.append("## AI review (second opinion, quotes checked against the code)")
        if model:
            for f in model:
                lines += block(f)
        else:
            lines += ["None.", ""]
        lines += ["## What was checked"] + [f"- {r}" for r in ran]
        lines += ["", "## Not covered"] + [f"- {n}" for n in NOT_COVERED]
        if notes:
            lines += ["", "## Notes"] + [f"- {n}" for n in notes]
        text = "\n".join(lines) + "\n"

        reports = project_dir / ".devsquad" / "reports"
        reports.mkdir(parents=True, exist_ok=True)
        report_path = reports / "security-report.md"
        report_path.write_text(text, encoding="utf-8")

        to_fix = [f for f in confirmed if f.severity in ("critical", "high", "medium")]
        to_fix += [f for f in model if f.severity in ("high", "medium")]
        findings_path = reports / "security-findings.md"
        if to_fix:
            findings_path.write_text("".join(
                f"- [{f.severity.upper()}] {f.location or '(whole app)'}: {f.title}."
                + (f" Code: `{f.snippet}`." if f.snippet else "") + (f" Fix: {f.fix}" if f.fix else "") + "\n"
                for f in to_fix), encoding="utf-8")
        else:
            findings_path.unlink(missing_ok=True)
        stages.set_result(project_dir, "security", "failed" if verdict == "FAIL" else "passed")
        log_event(project_dir, self.role, "security_finished", verdict)
        return SecurityResult(verdict, confirmed + model, to_fix, report_path, text)
