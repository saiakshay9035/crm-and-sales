import base64
import json
import uuid
import pytest
import requests
from fastapi.testclient import TestClient

import database
from config import settings
from security import encrypt_secret
from enricher import AIProspectEnricher
from conversation_intelligence import conversation_agent
from qualification_agent import qualification_agent
from google_oauth import sync_gmail_history
from worker_tasks import task_process_due_sequences, task_sync_gmail_history
from dashboard import app


def test_structured_llm_reply_classification_and_unsub_override(monkeypatch):
    # Nuanced reply that doesn't match simple keywords
    nuanced = "Ping me after our Q3 board offsite wraps up."
    monkeypatch.setattr(
        AIProspectEnricher,
        "complete_json",
        lambda self, prompt: {
            "intent": "FOLLOW_UP_LATER",
            "confidence_score": 0.91,
            "evidence_text": "after our Q3 board offsite wraps up",
            "recommended_action": "Defer outreach until post-Q3.",
            "requires_human_approval": False,
        },
    )
    res = conversation_agent.classify_reply(nuanced)
    assert res.intent == "FOLLOW_UP_LATER"
    assert res.confidence_score == 0.91

    # Deterministic UNSUBSCRIBE MUST NEVER be overridden even if LLM says INTERESTED
    monkeypatch.setattr(
        AIProspectEnricher,
        "complete_json",
        lambda self, prompt: {"intent": "INTERESTED", "confidence_score": 0.99},
    )
    unsub_res = conversation_agent.classify_reply("Please unsubscribe me from your emails.")
    assert unsub_res.intent == "UNSUBSCRIBE"
    assert unsub_res.confidence_score == 1.0


def test_structured_llm_bant_keeps_unknowns_unknown(monkeypatch):
    uid = uuid.uuid4().hex[:6]
    org_id = f"org_bant_{uid}"
    lead = {
        "id": f"bant_{uid}",
        "org_id": org_id,
        "company_name": "BantTestCo",
        "domain": f"bant{uid}.io",
        "location": "New York, US",
        "founder_name": "Claire Danes",
        "founder_title": "Operations Manager",
        "email": f"claire{uid}@bant.io",
        "tech_summary": "Cloud ops.",
        "deliverability_score": 95,
        "deliverability_status": "IDENTITY_VERIFIED_CURRENT",
        "linkedin_url": f"https://www.linkedin.com/in/clairedanes{uid}",
        "icp_reason": "SaaS",
    }
    database.add_lead(lead)
    conv = database.create_or_get_conversation(org_id, lead["id"])
    database.add_conversation_message(
        org_id=org_id,
        conversation_id=conv["id"],
        direction="INBOUND",
        sender_email=lead["email"],
        recipient_email="sales@sdr.com",
        subject="Re: Ops",
        body_text="We are evaluating tools for our team."
    )

    monkeypatch.setattr(
        AIProspectEnricher,
        "complete_json",
        lambda self, prompt: {
            "budget": "UNKNOWN",
            "authority": "UNKNOWN",
            "need": "Evaluating outbound automation tools",
            "timeline": "UNKNOWN",
        },
    )
    report = qualification_agent.qualify_prospect(lead["id"], conversation_id=conv["id"], org_id=org_id)
    assert report.budget == "UNKNOWN"
    assert report.authority == "UNKNOWN"
    assert report.timeline == "UNKNOWN"
    assert "Evaluating outbound automation tools" in report.need
    database.remove_lead(lead["id"])


