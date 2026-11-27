"""
zendesk_adapter.py
==================
Zendesk Support API v2 Adapter (Flagship Enterprise CRM Connector).

Features:
  - Builds authentic Zendesk `/api/v2/tickets.json` payloads with SLA priority
    mapping, tags (`support_agent`, intent, emotion, `fraud` if flagged), internal
    PII-masked agent notes (`public: False`), and `external_id`.
  - Live Mode: When `ZENDESK_SUBDOMAIN`, `ZENDESK_EMAIL`, and `ZENDESK_API_TOKEN`
    are configured, executes real REST API v2 calls via `httpx.Client`.
  - Sandbox Mode: Generates realistic `ZD-XXXXXX` external ticket references and
    captures the exact API v2 payload for Back-Office inspection at $0/month.
  - Bidirectional Webhooks: Verifies official Zendesk HMAC-SHA256 webhook headers
    (`X-Zendesk-Webhook-Signature` & `X-Zendesk-Webhook-Signature-Timestamp`).
"""

import base64
import hashlib
import hmac
import os
import time
import uuid
from typing import Any, Dict, Tuple

import httpx

from demo_app.crm_adapters.base import (
    CRMAdapter,
    CRMExternalRef,
    CRMTicketPayload,
    CRMWebhookEvent,
    get_header_ci,
)

_PRIORITY_MAP = {
    "CRITICAL": "urgent",
    "URGENT": "urgent",
    "HIGH": "high",
    "NORMAL": "normal",
    "LOW": "low",
}


