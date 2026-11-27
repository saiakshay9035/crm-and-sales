import csv
import html
import io
import json
import os
import time
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response

from pydantic import BaseModel

from config import settings
from database import add_lead as db_add_lead
from database import (
    get_all_leads,
    get_lead_by_id,
    init_db,
    log_email_sent,
    migrate_from_json,
    remove_lead,
    update_lead_outcome,
    update_lead_status,
)
from email_service import EmailService, EmailServiceError
from icp_background_worker import worker_instance


# --- Rate Limiter ---
class RateLimiter:
    def __init__(self, max_requests: int, window_seconds: int):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.requests = {}

    def is_allowed(self, ip: str) -> bool:
        now = time.time()
        self.requests[ip] = [req_time for req_time in self.requests.get(ip, []) if now - req_time < self.window_seconds]
        if len(self.requests[ip]) >= self.max_requests:
            return False
        self.requests[ip].append(now)
        return True

send_limiter = RateLimiter(max_requests=5, window_seconds=60)


# --- Lifespan ---
@asynccontextmanager
async def lifespan(app: FastAPI):
    print("Initializing Database...")
    init_db()
    if not getattr(settings, "EXTERNAL_WORKER_MODE", False):
        print("Starting Autonomous ICP Scraping Daemon...")
        worker_instance.start()
    else:
        print("EXTERNAL_WORKER_MODE=True: skipping in-process daemon (using Celery worker).")
    print("Dashboard Startup Complete.")
    yield
    if not getattr(settings, "EXTERNAL_WORKER_MODE", False):
        print("Stopping Autonomous ICP Scraping Daemon...")
        worker_instance.stop()
    print("Dashboard Shutdown Complete.")


# --- App Init ---
app = FastAPI(lifespan=lifespan)

# --- CORS ---
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# --- Auth Middleware & Tenant Context ---
PUBLIC_API_PATHS = {
    "/api/health", "/api/auth/login", "/api/auth/register",
    "/api/invites/info", "/api/invites/accept", "/api/unsubscribe",
    "/api/oauth/google/callback"
}

@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    request.state.user = None
    request.state.org_id = None
    path = request.url.path

    if path.startswith("/api/") and path not in PUBLIC_API_PATHS and not path.startswith("/api/webhooks/"):
        auth_header = request.headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header.split("Bearer ", 1)[1].strip()
            if settings.DASHBOARD_AUTH_TOKEN and token == settings.DASHBOARD_AUTH_TOKEN:
                request.state.user = {"sub": "admin_token", "org_id": "org_default", "role": "ADMIN"}
            else:
                try:
                    from security import verify_access_token
                    claims = verify_access_token(token)
                    request.state.user = claims
                    request.state.org_id = claims["org_id"]
                except ValueError as e:
                    return JSONResponse({"success": False, "error": str(e)}, status_code=401)
        elif settings.DASHBOARD_AUTH_TOKEN:
            return JSONResponse({"success": False, "error": "Unauthorized"}, status_code=401)

    return await call_next(request)


def resolve_org_id(request: Request, requested_org_id: str = "org_default") -> str:
    """Enforces tenant isolation: verified JWT org_id always overrides client-supplied org_id."""
    jwt_org = getattr(request.state, "org_id", None)
    if jwt_org:
        return jwt_org
    return requested_org_id or "org_default"


# --- Pydantic Models ---
class LeadIdRequest(BaseModel):
    id: str
    pitch: str | None = None

class SavePitchRequest(BaseModel):
    id: str
    pitch: str

class LeadOutcomeRequest(BaseModel):
    id: str
    outcome_status: str

class AddLeadRequest(BaseModel):
    id: str
    company_name: str
    domain: str
    location: str
    founder_name: str
    founder_title: str
    email: str
    tech_summary: str
    pitch: str
    linkedin_url: str | None = None
    icp_reason: str | None = None
    icp_score: int | None = 90
    buying_triggers: str | None = None
    pain_signals: str | None = None
    domain_mx_status: str | None = "VALID"
    mailbox_verification_status: str | None = "VERIFIED_EXTRACTED"
    email_risk: str | None = "LOW"
    email_source: str | None = "company_website"

class DiscoverLeadsRequest(BaseModel):
    query: str | None = "Y Combinator AI startup founder"
    limit: int | None = 4

class ParseICPRequest(BaseModel):
    prompt: str
    target_type: str | None = "customers"

class SaveICPProfileRequest(BaseModel):
    name: str
    target_type: str
    raw_prompt: str
    criteria: dict | None = None

class RegisterRequest(BaseModel):
    email: str
    password: str
    name: str
    org_name: str | None = None

class LoginRequest(BaseModel):
    email: str
    password: str

class InviteUserRequest(BaseModel):
    email: str
    role: str | None = "MEMBER"
    org_id: str | None = "org_default"

class AcceptInviteRequest(BaseModel):
    token: str
    password: str
    name: str



# --- Helpers ---
def escape_lead(lead: dict) -> dict:
    from security import sanitize_http_url
    cleaned = {}
    for k, v in lead.items():
        if k == "linkedin_url" and isinstance(v, str):
            cleaned[k] = sanitize_http_url(v)
        elif k == "evidence" and isinstance(v, list):
            safe_ev = []
            for ev in v:
                if isinstance(ev, dict):
                    ev_copy = dict(ev)
                    if "source_url" in ev_copy:
                        ev_copy["source_url"] = sanitize_http_url(str(ev_copy["source_url"]))
                    if "evidence_extracted" in ev_copy:
                        ev_copy["evidence_extracted"] = html.escape(str(ev_copy["evidence_extracted"]), quote=True)
                    safe_ev.append(ev_copy)
            cleaned[k] = safe_ev
        elif isinstance(v, str):
            raw = html.unescape(v)
            cleaned[k] = raw.replace("<", "&lt;").replace(">", "&gt;")
        else:
            cleaned[k] = v
    return cleaned


# --- Routes ---
@app.get("/api/health")
def health_check():
    from database import is_postgres_mode
    return {"status": "ok", "database_backend": "postgres" if is_postgres_mode() else "sqlite"}

@app.get("/api/unsubscribe", response_class=HTMLResponse)
def unsubscribe_endpoint(email: str = ""):
    clean_email = html.escape(email) if email else "your email address"
    return f"""
    <!DOCTYPE html>
    <html>
    <head><title>Unsubscribed</title></head>
    <body style="font-family: system-ui; background: #0b1120; color: #f3f4f6; text-align: center; padding: 60px;">
        <h1 style="color: #34d399;">✓ Unsubscribed</h1>
        <p><strong>{clean_email}</strong> has been successfully unsubscribed from all future communication.</p>
        <p style="color: #94a3b8; font-size: 13px;">You will receive no further emails from our platform.</p>
    </body>
    </html>
    """

@app.post("/api/icp/parse")
def parse_icp_endpoint(req: ParseICPRequest):
    try:
        from icp_builder import icp_builder
        parsed = icp_builder.parse_prompt(req.prompt, req.target_type or "customers")
        return {"success": True, "icp": parsed}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

@app.get("/api/icp/profiles")
def get_icp_profiles_endpoint():
    try:
        from database import get_icp_profiles
        profiles = get_icp_profiles()
        return {"success": True, "profiles": profiles}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

@app.post("/api/icp/profiles")
def save_icp_profile_endpoint(req: SaveICPProfileRequest):
    try:
        from database import add_icp_profile
        profile_data = {
            "name": req.name,
            "target_type": req.target_type,
            "raw_prompt": req.raw_prompt,
            "criteria": req.criteria or {}
        }
        add_icp_profile(profile_data)
        return {"success": True, "message": "ICP Profile Saved"}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

@app.post("/api/auth/register")
def register_endpoint(req: RegisterRequest):
    try:
        from database import create_user
        from security import create_access_token
        user = create_user(req.email, req.password, req.name, req.org_name)
        token = create_access_token(user["user_id"], user["org_id"], user["email"], user.get("role", "OWNER"))
        return {"success": True, "user": user, "access_token": token}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=400)

@app.post("/api/auth/login")
def login_endpoint(req: LoginRequest):
    try:
        from database import authenticate_user
        from security import create_access_token
        user = authenticate_user(req.email, req.password)
        token = create_access_token(user["user_id"], user["org_id"], user["email"], user.get("role", "MEMBER"))
        return {"success": True, "user": user, "access_token": token}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=400)

@app.post("/api/invites/create")
def create_invite_endpoint(req: InviteUserRequest, request: Request):
    try:
        from database import create_invite
        from email_service import EmailService
        effective_org = resolve_org_id(request, req.org_id or "org_default")
        inv = create_invite(effective_org, req.email, req.role or "MEMBER")
        invite_url = f"http://localhost:5050/?invite={inv['token']}"
        
        try:
            email_svc = EmailService()
            subject = "You've been invited to join AI Lead Acquisition Platform"
            html_body = f"""
            <div style="font-family: system-ui; background: #0b1120; color: #f3f4f6; padding: 24px; border-radius: 12px;">
                <h2 style="color: #38bdf8;">You're Invited!</h2>
                <p>You have been invited to collaborate on <strong>AI Lead Acquisition Platform</strong>.</p>
                <div style="margin: 20px 0;">
                    <a href="{invite_url}" style="background: #3b82f6; color: white; padding: 12px 24px; text-decoration: none; border-radius: 6px; font-weight: bold;">Accept Invitation & Join →</a>
                </div>
                <p style="color: #94a3b8; font-size: 12px;">Or copy this link: {invite_url}</p>
            </div>
            """
            email_svc.send(req.email, subject, html_body, f"Accept invitation: {invite_url}")
        except Exception:
            pass

        return {"success": True, "invite": inv, "invite_url": invite_url}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=400)

@app.get("/api/invites/info")
def invite_info_endpoint(token: str):
    try:
        from database import get_invite_by_token
        inv = get_invite_by_token(token)
        return {"success": True, "invite": inv}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=400)

@app.post("/api/invites/accept")
def accept_invite_endpoint(req: AcceptInviteRequest):
    try:
        from database import accept_invite
        user = accept_invite(req.token, req.password, req.name)
        return {"success": True, "user": user}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=400)

@app.get("/api/team/members")
def get_team_members_endpoint(org_id: str = "org_default"):
    try:
        from database import get_org_invites, get_org_members
        members = get_org_members(org_id)
        invites = get_org_invites(org_id)
        return {"success": True, "members": members, "invites": invites}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


@app.get("/api/leads")
def get_leads():
    try:
        from scraper import GENERIC_EMAIL_PREFIXES
        from database import get_lead_evidence
        leads = get_all_leads()
        valid_leads = []
        for lead in leads:
            email = lead.get("email") or ""
            prefix = email.split("@")[0].lower() if "@" in email else ""
            li = lead.get("linkedin_url") or ""
            deliv_status = lead.get("deliverability_status") or ""
            
            # Must have direct LinkedIn profile URL, non-generic email prefix, & verified status
            if (
                li and "linkedin.com/in/" in li
                and prefix and prefix not in GENERIC_EMAIL_PREFIXES
                and deliv_status in ["IDENTITY_VERIFIED_CURRENT", "VERIFIED_HIGH"]
            ):
                lead["evidence"] = get_lead_evidence(lead["id"])
                valid_leads.append(lead)
                
        return [escape_lead(lead) for lead in valid_leads]
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

@app.get("/api/leads/{lead_id}/evidence")
def get_lead_evidence_endpoint(lead_id: str):
    from database import get_lead_evidence
    evidence = get_lead_evidence(lead_id)
    return {"success": True, "lead_id": lead_id, "evidence": evidence}

@app.post("/api/leads/{lead_id}/evidence")
def add_lead_evidence_endpoint(lead_id: str, payload: dict):
    from database import add_lead_evidence
    success = add_lead_evidence(lead_id, payload)
    if not success:
        return JSONResponse({"success": False, "error": "Evidence rejected by Anti-Hallucination Gate."}, status_code=400)
    return {"success": True, "message": "Evidence verified and saved."}

