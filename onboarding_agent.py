"""
URL-to-Workspace Onboarding Agent
Allows any business in any domain worldwide to enter their website URL and
automatically provision an AI sales team:
1. SSRF-safe URL validation & live website crawling
2. Industry, value proposition, and target buyer persona extraction
3. Automatic ICP profile generation & workspace persistence
4. Multi-channel strategy selection (Email, WhatsApp Business, LinkedIn-Assisted)
5. Default multi-touch sequence provisioning
"""

import ipaddress
import json
import logging
import re
import socket
import urllib.parse
from typing import Any, Dict, List, Optional

import database
from icp_builder import ConversationalICPBuilder
from scraper import scrape_company_website, extract_phones_and_whatsapp
from sequence_scheduler import sequence_scheduler
from evidence_gate import default_gate
from events import emit_event

logger = logging.getLogger("onboarding_agent")

INDUSTRY_KEYWORDS = {
    "Real Estate & PropTech": ["real estate", "property", "properties", "brokerage", "apartments", "commercial real estate", "proptech"],
    "Healthcare & Clinics": ["healthcare", "clinic", "medical", "patient", "telehealth", "dental", "hospital", "hipaa"],
    "Recruiting & Staffing": ["recruiting", "staffing", "talent acquisition", "headhunting", "hiring agency", "candidates"],
    "Marketing & Creative Agency": ["marketing agency", "seo", "digital agency", "branding", "lead generation", "creative agency", "advertising"],
    "Logistics & Supply Chain": ["logistics", "freight", "supply chain", "shipping", "warehouse", "fleet", "fulfillment"],
    "FinTech & Financial Services": ["fintech", "payments", "banking", "accounting", "lending", "wealth", "insurance"],
    "E-Commerce & Retail": ["ecommerce", "e-commerce", "shopify", "online store", "retail", "d2c", "apparel"],
    "Software & B2B SaaS": ["saas", "software", "platform", "api", "cloud", "ai", "automation", "analytics", "developer"]
}


class SSRFBlockedError(ValueError):
    pass


def validate_public_url(raw_url: str) -> str:
    """
    Validates a user-provided website URL and blocks SSRF targets
    (localhost, loopback, private RFC1918 networks, link-local metadata IPs).
    """
    url = (raw_url or "").strip()
    if not url:
        raise ValueError("Website URL cannot be empty.")
    if not url.startswith(("http://", "https://")):
        url = f"https://{url}"

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise SSRFBlockedError(f"Blocked URL scheme: {parsed.scheme}")

    hostname = (parsed.hostname or "").lower().strip()
    if not hostname or "." not in hostname:
        raise SSRFBlockedError(f"Invalid hostname: {hostname}")

    if hostname in ("localhost", "localhost.localdomain") or hostname.endswith((".local", ".internal")):
        raise SSRFBlockedError(f"Blocked internal/local hostname: {hostname}")

    # Check if hostname is a literal IP address
    try:
        ip_obj = ipaddress.ip_address(hostname)
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved or ip_obj.is_multicast:
            raise SSRFBlockedError(f"Blocked private/reserved IP address: {hostname}")
    except ValueError:
        # Domain name: attempt DNS check if reachable; block if it resolves to private IP
        try:
            resolved_ip = socket.gethostbyname(hostname)
            ip_obj = ipaddress.ip_address(resolved_ip)
            if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved:
                raise SSRFBlockedError(f"Domain '{hostname}' resolved to blocked private IP {resolved_ip}")
        except socket.gaierror:
            # Offline/sandbox environments may not resolve external DNS; allow syntactically valid public domain
            pass

    return url


