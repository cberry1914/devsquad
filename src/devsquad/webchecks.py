"""Black-box checks for web apps. Standard library only; light on CPU."""
import http.client
import re
import statistics
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

PLACEHOLDER_RE = re.compile(r"hello,?\s+world", re.IGNORECASE)


def placeholder_reason(body: str, spec: str) -> str | None:
    """Detects a main page that is not the app described in the spec."""
    if "Cannot GET /" in body:
        return "The root page returns 'Cannot GET /': nothing is served at the root URL."
    if "Directory listing for" in body or "<title>Index of /" in body:
        return ("The app only serves a file listing, so it has no main page. "
                "For a static site, create index.html in the project root.")
    if PLACEHOLDER_RE.search(body) and not PLACEHOLDER_RE.search(spec):
        return "The app only shows a 'Hello World' placeholder. It does not implement the spec."
    return None


def fetch(url: str, timeout: float = 5.0, limit: int = 200_000) -> tuple[int | None, str, float]:
    """Returns (status or None if unreachable, body text, seconds)."""
    start = time.monotonic()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status, resp.read(limit).decode("utf-8", errors="replace"), time.monotonic() - start
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(limit).decode("utf-8", errors="replace"), time.monotonic() - start
    except (OSError, http.client.HTTPException, ValueError):
        return None, "", time.monotonic() - start


class _RefParser(HTMLParser):
    ATTRS = {"script": "src", "link": "href", "img": "src", "a": "href"}

    def __init__(self):
        super().__init__()
        self.refs: list[str] = []

    def handle_starttag(self, tag, attrs):
        wanted = self.ATTRS.get(tag)
        for name, value in attrs:
            if name == wanted and value:
                self.refs.append(value)


def local_references(html: str, base_url: str) -> list[str]:
    """Absolute URLs of scripts, styles, images and links that point at the same app."""
    parser = _RefParser()
    try:
        parser.feed(html)
    except Exception:  # broken HTML should not stop QA
        pass
    base = base_url if base_url.endswith("/") else base_url + "/"
    refs: list[str] = []
    for raw in parser.refs:
        raw = raw.strip()
        if not raw or raw.startswith(("#", "mailto:", "javascript:", "data:", "tel:")):
            continue
        absolute = urllib.parse.urljoin(base, raw).split("#")[0]
        if urllib.parse.urlparse(absolute).netloc != urllib.parse.urlparse(base).netloc:
            continue
        if absolute not in refs:
            refs.append(absolute)
    return refs[:30]


def broken_references(refs: list[str]) -> list[tuple[str, int | None]]:
    broken = []
    for url in refs:
        status, _, _ = fetch(url, limit=1000)
        if status is None or status >= 400:
            broken.append((url, status))
    return broken


def stress(url: str, total: int = 60, workers: int = 4, timeout: float = 5.0) -> dict:
    """A light load test: `total` requests, `workers` at a time. Server errors and failures count as errors."""
    durations: list[float] = []
    state = {"started": 0, "errors": 0}
    lock = threading.Lock()

    def worker() -> None:
        while True:
            with lock:
                if state["started"] >= total:
                    return
                state["started"] += 1
            status, _, secs = fetch(url, timeout=timeout, limit=50_000)
            with lock:
                durations.append(secs)
                if status is None or status >= 500:
                    state["errors"] += 1

    begin = time.monotonic()
    threads = [threading.Thread(target=worker) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    ordered = sorted(durations)
    return {
        "total": len(ordered),
        "errors": state["errors"],
        "p50": statistics.median(ordered) if ordered else 0.0,
        "p95": ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))] if ordered else 0.0,
        "max": ordered[-1] if ordered else 0.0,
        "seconds": time.monotonic() - begin,
    }
