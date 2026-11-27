"""
server.py
=========
Production FastAPI Backend for Support Agent Enterprise Multi-Agent Platform.

Key Capabilities:
  - Zero-Trust HS256 JWT / Cognito JWKS Auth (`customer_id` locked to JWT `sub`)
  - Real-Time SSE Streaming (`POST /api/chat/stream`: status -> tokens -> trace -> done)
  - RBAC Back-Office API (`agent`, `supervisor`, `admin`) for Tickets, Refunds & Audit Log
  - Observability Metrics API (P50/P95 latencies, autonomous/escalation %, cost, CI judge score)
  - Verified WhatsApp & Telegram Webhooks (`demo_app/webhooks.py`)
  - Long-Term Customer Memory with GDPR Right-to-Erasure (`GET`/`DELETE /api/memory`)
"""

import asyncio
import json
import os
import queue
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Deque, Dict, Optional

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

from demo_app import audit, auth, database, finops, gemini_orchestrator, webhooks  # noqa: E402
from demo_app.crm_adapters import crm_registry  # noqa: E402

# ── Rate Limiter (protects public Gemini API quota) ──────────────────────────
RATE_LIMIT_MAX_REQUESTS = int(os.getenv("RATE_LIMIT_PER_HOUR", "120"))
RATE_LIMIT_WINDOW_SEC = 3600
_ip_hits: Dict[str, Deque[float]] = defaultdict(deque)


def reset_rate_limit() -> None:
    """Clear in-memory IP rate limit buckets (used by automated tests)."""
    _ip_hits.clear()


def _check_rate_limit(client_ip: str) -> int:
    if os.getenv("DISABLE_RATE_LIMIT") == "1":
        return RATE_LIMIT_MAX_REQUESTS
    now = time.time()
    q = _ip_hits[client_ip]
    while q and now - q[0] > RATE_LIMIT_WINDOW_SEC:
        q.popleft()
    if len(q) >= RATE_LIMIT_MAX_REQUESTS:
        raise HTTPException(
            status_code=429,
            detail=(
                f"Rate limit reached ({RATE_LIMIT_MAX_REQUESTS} requests/hour per IP). "
                "Try again later or supply your own Gemini API key."
            ),
        )
    q.append(now)
    return RATE_LIMIT_MAX_REQUESTS - len(q)


@asynccontextmanager
async def lifespan(app: FastAPI):
    database.init_db()
    yield


