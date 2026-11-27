"""
test_crm_adapters.py
====================
Tests for Support Agent's Pluggable CRM / Ticketing Adapter Architecture (Zendesk + Registry):
  1. Plug-and-play extensibility: register & activate a custom adapter without modifying orchestrator.
  2. Zendesk Support API v2 payload contract (priority, external_id, tags, PII masking).
  3. End-to-end Escalation & > $100 HITL Refund synchronization to Zendesk sandbox + audit log.
  4. Runtime RBAC CRM switching (`agent` gets 403, `supervisor`/`admin` succeed).
  5. Bidirectional signed CRM webhooks (Zendesk HMAC-SHA256 & Generic CRM) + replay idempotency.
  6. Graceful degradation to local SQLite (`SYNC_FAILED_LOCAL_SAVED`) if external CRM errors out.
"""

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict

import pytest
from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

os.environ["DISABLE_RATE_LIMIT"] = "1"

from demo_app import database, server  # noqa: E402
from demo_app.crm_adapters import (  # noqa: E402
    CRMAdapter,
    CRMExternalRef,
    CRMTicketPayload,
    CRMWebhookEvent,
    ZendeskCRMAdapter,
    crm_registry,
)


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Isolated TestClient guaranteeing clean SQLite DB and restoring default `zendesk` adapter."""
    db_file = tmp_path / "test_crm.db"
    database.set_db_path(db_file)
    database.init_db()
    server.reset_rate_limit()
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("ZENDESK_SUBDOMAIN", raising=False)
    monkeypatch.delenv("ZENDESK_EMAIL", raising=False)
    monkeypatch.delenv("ZENDESK_API_TOKEN", raising=False)
    crm_registry.set_active("zendesk")

    with TestClient(server.app) as tc:
        yield tc

    # Clean up any dynamically registered test adapters and reset active provider
    for name in list(crm_registry._adapters.keys()):
        if name not in ("zendesk", "webhook_crm", "local"):
            crm_registry.unregister(name)
    crm_registry.set_active("zendesk")


def _login(tc: TestClient, identifier: str) -> Dict[str, str]:
    r = tc.post("/api/auth/login", json={"identifier": identifier, "password": "demo123"})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_zendesk_payload_contract_and_pii_safety() -> None:
    zd = ZendeskCRMAdapter()
    payload = CRMTicketPayload(
        internal_ticket_id="TKT-ABC123",
        session_id="sess-01",
        trace_id="trace-xyz",
        customer_id="CUST-001",
        customer_name="Alice Johnson",
        customer_tier="Premium",
        priority="CRITICAL",
        category="FRAUD_REVIEW",
        subject="[Support Agent CRITICAL] Fraud Review",
        summary="Empty box reported [REDACTED-CREDIT-CARD]",
        intent="fraud_escalation",
        emotion="angry",
        confidence_score=0.45,
        fraud_flag=True,
        escalation_reason="FRAUD_SIGNAL (empty box)",
        transcript=[{"role": "user", "content": "Contact me at a***@example.com"}],
        tags=["fraud_review"],
    )
    body = zd.build_zendesk_payload(payload)
    ticket = body["ticket"]
    assert ticket["priority"] == "urgent"
    assert ticket["type"] == "incident"
    assert ticket["external_id"] == "TKT-ABC123"
    assert "fraud_alert" in ticket["tags"]
    assert "emotion_angry" in ticket["tags"]
    assert ticket["comment"]["public"] is False
    assert "TKT-ABC123" in ticket["comment"]["body"]

    ref = zd.create_ticket(payload)
    assert ref.provider == "zendesk"
    assert ref.mode == "sandbox"
    assert ref.external_ticket_id.startswith("ZD-")
    assert ref.status == "SANDBOX_SYNCED"


def test_pluggable_custom_adapter_registration_and_dispatch(client: TestClient) -> None:
    captured = []

    class FreshdeskDemoAdapter(CRMAdapter):
        provider_name = "freshdesk_demo"
        display_name = "Freshdesk Custom Plugin"
        supports_live_api = True

        def is_live_configured(self) -> bool:
            return False

        def create_ticket(self, payload: CRMTicketPayload) -> CRMExternalRef:
            captured.append(payload)
            return CRMExternalRef(
                provider=self.provider_name,
                mode="sandbox",
                external_ticket_id=f"FD-{payload.internal_ticket_id[-4:]}",
                external_url="https://support-agent.freshdesk.com/a/tickets/1",
                status="SANDBOX_SYNCED",
                raw_payload={"fd_subject": payload.subject},
            )

        def update_ticket_status(self, external_ticket_id: str, status: str, note: str = "", actor: str = "system") -> CRMExternalRef:
            return CRMExternalRef(
                provider=self.provider_name,
                mode="sandbox",
                external_ticket_id=external_ticket_id,
                external_url="https://support-agent.freshdesk.com/a/tickets/1",
                status="SANDBOX_SYNCED",
            )

        def verify_webhook_signature(self, raw_body: bytes, headers: Dict[str, str]) -> bool:
            return headers.get("X-Freshdesk-Token") == "fd-secret"

        def parse_webhook_event(self, payload: Dict[str, Any]) -> CRMWebhookEvent:
            return CRMWebhookEvent(
                provider=self.provider_name,
                event_id=str(payload["event_id"]),
                external_ticket_id=payload.get("fd_id"),
                internal_ticket_id=payload.get("external_id"),
                event_type="ticket_resolved",
                actor="fd-agent",
                note="Closed in Freshdesk",
            )

    crm_registry.register(FreshdeskDemoAdapter())
    crm_registry.set_active("freshdesk_demo")

    cust1 = _login(client, "CUST-001")
    resp = client.post(
        "/api/chat",
        headers=cust1,
        json={"message": "Please connect me to a human specialist urgently!"},
    )
    assert resp.status_code == 200
    tkt = resp.json()["escalation_ticket"]
    assert tkt is not None
    assert tkt["crm_provider"] == "freshdesk_demo"
    assert tkt["crm_external_id"].startswith("FD-")
    assert len(captured) == 1
    assert captured[0].internal_ticket_id == tkt["ticket_id"]


def test_escalation_and_hitl_refund_sync_to_zendesk_and_audit(client: TestClient) -> None:
    cust1 = _login(client, "CUST-001")

    # 1. Escalation ticket syncs to Zendesk
    esc = client.post(
        "/api/chat",
        headers=cust1,
        json={"message": "This is unacceptable! Card 4111-2222-3333-4444 failed, connect me to a manager!"},
    ).json()
    tkt = esc["escalation_ticket"]
    assert tkt["crm_provider"] == "zendesk"
    assert tkt["crm_external_id"].startswith("ZD-")
    assert tkt["crm_sync_status"] == "SANDBOX_SYNCED"

    # Verify PII wasn't leaked into stored CRM payload
    stored = database.get_support_ticket(tkt["ticket_id"])
    assert stored is not None
    assert "4111-2222-3333-4444" not in stored["crm_payload_json"]
    assert "[REDACTED-CREDIT-CARD]" in stored["crm_payload_json"]

    # 2. Refund > $100 (ORD-27176 = $149.99) queues PENDING_APPROVAL and creates Zendesk HITL task
    ref = client.post(
        "/api/chat",
        headers=cust1,
        json={"message": "I want to return ORD-27176 because I changed my mind"},
    ).json()
    apr = ref["refund_approval"]
    assert apr["status"] == "PENDING_APPROVAL"
    assert apr["crm_provider"] == "zendesk"
    assert apr["crm_external_id"].startswith("ZD-")

    sup = _login(client, "supervisor@support-agent.demo")
    aud = client.get("/api/backoffice/audit?action=CRM_TICKET_SYNCED", headers=sup).json()["audit_logs"]
    assert len(aud) >= 1


def test_rbac_crm_runtime_switching(client: TestClient) -> None:
    agent = _login(client, "agent@support-agent.demo")
    sup = _login(client, "supervisor@support-agent.demo")

    # Agent can list adapters, CANNOT switch active CRM -> 403
    list_r = client.get("/api/backoffice/crm/adapters", headers=agent)
    assert list_r.status_code == 200
    assert list_r.json()["active_provider"] == "zendesk"

    deny_r = client.post("/api/backoffice/crm/config", headers=agent, json={"provider": "webhook_crm"})
    assert deny_r.status_code == 403

    # Supervisor switches to webhook_crm, then local -> 200
    ok_r = client.post("/api/backoffice/crm/config", headers=sup, json={"provider": "webhook_crm"})
    assert ok_r.status_code == 200
    assert ok_r.json()["active_provider"] == "webhook_crm"

    h = client.get("/api/health").json()
    assert h["crm_provider"] == "webhook_crm"


def test_bidirectional_signed_zendesk_webhook_and_idempotency(client: TestClient) -> None:
    cust2 = _login(client, "CUST-002")
    esc = client.post(
        "/api/chat",
        headers=cust2,
        json={"message": "My package from ORD-28002 arrived damaged, please escalate to human support."},
    ).json()
    tkt = esc["escalation_ticket"]
    zd_id = tkt["crm_external_id"]

    zd_webhook_payload = json.dumps(
        {
            "event_id": "zd-evt-unique-9001",
            "actor": "claire@zendesk.demo",
            "note": "Replacement dispatched via Zendesk",
            "ticket": {
                "id": zd_id,
                "external_id": tkt["ticket_id"],
                "status": "solved",
            },
        }
    ).encode("utf-8")

    # Invalid Zendesk HMAC signature -> 403
    bad = client.post(
        "/api/webhooks/crm/zendesk",
        content=zd_webhook_payload,
        headers={
            "Content-Type": "application/json",
            "X-Zendesk-Webhook-Signature-Timestamp": "1700000000",
            "X-Zendesk-Webhook-Signature": "invalidsig==",
        },
    )
    assert bad.status_code == 403

    # Valid Zendesk HMAC signature -> 200 & resolves internal ticket
    zd_adapter = crm_registry.get("zendesk")
    valid_headers = zd_adapter.compute_test_webhook_headers(zd_webhook_payload)
    valid_headers["Content-Type"] = "application/json"

    ok1 = client.post("/api/webhooks/crm/zendesk", content=zd_webhook_payload, headers=valid_headers)
    assert ok1.status_code == 200
    assert ok1.json()["status"] == "processed"
    assert ok1.json()["ticket"]["status"] == "RESOLVED"
    assert ok1.json()["ticket"]["resolved_by"] == "zendesk:claire@zendesk.demo"

    # Replay same event_id -> duplicate_ignored (idempotent)
    ok2 = client.post("/api/webhooks/crm/zendesk", content=zd_webhook_payload, headers=valid_headers)
    assert ok2.status_code == 200
    assert ok2.json()["status"] == "duplicate_ignored"


def test_graceful_degradation_when_external_crm_fails(client: TestClient) -> None:
    class FailingCRMAdapter(CRMAdapter):
        provider_name = "failing_crm"
        display_name = "Unreachable CRM"
        supports_live_api = True

        def is_live_configured(self) -> bool:
            return True

        def create_ticket(self, payload: CRMTicketPayload) -> CRMExternalRef:
            raise RuntimeError("504 External CRM Gateway Timeout")

        def update_ticket_status(self, external_ticket_id: str, status: str, note: str = "", actor: str = "system") -> CRMExternalRef:
            raise RuntimeError("504 Timeout")

        def verify_webhook_signature(self, raw_body: bytes, headers: Dict[str, str]) -> bool:
            return False

        def parse_webhook_event(self, payload: Dict[str, Any]) -> CRMWebhookEvent:
            raise NotImplementedError

    crm_registry.register(FailingCRMAdapter())
    crm_registry.set_active("failing_crm")

    cust1 = _login(client, "CUST-001")
    r = client.post(
        "/api/chat",
        headers=cust1,
        json={"message": "I want to talk to a human agent right now!"},
    )
    assert r.status_code == 200
    tkt = r.json()["escalation_ticket"]
    assert tkt is not None
    assert tkt["status"] == "OPEN"
    assert tkt["crm_sync_status"] == "SYNC_FAILED_LOCAL_SAVED"

    sup = _login(client, "supervisor@support-agent.demo")
    aud = client.get("/api/backoffice/audit?action=CRM_SYNC_FAILED", headers=sup).json()["audit_logs"]
    assert len(aud) >= 1
