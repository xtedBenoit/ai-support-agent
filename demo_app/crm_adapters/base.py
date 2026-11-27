"""
base.py
=======
Provider-agnostic interface and canonical schemas for Support Agent CRM / Ticketing Adapters.
Allows seamless integration of Zendesk, Freshdesk, Jira Service Management, HubSpot,
or local Back-Office ticketing without modifying multi-agent orchestration logic.
"""

from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


class CRMTicketPayload(BaseModel):
    """Canonical escalation or HITL approval payload produced by Support Agent."""

    internal_ticket_id: str
    session_id: str
    trace_id: str
    customer_id: str
    customer_name: str = "Customer"
    customer_tier: str = "Standard"
    priority: str = "HIGH"  # CRITICAL | URGENT | HIGH | NORMAL
    category: str = "HUMAN_HANDOFF"  # HUMAN_HANDOFF | FRAUD_REVIEW | REFUND_HITL
    subject: str
    summary: str
    intent: str = "human_escalation"
    emotion: str = "neutral"
    confidence_score: float = 0.5
    fraud_flag: bool = False
    escalation_reason: str = ""
    transcript: List[Dict[str, Any]] = Field(default_factory=list)
    tags: List[str] = Field(default_factory=list)
    metadata: Dict[str, Any] = Field(default_factory=dict)


class CRMExternalRef(BaseModel):
    """Normalized reference returned by a CRM adapter after ticket creation or update."""

    provider: str
    mode: Literal["live", "sandbox"]
    external_ticket_id: str
    external_url: str
    status: Literal["SYNCED", "SANDBOX_SYNCED", "LOCAL_ONLY", "SYNC_FAILED_LOCAL_SAVED"]
    synced_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    raw_payload: Dict[str, Any] = Field(default_factory=dict)


class CRMWebhookEvent(BaseModel):
    """Canonical inbound event parsed from any CRM webhook payload."""

    provider: str
    event_id: str
    external_ticket_id: Optional[str] = None
    internal_ticket_id: Optional[str] = None
    approval_id: Optional[str] = None
    event_type: Literal["ticket_resolved", "refund_approved", "refund_rejected", "comment_added"]
    actor: str = "crm-agent"
    note: str = ""


def get_header_ci(headers: Dict[str, str], header_name: str) -> str:
    """Case-insensitive HTTP header lookup helper shared across adapters."""
    target = header_name.lower()
    for k, v in headers.items():
        if k.lower() == target:
            return str(v).strip()
    return ""


class CRMAdapter(ABC):
    """Abstract base contract that every CRM / Ticketing adapter must implement."""

    provider_name: str = "base"
    display_name: str = "Base CRM Adapter"
    supports_live_api: bool = False

    @abstractmethod
    def is_live_configured(self) -> bool:
        """Return True if live external API credentials/endpoints are configured."""

    @abstractmethod
    def create_ticket(self, payload: CRMTicketPayload) -> CRMExternalRef:
        """Create or mirror an escalation / HITL ticket in the target CRM."""

    @abstractmethod
    def update_ticket_status(
        self,
        external_ticket_id: str,
        status: str,
        note: str = "",
        actor: str = "system",
    ) -> CRMExternalRef:
        """Propagate an internal Back-Office resolution or status update to the CRM."""

    @abstractmethod
    def verify_webhook_signature(self, raw_body: bytes, headers: Dict[str, str]) -> bool:
        """Verify authenticity of inbound CRM webhook requests."""

    @abstractmethod
    def parse_webhook_event(self, payload: Dict[str, Any]) -> CRMWebhookEvent:
        """Translate provider-specific webhook JSON into a canonical CRMWebhookEvent."""

    def compute_test_webhook_headers(self, raw_body: bytes) -> Dict[str, str]:
        """Generate authentic signature headers for the built-in Back-Office simulator."""
        return {}

    def health_info(self) -> Dict[str, Any]:
        """Return public adapter metadata (no secrets)."""
        return {
            "provider": self.provider_name,
            "display_name": self.display_name,
            "supports_live_api": self.supports_live_api,
            "live_configured": self.is_live_configured(),
            "mode": "live" if self.is_live_configured() else "sandbox",
        }