app = FastAPI(
    title="Support Agent — Enterprise Multi-Agent Platform",
    version="2.0.0",
    description=(
        "Production-ready Multi-Agent AI system with JWT/RBAC Identity, HITL Refund Approval Queue, "
        "Contextual Grounding, Append-Only Audit Log, Bilingual FR/EN Parallel RAG, SSE Streaming, "
        "and Signed Webhooks."
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.include_router(webhooks.router)


# ── Pydantic Schemas (No untrusted `customer_id` field accepted!) ────────────

class LoginRequest(BaseModel):
    identifier: str = Field(..., min_length=2, max_length=120)
    password: str = Field(default="demo123", min_length=1, max_length=128)


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=1500)
    session_id: Optional[str] = Field(default=None, max_length=64)


class ResolveTicketRequest(BaseModel):
    resolution_note: str = Field(default="", max_length=500)


class RefundDecisionRequest(BaseModel):
    decision_note: str = Field(default="", max_length=500)


class CRMConfigRequest(BaseModel):
    provider: str = Field(..., min_length=2, max_length=64)


class FinOpsConfigUpdate(BaseModel):
    daily_budget_usd: Optional[float] = Field(default=None, ge=0.0, le=100000.0)
    monthly_budget_usd: Optional[float] = Field(default=None, ge=0.0, le=1000000.0)
    user_daily_token_cap: Optional[int] = Field(default=None, ge=0, le=10000000)
    max_output_tokens: Optional[int] = Field(default=None, ge=64, le=4096)
    zero_token_fastpath_enabled: Optional[bool] = None
    semantic_cache_enabled: Optional[bool] = None
    force_conservation_mode: Optional[bool] = None


# ── Public & Auth Endpoints ──────────────────────────────────────────────────

@app.get("/")
def index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/api/health")
def health() -> dict:
    has_key = bool(os.getenv("GEMINI_API_KEY", "").strip())
    return {
        "status": "healthy",
        "version": "2.0.0",
        "mode": "GEMINI_LIVE" if has_key else "DEMO_FALLBACK",
        "auth_mode": os.getenv("AUTH_MODE", auth.AUTH_MODE),
        "model": gemini_orchestrator.GEMINI_MODEL_DEFAULT,
        "refund_auto_threshold": gemini_orchestrator.REFUND_AUTO_THRESHOLD,
        "confidence_threshold": gemini_orchestrator.CONFIDENCE_THRESHOLD,
        "rate_limit_per_hour": RATE_LIMIT_MAX_REQUESTS,
        "agents": [
            "BedrockGuardrail",
            "IdentityAuthZ",
            "SupportAgent-Orchestrator",
            "InventoryAgent",
            "RefundAgent",
            "PolicyAgent",
            "EscalationAgent",
            "CalculatorTool",
            "CommunicationAgent",
        ],
        "knowledge_bases": ["returns", "shipping", "warranty"],
        "languages": ["fr", "en"],
        "crm_provider": crm_registry.get_active().provider_name,
        "crm_adapters": [a["provider"] for a in crm_registry.list_adapters()],
    }


@app.get("/api/customers")
def list_customers() -> dict:
    """Return synthetic customer directory for demo profile inspection."""
    return {"customers": database.get_all_customers_with_orders()}


@app.get("/api/auth/demo-accounts")
def demo_accounts() -> dict:
    return {"accounts": auth.list_public_demo_accounts()}


@app.post("/api/auth/login")
def login(payload: LoginRequest) -> dict:
    user = auth.authenticate_demo_user(payload.identifier, payload.password)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid synthetic credentials.",
        )
    token = auth.create_access_token(user)
    audit.record_audit(
        trace_id="auth-login",
        session_id="auth",
        actor_id=user["sub"],
        actor_role=user["role"],
        action="AUTH_LOGIN",
        tool_name="JWTAuthService",
        input_data={"identifier": payload.identifier},
        output_data={"sub": user["sub"], "role": user["role"]},
        decision="TOKEN_ISSUED",
    )
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": user,
    }


@app.get("/api/auth/me")
def get_me(current_user: Dict[str, Any] = Depends(auth.get_current_user)) -> dict:
    return {"user": current_user}


# ── Authenticated Customer Endpoints (JWT `sub` strictly scoped) ─────────────

@app.get("/api/me/orders")
def get_my_orders(current_user: Dict[str, Any] = Depends(auth.get_current_user)) -> dict:
    customer_id = current_user["sub"]
    return {
        "customer_id": customer_id,
        "customer": database.get_customer(customer_id),
        "orders": database.list_customer_orders(customer_id),
    }


@app.post("/api/chat")
def chat(
    payload: ChatRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(auth.get_current_user),
    x_gemini_key: Optional[str] = Header(default=None),
) -> dict:
    client_ip = request.client.host if request.client else "unknown"
    remaining = _check_rate_limit(client_ip)
    result = gemini_orchestrator.run_multi_agent_pipeline(
        query=payload.message,
        customer_id=current_user["sub"],
        session_id=payload.session_id,
        api_key=x_gemini_key,
        actor_role=current_user["role"],
        channel="web",
    )
    result["rate_limit_remaining"] = remaining
    return result


def _format_sse(event_name: str, data: Any) -> str:
    return f"event: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/api/chat/stream")
