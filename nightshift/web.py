"""The dashboard. Owners control everything; viewers can only look."""
import datetime as dt
import hashlib
import hmac
import json
import pathlib
import re
import secrets
import threading
import time
from urllib.parse import urlsplit

from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import databases, notify
from .errors import Blocked, Permanent, Transient
from .github import GitHub, manifest
from .hosts import NAMES, Hosts

HERE = pathlib.Path(__file__).parent
COOKIE, DAYS = "nightshift_session", 7
hasher = PasswordHasher()
NOBODY = hasher.hash(secrets.token_hex(16))  # checked when the user does not exist, so that timing says nothing


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def ago(value):
    if not value:
        return "never"
    s = max(0, int((dt.datetime.now(dt.UTC) - value).total_seconds()))
    for size, unit in ((86400, "d"), (3600, "h"), (60, "min")):
        if s >= size:
            return f"{s // size} {unit} ago"
    return f"{s} s ago"


def cents(text, low=5, high=100_000):
    try:
        value = round(float(text) * 100)
    except ValueError:
        value = -1
    if not low <= value <= high:
        raise HTTPException(400, f"Enter an amount between ${low / 100:.2f} and ${high / 100:.0f}")
    return value


def public_url(url):
    p = urlsplit(url)
    host = p.hostname or ""
    if p.scheme != "https" or p.username or "." not in host or host.endswith((".internal", ".local")) or re.fullmatch(r"[\d.]+|\[.*\]", host):
        raise HTTPException(400, f"{url} is not a public https address")
    return url


