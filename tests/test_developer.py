import json
import sys
import urllib.request
from types import SimpleNamespace

import pytest

from devsquad import llm, runner
from dataclasses import replace

from devsquad.agents.developer import BLOCKS_PROMPT, Developer, ToolError, looks_like_server, parse_directives, placeholder_reason
from devsquad.config import Settings
from devsquad.registry import Registry

PY = f'"{sys.executable}"'


def block_text(t):
    return SimpleNamespace(type="text", text=t)


def block_tool(i, name, **args):
    return SimpleNamespace(type="tool_use", id=f"t{i}", name=name, input=args)


def resp(*blocks):
    return SimpleNamespace(content=list(blocks))


def inputs(*values):
    it = iter(values)
    return lambda _="": next(it)


@pytest.fixture
def env(tmp_path):
    reg = Registry(tmp_path)
    project = reg.create("Test App", "demo")
    meta = tmp_path / "test-app" / ".devsquad"
    (meta / "spec.md").write_text("# Spec\n")
    (meta / "architecture").mkdir(parents=True, exist_ok=True)
    (meta / "architecture" / "adr-001-stack.md").write_text("Decision: static html\n")
    dev = Developer(Settings(workspace=tmp_path, model="x"))
    dev.project_dir = tmp_path / "test-app"
    dev.app_dir = dev.project_dir / "app"
    dev.ask_user = inputs()
    dev.approve_all = False
    dev.verify_start = False
    return reg, project, dev, tmp_path


# ---- file tools and path safety ----------------------------------------
def test_write_read_list(env):
    _, _, dev, _ = env
    dev.execute("write_file", {"path": "src/a.txt", "content": "hi"})
    assert dev.execute("read_file", {"path": "src/a.txt"}) == "hi"
    assert "src/a.txt" in dev.execute("list_files", {})


@pytest.mark.parametrize("bad", ["../x.txt", "../../etc/passwd", "/etc/passwd", "a/../../x"])
def test_path_escape_blocked(env, bad):
    _, _, dev, _ = env
    with pytest.raises(ToolError):
        dev.execute("write_file", {"path": bad, "content": "x"})
    with pytest.raises(ToolError):
        dev.execute("read_file", {"path": bad})


def test_oversize_file_rejected(env):
    _, _, dev, _ = env
    with pytest.raises(ToolError):
        dev.execute("write_file", {"path": "big.txt", "content": "x" * 300_000})


def test_list_skips_node_modules(env):
    _, _, dev, _ = env
    dev.execute("write_file", {"path": "node_modules/pkg/i.js", "content": "x"})
    dev.execute("write_file", {"path": "ok.js", "content": "x"})
    listing = dev.execute("list_files", {})
    assert "ok.js" in listing and "node_modules" not in listing


def test_unknown_tool_and_missing_arg(env):
    _, _, dev, _ = env
    with pytest.raises(ToolError):
        dev.execute("rm_rf", {})
    with pytest.raises(ToolError):
        dev.execute("write_file", {"path": "a"})


# ---- command approval, timeout, truncation -----------------------------
def test_command_denied(env):
    _, _, dev, _ = env
    dev.ask_user = inputs("n")
    out = dev.execute("run_command", {"command": f"{PY} --version", "reason": "t"})
    assert out.startswith("DENIED")


def test_command_approved_runs(env):
    _, _, dev, _ = env
    dev.ask_user = inputs("y")
    out = dev.execute("run_command", {"command": f"{PY} --version", "reason": "t"})
    assert "exit code 0" in out and "Python" in out


def test_approve_all_asks_once(env):
    _, _, dev, _ = env
    dev.ask_user = inputs("a")  # a second prompt would raise StopIteration
    for _ in range(2):
        assert "exit code 0" in dev.execute("run_command", {"command": f"{PY} --version", "reason": "t"})


def test_command_timeout(env):
    _, _, dev, _ = env
    dev.ask_user = inputs("y")
    dev.command_timeout = 1
    out = dev.execute("run_command", {"command": f'{PY} -c "import time;time.sleep(30)"', "reason": "t"})
    assert "TIMED OUT" in out


def test_output_truncated(env):
    _, _, dev, _ = env
    dev.ask_user = inputs("y")
    out = dev.execute("run_command", {"command": f'{PY} -c "print(\'a\'*20000)"', "reason": "t"})
    assert len(out) < 6000


