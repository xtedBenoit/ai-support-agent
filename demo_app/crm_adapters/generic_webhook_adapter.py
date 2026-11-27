"""
generic_webhook_adapter.py
==========================
Generic Signed CRM Webhook Adapter for Freshdesk, Jira Service Management,
HubSpot Service Hub, or custom enterprise helpdesks.
"""

import hashlib
import hmac
import json
import os
import uuid
from typing import Any, Dict

import httpx

from demo_app.crm_adapters.base import (
    CRMAdapter,
    CRMExternalRef,
    CRMTicketPayload,
    CRMWebhookEvent,
    get_header_ci,
)


class GenericWebhookCRMAdapter(CRMAdapter):
    """Standard signed webhook CRM connector (`webhook_crm`)."""

    provider_name = "webhook_crm"
    display_name = "Generic CRM Webhook (Freshdesk / Jira / Custom)"
    supports_live_api = True

    def _target_url(self) -> str:
        return os.getenv("GENERIC_CRM_WEBHOOK_URL", "").strip()

    def _secret(self) -> str:
        return os.getenv("GENERIC_CRM_WEBHOOK_SECRET", "support-agent-generic-crm-secret")

    def _sign_hex(self, raw_body: bytes) -> str:
        digest = hmac.new(self._secret().encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        return f"sha256={digest}"

    def is_live_configured(self) -> bool:
        return bool(self._target_url())

    def create_ticket(self, payload: CRMTicketPayload) -> CRMExternalRef:
        envelope = {
            "event": "ticket.created",
            "ticket": payload.model_dump(),
        }
        url = self._target_url()
        if url:
            raw = json.dumps(envelope, ensure_ascii=False).encode("utf-8")
            with httpx.Client(timeout=10.0) as client:
                resp = client.post(
                    url,
                    content=raw,
                    headers={
                        "Content-Type": "application/json",
                        "X-SupportAgent-CRM-Signature": self._sign_hex(raw),
                    },
                )
                resp.raise_for_status()
                data = resp.json() if resp.content else {}
            ext_id = str(data.get("external_ticket_id") or f"CRM-{uuid.uuid4().hex[:6].upper()}")
            return CRMExternalRef(
                provider=self.provider_name,
                mode="live",
                external_ticket_id=ext_id,
                external_url=str(data.get("external_url") or url),
                status="SYNCED",
                raw_payload=envelope,
            )

        ext_id = f"CRM-{uuid.uuid4().hex[:6].upper()}"
        return CRMExternalRef(
            provider=self.provider_name,
            mode="sandbox",
            external_ticket_id=ext_id,
            external_url=f"https://crm-webhook.support-agent.example.com/tickets/{ext_id}",
            status="SANDBOX_SYNCED",
            raw_payload=envelope,
        )

    def update_ticket_status(
        self,
        external_ticket_id: str,
        status: str,
        note: str = "",
        actor: str = "system",
    ) -> CRMExternalRef:
        envelope = {
            "event": "ticket.updated",
            "external_ticket_id": external_ticket_id,
            "status": status,
            "note": note,
            "actor": actor,
        }
        url = self._target_url()
        if url:
            raw = json.dumps(envelope, ensure_ascii=False).encode("utf-8")
            with httpx.Client(timeout=10.0) as client:
                resp = client.post(
                    url,
                    content=raw,
                    headers={
                        "Content-Type": "application/json",
                        "X-SupportAgent-CRM-Signature": self._sign_hex(raw),
                    },
                )
                resp.raise_for_status()
            return CRMExternalRef(
                provider=self.provider_name,
                mode="live",
                external_ticket_id=external_ticket_id,
                external_url=url,
                status="SYNCED",
                raw_payload=envelope,
            )

        return CRMExternalRef(
            provider=self.provider_name,
            mode="sandbox",
            external_ticket_id=external_ticket_id,
            external_url=f"https://crm-webhook.support-agent.example.com/tickets/{external_ticket_id}",
            status="SANDBOX_SYNCED",
            raw_payload=envelope,
        )

    def verify_webhook_signature(self, raw_body: bytes, headers: Dict[str, str]) -> bool:
        sig = get_header_ci(headers, "X-SupportAgent-CRM-Signature")
        if not sig:
            return False
        return hmac.compare_digest(self._sign_hex(raw_body), sig)

    def compute_test_webhook_headers(self, raw_body: bytes) -> Dict[str, str]:
        return {"X-SupportAgent-CRM-Signature": self._sign_hex(raw_body)}

    def parse_webhook_event(self, payload: Dict[str, Any]) -> CRMWebhookEvent:
        ext_id = str(payload.get("external_ticket_id") or payload.get("ticket_id") or "") or None
        internal_id = str(payload.get("internal_ticket_id") or payload.get("external_id") or "") or None
        approval_id = str(payload.get("approval_id") or "") or None
        ev_type = payload.get("event_type", "ticket_resolved")
        return CRMWebhookEvent(
            provider=self.provider_name,
            event_id=str(payload.get("event_id") or f"crm-evt-{ext_id or internal_id}-{ev_type}"),
            external_ticket_id=ext_id,
            internal_ticket_id=internal_id,
            approval_id=approval_id,
            event_type=ev_type,
            actor=str(payload.get("actor") or "crm-webhook-agent"),
            note=str(payload.get("note") or "Resolved via external CRM webhook"),
        )
