"""Settings from the environment. Secrets live only here or, encrypted, in the credentials table."""
import base64
import hashlib
import os
from dataclasses import dataclass, field


def _env(name, default=""):
    return field(default_factory=lambda: os.environ.get(name, default).strip())


@dataclass
class Config:
    database_url: str = _env("DATABASE_URL")
    app_secret: str = _env("APP_SECRET")
    setup_token: str = _env("SETUP_TOKEN")
    # Render sets RENDER_EXTERNAL_URL by itself.
    public_url: str = field(
        default_factory=lambda: (os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "http://localhost:8000").rstrip("/")
    )
    anthropic_api_key: str = _env("ANTHROPIC_API_KEY")
    anthropic_base_url: str = _env("ANTHROPIC_BASE_URL")
    model: str = _env("AGENT_MODEL", "claude-opus-5-6")
    effort: str = _env("AGENT_EFFORT", "medium")
    github_api_url: str = _env("GITHUB_API_URL", "https://api.github.com")
    github_web_url: str = _env("GITHUB_WEB_URL", "https://github.com")
    render_api_url: str = _env("RENDER_API_URL", "https://api.render.com")
    render_api_key: str = _env("RENDER_API_KEY")
    vercel_api_url: str = _env("VERCEL_API_URL", "https://api.vercel.com")
    vercel_token: str = _env("VERCEL_TOKEN")
    vercel_team_id: str = _env("VERCEL_TEAM_ID")
    notify_webhook_url: str = _env("NOTIFY_WEBHOOK_URL")
    brevo_api_key: str = _env("BREVO_API_KEY")
    email_from: str = _env("EMAIL_FROM")
    notify_email_to: str = _env("NOTIFY_EMAIL_TO")
    lease_seconds: int = field(default_factory=lambda: int(os.environ.get("LEASE_SECONDS", "90")))
    poll_seconds: float = field(default_factory=lambda: float(os.environ.get("POLL_SECONDS", "10")))

    def validate(self):
        if not self.database_url:
            raise SystemExit("DATABASE_URL is not set")
        if len(self.app_secret) < 32:
            raise SystemExit("APP_SECRET must be set and at least 32 characters long")

    @property
    def fernet_key(self):
        return base64.urlsafe_b64encode(hashlib.sha256(b"nightshift-credentials:" + self.app_secret.encode()).digest())
