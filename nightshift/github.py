"""GitHub through a dedicated GitHub App. Tokens last an hour, cover one repository, and carry only the rights needed."""
import base64
import datetime as dt
import json
import os
import subprocess
import tempfile
import time

import httpx
import jwt

from . import risk
from .errors import Blocked, Permanent, Transient

READ = {"contents": "read", "metadata": "read"}
WRITE = {"contents": "write", "pull_requests": "write", "checks": "read", "statuses": "read", "actions": "read", "metadata": "read"}
WATCH = {"issues": "read", "metadata": "read"}
MANIFEST_EVENTS = ["check_suite", "issues", "pull_request", "push"]


def manifest(public_url):
    return {
        "name": f"nightshift-{os.urandom(3).hex()}",
        "url": public_url,
        "public": False,
        "redirect_url": f"{public_url}/github/created",
        "setup_url": f"{public_url}/settings",
        "hook_attributes": {"url": f"{public_url}/github/webhook", "active": public_url.startswith("https://")},
        "default_permissions": WRITE | WATCH,
        "default_events": MANIFEST_EVENTS,
    }


class GitHub:
    def __init__(self, config, store):
        self.config, self.store = config, store
        self.http = httpx.Client(base_url=config.github_api_url, timeout=30, headers={"Accept": "application/vnd.github+json", "User-Agent": "nightshift"})
        self._tokens = {}

    @property
    def app(self):
        raw = self.store.credential("github_app")
        if not raw:
            raise Blocked("github", "The GitHub App is not connected. Open Settings and choose Connect GitHub.")
        return json.loads(raw)

    def _request(self, method, path, auth, ok=(200, 201, 202, 204), **kw):
        try:
            r = self.http.request(method, path, headers={"Authorization": f"Bearer {auth}"} if auth else {}, follow_redirects=True, **kw)
        except httpx.HTTPError as e:
            raise Transient(f"GitHub: {type(e).__name__}") from e
        if r.status_code in ok:
            return r.json() if r.content and "json" in r.headers.get("content-type", "") else r.text
        if r.status_code >= 500 or r.status_code == 429 or (r.status_code == 403 and "rate limit" in r.text.lower()):
            raise Transient(f"GitHub answered {r.status_code}")
        error = Permanent(f"GitHub answered {r.status_code} to {method} {path}: {r.text[:300]}")
        error.status = r.status_code
        raise error

    def convert_manifest(self, code):
        made = self._request("POST", f"/app-manifests/{code}/conversions", None)
        self.store.put_credential("github_app", json.dumps({k: made[k] for k in ("id", "slug", "pem", "webhook_secret")}))
        return made["slug"]

    def _app_token(self):
        app, now = self.app, int(time.time())
        return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": str(app["id"])}, app["pem"], algorithm="RS256")

    def token(self, repo, permissions):
        key = (repo, *sorted(permissions.items()))
        cached = self._tokens.get(key)
        if cached and cached[1] > time.time() + 900:
            return cached[0]
        app_token = self._app_token()
        try:
            installation = self._request("GET", f"/repos/{repo}/installation", app_token)
        except Permanent as e:
            if getattr(e, "status", 0) in (401, 404):
                raise Blocked("github", f"The GitHub App is not installed on {repo}. Install it from Settings.") from e
            raise
        made = self._request(
            "POST", f"/app/installations/{installation['id']}/access_tokens", app_token,
            json={"repositories": [repo.split("/")[1]], "permissions": permissions},
        )  # fmt: skip
        self._tokens[key] = (made["token"], time.time() + 3600)
        return made["token"]

    def api(self, method, repo, path, **kw):
        return self._request(method, f"/repos/{repo}{path}", self.token(repo, WRITE), **kw)

    def repo(self, repo):
        return self.api("GET", repo, "")

    def head(self, repo, branch):
        try:
            return self.api("GET", repo, f"/git/ref/heads/{branch}")["object"]["sha"]
        except Permanent as e:
            if getattr(e, "status", 0) == 404:
                return None
            raise

    def new_issues(self, repo, since):
        """Open issues created after a moment, oldest first."""
        found = self._request("GET", f"/repos/{repo}/issues", self.token(repo, WATCH), params={"state": "open", "sort": "created", "direction": "desc", "per_page": 50})
        return [i for i in reversed(found) if "pull_request" not in i and dt.datetime.fromisoformat(i["created_at"]) > since]

    # pushing
    def _git(self, *args, cwd=None, token=None):
        env = {"PATH": os.environ["PATH"], "HOME": tempfile.gettempdir(), "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
        if token:  # in the environment, so that the token is in no command line, URL or file
            basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            env |= {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader", "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}"}
        try:
            r = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, errors="replace", timeout=300)
        except subprocess.TimeoutExpired as e:
            raise Transient(f"git {args[0]} took too long") from e
        if r.returncode:
            error = Permanent(f"git {args[0]} failed: {r.stderr.strip()[-400:]}")
            error.stderr = r.stderr
            raise error
        return r.stdout

    def _remote_git(self, *args, **kw):
        try:
            return self._git(*args, **kw)
        except Permanent as e:
            text = getattr(e, "stderr", "").lower()
            if any(s in text for s in ("could not resolve", "timed out", "connection", "early eof", "error: 5", "internal server error")):
                raise Transient(str(e)) from e
            raise

    def publish(self, project, branch, base, bundle):
        """Check the agent's commits and push them to its own branch. Never forces, and never touches another branch."""
        repo, default = project["repo"], project["default_branch"]
        if branch == default or not branch.startswith("nightshift/"):
            raise Permanent(f"Refusing to push to {branch}")
        url, token = f"{self.config.github_web_url}/{repo}.git", self.token(repo, WRITE)
        with tempfile.TemporaryDirectory() as tmp:
            self._remote_git("clone", "--quiet", "--bare", url, "r", cwd=tmp, token=token)
            r = f"{tmp}/r"
            self._git("fetch", "--quiet", bundle, f"+refs/heads/{branch}:refs/nightshift/new", cwd=r)
            new = self._git("rev-parse", "refs/nightshift/new", cwd=r).strip()
            old = self._git("for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}", cwd=r).strip()
            for ancestor, why in ((base, "the starting commit"), (old, "work already on the branch")):
                if ancestor:
                    try:
                        self._git("merge-base", "--is-ancestor", ancestor, new, cwd=r)
                    except Permanent as e:
                        raise Permanent(f"The submitted history drops {why}, so it was not pushed") from e
            fork = self._git("merge-base", f"refs/heads/{default}", new, cwd=r).strip()
            paths = [p for p in self._git("diff", "--name-only", "-z", fork, new, cwd=r).split("\0") if p]
            if not paths:
                raise Permanent("The submitted work changes no files")
            # Every commit is scanned, not only the final state: a secret removed later is still in the history.
            history = self._git("log", "-p", "-m", "--no-color", "--no-ext-diff", "--format=", f"{fork}..{new}", cwd=r)
            secrets = risk.find_secrets(history)
            if secrets:
                error = Permanent("Not pushed, because the commits contain what looks like a secret: " + ", ".join(secrets[:5]))
                error.secrets = secrets
                raise error
            diff = self._git("diff", "--no-color", "--no-ext-diff", fork, new, cwd=r)
            self._remote_git("push", "--quiet", url, f"{new}:refs/heads/{branch}", cwd=r, token=token)
        return {"sha": new, "files": len(paths), "flags": risk.find_flags(paths, diff)}

    # pull requests and CI
    def find_pr(self, repo, branch):
        prs = self.api("GET", repo, "/pulls", params={"head": f"{repo.split('/')[0]}:{branch}", "state": "all"})
        return {"number": prs[0]["number"], "url": prs[0]["html_url"]} if prs else None

    def open_pr(self, repo, branch, base, title, body):
        pr = self.api("POST", repo, "/pulls", json={"title": title[:200], "head": branch, "base": base, "body": body})
        return {"number": pr["number"], "url": pr["html_url"]}

    def pr(self, repo, number):
        return self.api("GET", repo, f"/pulls/{number}")

    def merged(self, repo, number):
        pr = self.pr(repo, number)
        return {"sha": pr["merge_commit_sha"]} if pr["merged"] else None

    def merge(self, repo, number, sha):
        """Merge exactly the commit that was checked. GitHub refuses if the branch has moved."""
        return {"sha": self.api("PUT", repo, f"/pulls/{number}/merge", json={"sha": sha, "merge_method": "merge"})["sha"]}

    def ci(self, repo, sha):
        runs = self.api("GET", repo, f"/commits/{sha}/check-runs", params={"per_page": 100})["check_runs"]
        statuses = self.api("GET", repo, f"/commits/{sha}/status")["statuses"]
        failed = [r for r in runs if r["status"] == "completed" and r["conclusion"] not in ("success", "neutral", "skipped")]
        failures = [f"{r['name']}: {r['conclusion']}\n{self._why(repo, r)}" for r in failed]
        failures += [f"{s['context']}: {s['state']} {s.get('description') or ''}" for s in statuses if s["state"] in ("failure", "error")]
        waiting = [r["name"] for r in runs if r["status"] != "completed"] + [s["context"] for s in statuses if s["state"] == "pending"]
        state = "waiting" if waiting else "failed" if failures else "passed" if runs or statuses else "none"
        return {"state": state, "failures": failures, "count": len(runs) + len(statuses)}

    def _why(self, repo, run):
        """The end of a failed job's log, or its annotations."""
        try:
            if (run.get("app") or {}).get("slug") == "github-actions":
                return self.api("GET", repo, f"/actions/jobs/{run['id']}/logs")[-6000:]
            return "\n".join(a["message"] for a in self.api("GET", repo, f"/check-runs/{run['id']}/annotations"))[:3000]
        except (Permanent, Transient):
            return "(its log could not be read)"