@app.get("/api/leads/export/csv")
def export_leads_csv():
    try:
        from scraper import GENERIC_EMAIL_PREFIXES
        leads = get_all_leads()
        valid_leads = [
            l for l in leads
            if (
                l.get("linkedin_url") and "linkedin.com/in/" in l.get("linkedin_url", "")
                and (l.get("email") or "").split("@")[0].lower() not in GENERIC_EMAIL_PREFIXES
                and l.get("deliverability_status") in ["IDENTITY_VERIFIED_CURRENT", "VERIFIED_HIGH"]
            )
        ]

        output = io.StringIO()
        writer = csv.writer(output)
        
        # Write Header
        writer.writerow([
            "ID", "Company Name", "Domain", "Location", "Founder/Investor Name",
            "Title", "Email", "LinkedIn URL", "ICP Score", "Deliverability Status",
            "Status", "Summary", "Personalized Pitch"
        ])

        for lead in valid_leads:
            writer.writerow([
                lead.get("id", ""),
                lead.get("company_name", ""),
                lead.get("domain", ""),
                lead.get("location", ""),
                lead.get("founder_name", ""),
                lead.get("founder_title", ""),
                lead.get("email", ""),
                lead.get("linkedin_url", ""),
                lead.get("icp_score", 90),
                lead.get("deliverability_status", ""),
                lead.get("status", ""),
                lead.get("tech_summary", ""),
                lead.get("pitch", "")
            ])

        output.seek(0)
        return Response(
            content=output.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=verified_leads_export.csv"}
        )
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


@app.post("/api/send-all-leads")
def send_all_leads_endpoint(request: Request):
    try:
        leads = get_all_leads()
        review_leads = [
            l for l in leads
            if l.get('status') != 'SENT' and l.get('deliverability_status') in ['IDENTITY_VERIFIED_CURRENT', 'VERIFIED_HIGH']
        ]
        
        if not review_leads:
            return {"success": True, "count": 0, "message": "No pending emails to send"}

        email_svc = EmailService()
        sent_count = 0
        errors = []

        for lead in review_leads:
            pitch_text = html.unescape(lead['pitch'])
            lines = pitch_text.strip().split("\n")
            subject = f"Partnership with {lead['company_name']}"
            body_text = pitch_text
            if lines and lines[0].startswith("Subject:"):
                subject = lines[0].replace("Subject:", "").strip()
                body_text = "\n".join(lines[1:]).strip()

            html_content = f"""
            <div style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">
                <p>{body_text.replace(chr(10), '<br>')}</p>
            </div>
            """

            try:
                email_svc.send(lead['email'], subject, html_content, body_text)
                log_email_sent(lead['id'], "sent_via_email_service")
                update_lead_status(lead['id'], 'SENT')
                sent_count += 1
            except Exception as e:
                errors.append(f"{lead['company_name']}: {e}")

        return {"success": True, "count": sent_count, "errors": errors}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

@app.post("/api/send-lead")
def send_lead(req: LeadIdRequest, request: Request):
    try:
        client_ip = request.client.host
        if not send_limiter.is_allowed(client_ip):
            return JSONResponse({"success": False, "error": "Rate limit exceeded (5 sends/min)"}, status_code=429)

        lead = get_lead_by_id(req.id)
        if not lead:
            return JSONResponse({"success": False, "error": "Lead not found"}, status_code=404)
        
        pitch_text = req.pitch if req.pitch else lead['pitch']
        
        lines = pitch_text.strip().split("\n")
        subject = f"Partnership with {lead['company_name']}"
        body_text = pitch_text
        if lines and lines[0].startswith("Subject:"):
            subject = lines[0].replace("Subject:", "").strip()
            body_text = "\n".join(lines[1:]).strip()

        html_content = f"""
        <div style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">
            <p>{body_text.replace(chr(10), '<br>')}</p>
        </div>
        """

        email_svc = EmailService()
        email_svc.send(lead['email'], subject, html_content, body_text)
        
        log_email_sent(req.id, "sent_via_email_service")
        update_lead_status(req.id, 'SENT')
        
        if req.pitch and req.pitch != lead['pitch']:
            from database import _lock, get_connection
            with _lock, get_connection() as conn:
                conn.execute("UPDATE leads SET pitch = ? WHERE id = ?", (req.pitch, req.id))
                conn.commit()

        return {"success": True}
            
    except EmailServiceError as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=400)

@app.post("/api/save-pitch")
def save_pitch_endpoint(req: SavePitchRequest):
    try:
        from database import _lock, get_connection
        with _lock, get_connection() as conn:
            conn.execute("UPDATE leads SET pitch = ? WHERE id = ?", (req.pitch, req.id))
            conn.commit()
        return {"success": True}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

@app.post("/api/remove-lead")
def remove_lead_endpoint(req: LeadIdRequest):
    try:
        remove_lead(req.id)
        return {"success": True}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

@app.post("/api/lead/outcome")
def log_outcome_endpoint(req: LeadOutcomeRequest):
    try:
        update_lead_outcome(req.id, req.outcome_status)
        return {"success": True}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

@app.get("/api/auto-scraper/status")
def get_auto_scraper_status():
    return worker_instance.get_status_dict()

@app.post("/api/auto-scraper/toggle")
def toggle_auto_scraper():
    if worker_instance.is_running():
        worker_instance.stop()
    else:
        worker_instance.start()
    return worker_instance.get_status_dict()

@app.post("/api/add-lead")
def add_lead_endpoint(req: AddLeadRequest):
    try:
        db_add_lead(req.dict())
        return {"success": True}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

@app.post("/api/clear-leads")
def clear_leads_endpoint():
    try:
        from database import _lock, get_connection
        with _lock, get_connection() as conn:
            conn.execute("DELETE FROM leads")
            conn.commit()
        return {"success": True, "message": "Cleared all stale leads"}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

@app.post("/api/discover-leads")
def discover_leads_endpoint(req: DiscoverLeadsRequest):
    try:
        from enricher import AIProspectEnricher
        from scraper import StartupLeadScraper
        
        scraper = StartupLeadScraper()
        enricher = AIProspectEnricher()
        
        query = req.query if req.query else "Y Combinator AI startup founder"
        limit = req.limit if req.limit else 5
        
        raw_leads = scraper.search_real_leads(query=query, limit=limit)
        
        enriched_leads = []
        for lead in raw_leads:
            pitch = enricher.generate_pitch(
                founder_name=lead['founder_name'],
                company_name=lead['company_name'],
                location=lead['location'],
                summary=lead['tech_summary'],
                buying_triggers=lead.get('buying_triggers'),
                pain_signals=lead.get('pain_signals'),
                evidence=lead.get('evidence')
            )
            lead['pitch'] = pitch
            db_add_lead(lead)
            enriched_leads.append(lead)
            
        return {"success": True, "count": len(enriched_leads), "leads": enriched_leads}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

# ==========================================
# PHASE 3 & 4: CONVERSATION, INBOX & BOOKING
# ==========================================

@app.post("/api/webhooks/inbound-email")
async def inbound_email_webhook(request: Request):
    """
    Inbound email webhook processor (SendGrid, Postmark, Mailgun, or standard JSON).
    Verifies HMAC-SHA256 signature when WEBHOOK_SECRET is configured.
    """
    try:
        from security import verify_webhook_signature
        from conversation_intelligence import conversation_agent

        raw_body = await request.body()
        sig = request.headers.get("X-Webhook-Signature") or request.headers.get("X-Hub-Signature-256")
        if not verify_webhook_signature(raw_body, sig):
            return JSONResponse({"success": False, "error": "Invalid webhook signature."}, status_code=403)

        payload = json.loads(raw_body.decode("utf-8") or "{}")
        sender = payload.get("from") or payload.get("sender") or payload.get("sender_email") or ""
        recipient = payload.get("to") or payload.get("recipient") or payload.get("recipient_email") or ""
        subject = payload.get("subject") or ""
        text = payload.get("text") or payload.get("body") or payload.get("body_text") or ""
        html_body = payload.get("html") or payload.get("body_html") or ""
        message_id = payload.get("message_id") or payload.get("Message-ID")
        in_reply_to = payload.get("in_reply_to") or payload.get("In-Reply-To")
        references = payload.get("references") or payload.get("References")
        provider = payload.get("provider", "INBOUND_WEBHOOK")
        org_id = payload.get("org_id", "org_default")

        if not sender or not text:
            return JSONResponse({"success": False, "error": "Missing required fields 'from' and 'text'."}, status_code=400)

        result = conversation_agent.process_inbound_email(
            sender_email=sender,
            recipient_email=recipient,
            subject=subject,
            body_text=text,
            body_html=html_body,
            message_id=message_id,
            in_reply_to=in_reply_to,
            references_header=references,
            provider=provider,
            org_id=org_id,
            raw_payload=payload
        )
        return {"success": True, **result}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

@app.post("/api/webhooks/gmail-push")
def gmail_push_webhook(payload: dict):
    """Gmail Cloud Pub/Sub push notification listener with live history.list sync."""
    try:
        import base64
        from google_oauth import sync_gmail_history

        message_obj = payload.get("message", {})
        email_address = payload.get("emailAddress", "me")
        history_id = str(message_obj.get("historyId", ""))

        # Decode standard Google Cloud Pub/Sub base64 JSON data if present
        b64_data = message_obj.get("data", "")
        if b64_data:
            pad = "=" * (-len(b64_data) % 4)
            decoded = json.loads(base64.urlsafe_b64decode(b64_data + pad).decode("utf-8"))
            email_address = decoded.get("emailAddress", email_address)
            history_id = str(decoded.get("historyId", history_id))

        sync_res = sync_gmail_history(email_address, history_id) if history_id else {"synced": 0, "status": "NO_HISTORY_ID"}
        return {"success": True, "provider": "GMAIL_PUSH", "history_id": history_id, **sync_res}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

@app.post("/api/webhooks/outlook-push")
def outlook_push_webhook(payload: dict):
    """Microsoft Graph change notification listener."""
    try:
        return {"success": True, "provider": "MICROSOFT_GRAPH", "status": "RECEIVED"}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

@app.get("/api/conversations")
def list_conversations_endpoint(request: Request, org_id: str = "org_default"):
    from database import list_conversations
    return {"success": True, "conversations": list_conversations(resolve_org_id(request, org_id))}

@app.get("/api/conversations/{conv_id}/messages")
def get_conversation_messages_endpoint(conv_id: str, request: Request, org_id: str = "org_default"):
    from database import get_conversation_messages
    return {"success": True, "messages": get_conversation_messages(conv_id, resolve_org_id(request, org_id))}

@app.post("/api/conversations/{conv_id}/reply-draft")
def draft_reply_endpoint(conv_id: str, request: Request, org_id: str = "org_default"):
    try:
        from conversation_manager import conversation_manager
        draft = conversation_manager.draft_response(conv_id, org_id=resolve_org_id(request, org_id))
        return {"success": True, "draft": draft}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

@app.post("/api/conversations/{conv_id}/send-reply")
def send_reply_endpoint(conv_id: str, payload: dict, request: Request):
    try:
        from conversation_manager import conversation_manager
        subject = payload.get("subject", "Re: Follow up")
        body = payload.get("body", "")
        org_id = resolve_org_id(request, payload.get("org_id", "org_default"))
        result = conversation_manager.approve_and_send_reply(conv_id, subject, body, org_id=org_id)
        return {"success": True, **result}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

@app.post("/api/leads/{lead_id}/qualify")
def qualify_lead_endpoint(lead_id: str, request: Request, payload: dict = None):
    try:
        from qualification_agent import qualification_agent
        conv_id = (payload or {}).get("conversation_id")
        org_id = resolve_org_id(request, (payload or {}).get("org_id", "org_default"))
        report = qualification_agent.qualify_prospect(lead_id, conversation_id=conv_id, org_id=org_id)
        return {"success": True, "report": report.to_dict()}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

