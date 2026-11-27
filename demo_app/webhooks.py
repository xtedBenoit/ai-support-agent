"""
webhooks.py
===========
Verified Webhook Channel Adapters for WhatsApp Cloud API & Telegram Bot API.

Security & Reliability:
  - WhatsApp Cloud API: `GET` verification challenge + `POST` HMAC-SHA256
    (`X-Hub-Signature-256`) constant-time signature validation (`403` on failure).
  - Telegram Bot API: `X-Telegram-Bot-Api-Secret-Token` constant-time validation (`403` on failure).
  - Strict Idempotency: Duplicate `message_id` / `update_id` deliveries are safely
    deduplicated against `webhook_idempotency` without re-triggering side effects or refunds.
  - Built-in signed webhook simulator endpoint (RBAC `supervisor`/`admin`) for live demos.
"""

import hashlib
import hmac
import json
import os
import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from demo_app import audit, auth, database, gemini_orchestrator
from demo_app.crm_adapters import CRMAdapter, crm_registry

WHATSAPP_VERIFY_TOKEN = os.getenv("WHATSAPP_VERIFY_TOKEN", "support-agent-verify-token")
WHATSAPP_APP_SECRET = os.getenv("WHATSAPP_APP_SECRET", "support-agent-whatsapp-demo-secret")
TELEGRAM_WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "support-agent-telegram-demo-secret")

SYNTHETIC_WHATSAPP_MAP = {
    "22890000001": "CUST-001",
    "22890000002": "CUST-002",
    "22890000003": "CUST-003",
    "22890000004": "CUST-004",
}

SYNTHETIC_TELEGRAM_MAP = {
    "1001": "CUST-001",
    "1002": "CUST-002",
    "1003": "CUST-003",
    "1004": "CUST-004",
}

router = APIRouter(prefix="/api/webhooks", tags=["webhooks"])


class SimulateWebhookRequest(BaseModel):
    sender: str = Field(default="22890000001", min_length=3, max_length=32)
    message: str = Field(..., min_length=1, max_length=1200)
    message_id: Optional[str] = Field(default=None, max_length=128)


def compute_whatsapp_signature(raw_body: bytes, secret: Optional[str] = None) -> str:
    """Compute Meta-compatible `sha256=<hex>` HMAC signature for raw request bytes."""
    app_secret = secret or os.getenv("WHATSAPP_APP_SECRET", WHATSAPP_APP_SECRET)
    digest = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_whatsapp_signature(raw_body: bytes, signature_header: Optional[str]) -> bool:
    """Validate `X-Hub-Signature-256` using constant-time comparison."""
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = compute_whatsapp_signature(raw_body)
    return hmac.compare_digest(expected, signature_header.strip())


def _process_webhook_message(
    channel: str,
    message_id: str,
    sender_id: str,
    customer_id: str,
    text: str,
) -> Dict[str, Any]:
    """Shared idempotent processor for verified incoming webhook messages."""
    existing = database.get_webhook_idempotency(channel, message_id)
    if existing:
        audit.record_audit(
            trace_id="webhook-dedup",
            session_id=f"{channel}-{sender_id}",
            actor_id=customer_id,
            actor_role=f"webhook_{channel}",
            action="WEBHOOK_DUPLICATE_IGNORED",
            tool_name=f"{channel.capitalize()}Webhook",
            input_data={"channel": channel, "message_id": message_id},
            output_data={"idempotent": True},
            decision="DUPLICATE_IGNORED",
        )
        return {
            "status": "duplicate_ignored",
            "channel": channel,
            "message_id": message_id,
            "customer_id": customer_id,
            "cached_response": existing["response"],
        }

    session_id = f"{channel[:2]}-{customer_id}-{sender_id}"[:60]
    result = gemini_orchestrator.run_multi_agent_pipeline(
        query=text,
        customer_id=customer_id,
        session_id=session_id,
        actor_role=f"webhook_{channel}",
        channel=channel,
    )
    stored_payload = {
        "reply": result["response"],
        "trace_id": result["trace"]["trace_id"],
        "intent": result.get("intent"),
        "confidence": result.get("confidence"),
        "escalation_ticket": result.get("escalation_ticket"),
        "refund_approval": result.get("refund_approval"),
    }
    database.save_webhook_idempotency(channel, message_id, customer_id, stored_payload)

    audit.record_audit(
        trace_id=result["trace"]["trace_id"],
        session_id=session_id,
        actor_id=customer_id,
        actor_role=f"webhook_{channel}",
        action="WEBHOOK_PROCESSED",
        tool_name=f"{channel.capitalize()}Webhook",
        input_data={"channel": channel, "message_id": message_id, "sender": sender_id},
        output_data={"intent": result.get("intent"), "escalated": bool(result.get("escalation_ticket"))},
        decision="PROCESSED",
    )
    return {
        "status": "processed",
        "channel": channel,
        "message_id": message_id,
        "customer_id": customer_id,
        **stored_payload,
    }


