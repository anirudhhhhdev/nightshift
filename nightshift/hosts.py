"""Render, Vercel and public URLs: read what is live, start a deploy, go back to an earlier version, change a setting."""
import datetime as dt

import httpx

from .errors import Permanent, Transient

RENDER_STATE = {"live": "live", "deactivated": "live", "build_failed": "failed", "update_failed": "failed", "canceled": "failed", "pre_deploy_failed": "failed"}
VERCEL_STATE = {"READY": "live", "ERROR": "failed", "CANCELED": "failed", "BLOCKED": "failed"}
NAMES = {"render": "Render", "vercel": "Vercel"}


def when(value):
    """Render writes dates as text, Vercel as milliseconds."""
    if isinstance(value, (int, float)):
        return dt.datetime.fromtimestamp(value / 1000, dt.UTC)
    return dt.datetime.fromisoformat(value) if value else None


class Hosts:
    def __init__(self, config):
        self.config = config

    def _call(self, method, host, path, params=None, body=None):
        c = self.config
        base, token = (c.render_api_url, c.render_api_key) if host == "render" else (c.vercel_api_url, c.vercel_token)
        params = {k: v for k, v in (params or {}).items() if v is not None}
        if host == "vercel" and c.vercel_team_id:
            params["teamId"] = c.vercel_team_id
        try:
            r = httpx.request(method, base + path, headers={"Authorization": f"Bearer {token}"}, params=params, json=body, timeout=20)
        except httpx.HTTPError as e:
            raise Transient(f"{NAMES[host]}: {type(e).__name__}") from e
        if r.is_success:
            return r.json() if r.content else {}
        if method == "GET" or r.status_code >= 500 or r.status_code == 429:
            raise Transient(f"{NAMES[host]} answered {r.status_code}")
        try:
            said = r.json()
            said = said.get("message") or (said.get("error") or {}).get("message") or ""
        except (ValueError, AttributeError):
            said = ""
        raise Permanent(f"{NAMES[host]} answered {r.status_code}. {str(said)[:300]}".strip())

    def connected(self, project):
        """The hosts this project uses and we hold a key for."""
        c = self.config
        return [h for h, ok in (("render", c.render_api_key and project["render_service_id"]), ("vercel", c.vercel_token and project["vercel_project_id"])) if ok]

    # reading
    def deploys(self, project, host):
        """Production deploys, newest first, in one shape for both hosts."""
        if host == "render":
            found = self._call("GET", "render", f"/v1/services/{project['render_service_id']}/deploys", {"limit": 20})
            return [
                {"host": "Render", "id": d["id"], "raw": d["status"], "state": RENDER_STATE.get(d["status"], "building"), "sha": (d.get("commit") or {}).get("id"),
                 "at": when(d.get("createdAt")), "trigger": d.get("trigger"), "action": None, "goes_back": d["status"] == "deactivated"}
                for d in (item["deploy"] for item in found)
            ]  # fmt: skip
        found = self._call("GET", "vercel", "/v6/deployments", {"projectId": project["vercel_project_id"], "target": "production", "limit": 20})["deployments"]
        out = []
        for d in found:
            raw, meta = d.get("state") or d.get("readyState"), d.get("meta") or {}
            state = VERCEL_STATE.get(raw, "building")
            if state == "live" and d.get("readySubstate") in ("STAGED", "ROLLING"):  # built, but visitors do not get it (yet)
                state = raw = "staged" if d["readySubstate"] == "STAGED" else "building"
            out.append({"host": "Vercel", "id": d["uid"], "raw": raw, "state": state, "sha": meta.get("githubCommitSha"), "at": when(d.get("created")),
                        "trigger": None, "action": meta.get("nightshiftAction"), "goes_back": state == "live" and d.get("isRollbackCandidate") is not False})  # fmt: skip
        return out

    def of_commit(self, project, host, sha):
        return next((d for d in self.deploys(project, host) if d["sha"] == sha), None)

    def versions(self, project, host):
        """(what visitors get now, the version before it). Either can be None."""
        found = self.deploys(project, host)
        if host == "render":
            live = next((d for d in found if d["raw"] == "live"), None)
        else:
            on = ((self._vercel_project(project).get("targets") or {}).get("production") or {}).get("id")
            live = next((d for d in found if d["id"] == on), None)
        if not live:
            return None, None
        older = found[found.index(live) + 1 :]
        if live["trigger"] == "rollback":  # Render makes a new deploy for a rollback, so "before" counts from the original one
            original = [i for i, d in enumerate(older) if d["sha"] == live["sha"]]
            older = older[original[-1] + 1 :] if original else []
        return live, next((d for d in older if d["goes_back"] and d["sha"] != live["sha"]), None)

    def auto_deploys(self, project):
        return self._call("GET", "render", f"/v1/services/{project['render_service_id']}").get("autoDeploy") != "no"

    def _vercel_project(self, project):
        return self._call("GET", "vercel", f"/v9/projects/{project['vercel_project_id']}")

    # changing
    def start(self, project, host, sha=None, action=None):
        """Build and deploy a commit, or the newest one. Returns the deploy's ID when the host gives it at once."""
        if host == "render":
            return self._call("POST", "render", f"/v1/services/{project['render_service_id']}/deploys", body={"commitId": sha} if sha else {}).get("id")
        p = self._vercel_project(project)
        link = p.get("link") or {}
        if link.get("type") != "github":
            raise Permanent("This Vercel project is not connected to a GitHub repository")
        source = {"type": "github", "repoId": link["repoId"], "ref": link.get("productionBranch") or project["default_branch"], **({"sha": sha} if sha else {})}
        body = {"name": p["name"], "project": p["id"], "target": "production", "gitSource": source, "meta": {"nightshiftAction": str(action)}}
        # Without forceNew, Vercel could hand back the old build, which does not have a changed setting.
        return self._call("POST", "vercel", "/v13/deployments", {"forceNew": "1", "skipAutoDetectionConfirmation": "1"}, body)["id"]

    def go_back(self, project, host, target):
        if host == "render":
            return self._call("POST", "render", f"/v1/services/{project['render_service_id']}/rollback", body={"deployId": target}).get("id")
        self._call("POST", "vercel", f"/v1/projects/{project['vercel_project_id']}/rollback/{target}")
        return target

    def promote(self, project, deploy_id):
        """After a rollback, Vercel builds new versions but does not show them until one is promoted."""
        self._call("POST", "vercel", f"/v10/projects/{project['vercel_project_id']}/promote/{deploy_id}")

    def set_env(self, project, host, name, value):
        try:
            if host == "render":
                self._call("PUT", "render", f"/v1/services/{project['render_service_id']}/env-vars/{name}", body={"value": value})
            else:
                body = {"key": name, "value": value, "type": "encrypted", "target": ["production"]}
                self._call("POST", "vercel", f"/v10/projects/{project['vercel_project_id']}/env", {"upsert": "true"}, body)
        except Permanent as e:  # a host could repeat the value in its complaint
            raise Permanent(str(e).replace(value, "[hidden]")) from None

    def find(self, project, host, operation, since, action, target=None):
        """The deploy that an interrupted request made, if it did."""
        if operation == "rollback" and host == "vercel":
            live, _ = self.versions(project, host)
            return target if live and live["id"] == target else None
        for d in self.deploys(project, host):
            if host == "vercel" and d["action"] == str(action):
                return d["id"]
            wanted = ("rollback",) if operation == "rollback" else ("api", "manual")
            if host == "render" and d["at"] and d["at"] >= since - dt.timedelta(seconds=5) and d["trigger"] in wanted:
                return d["id"]
        return None

    def state(self, project, host, deploy_id):
        if host == "vercel":  # only the project knows what visitors really get
            live, _ = self.versions(project, host)
            if live and live["id"] == deploy_id:
                return "live"
        found = next((d for d in self.deploys(project, host) if d["id"] == deploy_id), None)
        if not found:
            return "building"
        if host == "vercel" and found["state"] == "live" and not (live and live["at"] > found["at"]):
            return "building"  # ready, but production has not switched to it yet
        return found["state"]

    def healthy(self, url):
        """(ok, what happened). Free Render services need about a minute to wake up."""
        try:
            r = httpx.get(url, timeout=75, follow_redirects=True, headers={"User-Agent": "nightshift-health-check"})
            return r.status_code < 400, f"{url} answered {r.status_code}"
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            return False, f"{url}: {type(e).__name__}"
