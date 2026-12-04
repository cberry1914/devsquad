# DevSquad

A sequential multi-agent dev team (orchestrator, architect, developer, QA, security, instructor) that builds apps from a prompt. Designed to run on low-end machines.

## Setup (Windows or Linux)
```
python -m venv .venv
# Windows: .venv\Scripts\activate    Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env     # Windows: copy .env.example .env  (then add your API key)
devsquad                 # or: python -m devsquad
```

## Test
```
pytest
```

## Status
Foundation only: CLI menu, project registry, LLM connection check. Agent pipeline comes next.