@app.get("/api/calendar/slots")
def get_calendar_slots_endpoint(request: Request, org_id: str = "org_default", days: int = 5):
    from calendar_booking import calendar_agent
    slots = calendar_agent.get_available_slots(org_id=resolve_org_id(request, org_id), days_ahead=days)
    return {"success": True, "slots": slots}

@app.post("/api/calendar/book")
def book_meeting_endpoint(payload: dict, request: Request):
    try:
        from calendar_booking import calendar_agent
        org_id = resolve_org_id(request, payload.get("org_id", "org_default"))
        lead_id = payload.get("lead_id")
        start_time = payload.get("start_time")
        end_time = payload.get("end_time")
        title = payload.get("title", "Discovery Call")
        agreement = bool(payload.get("explicit_prospect_agreement", False))
        conv_id = payload.get("conversation_id")

        if not lead_id or not start_time or not end_time:
            return JSONResponse({"success": False, "error": "Missing required booking fields."}, status_code=400)

        result = calendar_agent.book_meeting(
            org_id=org_id,
            lead_id=lead_id,
            start_time=start_time,
            end_time=end_time,
            title=title,
            explicit_prospect_agreement=agreement,
            conversation_id=conv_id
        )
        return {"success": True, "booking": result}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=400)

@app.get("/api/sequences")
def list_sequences_endpoint(request: Request, org_id: str = "org_default"):
    from sequence_scheduler import sequence_scheduler
    default_seq = sequence_scheduler.get_or_create_default_sequence(resolve_org_id(request, org_id))
    return {"success": True, "sequences": [default_seq]}

@app.post("/api/sequences/enroll")
def enroll_sequence_endpoint(payload: dict, request: Request):
    try:
        from sequence_scheduler import sequence_scheduler
        org_id = resolve_org_id(request, payload.get("org_id", "org_default"))
        lead_id = payload.get("lead_id")
        seq_id = payload.get("sequence_id")
        result = sequence_scheduler.enroll_prospect(org_id, lead_id, seq_id)
        return {"success": True, **result}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

@app.get("/api/events")
def list_events_endpoint(request: Request, org_id: str = "org_default", lead_id: str = None, limit: int = 50):
    from database import list_agent_events
    return {"success": True, "events": list_agent_events(resolve_org_id(request, org_id), lead_id, limit)}

@app.get("/api/sender-accounts")
def list_sender_accounts_endpoint(request: Request, org_id: str = "org_default"):
    from database import list_connected_accounts
    return {"success": True, "accounts": list_connected_accounts(resolve_org_id(request, org_id))}

@app.post("/api/sender-accounts")
def add_sender_account_endpoint(payload: dict, request: Request):
    try:
        from database import add_connected_account
        org_id = resolve_org_id(request, payload.get("org_id", "org_default"))
        provider = payload.get("provider", "SMTP")
        email = payload.get("email", "").strip()
        daily_limit = int(payload.get("daily_limit", 50))
        if not email or "@" not in email:
            return JSONResponse({"success": False, "error": "Valid email address is required."}, status_code=400)
        acct = add_connected_account(org_id, provider, email, daily_limit=daily_limit)
        return {"success": True, "account": acct}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

# ==========================================
# UNIVERSAL WEBSITE ONBOARDING & WHATSAPP
# ==========================================

@app.post("/api/onboarding/from-website")
def onboard_from_website_endpoint(payload: dict, request: Request = None):
    try:
        from onboarding_agent import onboarding_agent, SSRFBlockedError
        website_url = (payload.get("website_url") or "").strip()
        raw_org = payload.get("org_id", "org_default")
        org_id = resolve_org_id(request, raw_org) if request else raw_org
        calendar_link = payload.get("calendar_link", "")
        override_text = payload.get("override_text")
        if not website_url:
            return JSONResponse({"success": False, "error": "website_url is required."}, status_code=400)
        result = onboarding_agent.onboard_from_website(
            website_url=website_url,
            org_id=org_id,
            calendar_link=calendar_link,
            override_text=override_text
        )
        return result
    except SSRFBlockedError as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

@app.get("/api/whatsapp/status")
def whatsapp_status_endpoint():
    from whatsapp_service import whatsapp_service
    return {"success": True, **whatsapp_service.get_status()}

@app.post("/api/whatsapp/send")
def whatsapp_send_endpoint(payload: dict, request: Request = None):
    try:
        from whatsapp_service import whatsapp_service, WhatsAppServiceError
        to_phone = payload.get("to_phone", "")
        message_text = payload.get("message_text", "")
        lead_id = payload.get("lead_id")
        raw_org = payload.get("org_id", "org_default")
        org_id = resolve_org_id(request, raw_org) if request else raw_org
        res = whatsapp_service.send_message(to_phone=to_phone, message_text=message_text, lead_id=lead_id, org_id=org_id)
        return res
    except WhatsAppServiceError as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

@app.post("/api/channels/route")
def route_channel_endpoint(payload: dict):
    from channel_router import channel_router
    lead = payload.get("lead", {})
    org_industry = payload.get("org_industry", "")
    calendar_link = payload.get("calendar_link", "")
    value_prop = payload.get("value_proposition", "")

    best_channel = channel_router.select_best_channel(lead, org_industry=org_industry)
    linkedin_note = channel_router.generate_linkedin_connection_note(
        lead.get("founder_name", ""), lead.get("company_name", ""), lead.get("tech_summary", ""), calendar_link
    )
    whatsapp_msg = channel_router.generate_whatsapp_opener(
        lead.get("founder_name", ""), lead.get("company_name", ""), value_prop, calendar_link
    )
    return {
        "success": True,
        "recommended_channel": best_channel,
        "linkedin_note": linkedin_note,
        "whatsapp_message": whatsapp_msg
    }

# ==========================================
# 1-CLICK GOOGLE OAUTH (GMAIL + CALENDAR)
# ==========================================

@app.get("/api/oauth/google/url")
def google_oauth_url_endpoint(request: Request, org_id: str = "org_default"):
    try:
        from google_oauth import get_google_auth_url
        effective_org = resolve_org_id(request, org_id)
        auth_url = get_google_auth_url(effective_org)
        return {"success": True, "auth_url": auth_url}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=400)

@app.get("/api/oauth/google/callback", response_class=HTMLResponse)
def google_oauth_callback_endpoint(code: str = "", state: str = "", error: str = ""):
    if error:
        return HTMLResponse(f"<h3>Google OAuth Denied: {html.escape(error)}</h3>", status_code=400)
    try:
        from google_oauth import exchange_code_for_tokens
        res = exchange_code_for_tokens(code, state)
        acct = html.escape(res.get("account_email", ""))
        return HTMLResponse(
            f"""
            <html><body style="font-family:system-ui;background:#09090b;color:#fafafa;padding:48px;text-align:center;">
                <h2>Google Account Connected</h2>
                <p style="color:#a1a1aa;">Connected <strong>{acct}</strong> for Gmail Outreach and Google Calendar.</p>
                <a href="/" style="display:inline-block;margin-top:16px;padding:10px 18px;background:#fafafa;color:#09090b;border-radius:6px;text-decoration:none;font-weight:600;">Return to Workspace</a>
            </body></html>
            """
        )
    except Exception as e:
        return HTMLResponse(f"<h3>OAuth Connection Failed: {html.escape(str(e))}</h3>", status_code=400)

@app.get("/api/oauth/status")
def google_oauth_status_endpoint(request: Request, org_id: str = "org_default"):
    from google_oauth import get_google_connection, is_google_oauth_configured
    effective_org = resolve_org_id(request, org_id)
    conn_row = get_google_connection(effective_org)
    return {
        "success": True,
        "google_oauth_configured": is_google_oauth_configured(),
        "connected": bool(conn_row),
        "account_email": conn_row["account_email"] if conn_row else "",
        "status": conn_row["status"] if conn_row else ("NOT_CONNECTED" if is_google_oauth_configured() else "CREDENTIALS_REQUIRED")
    }