async def chat_stream(
    payload: ChatRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(auth.get_current_user),
    x_gemini_key: Optional[str] = Header(default=None),
) -> StreamingResponse:
    client_ip = request.client.host if request.client else "unknown"
    remaining = _check_rate_limit(client_ip)

    ev_queue: queue.Queue = queue.Queue()

    def _on_event(ev_type: str, data: Dict[str, Any]) -> None:
        ev_queue.put((ev_type, data))

    def _worker() -> None:
        try:
            res = gemini_orchestrator.run_multi_agent_pipeline(
                query=payload.message,
                customer_id=current_user["sub"],
                session_id=payload.session_id,
                api_key=x_gemini_key,
                actor_role=current_user["role"],
                channel="web_sse",
                on_event=_on_event,
            )
            res["rate_limit_remaining"] = remaining
            ev_queue.put(("_result", res))
        except Exception as exc:
            ev_queue.put(("_error", {"detail": str(exc)}))

    threading.Thread(target=_worker, daemon=True).start()

    async def event_generator():
        while True:
            try:
                ev_type, data = await asyncio.to_thread(ev_queue.get, True, 0.05)
            except queue.Empty:
                await asyncio.sleep(0.01)
                continue

            if ev_type == "_error":
                yield _format_sse("error", data)
                break

            if ev_type == "_result":
                text = data.get("response", "")
                words = text.split(" ")
                chunk_size = 5
                for i in range(0, len(words), chunk_size):
                    chunk = " ".join(words[i : i + chunk_size])
                    if i + chunk_size < len(words):
                        chunk += " "
                    yield _format_sse("token", {"chunk": chunk})

                yield _format_sse(
                    "trace",
                    {
                        "session_id": data.get("session_id"),
                        "trace": data.get("trace"),
                        "workflow_state": data.get("workflow_state"),
                        "confidence": data.get("confidence"),
                        "grounding": data.get("grounding"),
                        "finops": data.get("finops"),
                        "language": data.get("language"),
                        "intent": data.get("intent"),
                        "emotion": data.get("emotion"),
                        "fraud_flag": data.get("fraud_flag"),
                        "security_event": data.get("security_event"),
                        "refund_approval": data.get("refund_approval"),
                        "escalation_ticket": data.get("escalation_ticket"),
                    },
                )
                yield _format_sse("done", data)
                break

            yield _format_sse(ev_type, data)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ── Long-Term Memory & GDPR Right-to-Erasure ─────────────────────────────────

@app.get("/api/memory")
def get_memory(current_user: Dict[str, Any] = Depends(auth.get_current_user)) -> dict:
    customer_id = current_user["sub"]
    return {
        "customer_id": customer_id,
        "memories": database.get_customer_memories(customer_id),
    }


@app.delete("/api/memory")
def delete_memory(current_user: Dict[str, Any] = Depends(auth.get_current_user)) -> dict:
    customer_id = current_user["sub"]
    counts = database.delete_customer_memory(customer_id)
    audit.record_audit(
        trace_id="gdpr-erase",
        session_id="memory",
        actor_id=customer_id,
        actor_role=current_user["role"],
        action="GDPR_MEMORY_ERASED",
        tool_name="MemoryService",
        input_data={"customer_id": customer_id},
        output_data=counts,
        decision="ERASED",
    )
    return {"customer_id": customer_id, "status": "erased", **counts}


# ── Back-Office RBAC Endpoints ───────────────────────────────────────────────

@app.get("/api/backoffice/tickets")
def backoffice_list_tickets(
    status_filter: Optional[str] = Query(default=None, alias="status"),
    current_user: Dict[str, Any] = Depends(auth.require_roles("agent", "supervisor", "admin")),
) -> dict:
    tickets = database.list_support_tickets(status=status_filter)
    return {"tickets": tickets, "viewer": current_user["sub"], "role": current_user["role"]}