def test_set_run_command_validation(env):
    _, _, dev, _ = env
    with pytest.raises(ToolError):
        dev.execute("set_run_command", {"command": "   "})
    dev.execute("set_run_command", {"command": "node index.js"})  # {port} is optional: PORT env is set
    assert (dev.project_dir / ".devsquad" / "run.json").is_file()


# ---- the build loop ----------------------------------------------------
def test_build_loop_end_to_end_and_run(env, monkeypatch):
    reg, project, dev, tmp = env
    serve = f"{PY} -m http.server {{port}} --bind 127.0.0.1"
    script = iter([
        resp(block_text("writing"), block_tool(1, "write_file", path="index.html", content="<h1>hello devsquad</h1>")),
        resp(block_tool(2, "set_run_command", command=serve)),
        resp(block_text("Built a static page. Run it with the run command.")),
    ])
    monkeypatch.setattr(llm, "converse", lambda *a, **k: next(script))
    summary, completed = dev.build(project, reg, ask_user=inputs())
    assert completed and "static page" in summary
    assert reg.get("test-app").status == "built"
    assert (tmp / "test-app" / "app" / "index.html").is_file()
    assert (tmp / "test-app" / ".devsquad" / "build-notes.md").is_file()
    # now actually start the app and fetch it
    app = runner.start_app(reg.get("test-app"))
    try:
        assert runner.wait_ready(app, timeout=20)
        body = urllib.request.urlopen(app.url, timeout=5).read().decode()
        assert "hello devsquad" in body
    finally:
        app.stop()
    assert app.proc.poll() is not None


def test_tool_error_returned_to_model_not_crash(env, monkeypatch):
    reg, project, dev, _ = env
    seen = []
    script = iter([
        resp(block_tool(1, "write_file", path="../evil.txt", content="x")),
        resp(block_tool(2, "write_file", path="ok.txt", content="x"), block_tool(3, "set_run_command", command="x {port}")),
        resp(block_text("done")),
    ])

    def fake(settings, system, messages, tools, max_tokens):
        seen.append(messages[-1])
        return next(script)

    monkeypatch.setattr(llm, "converse", fake)
    _, completed = dev.build(project, reg, ask_user=inputs())
    assert completed
    result = seen[1]["content"][0]
    assert result["is_error"] and "outside" in result["content"]


def test_turn_cap_marks_incomplete(env, monkeypatch):
    reg, project, dev, _ = env
    monkeypatch.setattr(llm, "converse", lambda *a, **k: resp(block_tool(1, "list_files")))
    summary, completed = dev.build(project, reg, ask_user=inputs(), max_turns=3)
    assert not completed and "limit" in summary
    assert reg.get("test-app").status == "build_incomplete"


def test_empty_text_blocks_not_sent_back(env, monkeypatch):
    reg, project, dev, _ = env
    sent = []
    script = iter([
        resp(block_text(""), block_text("  "), block_tool(1, "write_file", path="a.txt", content="x")),
        resp(block_tool(2, "set_run_command", command="x {port}")),
        resp(block_text("done")),
    ])

    def fake(settings, system, messages, tools, max_tokens):
        sent.append(messages)
        return next(script)

    monkeypatch.setattr(llm, "converse", fake)
    _, completed = dev.build(project, reg, ask_user=inputs())
    assert completed
    assistant = sent[-1][1]["content"]
    assert [b["type"] for b in assistant] == ["tool_use"]


WORK = resp(block_tool(9, "write_file", path="a.txt", content="x"), block_tool(10, "set_run_command", command="x {port}"))


def _empty(stop="end_turn"):
    return SimpleNamespace(content=[], stop_reason=stop)


def test_empty_reply_is_not_a_finished_build(env, monkeypatch):
    reg, project, dev, _ = env
    monkeypatch.setattr(llm, "converse", lambda *a, **k: _empty())
    summary, completed = dev.build(project, reg, ask_user=inputs())
    assert not completed and "empty replies" in summary
    assert reg.get("test-app").status == "build_incomplete"


def test_empty_reply_then_recovers(env, monkeypatch):
    reg, project, dev, _ = env
    script = iter([_empty(), WORK, resp(block_text("done"))])
    monkeypatch.setattr(llm, "converse", lambda *a, **k: next(script))
    summary, completed = dev.build(project, reg, ask_user=inputs())
    assert completed and summary == "done"


