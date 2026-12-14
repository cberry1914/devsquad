import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from devsquad import llm, runner, scanners, stages, webscan
from devsquad.agents import security
from devsquad.agents.security import Security, parse_model_findings, verify_quote
from devsquad.config import Settings
from devsquad.llm import LLMError
from devsquad.registry import Registry

PY = f'"{sys.executable}"'
SERVE = f"{PY} -m http.server {{port}} --bind 127.0.0.1"


def ids(ext, line):
    return {f.id for f in scanners.scan_text("file" + ext, line, ext)}


# ------------------------------------------------------------- code patterns
@pytest.mark.parametrize("ext,line,expected", [
    (".js", "const r = eval(expr);", "js-eval"),
    (".js", "const f = new Function('a', 'return a');", "js-new-function"),
    (".js", "setTimeout('doIt()', 100);", "js-timer-string"),
    (".js", "el.innerHTML = userText;", "js-innerhtml"),
    (".js", 'db.query("SELECT * FROM users WHERE id=" + id)', "js-sql-concat"),
    (".js", "db.query(`SELECT * FROM users WHERE id=${id}`)", "js-sql-concat"),
    (".js", "app.use(cors());", "js-cors-open"),
    (".js", "app.listen(3000, '0.0.0.0');", "bind-all-interfaces"),
    (".js", "const token = Math.random().toString(36);", "js-weak-random"),
    (".js", "localStorage.setItem('authToken', t);", "js-token-storage"),
    (".js", "const out = execSync(cmd);", "js-exec"),
    (".js", "https.get(url, { rejectUnauthorized: false });", "js-tls-off"),
    (".html", "<script>result = eval(x)</script>", "js-eval"),
    (".py", "result = eval(expr)", "py-eval"),
    (".py", "os.system('ls ' + name)", "py-os-system"),
    (".py", "subprocess.run(cmd, shell=True)", "py-shell-true"),
    (".py", "data = pickle.loads(blob)", "py-pickle"),
    (".py", "cfg = yaml.load(text)", "py-yaml-load"),
    (".py", "h = hashlib.md5(pw.encode())", "py-weak-hash"),
    (".py", "requests.get(u, verify=False)", "py-verify-false"),
    (".py", "app.run(debug=True)", "py-debug"),
    (".py", 'cur.execute(f"SELECT * FROM t WHERE id={x}")', "py-sql-format"),
    (".py", "session_token = random.randint(0, 99999)", "py-weak-random"),
    (".py", "app.run(host='0.0.0.0')", "bind-all-interfaces"),
    (".html", '<script src="http://cdn.example.com/x.js"></script>', "html-http-script"),
    (".html", '<script src="https://cdn.example.com/x.js"></script>', "html-no-sri"),
    (".html", '<a href="https://x.com" target="_blank">x</a>', "html-target-blank"),
    (".html", '<form action="http://x.com/login" method="post">', "html-form-http"),
])
def test_rule_fires(ext, line, expected):
    assert expected in ids(ext, line)


@pytest.mark.parametrize("ext,line", [
    (".py", "value = ast.literal_eval(text)"),
    (".py", "model.eval()"),
    (".js", "const m = pattern.exec(text);"),
    (".js", "const retrieval = 5;"),
    (".js", "el.innerHTML = '';"),
    (".py", "cfg = yaml.load(text, Loader=yaml.SafeLoader)"),
    (".py", "cfg = yaml.safe_load(text)"),
    (".html", '<input type="password" name="pw" placeholder="Enter password">'),
    (".html", '<a href="https://x.com" target="_blank" rel="noopener noreferrer">x</a>'),
    (".html", '<script src="https://cdn.example.com/x.js" integrity="sha384-abc"></script>'),
    (".py", "password = os.environ['PASSWORD']"),
    (".js", "const token = crypto.randomBytes(16).toString('hex');"),
    (".py", "app.run(host='127.0.0.1')"),
    (".js", "// eval is dangerous, never use it"),
    (".py", "# os.system is dangerous, never use it"),
    (".html", "<!-- <script>eval(x)</script> -->"),
])
def test_clean_lines_are_not_flagged(ext, line):
    assert ids(ext, line) == set()


def test_secrets_in_comments_are_still_flagged():
    assert "hardcoded-secret" in ids(".py", "# password = 'hunter22x'")