@router.get("/whatsapp")
def whatsapp_verify(
    hub_mode: Optional[str] = Query(default=None, alias="hub.mode"),
    hub_verify_token: Optional[str] = Query(default=None, alias="hub.verify_token"),
    hub_challenge: Optional[str] = Query(default=None, alias="hub.challenge"),
) -> PlainTextResponse:
    """Meta WhatsApp Cloud API webhook verification handshake."""
    expected_token = os.getenv("WHATSAPP_VERIFY_TOKEN", WHATSAPP_VERIFY_TOKEN)
    if hub_mode == "subscribe" and hmac.compare_digest(hub_verify_token or "", expected_token):
        return PlainTextResponse(content=hub_challenge or "")
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="WhatsApp webhook verification failed.",
    )


def _extract_whatsapp_fields(payload: Dict[str, Any]) -> tuple[str, str, str]:
    """Extract (sender, message_id, text) from Meta Cloud API or simplified test payload."""
    try:
        msg = payload["entry"][0]["changes"][0]["value"]["messages"][0]
        sender = str(msg["from"])
        message_id = str(msg["id"])
        text = str(msg.get("text", {}).get("body", "")).strip()
        return sender, message_id, text
    except (KeyError, IndexError, TypeError):
        sender = str(payload.get("from", "22890000001"))
        message_id = str(payload.get("message_id") or payload.get("id") or "")
        text = str(payload.get("text", "")).strip()
        return sender, message_id, text