def test_max_tokens_text_continues(env, monkeypatch):
    reg, project, dev, _ = env
    cut = SimpleNamespace(content=[block_text("I will now write")], stop_reason="max_tokens")
    script = iter([cut, WORK, resp(block_text("all done"))])
    monkeypatch.setattr(llm, "converse", lambda *a, **k: next(script))
    summary, completed = dev.build(project, reg, ask_user=inputs())
    assert completed and summary == "all done"


def test_claiming_done_without_work_is_not_accepted(env, monkeypatch):
    reg, project, dev, _ = env
    script = iter([resp(block_text("All done!")), WORK, resp(block_text("really done"))])
    monkeypatch.setattr(llm, "converse", lambda *a, **k: next(script))
    summary, completed = dev.build(project, reg, ask_user=inputs())
    assert completed and summary == "really done"


def test_never_doing_the_work_is_incomplete(env, monkeypatch):
    reg, project, dev, _ = env
    monkeypatch.setattr(llm, "converse", lambda *a, **k: resp(block_text("I wrote everything.")))
    summary, completed = dev.build(project, reg, ask_user=inputs())
    assert not completed
    assert "not written any app files" in summary and "set_run_command" in summary
    assert reg.get("test-app").status == "build_incomplete"


def test_stale_run_command_is_cleared_on_rebuild(env, monkeypatch):
    reg, project, dev, tmp = env
    (tmp / "test-app" / ".devsquad" / "run.json").write_text('{"command": "old {port}"}')
    monkeypatch.setattr(llm, "converse", lambda *a, **k: resp(block_text("done")))
    _, completed = dev.build(project, reg, ask_user=inputs())
    assert not completed


@pytest.mark.parametrize("cmd", ["npm start", "npm run dev", "yarn dev", "expo start", "flask run",
                                 "python -m http.server 8000", "npx serve .", "react-native start"])
def test_server_commands_are_rejected_without_asking(env, cmd):
    _, _, dev, _ = env
    dev.ask_user = inputs()  # asking would raise StopIteration
    assert dev.execute("run_command", {"command": cmd, "reason": "t"}).startswith("REJECTED")


@pytest.mark.parametrize("cmd", ["npm install", "npm run build", "pip install -r requirements.txt",
                                 "npm test", "npm install vite --save-dev", "npm install express"])
def test_normal_commands_are_not_servers(cmd):
    assert not looks_like_server(cmd)


SERVE = f"{PY} -m http.server {{port}} --bind 127.0.0.1"
BAD = resp(block_tool(1, "write_file", path="index.html", content="x"),
           block_tool(2, "set_run_command", command="no_such_command_xyz {port}"))
DONE = resp(block_text("done"))


def test_startup_check_passes_for_working_app(env, monkeypatch):
    reg, project, dev, _ = env
    dev.verify_start, dev.startup_timeout = True, 20
    script = iter([resp(block_tool(1, "write_file", path="index.html", content="x"),
                        block_tool(2, "set_run_command", command=SERVE)), DONE])
    monkeypatch.setattr(llm, "converse", lambda *a, **k: next(script))
    _, completed = dev.build(project, reg, ask_user=inputs())
    assert completed


def test_app_that_never_starts_is_incomplete(env, monkeypatch):
    reg, project, dev, _ = env
    dev.verify_start, dev.startup_timeout = True, 5
    script = iter([BAD, DONE, DONE, DONE])
    monkeypatch.setattr(llm, "converse", lambda *a, **k: next(script))
    summary, completed = dev.build(project, reg, ask_user=inputs())
    assert not completed and "did not start" in summary
    assert "Files currently in the project root" in summary and "index.html" in summary
    assert "PORT environment variable" in summary
    assert reg.get("test-app").status == "build_incomplete"


def test_developer_can_fix_a_broken_start(env, monkeypatch):
    reg, project, dev, _ = env
    dev.verify_start, dev.startup_timeout = True, 20
    seen = []
    script = iter([BAD, DONE, resp(block_tool(3, "set_run_command", command=SERVE)), DONE])

    def fake(settings, system, messages, tools, max_tokens):
        seen.append(len(messages))
        return next(script)

    monkeypatch.setattr(llm, "converse", fake)
    _, completed = dev.build(project, reg, ask_user=inputs())
    assert completed


