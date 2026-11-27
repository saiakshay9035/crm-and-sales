"""
Security utilities for the Autonomous AI SDR Platform:
- HS256 JWT creation and verification for multi-tenant auth
- Fernet symmetric encryption for OAuth tokens and stored secrets
- HMAC-SHA256 webhook signature verification
- Safe HTTP(S) URL sanitization against XSS / javascript: URI injection
"""

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import urllib.parse
from typing import Dict, Optional

import jwt
from cryptography.fernet import Fernet, InvalidToken

from config import settings


def _get_fernet() -> Fernet:
    raw_key = (settings.ENCRYPTION_KEY or settings.JWT_SECRET or "dev-fallback-key").encode("utf-8")
    digest = hashlib.sha256(raw_key).digest()
    fernet_key = base64.urlsafe_b64encode(digest)
    return Fernet(fernet_key)


def create_access_token(
    user_id: str,
    org_id: str,
    email: str,
    role: str = "MEMBER",
    expires_hours: int = 24
) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": user_id,
        "org_id": org_id,
        "email": email,
        "role": role,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=expires_hours)).timestamp())
    }
    return jwt.encode(payload, settings.JWT_SECRET, algorithm="HS256")


def verify_access_token(token: str) -> Dict[str, str]:
    try:
        payload = jwt.decode(token, settings.JWT_SECRET, algorithms=["HS256"])
        if not payload.get("sub") or not payload.get("org_id"):
            raise ValueError("Token missing required subject or org_id claims.")
        return payload
    except jwt.ExpiredSignatureError:
        raise ValueError("Token has expired.")
    except jwt.InvalidTokenError as e:
        raise ValueError(f"Invalid authentication token: {e}")


def encrypt_secret(plaintext: str) -> str:
    if not plaintext:
        return ""
    return _get_fernet().encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt_secret(ciphertext: str) -> str:
    if not ciphertext:
        return ""
    try:
        return _get_fernet().decrypt(ciphertext.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        raise ValueError("Failed to decrypt stored credential.")


def verify_webhook_signature(
    raw_body: bytes,
    signature_header: Optional[str],
    secret: Optional[str] = None
) -> bool:
    """
    Verifies HMAC-SHA256 signature on inbound webhooks.
    If no webhook secret is configured, returns True (open dev mode);
    if configured, strictly enforces constant-time HMAC verification.
    """
    active_secret = secret if secret is not None else settings.WEBHOOK_SECRET
    if not active_secret:
        return True
    if not signature_header:
        return False

    sig_clean = signature_header.strip()
    if sig_clean.startswith("sha256="):
        sig_clean = sig_clean[7:]

    expected = hmac.new(active_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig_clean)


def sanitize_http_url(raw_url: str) -> str:
    """Allows only http:// and https:// URLs; neutralizes javascript:/data: XSS vectors."""
    url = (raw_url or "").strip()
    if not url:
        return ""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        return ""
    return url
