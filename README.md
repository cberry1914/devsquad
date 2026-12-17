# DevSquad

A sequential multi-agent dev team (orchestrator, architect, developer, QA, security, instructor) that builds apps from a prompt. Designed to run free and locally on low-end machines.

## Setup (Windows or Linux)
```
python -m venv .venv
# Windows: .venv\Scripts\activate    Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"
ollama pull qwen2.5-coder:7b        # or qwen2.5-coder:3b on a weak laptop
cp .env.example .env                # Windows: copy .env.example .env
devsquad                            # or: python -m devsquad
```
Use menu option "Test LLM connection" to confirm Ollama and the model are ready.

## Models
Each agent can use `ollama` (free, local) or `anthropic` (paid API). See `.env.example`.

## Test
```
pytest
```

## Status
Orchestrator (spec), Architect (stack gate + ADR), Developer (builds the app, fixes QA findings), QA (checks the running app against the spec, saves a report and regression tests), local-model support. Security (code scanners, runtime checks, quote-checked AI review) is built. The instructor (answers questions from the app's own files, writes the documentation) is built. Docker comes next.

## Menus
Main menu: New app, Open an app, Tools and settings, Quit. Opening an app shows its progress and one recommended next step. 'Report or fix problems' lets you describe bugs you find; the developer fixes them and QA guards against them coming back.

## Browser testing
Set it up once under Tools and settings (it installs jsdom, about 25 MB, into `workspace/.tools`; Node.js is required).
After that the developer checks that pages run without script errors, and QA clicks every button, runs
click-and-check scenarios, and flags pages whose buttons do nothing. jsdom simulates a browser; it does not draw pages.