def test_gmail_push_pubsub_and_history_list_sync(monkeypatch):
    uid = uuid.uuid4().hex[:6]
    org_id = f"org_gpush_{uid}"
    with database._lock, database.get_connection() as conn:
        conn.execute("INSERT OR IGNORE INTO organizations (id, name) VALUES (?, ?)", (org_id, "GPush Org"))
        conn.execute(
            "INSERT INTO calendar_connections (id, org_id, provider, account_email, access_token, status) VALUES (?, ?, 'GOOGLE', ?, ?, 'CONNECTED')",
            (f"gcal_{uid}", org_id, f"rep_{uid}@gmail.com", encrypt_secret("ya29.mock_token")),
        )
        conn.commit()

    lead = {
        "id": f"gpush_lead_{uid}",
        "org_id": org_id,
        "company_name": "PushCorp",
        "domain": f"pushcorp{uid}.io",
        "location": "Austin, US",
        "founder_name": "Lucas Grey",
        "founder_title": "CEO",
        "email": f"lucas{uid}@pushcorp.io",
        "tech_summary": "DevTools.",
        "deliverability_score": 95,
        "deliverability_status": "IDENTITY_VERIFIED_CURRENT",
        "linkedin_url": f"https://www.linkedin.com/in/lucasgrey{uid}",
        "icp_reason": "DevTools",
    }
    database.add_lead(lead)

    # Mock Gmail API history.list and messages.get
    raw_reply = base64.urlsafe_b64encode(b"Sounds interesting, let's schedule a call next week!").decode("utf-8")

    class MockResp:
        def __init__(self, status_code, data):
            self.status_code = status_code
            self._data = data

        def json(self):
            return self._data

    def mock_get(url, headers=None, params=None, timeout=10):
        if "users/me/history" in url:
            return MockResp(200, {"history": [{"messagesAdded": [{"message": {"id": "gmail_msg_101"}}]}]})
        if "users/me/messages/gmail_msg_101" in url:
            return MockResp(200, {
                "id": "gmail_msg_101",
                "payload": {
                    "headers": [
                        {"name": "From", "value": lead["email"]},
                        {"name": "To", "value": f"rep_{uid}@gmail.com"},
                        {"name": "Subject", "value": "Re: PushCorp"},
                        {"name": "Message-ID", "value": f"<gmail-101-{uid}@mail.gmail.com>"},
                    ],
                    "mimeType": "text/plain",
                    "body": {"data": raw_reply},
                },
            })
        return MockResp(404, {})

    monkeypatch.setattr(requests, "get", mock_get)

    pubsub_data = base64.urlsafe_b64encode(
        json.dumps({"emailAddress": f"rep_{uid}@gmail.com", "historyId": "998877"}).encode("utf-8")
    ).decode("utf-8")

    from icp_background_worker import worker_instance
    monkeypatch.setattr(worker_instance, "start", lambda: None)
    monkeypatch.setattr(worker_instance, "stop", lambda: None)

    with TestClient(app) as client:
        res = client.post("/api/webhooks/gmail-push", json={"message": {"data": pubsub_data}})
        assert res.status_code == 200
        body = res.json()
        assert body["synced"] == 1
        assert body["status"] == "OK"

    updated_lead = database.get_lead_by_id(lead["id"])
    assert updated_lead["outcome_status"] == "MEETING_REQUESTED"
    database.remove_lead(lead["id"])


def test_celery_worker_tasks_and_external_worker_mode(monkeypatch):
    monkeypatch.setattr(settings, "EXTERNAL_WORKER_MODE", True)
    res = task_process_due_sequences.delay(max_batch=0, apply_pacing_jitter=False)
    assert "processed" in res


def test_playwright_ui_four_tabs_e2e(monkeypatch):
    from icp_background_worker import worker_instance
    monkeypatch.setattr(worker_instance, "start", lambda: None)
    monkeypatch.setattr(worker_instance, "stop", lambda: None)

    from playwright.sync_api import sync_playwright
    import threading
    import uvicorn
    import socket

    # Find free port
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()

    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(headless=True)
            except Exception as e:
                pytest.skip(f"Playwright Chromium binary not available in this environment: {e}")
                return

            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))

            page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
            assert "Outbound Revenue Operations" in page.content()

            # Click all 4 navigation tabs
            page.click("#nav-tab-onboarding")
            assert page.is_visible("#tab-onboarding")
            page.click("#nav-tab-inbox")
            assert page.is_visible("#tab-inbox")
            page.click("#nav-tab-senders")
            assert page.is_visible("#tab-senders")
            page.click("#nav-tab-pipeline")
            assert page.is_visible("#tab-pipeline")

            assert errors == []
            browser.close()
    finally:
        server.should_exit = True