def test_nested_app_prefix_is_rejected_once(env):
    _, _, dev, _ = env
    with pytest.raises(ToolError, match="Write 'package.json' instead"):
        dev.execute("write_file", {"path": "app/package.json", "content": "{}"})
    dev.execute("write_file", {"path": "package.json", "content": "{}"})
    assert (dev.app_dir / "package.json").is_file()
    # repeating the same path is treated as deliberate
    dev.execute("write_file", {"path": "app/package.json", "content": "{}"})
    assert (dev.app_dir / "app" / "package.json").is_file()


def test_dot_slash_app_prefix_also_caught(env):
    _, _, dev, _ = env
    with pytest.raises(ToolError, match="nested"):
        dev.execute("write_file", {"path": "./app/index.js", "content": "x"})


def test_existing_app_subfolder_is_allowed(env):
    _, _, dev, _ = env
    (dev.app_dir / "app").mkdir(parents=True)
    dev.execute("write_file", {"path": "app/__init__.py", "content": ""})
    assert (dev.app_dir / "app" / "__init__.py").is_file()


@pytest.mark.parametrize("path", [".babelrc", "application/x.txt", "src/app/main.js", "apple.txt"])
def test_similar_paths_are_not_flagged(env, path):
    _, _, dev, _ = env
    dev.execute("write_file", {"path": path, "content": "x"})
    assert (dev.app_dir / path).is_file()


def test_placeholder_detection():
    assert "Hello World" in placeholder_reason("<h1>Hello World!</h1>", "# Spec: calculator")
    assert "Cannot GET /" in placeholder_reason("Cannot GET /", "")
    assert placeholder_reason("<html><title>Calculator</title><button>7</button></html>", "# Spec") is None
    assert placeholder_reason("<h1>Hello, world</h1>", "A hello world demo app") is None


def test_hello_world_app_fails_the_startup_check(env, monkeypatch):
    reg, project, dev, _ = env
    dev.verify_start, dev.startup_timeout = True, 20
    hello = resp(block_tool(1, "write_file", path="index.html", content="<h1>Hello World!</h1>"),
                 block_tool(2, "set_run_command", command=SERVE))
    script = iter([hello, DONE, DONE, DONE])
    monkeypatch.setattr(llm, "converse", lambda *a, **k: next(script))
    summary, completed = dev.build(project, reg, ask_user=inputs())
    assert not completed and "placeholder" in summary


# ---- blocks mode: FILE:/RUN:/START: text format for small local models ----
FENCE = "```"


def text_resp(t, stop="end_turn"):
    return SimpleNamespace(content=[block_text(t)], stop_reason=stop)


def to_blocks_mode(dev):
    dev.settings = replace(dev.settings, tool_mode="blocks")
    return dev


def test_parse_files_run_and_start():
    text = (f"Here is the app.\n\nFILE: index.html\n{FENCE}html\n<h1>Calc</h1>\n{FENCE}\n\n"
            f"### FILE: `src/app.js`\n{FENCE}js\nconsole.log('hi');\n{FENCE}\n\n"
            "RUN: npm install\nSTART: node src/app.js\n")
    calls, problems = parse_directives(text)
    assert problems == []
    assert [c[0] for c in calls] == ["write_file", "write_file", "run_command", "set_run_command"]
    assert calls[0][1] == {"path": "index.html", "content": "<h1>Calc</h1>\n"}
    assert calls[1][1]["path"] == "src/app.js"
    assert calls[2][1]["command"] == "npm install" and calls[3][1]["command"] == "node src/app.js"


def test_parse_ignores_prose_and_example_blocks():
    text = f"Run the tests afterwards. Start by reading the spec.\nExample:\n{FENCE}\nRUN: rm -rf /\n{FENCE}\n"
    assert parse_directives(text) == ([], [])


def test_parse_reports_cut_off_file():
    calls, problems = parse_directives(f"FILE: a.txt\n{FENCE}\nok\n{FENCE}\nFILE: b.txt\n{FENCE}\nhalf a file")
    assert [c[1]["path"] for c in calls] == ["a.txt"]
    assert "cut off" in problems[0] and "b.txt" in problems[0]


def test_parse_file_without_code_block():
    calls, problems = parse_directives("FILE: a.txt\nsome text\n")
    assert calls == [] and "not followed by a code block" in problems[0]


def test_parse_read_and_list():
    calls, _ = parse_directives("READ: package.json\nLIST:\n")
    assert calls == [("read_file", {"path": "package.json"}), ("list_files", {"path": "."})]


