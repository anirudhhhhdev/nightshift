"""SIMULATION, for tests only. One local server stands in for the Anthropic, GitHub, Render, Vercel, Supabase and Firebase APIs.

The scripted "agent" makes real git commits in real repositories, so everything on our side of the API is exercised:
the SDK client, git, the queue, crash recovery. It says nothing about how well Claude itself does a task.
"""
import datetime as dt
import itertools
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import time

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

ROOT = pathlib.Path(os.environ.get("FAKE_ROOT", "/tmp/fake"))
app = FastAPI()
ids = itertools.count(1)
sessions, files, prs, ci_plan, calls = {}, {}, {}, {}, []
lock = threading.RLock()
flags = {"mergeable": True, "delay_create": 0, "delay_merge": 0, "delay_pr": 0, "private": False, "fail_next": 0, "lag": 0, "issues_allowed": True, "auto_deploy": True, "deploys": [], "broken": [], "env_error": None, "delay_host": 0}
hosting = {"render": [], "vercel": [], "production": None, "hidden": False, "env": {}, "log": []}
issues = []


def stamp():
    return dt.datetime.now(dt.UTC).isoformat()


def git(*args, cwd):
    return subprocess.run(["git", "-c", "user.name=Agent", "-c", "user.email=agent@example.com", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def event(s, type_, **kw):
    e = {"id": f"sevt_{next(ids)}", "type": type_, "processed_at": stamp(), **kw}
    with lock:
        s["events"].append(e)
    return e


class Agent(threading.Thread):
    """Plays one turn of a session, following the scenario named in the task text."""

    def __init__(self, s, text):
        super().__init__(daemon=True)
        self.s, self.text = s, text

    def tool(self, name, **given):
        e = event(self.s, "agent.custom_tool_use", name=name, input=given, evaluated_permission="allow")
        self.s["status"] = "idle"
        event(self.s, "session.status_idle", stop_reason={"type": "requires_action", "event_ids": [e["id"]]})
        while e["id"] not in self.s["results"]:
            if self.s["interrupted"]:
                raise InterruptedError
            time.sleep(0.02)
        time.sleep(flags["lag"])  # the real service also needs a moment to pick up an answer
        self.s["status"] = "running"
        return self.s["results"][e["id"]]

    def run(self):
        s = self.s
        s["status"], s["interrupted"] = "running", False
        stop = "end_turn"
        try:
            stop = self.play() or stop
        except InterruptedError:
            pass
        s["cost"] += 37
        event(s, "session.status_idle", stop_reason={"type": stop})
        s["status"] = "idle"

    def play(self):
        s, first = self.s, self.s["prompt"]
        branch = re.search(r"Create the branch `([^`]+)`", first)[1]
        base = re.search(r"from commit (\w+)", first)[1]
        scenario = (re.search(r"SCENARIO=(\w+)", first) or [0, "ok"])[1]
        turn = s["turn"]
        self.tool("report_progress", stage="building", percent=40, note="writing the change")
        time.sleep(float((re.search(r"WORK=([\d.]+)", first) or [0, "0"])[1]))
        if s["interrupted"]:
            raise InterruptedError
        if scenario == "budget" and s["budget"] <= 200:
            return "budget_reached"
        if scenario == "blocked" and "The owner answers" not in self.text:
            self.tool("report_blocked", reason="No API key.", needed="WEATHER_API_KEY in the host settings")
            return None
        if scenario == "approval":
            s["answer"] = self.tool("request_approval", category="destructive_migration", action="Drop the table old_users", reason="It is unused")
        if scenario == "silent" and "without calling submit_work" not in self.text:
            return None
        work = s["dir"] / "repo"
        if not work.exists():
            git("clone", "-q", f"{ROOT}/{s['repo']}.git", "repo", cwd=s["dir"])
            git("checkout", "-q", "-b", branch, base, cwd=work)
        elif scenario == "secret" or scenario == "rewrite":
            git("checkout", "-q", "-B", branch, base, cwd=work)
        body = f"{s['id']} turn {turn}\n"
        if scenario == "secret" and turn == 1:
            body += "key = sk-ant-" + "a1" * 20 + "\n"
        if scenario == "drop":
            (work / "001.sql").write_text("DROP TABLE users;\n")
        (work / f"change-{turn}.txt").write_text(body)
        git("add", "-A", cwd=work)
        git("commit", "-q", "-m", f"Change {turn}", cwd=work)
        name = re.findall(r"work-\d+\.bundle", self.text)[-1] if "work-" in self.text else "work-0.bundle"
        path = s["dir"] / f"{turn}-{name}"
        git("bundle", "create", str(path), f"{base}..{branch}", cwd=work)
        files[f"file_{next(ids)}"] = {"session": s["id"], "name": name, "path": path, "at": stamp()}
        self.tool("remember", kind="build", title="Test command", content="pytest")
        self.tool("submit_work", title=f"Change for {branch}", summary="Adds a file.", tests="simulated")
        return None


# Anthropic
def page(items):
    return {"data": items, "next_page": None, "has_more": False}


def view(s):
    return {
        "id": s["id"], "type": "session", "status": s["status"], "metadata": s["metadata"], "created_at": s["at"],
        "usage": {"input_tokens": 1000, "output_tokens": 200, "cache_read_input_tokens": 0, "active_seconds": 5.0, "list_cost": {"amount": str(s["cost"]), "currency": "USD"}},
    }  # fmt: skip


@app.post("/v1/agents")
async def agents(r: Request):
    calls.append(("agent", await r.json()))
    return {"id": "agent_1", "type": "agent", "version": 1, "name": "Nightshift"}


@app.post("/v1/environments")
async def environments(r: Request):
    calls.append(("environment", await r.json()))
    return {"id": "env_1", "type": "environment"}


@app.post("/v1/sessions")
def create(body: dict):
    calls.append(("session", body))
    text = body["initial_events"][0]["content"][0]["text"]
    n = f"sesn_{next(ids)}"
    s = {
        "id": n, "status": "running", "metadata": body["metadata"], "at": stamp(), "events": [], "results": {}, "interrupted": False, "cost": 0, "turn": 1, "prompt": text,
        "budget": int(body["budget"]["max_list_cost"]["amount"]), "repo": body["resources"][0]["url"].split("/", 3)[-1].removeprefix(str(ROOT)[1:] + "/"), "dir": pathlib.Path(tempfile.mkdtemp(dir=ROOT)),
    }  # fmt: skip
    event(s, "user.message", content=body["initial_events"][0]["content"])
    sessions[n] = s
    Agent(s, text).start()
    time.sleep(flags["delay_create"])  # the session exists, but the caller does not know yet
    return view(s)


@app.get("/v1/sessions")
def list_sessions():
    return page([view(s) for s in reversed(sessions.values())])


@app.get("/v1/sessions/{sid}")
def get_session(sid: str):
    return view(sessions[sid])


@app.post("/v1/sessions/{sid}")
def update_session(sid: str, body: dict):
    s = sessions[sid]
    s["budget"] = int(body["budget"]["max_list_cost"]["amount"])
    s["turn"] += 1
    s["status"] = "running"
    Agent(s, s["prompt"]).start()
    return view(s)


@app.get("/v1/sessions/{sid}/events")
def events(sid: str, r: Request):
    types = r.query_params.getlist("types[]") or r.query_params.getlist("types")
    with lock:
        found = [e for e in sessions[sid]["events"] if not types or e["type"] in types]
    return page(found if r.query_params.get("order") != "desc" else found[::-1])


@app.post("/v1/sessions/{sid}/events")
def send(sid: str, body: dict):
    s = sessions[sid]
    for e in body["events"]:
        if e["type"] == "user.custom_tool_result":
            if e["custom_tool_use_id"] in s["results"]:
                return JSONResponse({"type": "error", "error": {"type": "invalid_request_error", "message": "already answered"}}, 400)
            event(s, "user.custom_tool_result", custom_tool_use_id=e["custom_tool_use_id"], content=e["content"])
            s["results"][e["custom_tool_use_id"]] = e["content"][0]["text"]
        elif e["type"] == "user.interrupt":
            s["interrupted"] = True
        elif e["type"] == "user.message":
            event(s, "user.message", content=e["content"])
            s["turn"] += 1
            s["status"] = "running"
            Agent(s, e["content"][0]["text"]).start()
    return {"data": []}


@app.get("/v1/files")
def list_files(scope_id: str):
    return page([{"id": k, "type": "file", "filename": f["name"], "size_bytes": f["path"].stat().st_size, "created_at": f["at"], "downloadable": True, "mime_type": "application/octet-stream"} for k, f in files.items() if f["session"] == scope_id])


@app.get("/v1/files/{fid}/content")
def file_content(fid: str):
    return FileResponse(files[fid]["path"])


# GitHub
@app.get("/repos/{o}/{n}/installation")
def installation(o: str, n: str):
    return {"id": 1} if (ROOT / o / f"{n}.git").exists() else JSONResponse({"message": "Not Found"}, 404)


@app.post("/app/installations/{i}/access_tokens")
def access(i: int, body: dict):
    calls.append(("token", body))
    if "issues" in body["permissions"] and not flags["issues_allowed"]:
        return JSONResponse({"message": "The permissions requested are not granted to this installation."}, 422)
    return {"token": "ghs_" + body["permissions"].get("contents", "issues")}


@app.get("/repos/{o}/{n}")
def repo(o: str, n: str):
    if flags["fail_next"]:
        flags["fail_next"] -= 1
        return JSONResponse({"message": "down"}, 503)
    return {"private": flags["private"], "default_branch": "main"}


def bare(o, n):
    return ROOT / o / f"{n}.git"


def head(o, n, branch):
    try:
        return git("rev-parse", "--verify", "-q", f"refs/heads/{branch}", cwd=bare(o, n))
    except subprocess.CalledProcessError:
        return None


@app.get("/repos/{o}/{n}/git/ref/heads/{branch:path}")
def ref(o: str, n: str, branch: str):
    sha = head(o, n, branch)
    return {"object": {"sha": sha}} if sha else JSONResponse({"message": "Not Found"}, 404)


def pr_view(o, n, p):
    return {**{k: p[k] for k in ("number", "state", "merged", "merge_commit_sha", "html_url", "title", "body")}, "head": {"sha": head(o, n, p["branch"])}, "mergeable": flags["mergeable"]}


@app.get("/repos/{o}/{n}/pulls")
def pulls(o: str, n: str, head: str):  # noqa: A002
    return [pr_view(o, n, p) for p in prs.values() if f"{o}:{p['branch']}" == head and p["repo"] == f"{o}/{n}"]


@app.post("/repos/{o}/{n}/pulls", status_code=201)
def open_pr(o: str, n: str, body: dict):
    k = next(ids)
    prs[k] = {"number": k, "state": "open", "merged": False, "merge_commit_sha": None, "html_url": f"https://github.example/{o}/{n}/pull/{k}", "repo": f"{o}/{n}", "branch": body["head"], "title": body["title"], "body": body["body"]}
    time.sleep(flags["delay_pr"])
    return pr_view(o, n, prs[k])


@app.get("/repos/{o}/{n}/pulls/{k}")
def pull(o: str, n: str, k: int):
    return pr_view(o, n, prs[k])


@app.put("/repos/{o}/{n}/pulls/{k}/merge")
def merge(o: str, n: str, k: int, body: dict):
    p = prs[k]
    if p["merged"]:
        return JSONResponse({"message": "Pull Request is not mergeable"}, 405)
    if head(o, n, p["branch"]) != body["sha"]:
        return JSONResponse({"message": "Head branch was modified"}, 409)
    with tempfile.TemporaryDirectory() as tmp:
        git("clone", "-q", str(bare(o, n)), "m", cwd=tmp)
        git("merge", "-q", "--no-ff", "-m", f"Merge #{k}", f"origin/{p['branch']}", cwd=f"{tmp}/m")
        git("push", "-q", "origin", "HEAD:main", cwd=f"{tmp}/m")
        p |= {"merged": True, "state": "closed", "merge_commit_sha": git("rev-parse", "HEAD", cwd=f"{tmp}/m")}
    pushed(p["merge_commit_sha"])
    time.sleep(flags["delay_merge"])
    return {"sha": p["merge_commit_sha"], "merged": True}


@app.get("/repos/{o}/{n}/commits/{sha}/check-runs")
def check_runs(o: str, n: str, sha: str):
    plan = ci_plan.setdefault(f"{o}/{n}", [])
    outcome = ci_plan.setdefault(sha, plan.pop(0) if plan else "success")
    return {"check_runs": [] if outcome == "none" else [{"id": 1, "name": "tests", "status": "completed", "conclusion": outcome, "app": {"slug": "github-actions"}}]}


@app.get("/repos/{o}/{n}/commits/{sha}/status")
def status(o: str, n: str, sha: str):
    return {"statuses": []}


@app.get("/repos/{o}/{n}/actions/jobs/{j}/logs")
def job_log(o: str, n: str, j: int):
    return PlainTextResponse("E   AssertionError: expected 2, got 3")


@app.get("/repos/{o}/{n}/issues")
def list_issues(o: str, n: str):
    return issues[::-1]


# Render and Vercel. A deploy is finished the second time somebody asks about it.
def pushed(sha):
    if "render" in flags["deploys"] and flags["auto_deploy"]:
        render_deploy(sha, "new_commit")
    if "vercel" in flags["deploys"]:
        vercel_deploy(sha)


def render_deploy(sha, trigger):
    d = {"id": f"dep-{next(ids)}", "commit": {"id": sha}, "status": "build_in_progress", "createdAt": stamp(), "trigger": trigger, "asked": 0}
    hosting["render"].insert(0, d)
    return d


def vercel_deploy(sha, meta=None):
    d = {"uid": f"dpl_{next(ids)}", "state": "BUILDING", "created": int(time.time() * 1000), "meta": {"githubCommitSha": sha, **(meta or {})}, "isRollbackCandidate": False, "asked": 0}
    hosting["vercel"].insert(0, d)
    return d


@app.get("/v1/services/{s}")
def service(s: str):
    return {"id": s, "autoDeploy": "yes" if flags["auto_deploy"] else "no"}


@app.get("/v1/services/{s}/deploys")
def render_list(s: str):
    for d in hosting["render"]:
        d["asked"] += 1
        if d["status"] == "build_in_progress" and d["asked"] > 1:
            for other in hosting["render"]:
                if other["status"] == "live":
                    other["status"] = "deactivated"
            d["status"] = "live"
    return [{"deploy": d, "cursor": "x"} for d in hosting["render"]]


@app.post("/v1/services/{s}/deploys", status_code=201)
def render_start(s: str, body: dict):
    hosting["log"].append(["render deploy", body])
    d = render_deploy(body.get("commitId") or head("acme", "shop", "main"), "api")
    time.sleep(flags["delay_host"])
    return d


@app.post("/v1/services/{s}/rollback", status_code=201)
def render_rollback(s: str, body: dict):
    hosting["log"].append(["render rollback", body])
    target = next(d for d in hosting["render"] if d["id"] == body["deployId"])
    if target["status"] != "deactivated":
        return JSONResponse({"message": "deploy is not eligible"}, 400)
    flags["auto_deploy"] = False
    d = render_deploy(target["commit"]["id"], "rollback")
    time.sleep(flags["delay_host"])
    return d


@app.put("/v1/services/{s}/env-vars/{key}")
def render_env(s: str, key: str, body: dict):
    if flags["env_error"]:
        return JSONResponse({"message": f"cannot use {body['value']}"}, 400)
    hosting["env"][key] = body["value"]
    return {"key": key, "value": body["value"]}


@app.get("/v9/projects/{p}")
def vercel_project(p: str):
    return {"id": p, "name": "shop", "link": {"type": "github", "repoId": 7, "productionBranch": "main"}, "targets": {"production": {"id": hosting["production"]}}}


@app.get("/v6/deployments")
def vercel_list(projectId: str):  # noqa: N803
    for d in hosting["vercel"][::-1]:
        d["asked"] += 1
        if d["state"] == "BUILDING" and d["asked"] > 1:
            d |= {"state": "READY", "readySubstate": "STAGED"}
            if not hosting["hidden"]:
                show(d)
    return {"deployments": hosting["vercel"]}


def show(d):
    hosting["production"] = d["uid"]
    d |= {"readySubstate": "PROMOTED", "isRollbackCandidate": True}


@app.post("/v13/deployments")
def vercel_start(body: dict, forceNew: str = "0"):  # noqa: N803
    hosting["log"].append(["vercel deploy", {**body, "forceNew": forceNew}])
    return {"id": vercel_deploy(body["gitSource"].get("sha") or head("acme", "shop", "main"), body.get("meta"))["uid"]}


@app.post("/v1/projects/{p}/rollback/{d}", status_code=201)
def vercel_rollback(p: str, d: str):
    hosting["log"].append(["vercel rollback", d])
    hosting.update(production=d, hidden=True)


@app.post("/v10/projects/{p}/promote/{d}", status_code=201)
def vercel_promote(p: str, d: str):
    hosting["log"].append(["vercel promote", d])
    hosting["hidden"] = False
    show(next(x for x in hosting["vercel"] if x["uid"] == d))


@app.post("/v10/projects/{p}/env", status_code=201)
def vercel_env(p: str, body: dict, upsert: str = "false"):
    hosting["env"][body["key"]] = body["value"]
    hosting["log"].append(["vercel env", {"target": body["target"], "upsert": upsert}])
    return {}


@app.get("/site/{host}")
def site(host: str):
    """The project's own website. It breaks when a commit from the `broken` list, or the "newest" merge, is live."""
    if host == "render":
        sha = next((d["commit"]["id"] for d in hosting["render"] if d["status"] == "live"), None)
    else:
        sha = next((d["meta"]["githubCommitSha"] for d in hosting["vercel"] if d["uid"] == hosting["production"]), None)
    return PlainTextResponse(sha or "", 500 if sha in flags["broken"] else 200)


# databases
@app.get("/auth/v1/health")
def supabase(r: Request):
    return {"name": "GoTrue"} if r.headers.get("apikey") == "good" else JSONResponse({"message": "Invalid API key"}, 401)


@app.post("/google-token")
def google_token():
    return {"access_token": "ya29.test"}


@app.post("/firestore/projects/{p}/databases/{db}/documents:listCollectionIds")
def collections(p: str, db: str, r: Request):
    return {"collectionIds": ["users", "orders"]} if r.headers.get("authorization") == "Bearer ya29.test" else JSONResponse({}, 403)


# test controls
@app.post("/_issue")
def add_issue(body: dict):
    issues.append({"number": next(ids), "title": "Broken button", "body": "It does nothing", "author_association": "NONE", "user": {"login": "someone"}, "created_at": stamp().replace("+00:00", "Z"), **body})
    return issues[-1]


@app.post("/_push")
def push(body: dict):
    sha = body.get("sha") or head("acme", "shop", "main")
    pushed(sha)
    return {"sha": sha}


@app.post("/_flags")
def set_flags(body: dict):
    ci_plan.update(body.pop("ci", {}))
    flags.update(body)
    return flags


@app.get("/_state")
def state():
    return {"calls": calls, "prs": list(prs.values()), "sessions": [{k: s.get(k) for k in ("id", "status", "metadata", "turn", "budget", "interrupted", "answer", "events", "repo")} for s in sessions.values()], "hosting": hosting}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
