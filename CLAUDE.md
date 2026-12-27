# Nightshift: instructions for Claude Code sessions

An always-on autonomous developer. Python worker and FastAPI dashboard, PostgreSQL, Claude Managed Agents. The owner is a beginner: explain changes in simple words.

1. Start with `project/SESSION_HANDOFF.md`, `project/NEXT_ACTIONS.md` and `project/BLOCKERS.md`, then check the real state (git, CI, Render) before trusting them.
2. Verify, update the matching `project/` files, commit and push after each significant task.

## Rules
- Needs the owner's approval: paid services, deleting data, changing repository visibility, domain changes, new external accounts.
- No secret values in any file. Never rewrite or force-push history. Never weaken a test or a check.
- Never claim that something ran for real when it ran against `tests/fakes.py`.
- A new outside action goes through `Store.once` with a `find`. A new write to a held task goes through `Store.save`.
- `schema.sql` runs at every start, so it may only add things and must be safe to repeat.

## Commands
- `ruff check .` and `pytest -n 4` (needs the database container from the README)
- `docker build -t nightshift . && PYTHONPATH=. python tests/rehearsal.py nightshift`
