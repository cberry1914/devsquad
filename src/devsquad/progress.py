"""One-line status that refreshes once per second while a model is working.

No busy loop: the thread sleeps on an Event between redraws. Silent when output is not a terminal.
"""
import shutil
import sys
import threading
import time

STALL_SECONDS = 30


def _mmss(seconds: float) -> str:
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def format_status(label: str, elapsed: float, tokens: int, first_at: float, since_last: float) -> str:
    if tokens == 0:
        return f"  {label} | loading model / reading prompt | {_mmss(elapsed)}"
    rate = tokens / max(elapsed - first_at, 0.001)
    text = f"  {label} | writing | {_mmss(elapsed)} | {tokens} tokens | {rate:.1f} tok/s"
    if since_last >= STALL_SECONDS:
        text += f" | NO OUTPUT for {int(since_last)}s"
    return text


class Progress:
    def __init__(self, label, stream=None, interval=1.0, enabled=None, clock=time.monotonic):
        self.label = label
        self.stream = stream or sys.stdout
        self.interval = interval
        self.enabled = self.stream.isatty() if enabled is None else enabled
        self._clock = clock
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self.tokens = 0
        self._start = 0.0
        self._first = None
        self._last = None

    def __enter__(self):
        self._start = self._clock()
        if self.enabled:
            self._draw()
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()
        return self

    def tick(self) -> None:
        now = self._clock()
        with self._lock:
            if self._first is None:
                self._first = now - self._start
            self._last = now
            self.tokens += 1

    def status(self) -> str:
        now = self._clock()
        with self._lock:
            last = self._last if self._last is not None else self._start
            return format_status(self.label, now - self._start, self.tokens, self._first or 0.0, now - last)

    def _width(self) -> int:
        return max(shutil.get_terminal_size((80, 24)).columns - 1, 40)

    def _draw(self) -> None:
        width = self._width()
        self.stream.write("\r" + self.status().ljust(width)[:width])
        self.stream.flush()

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            self._draw()

    def __exit__(self, exc_type, exc, tb):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        if self.enabled:
            verb = "stopped after" if exc_type else "finished in"
            final = f"  {self.label} | {verb} {_mmss(self._clock() - self._start)} | {self.tokens} tokens"
            self.stream.write("\r" + final.ljust(self._width()) + "\n")
            self.stream.flush()
        return False
