import uuid
from datetime import datetime, timezone, timedelta
import pytest
import requests

import database
from config import settings
from security import decrypt_secret
from google_oauth import (
    get_google_auth_url,
    verify_oauth_state,
    exchange_code_for_tokens,
    get_google_connection,
    GoogleOAuthError,
)
from calendar_booking import calendar_agent


def test_postgres_sql_dialect_translation():
    # 1. Parameter placeholder translation (preserving '?' inside string literals)
    sql1 = "SELECT * FROM leads WHERE org_id = ? AND notes = 'what?'"
    pg1 = database.translate_sql_for_postgres(sql1)
    assert pg1 == "SELECT * FROM leads WHERE org_id = %s AND notes = 'what?'"

    # 2. AUTOINCREMENT -> SERIAL PRIMARY KEY
    sql2 = "CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT)"
    pg2 = database.translate_sql_for_postgres(sql2)
    assert "SERIAL PRIMARY KEY" in pg2
    assert "AUTOINCREMENT" not in pg2

    # 3. PRAGMA table_info -> information_schema.columns
    pg3 = database.translate_sql_for_postgres("PRAGMA table_info(leads)")
    assert "information_schema.columns" in pg3
    assert "leads" in pg3

    # 4. INSERT OR IGNORE -> ON CONFLICT DO NOTHING
    pg4 = database.translate_sql_for_postgres("INSERT OR IGNORE INTO organizations (id, name) VALUES (?, ?)")
    assert "ON CONFLICT DO NOTHING" in pg4
    assert "%s, %s" in pg4

    # 5. INSERT OR REPLACE -> ON CONFLICT (id) DO UPDATE
    pg5 = database.translate_sql_for_postgres("INSERT OR REPLACE INTO leads (id, email, status) VALUES (?, ?, ?)")
    assert "ON CONFLICT (id) DO UPDATE SET email = EXCLUDED.email, status = EXCLUDED.status" in pg5

    # 6. Timestamp comparison
    pg6 = database.translate_sql_for_postgres("SELECT * FROM scheduled_actions WHERE datetime(scheduled_for) <= datetime(?)")
    assert "scheduled_for::timestamptz <= %s::timestamptz" in pg6


def test_google_oauth_url_and_encrypted_token_exchange(monkeypatch):
    # Unconfigured raises GoogleOAuthError
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "")
    with pytest.raises(GoogleOAuthError):
        get_google_auth_url("org_test")

    # Configured
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "test-client-id.apps.googleusercontent.com")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "test-client-secret")

    org_id = f"org_gcal_{uuid.uuid4().hex[:6]}"
    with database._lock, database.get_connection() as conn:
        conn.execute("INSERT OR IGNORE INTO organizations (id, name) VALUES (?, ?)", (org_id, "GCal Org"))
        conn.commit()

    auth_url = get_google_auth_url(org_id)
    assert "accounts.google.com/o/oauth2/v2/auth" in auth_url
    assert "calendar.events" in auth_url
    assert "gmail.send" in auth_url

    # Extract state from URL
    import urllib.parse
    parsed = urllib.parse.urlparse(auth_url)
    state_token = urllib.parse.parse_qs(parsed.query)["state"][0]
    assert verify_oauth_state(state_token) == org_id

    # Mock Google token & userinfo endpoints
    class MockResp:
        def __init__(self, status_code, data):
            self.status_code = status_code
            self._data = data
            self.text = str(data)

        def json(self):
            return self._data

    def mock_post(url, data=None, headers=None, json=None, timeout=10):
        if "oauth2.googleapis.com/token" in url:
            return MockResp(200, {"access_token": "ya29.real_access", "refresh_token": "1//real_refresh"})
        if "freeBusy" in url:
            # Block tomorrow 10:00 AM UTC
            tmrw = (datetime.now(timezone.utc) + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
            return MockResp(200, {
                "calendars": {
                    "primary": {
                        "busy": [{"start": tmrw.isoformat(), "end": (tmrw + timedelta(minutes=30)).isoformat()}]
                    }
                }
            })
        if "calendars/primary/events" in url:
            return MockResp(201, {"id": "evt_gcal_99", "hangoutLink": "https://meet.google.com/real-gcal-link"})
        return MockResp(404, {})

    def mock_get(url, headers=None, timeout=10):
        return MockResp(200, {"email": f"founder_{org_id}@gmail.com"})

    monkeypatch.setattr(requests, "post", mock_post)
    monkeypatch.setattr(requests, "get", mock_get)

    res = exchange_code_for_tokens("auth_code_123", state_token)
    assert res["success"] is True
    assert res["account_email"] == f"founder_{org_id}@gmail.com"

    # Verify tokens are encrypted in DB (never stored in plaintext)
    conn_row = get_google_connection(org_id)
    assert conn_row is not None
    assert conn_row["access_token"] != "ya29.real_access"
    assert decrypt_secret(conn_row["access_token"]) == "ya29.real_access"

    # Verify connected_accounts rotation pool was auto-populated
    pool = database.list_connected_accounts(org_id)
    assert any(a["email"] == f"founder_{org_id}@gmail.com" and a["provider"] == "GMAIL_OAUTH" for a in pool)

    # Verify calendar_agent uses real Google Meet link on booking
    slots = calendar_agent.get_available_slots(org_id, days_ahead=5)
    assert len(slots) >= 1
    uid = uuid.uuid4().hex[:6]
    lead = {
        "id": f"gcal_lead_{uid}",
        "org_id": org_id,
        "company_name": "GCal Test Co",
        "domain": f"gcaltest{uid}.io",
        "location": "San Francisco, US",
        "founder_name": "Nina Patel",
        "founder_title": "CEO",
        "email": f"nina{uid}@gcaltest.io",
        "tech_summary": "Cloud AI.",
        "deliverability_score": 95,
        "deliverability_status": "IDENTITY_VERIFIED_CURRENT",
        "linkedin_url": f"https://www.linkedin.com/in/ninapatel{uid}",
        "icp_reason": "SaaS",
    }
    database.add_lead(lead)
    booking = calendar_agent.book_meeting(
        org_id=org_id,
        lead_id=lead["id"],
        start_time=slots[0]["start_time"],
        end_time=slots[0]["end_time"],
        title="Sync with Nina",
        explicit_prospect_agreement=True,
    )
    assert booking["meeting_link"] == "https://meet.google.com/real-gcal-link"
    database.remove_lead(lead["id"])
