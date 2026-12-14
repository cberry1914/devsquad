import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from devsquad import llm
from devsquad.agents.developer import Developer, TOOLS
from devsquad.config import Settings
from devsquad.registry import Registry


class FakeOllama:
    def __init__(self):
        self.replies, self.requests, self.tags = [], [], ["qwen2.5-coder:7b"]
        self.delay = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/api/tags":
                    self._send(200, {"models": [{"name": n} for n in outer.tags]})
                else:
                    self._send(404, {"error": "not found"})

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(payload)
                if payload["model"] not in outer.tags:
                    self._send(404, {"error": f"model '{payload['model']}' not found"})
                else:
                    if outer.delay:
                        time.sleep(outer.delay)
                    reply_obj = outer.replies.pop(0)
                    if isinstance(reply_obj, list):  # streamed chunks, one JSON object per line
                        body = ("\n".join(json.dumps(c) for c in reply_obj) + "\n").encode()
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    else:
                        self._send(200, reply_obj)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.handle_error = lambda *args: None
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def reply(content="", calls=None, done="stop"):
    msg = {"role": "assistant", "content": content}
    if calls:
        msg["tool_calls"] = [{"function": {"name": n, "arguments": a}} for n, a in calls]
    return {"message": msg, "done_reason": done}


@pytest.fixture
def fake():
    server = FakeOllama()
    yield server
    server.stop()


def settings(tmp_path, fake, model="qwen2.5-coder:7b", timeout=10.0):
    return Settings(workspace=tmp_path, model=model, provider="ollama", ollama_url=fake.url, ollama_timeout=timeout)


def dev_for(tmp_path, fake):
    dev = Developer(settings(tmp_path, fake))
    dev.verify_start = False
    return dev


def test_ask_sends_system_and_options(tmp_path, fake):
    fake.replies.append(reply("<think>hmm</think>Hello there"))
    out = llm.ask(settings(tmp_path, fake), "be brief", "hi", 77)
    assert out == "Hello there"
    sent = fake.requests[0]
    assert sent["messages"][0] == {"role": "system", "content": "be brief"}
    assert sent["options"]["num_predict"] == 77 and sent["stream"] is True


def test_converse_returns_tool_calls(tmp_path, fake):
    fake.replies.append(reply(calls=[("write_file", {"path": "a.txt", "content": "x"})]))
    resp = llm.converse(settings(tmp_path, fake), "sys", [{"role": "user", "content": "go"}], TOOLS)
    call = resp.content[0]
    assert call.type == "tool_use" and call.name == "write_file" and call.input["path"] == "a.txt"
    assert call.id.startswith("call_") and resp.stop_reason == "tool_use"
    assert fake.requests[0]["tools"][0]["type"] == "function"


def test_string_arguments_are_parsed(tmp_path, fake):
    fake.replies.append(reply(calls=[("read_file", '{"path": "a.txt"}')]))
    resp = llm.converse(settings(tmp_path, fake), "s", [{"role": "user", "content": "go"}], TOOLS)
    assert resp.content[0].input == {"path": "a.txt"}


def test_tool_call_written_as_text_is_recovered(tmp_path, fake):
    text = '```json\n{"name": "list_files", "arguments": {}}\n```'
    fake.replies.append(reply(text))
    resp = llm.converse(settings(tmp_path, fake), "s", [{"role": "user", "content": "go"}], TOOLS)
    assert resp.content[0].type == "tool_use" and resp.content[0].name == "list_files"


def test_plain_json_text_is_not_a_tool_call(tmp_path, fake):
    fake.replies.append(reply('{"name": "not_a_tool", "arguments": {}}'))
    resp = llm.converse(settings(tmp_path, fake), "s", [{"role": "user", "content": "go"}], TOOLS)
    assert resp.content[0].type == "text"


def test_length_maps_to_max_tokens(tmp_path, fake):
    fake.replies.append(reply("cut off", done="length"))
    resp = llm.converse(settings(tmp_path, fake), "s", [{"role": "user", "content": "go"}], TOOLS)
    assert resp.stop_reason == "max_tokens"


def test_message_translation():
    history = [
        {"role": "user", "content": "brief"},
        {"role": "assistant", "content": [
            {"type": "text", "text": "ok"},
            {"type": "tool_use", "id": "t1", "name": "write_file", "input": {"path": "a"}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "Wrote a", "is_error": False},
            {"type": "text", "text": "keep going"}]},
    ]
    out = llm._to_ollama_messages("SYS", history)
    assert [m["role"] for m in out] == ["system", "user", "assistant", "tool", "user"]
    assert out[2]["tool_calls"][0]["function"]["arguments"] == {"path": "a"}
    assert out[3] == {"role": "tool", "content": "Wrote a", "tool_name": "write_file"}


