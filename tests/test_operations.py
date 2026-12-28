"""Changes on Render and Vercel, database checks, watching GitHub, milestone alerts. The hosts are simulated; PostgreSQL and MongoDB are real."""
import json
import os
import threading
import time

import pytest

from nightshift import databases
from nightshift.hosts import Hosts

MONGO = os.environ.get("TEST_MONGO_URL", "mongodb://root:test@localhost:55417")


def ask(world, pid, host, operation, **kw):
    return world.store.ask_host(pid, host, operation, "test change", approved=True, by="me", **kw)["id"]


def change(world, action_id):
    return world.store.one("SELECT * FROM host_actions WHERE id=%s", action_id)


def log_of(world, what):
    return [entry for name, entry in world.state["hosting"]["log"] if name == what]


# hosts
@pytest.mark.parametrize("host", ["render", "vercel"])
def test_broken_release_is_rolled_back_after_approval_and_the_repair_goes_live(world, host):
    pid, first = world.hosted(host)
    task = world.store.add_task(pid, "Add", "SCENARIO=ok")
    world.drive(task, "RUNNING", "COMPLETED")
    merged = world.until(lambda: world.worker().turn() is not None and world.store.task(task)["checkpoint"].get("merged_sha"))
    world.flags(broken=[merged])
    world.drive(task, "FAILED")
    offer = world.store.one("SELECT * FROM host_actions WHERE task_id=%s", task)
    assert (offer["status"], offer["operation"]) == ("waiting", "rollback")
    world.operations.host_actions()
    assert not log_of(world, f"{host} rollback"), "nothing may happen before the owner agrees"

    world.store.run("UPDATE host_actions SET status='approved' WHERE id=%s", offer["id"])
    done = world.settle(offer["id"], "done", "failed")
    assert done["status"] == "done", done["result"]
    live, before = Hosts(world.config).versions(world.store.project(pid), host)
    assert live["sha"] == first and before is None, "the broken version must not be offered as the one to go back to"

    # From here the host no longer publishes by itself. The repair must reach visitors all the same.
    repair = world.store.one("SELECT id FROM tasks WHERE parent_task_id=%s", task)["id"]
    fixed = world.drive(repair, "COMPLETED", "FAILED")
    assert fixed["status"] == "COMPLETED", fixed["error"]
    assert Hosts(world.config).versions(world.store.project(pid), host)[0]["sha"] == fixed["checkpoint"]["merged_sha"]
    assert len(log_of(world, "render deploy" if host == "render" else "vercel promote")) == 1


def test_rollback_is_dropped_when_another_version_went_live(world):
    pid, _ = world.hosted("render")
    world.http.post("/_push", json={"sha": "b" * 40})
    hosts = Hosts(world.config)
    live, before = world.until(lambda: (v := hosts.versions(world.store.project(pid), "render"))[1] and v)
    late = ask(world, pid, "render", "rollback", params={"from": "dep-older", "target": before["id"]})
    assert "different version is live" in world.settle(late, "failed", "done")["result"]
    assert not log_of(world, "render rollback")


@pytest.mark.parametrize("host", ["render", "vercel"])
def test_setting_is_applied_to_the_same_version_and_then_erased(world, host):
    pid, first = world.hosted(host)
    a = ask(world, pid, host, "set_env", params={"name": "WEATHER_KEY"}, secret="s3cret-value")
    assert "s3cret" not in str(change(world, a)), "stored encrypted"
    done = world.settle(a, "done", "failed")
    assert done["status"] == "done", done["result"]
    assert done["secret"] is None
    state = world.state["hosting"]
    assert state["env"] == {"WEATHER_KEY": "s3cret-value"}
    sent = log_of(world, f"{host} deploy")[0]
    assert (sent["commitId"] if host == "render" else sent["gitSource"]["sha"]) == first
    assert world.store.project(pid)["env_var_names"] == ["WEATHER_KEY"]
    for table in ("audit_log", "notifications", "project_memory", "task_events", "host_actions"):
        assert "s3cret" not in str(world.store.all(f"SELECT * FROM {table}")), table


def test_refused_setting_is_not_repeated_in_messages(world):
    pid, _ = world.hosted("render")
    world.flags(env_error=True)
    a = world.settle(ask(world, pid, "render", "set_env", params={"name": "K"}, secret="s3cret-value"), "failed", "done")
    assert a["status"] == "failed" and a["secret"] is None and "[hidden]" in a["result"] and "s3cret" not in str(a)


