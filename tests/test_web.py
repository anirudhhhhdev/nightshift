"""The dashboard: who may do what, and that its controls really move tasks."""
import hashlib
import hmac
import json
import re

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from nightshift.web import create_app

PASSWORD = "correct horse battery"


@pytest.fixture
def web(world):
    app = create_app(world.config, world.store, watch=False)
    return lambda: TestClient(app, follow_redirects=False)


def csrf(client, page="/settings"):
    return re.search(r'name="csrf" value="([^"]+)"', client.get(page).text)[1]


@pytest.fixture
def owner(web):
    c = web()
    assert c.post("/setup", data={"username": "me", "password": PASSWORD, "token": "setup-code"}).status_code == 303
    c.token = csrf(c)
    c.do = lambda path, **data: c.post(path, data={"csrf": c.token, **data})
    return c


@pytest.fixture
def viewer(web, owner):
    owner.do("/settings/users", username="guest", password=PASSWORD, role="viewer")
    c = web()
    assert c.post("/login", data={"username": "guest", "password": PASSWORD}).status_code == 303
    return c


def test_setup_needs_the_code_and_works_once(web):
    c = web()
    assert c.post("/setup", data={"username": "x", "password": PASSWORD, "token": "wrong"}).status_code == 403
    assert c.post("/setup", data={"username": "x", "password": "short", "token": "setup-code"}).status_code == 400
    assert c.post("/setup", data={"username": "me", "password": PASSWORD, "token": "setup-code"}).status_code == 303
    assert web().post("/setup", data={"username": "thief", "password": PASSWORD, "token": "setup-code"}).status_code == 403


def test_every_control_refuses_strangers_viewers_and_forged_requests(world, web, owner, viewer):
    project = world.project()
    world.store.add_task(project, "t", "d", hold=True)
    before = world.store.all("SELECT status FROM tasks")
    fields = {"repo": "a/b", "project_id": project, "title": "abc", "description": "abc", "amount": "1", "username": "zz", "password": PASSWORD, "role": "owner"}
    public = {"/setup", "/login", "/logout", "/github/webhook"}
    checked = 0
    for route in web().app.routes:
        if not isinstance(route, APIRoute) or "POST" not in route.methods or route.path in public:
            continue
        path = re.sub(r"\{(\w+)\}", lambda m: "1" if m[1].endswith("_id") else "pause", route.path)
        stranger = web().post(path, data=fields)
        assert stranger.status_code == 303 and stranger.headers["location"] == "/login", path
        assert viewer.post(path, data={**fields, "csrf": csrf(viewer, "/")}).status_code == 403, path
        assert owner.post(path, data=fields).status_code == 403, path  # no token, as a hostile site would send it
        assert owner.post(path, data={**fields, "csrf": "guess"}).status_code == 403, path
        checked += 1
    assert checked >= 10
    assert world.store.all("SELECT status FROM tasks") == before


def test_pages_need_a_login(web, owner):
    for page in ("/", "/projects/1", "/tasks/1", "/logs", "/settings", "/github/created?code=abcdefgh"):
        assert web().get(page).headers.get("location") == "/login", page


def test_password_guessing_is_stopped(web, owner):
    c = web()
    codes = [c.post("/login", data={"username": "me", "password": f"wrong {n}"}).status_code for n in range(10)]
    assert codes[0] == 403 and codes[-1] == 429
    assert c.post("/login", data={"username": "me", "password": PASSWORD}).status_code == 429


def test_logout_ends_the_session(web, owner):
    cookie = owner.cookies["nightshift_session"]
    owner.do("/logout")
    c = web()
    c.cookies.set("nightshift_session", cookie)
    assert c.get("/").headers["location"] == "/login"


def test_health_page_shows_a_dead_worker(world, web):
    assert web().get("/healthz").json()["worker"] == "offline"
    world.store.beat("w")
    assert web().get("/healthz").json() == {"web": "ok", "worker": "online"}
    world.store.run("UPDATE workers SET heartbeat_at=now()-interval '5 minutes'")
    assert web().get("/healthz").json()["worker"] == "offline"


def test_secrets_and_scripts_stay_out_of_pages(world, owner):
    task = world.store.add_task(world.project(), "<script>alert(1)</script>", "<img src=x onerror=alert(1)>")
    html = "".join(owner.get(p).text for p in ("/", "/settings", "/logs", f"/tasks/{task}", "/projects/1"))
    assert "<script>alert" not in html and "<img src=x" not in html
    for secret in ("test-key", "x" * 40, "setup-code", "PRIVATE KEY"):
        assert secret not in html
    policy = owner.get("/").headers["content-security-policy"]
    assert "script-src 'self'" in policy and "unsafe" not in policy
    assert "PRIVATE KEY" not in str(world.store.all("SELECT * FROM credentials"))


