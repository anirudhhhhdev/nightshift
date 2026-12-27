"""Sends queued notifications by email (Brevo) and to a chat webhook (Discord or Slack)."""
import logging

import httpx

log = logging.getLogger("nightshift.notify")


def channels(config):
    found = []
    if config.notify_webhook_url:
        found.append("webhook")
    if config.brevo_api_key and config.email_from and config.notify_email_to:
        found.append("email")
    return found


def _send(config, channel, subject, text):
    if channel == "webhook":
        r = httpx.post(config.notify_webhook_url, json={"content": text, "text": text}, timeout=15)
    else:
        r = httpx.post(
            "https://api.brevo.com/v3/smtp/email", headers={"api-key": config.brevo_api_key}, timeout=15,
            json={"sender": {"email": config.email_from, "name": "Nightshift"}, "to": [{"email": config.notify_email_to}], "subject": subject, "textContent": text},
        )  # fmt: skip
    r.raise_for_status()


def flush(store):
    """Send what is waiting. A message counts as sent once every configured channel took it."""
    config, targets = store.config, channels(store.config)
    if not targets:
        return
    rows = store.all(
        """UPDATE notifications SET attempts=attempts+1 WHERE id IN (SELECT id FROM notifications
           WHERE sent_at IS NULL AND attempts<5 AND created_at > now()-interval '1 day' ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 20) RETURNING *"""
    )
    link = store.get("public_url") or config.public_url  # the worker has no address of its own
    for n in rows:
        try:
            for channel in targets:
                _send(config, channel, f"Nightshift: {n['kind'].replace('_', ' ')}", f"{n['message']}\n{link}")
            store.run("UPDATE notifications SET sent_at=now() WHERE id=%s", n["id"])
        except httpx.HTTPError as e:  # never log the URL: a webhook address is itself a secret
            log.warning("notification %s not sent: %s", n["id"], type(e).__name__)
