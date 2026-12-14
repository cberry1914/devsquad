import pytest


@pytest.fixture(autouse=True)
def no_browser_prompt(monkeypatch):
    """Menu actions offer to install jsdom. Tests must never be asked, or try to install, anything."""
    from devsquad import actions

    monkeypatch.setattr(actions, "ensure_browser", lambda settings: False)
