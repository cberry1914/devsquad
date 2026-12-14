import pytest

from devsquad.config import load_settings

VARS = ["DEVSQUAD_TOOL_MODE", "DEVSQUAD_DEVELOPER_PROVIDER", "DEVSQUAD_DEVELOPER_MAX_TOKENS", "DEVSQUAD_PROVIDER", "DEVSQUAD_MODEL", "DEVSQUAD_ARCHITECT_PROVIDER", "DEVSQUAD_ARCHITECT_MODEL",
        "DEVSQUAD_DEVELOPER_MODEL"]


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    for v in VARS:
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("DEVSQUAD_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.chdir(tmp_path)


def test_defaults_are_local_and_free():
    s = load_settings()
    assert s.provider == "ollama" and s.model == "qwen2.5-coder:7b"
    assert s.for_role("developer").provider == "ollama"


def test_per_role_override(monkeypatch):
    monkeypatch.setenv("DEVSQUAD_ARCHITECT_PROVIDER", "anthropic")
    s = load_settings()
    arch = s.for_role("architect")
    assert arch.provider == "anthropic" and arch.model == "claude-sonnet-5-5"
    assert s.for_role("developer").provider == "ollama"


def test_per_role_model(monkeypatch):
    monkeypatch.setenv("DEVSQUAD_DEVELOPER_MODEL", "qwen2.5-coder:3b")
    s = load_settings()
    assert s.for_role("developer").model == "qwen2.5-coder:3b"
    assert s.for_role("qa").model == "qwen2.5-coder:7b"


def test_invalid_provider(monkeypatch):
    monkeypatch.setenv("DEVSQUAD_PROVIDER", "openai")
    with pytest.raises(ValueError):
        load_settings()


def test_developer_max_tokens(monkeypatch):
    assert load_settings().developer_max_tokens == 8000
    monkeypatch.setenv("DEVSQUAD_DEVELOPER_MAX_TOKENS", "3000")
    assert load_settings().developer_max_tokens == 3000


def test_tool_mode_defaults_and_override(monkeypatch):
    assert load_settings().tool_mode == "blocks"
    monkeypatch.setenv("DEVSQUAD_DEVELOPER_PROVIDER", "anthropic")
    assert load_settings().tool_mode == "native"
    monkeypatch.setenv("DEVSQUAD_TOOL_MODE", "blocks")
    assert load_settings().tool_mode == "blocks"


def test_invalid_tool_mode(monkeypatch):
    monkeypatch.setenv("DEVSQUAD_TOOL_MODE", "magic")
    with pytest.raises(ValueError):
        load_settings()
