"""Built-in security scanners: code patterns, secrets and dependency files.

Standard library only, offline, light on CPU. These are pattern checks, not a full static analyser.
"""
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

SEVERITIES = ("critical", "high", "medium", "low", "info")
SKIP_DIRS = {"node_modules", ".git", "__pycache__", ".venv", "venv", "dist", "build", ".next", "vendor", "coverage"}
TEXT_EXTENSIONS = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".py", ".html", ".htm", ".json", ".yml", ".yaml",
                   ".toml", ".cfg", ".ini", ".sh", ".env", ".php", ".rb", ".go", ".java", ".cs", ".txt", ".md"}
SKIP_FILES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock"}
MAX_FILE_BYTES = 200_000
MAX_FILES = 2000

JS = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"})
WEB = JS | {".html", ".htm"}
PY = frozenset({".py"})
HTML = frozenset({".html", ".htm"})
BIND_ALL_EXTS = JS | PY | {".json", ".sh", ".yml", ".yaml", ".toml"}


@dataclass
class Finding:
    id: str
    severity: str
    title: str
    file: str = ""
    line: int = 0
    snippet: str = ""
    fix: str = ""
    source: str = "scanner"  # scanner, dependency, runtime, audit or model
    why: str = ""

    @property
    def location(self) -> str:
        return f"{self.file}:{self.line}" if self.file and self.line else self.file


@dataclass(frozen=True)
class Rule:
    id: str
    severity: str
    title: str
    pattern: re.Pattern
    exts: frozenset | None
    fix: str
    exclude: re.Pattern | None = None
    secret: bool = False
    check: Callable | None = field(default=None, compare=False)


PLACEHOLDER_START = ("your", "change", "example", "placeholder", "xxx", "todo", "dummy", "sample", "test", "<", "${",
                     "%", "{{", "env", "none", "null")


def _real_secret(match: re.Match) -> bool:
    value = match.group(1).lower()
    return not (value.startswith(PLACEHOLDER_START) or len(set(value)) <= 2)


def _r(pattern: str, flags: int = 0) -> re.Pattern:
    return re.compile(pattern, flags)