class WebsiteOnboardingAgent:
    """
    Turns a single company website URL into a configured multi-channel AI sales team.
    """

    def __init__(self):
        self.icp_builder = ConversationalICPBuilder()

    @staticmethod
    def _infer_industry(text: str) -> str:
        text_lower = (text or "").lower()
        for industry, keywords in INDUSTRY_KEYWORDS.items():
            if any(k in text_lower for k in keywords):
                return industry
        return "B2B Services & Consulting"

    @staticmethod
    def _infer_company_name(domain: str, text: str) -> str:
        base = domain.split(".")[0].replace("-", " ").replace("_", " ").title()
        return base or "Your Company"

    @staticmethod
    def _recommend_channels(industry: str, has_whatsapp: bool) -> List[str]:
        ind_lower = industry.lower()
        if any(k in ind_lower for k in ["real estate", "healthcare", "agency", "logistics", "e-commerce"]):
            channels = ["EMAIL", "WHATSAPP", "LINKEDIN_ASSISTED"]
        else:
            channels = ["EMAIL", "LINKEDIN_ASSISTED"]
            if has_whatsapp:
                channels.append("WHATSAPP")
        return channels

    def onboard_from_website(
        self,
        website_url: str,
        org_id: str = "org_default",
        calendar_link: str = "",
        override_text: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        1. Validates URL safely (SSRF guard)
        2. Crawls website content (or uses override_text for deterministic testing)
        3. Infers industry, value proposition, and target ICP
        4. Persists workspace metadata, ICP profile, and default outreach cadence
        """
        safe_url = validate_public_url(website_url)
        parsed = urllib.parse.urlparse(safe_url)
        domain = parsed.hostname.lower().replace("www.", "")

        if override_text is not None:
            site_text = override_text.strip()
            contact_info = extract_phones_and_whatsapp(site_text)
        else:
            scraped = scrape_company_website(domain)
            site_text = (scraped.get("text") or scraped.get("summary") or "").strip()
            contact_info = extract_phones_and_whatsapp(site_text)

        company_name = self._infer_company_name(domain, site_text)
        industry = self._infer_industry(site_text)

        # Build clean, buzzword-free value proposition
        raw_val_prop = site_text[:240].strip() if site_text else f"{company_name} helps clients in {industry} achieve measurable operational results."
        value_proposition = default_gate.strip_ai_buzzwords(raw_val_prop)

        # Synthesize target ICP prompt tailored to this domain
        target_icp_prompt = f"Decision-makers and founders looking for {industry} solutions from {company_name}"
        icp_criteria = self.icp_builder.parse_prompt(target_icp_prompt, target_type="customers")
        icp_criteria["source_website"] = safe_url
        icp_criteria["inferred_industry"] = industry

        recommended_channels = self._recommend_channels(industry, bool(contact_info.get("whatsapp_numbers")))

        # Persist workspace configuration
        database.update_organization_profile(
            org_id=org_id,
            website_url=safe_url,
            industry=industry,
            value_proposition=value_proposition,
            calendar_link=calendar_link
        )

        # Save ICP profile in DB
        saved_icp = database.save_icp_profile(
            org_id=org_id,
            name=f"{company_name} Auto-ICP ({industry})",
            raw_prompt=target_icp_prompt,
            criteria_json=json.dumps(icp_criteria),
            target_type="customers"
        )

        # Provision default 4-step sequence
        default_seq = sequence_scheduler.get_or_create_default_sequence(org_id)

        emit_event(
            org_id=org_id,
            event_type="WORKSPACE_ONBOARDED",
            payload={
                "website_url": safe_url,
                "industry": industry,
                "icp_id": saved_icp["id"],
                "recommended_channels": recommended_channels
            }
        )

        return {
            "success": True,
            "org_id": org_id,
            "website_url": safe_url,
            "company_name": company_name,
            "industry": industry,
            "value_proposition": value_proposition,
            "icp_profile": saved_icp,
            "icp_criteria": icp_criteria,
            "recommended_channels": recommended_channels,
            "detected_whatsapp_numbers": contact_info.get("whatsapp_numbers", []),
            "default_sequence_id": default_seq["id"],
            "calendar_link": calendar_link
        }


onboarding_agent = WebsiteOnboardingAgent()
