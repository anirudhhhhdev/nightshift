# Deployment
- Live since 2026-12-27: https://nightshift-vqtt.onrender.com, a free Render web service (dashboard and worker together) and a free PostgreSQL 18, made from `render.free.yaml`.
- A push to `main` deploys by itself once CI passes.
- **Render deletes the free database about 30 days after 2026-12-27.** Move to the paid setup or save the data before then.
- The always-on setup is `render.yaml` (worker $7, PostgreSQL $6). It is not approved.
- Setting names: `DATABASE_URL`, `APP_SECRET`, `SETUP_TOKEN`, `ANTHROPIC_API_KEY`, and the optional ones in `docs/SETUP.md`.
