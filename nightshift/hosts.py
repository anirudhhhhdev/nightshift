"""Read-only checks of Render, Vercel and public URLs."""
import httpx

from .errors import Transient

RENDER_DONE = {"live": "live", "deactivated": "live"}
RENDER_BAD = {"build_failed", "update_failed", "canceled", "pre_deploy_failed"}


class Hosts:
    def __init__(self, config):
        self.config = config

    def _get(self, url, token, **params):
        try:
            r = httpx.get(url, headers={"Authorization": f"Bearer {token}"}, params=params, timeout=20)
            r.raise_for_status()
            return r.json()
        except httpx.HTTPError as e:
            raise Transient(f"{httpx.URL(url).host}: {type(e).__name__}") from e

    def render(self, service_id, sha=None):
        """The latest deploy, or the one of a commit. None when there is none."""
        if not (self.config.render_api_key and service_id):
            return None
        deploys = [d["deploy"] for d in self._get(f"https://api.render.com/v1/services/{service_id}/deploys", self.config.render_api_key, limit=20)]
        d = next((d for d in deploys if not sha or (d.get("commit") or {}).get("id") == sha), None)
        return d and {"host": "Render", "raw": d["status"], "state": RENDER_DONE.get(d["status"], "failed" if d["status"] in RENDER_BAD else "building")}

    def vercel(self, project_id, sha=None):
        if not (self.config.vercel_token and project_id):
            return None
        params = {"projectId": project_id, "target": "production", "limit": 20}
        if self.config.vercel_team_id:
            params["teamId"] = self.config.vercel_team_id
        found = self._get("https://api.vercel.com/v6/deployments", self.config.vercel_token, **params)["deployments"]
        d = next((d for d in found if not sha or (d.get("meta") or {}).get("githubCommitSha") == sha), None)
        raw = d and (d.get("state") or d.get("readyState"))
        return d and {"host": "Vercel", "raw": raw, "state": {"READY": "live", "ERROR": "failed", "CANCELED": "failed"}.get(raw, "building")}

    def healthy(self, url):
        """(ok, what happened). Free Render services need about a minute to wake up."""
        try:
            r = httpx.get(url, timeout=75, follow_redirects=True, headers={"User-Agent": "nightshift-health-check"})
            return r.status_code < 400, f"{url} answered {r.status_code}"
        except httpx.HTTPError as e:
            return False, f"{url}: {type(e).__name__}"
