"""Thin, blocking LLM wrapper. One request at a time; idle CPU while waiting."""
import os

from devsquad.config import Settings


class LLMError(RuntimeError):
    pass


def ask(settings: Settings, system: str, prompt: str, max_tokens: int | None = None) -> str:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise LLMError("ANTHROPIC_API_KEY is not set. Copy .env.example to .env and add your key.")
    import anthropic  # lazy import keeps startup fast

    client = anthropic.Anthropic(timeout=60.0, max_retries=2)
    try:
        resp = client.messages.create(
            model=settings.model,
            max_tokens=max_tokens or settings.max_tokens,
            system=system,
            messages=[{"role": "user", "content": prompt}],
        )
    except anthropic.APIError as exc:
        raise LLMError(f"LLM call failed: {exc}") from exc
    return "".join(b.text for b in resp.content if b.type == "text")
