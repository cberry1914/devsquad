"""Security checks against a running web app: headers, cookies, exposed files, error pages."""
import http.client
import re
import urllib.error
import urllib.request
from pathlib import Path

from devsquad.scanners import Finding

TRACE_MARKERS = ("Traceback (most recent call last)", "at Object.<anonymous>", "at Module._compile",
                 "node_modules/", "SyntaxError:", "ReferenceError:", "TypeError:", "ENOENT")
MANIFESTS = ("package.json", "package-lock.json", "requirements.txt")


def _get(url: str, timeout: float = 5.0):
    request = urllib.request.Request(url, headers={"User-Agent": "DevSquad-Security/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return resp.status, resp.headers, resp.read(20000).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read(20000).decode("utf-8", errors="replace")
    except (OSError, http.client.HTTPException, ValueError):
        return None, None, ""


def check_runtime(base_url: str, app_dir: Path) -> list[Finding]:
    base = base_url.rstrip("/")
    app_dir = Path(app_dir)
    findings: list[Finding] = []
    status, headers, _ = _get(base + "/")
    if status is None:
        return findings
    h = {k.lower(): v for k, v in headers.items()}
    csp = h.get("content-security-policy", "")

    def add(id_, severity, title, fix, snippet=""):
        findings.append(Finding(id_, severity, title, "(running app)", 0, snippet, fix, source="runtime"))

    if h.get("x-content-type-options", "").lower() != "nosniff":
        add("web-no-nosniff", "low", "Missing X-Content-Type-Options header",
            "Send X-Content-Type-Options: nosniff so browsers do not guess file types.")
    if not csp:
        add("web-no-csp", "low", "Missing Content-Security-Policy header",
            "Send a Content-Security-Policy that limits where scripts can load from. It reduces the damage of cross-site scripting.")
    if "x-frame-options" not in h and "frame-ancestors" not in csp:
        add("web-no-framing-protection", "low", "The page can be shown inside another site's frame (clickjacking)",
            "Send X-Frame-Options: DENY, or a Content-Security-Policy with frame-ancestors 'none'.")
    if "referrer-policy" not in h:
        add("web-no-referrer-policy", "info", "Missing Referrer-Policy header",
            "Send Referrer-Policy: no-referrer (or strict-origin-when-cross-origin).")
    if "x-powered-by" in h:
        add("web-x-powered-by", "low", "The X-Powered-By header reveals the framework",
            "Remove the header (in Express: app.disable('x-powered-by')).", f"X-Powered-By: {h['x-powered-by']}")
    if re.search(r"\d", h.get("server", "")):
        add("web-server-version", "info", "The Server header reveals software versions",
            "Hide version details in the Server header.", f"Server: {h['server']}")
    if h.get("access-control-allow-origin", "").strip() == "*":
        add("web-cors-open", "low", "Any website may call this app (Access-Control-Allow-Origin: *)",
            "Allow only the origins that need access.")
    for cookie in headers.get_all("Set-Cookie") or []:
        name = cookie.split("=", 1)[0].strip()
        lowered = cookie.lower()
        if "httponly" not in lowered:
            add("web-cookie-httponly", "medium", f"Cookie '{name}' can be read by page scripts (no HttpOnly)",
                "Set the HttpOnly flag on cookies that do not need to be read by scripts.")
        if "samesite" not in lowered:
            add("web-cookie-samesite", "low", f"Cookie '{name}' has no SameSite setting",
                "Set SameSite=Lax or Strict.")

    for rel in sorted(p.name for p in app_dir.glob(".env*") if p.is_file() and not p.name.endswith((".example", ".sample"))):
        code, _, _ = _get(f"{base}/{rel}")
        if code == 200:
            add("web-exposed-secrets", "high", f"The secrets file /{rel} can be downloaded by anyone who can reach the app",
                "Move secrets out of the folder the web server serves.")
    for rel in (".git/HEAD", ".git/config"):
        if (app_dir / rel).is_file():
            code, _, _ = _get(f"{base}/{rel}")
            if code == 200:
                add("web-exposed-git", "high", f"The repository file /{rel} can be downloaded",
                    "Do not serve the .git folder. Serve only the folder that holds the website files.")
    for rel in MANIFESTS:
        if (app_dir / rel).is_file():
            code, _, _ = _get(f"{base}/{rel}")
            if code == 200:
                add("web-exposed-manifest", "low", f"/{rel} is publicly readable (it lists the libraries you use)",
                    "Serve only the files the site needs, for example from a public/ folder.")

    code, _, body = _get(f"{base}/devsquad-no-such-page-7f3a")
    leaked = [m for m in TRACE_MARKERS if m in body]
    if leaked:
        add("web-error-leak", "medium", "Error pages reveal internal details", "Show a plain error page and log the details on the server.",
            f"contains: {leaked[0]}")
    return findings
