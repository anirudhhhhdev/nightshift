"""Whole tasks from the queue to production, against simulated Anthropic and GitHub APIs (see fakes.py)."""
import subprocess


def git(world, *args, repo="acme/shop"):
    return subprocess.run(["git", *args], cwd=world.root / f"{repo}.git", capture_output=True, text=True, check=True).stdout


def notes(world):
    return [n["kind"] for n in world.store.all("SELECT kind FROM notifications ORDER BY id")]


def test_task_goes_from_queue_to_merged(world):
    task = world.store.add_task(world.project(), "Add a file", "SCENARIO=ok")
    done = world.drive(task, "COMPLETED", "FAILED")
    assert done["status"] == "COMPLETED" and done["progress"] == 100 and done["completed_at"]
    assert "change-1.txt" in git(world, "ls-tree", "--name-only", "main")
    assert world.store.month_spent() == 37
    assert notes(world) == ["project_started", "milestone", "milestone", "deployment_succeeded", "project_finished"]
    assert {m["kind"] for m in world.store.memory(done["project_id"])} >= {"build", "completed_feature", "test_result"}
    session = next(c[1] for c in world.state["calls"] if c[0] == "session")
    assert session["budget"] == {"type": "limit", "max_list_cost": {"amount": "200", "currency": "USD"}}
    assert session["resources"][0]["authorization_token"] == "ghs_read"  # the agent never gets write access


def test_public_repository_always_asks_before_merge(world):
    task = world.store.add_task(world.project(private=False, auto_merge=True), "Add", "SCENARIO=ok")
    world.drive(task, "WAITING_FOR_APPROVAL")
    ask = world.store.one("SELECT * FROM approvals")
    assert ask["category"] == "merge" and "public" in ask["reason"]
    assert "change-1.txt" not in git(world, "ls-tree", "--name-only", "main")
    world.store.decide(ask["id"], True, "me")
    world.drive(task, "COMPLETED")


def test_refused_merge_leaves_main_alone(world):
    task = world.store.add_task(world.project(auto_merge=False), "Add", "SCENARIO=ok")
    world.drive(task, "WAITING_FOR_APPROVAL")
    world.store.decide(world.store.one("SELECT id FROM approvals")["id"], False, "me")
    assert "declined" in world.drive(task, "FAILED")["error"]
    assert "change-1.txt" not in git(world, "ls-tree", "--name-only", "main")


def test_destructive_migration_needs_approval_even_with_auto_merge(world):
    task = world.store.add_task(world.project(), "Migrate", "SCENARIO=drop")
    world.drive(task, "WAITING_FOR_APPROVAL")
    assert "destructive migration: 001.sql" in world.store.one("SELECT reason FROM approvals")["reason"]


def test_agent_waits_for_the_owner(world):
    task = world.store.add_task(world.project(), "Clean", "SCENARIO=approval")
    waiting = world.drive(task, "WAITING_FOR_APPROVAL")
    assert waiting["required_permissions"] == ["destructive_migration"]
    world.store.decide(world.store.one("SELECT id FROM approvals")["id"], False, "me")
    world.drive(task, "COMPLETED")
    assert world.state["sessions"][0]["answer"].startswith("Refused")


def test_failing_ci_goes_back_to_the_agent(world):
    project = world.project()
    world.flags(ci={"acme/shop": ["failure", "success"]})
    task = world.store.add_task(project, "Add", "SCENARIO=ok")
    assert world.drive(task, "COMPLETED", "FAILED")["checkpoint"]["round"] == 1
    session = world.state["sessions"][0]
    assert session["turn"] == 2
    assert any("AssertionError" in str(e.get("content")) for e in session["events"])


def test_ci_that_never_passes_stops(world):
    project = world.project()
    world.flags(ci={"acme/shop": ["failure"] * 9})
    task = world.store.add_task(project, "Add", "SCENARIO=ok")
    failed = world.drive(task, "FAILED", "COMPLETED", seconds=60)
    assert "3 rounds" in failed["error"] and failed["dead_lettered_at"]


def test_secret_is_never_pushed(world):
    task = world.store.add_task(world.project(), "Add", "SCENARIO=secret")
    world.drive(task, "COMPLETED")
    assert "sk-ant-" not in git(world, "log", "--all", "-p")
    assert "contained a secret" in str(world.store.all("SELECT message FROM task_events"))


def test_owner_answers_a_blocked_task(world):
    task = world.store.add_task(world.project(), "Weather", "SCENARIO=blocked")
    blocked = world.drive(task, "BLOCKED")
    assert "WEATHER_API_KEY" in blocked["error"] and blocked["blocked_on"] == "owner"


def test_agent_that_stops_early_is_reminded(world):
    task = world.store.add_task(world.project(), "Add", "SCENARIO=silent")
    world.drive(task, "COMPLETED")


def test_task_budget_stops_the_agent_until_raised(world):
    task = world.store.add_task(world.project(), "Add", "SCENARIO=budget")
    assert world.drive(task, "BLOCKED")["blocked_on"] == "task_budget"
    world.store.run("UPDATE tasks SET budget_cents=500, status='QUEUED', next_check_at=now() WHERE id=%s", task)
    world.drive(task, "COMPLETED")


def test_monthly_budget_stops_new_work(world):
    world.store.set("monthly_budget_cents", 150)
    task = world.store.add_task(world.project(), "Add", "SCENARIO=ok", budget_cents=200)
    assert world.drive(task, "BLOCKED")["blocked_on"] == "monthly_budget"
    assert not world.state["sessions"]


def test_missing_claude_key_blocks_and_then_continues(world):
    task = world.store.add_task(world.project(), "Add", "SCENARIO=ok")
    world.config.anthropic_api_key = ""
    assert world.drive(task, "BLOCKED")["blocked_on"] == "anthropic"
    assert "credentials_missing" in notes(world)
    world.config.anthropic_api_key = "test-key"
    world.store.run("UPDATE tasks SET next_check_at=now() WHERE id=%s", task)
    world.drive(task, "COMPLETED")


def test_outage_is_retried(world):
    world.flags(fail_next=2)
    task = world.store.add_task(world.project(), "Add", "SCENARIO=ok")
    w = world.worker()
    for n in (1, 2):
        world.until(lambda n=n: (w.turn(), world.store.task(task)["retry_count"] == n)[1])
        world.store.run("UPDATE tasks SET next_check_at=now() WHERE id=%s", task)
    world.drive(task, "COMPLETED")


def test_repair_task_after_failed_deploy(world):
    project = world.project()
    world.flags(ci={"acme/shop": ["success", "failure"]})  # the pull request passes, main does not
    task = world.store.add_task(project, "Add", "SCENARIO=ok")
    assert "deploy failed" in world.drive(task, "FAILED")["error"]
    repair = world.store.one("SELECT * FROM tasks WHERE parent_task_id=%s", task)
    assert repair["priority"] == 0
    world.drive(repair["id"], "COMPLETED")


def test_idle_worker_spends_nothing(world):
    world.project()
    w = world.worker()
    assert not any(w.turn() for _ in range(10))
    assert world.state["calls"] == []
