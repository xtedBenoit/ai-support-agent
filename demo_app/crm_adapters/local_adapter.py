"""
local_adapter.py
================
Built-in Local SQLite Back-Office CRM Adapter (zero external calls).
"""

import hmac
import hashlib
import os
from typing import Any, Dict

from demo_app.crm_adapters.base import (
    CRMAdapter,
    CRMExternalRef,
    CRMTicketPayload,
    CRMWebhookEvent,
    get_header_ci,
)


class LocalSQLiteCRMAdapter(CRMAdapter):
    """Stores tickets exclusively in Support Agent's built-in Back-Office SQLite queue."""

    provider_name = "local"
    display_name = "Local Back-Office (SQLite)"
    supports_live_api = False

    def is_live_configured(self) -> bool:
        return False

    def create_ticket(self, payload: CRMTicketPayload) -> CRMExternalRef:
        return CRMExternalRef(
            provider=self.provider_name,
            mode="sandbox",
            external_ticket_id=payload.internal_ticket_id,
            external_url="#backoffice",
            status="LOCAL_ONLY",
            raw_payload={
                "internal_ticket_id": payload.internal_ticket_id,
                "priority": payload.priority,
                "category": payload.category,
            },
        )

    def update_ticket_status(
        self,
        external_ticket_id: str,
        status: str,
        note: str = "",
        actor: str = "system",
    ) -> CRMExternalRef:
        return CRMExternalRef(
            provider=self.provider_name,
            mode="sandbox",
            external_ticket_id=external_ticket_id,
            external_url="#backoffice",
            status="LOCAL_ONLY",
            raw_payload={"status": status, "note": note, "actor": actor},
        )

    def verify_webhook_signature(self, raw_body: bytes, headers: Dict[str, str]) -> bool:
        secret = os.getenv("LOCAL_CRM_WEBHOOK_SECRET", "support-agent-local-crm-secret")
        sig = get_header_ci(headers, "X-SupportAgent-Local-Signature")
        if not sig:
            return False
        expected = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, sig)

    def parse_webhook_event(self, payload: Dict[str, Any]) -> CRMWebhookEvent:
        return CRMWebhookEvent(
            provider=self.provider_name,
            event_id=str(payload.get("event_id") or payload.get("ticket_id") or "local-evt"),
            external_ticket_id=payload.get("ticket_id"),
            internal_ticket_id=payload.get("ticket_id") or payload.get("external_id"),
            approval_id=payload.get("approval_id"),
            event_type=payload.get("event_type", "ticket_resolved"),
            actor=str(payload.get("actor", "backoffice-agent")),
            note=str(payload.get("note", "Resolved via local webhook")),
        )

    def compute_test_webhook_headers(self, raw_body: bytes) -> Dict[str, str]:
        secret = os.getenv("LOCAL_CRM_WEBHOOK_SECRET", "support-agent-local-crm-secret")
        sig = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        return {"X-SupportAgent-Local-Signature": sig}
