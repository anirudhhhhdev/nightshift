# Testing (2026-12-28)
- `pytest -n 4`: passes. 97 tests. Real PostgreSQL, MongoDB and git; Claude, GitHub, Render, Vercel, Supabase and Firebase simulated by `tests/fakes.py`.
- Dashboard driven in Chromium: login, pause, resume, approve, stop and auto-refresh work; no sideways scrolling at 390 px.
- `tests/rehearsal.py`: passes, but with the full `python:3.13` image, because the session that ran it could not reach Debian's package server. CI has since built the real Dockerfile, and Render runs it.
- Live site: health, sign-in page, redirects for strangers, wrong setup code and unsigned webhook all behave correctly.
- New screens driven in Chromium on 2026-12-28: connecting a database, changing a setting, answering a rollback offer. No sideways scrolling at 390 px.
- Not tested: real Claude, real GitHub App, real Render or Vercel changes, real Supabase or Firebase, notifications to a real channel.