@pytest.mark.parametrize("operation", ["deploy", "rollback"])
def test_interrupted_change_is_not_done_twice(world, operation):
    """The host does the work, and the worker dies before it hears the answer."""
    pid, _ = world.hosted("render")
    params = {}
    if operation == "rollback":
        world.http.post("/_push", json={"sha": "b" * 40})
        hosts = Hosts(world.config)
        live, before = world.until(lambda: (v := hosts.versions(world.store.project(pid), "render"))[1] and v)
        params = {"from": live["id"], "target": before["id"]}
    a = ask(world, pid, "render", operation, params=params)
    world.flags(delay_host=8)
    p = world.spawn()
    world.until(lambda: log_of(world, f"render {operation}"))
    p.kill()
    p.wait()
    world.flags(delay_host=0)
    assert change(world, a)["status"] == "running"
    world.store.run("UPDATE host_actions SET next_check_at=now() WHERE id=%s", a)
    assert world.settle(a, "done", "failed")["status"] == "done"
    assert len(log_of(world, f"render {operation}")) == 1


def test_two_workers_do_one_change_once(world):
    pid, _ = world.hosted("render")
    a = ask(world, pid, "render", "deploy")
    threads = [threading.Thread(target=world.operations.host_actions) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    world.settle(a, "done")
    assert len(log_of(world, "render deploy")) == 1


def test_a_service_without_automatic_deploys_asks_before_deploying(world):
    pid, _ = world.hosted("render")
    world.flags(auto_deploy=False)
    task = world.store.add_task(pid, "Add", "SCENARIO=ok")
    done = world.drive(task, "COMPLETED")
    a = world.store.one("SELECT * FROM host_actions")
    assert (a["status"], a["operation"], a["params"]["sha"]) == ("waiting", "deploy", done["checkpoint"]["merged_sha"])
    assert not log_of(world, "render deploy")


# databases
def account(pem):
    return json.dumps({"type": "service_account", "project_id": "shop-1", "client_email": "a@shop-1.iam.gserviceaccount.com", "private_key": pem})


def test_postgresql_is_checked_without_the_right_to_write(world):
    saved = databases.clean("postgresql", world.config.database_url)
    assert "PostgreSQL 17" in databases.check("postgresql", saved)
    with pytest.raises(databases.Unhealthy) as e:
        databases.check("postgresql", {"connection": world.config.database_url.replace(":test@", ":wrong-secret@")})
    assert "refused the username or password" in str(e.value) and "wrong-secret" not in str(e.value)


def test_mongodb_is_checked():
    assert databases.check("mongodb", databases.clean("mongodb", MONGO + "/shop?authSource=admin")).startswith("MongoDB 8")
    with pytest.raises(databases.Unhealthy) as e:
        databases.check("mongodb", {"connection": MONGO.replace(":test@", ":wrong-secret@")})
    assert "refused the username or password" in str(e.value) and "wrong-secret" not in str(e.value)


def test_supabase_and_firebase_are_checked(world, pem, monkeypatch):
    base = str(world.http.base_url).rstrip("/")
    monkeypatch.setattr(databases, "GOOGLE_TOKEN", f"{base}/google-token")
    monkeypatch.setattr(databases, "FIRESTORE", f"{base}/firestore")
    assert "2 collections" in databases.check("firebase", databases.clean("firebase", account(pem)))
    assert "answers" in databases._supabase(base, "good")
    with pytest.raises(databases.Unhealthy, match="refused the key"):
        databases._supabase(base, "bad")


@pytest.mark.parametrize("kind,connection", [("postgresql", "mysql://x"), ("mongodb", "postgres://x"), ("supabase", "https://evil.example"), ("supabase", "https://abc.supabase.co"), ("firebase", "{}"), ("firebase", "nope"), ("oracle", "x")])
def test_wrong_connections_are_refused(kind, connection):
    with pytest.raises(ValueError):
        databases.clean(kind, connection)


def test_database_alarm_rings_once_and_then_all_clear(world):
    pid = world.project()
    s, good = world.store, world.config.database_url
    s.run("INSERT INTO project_databases(project_id,kind) VALUES (%s,'postgresql')", pid)

    def check(url):
        s.put_credential(f"database:{pid}", json.dumps({"connection": url, "key": ""}))
        s.run("UPDATE project_databases SET next_check_at=now()")
        world.operations.check_databases()
        return [n["kind"] for n in s.all("SELECT kind FROM notifications ORDER BY id")]

    bad = good.replace(":test@", ":wrong@")
    assert check(good) == []
    assert check(bad) == [], "one failure can be a blip"
    assert check(bad) == check(bad) == ["database_down"]
    assert check(good) == ["database_down", "database_up"]
    assert "wrong@" not in str(s.all("SELECT * FROM notifications")) + str(s.all("SELECT * FROM project_databases"))


# watching GitHub
def watch(world, pid):
    world.store.run("UPDATE projects SET next_watch_at=now()")
    world.operations.watch_github()
    return world.store.all("SELECT * FROM tasks WHERE project_id=%s ORDER BY id", pid)


def test_new_issue_becomes_one_waiting_task(world):
    world.http.post("/_issue", json={"title": "Old", "created_at": "2020-01-01T00:00:00Z"})
    pid = world.project()
    world.http.post("/_issue", json={"title": "A pull request", "pull_request": {}})
    assert watch(world, pid) == []
    n = world.http.post("/_issue", json={"title": "Fix the button"}).json()["number"]
    watch(world, pid)
    (task,) = watch(world, pid)
    assert task["status"] == "PENDING" and task["title"] == f"Issue #{n}: Fix the button" and "It does nothing" in task["description"]
    assert [x["kind"] for x in world.store.all("SELECT kind FROM notifications")] == ["new_work"]


def test_only_people_with_rights_can_start_work_by_themselves(world):
    pid = world.project()
    world.store.run("UPDATE projects SET auto_start=true")
    world.http.post("/_issue", json={"title": "Stranger", "author_association": "CONTRIBUTOR"})
    world.http.post("/_issue", json={"title": "Owner", "author_association": "OWNER"})
    assert [t["status"] for t in watch(world, pid)] == ["PENDING", "QUEUED"]


def test_a_flood_of_issues_is_slowed_down(world):
    pid = world.project()
    for _ in range(12):
        world.http.post("/_issue", json={})
    assert [len(watch(world, pid)) for _ in range(3)] == [5, 10, 12]


def test_failing_main_becomes_one_task(world):
    pid = world.project()
    world.flags(ci={"acme/shop": ["failure"]})
    watch(world, pid)
    (task,) = watch(world, pid)
    assert task["title"] == "Fix the failing checks on main" and task["status"] == "PENDING" and "AssertionError" in task["description"]


def test_a_failed_merge_gets_a_repair_and_no_second_task(world):
    pid = world.project()
    world.flags(ci={"acme/shop": ["success", "failure"]})
    world.drive(world.store.add_task(pid, "Add", "SCENARIO=ok"), "FAILED")
    assert [t["created_by"] for t in watch(world, pid)] == ["owner", "worker"]


def test_paused_or_unwatched_projects_are_left_alone(world):
    pid = world.project()
    world.http.post("/_issue", json={})
    world.store.run("UPDATE projects SET paused=true")
    assert watch(world, pid) == []
    world.store.run("UPDATE projects SET paused=false, watch_github=false")
    assert watch(world, pid) == []
    world.store.run("UPDATE projects SET watch_github=true")
    world.store.set("agent_paused", True)
    assert watch(world, pid) == []


def test_missing_issue_permission_is_reported_and_the_rest_goes_on(world):
    pid = world.project()
    world.flags(issues_allowed=False, ci={"acme/shop": ["failure"]})
    watch(world, pid)
    assert len(watch(world, pid)) == 1  # the failing checks were still seen
    assert sorted(n["kind"] for n in world.store.all("SELECT kind FROM notifications")) == ["credentials_missing", "new_work"]
    world.drive(world.store.add_task(pid, "Add", "SCENARIO=ok"), "COMPLETED")  # and ordinary tasks still work


# milestones, and the thread inside the real worker
def test_milestones_can_be_turned_off(world):
    pid = world.project()
    world.drive(world.store.add_task(pid, "Add", "SCENARIO=ok"), "COMPLETED")
    count = "SELECT count(*) AS n FROM notifications WHERE kind='milestone'"
    assert world.store.one(count)["n"] == 2  # pull request ready, merged
    world.store.set("milestone_alerts", False)
    world.drive(world.store.add_task(pid, "Add", "SCENARIO=ok"), "COMPLETED")
    assert world.store.one(count)["n"] == 2


def test_real_worker_process_does_all_of_it(world):
    pid, _ = world.hosted("render")
    world.http.post("/_issue", json={})
    world.store.run("INSERT INTO project_databases(project_id,kind) VALUES (%s,'postgresql')", pid)
    world.store.put_credential(f"database:{pid}", json.dumps({"connection": world.config.database_url, "key": ""}))
    a = ask(world, pid, "render", "deploy")
    p = world.spawn()
    world.until(lambda: change(world, a)["status"] == "done")
    world.until(lambda: world.store.one("SELECT status FROM project_databases")["status"] == "ok")
    world.until(lambda: world.store.all("SELECT 1 AS x FROM tasks WHERE created_by='github'"))
    started = time.time()
    p.terminate()
    assert p.wait(10) == 0 and time.time() - started < 6