# -------------------------------------------------------------------- secrets
def test_secret_patterns():
    token = "sk-ant-api03-abcdefghijklmnopqrstuvwxyz"
    found = scanners.scan_text("a.py", f'API_KEY = "{token}"', ".py")
    assert {"api-key", "hardcoded-secret"} <= {f.id for f in found}
    assert all(token not in f.snippet for f in found)  # secrets are masked in reports
    assert "hardcoded-secret" in ids(".py", 'password = "hunter22x"')
    assert "hardcoded-secret" in ids(".py", 'SECRET_KEY = "dev-key-123456"')
    assert "hardcoded-secret" in ids(".py", "app.config['SECRET_KEY'] = 'abc12345'")
    assert "hardcoded-secret" in ids(".json", '{"password": "correcthorse"}')
    assert "aws-key" in ids(".txt", "key=AKIAABCDEFGHIJKLMNOP")
    assert "github-token" in ids(".txt", "ghp_" + "a" * 36)
    assert "private-key" in ids(".txt", "-----BEGIN RSA PRIVATE KEY-----")


@pytest.mark.parametrize("value", ["changeme", "your-password", "xxxxxxxx", "example-pass", "<password>", "${PASSWORD}", "test1234"])
def test_placeholder_secrets_are_ignored(value):
    assert "hardcoded-secret" not in ids(".py", f'password = "{value}"')


def test_severities():
    by_id = {r.id: r.severity for r in scanners.RULES}
    assert by_id["private-key"] == "critical" and by_id["js-eval"] == "high" and by_id["js-innerhtml"] == "medium"
    assert all(r.severity in scanners.SEVERITIES for r in scanners.RULES)


# ------------------------------------------------------------------ tree scan
def test_scan_tree(tmp_path):
    files = {
        "index.js": "const r = eval(x);\n",
        "node_modules/pkg/bad.js": "eval(x);\n",
        ".git/config": "password = 'abcdefgh'\n",
        "package-lock.json": '{"password": "abcdefghij"}',
        "vendor.min.js": "eval(x);\n",
        ".env": "TOKEN=abc\n",
        ".env.example": "TOKEN=\n",
        "id_rsa": "x",
        "big.js": "eval(x);\n" + "a" * 300_000,
        "logo.png": "eval(x)",
    }
    for rel, content in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    found, scanned = scanners.scan_tree(tmp_path)
    where = {(f.id, f.file) for f in found}
    assert ("js-eval", "index.js") in where
    assert ("env-file", ".env") in where and ("key-file", "id_rsa") in where
    assert not any("node_modules" in f.file or ".git/" in f.file or f.file in ("vendor.min.js", "big.js", "package-lock.json") for f in found)
    assert ("env-file", ".env.example") not in where
    assert scanned >= 2


def test_dependency_file_checks(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"express": "^4.18.2", "left": "*", "right": "latest"}}))
    (tmp_path / "requirements.txt").write_text("flask==3.0.0\nrequests\n# comment\n-r other.txt\n")
    found = scanners.check_dependencies(tmp_path)
    titles = " | ".join(f.title for f in found)
    assert "'left'" in titles and "'right'" in titles and "express" not in titles
    assert "package-lock.json" in titles and "'requests'" in titles and "flask" not in titles
    (tmp_path / "package-lock.json").write_text("{}")
    assert "package-lock.json" not in " | ".join(f.title for f in scanners.check_dependencies(tmp_path))


# ----------------------------------------------------------- runtime checks
class Site:
    def __init__(self, headers=None, routes=None, cookies=None):
        self.headers, self.cookies = headers or {}, cookies or []
        self.routes = routes if routes is not None else {"/": "<html>ok</html>"}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def version_string(self):
                return "devsquad-test"

            def do_GET(self):
                path = self.path.split("?")[0]
                body = outer.routes.get(path)
                code = 200 if body is not None else 404
                data = (body if body is not None else outer.routes.get("404", "not found")).encode()
                self.send_response(code)
                for key, value in outer.headers.items():
                    self.send_header(key, value)
                for cookie in outer.cookies:
                    self.send_header("Set-Cookie", cookie)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def site_factory():
    sites = []

    def make(**kwargs):
        site = Site(**kwargs)
        sites.append(site)
        return site

    yield make
    for site in sites:
        site.stop()