def create_app(config, store, watch=True):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    pages = Jinja2Templates(directory=HERE / "templates")
    pages.env.filters |= {"ago": ago, "usd": lambda c: f"${(c or 0) / 100:.2f}", "words": lambda s: s.replace("_", " ").lower()}
    github, hosts = GitHub(config, store), Hosts(config)
    secure = config.public_url.startswith("https://")
    host_cache = {}
    store.set("public_url", config.public_url)

    if watch:  # the web process watches the worker, so that a dead worker is reported by something that is alive
        def patrol():
            while True:
                time.sleep(30)
                try:
                    for w in store.crashed_workers():
                        store.notify("worker_crash", f"Worker {w['id']} stopped without warning.", f"crash:{w['id']}")
                    notify.flush(store)
                except Exception:
                    pass
        threading.Thread(target=patrol, daemon=True).start()

    # who is asking
    def visitor(request: Request):
        token = request.cookies.get(COOKIE)
        user = token and store.one(
            "SELECT u.id, u.username, u.role, w.csrf FROM web_sessions w JOIN users u ON u.id=w.user_id WHERE w.token_hash=%s AND w.expires_at>now()", digest(token)
        )
        if not user:
            raise HTTPException(303, headers={"Location": "/login"})
        return user

    async def owner(request: Request, user=Depends(visitor)):
        if user["role"] != "owner":
            raise HTTPException(403, "Only an owner can do this")
        sent = (await request.form()).get("csrf", "")
        if not hmac.compare_digest(str(sent), user["csrf"]):
            raise HTTPException(403, "This page is out of date. Reload it and try again.")
        return user

    def show(request, name, user=None, status=200, **data):
        return pages.TemplateResponse(request, name, {"user": user, **data}, status_code=status)

    def back(url):
        return RedirectResponse(url, 303)

    @app.middleware("http")
    async def headers(request, call_next):
        response = await call_next(request)
        form = f"'self' {config.github_web_url}"
        response.headers["Content-Security-Policy"] = f"default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; img-src 'self' data:; form-action {form}; frame-ancestors 'none'; base-uri 'none'"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        if secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        if not request.url.path.startswith("/static"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(StarletteHTTPException)
    async def problem(request, e):
        if e.status_code == 303:
            return RedirectResponse(e.headers["Location"], 303)
        return show(request, "error.html", status=e.status_code, message=e.detail)

    # sign in
    def sign_in(user_id):
        token = secrets.token_urlsafe(32)
        store.run("INSERT INTO web_sessions VALUES (%s,%s,%s,now()+%s*interval '1 day')", digest(token), user_id, secrets.token_urlsafe(24), DAYS)
        response = back("/")
        response.set_cookie(COOKIE, token, max_age=DAYS * 86400, httponly=True, secure=secure, samesite="lax")
        return response

    def limit(key, most=8):
        n = store.one("SELECT count(*) AS n FROM login_attempts WHERE ip=%s AND at > now()-interval '15 minutes'", key)["n"]
        if n >= most:
            raise HTTPException(429, "Too many attempts. Wait 15 minutes.")
        store.run("INSERT INTO login_attempts(ip) VALUES (%s)", key)

    def new_password(password):
        if len(password) < 12:
            raise HTTPException(400, "Use a password of at least 12 characters")
        return hasher.hash(password)

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request):
        return show(request, "login.html", setup=not store.one("SELECT 1 AS x FROM users LIMIT 1"))

    @app.post("/setup")
    def setup(username: str = Form(max_length=60), password: str = Form(max_length=200), token: str = Form(max_length=300)):
        limit("setup")
        if not config.setup_token or not hmac.compare_digest(token.strip().encode(), config.setup_token.encode()):
            raise HTTPException(403, "That setup code is not right")
        row = store.one(
            "INSERT INTO users(username,password_hash,role) SELECT %s,%s,'owner' WHERE NOT EXISTS (SELECT 1 FROM users) RETURNING id", username.strip(), new_password(password)
        )
        if not row:
            raise HTTPException(403, "Setup is already done")
        store.audit(username, "created the owner account")
        return sign_in(row["id"])

    @app.post("/login")
    def login(username: str = Form(max_length=60), password: str = Form(max_length=200)):
        limit(f"login:{username.strip()}")
        user = store.one("SELECT * FROM users WHERE username=%s", username.strip())
        try:
            hasher.verify(user["password_hash"] if user else NOBODY, password)
        except Argon2Error:
            raise HTTPException(403, "Wrong username or password") from None
        if not user:
            raise HTTPException(403, "Wrong username or password")
        store.run("DELETE FROM login_attempts WHERE ip=%s", f"login:{username.strip()}")
        store.audit(user["username"], "signed in")
        return sign_in(user["id"])

    @app.post("/logout")
    async def logout(request: Request, user=Depends(visitor)):
        if hmac.compare_digest(str((await request.form()).get("csrf", "")), user["csrf"]):
            store.run("DELETE FROM web_sessions WHERE token_hash=%s", digest(request.cookies[COOKIE]))
        return back("/login")

    # what the pages show
    def worker_state():
        w = store.one("SELECT *, stopped_at IS NULL AND heartbeat_at > now()-interval '2 minutes' AS alive FROM workers ORDER BY heartbeat_at DESC LIMIT 1")
        return w or {"alive": False, "heartbeat_at": None, "id": None, "current_task": None}

    def deploys(project):
        """Host status, remembered for a minute so that an open dashboard does not hammer their APIs."""
        cached = host_cache.get(project["id"])
        if cached and cached[0] > time.time():
            return cached[1]
        try:
            found = []
            for h in hosts.connected(project):
                live, before = hosts.versions(project, h)
                newest = next(iter(hosts.deploys(project, h)), None)
                found.append({"key": h, "host": NAMES[h], "raw": newest["raw"] if newest else "never deployed", "live": live, "before": before})
        except Transient as e:
            found = [{"key": None, "host": "Host", "raw": str(e), "live": None, "before": None}]
        host_cache[project["id"]] = (time.time() + 60, found)
        return found

    def missing():
        """What the agent still needs before it can work, in order."""
        needs = []
        if not config.anthropic_api_key:
            needs.append("Set ANTHROPIC_API_KEY in the host's environment settings. Until then no task can run.")
        if not store.one("SELECT 1 AS x FROM credentials WHERE name='github_app'"):
            needs.append("Connect GitHub on the Settings page.")
        return needs

    def money():
        spent, limit_ = store.month_spent(), store.get("monthly_budget_cents")
        return {"spent": spent, "limit": limit_, "left": max(0, limit_ - spent), "percent": min(100, round(100 * spent / limit_)) if limit_ else 100}

    @app.get("/healthz")
    def healthz():
        """For the host and for outside monitors. It reveals only whether the parts are alive."""
        return {"web": "ok", "worker": "online" if worker_state()["alive"] else "offline"}

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request, user=Depends(visitor)):
        projects = store.all(
            """SELECT p.*, count(t.id) FILTER (WHERE t.status='COMPLETED') AS done, count(t.id) FILTER (WHERE t.status='FAILED') AS failed,
                 count(t.id) FILTER (WHERE t.status NOT IN ('COMPLETED','FAILED')) AS open,
                 (SELECT stage FROM tasks a WHERE a.project_id=p.id AND a.status IN ('RUNNING','RECOVERING') LIMIT 1) AS stage
               FROM projects p LEFT JOIN tasks t ON t.project_id=p.id GROUP BY p.id ORDER BY p.name"""
        )
        tasks = store.all(
            """SELECT t.*, p.name AS project FROM tasks t JOIN projects p ON p.id=t.project_id
               ORDER BY array_position(ARRAY['WAITING_FOR_APPROVAL','RUNNING','RECOVERING','BLOCKED','QUEUED','PAUSED','PENDING','FAILED','COMPLETED'], t.status), t.priority, t.id DESC LIMIT 40"""
        )
        use = store.one("SELECT count(*) AS sessions, coalesce(sum(active_seconds),0) AS seconds, coalesce(sum(input_tokens+output_tokens),0)::bigint AS tokens FROM usage_records WHERE created_at >= date_trunc('month', now())")
        return show(
            request, "home.html", user, worker=worker_state(), projects=projects, tasks=tasks, use=use, money=money(), needs=missing(), paused=store.get("agent_paused"),
            queued=store.one("SELECT count(*) AS n FROM tasks WHERE status='QUEUED'")["n"],
            running=store.one("SELECT t.*, p.name AS project FROM tasks t JOIN projects p ON p.id=t.project_id WHERE t.status IN ('RUNNING','RECOVERING') ORDER BY t.lease_expires_at DESC NULLS LAST LIMIT 1"),
            changes=store.all("SELECT a.*, p.name AS project FROM host_actions a JOIN projects p ON p.id=a.project_id WHERE a.status='waiting' ORDER BY a.id"),
            approvals=store.all("SELECT a.*, t.title FROM approvals a JOIN tasks t ON t.id=a.task_id WHERE a.status='pending' ORDER BY a.id"),
        )  # fmt: skip

    @app.get("/projects/{project_id}", response_class=HTMLResponse)
    def project_page(request: Request, project_id: int, user=Depends(visitor)):
        project = store.project(project_id) or missing_page()
        return show(
            request, "project.html", user, project=project, deploys=deploys(project), memory=store.memory(project_id, 200),
            tasks=store.all("SELECT * FROM tasks WHERE project_id=%s ORDER BY id DESC LIMIT 100", project_id),
            changes=store.all("SELECT * FROM host_actions WHERE project_id=%s ORDER BY id DESC LIMIT 15", project_id),
            database=store.one("SELECT * FROM project_databases WHERE project_id=%s", project_id), kinds=databases.KINDS,
            schedules=store.all("SELECT * FROM schedules WHERE project_id=%s ORDER BY id", project_id),
        )  # fmt: skip

    def missing_page():
        raise HTTPException(404, "There is nothing here")

    @app.get("/tasks/{task_id}", response_class=HTMLResponse)
    def task_page(request: Request, task_id: int, user=Depends(visitor)):
        task = store.task(task_id) or missing_page()
        return show(
            request, "task.html", user, task=task, project=store.project(task["project_id"]),
            events=store.all("SELECT * FROM task_events WHERE task_id=%s ORDER BY id DESC LIMIT 300", task_id),
            recovery=store.all("SELECT * FROM recovery_log WHERE task_id=%s ORDER BY id DESC", task_id),
            approvals=store.all("SELECT * FROM approvals WHERE task_id=%s ORDER BY id DESC", task_id),
            cost=store.one("SELECT coalesce(sum(cost_cents),0)::int AS cents, coalesce(sum(active_seconds),0) AS seconds FROM usage_records WHERE task_id=%s", task_id),
        )  # fmt: skip

    @app.get("/logs", response_class=HTMLResponse)
    def logs(request: Request, user=Depends(visitor)):
        return show(
            request, "logs.html", user, audit=store.all("SELECT * FROM audit_log ORDER BY id DESC LIMIT 100"), recovery=store.all("SELECT * FROM recovery_log ORDER BY id DESC LIMIT 100"),
            events=store.all("SELECT * FROM task_events ORDER BY id DESC LIMIT 200"), notes=store.all("SELECT * FROM notifications ORDER BY id DESC LIMIT 50"),
        )  # fmt: skip

    @app.get("/settings", response_class=HTMLResponse)
    def settings(request: Request, user=Depends(visitor)):
        try:
            slug = github.app["slug"]
        except Blocked:
            slug = None
        configured = {
            "Claude API key": bool(config.anthropic_api_key), "GitHub App": bool(slug), "Render API key (optional)": bool(config.render_api_key),
            "Vercel token (optional)": bool(config.vercel_token), "Notifications (optional)": ", ".join(notify.channels(config)),
        }  # fmt: skip
        state = hmac.new(config.app_secret.encode(), user["csrf"].encode(), "sha256").hexdigest()
        return show(
            request, "settings.html", user, configured=configured, slug=slug, money=money(), model=config.model, effort=config.effort, github_web=config.github_web_url,
            milestones=store.get("milestone_alerts"), state=state, manifest=json.dumps(manifest(config.public_url)), users=store.all("SELECT id, username, role FROM users ORDER BY id"),
        )  # fmt: skip

    # controls
    @app.post("/agent/{action}")
    def agent(action: str, user=Depends(owner)):
        if action == "pause":
            store.set("agent_paused", True)
            store.run("""UPDATE tasks SET control='pause', checkpoint=checkpoint || '{"paused_by":"all"}' WHERE status IN ('RUNNING','RECOVERING') AND control IS NULL""")
        elif action == "resume":
            store.set("agent_paused", False)
            store.run("UPDATE tasks SET status='QUEUED', next_check_at=now(), checkpoint=checkpoint - 'paused_by' WHERE status='PAUSED' AND checkpoint->>'paused_by'='all'")
        elif action == "restart":
            store.set("restart_after", time.time())
        else:
            missing_page()
        store.audit(user["username"], f"{action} agent")
        return back("/")

    @app.post("/projects")
    def add_project(repo: str = Form(max_length=200), name: str = Form("", max_length=100), goal: str = Form("", max_length=5000), health_urls: str = Form("", max_length=1000),
                    render_service_id: str = Form("", max_length=60), vercel_project_id: str = Form("", max_length=60), env_var_names: str = Form("", max_length=1000),
                    auto_merge: bool = Form(False), watch_github: bool = Form(False), auto_start: bool = Form(False), user=Depends(owner)):  # fmt: skip
        repo = repo.strip().removeprefix("https://github.com/").removesuffix(".git").strip("/")
        if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", repo):
            raise HTTPException(400, "Write the repository as owner/name")
        names = env_var_names.replace(",", " ").split()
        if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", n) for n in names):
            raise HTTPException(400, "Enter only the names of environment variables, never their values")
        row = store.one(
            """INSERT INTO projects(name,repo,goal,health_urls,render_service_id,vercel_project_id,env_var_names,auto_merge,watch_github,auto_start) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (repo) DO UPDATE SET name=excluded.name, goal=excluded.goal, health_urls=excluded.health_urls, render_service_id=excluded.render_service_id,
                 vercel_project_id=excluded.vercel_project_id, env_var_names=excluded.env_var_names, auto_merge=excluded.auto_merge, auto_start=excluded.auto_start,
                 watch_since=CASE WHEN excluded.watch_github AND NOT projects.watch_github THEN now() ELSE projects.watch_since END, watch_github=excluded.watch_github RETURNING id""",
            name.strip() or repo.split("/")[1], repo, goal, [public_url(u) for u in health_urls.split()], render_service_id.strip() or None, vercel_project_id.strip() or None, names, auto_merge, watch_github, auto_start,
        )  # fmt: skip
        host_cache.pop(row["id"], None)
        store.audit(user["username"], "saved project", repo)
        return back(f"/projects/{row['id']}")

    @app.post("/projects/{project_id}/deployments")
    def change_host(project_id: int, host: str = Form(pattern="^(render|vercel)$"), operation: str = Form(pattern="^(deploy|rollback|set_env)$"), target: str = Form("", max_length=100),
                    name: str = Form("", max_length=64), value: str = Form("", max_length=20000), user=Depends(owner)):  # fmt: skip
        """The owner asks for it here, so it needs no second approval."""
        project = store.project(project_id) or missing_page()
        if host not in hosts.connected(project):
            raise HTTPException(400, f"{NAMES[host]} is not connected to this project")
        params, summary = {}, f"Deploy the newest {project['default_branch']} to {NAMES[host]}"
        if operation == "set_env":
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name) or not value.strip():
                raise HTTPException(400, "Give the setting a name made of letters, digits and _, and a value")
            params, summary = {"name": name}, f"Set {name} on {NAMES[host]} and deploy the same version again"
        elif operation == "rollback":
            try:
                live, before = hosts.versions(project, host)
            except Transient as e:
                raise HTTPException(502, f"{e}. Try again in a minute.") from e
            if not before or before["id"] != target:
                raise HTTPException(409, "The versions have changed since this page was loaded. Reload it and look again.")
            params, summary = {"from": live["id"], "target": target}, f"Put {NAMES[host]} back from {(live['sha'] or live['id'])[:7]} to {(before['sha'] or before['id'])[:7]}"
        if store.one("SELECT 1 AS x FROM host_actions WHERE project_id=%s AND host=%s AND status IN ('approved','running','following')", project_id, host):
            raise HTTPException(409, f"Another change on {NAMES[host]} is still running. Wait until it is done.")
        store.ask_host(project_id, host, operation, summary, approved=True, by=user["username"], params=params, secret=value if operation == "set_env" else None)
        host_cache.pop(project_id, None)
        store.audit(user["username"], summary, project["name"])
        return back(f"/projects/{project_id}")

    @app.post("/deployments/{action_id}/{decision}")
    def decide_change(action_id: int, decision: str, user=Depends(owner)):
        if decision not in ("approve", "reject"):
            missing_page()
        row = store.one(
            "UPDATE host_actions SET status=%s, decided_by=%s, next_check_at=now(), finished_at=CASE WHEN %s THEN NULL ELSE now() END WHERE id=%s AND status='waiting' RETURNING summary, task_id",
            "approved" if decision == "approve" else "rejected", user["username"], decision == "approve", action_id,
        )  # fmt: skip
        if not row:
            raise HTTPException(409, "This was already answered")
        store.audit(user["username"], f"{decision} change", row["summary"])
        return back("/")

    @app.post("/projects/{project_id}/database")
    def save_database(project_id: int, kind: str = Form(max_length=20), connection: str = Form(max_length=20000), key: str = Form("", max_length=5000), user=Depends(owner)):
        project = store.project(project_id) or missing_page()
        try:
            saved = databases.clean(kind, connection, key)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        store.put_credential(f"database:{project_id}", json.dumps(saved))
        store.run(
            """INSERT INTO project_databases(project_id,kind) VALUES (%s,%s) ON CONFLICT (project_id)
               DO UPDATE SET kind=excluded.kind, status='new', detail='', failures=0, checked_at=NULL, next_check_at=now()""",
            project_id, kind,
        )  # fmt: skip
        store.run("UPDATE projects SET database_kind=%s WHERE id=%s", databases.KINDS[kind], project_id)
        store.audit(user["username"], "connected database", project["name"])
        return back(f"/projects/{project_id}")

    @app.post("/projects/{project_id}/database/{action}")
    def database_action(project_id: int, action: str, user=Depends(owner)):
        if action == "check":
            store.run("UPDATE project_databases SET next_check_at=now() WHERE project_id=%s", project_id)
        elif action == "forget":
            store.run("DELETE FROM project_databases WHERE project_id=%s", project_id)
            store.run("DELETE FROM credentials WHERE name=%s", f"database:{project_id}")
        else:
            missing_page()
        store.audit(user["username"], f"{action} database connection", project_id)
        return back(f"/projects/{project_id}")

    @app.post("/projects/{project_id}/{action}")
    def project_action(project_id: int, action: str, user=Depends(owner)):
        if action not in ("pause", "resume"):
            missing_page()
        store.run("UPDATE projects SET paused=%s WHERE id=%s", action == "pause", project_id)
        if action == "pause":
            store.run("""UPDATE tasks SET control='pause', checkpoint=checkpoint || '{"paused_by":"project"}' WHERE project_id=%s AND status IN ('RUNNING','RECOVERING') AND control IS NULL""", project_id)
        else:
            store.run("UPDATE tasks SET status='QUEUED', next_check_at=now(), checkpoint=checkpoint - 'paused_by' WHERE project_id=%s AND status='PAUSED' AND checkpoint->>'paused_by'='project'", project_id)
        store.audit(user["username"], f"{action} project", project_id)
        return back(f"/projects/{project_id}")

    @app.post("/tasks")
    def add_task(project_id: int = Form(), title: str = Form(min_length=3, max_length=200), description: str = Form(min_length=3, max_length=20000), priority: int = Form(2, ge=0, le=5),
                 budget: str = Form("2.00"), max_minutes: int = Form(90, ge=5, le=720), hold: bool = Form(False), every_hours: int = Form(0, ge=0, le=8760), user=Depends(owner)):  # fmt: skip
        if not store.project(project_id):
            missing_page()
        amount = cents(budget)
        if every_hours:
            store.run("INSERT INTO schedules(project_id,title,description,every_hours,budget_cents,next_run_at) VALUES (%s,%s,%s,%s,%s,now())", project_id, title, description, every_hours, amount)
            store.audit(user["username"], "added schedule", title)
            return back(f"/projects/{project_id}")
        task_id = store.add_task(project_id, title, description, priority=priority, budget_cents=amount, max_minutes=max_minutes, hold=hold, created_by=user["username"])
        store.audit(user["username"], "added task", task_id)
        return back(f"/tasks/{task_id}")

    @app.post("/schedules/{schedule_id}/{action}")
    def schedule_action(schedule_id: int, action: str, user=Depends(owner)):
        row = store.one("UPDATE schedules SET enabled=%s, next_run_at=greatest(next_run_at, now()) WHERE id=%s RETURNING project_id", action == "enable", schedule_id) or missing_page()
        store.audit(user["username"], f"{action} schedule", schedule_id)
        return back(f"/projects/{row['project_id']}")

    @app.post("/tasks/{task_id}/{action}")
    def task_action(task_id: int, action: str, note: str = Form("", max_length=5000), budget: str = Form(""), user=Depends(owner)):
        task = store.task(task_id) or missing_page()
        if action in ("pause", "stop"):
            # A running task is asked to stop at its next step, so that its agent is interrupted too. An idle one changes at once.
            n = store.run("UPDATE tasks SET control=%s WHERE id=%s AND status IN ('RUNNING','RECOVERING')", action, task_id)
            if not n:
                status, error = ("PAUSED", None) if action == "pause" else ("FAILED", "Stopped by the owner")
                n = store.run("UPDATE tasks SET status=%s, error=%s WHERE id=%s AND status IN ('PENDING','QUEUED','BLOCKED','WAITING_FOR_APPROVAL','PAUSED')", status, error, task_id)
        elif action == "resume":
            amount = cents(budget) if budget else task["budget_cents"]
            if amount < task["budget_cents"]:
                raise HTTPException(400, "The budget of a started task can only be raised")
            cp = {k: v for k, v in task["checkpoint"].items() if k not in ("blocked", "paused_by", "nudges")}
            if task["stage"] == "AGENT" and cp.get("session_id") and (note.strip() or task["checkpoint"].get("blocked")):
                cp["say"] = {"text": f"The owner answers: {note.strip() or 'Try again now.'}\n\nContinue the task."}
            if task["status"] == "FAILED" and "round" in cp:  # continuing a failed task allows it fresh tries
                cp |= {"round_limit": cp["round"] + 3, "attempt_base": cp["attempt"] - 1}
            n = store.run(
                "UPDATE tasks SET status='QUEUED', next_check_at=now(), retry_count=0, error=NULL, blocked_on=NULL, dead_lettered_at=NULL, budget_cents=%s, checkpoint=%s WHERE id=%s AND status IN ('PENDING','PAUSED','BLOCKED','FAILED') AND stage<>'DEPLOY'",
                amount, json.dumps(cp), task_id,
            )  # fmt: skip
        else:
            missing_page()
        if not n:
            raise HTTPException(409, "The task has moved on, so this no longer applies")
        store.log(task_id, f"{user['username']}: {action}")
        store.audit(user["username"], f"{action} task", task_id)
        return back(f"/tasks/{task_id}")

    @app.post("/approvals/{approval_id}/{decision}")
    def decide(approval_id: int, decision: str, user=Depends(owner)):
        if decision not in ("approve", "reject"):
            missing_page()
        row = store.decide(approval_id, decision == "approve", user["username"])
        if not row:
            raise HTTPException(409, "This was already answered")
        store.audit(user["username"], f"{decision} request", approval_id)
        store.log(row["task_id"], f"{user['username']}: {decision}d request {approval_id}" if decision == "approve" else f"{user['username']}: rejected request {approval_id}")
        return back("/")

    @app.post("/settings/budget")
    def set_budget(amount: str = Form(), user=Depends(owner)):
        store.set("monthly_budget_cents", cents(amount, low=0))
        store.run("UPDATE tasks SET next_check_at=now() WHERE status='BLOCKED' AND blocked_on='monthly_budget'")
        store.audit(user["username"], "set monthly budget", amount)
        return back("/settings")

    @app.post("/settings/alerts")
    def set_alerts(milestones: bool = Form(False), user=Depends(owner)):
        store.set("milestone_alerts", milestones)
        store.audit(user["username"], "turned milestone alerts " + ("on" if milestones else "off"))
        return back("/settings")

    @app.post("/settings/users")
    def add_user(username: str = Form(min_length=2, max_length=60), password: str = Form(max_length=200), role: str = Form(pattern="^(owner|viewer)$"), user=Depends(owner)):
        row = store.one("INSERT INTO users(username,password_hash,role) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id", username.strip(), new_password(password), role)
        if not row:
            raise HTTPException(409, "That username is taken")
        store.audit(user["username"], f"added {role}", username)
        return back("/settings")

    @app.post("/settings/users/{user_id}/remove")
    def remove_user(user_id: int, user=Depends(owner)):
        if user_id == user["id"]:
            raise HTTPException(400, "You cannot remove yourself")
        store.run("DELETE FROM users WHERE id=%s", user_id)
        store.audit(user["username"], "removed user", user_id)
        return back("/settings")

    # GitHub
    @app.get("/github/created")
    def github_created(code: str, state: str = "", user=Depends(visitor)):
        expected = hmac.new(config.app_secret.encode(), user["csrf"].encode(), "sha256").hexdigest()
        if user["role"] != "owner" or not hmac.compare_digest(state, expected) or not re.fullmatch(r"[A-Za-z0-9_-]{8,200}", code):
            raise HTTPException(403, "This GitHub reply does not belong to your session. Start again from Settings.")
        try:
            slug = github.convert_manifest(code)
        except (Permanent, Transient) as e:
            raise HTTPException(502, "GitHub did not confirm the new App. Start again from Settings.") from e
        store.audit(user["username"], "connected GitHub App", slug)
        return back(f"{config.github_web_url}/apps/{slug}/installations/new")

    @app.post("/github/webhook")
    async def webhook(request: Request):
        """GitHub tells us that something changed. The worker then looks for itself; nothing in the message is trusted."""
        if int(request.headers.get("content-length") or 0) > 5_000_000:
            return JSONResponse({"error": "too large"}, 413)
        body = await request.body()
        try:
            key = github.app["webhook_secret"] or ""
        except Blocked:
            key = ""
        good = "sha256=" + hmac.new(key.encode(), body, "sha256").hexdigest()
        if not key or not hmac.compare_digest(good, request.headers.get("x-hub-signature-256", "")):
            return JSONResponse({"error": "bad signature"}, 401)
        repo = (json.loads(body).get("repository") or {}).get("full_name", "")
        store.run("UPDATE tasks t SET next_check_at=now() FROM projects p WHERE p.id=t.project_id AND p.repo=%s AND t.status='RUNNING' AND t.stage IN ('CI','DEPLOY') AND t.retry_count=0", repo)
        if request.headers.get("x-github-event") in ("issues", "check_suite", "push"):
            store.run("UPDATE projects SET next_watch_at=now() WHERE repo=%s", repo)
        return {"ok": True}

    return app
