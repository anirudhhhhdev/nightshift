# Architecture

## The parts you asked for, and where they are

| Component | Where |
| --- | --- |
| AI agent engine | `engine.py`, on Claude Managed Agents |
| Cloud execution worker | `worker.py`, started by `__main__.py` |
| Persistent task queue | `tasks` table, `CLAIM` in `store.py` |
| Project memory | `project_memory` table, and notes the agent keeps in each repository |
| GitHub integration | `github.py`, a GitHub App |
| Deployment manager | `hosts.py`, and the deploy stage in `worker.py` |
| Recovery engine | leases, `Store.once`, `reconcile`, `recovery_log` table |
| Monitoring and notifications | `workers` and `notifications` tables, `notify.py`, `/healthz` |
| Approvals | `approvals` table, `risk.py` |
| Dashboard | `web.py` and `templates/` |

## Why Managed Agents and not the Agent SDK

The Agent SDK runs inside our own server. Its documentation suggests 1 GB of memory per agent, and its state is lost when the server restarts. Render's cheapest worker has 512 MB. With Managed Agents the agent's state is kept by Anthropic, a killed worker loses nothing, and the platform itself enforces the spending limit. The price is that it is a beta product, it adds $0.08 per running hour, and Anthropic keeps the session history until it is deleted.

## One task, step by step

1. **Prepare**: check the budget, and note the commit to start from.
2. **Agent**: start one session. Watch it, record its progress, and pass on questions to the owner.
3. **Publish**: collect the commits as a git bundle, check that history was not rewritten, scan every commit for secrets, push to the task's branch and open a pull request.
4. **CI**: wait for the checks. A failure goes back to the same agent with the log, at most three times.
5. **Merge**: ask the owner where needed, then merge exactly the commit that was checked.
6. **Deploy**: follow Render and Vercel, then open the production addresses. A failure creates one repair task, never a chain of them.

## Rules that hold with any number of workers

- **One worker per task.** A claim uses `FOR UPDATE SKIP LOCKED` and gives a 90-second lease that the worker keeps renewing.
- **One active task per project.** A unique index in the database enforces it, so two agents never change the same project together.
- **A presumed-dead worker cannot write.** Every claim raises a counter, and every write must carry the current one.
- **Outside actions happen once.** Starting a session, sending a message, opening a pull request and merging are written down before and after. If the second note is missing, the worker looks at the real world before it does anything again.
- **Retries wait longer each time** (15 seconds up to 15 minutes). After five in a row the task fails and is marked as a dead letter.

## Limits worth knowing

- The agent does not connect to production databases. Migrations travel through the repository like any other change.
- The GitHub App has no right to change workflow files, so GitHub refuses pushes that touch `.github/workflows`.
- Restarting the worker from the dashboard needs a host that starts it again. Render does.
- Anyone who knows a username can lock its login for 15 minutes with wrong passwords. Signed-in browsers are not affected.
- `ANTHROPIC_API_KEY` and hosting tokens live only in the host's environment settings. The GitHub App's key is encrypted in the database with `APP_SECRET`.
