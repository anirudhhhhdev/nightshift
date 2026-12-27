# Nightshift

An autonomous software developer that lives in the cloud. You give it a task for one of your GitHub repositories. It reads the code, makes the change, runs the tests, opens a pull request, fixes failing checks, asks you before anything risky, merges, and checks that production still works. Your computer can be off the whole time.

**Status: a free trial is live at <https://nightshift-vqtt.onrender.com>. The tests use simulated Claude and GitHub APIs. It has never yet run a task with real Claude.** See [what is proven](#what-is-proven).

## How it works

```mermaid
flowchart LR
  You -->|tasks, approvals| D[Dashboard]
  D <--> P[(PostgreSQL<br/>queue, memory, logs)]
  P <--> W[Worker<br/>never sleeps]
  W -->|starts and watches| C[Claude agent<br/>in Anthropic's sandbox]
  C -->|finished commits| W
  W -->|checks, then pushes| G[GitHub]
  G --> H[Render / Vercel]
  W -->|checks the deploy| H
```

- **The Claude agent** runs on [Claude Managed Agents](https://platform.claude.com/docs/en/managed-agents/overview). Anthropic hosts the agent's loop and its sandbox, so the agent keeps working even while our worker restarts. It can read the repository but cannot push.
- **The worker** takes tasks from the queue in small steps and saves after each one. If it is killed, the next one looks at the real state of GitHub and the agent, then carries on.
- **PostgreSQL** holds the queue, project memory, approvals, costs and logs.
- **The dashboard** shows everything and has the controls.

A task goes through: prepare, agent, publish, CI, merge, deploy. Details are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Safety

- It never forces a push, and pushes only to its own `nightshift/task-…` branches.
- Every commit is scanned for secrets before it leaves the worker.
- Merging into a public repository, database deletions, and changes to infrastructure, domains or CI always wait for your approval.
- Each task has a spending limit that Anthropic enforces ($2 by default). The month has one too ($10 by default).
- With no tasks it stays idle and spends no API credit.

## Costs

| Part | Price |
| --- | --- |
| Render worker, always on | $7 a month |
| Render PostgreSQL | $6 a month |
| Dashboard on Render's free plan | $0 |
| Claude | per use: tokens plus $0.08 per hour the agent is running |

Host prices were read from Render on 2026-12-26. A claude.ai subscription does not cover this; it needs its own API key.

## What is proven

| Claim | Evidence |
| --- | --- |
| Whole tasks, approvals, CI fixes, budgets and retries work | automated tests, with **simulated** Claude and GitHub APIs |
| A worker killed at the worst moment never starts a second session, pull request or merge | tests that kill real worker processes |
| The container recovers from a kill inside 512 MB of memory | [saved rehearsal output](docs/results/rehearsal-2026-12-27.txt), simulated APIs |
| The site and worker run on Render | live checks on 2026-12-27: worker online, pages closed to strangers |
| Claude does good work on real tasks | **not tested yet** |
| It runs with your computer off | **not tested yet**, see [the test plan](docs/INDEPENDENCE_TEST.md) |

## Run it

To host it, follow [docs/SETUP.md](docs/SETUP.md). To run the tests:

```bash
pip install -r requirements-dev.txt
docker run -d --name nspg -e POSTGRES_PASSWORD=test -p 55432:5432 postgres:17-alpine
pytest -n 4
```