def test_blocks_mode_builds_and_starts_app(env, monkeypatch):
    reg, project, dev, tmp = env
    to_blocks_mode(dev)
    dev.verify_start, dev.startup_timeout = True, 20
    seen = []
    script = iter([
        text_resp(f"FILE: index.html\n{FENCE}html\n<h1>Calculator</h1>\n{FENCE}\nSTART: {SERVE}\n"),
        text_resp("Built a calculator page."),
    ])

    def fake(settings, system, messages, tools, max_tokens):
        seen.append((system, list(messages), tools))
        return next(script)

    monkeypatch.setattr(llm, "converse", fake)
    summary, completed = dev.build(project, reg, ask_user=inputs())
    assert completed and summary == "Built a calculator page."
    assert (tmp / "test-app" / "app" / "index.html").read_text() == "<h1>Calculator</h1>\n"
    assert seen[0][2] == [] and "FILE:" in seen[0][0]
    last = seen[1][1][-1]
    assert last["role"] == "user" and "Wrote index.html" in last["content"]


def test_blocks_mode_feeds_back_cut_off_file(env, monkeypatch):
    reg, project, dev, _ = env
    to_blocks_mode(dev)
    seen = []
    script = iter([
        text_resp(f"FILE: a.txt\n{FENCE}\nhalf"),
        text_resp(f"FILE: a.txt\n{FENCE}\nfull\n{FENCE}\nSTART: node a.js\n"),
        text_resp("done"),
    ])

    def fake(settings, system, messages, tools, max_tokens):
        seen.append(list(messages))
        return next(script)

    monkeypatch.setattr(llm, "converse", fake)
    _, completed = dev.build(project, reg, ask_user=inputs())
    assert completed and "cut off" in seen[1][-1]["content"]


def test_blocks_mode_run_needs_approval(env, monkeypatch):
    reg, project, dev, _ = env
    to_blocks_mode(dev)
    seen = []
    script = iter([
        text_resp(f"RUN: {PY} --version\nFILE: a.txt\n{FENCE}\nx\n{FENCE}\nSTART: node a.js\n"),
        text_resp("done"),
    ])

    def fake(settings, system, messages, tools, max_tokens):
        seen.append(list(messages))
        return next(script)

    monkeypatch.setattr(llm, "converse", fake)
    _, completed = dev.build(project, reg, ask_user=inputs("y"))
    assert completed and "exit code 0" in seen[1][-1]["content"]


def test_blocks_mode_prose_only_is_not_accepted(env, monkeypatch):
    reg, project, dev, _ = env
    to_blocks_mode(dev)
    seen = []
    script = iter([
        text_resp("I created everything!"),
        text_resp(f"FILE: a.txt\n{FENCE}\nx\n{FENCE}\nSTART: node a.js\n"),
        text_resp("done"),
    ])

    def fake(settings, system, messages, tools, max_tokens):
        seen.append(list(messages))
        return next(script)

    monkeypatch.setattr(llm, "converse", fake)
    _, completed = dev.build(project, reg, ask_user=inputs())
    nudge = seen[1][-1]["content"]
    assert completed and "FILE:" in nudge and "START:" in nudge


def test_prompt_example_for_static_sites_passes_the_port():
    assert "http.server {port}" in BLOCKS_PROMPT


def test_directory_listing_is_not_a_real_page():
    assert "file listing" in placeholder_reason("<title>Directory listing for /</title>", "# Spec")


def test_fix_mode_includes_existing_files_and_findings(env, monkeypatch):
    reg, project, dev, tmp = env
    dev.app_dir.mkdir(parents=True, exist_ok=True)
    (dev.app_dir / "index.html").write_text("<h1>old page</h1>")
    (tmp / "test-app" / ".devsquad" / "run.json").write_text('{"command": "x"}')
    seen = []
    script = iter([resp(block_tool(1, "write_file", path="index.html", content="new")), DONE])

    def fake(settings, system, messages, tools, max_tokens):
        seen.append(messages[0]["content"])
        return next(script)

    monkeypatch.setattr(llm, "converse", fake)
    _, completed = dev.build(project, reg, ask_user=inputs(), findings="- The page has no buttons")
    assert completed
    assert "FINDINGS TO FIX" in seen[0] and "<h1>old page</h1>" in seen[0] and "no buttons" in seen[0]
    assert (tmp / "test-app" / ".devsquad" / "run.json").is_file()  # the run command is kept in a fix


