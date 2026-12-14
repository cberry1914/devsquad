"""Base class every role agent (orchestrator, architect, developer...) will extend."""
from devsquad import llm
from devsquad.config import Settings


class Agent:
    role = "agent"
    system_prompt = "You are a helpful assistant."
    max_tokens: int | None = None

    def __init__(self, settings: Settings):
        self.settings = settings.for_role(self.role)

    def run(self, prompt: str) -> str:
        return llm.ask(self.settings, self.system_prompt, prompt, self.max_tokens)


class PingAgent(Agent):
    """Stub agent used only to confirm the LLM connection works."""

    role = "ping"
    system_prompt = "You are a connectivity check. Reply with one short sentence."