@app.post("/api/backoffice/tickets/{ticket_id}/resolve")
def backoffice_resolve_ticket(
    ticket_id: str,
    payload: ResolveTicketRequest,
    current_user: Dict[str, Any] = Depends(auth.require_roles("agent", "supervisor", "admin")),
) -> dict:
    updated = database.resolve_support_ticket(
        ticket_id=ticket_id,
        resolved_by=current_user["sub"],
        resolution_note=payload.resolution_note,
    )
    if not updated:
        raise HTTPException(status_code=404, detail=f"Ticket '{ticket_id}' not found.")

    audit.record_audit(
        trace_id=f"ticket-{ticket_id}",
        session_id=updated.get("session_id", "backoffice"),
        actor_id=current_user["sub"],
        actor_role=current_user["role"],
        action="TICKET_RESOLVED",
        tool_name="BackOfficeTickets",
        input_data={"ticket_id": ticket_id, "note": payload.resolution_note},
        output_data={"status": "RESOLVED", "resolved_by": current_user["sub"]},
        decision="RESOLVED",
    )

    crm_ext_id = updated.get("crm_external_id")
    crm_provider = updated.get("crm_provider")
    if crm_ext_id and crm_provider and crm_provider != "local":
        try:
            adapter = crm_registry.get(crm_provider)
            sync_ref = adapter.update_ticket_status(
                external_ticket_id=crm_ext_id,
                status="RESOLVED",
                note=payload.resolution_note,
                actor=current_user["sub"],
            )
            audit.record_audit(
                trace_id=f"ticket-{ticket_id}",
                session_id=updated.get("session_id", "backoffice"),
                actor_id=current_user["sub"],
                actor_role=current_user["role"],
                action="CRM_STATUS_SYNCED",
                tool_name=f"CRMAdapter:{crm_provider}",
                input_data={"external_ticket_id": crm_ext_id, "status": "RESOLVED"},
                output_data={"status": sync_ref.status, "mode": sync_ref.mode},
                decision=sync_ref.status,
            )
            updated["crm_sync"] = sync_ref.model_dump()
        except Exception as exc:
            audit.record_audit(
                trace_id=f"ticket-{ticket_id}",
                session_id=updated.get("session_id", "backoffice"),
                actor_id=current_user["sub"],
                actor_role=current_user["role"],
                action="CRM_STATUS_SYNC_FAILED",
                tool_name=f"CRMAdapter:{crm_provider}",
                input_data={"external_ticket_id": crm_ext_id},
                output_data={"error": str(exc)},
                decision="SYNC_FAILED_LOCAL_SAVED",
            )
    return {"ticket": updated}


@app.get("/api/backoffice/crm/adapters")
def backoffice_list_crm_adapters(
    current_user: Dict[str, Any] = Depends(auth.require_roles("agent", "supervisor", "admin")),
) -> dict:
    return {
        "active_provider": crm_registry.get_active().provider_name,
        "adapters": crm_registry.list_adapters(),
        "viewer": current_user["sub"],
    }


@app.post("/api/backoffice/crm/config")
def backoffice_switch_crm_adapter(
    payload: CRMConfigRequest,
    current_user: Dict[str, Any] = Depends(auth.require_roles("supervisor", "admin")),
) -> dict:
    try:
        adapter = crm_registry.set_active(payload.provider.strip().lower())
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    audit.record_audit(
        trace_id="crm-config",
        session_id="backoffice",
        actor_id=current_user["sub"],
        actor_role=current_user["role"],
        action="CRM_ADAPTER_SWITCHED",
        tool_name="CRMRegistry",
        input_data={"provider": adapter.provider_name},
        output_data=adapter.health_info(),
        decision="ACTIVE_CRM_UPDATED",
    )
    return {
        "active_provider": adapter.provider_name,
        "adapters": crm_registry.list_adapters(),
    }


@app.get("/api/backoffice/refunds")
def backoffice_list_refunds(
    status_filter: Optional[str] = Query(default=None, alias="status"),
    current_user: Dict[str, Any] = Depends(auth.require_roles("agent", "supervisor", "admin")),
) -> dict:
    refunds = database.list_refund_approvals(status=status_filter)
    return {"refunds": refunds, "viewer": current_user["sub"], "role": current_user["role"]}