@pytest.mark.parametrize("bad", ["http://example.com", "https://10.0.0.1/x", "https://localhost/", "https://db.internal/", "https://user@example.com/"])
def test_health_addresses_must_be_public(owner, bad):
    assert owner.do("/projects", repo="acme/shop", health_urls=bad).status_code == 400


def test_project_takes_names_of_variables_only(owner):
    assert owner.do("/projects", repo="acme/shop", env_var_names="KEY=value").status_code == 400
    assert owner.do("/projects", repo="https://github.com/acme/shop", env_var_names="KEY, OTHER").status_code == 303


def test_a_whole_task_from_the_dashboard(world, owner):
    world.repo()
    owner.do("/projects", repo="acme/shop")
    where = owner.do("/tasks", project_id=1, title="Add a file", description="SCENARIO=ok", budget="2").headers["location"]
    world.drive(1, "WAITING_FOR_APPROVAL")
    assert "Approve" in owner.get("/").text and "pull/" in owner.get(where).text
    assert owner.do("/approvals/1/approve").status_code == 303
    assert owner.do("/approvals/1/approve").status_code == 409
    world.drive(1, "COMPLETED")
    assert "completed" in owner.get(where).text
    assert "approve request" in owner.get("/logs").text


def test_blocked_task_continues_with_the_owners_answer(world, owner):
    world.project()
    owner.do("/tasks", project_id=1, title="Weather", description="SCENARIO=blocked")
    world.drive(1, "BLOCKED")
    owner.do("/tasks/1/resume", note="The key is set now.", budget="3")
    world.drive(1, "COMPLETED")
    assert any("The key is set now." in str(e.get("content")) for e in world.state["sessions"][0]["events"])


def test_pause_everything_and_resume(world, owner):
    world.project()
    owner.do("/tasks", project_id=1, title="Slow", description="SCENARIO=ok WORK=2")
    w = world.worker()
    world.until(lambda: (w.turn(), world.store.task(1)["progress"] > 5)[1])
    owner.do("/agent/pause")
    world.until(lambda: (w.turn(), world.store.task(1)["status"] == "PAUSED")[1])
    world.store.add_task(1, "next", "SCENARIO=ok")
    assert not any(w.turn() for _ in range(5))
    world.until(lambda: world.state["sessions"][0]["status"] == "idle")
    owner.do("/agent/resume")
    world.drive(1, "COMPLETED")


def test_project_pause_and_resume(world, owner):
    world.project()
    owner.do("/tasks", project_id=1, title="Slow", description="SCENARIO=ok WORK=2")
    w = world.worker()
    world.until(lambda: (w.turn(), world.store.task(1)["progress"] > 5)[1])
    owner.do("/projects/1/pause")
    world.until(lambda: (w.turn(), world.store.task(1)["status"] == "PAUSED")[1])
    world.until(lambda: world.state["sessions"][0]["status"] == "idle")
    owner.do("/projects/1/resume")
    world.drive(1, "COMPLETED")


def test_stop_and_restart_worker(world, owner):
    world.project()
    owner.do("/tasks", project_id=1, title="Never", description="SCENARIO=ok", hold="true")
    assert world.store.task(1)["status"] == "PENDING"
    owner.do("/tasks/1/stop")
    assert world.store.task(1)["error"] == "Stopped by the owner"
    w = world.worker()
    owner.do("/agent/restart")
    w.turn()
    assert w.stopping.is_set()


def test_webhook_needs_a_valid_signature(world, web):
    project = world.project()
    task = world.store.add_task(project, "t", "d")
    world.store.run("UPDATE tasks SET status='RUNNING', stage='CI', next_check_at=now()+interval '1 hour'")
    body = json.dumps({"repository": {"full_name": "acme/shop"}}).encode()
    assert web().post("/github/webhook", content=body, headers={"x-hub-signature-256": "sha256=00"}).status_code == 401
    assert not world.store.claim("w")
    good = "sha256=" + hmac.new(b"hook", body, hashlib.sha256).hexdigest()
    assert web().post("/github/webhook", content=body, headers={"x-hub-signature-256": good}).status_code == 200
    assert world.store.claim("w")["id"] == task


def test_github_reply_must_belong_to_this_browser(owner):
    assert owner.get("/github/created?code=abcdefghij&state=forged").status_code == 403
