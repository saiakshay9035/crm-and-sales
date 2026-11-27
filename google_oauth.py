"""
1-Click Google OAuth Integration (Gmail + Google Calendar).
- Generates CSRF-protected OAuth 2.0 consent URLs
- Exchanges authorization codes and stores Fernet-encrypted tokens in calendar_connections
- Registers connected Gmail addresses into the multi-inbox rotation pool
- Queries live Google Calendar freeBusy slots and creates real Google Meet events
"""

import logging
import urllib.parse
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import jwt
import requests

from config import settings
import database
from security import encrypt_secret, decrypt_secret

logger = logging.getLogger("google_oauth")

GOOGLE_AUTH_BASE = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
GOOGLE_FREEBUSY_URL = "https://www.googleapis.com/calendar/v3/freeBusy"
GOOGLE_EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars/primary/events"

SCOPES = [
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/userinfo.email",
]


class GoogleOAuthError(Exception):
    pass


def is_google_oauth_configured() -> bool:
    return bool(settings.GOOGLE_CLIENT_ID and settings.GOOGLE_CLIENT_SECRET)


def get_google_auth_url(org_id: str = "org_default") -> str:
    if not is_google_oauth_configured():
        raise GoogleOAuthError(
            "Google OAuth client credentials not configured "
            "(set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)."
        )
    state_token = jwt.encode(
        {"org_id": org_id, "nonce": str(uuid.uuid4())[:8], "iat": int(datetime.now(timezone.utc).timestamp())},
        settings.JWT_SECRET,
        algorithm="HS256",
    )
    params = {
        "client_id": settings.GOOGLE_CLIENT_ID,
        "redirect_uri": settings.GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "state": state_token,
    }
    return f"{GOOGLE_AUTH_BASE}?{urllib.parse.urlencode(params)}"


def verify_oauth_state(state_token: str) -> str:
    try:
        payload = jwt.decode(state_token, settings.JWT_SECRET, algorithms=["HS256"])
        return payload.get("org_id") or "org_default"
    except jwt.InvalidTokenError as e:
        raise GoogleOAuthError(f"Invalid or tampered OAuth state token: {e}")


