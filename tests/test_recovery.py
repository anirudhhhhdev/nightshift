"""Real worker processes, killed with SIGKILL at the worst moments. The APIs are simulated (see fakes.py)."""
import signal
import subprocess
import threading
import time

import pytest

from nightshift.store import LeaseLost


def kill(p):
    p.send_signal(signal.SIGKILL)
    p.wait()


def test_two_workers_never_share_a_task_or_project(world):
    a, b = world.project("acme/a"), world.project("acme/b")
    for p in (a, a, a, b, b):
        world.store.add_task(p, "t", "SCENARIO=ok")
    got, gate = [], threading.Barrier(8)

    def grab(n):
        gate.wait()
        got.append(world.store.claim(f"w{n}"))

    threads = [threading.Thread(target=grab, args=(n,)) for n in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    claimed = [t for t in got if t]
    assert len({t["id"] for t in claimed}) == len(claimed)
    assert len({t["project_id"] for t in claimed}) == len(claimed) >= 1


def test_priority_order(world):
    p = world.project()
    world.store.add_task(p, "later", "d", priority=4)
    urgent = world.store.add_task(p, "now", "d", priority=0)
    assert world.store.claim("w")["id"] == urgent


def test_presumed_dead_worker_cannot_write(world):
    world.store.add_task(world.project(), "t", "d")
    old = world.store.claim("old")
    world.store.run("UPDATE tasks SET lease_expires_at=now()-interval '1 second'")
    world.store.recover_expired("new")
    assert world.store.claim("new")
    with pytest.raises(LeaseLost):
        world.store.save(old, progress=50)
    assert not world.store.extend_lease(old)


@pytest.mark.parametrize("moment,flag", [("start agent session", "delay_create"), ("open pull request", "delay_pr"), ("merge pull request", "delay_merge")])
def test_killed_between_acting_and_recording(world, moment, flag):
    """The action took effect outside, and the worker died before it could note that. It must not be repeated."""
    world.flags(**{flag: 3})
    task = world.store.add_task(world.project(), "Add", "SCENARIO=ok")
    first = world.spawn()
    world.until(lambda: world.store.one("SELECT 1 AS x FROM execution_records WHERE operation=%s AND state='started'", moment))
    time.sleep(1.2)
    kill(first)
    assert world.store.one("SELECT state FROM execution_records WHERE operation=%s", moment)["state"] == "started"
    world.flags(**{flag: 0})
    world.spawn()
    world.reach(task, "COMPLETED", seconds=40)
    state = world.state
    assert len(state["sessions"]) == 1 and len(state["prs"]) == 1
    findings = str(world.store.all("SELECT finding FROM recovery_log"))
    if moment != "merge pull request":  # a finished merge is noticed even earlier, when the pull request is read
        assert "not repeated" in findings
    merges = subprocess.run(["git", "log", "--merges", "--oneline", "main"], cwd=world.root / "acme/shop.git", capture_output=True, text=True).stdout.splitlines()
    assert len(merges) == 1


def test_agent_keeps_working_while_no_worker_is_alive(world):
    task = world.store.add_task(world.project(), "Add", "SCENARIO=ok WORK=2")
    first = world.spawn()
    world.until(lambda: world.store.task(task)["progress"] > 5)
    kill(first)
    session = world.until(lambda: (s := world.state["sessions"][0]) and any(e.get("name") == "remember" for e in s["events"]) and s)
    assert world.store.task(task)["status"] == "RUNNING"  # nobody is watching, and the agent got on with it
    world.spawn()
    world.reach(task, "COMPLETED")
    assert [s["id"] for s in world.state["sessions"]] == [session["id"]]


def test_repeated_kills_still_finish_once(world):
    task = world.store.add_task(world.project(), "Add", "SCENARIO=ok WORK=1")
    for _ in range(5):
        p = world.spawn()
        time.sleep(1.6)
        kill(p)
        if world.store.task(task)["status"] == "COMPLETED":
            break
    world.spawn()
    world.reach(task, "COMPLETED", seconds=40)
    assert len(world.state["sessions"]) == 1 and len(world.state["prs"]) == 1


def test_sigterm_stops_cleanly_and_the_next_worker_goes_on(world):
    task = world.store.add_task(world.project(), "Add", "SCENARIO=ok WORK=2")
    p = world.spawn()
    world.until(lambda: world.store.task(task)["progress"] > 5)
    p.terminate()
    assert p.wait(timeout=20) == 0
    assert world.store.one("SELECT stopped_at FROM workers")["stopped_at"]
    world.spawn()
    world.reach(task, "COMPLETED")
    assert not world.store.all("SELECT * FROM recovery_log")


@pytest.mark.parametrize("lag", [0, 0.7])
def test_pause_interrupts_the_agent_and_resume_continues(world, lag):
    world.flags(lag=lag)
    task = world.store.add_task(world.project(), "Add", "SCENARIO=ok WORK=3")
    w = world.worker()
    world.until(lambda: (w.turn(), world.store.task(task)["progress"] > 5)[1])
    world.store.run("UPDATE tasks SET control='pause' WHERE id=%s", task)
    world.until(lambda: (w.turn(), world.store.task(task)["status"] == "PAUSED")[1])
    assert world.state["sessions"][0]["interrupted"]
    world.until(lambda: world.state["sessions"][0]["status"] == "idle")
    world.store.run("UPDATE tasks SET status='QUEUED', next_check_at=now() WHERE id=%s", task)
    world.drive(task, "COMPLETED")


def test_silent_worker_is_reported_once(world):
    world.store.beat("ghost")
    world.store.run("UPDATE workers SET heartbeat_at=now()-interval '5 minutes'")
    w = world.worker()
    w.maintain()
    w.maintain()
    assert len(world.store.all("SELECT * FROM notifications WHERE kind='worker_crash'")) == 1


def test_schedule_adds_one_task_per_slot(world):
    p = world.project()
    world.store.run("INSERT INTO schedules(project_id,title,description,every_hours,budget_cents,next_run_at) VALUES (%s,'t','d',24,100,now()-interval '3 days')", p)
    w = world.worker()
    for _ in range(3):
        w.maintain()
    assert len(world.store.all("SELECT * FROM tasks")) == 1
