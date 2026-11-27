import hashlib
import hmac
import json
import uuid
import pytest
from fastapi.testclient import TestClient

from security import (
    create_access_token,
    verify_access_token,
    encrypt_secret,
    decrypt_secret,
    verify_webhook_signature,
    sanitize_http_url,
)
from config import settings
import database
from dashboard import app, escape_lead


def test_jwt_issue_and_tamper_rejection():
    token = create_access_token("usr_1", "org_alpha", "ceo@alpha.io", "OWNER")
    claims = verify_access_token(token)
    assert claims["sub"] == "usr_1"
    assert claims["org_id"] == "org_alpha"
    assert claims["role"] == "OWNER"

    with pytest.raises(ValueError):
        verify_access_token(token + "tampered")


def test_fernet_secret_encryption_roundtrip():
    raw_oauth = "ya29.a0AfH6SMB_oauth_refresh_token_secret"
    encrypted = encrypt_secret(raw_oauth)
    assert encrypted != raw_oauth
    assert decrypt_secret(encrypted) == raw_oauth


def test_webhook_hmac_signature_verification():
    secret = "whsec_test_secret_123"
    body = b'{"from":"prospect@acme.io","text":"Interested"}'
    valid_sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    assert verify_webhook_signature(body, valid_sig, secret=secret) is True
    assert verify_webhook_signature(body, "sha256=deadbeef", secret=secret) is False
    assert verify_webhook_signature(body, None, secret=secret) is False


def test_xss_and_javascript_url_sanitization():
    assert sanitize_http_url("javascript:alert(1)") == ""
    assert sanitize_http_url("data:text/html,<script>alert(1)</script>") == ""
    assert sanitize_http_url("https://linkedin.com/in/founder") == "https://linkedin.com/in/founder"

    dirty = {
        "company_name": "<script>alert(1)</script>Acme",
        "linkedin_url": "javascript:alert(document.cookie)",
        "evidence": [{"source_url": "javascript:void(0)", "evidence_extracted": '<img src=x onerror=alert(1)>'}]
    }
    cleaned = escape_lead(dirty)
    assert "<script>" not in cleaned["company_name"]
    assert cleaned["linkedin_url"] == ""
    assert cleaned["evidence"][0]["source_url"] == ""
    assert "<img" not in cleaned["evidence"][0]["evidence_extracted"]


def test_cross_tenant_idor_blocked_by_jwt_and_webhook_sig(monkeypatch):
    from icp_background_worker import worker_instance
    monkeypatch.setattr(worker_instance, "start", lambda: None)
    monkeypatch.setattr(worker_instance, "stop", lambda: None)

    org_a = f"org_a_{uuid.uuid4().hex[:6]}"
    org_b = f"org_b_{uuid.uuid4().hex[:6]}"
    database.add_connected_account(org_b, "SMTP", f"secret_{org_b}@b.io", daily_limit=50)

    token_a = create_access_token("usr_a", org_a, "a@a.io", "OWNER")

    with TestClient(app) as client:
        # Attempt IDOR: Org A user tries to read Org B's sender accounts
        res = client.get(
            f"/api/sender-accounts?org_id={org_b}",
            headers={"Authorization": f"Bearer {token_a}"}
        )
        assert res.status_code == 200
        accounts = res.json()["accounts"]
        # Must NOT see Org B's account
        assert all(a["org_id"] == org_a for a in accounts)

        # Invalid bearer token must be rejected with 401
        bad_res = client.get(
            "/api/sender-accounts",
            headers={"Authorization": "Bearer invalid.jwt.token"}
        )
        assert bad_res.status_code == 401

        # Webhook HMAC check when WEBHOOK_SECRET is set
        monkeypatch.setattr(settings, "WEBHOOK_SECRET", "whsec_live_999")
        wh_bad = client.post("/api/webhooks/inbound-email", json={"from": "x@y.com", "text": "hi"})
        assert wh_bad.status_code == 403
