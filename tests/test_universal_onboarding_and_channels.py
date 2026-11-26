import pytest
import uuid
import database
from scraper import extract_phones_and_whatsapp
from onboarding_agent import onboarding_agent, validate_public_url, SSRFBlockedError
from whatsapp_service import WhatsAppService, WhatsAppServiceError
from channel_router import channel_router
from dashboard import onboard_from_website_endpoint, whatsapp_status_endpoint, route_channel_endpoint


def test_ssrf_guard_blocks_internal_and_metadata_urls():
    blocked_urls = [
        "http://127.0.0.1:5050/admin",
        "http://localhost:8000",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal",
        "http://192.168.1.1/router",
        "http://myservice.local/api"
    ]
    for bad_url in blocked_urls:
        with pytest.raises(SSRFBlockedError):
            validate_public_url(bad_url)

    assert validate_public_url("example.com") == "https://example.com"


def test_extract_phones_and_whatsapp_links():
    sample_html = '''
    <div>
        Call us at <a href="tel:+1 (415) 555-0199">+1 415 555 0199</a> or
        message us on <a href="https://wa.me/971501234567">WhatsApp</a>.
        India desk: +91 98765 43210
    </div>
    '''
    res = extract_phones_and_whatsapp(sample_html)
    assert "+971501234567" in res["whatsapp_numbers"]
    assert "+14155550199" in res["phones"]
    assert "+919876543210" in res["phones"]


def test_universal_website_onboarding_real_estate_and_saas():
    # 1. Real Estate agency with WhatsApp link
    org_re = f"org_re_{uuid.uuid4().hex[:6]}"
    res_re = onboarding_agent.onboard_from_website(
        website_url="https://emirateslivingrealty.ae",
        org_id=org_re,
        calendar_link="https://cal.com/emiratesliving/15min",
        override_text="Luxury commercial real estate brokerage in Dubai. Contact us at https://wa.me/971501234567."
    )
    assert res_re["success"] is True
    assert res_re["industry"] == "Real Estate & PropTech"
    assert "WHATSAPP" in res_re["recommended_channels"]
    assert "+971501234567" in res_re["detected_whatsapp_numbers"]

    # Verify DB persistence
    org_rec = database.get_organization(org_re)
    assert org_rec["website_url"] == "https://emirateslivingrealty.ae"
    assert org_rec["calendar_link"] == "https://cal.com/emiratesliving/15min"
    icps = database.get_icp_profiles(org_re)
    assert len(icps) >= 1

    # 2. B2B SaaS
    org_saas = f"org_saas_{uuid.uuid4().hex[:6]}"
    res_saas = onboarding_agent.onboard_from_website(
        website_url="https://cloudmetrics.io",
        org_id=org_saas,
        override_text="Cloud observability platform and developer API for engineering teams."
    )
    assert res_saas["industry"] == "Software & B2B SaaS"
    assert "EMAIL" in res_saas["recommended_channels"]


def test_global_region_lead_support():
    uid = uuid.uuid4().hex[:6]
    lead = {
        "id": f"glob_{uid}",
        "org_id": "org_global_test",
        "company_name": "Mumbai FinTech Labs",
        "domain": f"mumbaifintech{uid}.in",
        "location": "Mumbai, India",
        "founder_name": "Rohan Sharma",
        "founder_title": "Founder & CEO",
        "email": f"rohan{uid}@mumbaifintech.in",
        "phone": "+919876543210",
        "whatsapp_number": "+919876543210",
        "preferred_channel": "WHATSAPP",
        "tech_summary": "B2B payments infrastructure.",
        "deliverability_score": 95,
        "deliverability_status": "IDENTITY_VERIFIED_CURRENT",
        "linkedin_url": f"https://www.linkedin.com/in/rohansharma{uid}",
        "icp_reason": "Global FinTech",
        "allow_all_regions": True
    }
    assert database.add_lead(lead) is True
    saved = database.get_lead_by_id(lead["id"])
    assert saved["whatsapp_number"] == "+919876543210"
    assert saved["preferred_channel"] == "WHATSAPP"
    database.remove_lead(lead["id"])


def test_whatsapp_service_compliance_and_dispatch(monkeypatch):
    # Unconfigured status check
    unconf = WhatsAppService(access_token="", phone_number_id="")
    assert unconf.get_status()["status"] == "CREDENTIALS_REQUIRED"
    with pytest.raises(WhatsAppServiceError):
        unconf.send_message("+14155550199", "Hello!")

    # Configured + mocked Meta Graph API
    captured = {}
    class MockResp:
        status_code = 200
        def json(self):
            return {"messages": [{"id": "wamid.12345"}]}

    def mock_post(url, headers=None, json=None, timeout=10):
        captured["url"] = url
        captured["payload"] = json
        return MockResp()

    import requests
    monkeypatch.setattr(requests, "post", mock_post)

    svc = WhatsAppService(access_token="tok_test", phone_number_id="123456789")
    res = svc.send_message("+971501234567", "I hope this email finds you well. Let's delve into your growth.")
    assert res["success"] is True
    assert res["message_id"] == "wamid.12345"
    # Verify AI buzzwords were stripped before dispatch
    sent_body = captured["payload"]["text"]["body"].lower()
    assert "hope this email finds you well" not in sent_body
    assert "delve" not in sent_body


def test_channel_router_and_endpoints():
    wa_lead = {
        "founder_name": "Tariq Al Mansoor",
        "company_name": "Gulf Homes",
        "location": "Dubai, UAE",
        "email": "tariq@gulfhomes.ae",
        "whatsapp_number": "+971501234567",
        "tech_summary": "Commercial real estate advisory."
    }
    assert channel_router.select_best_channel(wa_lead, "Real Estate") == "WHATSAPP"

    saas_lead = {
        "founder_name": "Jane Doe",
        "company_name": "MetricFlow",
        "location": "San Francisco, US",
        "email": "jane@metricflow.io",
        "tech_summary": "Cloud BI analytics."
    }
    assert channel_router.select_best_channel(saas_lead, "Software & B2B SaaS") == "EMAIL"

    note = channel_router.generate_linkedin_connection_note("Jane Doe", "MetricFlow", "Cloud BI analytics")
    assert len(note) < 300
    assert "Jane" in note

    # Endpoint checks
    ws_status = whatsapp_status_endpoint()
    assert ws_status["success"] is True
    routed = route_channel_endpoint({"lead": wa_lead, "org_industry": "Real Estate", "calendar_link": "https://cal.com/demo"})
    assert routed["recommended_channel"] == "WHATSAPP"
    assert "https://cal.com/demo" in routed["whatsapp_message"]
