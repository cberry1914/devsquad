"""Settings. Standard library only; reads env vars and an optional .env file."""
import os
from dataclasses import dataclass, field, replace
from pathlib import Path

ROLES = ("orchestrator", "architect", "developer", "qa", "security", "instructor")
DEFAULT_MODELS = {"ollama": "qwen2.5-coder:7b", "anthropic": "claude-sonnet-5-5"}


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass(frozen=True)
class Settings:
    workspace: Path
    model: str
    max_tokens: int = 1000
    provider: str = "ollama"
    ollama_url: str = "http://127.0.0.1:11434"
    ollama_timeout: float = 900.0
    ollama_num_ctx: int = 8192
    developer_max_tokens: int = 8000
    tool_mode: str = "native"  # native = API tool calling, blocks = FILE:/RUN: text format
    overrides: dict = field(default_factory=dict)  # role -> (provider, model)

    def for_role(self, role: str) -> "Settings":
        """Settings with the provider and model chosen for this agent role."""
        if role in self.overrides:
            provider, model = self.overrides[role]
            return replace(self, provider=provider, model=model)
        return self


def _provider(value: str) -> str:
    value = value.strip().lower()
    if value not in DEFAULT_MODELS:
        raise ValueError(f"Unknown provider '{value}'. Use 'ollama' or 'anthropic'.")
    return value


def load_settings() -> Settings:
    _load_dotenv(Path.cwd() / ".env")
    env = os.environ.get
    workspace = Path(env("DEVSQUAD_WORKSPACE", "workspace")).resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    provider = _provider(env("DEVSQUAD_PROVIDER", "ollama"))
    model = env("DEVSQUAD_MODEL", DEFAULT_MODELS[provider])
    overrides = {}
    for role in ROLES:
        role_provider = _provider(env(f"DEVSQUAD_{role.upper()}_PROVIDER", provider))
        default_model = model if role_provider == provider else DEFAULT_MODELS[role_provider]
        overrides[role] = (role_provider, env(f"DEVSQUAD_{role.upper()}_MODEL", default_model))
    tool_mode = env("DEVSQUAD_TOOL_MODE", "blocks" if overrides["developer"][0] == "ollama" else "native")
    tool_mode = tool_mode.strip().lower()
    if tool_mode not in ("native", "blocks"):
        raise ValueError(f"Unknown DEVSQUAD_TOOL_MODE '{tool_mode}'. Use 'native' or 'blocks'.")
    return Settings(
        workspace=workspace,
        model=model,
        provider=provider,
        ollama_url=env("DEVSQUAD_OLLAMA_URL", "http://127.0.0.1:11434"),
        ollama_timeout=float(env("DEVSQUAD_OLLAMA_TIMEOUT", "900")),
        ollama_num_ctx=int(env("DEVSQUAD_OLLAMA_NUM_CTX", "8192")),
        developer_max_tokens=int(env("DEVSQUAD_DEVELOPER_MAX_TOKENS", "8000")),
        tool_mode=tool_mode,
        overrides=overrides,
    )