RULES = [
    # ---- secrets (every scanned text file)
    Rule("private-key", "critical", "A private key is stored in the code", _r(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), None,
         "Remove the key from the project and rotate it. Load keys from environment variables or a secret store.", secret=True),
    Rule("aws-key", "critical", "An AWS access key is stored in the code", _r(r"\bAKIA[0-9A-Z]{16}\b"), None,
         "Remove it, rotate the key, and load credentials from the environment.", secret=True),
    Rule("github-token", "critical", "A GitHub token is stored in the code", _r(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"), None,
         "Remove it, revoke the token, and load it from the environment.", secret=True),
    Rule("api-key", "high", "An API key is stored in the code", _r(r"\bsk-[A-Za-z0-9_\-]{20,}\b"), None,
         "Remove it, rotate the key, and read it from an environment variable.", secret=True),
    Rule("slack-token", "high", "A Slack token is stored in the code", _r(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}"), None,
         "Remove it, revoke the token, and read it from an environment variable.", secret=True),
    Rule("google-key", "high", "A Google API key is stored in the code", _r(r"\bAIza[0-9A-Za-z_\-]{35}\b"), None,
         "Remove it, rotate the key, and restrict it in the Google console.", secret=True),
    Rule("hardcoded-secret", "high", "A password or secret is written directly in the code",
         _r(r"""(?i)\b(?:password|passwd|pwd|secret(?:[_-]?key)?|api[_-]?key|access[_-]?token|auth[_-]?token|private[_-]?key)\b["']?\]?\s*[:=]\s*["']([^"'\s]{6,})["']"""),
         None, "Read the value from an environment variable instead of writing it in the code.", secret=True, check=_real_secret),
    # ---- JavaScript / TypeScript / inline scripts
    Rule("js-eval", "high", "eval() runs text as code", _r(r"(?<![\w$])eval\s*\("), WEB,
         "Never run user-supplied text as code. For a calculator, write a small parser for numbers and operators."),
    Rule("js-new-function", "high", "new Function() runs text as code", _r(r"\bnew\s+Function\s*\("), WEB,
         "Avoid building code from strings. Use normal functions or a safe parser."),
    Rule("js-timer-string", "medium", "A timer is given a string, which runs as code", _r(r"""\bset(?:Timeout|Interval)\s*\(\s*["'`]"""), WEB,
         "Pass a function to the timer instead of a string."),
    Rule("js-innerhtml", "medium", "HTML is inserted from a value (cross-site scripting risk)",
         _r(r"\.(?:inner|outer)HTML\s*\+?=(?!=)|\binsertAdjacentHTML\s*\(|\bdocument\.write(?:ln)?\s*\(|dangerouslySetInnerHTML"), WEB,
         "Use textContent for text. Only insert HTML you built yourself, never HTML containing user input.",
         exclude=_r(r"""\.(?:inner|outer)HTML\s*=\s*(?:""|''|``)""")),
    Rule("js-exec", "medium", "A shell command is run from code", _r(r"\bexecSync\s*\(|\bchild_process\s*\.\s*(?:exec|execSync)\s*\(|\bshell\s*:\s*true"), JS,
         "Avoid the shell. If you must run a program, pass arguments as a list and never include user input in the command."),
    Rule("js-sql-concat", "high", "A SQL query is built by joining strings (SQL injection)",
         _r(r"""(?i)["'`]\s*(?:select|insert\s+into|update|delete\s+from)\b[^"'`]*["'`]\s*\+|`\s*(?:select|insert\s+into|update|delete\s+from)\b[^`]*\$\{"""), JS,
         "Use parameterized queries (placeholders) so user input is never part of the SQL text."),
    Rule("js-cors-open", "low", "Any website is allowed to call this app (open CORS)",
         _r(r"""(?i)\bcors\s*\(\s*\)|access-control-allow-origin["']?\s*[,:]\s*["']\*["']|\borigin\s*:\s*["']\*["']"""), JS,
         "Allow only the specific origins that need access."),
    Rule("js-tls-off", "high", "Certificate checking is turned off", _r(r"""rejectUnauthorized\s*:\s*false|NODE_TLS_REJECT_UNAUTHORIZED\s*=\s*["']?0"""), JS,
         "Leave certificate checking on. Fix the certificate problem instead."),
    Rule("js-weak-random", "medium", "Math.random() is used for something secret",
         _r(r"(?i)(?=.*(?:token|secret|password|session|csrf|nonce|apikey)).*Math\.random\s*\("), JS,
         "Use crypto.getRandomValues() or crypto.randomBytes() for tokens and secrets."),
    Rule("js-token-storage", "medium", "A token or password is kept in localStorage",
         _r(r"""(?i)localStorage\.setItem\s*\(\s*["'][^"']*(?:token|jwt|password|secret)"""), WEB,
         "Scripts on the page can read localStorage. Prefer an HttpOnly cookie."),
    # ---- Python
    Rule("py-eval", "high", "eval()/exec() runs text as code", _r(r"(?<![\w.])(?:eval|exec)\s*\("), PY,
         "Never run user-supplied text as code. Use ast.literal_eval for literals or a safe parser."),
    Rule("py-os-system", "high", "A shell command is run with os.system/os.popen", _r(r"\bos\.(?:system|popen)\s*\("), PY,
         "Use subprocess.run with a list of arguments and without shell=True."),
    Rule("py-shell-true", "high", "A command runs through the shell (shell=True)", _r(r"\bshell\s*=\s*True"), PY,
         "Pass the command as a list and drop shell=True."),
    Rule("py-pickle", "high", "pickle can run code when loading untrusted data", _r(r"\b(?:pickle|cPickle|dill)\.loads?\s*\("), PY,
         "Use JSON for data that comes from outside."),
    Rule("py-yaml-load", "medium", "yaml.load can run code from untrusted YAML", _r(r"\byaml\.load\s*\("), PY,
         "Use yaml.safe_load.", exclude=_r(r"SafeLoader|safe_load")),
    Rule("py-weak-hash", "medium", "MD5/SHA-1 are weak hashes", _r(r"\bhashlib\.(?:md5|sha1)\s*\("), PY,
         "For passwords use bcrypt, scrypt or argon2. For integrity use SHA-256."),
    Rule("py-verify-false", "high", "Certificate checking is turned off", _r(r"\bverify\s*=\s*False"), PY,
         "Leave certificate verification on."),
    Rule("py-debug", "medium", "Debug mode is on", _r(r"\bdebug\s*=\s*True"), PY,
         "Turn debug mode off. It can expose an interactive console and internal details."),
    Rule("py-sql-format", "high", "A SQL query is built by formatting strings (SQL injection)",
         _r(r"""(?i)\.execute(?:many)?\s*\(\s*(?:f["']|["'][^"']*["']\s*(?:%|\+|\.format))"""), PY,
         "Use parameterized queries: cursor.execute(sql, params)."),
    Rule("py-weak-random", "medium", "random is used for something secret",
         _r(r"(?i)(?=.*(?:token|secret|password|session|csrf|nonce)).*\brandom\.(?:random|randint|choice|randrange)\s*\("), PY,
         "Use the secrets module for tokens and passwords."),
    # ---- HTML
    Rule("html-http-script", "high", "A script is loaded over plain http (it can be tampered with)",
         _r(r"""(?i)<script\b[^>]*\bsrc\s*=\s*["']http://"""), HTML, "Load it over https, or host the file yourself."),
    Rule("html-no-sri", "low", "An external file is loaded without an integrity check",
         _r(r"""(?i)<(?:script|link)\b[^>]*\b(?:src|href)\s*=\s*["']https://"""), HTML,
         "Add an integrity attribute, or host the file yourself.",
         exclude=_r(r"""(?i)integrity\s*=|rel\s*=\s*["']?(?:icon|preconnect|dns-prefetch)""")),
    Rule("html-target-blank", "low", "A link opens a new tab without rel=noopener",
         _r(r"""(?i)target\s*=\s*["']_blank["']"""), HTML, 'Add rel="noopener noreferrer".',
         exclude=_r(r"(?i)noopener|noreferrer")),
    Rule("html-form-http", "medium", "A form sends data over plain http", _r(r"""(?i)<form\b[^>]*\baction\s*=\s*["']http://"""), HTML,
         "Send form data over https."),
    # ---- anywhere that starts a server
    Rule("bind-all-interfaces", "medium", "The app listens on all network interfaces (0.0.0.0)", _r(r"0\.0\.0\.0"), BIND_ALL_EXTS,
         "Listen on 127.0.0.1 while developing, so other devices on the network cannot reach the app."),
]


def mask(line: str) -> str:
    """Hides long token-like runs so reports never contain a usable secret."""
    return re.sub(r"[A-Za-z0-9_\-/+=]{12,}", lambda m: m.group(0)[:3] + "***", line)


def _is_comment(line: str, ext: str) -> bool:
    s = line.strip()
    if ext in JS:
        return s.startswith(("//", "/*", "*"))
    if ext in HTML:
        return s.startswith(("<!--", "//"))
    if ext in PY or ext in {".sh", ".yml", ".yaml", ".toml", ".env"}:
        return s.startswith("#")
    return False


def scan_text(rel: str, text: str, ext: str) -> list[Finding]:
    findings = []
    for number, line in enumerate(text.splitlines(), 1):
        if len(line) > 2000:  # minified or generated: not worth scanning
            continue
        commented = _is_comment(line, ext)
        for rule in RULES:
            if rule.exts is not None and ext not in rule.exts:
                continue
            if commented and not rule.secret:  # code patterns in comments are not vulnerabilities; secrets still leak
                continue
            match = rule.pattern.search(line)
            if not match or (rule.exclude and rule.exclude.search(line)):
                continue
            if rule.check and not rule.check(match):
                continue
            snippet = (mask(line.strip()) if rule.secret else line.strip())[:120]
            findings.append(Finding(rule.id, rule.severity, rule.title, rel, number, snippet, rule.fix))
    return findings


def _is_env_file(name: str) -> bool:
    return (name == ".env" or name.startswith(".env.")) and not name.endswith((".example", ".sample", ".template"))


def scan_tree(app_dir: Path) -> tuple[list[Finding], int]:
    """Scans every text file under app_dir. Returns (findings, files scanned)."""
    app_dir = Path(app_dir)
    findings: list[Finding] = []
    scanned = 0
    for current, dirs, files in os.walk(app_dir):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(files):
            path = Path(current) / name
            rel = path.relative_to(app_dir).as_posix()
            if _is_env_file(name):
                findings.append(Finding("env-file", "high", "A .env secrets file is inside the app folder", rel, 0, "",
                                        "Keep secrets outside the app folder, and never serve or commit them."))
            if name.endswith((".pem", ".key")) or name in ("id_rsa", "id_dsa", "id_ed25519"):
                findings.append(Finding("key-file", "high", "A key file is inside the app folder", rel, 0, "",
                                        "Remove it from the project and rotate the key."))
            ext = path.suffix.lower() if not _is_env_file(name) else ".env"
            if name in SKIP_FILES or name.endswith(".min.js") or ext not in TEXT_EXTENSIONS:
                continue
            try:
                if path.stat().st_size > MAX_FILE_BYTES:
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            scanned += 1
            findings += scan_text(rel, text, ext)
            if scanned >= MAX_FILES:
                return findings, scanned
    return findings, scanned


def check_dependencies(app_dir: Path) -> list[Finding]:
    """Looks at dependency files only (no network): unpinned versions and missing lockfiles."""
    app_dir = Path(app_dir)
    findings: list[Finding] = []
    package = app_dir / "package.json"
    if package.is_file():
        try:
            data = json.loads(package.read_text(encoding="utf-8"))
        except ValueError:
            data = {}
        deps = {**data.get("dependencies", {}), **data.get("devDependencies", {})}
        for name, spec in sorted(deps.items()):
            spec = str(spec).strip()
            if spec in ("", "*", "latest", "x") or spec.startswith(("git+", "http:", "https:", "github:")):
                findings.append(Finding("dep-unpinned", "low", f"Dependency '{name}' is not pinned to a version",
                                        "package.json", 0, f'"{name}": "{spec}"',
                                        "Use a specific version or a version range, so installs are repeatable."))
        if deps and not (app_dir / "package-lock.json").is_file():
            findings.append(Finding("dep-no-lockfile", "low", "package.json has no package-lock.json", "package.json", 0, "",
                                    "Run npm install and keep package-lock.json, so every install uses the same versions."))
    requirements = app_dir / "requirements.txt"
    if requirements.is_file():
        for number, line in enumerate(requirements.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            line = line.strip()
            if line and not line.startswith(("#", "-")) and "==" not in line:
                findings.append(Finding("dep-unpinned", "low", f"Python dependency '{line}' is not pinned with ==",
                                        "requirements.txt", number, line,
                                        "Pin exact versions (name==1.2.3) so installs are repeatable."))
    return findings