@router.post("/whatsapp")
async def whatsapp_incoming(
    request: Request,
    x_hub_signature_256: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """Receive and authenticate incoming WhatsApp Cloud API messages via HMAC-SHA256."""
    raw_body = await request.body()
    if not verify_whatsapp_signature(raw_body, x_hub_signature_256):
        audit.record_audit(
            trace_id="webhook-sec",
            session_id="whatsapp",
            actor_id="untrusted_webhook",
            actor_role="webhook_whatsapp",
            action="WEBHOOK_SIGNATURE_INVALID",
            tool_name="WhatsAppWebhook",
            input_data={"has_signature": bool(x_hub_signature_256)},
            output_data={"rejected": True},
            decision="FORBIDDEN_403",
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid X-Hub-Signature-256 signature.",
        )

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Malformed JSON payload.") from exc

    sender, message_id, text = _extract_whatsapp_fields(payload)
    if not message_id or not text:
        return {"status": "ignored", "reason": "No text message payload"}

    customer_id = SYNTHETIC_WHATSAPP_MAP.get(sender, "CUST-001")
    return _process_webhook_message("whatsapp", message_id, sender, customer_id, text)


@router.post("/telegram")
async def telegram_incoming(
    request: Request,
    x_telegram_bot_api_secret_token: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """Receive and authenticate incoming Telegram Bot API webhook updates."""
    expected = os.getenv("TELEGRAM_WEBHOOK_SECRET", TELEGRAM_WEBHOOK_SECRET)
    if not x_telegram_bot_api_secret_token or not hmac.compare_digest(
        x_telegram_bot_api_secret_token.strip(), expected
    ):
        audit.record_audit(
            trace_id="webhook-sec",
            session_id="telegram",
            actor_id="untrusted_webhook",
            actor_role="webhook_telegram",
            action="WEBHOOK_SIGNATURE_INVALID",
            tool_name="TelegramWebhook",
            input_data={"has_secret": bool(x_telegram_bot_api_secret_token)},
            output_data={"rejected": True},
            decision="FORBIDDEN_403",
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid Telegram secret token.",
        )

    payload = await request.json()
    update_id = str(payload.get("update_id") or "")
    msg = payload.get("message") or {}
    sender = str((msg.get("from") or {}).get("id", "1001"))
    text = str(msg.get("text") or "").strip()
    if not update_id or not text:
        return {"status": "ignored", "reason": "No text update"}

    customer_id = SYNTHETIC_TELEGRAM_MAP.get(sender, "CUST-001")
    return _process_webhook_message("telegram", update_id, sender, customer_id, text)


@router.post("/simulate")
def simulate_signed_whatsapp_webhook(
    req: SimulateWebhookRequest,
    user: Dict[str, Any] = Depends(auth.require_roles("supervisor", "admin")),
) -> Dict[str, Any]:
    """Back-Office tool: generate a genuinely signed WhatsApp Cloud payload and run it."""
    msg_id = (req.message_id or "").strip() or f"wamid.demo.{uuid.uuid4().hex[:10]}"
    wa_payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "SUPPORT-AGENT-WA-DEMO",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "messages": [
                                {
                                    "from": req.sender,
                                    "id": msg_id,
                                    "type": "text",
                                    "text": {"body": req.message},
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }
    raw_bytes = json.dumps(wa_payload).encode("utf-8")
    sig_header = compute_whatsapp_signature(raw_bytes)
    verified = verify_whatsapp_signature(raw_bytes, sig_header)
    customer_id = SYNTHETIC_WHATSAPP_MAP.get(req.sender, "CUST-001")
    result = _process_webhook_message("whatsapp", msg_id, req.sender, customer_id, req.message)
    return {
        "simulated_by": user["sub"],
        "signature_header": sig_header,
        "signature_verified": verified,
        "message_id": msg_id,
        "payload": wa_payload,
        "result": result,
    }


# ── Bidirectional Plug-and-Play CRM Webhooks (Zendesk, Freshdesk, Jira, etc.) ─

class SimulateCRMWebhookRequest(BaseModel):
    ticket_id: Optional[str] = Field(default=None, max_length=64)
    approval_id: Optional[str] = Field(default=None, max_length=64)
    refund_decision: Optional[str] = Field(default=None, max_length=16)  # APPROVED | REJECTED
    event_id: Optional[str] = Field(default=None, max_length=128)
    note: str = Field(default="Resolved by supervisor inside CRM", max_length=400)


def _process_crm_webhook_event(
    adapter: CRMAdapter,
    raw_body: bytes,
    headers: Dict[str, str],
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Verify signature, deduplicate, and synchronize inbound CRM event into Support Agent."""
    provider = adapter.provider_name
    if not adapter.verify_webhook_signature(raw_body, headers):
        audit.record_audit(
            trace_id="crm-webhook-sec",
            session_id=f"crm:{provider}",
            actor_id="untrusted_crm_webhook",
            actor_role=f"crm_webhook_{provider}",
            action="CRM_WEBHOOK_SIGNATURE_INVALID",
            tool_name=f"CRMAdapter:{provider}",
            input_data={"provider": provider},
            output_data={"rejected": True},
            decision="FORBIDDEN_403",
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Invalid webhook signature for CRM provider '{provider}'.",
        )

    event = adapter.parse_webhook_event(payload)
    idem_channel = f"crm:{provider}"
    existing = database.get_webhook_idempotency(idem_channel, event.event_id)
    if existing:
        audit.record_audit(
            trace_id="crm-webhook-dedup",
            session_id=idem_channel,
            actor_id=event.actor,
            actor_role=f"crm_webhook_{provider}",
            action="CRM_WEBHOOK_DUPLICATE_IGNORED",
            tool_name=f"CRMAdapter:{provider}",
            input_data={"event_id": event.event_id},
            output_data={"idempotent": True},
            decision="DUPLICATE_IGNORED",
        )
        return {
            "status": "duplicate_ignored",
            "provider": provider,
            "event_id": event.event_id,
            "cached_response": existing["response"],
        }

    outcome: Dict[str, Any] = {
        "status": "processed",
        "provider": provider,
        "event_id": event.event_id,
        "event_type": event.event_type,
        "actor": event.actor,
    }

    if event.event_type == "ticket_resolved":
        target_ticket = None
        if event.internal_ticket_id:
            target_ticket = database.get_support_ticket(event.internal_ticket_id)
        if not target_ticket and event.external_ticket_id:
            target_ticket = database.find_ticket_by_external_id(event.external_ticket_id)
        if not target_ticket:
            raise HTTPException(status_code=404, detail="Target Support Agent ticket not found for CRM webhook.")
        resolved = database.resolve_support_ticket(
            ticket_id=target_ticket["ticket_id"],
            resolved_by=f"{provider}:{event.actor}",
            resolution_note=event.note,
        )
        outcome["ticket"] = resolved
        audit.record_audit(
            trace_id=f"crm-wb-{target_ticket['ticket_id']}",
            session_id=target_ticket["session_id"],
            actor_id=event.actor,
            actor_role=f"crm_webhook_{provider}",
            action="CRM_WEBHOOK_TICKET_RESOLVED",
            tool_name=f"CRMAdapter:{provider}",
            input_data={"external_ticket_id": event.external_ticket_id, "ticket_id": target_ticket["ticket_id"]},
            output_data={"status": "RESOLVED"},
            decision="RESOLVED",
        )

    elif event.event_type in ("refund_approved", "refund_rejected"):
        decision = "APPROVED" if event.event_type == "refund_approved" else "REJECTED"
        apr_id = event.approval_id or event.internal_ticket_id or ""
        try:
            updated_apr = database.decide_refund_approval(
                approval_id=apr_id,
                decision=decision,
                decided_by=f"{provider}:{event.actor}",
                decision_note=event.note,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        outcome["refund"] = updated_apr
        audit.record_audit(
            trace_id=updated_apr.get("trace_id", apr_id),
            session_id=updated_apr.get("session_id", idem_channel),
            actor_id=event.actor,
            actor_role=f"crm_webhook_{provider}",
            action="CRM_WEBHOOK_REFUND_DECIDED",
            tool_name=f"CRMAdapter:{provider}",
            input_data={"approval_id": apr_id, "decision": decision},
            output_data={"status": updated_apr["status"]},
            decision=decision,
        )

    database.save_webhook_idempotency(idem_channel, event.event_id, event.actor, outcome)
    return outcome


@router.post("/crm/{provider}")
async def crm_incoming_webhook(provider: str, request: Request) -> Dict[str, Any]:
    """Receive signed bidirectional callbacks from Zendesk, Generic CRM, or custom adapters."""
    try:
        adapter = crm_registry.get(provider)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    raw_body = await request.body()
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Malformed JSON payload.") from exc

    return _process_crm_webhook_event(adapter, raw_body, dict(request.headers), payload)


@router.post("/crm/{provider}/simulate")
def simulate_crm_webhook(
    provider: str,
    req: SimulateCRMWebhookRequest,
    user: Dict[str, Any] = Depends(auth.require_roles("supervisor", "admin")),
) -> Dict[str, Any]:
    """Back-Office tool: generate a provider-signed CRM webhook callback (e.g. Zendesk Solved)."""
    try:
        adapter = crm_registry.get(provider)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    event_id = (req.event_id or "").strip() or f"{provider}-sim-{uuid.uuid4().hex[:8]}"
    ticket = database.get_support_ticket(req.ticket_id) if req.ticket_id else None
    approval = database.get_refund_approval(req.approval_id) if req.approval_id else None
    if not ticket and not approval:
        raise HTTPException(status_code=400, detail="Provide a valid ticket_id or approval_id.")

    if provider == "zendesk":
        sim_payload: Dict[str, Any] = {
            "event_id": event_id,
            "actor": user["email"] or user["sub"],
            "note": req.note,
            "ticket": {
                "id": (ticket or approval or {}).get("crm_external_id") or "ZD-SIM01",
                "external_id": ticket["ticket_id"] if ticket else approval["approval_id"],
                "status": "solved",
            },
        }
        if approval and req.refund_decision in ("APPROVED", "REJECTED"):
            sim_payload["approval_id"] = approval["approval_id"]
            sim_payload["refund_decision"] = req.refund_decision
    else:
        ev_type = (
            "refund_approved"
            if req.refund_decision == "APPROVED"
            else ("refund_rejected" if req.refund_decision == "REJECTED" else "ticket_resolved")
        )
        sim_payload = {
            "event_id": event_id,
            "event_type": ev_type,
            "external_ticket_id": (ticket or approval or {}).get("crm_external_id"),
            "internal_ticket_id": ticket["ticket_id"] if ticket else None,
            "approval_id": approval["approval_id"] if approval else None,
            "actor": user["email"] or user["sub"],
            "note": req.note,
        }

    raw_bytes = json.dumps(sim_payload, ensure_ascii=False).encode("utf-8")
    sig_headers = adapter.compute_test_webhook_headers(raw_bytes)
    result = _process_crm_webhook_event(adapter, raw_bytes, sig_headers, sim_payload)
    return {
        "simulated_by": user["sub"],
        "provider": provider,
        "signature_headers": sig_headers,
        "signature_verified": True,
        "payload": sim_payload,
        "result": result,
    }