def test_listing_does_not_walk_node_modules(env):
    _, _, dev, _ = env
    for i in range(30):
        dev.execute("write_file", {"path": f"node_modules/pkg{i}/index.js", "content": "x"})
    dev.execute("write_file", {"path": "src/main.js", "content": "x"})
    listing = dev.execute("list_files", {})
    assert "src/main.js" in listing and "node_modules" not in listing


def test_building_clears_earlier_review_results(env, monkeypatch):
    from devsquad import stages

    reg, project, dev, tmp = env
    stages.set_result(tmp / "test-app", "security", "passed")
    stages.set_result(tmp / "test-app", "docs", "done")  # documentation is stale once the code changes
    script = iter([WORK, DONE])
    monkeypatch.setattr(llm, "converse", lambda *a, **k: next(script))
    _, completed = dev.build(project, reg, ask_user=inputs())
    assert completed and stages.load(tmp / "test-app") == {}


def test_developer_prompts_ask_for_secure_code():
    from devsquad.agents.developer import BLOCKS_PROMPT, SYSTEM_PROMPT

    assert "never use eval()" in BLOCKS_PROMPT and "never use eval()" in SYSTEM_PROMPT


# ---- startup check: missing files and browser problems ----
def run_with_script(env, monkeypatch, *replies):
    reg, project, dev, tmp = env
    dev.verify_start, dev.startup_timeout = True, 20
    it = iter(replies)
    monkeypatch.setattr(llm, "converse", lambda *a, **k: next(it))
    return dev.build(project, reg, ask_user=inputs())


PAGE_WITH_SCRIPT = '<html><body><button>7</button><script src="calculator.js"></script></body></html>'


def test_missing_script_file_fails_the_startup_check(env, monkeypatch):
    first = resp(block_tool(1, "write_file", path="index.html", content=PAGE_WITH_SCRIPT),
                 block_tool(2, "set_run_command", command=SERVE))
    summary, completed = run_with_script(env, monkeypatch, first, DONE, DONE, DONE)
    assert not completed and "do not exist" in summary and "calculator.js (HTTP 404)" in summary


def test_developer_can_fix_a_missing_script(env, monkeypatch):
    first = resp(block_tool(1, "write_file", path="index.html", content=PAGE_WITH_SCRIPT),
                 block_tool(2, "set_run_command", command=SERVE))
    fix = resp(block_tool(3, "write_file", path="calculator.js", content="// ok"))
    _, completed = run_with_script(env, monkeypatch, first, DONE, fix, DONE)
    assert completed


def test_browser_problems_fail_the_startup_check(env, monkeypatch):
    from devsquad import browser

    monkeypatch.setattr(browser, "jsdom_ready", lambda tools: True)
    monkeypatch.setattr(browser, "probe", lambda url, tools, **k: {
        "loadErrors": ["Uncaught [ReferenceError: add is not defined] (script.js:4)"], "clickErrors": [],
        "clickables": 5, "changed": 0})
    ok_page = resp(block_tool(1, "write_file", path="index.html", content="<html><button>7</button></html>"),
                   block_tool(2, "set_run_command", command=SERVE))
    summary, completed = run_with_script(env, monkeypatch, ok_page, DONE, DONE, DONE)
    assert not completed and "a browser check found problems" in summary and "script.js:4" in summary
    assert "changes nothing" in summary


def test_browser_check_can_be_switched_off(env, monkeypatch):
    from devsquad import browser

    monkeypatch.setattr(browser, "jsdom_ready", lambda tools: True)
    monkeypatch.setattr(browser, "probe", lambda *a, **k: pytest.fail("must not run"))
    reg, project, dev, tmp = env
    dev.browser_check = False
    ok_page = resp(block_tool(1, "write_file", path="index.html", content="<html><button>7</button></html>"),
                   block_tool(2, "set_run_command", command=SERVE))
    _, completed = run_with_script(env, monkeypatch, ok_page, DONE)
    assert completed


# ---- fixes that change nothing are not fixes ----
def script_converse(monkeypatch, *replies):
    it = iter(replies)
    monkeypatch.setattr(llm, "converse", lambda *a, **k: next(it))


