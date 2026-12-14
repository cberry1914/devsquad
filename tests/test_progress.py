import io
import time

import pytest

from devsquad.progress import Progress, format_status


class TTY(io.StringIO):
    def isatty(self):
        return True


def test_status_before_first_output():
    assert "loading model" in format_status("m", 42, 0, 0, 42)


def test_status_shows_rate():
    text = format_status("m", 60, 120, 10, 1)
    assert "120 tokens" in text and "2.4 tok/s" in text and "NO OUTPUT" not in text


def test_status_flags_stall():
    assert "NO OUTPUT for 45s" in format_status("m", 100, 120, 10, 45)


def test_refreshes_and_finishes():
    out = TTY()
    with Progress("m", stream=out, interval=0.05) as p:
        p.tick()
        p.tick()
        time.sleep(0.3)
    text = out.getvalue()
    assert "\r" in text and "2 tokens" in text and "finished in" in text and text.endswith("\n")
    assert not p._thread.is_alive()


def test_silent_when_not_a_terminal():
    out = io.StringIO()
    with Progress("m", stream=out) as p:
        p.tick()
    assert out.getvalue() == ""


def test_failure_is_reported_and_thread_stops():
    out = TTY()
    with pytest.raises(RuntimeError):
        with Progress("m", stream=out, interval=0.05) as p:
            raise RuntimeError("boom")
    assert "stopped after" in out.getvalue() and not p._thread.is_alive()