SECURE = {"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'",
          "Referrer-Policy": "no-referrer"}


def runtime_ids(site, app_dir):
    return {f.id for f in webscan.check_runtime(site.url, app_dir)}


def test_bare_site_is_missing_headers(site_factory, tmp_path):
    found = runtime_ids(site_factory(), tmp_path)
    assert {"web-no-nosniff", "web-no-csp", "web-no-framing-protection", "web-no-referrer-policy"} <= found


def test_secure_headers_pass(site_factory, tmp_path):
    assert runtime_ids(site_factory(headers=SECURE), tmp_path) == set()


def test_leaky_headers(site_factory, tmp_path):
    headers = {**SECURE, "X-Powered-By": "Express", "Access-Control-Allow-Origin": "*"}
    assert {"web-x-powered-by", "web-cors-open"} <= runtime_ids(site_factory(headers=headers), tmp_path)


def test_server_version_is_info(site_factory, tmp_path):
    site = site_factory(headers={**SECURE, "Server": "nginx/1.18.0"})
    found = webscan.check_runtime(site.url, tmp_path)
    assert [f.severity for f in found if f.id == "web-server-version"] == ["info"]


def test_cookie_flags(site_factory, tmp_path):
    bad = runtime_ids(site_factory(headers=SECURE, cookies=["sid=abc"]), tmp_path)
    assert {"web-cookie-httponly", "web-cookie-samesite"} <= bad
    good = runtime_ids(site_factory(headers=SECURE, cookies=["sid=abc; HttpOnly; SameSite=Lax"]), tmp_path)
    assert good == set()


def test_exposed_files(site_factory, tmp_path):
    (tmp_path / ".env").write_text("X=1")
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: x")
    routes = {"/": "ok", "/.env": "X=1", "/package.json": "{}", "/.git/HEAD": "ref"}
    found = webscan.check_runtime(site_factory(headers=SECURE, routes=routes).url, tmp_path)
    severity = {f.id: f.severity for f in found}
    assert severity["web-exposed-secrets"] == "high" and severity["web-exposed-git"] == "high"
    assert severity["web-exposed-manifest"] == "low"
    # files that exist but are NOT served are fine
    assert runtime_ids(site_factory(headers=SECURE, routes={"/": "ok"}), tmp_path) == set()


def test_error_page_leak(site_factory, tmp_path):
    routes = {"/": "ok", "404": "Traceback (most recent call last):\n  File x"}
    assert "web-error-leak" in runtime_ids(site_factory(headers=SECURE, routes=routes), tmp_path)


def test_runtime_unreachable_is_empty(tmp_path):
    assert webscan.check_runtime(f"http://127.0.0.1:{runner.find_free_port()}", tmp_path) == []


# --------------------------------------------------------------- audit tools
def sec_agent(tmp_path):
    return Security(Settings(workspace=tmp_path, model="x"))


def test_npm_audit_is_parsed(tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / "package-lock.json").write_text("{}")
    out = json.dumps({"vulnerabilities": {"lodash": {"severity": "high", "fixAvailable": True},
                                          "minimist": {"severity": "moderate", "fixAvailable": False}}})
    agent = sec_agent(tmp_path)
    monkeypatch.setattr(agent, "_run", lambda cmd, cwd: (1, out))
    monkeypatch.setattr(security.shutil, "which", lambda c: "/usr/bin/" + c)
    findings, notes = agent._audit(tmp_path)
    assert [(f.severity, f.source) for f in findings] == [("high", "audit"), ("medium", "audit")]
    assert "lodash" in findings[0].title


def test_npm_audit_clean_missing_lockfile_and_garbage(tmp_path, monkeypatch):
    agent = sec_agent(tmp_path)
    monkeypatch.setattr(security.shutil, "which", lambda c: "/usr/bin/" + c)
    (tmp_path / "package.json").write_text("{}")
    assert "no package-lock.json" in agent._audit(tmp_path)[1][0]
    (tmp_path / "package-lock.json").write_text("{}")
    monkeypatch.setattr(agent, "_run", lambda cmd, cwd: (0, json.dumps({"vulnerabilities": {}})))
    assert "no known vulnerable" in agent._audit(tmp_path)[1][0]
    monkeypatch.setattr(agent, "_run", lambda cmd, cwd: (1, "npm ERR! network offline"))
    assert "could not run" in agent._audit(tmp_path)[1][0]


