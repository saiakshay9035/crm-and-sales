"""
Multi-Channel Outreach Router
Selects the highest-converting outreach channel (Email, WhatsApp Business, LinkedIn-Assisted)
based on industry, geography, and verified contact channels.
"""

from typing import Dict, List, Optional
from evidence_gate import default_gate

WHATSAPP_FIRST_REGIONS = {
    "india", "uae", "dubai", "saudi", "brazil", "mexico", "latam",
    "indonesia", "singapore", "malaysia", "nigeria", "kenya", "south africa"
}

WHATSAPP_FIRST_INDUSTRIES = {
    "real estate", "healthcare", "clinic", "hospitality", "restaurant",
    "retail", "construction", "logistics", "local", "salon", "agency"
}


class ChannelRouter:
    """
    Determines the best outreach channel and generates channel-native messages.
    """

    @staticmethod
    def select_best_channel(lead: dict, org_industry: str = "") -> str:
        """
        Routes prospect to EMAIL, WHATSAPP, or LINKEDIN_ASSISTED based on
        verified contact availability and regional/industry response rates.
        """
        has_email = bool((lead.get("email") or "").strip())
        has_whatsapp = bool((lead.get("whatsapp_number") or lead.get("phone") or "").strip())
        has_linkedin = bool((lead.get("linkedin_url") or "").strip() and "linkedin.com/in/" in (lead.get("linkedin_url") or ""))

        loc_lower = (lead.get("location") or "").lower()
        ind_lower = f"{org_industry} {lead.get('tech_summary') or ''}".lower()

        is_wa_region = any(r in loc_lower for r in WHATSAPP_FIRST_REGIONS)
        is_wa_industry = any(i in ind_lower for i in WHATSAPP_FIRST_INDUSTRIES)

        if has_whatsapp and (is_wa_region or is_wa_industry or not has_email):
            return "WHATSAPP"
        if has_email:
            return "EMAIL"
        if has_linkedin:
            return "LINKEDIN_ASSISTED"
        return "EMAIL"

    @staticmethod
    def generate_linkedin_connection_note(
        founder_name: str,
        company_name: str,
        summary: str = "",
        calendar_link: str = ""
    ) -> str:
        """
        Generates a compliant LinkedIn-assisted connection note (<300 chars),
        stripped of AI buzzwords and unverified pain points.
        """
        first_name = (founder_name or "there").split()[0]
        clean_summary = (summary or "").strip().rstrip(".")
        if len(clean_summary) > 70:
            clean_summary = clean_summary[:67] + "..."

        if clean_summary:
            note = f"Hi {first_name}, saw what you're building at {company_name} ({clean_summary}). Would love to connect!"
        else:
            note = f"Hi {first_name}, following your work at {company_name}. Would love to connect here!"

        note = default_gate.strip_ai_buzzwords(note)
        return note[:295]

    @staticmethod
    def generate_whatsapp_opener(
        founder_name: str,
        company_name: str,
        value_proposition: str = "",
        calendar_link: str = ""
    ) -> str:
        """Generates a crisp, conversational WhatsApp Business opener."""
        first_name = (founder_name or "there").split()[0]
        val = (value_proposition or "We help teams automate outbound sales and book qualified meetings.").strip()
        cal_line = f"\n\nHappy to share a quick 10-min overview — feel free to pick a time here: {calendar_link}" if calendar_link else "\n\nOpen to a quick 10-min chat this week?"
        msg = f"Hi {first_name}, noticed {company_name} and wanted to reach out directly.\n\n{val}{cal_line}"
        return default_gate.strip_ai_buzzwords(msg)


channel_router = ChannelRouter()
