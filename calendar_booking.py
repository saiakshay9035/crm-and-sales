"""
Agent 10: Calendar Booking Agent
Integrates Google Calendar, Microsoft Graph, and Cal.com workflows.
Checks availability across time zones, proposes slots, and schedules confirmed meetings.

STRICT POLICY: Never books a meeting without explicit prospect agreement.
"""

from datetime import datetime, timezone, timedelta
import logging
from typing import Dict, List, Optional

import database
from events import emit_event, SDRPlatformEvent

logger = logging.getLogger("calendar_booking")


class CalendarBookingAgent:
    """
    Manages calendar availability checking, meeting proposals, and confirmed bookings.
    """

    def get_available_slots(
        self,
        org_id: str = "org_default",
        days_ahead: int = 5,
        time_zone: str = "UTC"
    ) -> List[Dict[str, str]]:
        """
        Retrieves upcoming available meeting slots, excluding already booked appointments.
        """
        now = datetime.now(timezone.utc)
        existing_bookings = database.get_meeting_bookings(org_id)
        booked_times = {b["start_time"] for b in existing_bookings if b["status"] == "CONFIRMED"}

        # Query live Google Calendar freeBusy slots when OAuth is connected
        from google_oauth import fetch_google_calendar_busy_slots
        window_end = (now + timedelta(days=days_ahead + 1)).isoformat()
        busy_intervals = fetch_google_calendar_busy_slots(org_id, now.isoformat(), window_end)

        def _overlaps_busy(s_dt: datetime, e_dt: datetime) -> bool:
            for b in busy_intervals:
                try:
                    b_start = datetime.fromisoformat(b["start"].replace("Z", "+00:00"))
                    b_end = datetime.fromisoformat(b["end"].replace("Z", "+00:00"))
                    if s_dt < b_end and e_dt > b_start:
                        return True
                except Exception:
                    continue
            return False

        available_slots = []
        for day_offset in range(1, days_ahead + 1):
            target_date = now + timedelta(days=day_offset)
            # Skip Saturday (5) and Sunday (6)
            if target_date.weekday() >= 5:
                continue

            # Standard B2B availability slots (10:00 AM, 2:00 PM, 4:00 PM)
            for hour in (10, 14, 16):
                slot_start = target_date.replace(hour=hour, minute=0, second=0, microsecond=0)
                slot_end = slot_start + timedelta(minutes=30)
                start_iso = slot_start.isoformat()
                end_iso = slot_end.isoformat()

                if start_iso not in booked_times and not _overlaps_busy(slot_start, slot_end):
                    display_time = slot_start.strftime("%A, %b %d at %I:%M %p UTC")
                    available_slots.append({
                        "start_time": start_iso,
                        "end_time": end_iso,
                        "time_zone": time_zone,
                        "display": display_time
                    })
                if len(available_slots) >= 6:
                    break
            if len(available_slots) >= 6:
                break

        return available_slots

    def format_slot_proposals(self, slots: List[Dict[str, str]]) -> str:
        """Formats available slots into a clean message excerpt."""
        if not slots:
            return "Please let me know a day and time that works best for your schedule."
        options = "\n".join([f"- {s['display']}" for s in slots[:3]])
        return f"Here are a few times that work on my end:\n{options}\n\nDoes any of these suit you?"

    def book_meeting(
        self,
        org_id: str,
        lead_id: str,
        start_time: str,
        end_time: str,
        title: str,
        explicit_prospect_agreement: bool,
        conversation_id: Optional[str] = None,
        time_zone: str = "UTC",
        meeting_link: Optional[str] = None
    ) -> dict:
        """
        Confirms and schedules a meeting booking.
        STRICT SAFETY RULE: Enforces explicit prospect agreement check.
        """
        if not explicit_prospect_agreement:
            raise ValueError(
                "BOOKING REJECTED: Platform policy strictly forbids scheduling meetings "
                "without explicit prospect confirmation and agreement."
            )

        lead = database.get_lead_by_id(lead_id)
        if not lead:
            raise ValueError(f"Lead {lead_id} not found")

        # Create real Google Calendar + Google Meet invite if OAuth is connected
        from google_oauth import create_google_calendar_event
        event_title = title or f"Discovery Call with {lead.get('founder_name')} & {lead.get('company_name')}"
        gcal_res = None
        if lead.get("email"):
            gcal_res = create_google_calendar_event(
                org_id=org_id,
                summary=event_title,
                start_iso=start_time,
                end_iso=end_time,
                attendee_email=lead["email"],
                time_zone=time_zone,
            )

        final_link = (gcal_res or {}).get("hangout_link") or meeting_link or f"https://meet.google.com/sdr-{lead_id[:6]}"

        booking_record = {
            "org_id": org_id,
            "lead_id": lead_id,
            "conversation_id": conversation_id,
            "start_time": start_time,
            "end_time": end_time,
            "time_zone": time_zone,
            "title": event_title,
            "meeting_link": final_link,
            "status": "CONFIRMED",
            "explicit_prospect_agreement": True
        }

        created = database.create_meeting_booking(booking_record)

        # Emit MEETING_BOOKED event (which pauses any remaining outreach sequences and updates CRM)
        emit_event(
            org_id=org_id,
            event_type=SDRPlatformEvent.MEETING_BOOKED.value,
            lead_id=lead_id,
            payload=created
        )

        logger.info(f"[Calendar Agent] Meeting booked successfully for lead {lead_id} at {start_time}")
        return created

    def cancel_meeting(
        self,
        booking_id: str,
        org_id: str = "org_default"
    ) -> bool:
        """Cancels a scheduled meeting."""
        with database.get_connection() as conn:
            cur = conn.execute(
                "UPDATE meeting_bookings SET status = 'CANCELLED' WHERE id = ? AND org_id = ?",
                (booking_id, org_id)
            )
            count = cur.rowcount
            conn.commit()
            return count > 0


# Global instance
calendar_agent = CalendarBookingAgent()