def _handle_refund_decision(
    approval_id: str,
    decision: str,
    payload: RefundDecisionRequest,
    current_user: Dict[str, Any],
) -> dict:
    try:
        updated = database.decide_refund_approval(
            approval_id=approval_id,
            decision=decision,
            decided_by=current_user["sub"],
            decision_note=payload.decision_note,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    audit.record_audit(
        trace_id=updated.get("trace_id", approval_id),
        session_id=updated.get("session_id", "backoffice"),
        actor_id=current_user["sub"],
        actor_role=current_user["role"],
        action=f"REFUND_SUPERVISOR_{decision}",
        tool_name="BackOfficeRefundHITL",
        input_data={"approval_id": approval_id, "note": payload.decision_note},
        output_data={
            "order_id": updated["order_id"],
            "amount": updated["amount"],
            "status": updated["status"],
        },
        decision=decision,
    )
    return {"refund": updated}


@app.post("/api/backoffice/refunds/{approval_id}/approve")
def backoffice_approve_refund(
    approval_id: str,
    payload: RefundDecisionRequest = RefundDecisionRequest(),
    current_user: Dict[str, Any] = Depends(auth.require_roles("supervisor", "admin")),
) -> dict:
    return _handle_refund_decision(approval_id, "APPROVED", payload, current_user)


@app.post("/api/backoffice/refunds/{approval_id}/reject")
def backoffice_reject_refund(
    approval_id: str,
    payload: RefundDecisionRequest = RefundDecisionRequest(),
    current_user: Dict[str, Any] = Depends(auth.require_roles("supervisor", "admin")),
) -> dict:
    return _handle_refund_decision(approval_id, "REJECTED", payload, current_user)


@app.get("/api/backoffice/audit")
def backoffice_list_audit(
    limit: int = Query(default=100, ge=1, le=500),
    action: Optional[str] = Query(default=None),
    current_user: Dict[str, Any] = Depends(auth.require_roles("supervisor", "admin")),
) -> dict:
    entries = audit.list_audit_logs(limit=limit, action=action)
    return {"audit_logs": entries, "viewer": current_user["sub"], "role": current_user["role"]}


# ── Observability, Metrics & FinOps Controls ─────────────────────────────────

@app.get("/api/backoffice/finops")
def backoffice_finops_status(
    current_user: Dict[str, Any] = Depends(auth.require_roles("agent", "supervisor", "admin")),
) -> dict:
    return {
        **finops.get_finops_dashboard_data(),
        "metrics": database.get_metrics_summary(eval_report_path=BASE_DIR / "eval" / "latest_report.json").get("finops"),
        "viewer": current_user["sub"],
    }


@app.post("/api/backoffice/finops/config")
def backoffice_update_finops_config(
    payload: FinOpsConfigUpdate,
    current_user: Dict[str, Any] = Depends(auth.require_roles("supervisor", "admin")),
) -> dict:
    updates = {k: v for k, v in payload.model_dump().items() if v is not None}
    updated_cfg = database.update_finops_config(updates, updated_by=current_user["sub"])
    audit.record_audit(
        trace_id="finops-config",
        session_id="backoffice",
        actor_id=current_user["sub"],
        actor_role=current_user["role"],
        action="FINOPS_CONFIG_UPDATED",
        tool_name="FinOpsEngine",
        input_data=updates,
        output_data=updated_cfg,
        decision="CONFIG_UPDATED",
    )
    return {
        "config": updated_cfg,
        **finops.get_finops_dashboard_data(),
    }


@app.post("/api/backoffice/finops/cache/clear")
def backoffice_clear_finops_cache(
    current_user: Dict[str, Any] = Depends(auth.require_roles("supervisor", "admin")),
) -> dict:
    cleared = database.clear_response_cache()
    audit.record_audit(
        trace_id="finops-cache",
        session_id="backoffice",
        actor_id=current_user["sub"],
        actor_role=current_user["role"],
        action="FINOPS_CACHE_CLEARED",
        tool_name="FinOpsCache",
        input_data={"requested_by": current_user["sub"]},
        output_data={"cleared_entries": cleared},
        decision="CLEARED",
    )
    return {"cleared_entries": cleared}


@app.get("/api/metrics")
def get_metrics() -> dict:
    return database.get_metrics_summary(eval_report_path=BASE_DIR / "eval" / "latest_report.json")
