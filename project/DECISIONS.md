# Decisions
- Claude Managed Agents as the engine, not the Agent SDK: see `docs/ARCHITECTURE.md`.
- The agent cannot push. It hands over a git bundle, and the worker checks it first.
- PostgreSQL is the queue. No Redis, because one database is enough and cheaper.
- Small steps with saved state instead of long-running jobs, so that a crash costs one step.
- A GitHub App instead of a personal token: short-lived tokens, limited to chosen repositories.