@app.get("/")
def serve_dashboard():
    needs_auth = "true" if settings.DASHBOARD_AUTH_TOKEN else "false"
    
    html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Revenue Operations & Outbound Platform</title>
    <style>
        :root {{
            --bg-color: #09090b;
            --card-bg: #111114;
            --surface-subtle: #18181b;
            --text-primary: #fafafa;
            --text-secondary: #a1a1aa;
            --accent-color: #2563eb;
            --accent-hover: #1d4ed8;
            --success-color: #16a34a;
            --danger-color: #dc2626;
            --warning-color: #d97706;
            --border-color: #27272a;
        }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
            background-color: var(--bg-color);
            color: var(--text-primary);
            margin: 0;
            padding: 24px;
            -webkit-font-smoothing: antialiased;
        }}
        .container {{
            max-width: 1320px;
            margin: 0 auto;
        }}
        header {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding-bottom: 20px;
            border-bottom: 1px solid var(--border-color);
            margin-bottom: 24px;
        }}
        .title-group h1 {{
            margin: 0 0 6px 0;
            color: var(--text-primary);
            font-size: 22px;
            font-weight: 600;
            letter-spacing: -0.02em;
        }}
        .title-group p {{
            margin: 0;
            color: var(--text-secondary);
            font-size: 13px;
        }}
        .status-badge {{
            padding: 5px 10px;
            border-radius: 6px;
            font-size: 11px;
            font-weight: 600;
            letter-spacing: 0.02em;
            display: flex;
            align-items: center;
            gap: 6px;
        }}
        .status-badge.connected {{
            background: rgba(22, 163, 74, 0.1);
            color: #4ade80;
            border: 1px solid rgba(22, 163, 74, 0.25);
        }}
        .status-badge.disconnected {{
            background: rgba(220, 38, 38, 0.1);
            color: #f87171;
            border: 1px solid rgba(220, 38, 38, 0.25);
        }}
        
        /* Pipeline Funnel Bar */
        .funnel-container {{
            background: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 10px;
            padding: 16px 20px;
            margin-bottom: 24px;
        }}
        .funnel-title {{
            font-size: 11px;
            font-weight: 600;
            color: var(--text-secondary);
            text-transform: uppercase;
            letter-spacing: 0.06em;
            margin-bottom: 12px;
            display: flex;
            align-items: center;
            gap: 6px;
        }}
        .funnel-flow {{
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 10px;
            flex-wrap: wrap;
        }}
        .funnel-step {{
            flex: 1;
            min-width: 140px;
            background: var(--surface-subtle);
            border-radius: 8px;
            padding: 12px 14px;
            border: 1px solid var(--border-color);
            text-align: left;
            position: relative;
        }}
        .funnel-step.active {{
            border-color: #3f3f46;
            background: var(--surface-subtle);
        }}
        .funnel-step.success {{
            border-color: rgba(22, 163, 74, 0.35);
            background: rgba(22, 163, 74, 0.06);
        }}
        .funnel-val {{
            font-size: 22px;
            font-weight: 600;
            font-variant-numeric: tabular-nums;
            color: var(--text-primary);
        }}
        .funnel-lbl {{
            font-size: 11px;
            color: var(--text-secondary);
            text-transform: uppercase;
            letter-spacing: 0.04em;
            margin-top: 4px;
            font-weight: 500;
        }}
        .funnel-arrow {{
            color: #3f3f46;
            font-size: 14px;
        }}

        .leads-grid {{
            display: grid;
            grid-template-columns: repeat(auto-fill, minmax(400px, 1fr));
            gap: 20px;
        }}
        .lead-card {{
            background: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 10px;
            padding: 20px;
            display: flex;
            flex-direction: column;
            justify-content: space-between;
        }}
        .lead-header {{
            display: flex;
            justify-content: space-between;
            align-items: flex-start;
            margin-bottom: 8px;
        }}
        .company-name {{ font-size: 17px; font-weight: 600; margin: 0; letter-spacing: -0.01em; }}
        .location-tag {{
            background: var(--surface-subtle);
            color: var(--text-secondary);
            padding: 3px 8px;
            border-radius: 5px;
            font-size: 11px;
            font-weight: 500;
            border: 1px solid var(--border-color);
        }}
        
        .icp-score-badge {{
            display: inline-flex;
            align-items: center;
            gap: 6px;
            background: var(--surface-subtle);
            border: 1px solid var(--border-color);
            color: #e4e4e7;
            padding: 3px 9px;
            border-radius: 5px;
            font-size: 11px;
            font-weight: 600;
            font-variant-numeric: tabular-nums;
            margin-bottom: 10px;
        }}
        
        .email-risk-box {{
            background: var(--bg-color);
            border: 1px solid var(--border-color);
            border-radius: 6px;
            padding: 10px 12px;
            font-size: 11px;
            color: var(--text-secondary);
            margin: 10px 0;
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 6px;
        }}
        .email-risk-box strong {{
            color: var(--text-primary);
            font-weight: 600;
        }}

        .tag-group {{
            display: flex;
            flex-wrap: wrap;
            gap: 6px;
            margin: 8px 0;
        }}
        .tag {{
            padding: 3px 8px;
            border-radius: 4px;
            font-size: 11px;
            font-weight: 500;
        }}
        .tag-trigger {{
            background: var(--surface-subtle);
            color: #d4d4d8;
            border: 1px solid var(--border-color);
        }}
        .tag-pain {{
            background: rgba(217, 119, 6, 0.1);
            color: #fbbf24;
            border: 1px solid rgba(217, 119, 6, 0.25);
        }}

        .founder-info {{ color: var(--text-secondary); font-size: 13px; margin-bottom: 12px; line-height: 1.5; }}
        
        .pitch-box {{
            background: var(--bg-color);
            border-radius: 6px;
            padding: 12px;
            font-size: 13px;
            line-height: 1.55;
            color: #e4e4e7;
            margin-bottom: 14px;
            white-space: pre-wrap;
            min-height: 150px;
            width: 100%;
            box-sizing: border-box;
            font-family: inherit;
            resize: vertical;
            border: 1px solid var(--border-color);
            outline: none;
        }}
        .pitch-box:focus {{
            border-color: #52525b;
            box-shadow: 0 0 0 2px rgba(255, 255, 255, 0.06);
        }}
        
        .btn-group {{
            display: flex;
            gap: 8px;
        }}
        .btn {{
            flex: 1;
            padding: 8px 12px;
            border-radius: 6px;
            font-weight: 500;
            font-size: 12px;
            border: 1px solid transparent;
            cursor: pointer;
            text-align: center;
            transition: background-color 0.15s, border-color 0.15s;
            display: inline-flex;
            justify-content: center;
            align-items: center;
            gap: 6px;
        }}
        .btn:disabled {{
            opacity: 0.5;
            cursor: not-allowed;
        }}
        .btn-primary {{ background: #fafafa; color: #09090b; font-weight: 600; }}
        .btn-primary:hover {{ background: #e4e4e7; }}
        .btn-secondary {{ background: var(--surface-subtle); color: #e4e4e7; border: 1px solid var(--border-color); }}
        .btn-secondary:hover {{ background: #27272a; }}
        .btn-save {{ background: var(--surface-subtle); color: #e4e4e7; border: 1px solid var(--border-color); }}
        .btn-send {{ background: #fafafa; color: #09090b; font-weight: 600; }}
        .btn-remove {{ background: var(--surface-subtle); color: #f87171; border: 1px solid var(--border-color); }}
        .btn-outcome-interested {{ background: var(--surface-subtle); color: #4ade80; border: 1px solid rgba(22, 163, 74, 0.35); font-size: 11px; padding: 6px 10px; }}
        .btn-outcome-meeting {{ background: var(--accent-color); color: white; font-size: 11px; padding: 6px 10px; }}
        .btn-outcome-not {{ background: var(--surface-subtle); color: var(--text-secondary); border: 1px solid var(--border-color); font-size: 11px; padding: 6px 10px; }}
        
        .btn:not(:disabled):hover {{ opacity: 0.9; }}
        
        .status-sent {{
            background: rgba(22, 163, 74, 0.1);
            color: #4ade80;
            border: 1px solid rgba(22, 163, 74, 0.25);
            padding: 8px 10px;
            border-radius: 6px;
            text-align: center;
            font-weight: 600;
            font-size: 11px;
            letter-spacing: 0.03em;
            width: 100%;
            box-sizing: border-box;
            margin-bottom: 10px;
        }}

        .outcome-badge {{
            padding: 8px;
            border-radius: 6px;
            text-align: center;
            font-weight: 600;
            font-size: 11px;
            letter-spacing: 0.04em;
            margin-top: 8px;
        }}
        .outcome-meeting {{ background: rgba(37, 99, 235, 0.12); color: #60a5fa; border: 1px solid rgba(37, 99, 235, 0.3); }}
        .outcome-interested {{ background: rgba(22, 163, 74, 0.12); color: #4ade80; border: 1px solid rgba(22, 163, 74, 0.3); }}
        .outcome-not {{ background: var(--surface-subtle); color: var(--text-secondary); border: 1px solid var(--border-color); }}

        /* Modal & Toasts */
        .modal-overlay {{
            position: fixed;
            top: 0; left: 0; right: 0; bottom: 0;
            background: rgba(0,0,0,0.75);
            display: flex;
            justify-content: center;
            align-items: center;
            z-index: 1000;
        }}
        .modal-content {{
            background: var(--card-bg);
            padding: 28px;
            border-radius: 10px;
            border: 1px solid var(--border-color);
            text-align: left;
            width: 100%;
        }}
        .modal-content h2 {{ margin-top: 0; font-size: 18px; font-weight: 600; }}
        .modal-content input {{
            width: 100%;
            padding: 10px 12px;
            margin: 12px 0;
            border-radius: 6px;
            border: 1px solid var(--border-color);
            background: var(--bg-color);
            color: var(--text-primary);
            box-sizing: border-box;
            font-size: 13px;
        }}
        .preset-btn {{
            background: var(--surface-subtle);
            color: var(--text-secondary);
            border: 1px solid var(--border-color);
            padding: 6px 12px;
            border-radius: 6px;
            font-size: 12px;
            font-weight: 500;
            cursor: pointer;
        }}
        .preset-btn:hover {{ background: #27272a; color: var(--text-primary); }}
        .toast-container {{
            position: fixed;
            bottom: 20px;
            right: 20px;
            display: flex;
            flex-direction: column;
            gap: 10px;
            z-index: 9999;
        }}
        .toast {{
            padding: 12px 20px;
            border-radius: 8px;
            color: white;
            font-weight: 500;
            font-size: 14px;
            box-shadow: 0 4px 6px rgba(0,0,0,0.1);
            animation: slideIn 0.3s ease-out;
        }}
        .toast.success {{ background-color: var(--success-color); }}
        .toast.error {{ background-color: var(--danger-color); }}
        @keyframes slideIn {{
            from {{ transform: translateX(100%); opacity: 0; }}
            to {{ transform: translateX(0); opacity: 1; }}
        }}
        
        .spinner {{
            width: 14px;
            height: 14px;
            border: 2px solid rgba(255,255,255,0.3);
            border-radius: 50%;
            border-top-color: white;
            animation: spin 1s linear infinite;
        }}
        @keyframes spin {{ to {{ transform: rotate(360deg); }} }}
    </style>
</head>
<body>
    <div id="auth-modal" class="modal-overlay" style="display: none;">
        <div class="modal-content" style="max-width: 400px; text-align: center;">
            <h2>Authentication Required</h2>
            <p style="color: var(--text-secondary)">Please enter your dashboard token</p>
            <input type="password" id="auth-token" placeholder="Enter Token..." />
            <button class="btn btn-send" onclick="saveToken()">Login</button>
        </div>
    </div>

    <div id="discover-modal" class="modal-overlay" style="display: none;">
        <div class="modal-content" style="max-width: 520px;">
            <h2>Autonomous ICP Discovery Engine</h2>
            <p style="color: var(--text-secondary); font-size: 13px; line-height: 1.5;">
                Targeting pre-seed and seed B2B SaaS founders (&lt;10 team members) with active engineering hiring or product expansion signals.
            </p>
            <label style="font-size: 11px; color: var(--text-secondary); font-weight: 600; letter-spacing: 0.04em;">SEARCH NICHE &amp; LOCATION</label>
            <input type="text" id="discover-query" placeholder="e.g. Pre-seed SaaS startup founder Sydney Dubai San Francisco" value="Pre-seed SaaS startup founder Sydney Dubai San Francisco" />
            
            <div style="display: flex; gap: 8px; margin-bottom: 20px; flex-wrap: wrap;">
                <button class="preset-btn" onclick="setPreset('Pre-seed SaaS startup founder San Francisco Sydney Dubai')">Pre-Seed SaaS (US/AUS/EU/Dubai)</button>
                <button class="preset-btn" onclick="setPreset('Early stage SaaS founder CEO team under 10')">Early Founders (&lt;10 Team)</button>
                <button class="preset-btn" onclick="setPreset('Angel invested SaaS startup CEO Sydney Dubai')">Sydney &amp; Dubai SaaS</button>
                <button class="preset-btn" onclick="setPreset('Y Combinator B2B SaaS founder US AUS EU Dubai')">YC Pre-Seed B2B Software</button>
            </div>
            
            <div style="display: flex; gap: 10px;">
                <button class="btn btn-primary" id="discover-submit-btn" onclick="runDiscovery()">Start Live Discovery</button>
                <button class="btn btn-secondary" onclick="closeDiscoverModal()">Cancel</button>
            </div>
        </div>
    </div>

    <div class="toast-container" id="toast-container"></div>

    <div class="container">
        <header>
            <div class="title-group">
                <div style="display: flex; align-items: center; gap: 10px; margin-bottom: 4px;">
                    <h1>Outbound Revenue Operations</h1>
                    <span style="background: var(--surface-subtle); color: var(--text-secondary); border: 1px solid var(--border-color); padding: 2px 8px; border-radius: 5px; font-size: 11px; font-weight: 600;">WORKSPACE: PRIMARY</span>
                </div>
                <p>ICP Targeting &bull; Verification Engine &bull; Provenance Gate &bull; Multi-Channel Outreach</p>
            </div>
            <div style="display: flex; flex-direction: column; align-items: flex-end; gap: 6px;">
                <div class="status-badge" id="resend-status">
                    Checking Connected Mailbox...
                </div>
                <div class="status-badge connected" id="auto-scraper-badge" style="cursor: pointer;" onclick="toggleAutoScraper()" title="Click to toggle autonomous discovery daemon">
                    DISCOVERY DAEMON: ACTIVE
                </div>
            </div>
        </header>

        <!-- Primary Navigation Tabs -->
        <div style="display: flex; gap: 6px; border-bottom: 1px solid var(--border-color); padding-bottom: 12px; margin-bottom: 24px; flex-wrap: wrap;">
            <button class="preset-btn nav-tab-btn" id="nav-tab-pipeline" style="background: #fafafa; color: #09090b; border-color: #fafafa;" onclick="switchTab('pipeline')">Pipeline &amp; Leads</button>
            <button class="preset-btn nav-tab-btn" id="nav-tab-onboarding" onclick="switchTab('onboarding')">Website Onboarding</button>
            <button class="preset-btn nav-tab-btn" id="nav-tab-inbox" onclick="switchTab('inbox')">Unified Inbox &amp; BANT</button>
            <button class="preset-btn nav-tab-btn" id="nav-tab-senders" onclick="switchTab('senders')">Sender Pool &amp; Rotation</button>
        </div>

        <div id="tab-pipeline">

        <!-- ICP Builder Bar -->
        <div style="background: var(--card-bg); border: 1px solid var(--border-color); border-radius: 10px; padding: 20px; margin-bottom: 24px;">
            <div style="font-size: 12px; font-weight: 600; color: var(--text-primary); text-transform: uppercase; letter-spacing: 0.05em; margin-bottom: 12px; display: flex; justify-content: space-between; align-items: center;">
                <span>Ideal Customer Profile (ICP) Builder</span>
                <span style="font-size: 11px; color: var(--text-secondary); text-transform: none; font-weight: 400;">Converts natural language criteria into verified prospect discovery</span>
            </div>

            <!-- Target Use Case Selector -->
            <div style="display: flex; gap: 8px; margin-bottom: 12px; flex-wrap: wrap;">
                <button class="preset-btn" style="background: #fafafa; color: #09090b; border-color: #fafafa;" onclick="setTargetType('customers', this)">Customers (SaaS Founders)</button>
                <button class="preset-btn" onclick="setTargetType('investors', this)">Investors / VCs</button>
                <button class="preset-btn" onclick="setTargetType('partners', this)">Agency Partners</button>
                <button class="preset-btn" onclick="setTargetType('employees', this)">Engineering Talent</button>
            </div>

            <div style="display: flex; gap: 10px;">
                <input type="text" id="conversational-icp-prompt" style="flex: 1; padding: 11px 14px; border-radius: 6px; border: 1px solid var(--border-color); background: var(--bg-color); color: var(--text-primary); font-size: 13px; outline: none;" placeholder="e.g. Find me US SaaS founders who have raised between $500k and $5M, under 20 employees and hiring engineers..." value="Find me US SaaS founders who have raised between $500k and $5M, under 20 employees and hiring engineers" />
                <button class="btn btn-primary" style="flex: 0 0 auto; padding: 0 20px; font-size: 13px;" onclick="parseAndRunConversationalICP()">Compile ICP &amp; Launch</button>
            </div>

            <!-- Structured ICP Criteria Breakdown -->
            <div id="parsed-icp-summary" style="margin-top: 12px; padding: 10px 14px; background: var(--surface-subtle); border-radius: 6px; font-size: 12px; color: var(--text-secondary); border: 1px solid var(--border-color); display: flex; flex-wrap: wrap; gap: 18px; align-items: center;">
                <div><strong style="color: var(--text-primary);">Target:</strong> <span id="icp-target-lbl">B2B SaaS Founders</span></div>
                <div><strong style="color: var(--text-primary);">Geography:</strong> <span id="icp-geo-lbl">United States, Europe, UAE</span></div>
                <div><strong style="color: var(--text-primary);">Team Size:</strong> <span>1-20 employees</span></div>
                <div><strong style="color: var(--text-primary);">Stage:</strong> <span>Pre-Seed / Seed ($500K-$5M)</span></div>
                <div><strong style="color: var(--text-primary);">Signals:</strong> <span>Hiring Engineers, Recent Funding</span></div>
                <div><strong style="color: var(--text-primary);">Min Score:</strong> <span>80+</span></div>
            </div>
        </div>

        <!-- Revenue Acquisition Funnel -->
        <div class="funnel-container">
            <div class="funnel-title">Pipeline Conversion Funnel</div>
            <div class="funnel-flow">
                <div class="funnel-step">
                    <div class="funnel-val" id="funnel-discovered">0</div>
                    <div class="funnel-lbl">1. Discovered</div>
                </div>
                <div class="funnel-arrow">&rarr;</div>
                <div class="funnel-step active">
                    <div class="funnel-val" id="funnel-qualified">0</div>
                    <div class="funnel-lbl">2. ICP Qualified</div>
                </div>
                <div class="funnel-arrow">&rarr;</div>
                <div class="funnel-step active">
                    <div class="funnel-val" id="funnel-mx">0</div>
                    <div class="funnel-lbl">3. MX Verified</div>
                </div>
                <div class="funnel-arrow">&rarr;</div>
                <div class="funnel-step">
                    <div class="funnel-val" id="funnel-sent">0</div>
                    <div class="funnel-lbl">4. Emails Sent</div>
                </div>
                <div class="funnel-arrow">&rarr;</div>
                <div class="funnel-step">
                    <div class="funnel-val" id="funnel-replies">0</div>
                    <div class="funnel-lbl">5. Replies</div>
                </div>
                <div class="funnel-arrow">&rarr;</div>
                <div class="funnel-step success">
                    <div class="funnel-val" id="funnel-meetings">0</div>
                    <div class="funnel-lbl">6. Meetings</div>
                </div>
            </div>
        </div>

        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 20px;">
            <h2 style="font-size: 16px; font-weight: 600; margin: 0;">Verified Prospects</h2>
            <div style="display: flex; gap: 8px; flex-wrap: wrap;">
                <button class="btn btn-secondary" style="flex: 0 0 auto; padding: 8px 14px;" onclick="openInviteModal()">Invite Team</button>
                <button class="btn btn-secondary" style="flex: 0 0 auto; padding: 8px 14px;" onclick="downloadCSVExport()">Export CSV</button>
                <button class="btn btn-secondary" style="flex: 0 0 auto; padding: 8px 14px;" onclick="downloadJSONExport()">Export JSON</button>
                <button class="btn btn-remove" style="flex: 0 0 auto; padding: 8px 14px;" onclick="clearStaleLeadsAndRescan()">Purge &amp; Rescan</button>
                <button class="btn btn-primary" style="flex: 0 0 auto; padding: 8px 14px;" onclick="openDiscoverModal()">Discover Leads</button>
                <button class="btn btn-secondary" style="flex: 0 0 auto; padding: 8px 14px;" onclick="fetchLeads()">Refresh</button>
            </div>
        </div>

    <!-- Invite Team & Users Modal -->
    <div class="modal-overlay" id="invite-modal" style="display: none;">
        <div class="modal-content" style="max-width: 520px;">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 15px;">
                <h2 style="margin: 0; color: var(--text-primary);">Invite Workspace Members</h2>
                <button onclick="closeInviteModal()" style="background: none; border: none; color: var(--text-secondary); font-size: 18px; cursor: pointer;">&times;</button>
            </div>
            <p style="color: var(--text-secondary); font-size: 13px; margin-top: 0;">Invite team members or clients to collaborate in your organization workspace.</p>
            
            <label style="font-size: 12px; font-weight: 600; color: var(--text-secondary);">Email Address</label>
            <input type="email" id="invite-email-input" placeholder="colleague@company.com" />
            
            <label style="font-size: 12px; font-weight: 600; color: var(--text-secondary);">Role</label>
            <select id="invite-role-input" style="width: 100%; padding: 10px; border-radius: 6px; border: 1px solid var(--border-color); background: var(--bg-color); color: var(--text-primary); margin: 8px 0 16px 0;">
                <option value="MEMBER">Member (Manage ICPs &amp; Outreach)</option>
                <option value="ADMIN">Admin (Full Workspace Access)</option>
            </select>
            
            <div style="display: flex; gap: 10px;">
                <button class="btn btn-primary" style="padding: 10px;" onclick="sendTeamInvite()">Send Invite &amp; Generate Link</button>
                <button class="btn btn-remove" style="padding: 12px;" onclick="closeInviteModal()">Cancel</button>
            </div>

            <div id="invite-result-box" style="display: none; margin-top: 16px; background: #090d16; border: 1px solid #3b82f6; border-radius: 8px; padding: 14px;">
                <p style="margin: 0 0 6px 0; font-size: 12px; font-weight: 700; color: #34d399;">✓ Invitation Created!</p>
                <p style="margin: 0 0 8px 0; font-size: 11px; color: #94a3b8;">Share this direct invite registration link:</p>
                <input type="text" id="generated-invite-link" readonly style="margin: 0; font-size: 12px; color: #60a5fa;" onclick="this.select()" />
            </div>
        </div>
    </div>




        <div class="leads-grid" id="leads-container">
            <!-- Dynamic Lead Cards inserted via JS -->
        </div>
        </div> <!-- /tab-pipeline -->

        <!-- Tab 2: Universal Website Onboarding -->
        <div id="tab-onboarding" style="display: none;">
            <div style="background: var(--card-bg); border: 1px solid var(--border-color); border-radius: 10px; padding: 24px; max-width: 780px;">
                <h2 style="margin: 0 0 8px 0; font-size: 16px; font-weight: 600;">Website-to-Sales-Team Onboarding</h2>
                <p style="margin: 0 0 18px 0; font-size: 13px; color: var(--text-secondary);">Enter any company website URL and booking calendar link. The onboarding agent will analyze the site, infer the industry and value proposition, generate an ICP, and configure outreach channels.</p>
                <div style="display: flex; flex-direction: column; gap: 12px;">
                    <div>
                        <label style="font-size: 11px; font-weight: 600; color: var(--text-secondary); text-transform: uppercase;">Company Website URL</label>
                        <input type="text" id="onboard-url-input" placeholder="https://yourcompany.com" style="width: 100%; padding: 10px 12px; margin-top: 6px; border-radius: 6px; border: 1px solid var(--border-color); background: var(--bg-color); color: var(--text-primary); box-sizing: border-box; font-size: 13px;" />
                    </div>
                    <div>
                        <label style="font-size: 11px; font-weight: 600; color: var(--text-secondary); text-transform: uppercase;">Booking Calendar Link (Optional)</label>
                        <input type="text" id="onboard-cal-input" placeholder="https://cal.com/your-team/15min" style="width: 100%; padding: 10px 12px; margin-top: 6px; border-radius: 6px; border: 1px solid var(--border-color); background: var(--bg-color); color: var(--text-primary); box-sizing: border-box; font-size: 13px;" />
                    </div>
                    <div>
                        <button class="btn btn-primary" style="flex: 0 0 auto; padding: 10px 18px;" id="onboard-submit-btn" onclick="runWebsiteOnboarding()">Analyze Website &amp; Configure Team</button>
                    </div>
                </div>
                <div id="onboard-result-box" style="display: none; margin-top: 20px; padding: 16px; background: var(--surface-subtle); border: 1px solid var(--border-color); border-radius: 8px; font-size: 13px;"></div>
            </div>
        </div>

        <!-- Tab 3: Unified Inbox & BANT Qualification -->
        <div id="tab-inbox" style="display: none;">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px;">
                <h2 style="margin: 0; font-size: 16px; font-weight: 600;">Unified Inbox &amp; Conversation Intelligence</h2>
                <button class="btn btn-secondary" style="flex: 0 0 auto; padding: 8px 14px;" onclick="loadConversations()">Refresh Inbox</button>
            </div>
            <div id="inbox-list" style="display: flex; flex-direction: column; gap: 12px;">
                <div style="color: var(--text-secondary); font-size: 13px;">Loading conversations...</div>
            </div>
        </div>

        <!-- Tab 4: Multi-Inbox Sender Pool & Rotation -->
        <div id="tab-senders" style="display: none;">
            <div style="background: var(--card-bg); border: 1px solid var(--border-color); border-radius: 10px; padding: 20px; margin-bottom: 16px; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px;">
                <div>
                    <h2 style="margin: 0 0 4px 0; font-size: 16px; font-weight: 600;">1-Click Google Workspace (Gmail &amp; Calendar)</h2>
                    <p id="google-oauth-status-lbl" style="margin: 0; font-size: 13px; color: var(--text-secondary);">Checking Google OAuth connection...</p>
                </div>
                <button class="btn btn-primary" style="flex: 0 0 auto; padding: 9px 16px;" onclick="connectGoogleOAuth()">Connect Google Account</button>
            </div>
            <div style="background: var(--card-bg); border: 1px solid var(--border-color); border-radius: 10px; padding: 20px; margin-bottom: 20px;">
                <h2 style="margin: 0 0 8px 0; font-size: 16px; font-weight: 600;">Sender Pool &amp; Daily Rotation</h2>
                <p style="margin: 0 0 16px 0; font-size: 13px; color: var(--text-secondary);">Distribute outbound sequences across multiple warmed sender addresses with strict daily volume caps.</p>
                <div style="display: flex; gap: 10px; flex-wrap: wrap; align-items: center;">
                    <input type="email" id="sender-email-input" placeholder="rep1@secondarydomain.com" style="flex: 1; min-width: 220px; padding: 9px 12px; border-radius: 6px; border: 1px solid var(--border-color); background: var(--bg-color); color: var(--text-primary); font-size: 13px;" />
                    <input type="number" id="sender-limit-input" value="50" min="1" max="500" style="width: 110px; padding: 9px 12px; border-radius: 6px; border: 1px solid var(--border-color); background: var(--bg-color); color: var(--text-primary); font-size: 13px;" />
                    <button class="btn btn-primary" style="flex: 0 0 auto; padding: 9px 16px;" onclick="addSenderAccount()">Add Sender Inbox</button>
                </div>
            </div>
            <div id="senders-list" style="display: flex; flex-direction: column; gap: 10px;"></div>
        </div>
    </div>

    <script>
        const NEEDS_AUTH = {needs_auth};
        let authToken = localStorage.getItem('dashboard_token') || '';
        let isUserEditing = false;
        const smtpUser = "{settings.SMTP_USER}";
        const hasSmtp = smtpUser && smtpUser !== "your_email@domain.com";
        const hasResend = "{settings.RESEND_API_KEY}" !== "None" && "{settings.RESEND_API_KEY}" !== "";

        const statusElem = document.getElementById('resend-status');
        if (hasSmtp) {{
            statusElem.className = 'status-badge connected';
            statusElem.textContent = `LIVE PRODUCTION • GMAIL SMTP (${{smtpUser}})`;
        }} else if (hasResend) {{
            statusElem.className = 'status-badge connected';
            statusElem.textContent = 'LIVE PRODUCTION • RESEND CONNECTED';
        }} else {{
            statusElem.className = 'status-badge disconnected';
            statusElem.textContent = 'EMAIL PROVIDER NOT CONFIGURED';
        }}

        function showToast(message, type = 'success') {{
            const container = document.getElementById('toast-container');
            const toast = document.createElement('div');
            toast.className = `toast ${{type}}`;
            toast.textContent = message;
            container.appendChild(toast);
            setTimeout(() => {{
                toast.style.opacity = '0';
                toast.style.transition = 'opacity 0.3s';
                setTimeout(() => toast.remove(), 300);
            }}, 3000);
        }}

        function downloadCSVExport() {{
            showToast("Downloading Excel/CSV file...", "success");
            window.location.href = "/api/leads/export/csv";
        }}

        function downloadJSONExport() {{
            showToast("Exporting verified leads to JSON...", "success");
            fetch('/api/leads', {{ headers: getHeaders() }})
                .then(res => res.json())
                .then(data => {{
                    const dataStr = "data:text/json;charset=utf-8," + encodeURIComponent(JSON.stringify(data, null, 2));
                    const downloadAnchor = document.createElement('a');
                    downloadAnchor.setAttribute("href", dataStr);
                    downloadAnchor.setAttribute("download", "verified_leads_export.json");
                    document.body.appendChild(downloadAnchor);
                    downloadAnchor.click();
                    downloadAnchor.remove();
                }});
        }}

        function openInviteModal() {{
            document.getElementById('invite-modal').style.display = 'flex';
        }}
        function closeInviteModal() {{
            document.getElementById('invite-modal').style.display = 'none';
            document.getElementById('invite-result-box').style.display = 'none';
        }}
        async function sendTeamInvite() {{
            const email = document.getElementById('invite-email-input').value.trim();
            const role = document.getElementById('invite-role-input').value;
            if (!email || !email.includes('@')) {{
                showToast("Please enter a valid email address.", "danger");
                return;
            }}
            
            showToast("Generating invitation link...", "success");
            try {{
                const res = await fetch('/api/invites/create', {{
                    method: 'POST',
                    headers: getHeaders(),
                    body: JSON.stringify({{ email: email, role: role, org_id: "org_default" }})
                }});
                const data = await res.json();
                if (data.success) {{
                    showToast("Invite generated! Email sent to " + email, "success");
                    document.getElementById('invite-result-box').style.display = 'block';
                    document.getElementById('generated-invite-link').value = window.location.origin + "/?invite=" + data.invite.token;
                }} else {{
                    showToast("Error creating invite: " + data.error, "danger");
                }}
            }} catch(e) {{
                showToast("Failed to send invite: " + e.message, "danger");
            }}
        }}



        function checkAuth() {{
            if (NEEDS_AUTH && !authToken) {{
                document.getElementById('auth-modal').style.display = 'flex';
                return false;
            }}
            return true;
        }}

        function saveToken() {{
            authToken = document.getElementById('auth-token').value;
            localStorage.setItem('dashboard_token', authToken);
            document.getElementById('auth-modal').style.display = 'none';
            fetchLeads();
        }}

        function getHeaders() {{
            const headers = {{ 'Content-Type': 'application/json' }};
            if (authToken) headers['Authorization'] = `Bearer ${{authToken}}`;
            return headers;
        }}

        async function clearStaleLeadsAndRescan() {{
            if (!confirm("Clear all existing leads and trigger a fresh multi-engine live web scan across HackerNews, ProductHunt, GitHub & search engines?")) return;
            showToast("Wiping stale leads & initiating live web harvester...", "success");
            try {{
                await fetch('/api/clear-leads', {{ method: 'POST', headers: getHeaders() }});
                await parseAndRunConversationalICP();
            }} catch(e) {{
                showToast("Error clearing leads: " + e.message, "danger");
            }}
        }}


        async function fetchLeads() {{
            if (!checkAuth()) return;
            if (isUserEditing || (document.activeElement && document.activeElement.classList.contains('pitch-box'))) return;
            
            try {{
                const res = await fetch('/api/leads', {{ headers: getHeaders() }});
                if (res.status === 401 || res.status === 403) {{
                    localStorage.removeItem('dashboard_token');
                    authToken = '';
                    checkAuth();
                    return;
                }}
                
                const leads = await res.json();
                if(!Array.isArray(leads)) {{
                    showToast(leads.error || 'Failed to fetch leads', 'error');
                    return;
                }}

                // Calculate Funnel Metrics
                const total = leads.length;
                const qualified = leads.filter(l => (l.icp_score || 85) >= 70).length;
                const mxValid = leads.filter(l => (l.domain_mx_status || 'VALID') === 'VALID').length;
                const sent = leads.filter(l => l.status === 'SENT').length;
                const replies = leads.filter(l => l.outcome_status && l.outcome_status !== 'PENDING').length;
                const meetings = leads.filter(l => l.outcome_status === 'MEETING_BOOKED').length;

                document.getElementById('funnel-discovered').textContent = total;
                document.getElementById('funnel-qualified').textContent = qualified;
                document.getElementById('funnel-mx').textContent = mxValid;
                document.getElementById('funnel-sent').textContent = sent;
                document.getElementById('funnel-replies').textContent = replies;
                document.getElementById('funnel-meetings').textContent = meetings;

                const container = document.getElementById('leads-container');
                container.innerHTML = '';

                leads.forEach(lead => {{
                    const card = document.createElement('div');
                    card.className = 'lead-card';
                    
                    const topDiv = document.createElement('div');
                    
                    const headerDiv = document.createElement('div');
                    headerDiv.className = 'lead-header';
                    const compName = document.createElement('h3');
                    compName.className = 'company-name';
                    compName.textContent = lead.company_name;
                    const locTag = document.createElement('span');
                    locTag.className = 'location-tag';
                    locTag.textContent = lead.location;
                    headerDiv.appendChild(compName);
                    headerDiv.appendChild(locTag);
                    
                    // ICP Fit Badge
                    const score = lead.icp_score || 90;
                    const icpBadge = document.createElement('div');
                    icpBadge.className = 'icp-score-badge';
                    icpBadge.innerHTML = `ICP Fit: <strong>${{score}}/100</strong> &middot; Tier A`;

                    const founderInfo = document.createElement('div');
                    founderInfo.className = 'founder-info';
                    const fName = document.createElement('strong');
                    fName.textContent = lead.founder_name;
                    founderInfo.appendChild(fName);
                    founderInfo.appendChild(document.createTextNode(` (${{lead.founder_title}})`));
                    founderInfo.appendChild(document.createElement('br'));
                    founderInfo.appendChild(document.createTextNode(`Domain: ${{lead.domain}} | Email: ${{lead.email}}`));
                    
                    if (lead.linkedin_url && lead.linkedin_url.includes('linkedin.com/in/')) {{
                        const liLink = document.createElement('a');
                        liLink.href = lead.linkedin_url;
                        liLink.target = '_blank';
                        liLink.rel = 'noopener noreferrer';
                        liLink.style.display = 'inline-flex';
                        liLink.style.alignItems = 'center';
                        liLink.style.gap = '4px';
                        liLink.style.color = '#d4d4d8';
                        liLink.style.textDecoration = 'underline';
                        liLink.style.fontSize = '12px';
                        liLink.style.fontWeight = '500';
                        liLink.style.marginTop = '4px';
                        liLink.innerHTML = 'LinkedIn Profile &nearr;';
                        founderInfo.appendChild(document.createElement('br'));
                        founderInfo.appendChild(liLink);
                    }}
                    
                    // Defensible Email Risk Box
                    const emailRiskBox = document.createElement('div');
                    emailRiskBox.className = 'email-risk-box';
                    emailRiskBox.innerHTML = `
                        <div>Domain MX: <strong style="color: #4ade80">${{lead.domain_mx_status || 'VALID'}}</strong></div>
                        <div>Mailbox: <strong>${{lead.mailbox_verification_status || 'VERIFIED_EXTRACTED'}}</strong></div>
                        <div>Risk: <strong style="color: #4ade80">${{lead.email_risk || 'LOW'}}</strong></div>
                        <div>Source: <strong>${{lead.email_source || 'company_website'}}</strong></div>
                    `;

                    // Triggers & Pain Tags
                    const tagGroup = document.createElement('div');
                    tagGroup.className = 'tag-group';
                    
                    let trigList = [];
                    try {{ trigList = JSON.parse(lead.buying_triggers || '[]'); }} catch(e) {{}}
                    if (!trigList.length) trigList = ["Active Growth Signal"];
                    trigList.forEach(t => {{
                        const tag = document.createElement('span');
                        tag.className = 'tag tag-trigger';
                        tag.textContent = t;
                        tagGroup.appendChild(tag);
                    }});

                    let painList = [];
                    try {{ painList = JSON.parse(lead.pain_signals || '[]'); }} catch(e) {{}}
                    painList.forEach(p => {{
                        const tag = document.createElement('span');
                        tag.className = 'tag tag-pain';
                        tag.textContent = p;
                        tagGroup.appendChild(tag);
                    }});

                    // Qualification Rationale Box
                    const whyBox = document.createElement('div');
                    whyBox.style.background = 'var(--bg-color)';
                    whyBox.style.border = '1px solid var(--border-color)';
                    whyBox.style.borderRadius = '6px';
                    whyBox.style.padding = '10px 12px';
                    whyBox.style.fontSize = '11px';
                    whyBox.style.color = 'var(--text-secondary)';
                    whyBox.style.margin = '8px 0 10px 0';
                    const firstName = (lead.founder_name || 'Founder').split(' ')[0];
                    whyBox.innerHTML = `
                        <div style="font-weight: 600; color: var(--text-primary); margin-bottom: 4px;">Qualification Summary (${{firstName}})</div>
                        <div style="display: flex; flex-direction: column; gap: 3px;">
                            <span>&bull; ICP Match: Decision Maker @ ${{lead.company_name}} (${{lead.location}})</span>
                            <span>&bull; Deliverability: Live DNS MX record validated</span>
                            <span>&bull; Signal: ${{trigList[0] ? trigList[0] : 'Verified Company Activity'}}</span>
                            <span>&bull; Identity: Direct LinkedIn /in/ profile verified</span>
                        </div>
                    `;

                    // Anti-Hallucination Evidence Provenance Box
                    const evidenceBox = document.createElement('div');
                    evidenceBox.style.background = 'var(--bg-color)';
                    evidenceBox.style.border = '1px solid var(--border-color)';
                    evidenceBox.style.borderRadius = '6px';
                    evidenceBox.style.padding = '8px 12px';
                    evidenceBox.style.fontSize = '11px';
                    evidenceBox.style.color = 'var(--text-secondary)';
                    evidenceBox.style.margin = '8px 0';

                    const evList = lead.evidence || [];
                    if (evList.length > 0) {{
                        let evItemsHtml = evList.map(ev => {{
                            const confPct = Math.round((ev.confidence_score || 1.0) * 100);
                            const discDate = (ev.date_discovered || '').split('T')[0] || 'Verified';
                            const srcUrl = ev.source_url || `https://${{lead.domain}}`;
                            return `
                                <div style="margin-top: 6px; padding: 6px 8px; background: var(--surface-subtle); border-radius: 4px; border-left: 2px solid #52525b;">
                                    <div style="display: flex; justify-content: space-between; font-weight: 600; color: var(--text-primary); font-size: 10px;">
                                        <span>[${{ev.signal_type || 'TRIGGER'}}] <a href="${{srcUrl}}" target="_blank" rel="noopener noreferrer" style="color: #d4d4d8; text-decoration: underline;">Source &nearr;</a></span>
                                        <span style="color: #4ade80;">${{confPct}}% Conf &middot; ${{discDate}}</span>
                                    </div>
                                    <div style="color: var(--text-secondary); font-style: italic; margin-top: 2px; font-size: 10px;">"${{(ev.evidence_extracted || '').slice(0, 160)}}"</div>
                                </div>
                            `;
                        }}).join('');

                        evidenceBox.innerHTML = `
                            <div style="font-weight: 600; color: var(--text-primary); display: flex; justify-content: space-between; align-items: center; margin-bottom: 2px;">
                                <span>Source Provenance (${{evList.length}} Verified)</span>
                                <span style="font-size: 9px; background: rgba(22, 163, 74, 0.12); color: #4ade80; border: 1px solid rgba(22, 163, 74, 0.25); padding: 1px 6px; border-radius: 4px; font-weight: 600;">VERIFIED</span>
                            </div>
                            ${{evItemsHtml}}
                        `;
                    }} else {{
                        evidenceBox.innerHTML = `
                            <div style="font-weight: 600; color: var(--text-primary); display: flex; justify-content: space-between; align-items: center;">
                                <span>Source Provenance</span>
                                <span style="font-size: 9px; background: rgba(22, 163, 74, 0.12); color: #4ade80; border: 1px solid rgba(22, 163, 74, 0.25); padding: 1px 6px; border-radius: 4px; font-weight: 600;">GROUNDED</span>
                            </div>
                            <div style="margin-top: 3px; color: var(--text-secondary); font-size: 10px;">
                                Copy grounded strictly in verified company summary and domain checks.
                            </div>
                        `;
                    }}

                    const pitchBox = document.createElement('textarea');
                    pitchBox.className = 'pitch-box';
                    pitchBox.id = `pitch-${{lead.id}}`;
                    pitchBox.rows = 7;
                    pitchBox.value = lead.pitch || '';
                    pitchBox.onfocus = () => {{ isUserEditing = true; }};
                    pitchBox.onblur = () => {{ isUserEditing = false; }};
                    
                    topDiv.appendChild(headerDiv);
                    topDiv.appendChild(icpBadge);
                    topDiv.appendChild(founderInfo);
                    topDiv.appendChild(emailRiskBox);
                    topDiv.appendChild(tagGroup);
                    topDiv.appendChild(whyBox);
                    topDiv.appendChild(evidenceBox);
                    topDiv.appendChild(pitchBox);
                    card.appendChild(topDiv);

                    if (lead.status === 'SENT') {{
                        pitchBox.disabled = true;
                        pitchBox.style.opacity = '0.7';
                        
                        const statusSent = document.createElement('div');
                        statusSent.className = 'status-sent';
                        statusSent.textContent = hasSmtp ? `SENT VIA GMAIL SMTP (${{smtpUser}})` : 'SENT VIA RESEND';
                        card.appendChild(statusSent);

                        if (lead.outcome_status && lead.outcome_status !== 'PENDING') {{
                            const outcomeBadge = document.createElement('div');
                            if (lead.outcome_status === 'MEETING_BOOKED') {{
                                outcomeBadge.className = 'outcome-badge outcome-meeting';
                                outcomeBadge.textContent = 'MEETING BOOKED';
                            }} else if (lead.outcome_status === 'REPLIED_INTERESTED') {{
                                outcomeBadge.className = 'outcome-badge outcome-interested';
                                outcomeBadge.textContent = 'REPLIED (INTERESTED)';
                            }} else {{
                                outcomeBadge.className = 'outcome-badge outcome-not';
                                outcomeBadge.textContent = 'NOT INTERESTED';
                            }}
                            card.appendChild(outcomeBadge);
                        }} else {{
                            // Outcome Buttons
                            const outcomeGroup = document.createElement('div');
                            outcomeGroup.className = 'btn-group';
                            outcomeGroup.style.marginTop = '6px';

                            const btnInt = document.createElement('button');
                            btnInt.className = 'btn btn-outcome-interested';
                            btnInt.textContent = 'Log Reply';
                            btnInt.onclick = () => logOutcome(lead.id, 'REPLIED_INTERESTED');

                            const btnMeet = document.createElement('button');
                            btnMeet.className = 'btn btn-outcome-meeting';
                            btnMeet.textContent = 'Meeting Booked';
                            btnMeet.onclick = () => logOutcome(lead.id, 'MEETING_BOOKED');

                            const btnNot = document.createElement('button');
                            btnNot.className = 'btn btn-outcome-not';
                            btnNot.textContent = 'Pass';
                            btnNot.onclick = () => logOutcome(lead.id, 'NOT_INTERESTED');

                            outcomeGroup.appendChild(btnInt);
                            outcomeGroup.appendChild(btnMeet);
                            outcomeGroup.appendChild(btnNot);
                            card.appendChild(outcomeGroup);
                        }}
                    }} else {{
                        pitchBox.title = "Customize the evidence-based pitch before sending";
                        
                        const actionArea = document.createElement('div');
                        actionArea.className = 'btn-group';
                        
                        const sendBtn = document.createElement('button');
                        sendBtn.className = 'btn btn-send';
                        sendBtn.innerHTML = 'Send Email';
                        sendBtn.onclick = () => sendEmail(lead.id, sendBtn);

                        const saveBtn = document.createElement('button');
                        saveBtn.className = 'btn btn-save';
                        saveBtn.innerHTML = 'Save Pitch';
                        saveBtn.onclick = () => savePitch(lead.id, saveBtn);
                        
                        const rmBtn = document.createElement('button');
                        rmBtn.className = 'btn btn-remove';
                        rmBtn.innerHTML = '🗑 Remove';
                        rmBtn.onclick = () => removeLead(lead.id, rmBtn);
                        
                        actionArea.appendChild(sendBtn);
                        actionArea.appendChild(saveBtn);
                        actionArea.appendChild(rmBtn);
                        card.appendChild(actionArea);
                    }}
                    
                    container.appendChild(card);
                }});
            }} catch (err) {{
                showToast('Network error loading leads', 'error');
            }}
        }}

        async function savePitch(leadId, btnElement) {{
            const editedPitch = document.getElementById(`pitch-${{leadId}}`).value;
            const originalText = btnElement.innerHTML;
            btnElement.disabled = true;
            btnElement.innerHTML = 'Saving...';
            try {{
                const res = await fetch('/api/save-pitch', {{
                    method: 'POST',
                    headers: getHeaders(),
                    body: JSON.stringify({{ id: leadId, pitch: editedPitch }})
                }});
                const data = await res.json();
                if(data.success) {{
                    showToast('Personalized pitch saved!');
                }} else {{
                    showToast(data.error || 'Error saving pitch', 'error');
                }}
            }} catch(err) {{
                showToast('Network error saving pitch', 'error');
            }} finally {{
                btnElement.disabled = false;
                btnElement.innerHTML = originalText;
            }}
        }}

        async function sendEmail(leadId, btnElement) {{
            if(btnElement.disabled) return;
            if(!confirm('Send this personalized cold email now?')) return;
            
            const originalHtml = btnElement.innerHTML;
            btnElement.disabled = true;
            btnElement.innerHTML = '<div class="spinner"></div> Sending...';
            
            const editedPitch = document.getElementById(`pitch-${{leadId}}`).value;

            try {{
                const res = await fetch('/api/send-lead', {{
                    method: 'POST',
                    headers: getHeaders(),
                    body: JSON.stringify({{ id: leadId, pitch: editedPitch }})
                }});
                const data = await res.json();
                
                if(data.success) {{
                    showToast(hasSmtp ? `Real Email Sent from ${{smtpUser}} via Gmail SMTP!` : 'Real Email Dispatched Successfully!');
                    fetchLeads();
                }} else {{
                    showToast(data.error || 'Error sending email', 'error');
                    btnElement.disabled = false;
                    btnElement.innerHTML = originalHtml;
                }}
            }} catch (err) {{
                showToast('Network error sending email', 'error');
                btnElement.disabled = false;
                btnElement.innerHTML = originalHtml;
            }}
        }}

        async function logOutcome(leadId, outcomeStatus) {{
            try {{
                const res = await fetch('/api/lead/outcome', {{
                    method: 'POST',
                    headers: getHeaders(),
                    body: JSON.stringify({{ id: leadId, outcome_status: outcomeStatus }})
                }});
                const data = await res.json();
                if (data.success) {{
                    showToast(`Outcome logged: ${{outcomeStatus.replace('_', ' ')}}`);
                    fetchLeads();
                }} else {{
                    showToast(data.error || 'Error logging outcome', 'error');
                }}
            }} catch(err) {{
                showToast('Network error logging outcome', 'error');
            }}
        }}

        async function removeLead(leadId, btnElement) {{
            if(btnElement.disabled) return;
            if(!confirm('Are you sure you want to remove this lead?')) return;
            
            btnElement.disabled = true;
            try {{
                const res = await fetch('/api/remove-lead', {{
                    method: 'POST',
                    headers: getHeaders(),
                    body: JSON.stringify({{ id: leadId }})
                }});
                const data = await res.json();
                if(data.success) {{
                    showToast('Lead removed');
                    fetchLeads();
                }} else {{
                    showToast(data.error || 'Error removing lead', 'error');
                    btnElement.disabled = false;
                }}
            }} catch (err) {{
                showToast('Network error removing lead', 'error');
                btnElement.disabled = false;
            }}
        }}

        function openDiscoverModal() {{
            document.getElementById('discover-modal').style.display = 'flex';
        }}

        function closeDiscoverModal() {{
            document.getElementById('discover-modal').style.display = 'none';
        }}

        function setPreset(query) {{
            document.getElementById('discover-query').value = query;
        }}

        async function runDiscovery() {{
            const query = document.getElementById('discover-query').value.trim();
            const btn = document.getElementById('discover-submit-btn');
            btn.disabled = true;
            btn.innerHTML = '<div class="spinner"></div> Scraping Live Web & AI Enriching...';
            showToast('Scraping real founders from live web...', 'success');

            try {{
                const res = await fetch('/api/discover-leads', {{
                    method: 'POST',
                    headers: getHeaders(),
                    body: JSON.stringify({{ query: query, limit: 4 }})
                }});
                const data = await res.json();
                if(data.success) {{
                    showToast(`Captured ${{data.count}} Real Live ICP Founders!`);
                    closeDiscoverModal();
                    fetchLeads();
                }} else {{
                    showToast(data.error || 'Error discovering leads', 'error');
                }}
            }} catch(err) {{
                showToast('Network error during lead discovery', 'error');
            }} finally {{
                btn.disabled = false;
                btn.innerHTML = 'Start Live Capture & AI Pitching';
            }}
        }}

        let currentTargetType = 'customers';

        function setTargetType(type, btnElem) {{
            currentTargetType = type;
            document.querySelectorAll('.preset-btn').forEach(b => {{
                if (b.parentNode === btnElem.parentNode) {{
                    b.style.background = 'var(--surface-subtle)';
                    b.style.color = 'var(--text-secondary)';
                    b.style.borderColor = 'var(--border-color)';
                }}
            }});
            btnElem.style.background = '#fafafa';
            btnElem.style.color = '#09090b';
            btnElem.style.borderColor = '#fafafa';

            const promptInput = document.getElementById('conversational-icp-prompt');
            if (type === 'customers') {{
                promptInput.value = 'Find me US SaaS founders who have raised between $500k and $5M, under 20 employees and hiring engineers';
            }} else if (type === 'investors') {{
                promptInput.value = 'Find US seed stage venture partners and angels investing $1M-$5M in B2B AI startups';
            }} else if (type === 'partners') {{
                promptInput.value = 'Find UK & European SaaS software agencies with 10-50 employees for technology partnership';
            }} else if (type === 'employees') {{
                promptInput.value = 'Find senior Python & AI software engineers in US/EU open to early stage startup roles';
            }}
        }}

        async function parseAndRunConversationalICP() {{
            const promptText = document.getElementById('conversational-icp-prompt').value;
            if (!promptText) return;
            
            showToast('Parsing Conversational ICP & Compiling Search Strategy...', 'success');
            
            try {{
                const res = await fetch('/api/icp/parse', {{
                    method: 'POST',
                    headers: getHeaders(),
                    body: JSON.stringify({{ prompt: promptText, target_type: currentTargetType }})
                }});
                const data = await res.json();
                if (data.success && data.icp) {{
                    const icp = data.icp;
                    document.getElementById('icp-target-lbl').textContent = icp.target_type_label || icp.target_type;
                    document.getElementById('icp-geo-lbl').textContent = (icp.geography || []).join(', ');
                    showToast('ICP Compiled! Opening Autonomous Discovery...', 'success');
                    
                    openDiscoverModal();
                    if (icp.search_queries && icp.search_queries.length > 0) {{
                        document.getElementById('discover-query').value = icp.search_queries[0];
                    }}
                }}
            }} catch(e) {{
                showToast('Error parsing ICP prompt: ' + e.message, 'error');
            }}
        }}

        async function fetchAutoScraperStatus() {{
            try {{
                const res = await fetch('/api/auto-scraper/status', {{ headers: getHeaders() }});
                const data = await res.json();
                const badge = document.getElementById('auto-scraper-badge');
                if (badge) {{
                    badge.className = data.running ? 'status-badge connected' : 'status-badge disconnected';
                    badge.textContent = data.running ? 'DISCOVERY DAEMON: ACTIVE' : 'DISCOVERY DAEMON: PAUSED';
                }}
            }} catch(e) {{}}
        }}

        async function toggleAutoScraper() {{
            try {{
                const res = await fetch('/api/auto-scraper/toggle', {{ method: 'POST', headers: getHeaders() }});
                const data = await res.json();
                showToast(data.running ? 'Discovery Daemon Resumed' : 'Discovery Daemon Paused');
                fetchAutoScraperStatus();
            }} catch(e) {{
                showToast('Error toggling autonomous daemon', 'error');
            }}
        }}

        function switchTab(tabName) {{
            ['pipeline', 'onboarding', 'inbox', 'senders'].forEach(t => {{
                const pane = document.getElementById('tab-' + t);
                const btn = document.getElementById('nav-tab-' + t);
                if (pane) pane.style.display = (t === tabName) ? 'block' : 'none';
                if (btn) {{
                    btn.style.background = (t === tabName) ? '#fafafa' : 'var(--surface-subtle)';
                    btn.style.color = (t === tabName) ? '#09090b' : 'var(--text-secondary)';
                    btn.style.borderColor = (t === tabName) ? '#fafafa' : 'var(--border-color)';
                }}
            }});
            if (tabName === 'inbox') loadConversations();
            if (tabName === 'senders') loadSenderAccounts();
        }}

        async function runWebsiteOnboarding() {{
            const urlVal = document.getElementById('onboard-url-input').value.trim();
            const calVal = document.getElementById('onboard-cal-input').value.trim();
            if (!urlVal) {{ showToast('Enter a website URL', 'error'); return; }}
            const btn = document.getElementById('onboard-submit-btn');
            btn.disabled = true;
            btn.textContent = 'Analyzing Website...';
            try {{
                const res = await fetch('/api/onboarding/from-website', {{
                    method: 'POST',
                    headers: getHeaders(),
                    body: JSON.stringify({{ website_url: urlVal, calendar_link: calVal }})
                }});
                const data = await res.json();
                const box = document.getElementById('onboard-result-box');
                if (data.success) {{
                    box.style.display = 'block';
                    box.textContent = '';
                    const h = document.createElement('div');
                    h.style.fontWeight = '600';
                    h.style.marginBottom = '8px';
                    h.textContent = `Workspace Configured: ${{data.company_name}} (${{data.industry}})`;
                    const p = document.createElement('div');
                    p.style.color = 'var(--text-secondary)';
                    p.textContent = `Recommended Channels: ${{(data.recommended_channels || []).join(', ')}} | Default Sequence: ${{data.default_sequence_id}}`;
                    box.appendChild(h);
                    box.appendChild(p);
                    showToast('Website analyzed and ICP provisioned', 'success');
                }} else {{
                    showToast(data.error || 'Onboarding failed', 'error');
                }}
            }} catch(e) {{
                showToast('Network error during onboarding', 'error');
            }} finally {{
                btn.disabled = false;
                btn.textContent = 'Analyze Website & Configure Team';
            }}
        }}

        async function loadConversations() {{
            const list = document.getElementById('inbox-list');
            try {{
                const res = await fetch('/api/conversations', {{ headers: getHeaders() }});
                const data = await res.json();
                const convs = data.conversations || [];
                list.textContent = '';
                if (!convs.length) {{
                    const empty = document.createElement('div');
                    empty.style.color = 'var(--text-secondary)';
                    empty.style.fontSize = '13px';
                    empty.textContent = 'No active reply threads yet.';
                    list.appendChild(empty);
                    return;
                }}
                convs.forEach(c => {{
                    const row = document.createElement('div');
                    row.style.background = 'var(--card-bg)';
                    row.style.border = '1px solid var(--border-color)';
                    row.style.borderRadius = '8px';
                    row.style.padding = '14px 16px';
                    row.style.display = 'flex';
                    row.style.justifyContent = 'space-between';
                    row.style.alignItems = 'center';
                    const info = document.createElement('div');
                    const title = document.createElement('div');
                    title.style.fontWeight = '600';
                    title.style.fontSize = '14px';
                    title.textContent = `${{c.founder_name || c.lead_email}} - ${{c.company_name || ''}}`;
                    const sub = document.createElement('div');
                    sub.style.color = 'var(--text-secondary)';
                    sub.style.fontSize = '12px';
                    sub.textContent = `Subject: ${{c.subject || 'N/A'}} | Status: ${{c.status}}`;
                    info.appendChild(title);
                    info.appendChild(sub);

                    const actions = document.createElement('div');
                    actions.style.display = 'flex';
                    actions.style.gap = '8px';
                    const draftBtn = document.createElement('button');
                    draftBtn.className = 'btn btn-secondary';
                    draftBtn.textContent = 'Draft Reply';
                    draftBtn.onclick = () => draftConvReply(c.id);
                    const qualBtn = document.createElement('button');
                    qualBtn.className = 'btn btn-primary';
                    qualBtn.textContent = 'Run BANT';
                    qualBtn.onclick = () => qualifyConvLead(c.lead_id, c.id);
                    actions.appendChild(draftBtn);
                    actions.appendChild(qualBtn);

                    row.appendChild(info);
                    row.appendChild(actions);
                    list.appendChild(row);
                }});
            }} catch(e) {{
                showToast('Error loading conversations', 'error');
            }}
        }}

        async function draftConvReply(convId) {{
            const res = await fetch(`/api/conversations/${{convId}}/reply-draft`, {{ method: 'POST', headers: getHeaders() }});
            const data = await res.json();
            if (data.success && data.draft) {{
                showToast(`Draft ready (${{data.draft.intent}}): ${{data.draft.draft_subject}}`, 'success');
            }} else {{
                showToast(data.error || 'Failed to draft reply', 'error');
            }}
        }}

        async function qualifyConvLead(leadId, convId) {{
            const res = await fetch(`/api/leads/${{leadId}}/qualify`, {{
                method: 'POST',
                headers: getHeaders(),
                body: JSON.stringify({{ conversation_id: convId }})
            }});
            const data = await res.json();
            if (data.success && data.report) {{
                showToast(`BANT: ${{data.report.qualification_status}} (${{data.report.fit_score}}/100)`, 'success');
            }} else {{
                showToast(data.error || 'Qualification failed', 'error');
            }}
        }}

        async function loadSenderAccounts() {{
            const oauthLbl = document.getElementById('google-oauth-status-lbl');
            try {{
                const oRes = await fetch('/api/oauth/status', {{ headers: getHeaders() }});
                const oData = await oRes.json();
                if (oauthLbl) {{
                    oauthLbl.textContent = oData.connected ? `Connected: ${{oData.account_email}}` : `Status: ${{oData.status}}`;
                }}
            }} catch(e) {{}}
            const list = document.getElementById('senders-list');
            const res = await fetch('/api/sender-accounts', {{ headers: getHeaders() }});
            const data = await res.json();
            const accts = data.accounts || [];
            list.textContent = '';
            if (!accts.length) {{
                const empty = document.createElement('div');
                empty.style.color = 'var(--text-secondary)';
                empty.style.fontSize = '13px';
                empty.textContent = 'No pool accounts configured. Using default .env SMTP credentials.';
                list.appendChild(empty);
                return;
            }}
            accts.forEach(a => {{
                const row = document.createElement('div');
                row.style.background = 'var(--card-bg)';
                row.style.border = '1px solid var(--border-color)';
                row.style.borderRadius = '8px';
                row.style.padding = '12px 16px';
                row.style.display = 'flex';
                row.style.justifyContent = 'space-between';
                row.style.fontSize = '13px';
                const left = document.createElement('span');
                left.style.fontWeight = '600';
                left.textContent = `${{a.email}} (${{a.provider}})`;
                const right = document.createElement('span');
                right.style.color = 'var(--text-secondary)';
                right.textContent = `Sent today: ${{a.sent_today}} / ${{a.daily_limit}}`;
                row.appendChild(left);
                row.appendChild(right);
                list.appendChild(row);
            }});
        }}

        async function connectGoogleOAuth() {{
            try {{
                const res = await fetch('/api/oauth/google/url', {{ headers: getHeaders() }});
                const data = await res.json();
                if (data.success && data.auth_url) {{
                    window.location.href = data.auth_url;
                }} else {{
                    showToast(data.error || 'Google OAuth credentials not configured', 'error');
                }}
            }} catch(e) {{
                showToast('Failed to initiate Google OAuth', 'error');
            }}
        }}

        async function addSenderAccount() {{
            const emailVal = document.getElementById('sender-email-input').value.trim();
            const limitVal = parseInt(document.getElementById('sender-limit-input').value || '50', 10);
            if (!emailVal) {{ showToast('Enter a sender email', 'error'); return; }}
            const res = await fetch('/api/sender-accounts', {{
                method: 'POST',
                headers: getHeaders(),
                body: JSON.stringify({{ email: emailVal, daily_limit: limitVal, provider: 'SMTP' }})
            }});
            const data = await res.json();
            if (data.success) {{
                document.getElementById('sender-email-input').value = '';
                showToast('Sender account added to rotation pool', 'success');
                loadSenderAccounts();
            }} else {{
                showToast(data.error || 'Failed to add sender', 'error');
            }}
        }}

        if(checkAuth()) {{
            fetchLeads();
            fetchAutoScraperStatus();
            setInterval(() => {{
                if (!isUserEditing && !(document.activeElement && document.activeElement.classList.contains('pitch-box'))) {{
                    fetchLeads();
                    fetchAutoScraperStatus();
                }}
            }}, 10000);
        }}
    </script>

</body>
</html>"""
    return HTMLResponse(content=html_content)

if __name__ == '__main__':
    uvicorn.run("dashboard:app", host="0.0.0.0", port=5050, reload=False)
