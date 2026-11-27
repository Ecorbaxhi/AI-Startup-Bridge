import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx

from .config import settings


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def new_invitation():
    token = secrets.token_urlsafe(32)
    return token, token_digest(token), utc_now() + timedelta(hours=48)


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def validate_email_settings():
    if not settings.resend_api_key or not settings.email_from or not settings.app_base_url:
        raise ValueError("Set RESEND_API_KEY, EMAIL_FROM, and APP_BASE_URL before sending invitations.")
    url = urlsplit(settings.app_base_url)
    if (
        not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
        or url.path not in ("", "/")
        or url.scheme not in ("http", "https")
        or (url.scheme != "https" and url.hostname not in ("localhost", "127.0.0.1"))
    ):
        raise ValueError("APP_BASE_URL must be an HTTPS origin (HTTP is allowed only for localhost).")


def send_invitation(email: str, token: str):
    validate_email_settings()
    link = f"{settings.app_base_url.rstrip('/')}/set-password#{token}"
    response = httpx.post(
        "https://api.resend.com/emails",
        headers={"Authorization": f"Bearer {settings.resend_api_key}"},
        json={
            "from": settings.email_from,
            "to": [email],
            "subject": "You're invited to Albania AI Startup Bridge",
            "text": (
                "You've been invited to Albania AI Startup Bridge.\n\n"
                f"Set your password within 48 hours: {link}\n\n"
                "If you weren't expecting this invitation, you can ignore this email."
            ),
        },
        timeout=15,
    )
    response.raise_for_status()
