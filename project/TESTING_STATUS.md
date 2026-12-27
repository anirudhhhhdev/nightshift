# Testing (2026-12-27)
- `pytest -n 4`: passes. Real PostgreSQL and git; Claude and GitHub simulated by `tests/fakes.py`.
- Dashboard driven in Chromium: login, pause, resume, approve, stop and auto-refresh work; no sideways scrolling at 390 px.
- `tests/rehearsal.py`: passes, but with the full `python:3.13` image, because the session that ran it could not reach Debian's package server. CI has since built the real Dockerfile, and Render runs it.
- Live site: health, sign-in page, redirects for strangers, wrong setup code and unsigned webhook all behave correctly.
- Not tested: real Claude, real GitHub App, notifications to a real channel.