def test_pip_audit_is_parsed_or_missing(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").write_text("flask==0.1\n")
    agent = sec_agent(tmp_path)
    out = json.dumps({"dependencies": [{"name": "flask", "version": "0.1", "vulns": [{"id": "PYSEC-1", "fix_versions": ["2.0"]}]}]})
    monkeypatch.setattr(security.shutil, "which", lambda c: "/usr/bin/pip-audit")
    monkeypatch.setattr(agent, "_run", lambda cmd, cwd: (1, out))
    findings, _ = agent._audit(tmp_path)
    assert findings[0].id == "dep-pip" and "PYSEC-1" in findings[0].title and "2.0" in findings[0].fix
    monkeypatch.setattr(security.shutil, "which", lambda c: None)
    assert "not installed" in agent._audit(tmp_path)[1][0]


# -------------------------------------------------------------- model review
def test_parse_model_findings():
    reply = ("FINDING: high | index.js | Unsafe eval\nQUOTE: 12: const r = eval(x);\nWHY: attacker code runs\nFIX: parse instead\n\n"
             "FINDING: low | app.py | Odd\nQUOTE: `x = 1`\nWHY: because\nFIX: change")
    items = parse_model_findings(reply)
    assert [i["severity"] for i in items] == ["high", "low"]
    assert items[0]["quote"] == "const r = eval(x);" and items[1]["quote"] == "x = 1"
    assert parse_model_findings("NO FINDINGS") == []


def test_verify_quote(tmp_path):
    (tmp_path / "a.js").write_text("line one\n  const r =   eval(x);\nline three\n")
    assert verify_quote(tmp_path, "a.js", "const r = eval(x);") == ("a.js", 2)
    assert verify_quote(tmp_path, "a.js", "made up code()") is None
    assert verify_quote(tmp_path, "missing.js", "line one") is None
    assert verify_quote(tmp_path, "../../etc/passwd", "root") is None


# ------------------------------------------------------------- full reviews
def make_project(tmp_path, files, serve=SERVE):
    reg = Registry(tmp_path)
    project = reg.create("Calc", "calculator")
    for rel, content in files.items():
        path = tmp_path / "calc" / "app" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    runner.save_run_command(tmp_path / "calc", serve)
    reg.set_status("calc", "qa_passed")
    agent = sec_agent(tmp_path)
    agent.startup_timeout = 20
    return reg, project, agent


CALC_EVAL = ('<html><body><button>7</button><script>\nfunction calc(e){ return eval(e); }\n</script></body></html>\n')
CLEAN = '<html><body><button>7</button><script>\nfunction add(a,b){ return a+b; }\n</script></body></html>\n'


def test_eval_calculator_fails_and_creates_findings(tmp_path):
    reg, project, agent = make_project(tmp_path, {"index.html": CALC_EVAL})
    result = agent.review_app(project, reg, use_llm=False)
    assert result.verdict == "FAIL"
    assert any(f.id == "js-eval" and f.severity == "high" for f in result.findings)
    report = (tmp_path / "calc" / ".devsquad" / "reports" / "security-report.md").read_text()
    assert "Verdict: FAIL" in report and "eval() runs text as code" in report and "Not covered" in report
    findings = (tmp_path / "calc" / ".devsquad" / "reports" / "security-findings.md").read_text()
    assert "eval" in findings and "[HIGH]" in findings and "index.html:" in findings
    assert stages.load(tmp_path / "calc")["security"] == "failed"


def test_clean_app_passes_with_warnings_only(tmp_path):
    reg, project, agent = make_project(tmp_path, {"index.html": CLEAN})
    result = agent.review_app(project, reg, use_llm=False)
    assert result.verdict == "PASS WITH WARNINGS" and result.to_fix == []
    assert not (tmp_path / "calc" / ".devsquad" / "reports" / "security-findings.md").exists()
    assert stages.load(tmp_path / "calc")["security"] == "passed"
    assert "Missing Content-Security-Policy" in result.text


def test_a_fixed_app_replaces_the_old_findings(tmp_path):
    reg, project, agent = make_project(tmp_path, {"index.html": CALC_EVAL})
    agent.review_app(project, reg, use_llm=False)
    (tmp_path / "calc" / "app" / "index.html").write_text(CLEAN)
    result = agent.review_app(project, reg, use_llm=False)
    assert result.verdict == "PASS WITH WARNINGS"
    assert not (tmp_path / "calc" / ".devsquad" / "reports" / "security-findings.md").exists()


def test_exposed_manifest_found_on_a_real_static_server(tmp_path):
    reg, project, agent = make_project(tmp_path, {"index.html": CLEAN, "package.json": "{}"})
    result = agent.review_app(project, reg, use_llm=False)
    assert any(f.id == "web-exposed-manifest" for f in result.findings)


def test_app_that_does_not_start_still_gets_a_static_review(tmp_path):
    reg, project, agent = make_project(tmp_path, {"index.html": CALC_EVAL}, serve="no_such_command_xyz {port}")
    agent.startup_timeout = 5
    result = agent.review_app(project, reg, use_llm=False)
    assert result.verdict == "FAIL" and "did not start" in result.text


def test_runtime_checks_can_be_skipped(tmp_path):
    reg, project, agent = make_project(tmp_path, {"index.html": CLEAN})
    result = agent.review_app(project, reg, use_llm=False, check_runtime=False)
    assert "Runtime checks were skipped" in result.text and "Missing Content-Security-Policy" not in result.text


def test_model_review_adds_only_verified_findings(tmp_path, monkeypatch):
    reg, project, agent = make_project(tmp_path, {"index.html": CLEAN, "server.js": "app.get('/x', (req, res) => res.send(req.query.name));\n"})
    reply = ("FINDING: critical | server.js | Reflected input\nQUOTE: 1: app.get('/x', (req, res) => res.send(req.query.name));\n"
             "WHY: script injection\nFIX: escape the value\n\n"
             "FINDING: high | server.js | Invented problem\nQUOTE: dangerousCall(userInput)\nWHY: made up\nFIX: none")
    monkeypatch.setattr(llm, "ask", lambda *a, **k: reply)
    result = agent.review_app(project, reg, use_llm=True)
    model = [f for f in result.findings if f.source == "model"]
    assert len(model) == 1 and model[0].severity == "high" and model[0].line == 1  # critical is capped to high
    assert "discarded" in result.text and "dangerousCall" not in result.text
    assert result.verdict == "PASS WITH WARNINGS"  # model findings never decide the verdict
    assert "reflected input" in (tmp_path / "calc" / ".devsquad" / "reports" / "security-findings.md").read_text().lower()


def test_model_finding_on_a_line_the_scanner_found_is_not_duplicated(tmp_path, monkeypatch):
    reg, project, agent = make_project(tmp_path, {"index.html": "<script>\nfunction c(e){ return eval(e); }\n</script>\n"})
    reply = "FINDING: high | index.html | eval\nQUOTE: function c(e){ return eval(e); }\nWHY: code\nFIX: parse"
    monkeypatch.setattr(llm, "ask", lambda *a, **k: reply)
    result = agent.review_app(project, reg, use_llm=True)
    assert [f.source for f in result.findings if f.file == "index.html" and f.line == 2] == ["scanner"]


def test_model_says_no_findings_and_model_errors_are_not_fatal(tmp_path, monkeypatch):
    reg, project, agent = make_project(tmp_path, {"index.html": CLEAN})
    monkeypatch.setattr(llm, "ask", lambda *a, **k: "NO FINDINGS")
    assert not [f for f in agent.review_app(project, reg, use_llm=True).findings if f.source == "model"]

    def boom(*a, **k):
        raise LLMError("Cannot reach Ollama")

    monkeypatch.setattr(llm, "ask", boom)
    result = agent.review_app(project, reg, use_llm=True)
    assert "AI review was skipped: Cannot reach Ollama" in result.text and result.verdict == "PASS WITH WARNINGS"


def test_audit_option_is_reported(tmp_path, monkeypatch):
    reg, project, agent = make_project(tmp_path, {"index.html": CLEAN})
    assert "not checked against the online vulnerability database" in agent.review_app(project, reg, use_llm=False).text
    monkeypatch.setattr(agent, "_audit", lambda app_dir: ([], ["npm audit found no known vulnerable dependencies."]))
    text = agent.review_app(project, reg, use_llm=False, run_audit=True).text
    assert "Online dependency audit" in text and "no known vulnerable" in text
