"""LLM access. One request at a time, blocking (idle CPU while waiting).

Providers: 'ollama' (local, free) and 'anthropic' (paid API).
Messages use the Anthropic block format everywhere; Ollama calls are translated.
"""
import json
import os
import re
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

from devsquad.config import Settings
from devsquad.progress import Progress


class LLMError(RuntimeError):
    pass


# ---------------------------------------------------------------- Ollama
@contextmanager
def _ollama_errors(settings: Settings):
    timeout_msg = (
        f"Ollama sent nothing for {settings.ollama_timeout:.0f}s. The model may be too big "
        "for this machine. Try a smaller model or raise DEVSQUAD_OLLAMA_TIMEOUT."
    )
    try:
        yield
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            detail = json.loads(body).get("error", body)
        except ValueError:
            detail = body
        if exc.code == 404:
            raise LLMError(
                f"Ollama does not have the model '{settings.model}'. "
                f"Run: ollama pull {settings.model}  ({detail})"
            ) from exc
        raise LLMError(f"Ollama error {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise LLMError(timeout_msg) from exc
        raise LLMError(
            f"Cannot reach Ollama at {settings.ollama_url}. Is it running? "
            f"Start it with: ollama serve  ({exc.reason})"
        ) from exc
    except TimeoutError as exc:
        raise LLMError(timeout_msg) from exc
    except ValueError as exc:
        raise LLMError(f"Ollama returned an unreadable reply: {exc}") from exc
    except OSError as exc:
        raise LLMError(f"Lost the connection to Ollama: {exc}") from exc


def _ollama_open(settings: Settings, path: str, payload: dict | None = None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        settings.ollama_url.rstrip("/") + path, data=data,
        headers={"Content-Type": "application/json"},
        method="POST" if data is not None else "GET",
    )
    return urllib.request.urlopen(req, timeout=settings.ollama_timeout)


def _ollama_request(settings: Settings, path: str, payload: dict | None = None) -> dict:
    with _ollama_errors(settings):
        with _ollama_open(settings, path, payload) as resp:
            return json.loads(resp.read().decode("utf-8"))


def _ollama_chat(settings: Settings, payload: dict, progress: bool = True) -> dict:
    """Streams the reply. The timeout then applies to silence between chunks, not to the whole
    answer. Shows a live one-line status when running in a terminal."""
    content, calls, done_reason = [], [], None
    with _ollama_errors(settings):
        with Progress(settings.model, enabled=None if progress else False) as status:
            with _ollama_open(settings, "/api/chat", {**payload, "stream": True}) as resp:
                for raw in resp:
                    line = raw.decode("utf-8").strip()
                    if not line:
                        continue
                    obj = json.loads(line)
                    if obj.get("error"):
                        raise LLMError(f"Ollama error: {obj['error']}")
                    msg = obj.get("message") or {}
                    content.append(msg.get("content") or "")
                    calls.extend(msg.get("tool_calls") or [])
                    done_reason = obj.get("done_reason", done_reason)
                    status.tick()
    message = {"role": "assistant", "content": "".join(content)}
    if calls:
        message["tool_calls"] = calls
    return {"message": message, "done_reason": done_reason}


def _options(settings: Settings, max_tokens: int, temperature: float = 0.2) -> dict:
    return {"num_ctx": settings.ollama_num_ctx, "num_predict": max_tokens, "temperature": temperature}


def _strip_think(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()


def _to_ollama_messages(system: str, messages: list) -> list:
    out = [{"role": "system", "content": system}]
    names: dict[str, str] = {}
    for m in messages:
        content = m["content"]
        if isinstance(content, str):
            out.append({"role": m["role"], "content": content})
        elif m["role"] == "assistant":
            text = "".join(b["text"] for b in content if b["type"] == "text")
            calls = []
            for b in content:
                if b["type"] == "tool_use":
                    names[b["id"]] = b["name"]
                    calls.append({"function": {"name": b["name"], "arguments": b["input"]}})
            msg = {"role": "assistant", "content": text}
            if calls:
                msg["tool_calls"] = calls
            out.append(msg)
        else:
            texts = []
            for b in content:
                if b["type"] == "tool_result":
                    msg = {"role": "tool", "content": str(b["content"])}
                    if names.get(b["tool_use_id"]):
                        msg["tool_name"] = names[b["tool_use_id"]]
                    out.append(msg)
                elif b["type"] == "text":
                    texts.append(b["text"])
            if texts:
                out.append({"role": "user", "content": "\n".join(texts)})
    return out


def _text_tool_calls(text: str, tool_names: set) -> list[tuple[str, dict]]:
    """Small models sometimes write tool calls as JSON text (one or several objects) instead of
    using the API field. Accepts only text that is entirely tool-call JSON."""
    s = re.sub(r"^\s*```[A-Za-z]*\s*$", "", text, flags=re.MULTILINE).strip()
    if not s.startswith(("{", "[")):
        return []
    decoder = json.JSONDecoder()
    items, pos = [], 0
    while pos < len(s):
        if s[pos] in " \t\r\n,":
            pos += 1
            continue
        try:
            obj, pos = decoder.raw_decode(s, pos)
        except ValueError:
            return []
        items.extend(obj if isinstance(obj, list) else [obj])
    calls = []
    for obj in items:
        if not isinstance(obj, dict):
            return []
        args = obj.get("arguments", obj.get("parameters", {}))
        if obj.get("name") not in tool_names or not isinstance(args, dict):
            return []
        calls.append((obj["name"], args))
    return calls


def _ollama_ask(settings: Settings, system: str, prompt: str, max_tokens: int) -> str:
    data = _ollama_chat(settings, {
        "model": settings.model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        "keep_alive": "10m",
        "options": _options(settings, max_tokens),
    })
    return _strip_think((data.get("message") or {}).get("content", ""))


def _ollama_converse(settings: Settings, system: str, messages: list, tools: list, max_tokens: int):
    payload = {
        "model": settings.model,
        "messages": _to_ollama_messages(system, messages),
        "keep_alive": "10m",
        "options": _options(settings, max_tokens),
    }
    if tools:
        payload["tools"] = [
            {"type": "function", "function": {
                "name": t["name"], "description": t["description"], "parameters": t["input_schema"]}}
            for t in tools
        ]
    data = _ollama_chat(settings, payload)
    msg = data.get("message") or {}
    text = _strip_think(msg.get("content") or "")
    calls = []
    for call in msg.get("tool_calls") or []:
        fn = call.get("function", {})
        args = fn.get("arguments", {})
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {}
        calls.append((fn.get("name", ""), args if isinstance(args, dict) else {}))
    if not calls:
        fallback = _text_tool_calls(text, {t["name"] for t in tools})
        if fallback:
            calls = fallback
            text = ""
    blocks = []
    if text:
        blocks.append(SimpleNamespace(type="text", text=text))
    for name, args in calls:
        blocks.append(SimpleNamespace(type="tool_use", id=f"call_{uuid.uuid4().hex[:12]}", name=name, input=args))
    if calls:
        stop = "tool_use"
    else:
        stop = "max_tokens" if data.get("done_reason") == "length" else "end_turn"
    return SimpleNamespace(content=blocks, stop_reason=stop)


# ------------------------------------------------------------- Anthropic
def _anthropic_client(timeout: float):
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise LLMError(
            "ANTHROPIC_API_KEY is not set, but an agent is set to use the 'anthropic' provider. "
            "Add the key to .env or switch that agent to 'ollama'."
        )
    import anthropic  # lazy import keeps startup fast

    return anthropic, anthropic.Anthropic(timeout=timeout, max_retries=2)


# ---------------------------------------------------------- public API
def ask(settings: Settings, system: str, prompt: str, max_tokens: int | None = None) -> str:
    tokens = max_tokens or settings.max_tokens
    if settings.provider == "ollama":
        return _ollama_ask(settings, system, prompt, tokens)
    if settings.provider == "anthropic":
        anthropic, client = _anthropic_client(60.0)
        try:
            resp = client.messages.create(
                model=settings.model, max_tokens=tokens, system=system,
                messages=[{"role": "user", "content": prompt}],
            )
        except anthropic.APIError as exc:
            raise LLMError(f"LLM call failed: {exc}") from exc
        return "".join(b.text for b in resp.content if b.type == "text")
    raise LLMError(f"Unknown provider '{settings.provider}'.")


def converse(settings: Settings, system: str, messages: list, tools: list, max_tokens: int = 8000):
    """One turn of a tool-use conversation. Returns an object with .content and .stop_reason."""
    if settings.provider == "ollama":
        return _ollama_converse(settings, system, messages, tools, max_tokens)
    if settings.provider == "anthropic":
        anthropic, client = _anthropic_client(120.0)
        try:
            kwargs = {"model": settings.model, "max_tokens": max_tokens, "system": system, "messages": messages}
            if tools:
                kwargs["tools"] = tools
            return client.messages.create(**kwargs)
        except anthropic.APIError as exc:
            raise LLMError(f"LLM call failed: {exc}") from exc
    raise LLMError(f"Unknown provider '{settings.provider}'.")


def check(settings: Settings) -> str:
    """Quick readiness check without generating text. Raises LLMError if not ready."""
    if settings.provider == "ollama":
        data = _ollama_request(settings, "/api/tags")
        names = {m.get("name", "") for m in data.get("models", [])}
        wanted = settings.model if ":" in settings.model else settings.model + ":latest"
        if wanted not in names and settings.model not in names:
            raise LLMError(f"Ollama is running but '{settings.model}' is not installed. Run: ollama pull {settings.model}")
        return "Ollama is running and the model is installed."
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise LLMError("ANTHROPIC_API_KEY is not set.")
    return "API key found."
