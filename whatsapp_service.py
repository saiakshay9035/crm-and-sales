"""
WhatsApp Business Cloud API Adapter (Official Meta Graph API).
Enables compliant multi-channel outreach for global SMB, Real Estate, Healthcare,
and emerging-market B2B workflows. Never uses unofficial browser automation.
"""

import logging
import re
from typing import Any, Dict, Optional
import requests

from config import settings
import database
from evidence_gate import default_gate
from events import emit_event, SDRPlatformEvent

logger = logging.getLogger("whatsapp_service")


class WhatsAppServiceError(Exception):
    pass


class WhatsAppService:
    """
    Official Meta WhatsApp Business Cloud API v19.0 client.
    """

    BASE_URL = "https://graph.facebook.com/v19.0"

    def __init__(
        self,
        access_token: Optional[str] = None,
        phone_number_id: Optional[str] = None
    ):
        self.access_token = access_token or getattr(settings, "WHATSAPP_ACCESS_TOKEN", "")
        self.phone_number_id = phone_number_id or getattr(settings, "WHATSAPP_PHONE_NUMBER_ID", "")

    def is_configured(self) -> bool:
        return bool(self.access_token and self.phone_number_id)

    def get_status(self) -> dict:
        return {
            "provider": "META_WHATSAPP_CLOUD_API",
            "configured": self.is_configured(),
            "status": "CONNECTED" if self.is_configured() else "CREDENTIALS_REQUIRED",
            "phone_number_id": self.phone_number_id[:6] + "..." if self.phone_number_id else ""
        }

    @staticmethod
    def normalize_phone(phone: str) -> str:
        digits = re.sub(r"\D", "", phone or "")
        if not (10 <= len(digits) <= 15):
            raise WhatsAppServiceError(f"Invalid E.164 WhatsApp number: '{phone}'")
        return digits

    def send_message(
        self,
        to_phone: str,
        message_text: str,
        lead_id: Optional[str] = None,
        org_id: str = "org_default",
        template_name: Optional[str] = None,
        language_code: str = "en_US"
    ) -> Dict[str, Any]:
        """
        Sends a compliant WhatsApp message via Meta Cloud API.
        Checks suppression status and sanitizes AI buzzwords before dispatch.
        """
        # 1. Suppression / Unsubscribe Guard
        if lead_id:
            lead = database.get_lead_by_id(lead_id)
            if lead and lead.get("outcome_status") == "UNSUBSCRIBED":
                raise WhatsAppServiceError(f"BLOCKED: Lead {lead_id} is on the UNSUBSCRIBED suppression list.")

        clean_digits = self.normalize_phone(to_phone)
        clean_body = default_gate.strip_ai_buzzwords(message_text)

        if not self.is_configured():
            raise WhatsAppServiceError(
                "WhatsApp Business Cloud API credentials not configured "
                "(set WHATSAPP_ACCESS_TOKEN and WHATSAPP_PHONE_NUMBER_ID in .env)."
            )

        url = f"{self.BASE_URL}/{self.phone_number_id}/messages"
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json"
        }

        if template_name:
            payload = {
                "messaging_product": "whatsapp",
                "to": clean_digits,
                "type": "template",
                "template": {
                    "name": template_name,
                    "language": {"code": language_code}
                }
            }
        else:
            payload = {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": clean_digits,
                "type": "text",
                "text": {"preview_url": True, "body": clean_body}
            }

        res = requests.post(url, headers=headers, json=payload, timeout=10)
        if res.status_code >= 400:
            raise WhatsAppServiceError(f"WhatsApp API error ({res.status_code}): {res.text}")

        data = res.json()
        msg_id = (data.get("messages") or [{}])[0].get("id", "wa_sent")

        if lead_id:
            emit_event(
                org_id=org_id,
                event_type=SDRPlatformEvent.EMAIL_SENT.value,
                lead_id=lead_id,
                payload={"channel": "WHATSAPP", "to_phone": f"+{clean_digits}", "message_id": msg_id}
            )

        return {"success": True, "channel": "WHATSAPP", "message_id": msg_id, "to": f"+{clean_digits}"}


whatsapp_service = WhatsAppService()