class ZendeskCRMAdapter(CRMAdapter):
    """Zendesk Support API v2 connector with live HTTP and sandbox simulation modes."""

    provider_name = "zendesk"
    display_name = "Zendesk Support API v2"
    supports_live_api = True

    def _creds(self) -> Tuple[str, str, str]:
        return (
            os.getenv("ZENDESK_SUBDOMAIN", "").strip(),
            os.getenv("ZENDESK_EMAIL", "").strip(),
            os.getenv("ZENDESK_API_TOKEN", "").strip(),
        )

    def _webhook_secret(self) -> str:
        return os.getenv("ZENDESK_WEBHOOK_SECRET", "support-agent-zendesk-webhook-secret")

    def is_live_configured(self) -> bool:
        sub, email, token = self._creds()
        return bool(sub and email and token)

    def build_zendesk_payload(self, payload: CRMTicketPayload) -> Dict[str, Any]:
        """Construct an official Zendesk Support API v2 ticket creation body."""
        zd_priority = _PRIORITY_MAP.get(payload.priority.upper(), "normal")
        tags = sorted(
            {
                "support_agent",
                f"tier_{payload.customer_tier.lower()}",
                f"emotion_{payload.emotion.lower()}",
                f"intent_{payload.intent.lower()}",
                *payload.tags,
                *(["fraud_alert"] if payload.fraud_flag else []),
            }
        )

        transcript_lines = [
            f"- [{m.get('role', 'user').upper()}]: {m.get('content', '')}"
            for m in payload.transcript[-8:]
        ]
        internal_note = (
            f"[Support Agent AI Escalation Handoff]\n"
            f"Internal Ref: {payload.internal_ticket_id} | Trace: {payload.trace_id}\n"
            f"Customer: {payload.customer_id} ({payload.customer_tier} Tier)\n"
            f"Category: {payload.category} | Intent: {payload.intent}\n"
            f"Detected Emotion: {payload.emotion} | Confidence Score: {payload.confidence_score:.2f}\n"
            f"Fraud Flag: {'YES' if payload.fraud_flag else 'No'}\n"
            f"Escalation Reason: {payload.escalation_reason}\n\n"
            f"Summary (PII-Masked):\n{payload.summary}\n\n"
            f"Recent Transcript (PII-Masked):\n"
            + ("\n".join(transcript_lines) if transcript_lines else "(no prior messages)")
        )

        return {
            "ticket": {
                "subject": payload.subject[:180],
                "priority": zd_priority,
                "type": "incident" if payload.fraud_flag or payload.priority == "CRITICAL" else "question",
                "external_id": payload.internal_ticket_id,
                "tags": tags,
                "comment": {
                    "body": internal_note,
                    "public": False,
                },
                "custom_fields": [
                    {"id": "support_agent_customer_id", "value": payload.customer_id},
                    {"id": "support_agent_confidence", "value": payload.confidence_score},
                    {"id": "support_agent_emotion", "value": payload.emotion},
                    {"id": "support_agent_fraud_flag", "value": payload.fraud_flag},
                    {"id": "support_agent_trace_id", "value": payload.trace_id},
                ],
            }
        }

    def create_ticket(self, payload: CRMTicketPayload) -> CRMExternalRef:
        zd_body = self.build_zendesk_payload(payload)
        sub, email, token = self._creds()

        if sub and email and token:
            url = f"https://{sub}.zendesk.com/api/v2/tickets.json"
            with httpx.Client(timeout=10.0) as client:
                resp = client.post(
                    url,
                    auth=(f"{email}/token", token),
                    json=zd_body,
                    headers={"Content-Type": "application/json"},
                )
                resp.raise_for_status()
                data = resp.json()
            zd_ticket = data.get("ticket", {})
            zd_id = str(zd_ticket.get("id") or f"ZD-{uuid.uuid4().hex[:6].upper()}")
            return CRMExternalRef(
                provider=self.provider_name,
                mode="live",
                external_ticket_id=zd_id,
                external_url=f"https://{sub}.zendesk.com/agent/tickets/{zd_id}",
                status="SYNCED",
                raw_payload=zd_body,
            )

        zd_id = f"ZD-{uuid.uuid4().hex[:6].upper()}"
        demo_sub = sub or "support-agent-demo"
        return CRMExternalRef(
            provider=self.provider_name,
            mode="sandbox",
            external_ticket_id=zd_id,
            external_url=f"https://{demo_sub}.zendesk.com/agent/tickets/{zd_id}",
            status="SANDBOX_SYNCED",
            raw_payload=zd_body,
        )

    def update_ticket_status(
        self,
        external_ticket_id: str,
        status: str,
        note: str = "",
        actor: str = "system",
    ) -> CRMExternalRef:
        sub, email, token = self._creds()
        zd_status = "solved" if status.upper() in ("RESOLVED", "SOLVED", "CLOSED") else "open"
        update_body = {
            "ticket": {
                "status": zd_status,
                "comment": {
                    "body": f"[Support Agent Sync by {actor}] {note or f'Status updated to {zd_status}'}",
                    "public": False,
                },
            }
        }

        if sub and email and token and external_ticket_id.isdigit():
            url = f"https://{sub}.zendesk.com/api/v2/tickets/{external_ticket_id}.json"
            with httpx.Client(timeout=10.0) as client:
                resp = client.put(
                    url,
                    auth=(f"{email}/token", token),
                    json=update_body,
                    headers={"Content-Type": "application/json"},
                )
                resp.raise_for_status()
            return CRMExternalRef(
                provider=self.provider_name,
                mode="live",
                external_ticket_id=external_ticket_id,
                external_url=f"https://{sub}.zendesk.com/agent/tickets/{external_ticket_id}",
                status="SYNCED",
                raw_payload=update_body,
            )

        demo_sub = sub or "support-agent-demo"
        return CRMExternalRef(
            provider=self.provider_name,
            mode="sandbox",
            external_ticket_id=external_ticket_id,
            external_url=f"https://{demo_sub}.zendesk.com/agent/tickets/{external_ticket_id}",
            status="SANDBOX_SYNCED",
            raw_payload=update_body,
        )

    def _sign_body(self, timestamp: str, raw_body: bytes) -> str:
        signed_payload = timestamp.encode("utf-8") + raw_body
        digest = hmac.new(
            self._webhook_secret().encode("utf-8"),
            signed_payload,
            hashlib.sha256,
        ).digest()
        return base64.b64encode(digest).decode("ascii")

    def verify_webhook_signature(self, raw_body: bytes, headers: Dict[str, str]) -> bool:
        """Verify official Zendesk `X-Zendesk-Webhook-Signature` + timestamp HMAC-SHA256."""
        sig = get_header_ci(headers, "X-Zendesk-Webhook-Signature")
        ts = get_header_ci(headers, "X-Zendesk-Webhook-Signature-Timestamp")
        if not sig or not ts:
            return False
        expected = self._sign_body(ts, raw_body)
        return hmac.compare_digest(expected, sig)

    def compute_test_webhook_headers(self, raw_body: bytes) -> Dict[str, str]:
        ts = str(int(time.time()))
        return {
            "X-Zendesk-Webhook-Signature-Timestamp": ts,
            "X-Zendesk-Webhook-Signature": self._sign_body(ts, raw_body),
        }

    def parse_webhook_event(self, payload: Dict[str, Any]) -> CRMWebhookEvent:
        ticket_obj = payload.get("ticket") if isinstance(payload.get("ticket"), dict) else {}
        ext_id = str(ticket_obj.get("id") or payload.get("ticket_id") or "") or None
        internal_id = str(ticket_obj.get("external_id") or payload.get("external_id") or "") or None
        approval_id = str(payload.get("approval_id") or "") or None

        refund_decision = str(payload.get("refund_decision") or "").upper()
        zd_status = str(ticket_obj.get("status") or payload.get("status") or "solved").lower()

        if refund_decision == "APPROVED":
            ev_type = "refund_approved"
        elif refund_decision == "REJECTED":
            ev_type = "refund_rejected"
        elif zd_status in ("solved", "closed", "resolved"):
            ev_type = "ticket_resolved"
        else:
            ev_type = "comment_added"

        event_id = str(
            payload.get("event_id")
            or payload.get("id")
            or f"zd-evt-{ext_id or internal_id}-{ev_type}"
        )
        return CRMWebhookEvent(
            provider=self.provider_name,
            event_id=event_id,
            external_ticket_id=ext_id,
            internal_ticket_id=internal_id,
            approval_id=approval_id,
            event_type=ev_type,
            actor=str(payload.get("actor") or payload.get("agent_email") or "zendesk-supervisor"),
            note=str(payload.get("note") or ticket_obj.get("resolution_note") or f"Updated from Zendesk ({zd_status})"),
        )
