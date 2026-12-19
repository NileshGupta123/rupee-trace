"""Request authentication helpers: webhook signatures and the admin token."""

import hashlib
import hmac
from typing import Optional

from fastapi import Header, HTTPException

from app.config import settings


def sign_body(secret: str, body: bytes) -> str:
    """Hex HMAC-SHA256 of the raw request body."""
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def signature_is_valid(secret: str, body: bytes, signature: Optional[str]) -> bool:
    """Constant-time check of an X-Signature header against the raw body."""
    if not secret or not signature:
        return False
    expected = sign_body(secret, body)
    return hmac.compare_digest(expected, signature.strip().lower())


def require_admin(x_admin_token: Optional[str] = Header(default=None)) -> None:
    """Protect endpoints that change data. Open when ADMIN_TOKEN is not configured."""
    token = settings.admin_token
    if not token:
        return
    if not x_admin_token or not hmac.compare_digest(token, x_admin_token):
        raise HTTPException(status_code=401, detail="Missing or wrong X-Admin-Token header.")