def exchange_code_for_tokens(code: str, state: str) -> Dict[str, Any]:
    if not is_google_oauth_configured():
        raise GoogleOAuthError("Google OAuth client credentials not configured.")

    org_id = verify_oauth_state(state)

    token_res = requests.post(
        GOOGLE_TOKEN_URL,
        data={
            "code": code,
            "client_id": settings.GOOGLE_CLIENT_ID,
            "client_secret": settings.GOOGLE_CLIENT_SECRET,
            "redirect_uri": settings.GOOGLE_REDIRECT_URI,
            "grant_type": "authorization_code",
        },
        timeout=10,
    )
    if token_res.status_code >= 400:
        raise GoogleOAuthError(f"Google token exchange failed ({token_res.status_code}): {token_res.text}")

    token_data = token_res.json()
    access_token = token_data.get("access_token", "")
    refresh_token = token_data.get("refresh_token", "")

    # Fetch Google account email
    user_res = requests.get(
        GOOGLE_USERINFO_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=10,
    )
    account_email = ""
    if user_res.status_code == 200:
        account_email = (user_res.json().get("email") or "").strip().lower()

    if not account_email:
        raise GoogleOAuthError("Could not retrieve Google account email from userinfo.")

    enc_access = encrypt_secret(access_token)
    enc_refresh = encrypt_secret(refresh_token)
    conn_id = f"gcal_{str(uuid.uuid4())[:8]}"

    with database._lock, database.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO calendar_connections (id, org_id, provider, account_email, access_token, refresh_token, status)
            VALUES (?, ?, 'GOOGLE', ?, ?, ?, 'CONNECTED')
            """,
            (conn_id, org_id, account_email, enc_access, enc_refresh),
        )
        conn.commit()

    # Register mailbox into the multi-inbox sender rotation pool
    existing = database.list_connected_accounts(org_id)
    if not any(a["email"].lower() == account_email for a in existing):
        database.add_connected_account(org_id, "GMAIL_OAUTH", account_email, daily_limit=50)

    return {
        "success": True,
        "connection_id": conn_id,
        "org_id": org_id,
        "account_email": account_email,
        "provider": "GOOGLE",
    }


def get_google_connection(org_id: str = "org_default") -> Optional[dict]:
    with database.get_connection() as conn:
        cur = conn.execute(
            "SELECT * FROM calendar_connections WHERE org_id = ? AND provider = 'GOOGLE' AND status = 'CONNECTED' ORDER BY created_at DESC LIMIT 1",
            (org_id,),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def fetch_google_calendar_busy_slots(org_id: str, time_min: str, time_max: str) -> List[Dict[str, str]]:
    """Queries Google Calendar freeBusy API if connected; returns [] otherwise."""
    conn_row = get_google_connection(org_id)
    if not conn_row or not conn_row.get("access_token"):
        return []

    try:
        access_token = decrypt_secret(conn_row["access_token"])
        res = requests.post(
            GOOGLE_FREEBUSY_URL,
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            json={"timeMin": time_min, "timeMax": time_max, "items": [{"id": "primary"}]},
            timeout=8,
        )
        if res.status_code != 200:
            logger.warning(f"[Google Calendar] freeBusy check returned {res.status_code}")
            return []
        calendars = res.json().get("calendars", {})
        return calendars.get("primary", {}).get("busy", [])
    except Exception as e:
        logger.warning(f"[Google Calendar] freeBusy check error: {e}")
        return []


def create_google_calendar_event(
    org_id: str,
    summary: str,
    start_iso: str,
    end_iso: str,
    attendee_email: str,
    time_zone: str = "UTC",
) -> Optional[Dict[str, Any]]:
    """Creates a live Google Calendar event with Google Meet link when OAuth is connected."""
    conn_row = get_google_connection(org_id)
    if not conn_row or not conn_row.get("access_token"):
        return None

    try:
        access_token = decrypt_secret(conn_row["access_token"])
        payload = {
            "summary": summary,
            "start": {"dateTime": start_iso, "timeZone": time_zone},
            "end": {"dateTime": end_iso, "timeZone": time_zone},
            "attendees": [{"email": attendee_email}],
            "conferenceData": {
                "createRequest": {
                    "requestId": f"sdr-{uuid.uuid4().hex[:8]}",
                    "conferenceSolutionKey": {"type": "hangoutsMeet"},
                }
            },
        }
        res = requests.post(
            f"{GOOGLE_EVENTS_URL}?conferenceDataVersion=1&sendUpdates=all",
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            json=payload,
            timeout=10,
        )
        if res.status_code in (200, 201):
            data = res.json()
            return {
                "event_id": data.get("id"),
                "hangout_link": data.get("hangoutLink", ""),
                "html_link": data.get("htmlLink", ""),
            }
        logger.warning(f"[Google Calendar] Event creation failed ({res.status_code}): {res.text}")
    except Exception as e:
        logger.warning(f"[Google Calendar] Event creation error: {e}")
    return None


GMAIL_HISTORY_URL = "https://gmail.googleapis.com/gmail/v1/users/me/history"
GMAIL_MESSAGE_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages"


def _decode_b64url(data: str) -> str:
    import base64
    if not data:
        return ""
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad).decode("utf-8", errors="replace")


def _extract_gmail_body(payload: dict) -> str:
    if not payload:
        return ""
    body_data = (payload.get("body") or {}).get("data")
    if body_data:
        return _decode_b64url(body_data)
    for part in payload.get("parts") or []:
        if part.get("mimeType") == "text/plain" and (part.get("body") or {}).get("data"):
            return _decode_b64url(part["body"]["data"])
    for part in payload.get("parts") or []:
        nested = _extract_gmail_body(part)
        if nested:
            return nested
    return ""


def sync_gmail_history(email_address: str, history_id: str, org_id: str = "org_default") -> Dict[str, Any]:
    """
    Syncs new inbound messages from Gmail API users.history.list and routes
    them into Agent 8 (ConversationIntelligenceAgent).
    """
    conn_row = None
    with database.get_connection() as conn:
        if email_address and email_address != "me":
            cur = conn.execute(
                "SELECT * FROM calendar_connections WHERE lower(account_email) = ? AND provider = 'GOOGLE' AND status = 'CONNECTED' ORDER BY created_at DESC LIMIT 1",
                (email_address.strip().lower(),),
            )
            r = cur.fetchone()
            conn_row = dict(r) if r else None
    if not conn_row:
        conn_row = get_google_connection(org_id)

    if not conn_row or not conn_row.get("access_token"):
        return {"synced": 0, "status": "NO_GOOGLE_CONNECTION"}

    resolved_org = conn_row.get("org_id") or org_id
    access_token = decrypt_secret(conn_row["access_token"])
    headers = {"Authorization": f"Bearer {access_token}"}

    hist_res = requests.get(
        GMAIL_HISTORY_URL,
        headers=headers,
        params={"startHistoryId": history_id, "historyTypes": "messageAdded"},
        timeout=10,
    )
    if hist_res.status_code != 200:
        return {"synced": 0, "status": f"HISTORY_ERROR_{hist_res.status_code}"}

    from conversation_intelligence import conversation_agent
    processed = 0
    for record in hist_res.json().get("history", []):
        for added in record.get("messagesAdded", []):
            msg_id = (added.get("message") or {}).get("id")
            if not msg_id:
                continue
            msg_res = requests.get(f"{GMAIL_MESSAGE_URL}/{msg_id}", headers=headers, params={"format": "full"}, timeout=10)
            if msg_res.status_code != 200:
                continue
            msg_json = msg_res.json()
            payload = msg_json.get("payload", {})
            hdrs = {h["name"].lower(): h["value"] for h in payload.get("headers", []) if "name" in h and "value" in h}
            sender = hdrs.get("from", "")
            recipient = hdrs.get("to", conn_row.get("account_email", ""))
            subject = hdrs.get("subject", "")
            rfc_msg_id = hdrs.get("message-id", msg_id)
            in_reply_to = hdrs.get("in-reply-to")
            references = hdrs.get("references")
            body_text = _extract_gmail_body(payload) or msg_json.get("snippet", "")
            if sender and body_text:
                conversation_agent.process_inbound_email(
                    sender_email=sender,
                    recipient_email=recipient,
                    subject=subject,
                    body_text=body_text,
                    message_id=rfc_msg_id,
                    in_reply_to=in_reply_to,
                    references_header=references,
                    provider="GMAIL_PUSH",
                    org_id=resolved_org,
                    raw_payload=msg_json,
                )
                processed += 1

    return {"synced": processed, "status": "OK", "history_id": history_id}