def test_ollama_not_running(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    cfg = Settings(workspace=tmp_path, model="m", provider="ollama", ollama_url=f"http://127.0.0.1:{port}", ollama_timeout=3)
    with pytest.raises(llm.LLMError, match="ollama serve"):
        llm.ask(cfg, "s", "p")


def test_missing_model_message(tmp_path, fake):
    with pytest.raises(llm.LLMError, match="ollama pull nope"):
        llm.ask(settings(tmp_path, fake, model="nope"), "s", "p")


def test_check(tmp_path, fake):
    assert "installed" in llm.check(settings(tmp_path, fake))
    with pytest.raises(llm.LLMError, match="ollama pull"):
        llm.check(settings(tmp_path, fake, model="other"))


def test_developer_builds_through_ollama(tmp_path, fake):
    fake.replies += [
        reply(calls=[("write_file", {"path": "index.html", "content": "<h1>hi</h1>"}),
                     ("set_run_command", {"command": "python -m http.server {port}"})]),
        reply("Built it."),
    ]
    reg = Registry(tmp_path)
    project = reg.create("Local App", "demo")
    (tmp_path / "local-app" / ".devsquad" / "spec.md").write_text("# Spec\n")
    summary, completed = dev_for(tmp_path, fake).build(project, reg, ask_user=lambda _: "n")
    assert completed and summary == "Built it."
    assert (tmp_path / "local-app" / "app" / "index.html").read_text() == "<h1>hi</h1>"
    second = fake.requests[1]["messages"]
    tool_msgs = [m["content"] for m in second if m["role"] == "tool"]
    assert any("Wrote index.html" in c for c in tool_msgs)


def test_several_text_tool_calls_all_recovered(tmp_path, fake):
    text = ('```json\n{"name": "list_files", "arguments": {"path": "./"}}\n'
            '{"name": "write_file", "arguments": {"path": "a.js", "content": "x"}}\n```')
    fake.replies.append(reply(text))
    resp = llm.converse(settings(tmp_path, fake), "s", [{"role": "user", "content": "go"}], TOOLS)
    assert [b.name for b in resp.content] == ["list_files", "write_file"]


def test_array_of_text_tool_calls(tmp_path, fake):
    fake.replies.append(reply('[{"name": "list_files", "arguments": {}}, {"name": "read_file", "arguments": {"path": "a"}}]'))
    resp = llm.converse(settings(tmp_path, fake), "s", [{"role": "user", "content": "go"}], TOOLS)
    assert [b.name for b in resp.content] == ["list_files", "read_file"]


def test_json_inside_prose_is_not_executed(tmp_path, fake):
    fake.replies.append(reply('Example: {"name": "list_files", "arguments": {}} is how you call it.'))
    resp = llm.converse(settings(tmp_path, fake), "s", [{"role": "user", "content": "go"}], TOOLS)
    assert resp.content[0].type == "text"


def test_one_bad_call_in_text_blob_rejects_all(tmp_path, fake):
    fake.replies.append(reply('{"name": "list_files", "arguments": {}}\n{"name": "format_disk", "arguments": {}}'))
    resp = llm.converse(settings(tmp_path, fake), "s", [{"role": "user", "content": "go"}], TOOLS)
    assert resp.content[0].type == "text"


def test_small_model_text_blob_builds_app(tmp_path, fake):
    blob = ('```json\n{"name": "write_file", "arguments": {"path": "index.html", "content": "<h1>x</h1>"}}\n'
            '{"name": "set_run_command", "arguments": {"command": "python -m http.server {port}"}}\n```')
    fake.replies += [reply(blob), reply("Done.")]
    reg = Registry(tmp_path)
    project = reg.create("Blob App", "demo")
    (tmp_path / "blob-app" / ".devsquad" / "spec.md").write_text("# Spec\n")
    summary, completed = dev_for(tmp_path, fake).build(project, reg, ask_user=lambda _: "n")
    assert completed and (tmp_path / "blob-app" / "app" / "index.html").is_file()
    assert (tmp_path / "blob-app" / ".devsquad" / "run.json").is_file()


def test_streamed_chunks_are_merged(tmp_path, fake):
    fake.replies.append([
        {"message": {"role": "assistant", "content": "Hel"}},
        {"message": {"role": "assistant", "content": "lo"}},
        {"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop"},
    ])
    assert llm.ask(settings(tmp_path, fake), "s", "p") == "Hello"


def test_streamed_tool_call_is_kept(tmp_path, fake):
    fake.replies.append([
        {"message": {"role": "assistant", "content": ""}},
        {"message": {"role": "assistant", "content": "",
                     "tool_calls": [{"function": {"name": "list_files", "arguments": {}}}]}},
        {"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop"},
    ])
    resp = llm.converse(settings(tmp_path, fake), "s", [{"role": "user", "content": "go"}], TOOLS)
    assert resp.content[0].name == "list_files"


def test_error_inside_stream(tmp_path, fake):
    fake.replies.append([{"message": {"content": "partial"}}, {"error": "model crashed"}])
    with pytest.raises(llm.LLMError, match="model crashed"):
        llm.ask(settings(tmp_path, fake), "s", "p")


def test_silence_times_out(tmp_path, fake):
    fake.delay = 3
    fake.replies.append(reply("late"))
    with pytest.raises(llm.LLMError, match="sent nothing"):
        llm.ask(settings(tmp_path, fake, timeout=1.0), "s", "p")


def test_no_tools_key_when_no_tools(tmp_path, fake):
    fake.replies.append(reply("plain text"))
    resp = llm.converse(settings(tmp_path, fake), "s", [{"role": "user", "content": "go"}], [])
    assert "tools" not in fake.requests[0] and resp.content[0].text == "plain text"