def fix_setup(env, status="qa_failed"):
    from devsquad import stages

    reg, project, dev, tmp = env
    dev.app_dir.mkdir(parents=True, exist_ok=True)
    (dev.app_dir / "index.html").write_text("<h1>old page</h1>")
    (tmp / "test-app" / ".devsquad" / "run.json").write_text('{"command": "x"}')
    reg.set_status("test-app", status)
    stages.set_result(tmp / "test-app", "security", "passed")
    return reg, reg.get("test-app"), dev, tmp


def test_fix_that_changes_nothing_is_reported_and_keeps_state(env, monkeypatch):
    from devsquad import stages

    reg, project, dev, tmp = fix_setup(env)
    same = resp(block_tool(1, "write_file", path="index.html", content="<h1>old page</h1>"))
    script_converse(monkeypatch, *[same, DONE])
    summary, completed = dev.build(project, reg, ask_user=inputs(), findings="- Buttons do nothing")
    assert not completed and summary.startswith("No file was changed, so nothing was fixed")
    assert reg.get("test-app").status == "qa_failed"  # the app is not marked as freshly built
    assert stages.load(tmp / "test-app")["security"] == "passed"  # the code did not change, so the result still applies


def test_fix_that_changes_a_file_succeeds_and_resets_reviews(env, monkeypatch):
    from devsquad import stages

    reg, project, dev, tmp = fix_setup(env)
    changed = resp(block_tool(1, "write_file", path="index.html", content="<h1>new page</h1>"))
    script_converse(monkeypatch, *[changed, DONE])
    _, completed = dev.build(project, reg, ask_user=inputs(), findings="- Buttons do nothing")
    assert completed and reg.get("test-app").status == "built"
    assert stages.load(tmp / "test-app") == {}


def test_lockfile_changes_do_not_count_as_a_fix(env, monkeypatch):
    reg, project, dev, tmp = fix_setup(env)
    lock = resp(block_tool(1, "write_file", path="package-lock.json", content="{}"))
    script_converse(monkeypatch, *[lock, DONE])
    _, completed = dev.build(project, reg, ask_user=inputs(), findings="- Buttons do nothing")
    assert not completed


def test_incomplete_fix_restores_the_previous_status(env, monkeypatch):
    reg, project, dev, tmp = fix_setup(env)
    monkeypatch.setattr(llm, "converse", lambda *a, **k: resp(block_tool(1, "list_files")))
    _, completed = dev.build(project, reg, ask_user=inputs(), findings="- Buttons do nothing", max_turns=2)
    assert not completed and reg.get("test-app").status == "qa_failed"


def test_browser_problems_include_the_relevant_code(env, monkeypatch):
    from devsquad import browser

    monkeypatch.setattr(browser, "jsdom_ready", lambda tools: True)
    monkeypatch.setattr(browser, "probe", lambda url, tools, **k: {
        "loadErrors": [], "clickables": 5, "changed": 2,
        "clickErrors": ["clicking \"=\": Uncaught [TypeError: Cannot read properties of undefined (reading 'substr')]"]})
    page = ('<html><body><button>=</button><script>\n'
            'document.querySelector("button").onclick = () => { out.value = text.substr(0, 2); };\n</script></body></html>')
    first = resp(block_tool(1, "write_file", path="index.html", content=page),
                 block_tool(2, "set_run_command", command=SERVE))
    summary, completed = run_with_script(env, monkeypatch, first, DONE, DONE, DONE)
    assert not completed and "code: index.html:2:" in summary and "text.substr(0, 2)" in summary


def test_a_failed_fix_says_the_problem_is_still_there(env, monkeypatch):
    reg, project, dev, tmp = fix_setup(env)
    dev.verify_start, dev.startup_timeout = True, 20
    (dev.app_dir / "index.html").write_text("<h1>Hello World!</h1>")
    runner_cmd = f"{PY} -m http.server {{port}} --bind 127.0.0.1"
    (tmp / "test-app" / ".devsquad" / "run.json").write_text(json.dumps({"command": runner_cmd}))
    still_hello = resp(block_tool(1, "write_file", path="index.html", content="<h1>Hello World! v2</h1>"))
    script_converse(monkeypatch, still_hello, DONE, DONE, DONE)
    summary, completed = dev.build(project, reg, ask_user=inputs(), findings="- Buttons do nothing")
    assert not completed and summary.startswith("Stopped: the problem is still there after 3 tries.")
    assert reg.get("test-app").status == "qa_failed"
