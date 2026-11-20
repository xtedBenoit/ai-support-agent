"""
server.py
=========
FastAPI backend for the NovaMart Enterprise Multi-Agent Live Showcase.
Includes:
  - In-memory sliding-window IP rate limiter (protects free-tier Gemini API quota)
  - Optional BYOK (`X-Gemini-Key` header) so visitors can test with their own key
  - Live distributed trace payload returned alongside every response
  - Static frontend served at `/`

Run locally:
    uvicorn demo_app.server:app --reload --port 8000
"""

import os
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Deque, Dict, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

from demo_app import database, gemini_orchestrator  # noqa: E402

# ── Rate Limiter (protects public Gemini API quota) ──────────────────────────
RATE_LIMIT_MAX_REQUESTS = int(os.getenv("RATE_LIMIT_PER_HOUR", "20"))
RATE_LIMIT_WINDOW_SEC = 3600
_ip_hits: Dict[str, Deque[float]] = defaultdict(deque)


def _check_rate_limit(client_ip: str) -> int:
    now = time.time()
    q = _ip_hits[client_ip]
    while q and now - q[0] > RATE_LIMIT_WINDOW_SEC:
        q.popleft()
    if len(q) >= RATE_LIMIT_MAX_REQUESTS:
        raise HTTPException(
            status_code=429,
            detail=(
                f"Rate limit reached ({RATE_LIMIT_MAX_REQUESTS} requests/hour per IP) "
                "to protect the free-tier Gemini API quota. Try again later or supply your own Gemini API key."
            ),
        )
    q.append(now)
    return RATE_LIMIT_MAX_REQUESTS - len(q)


app = FastAPI(
    title="NovaMart Multi-Agent Customer Support Console",
    version="1.0.0",
    description="Production-grade 5-agent hierarchical architecture (AWS Bedrock AgentCore + Gemini Live Demo Adapter).",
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


@app.on_event("startup")
def _startup() -> None:
    database.init_db()


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=1500)
    customer_id: str = Field(default="CUST-001", pattern=r"^CUST-\d{3}$")
    session_id: Optional[str] = Field(default=None, max_length=64)


@app.get("/")
def index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/api/health")
def health() -> dict:
    has_key = bool(os.getenv("GEMINI_API_KEY", "").strip())
    return {
        "status": "healthy",
        "mode": "GEMINI_LIVE" if has_key else "DEMO_FALLBACK",
        "model": gemini_orchestrator.GEMINI_MODEL_DEFAULT,
        "rate_limit_per_hour": RATE_LIMIT_MAX_REQUESTS,
        "agents": [
            "NovaMart-Orchestrator",
            "InventoryAgent",
            "RefundAgent",
            "PolicyAgent",
            "CommunicationAgent",
        ],
        "knowledge_bases": ["returns", "shipping", "warranty"],
    }


@app.get("/api/customers")
def list_customers() -> dict:
    return {"customers": database.get_all_customers_with_orders()}


@app.post("/api/chat")
def chat(
    payload: ChatRequest,
    request: Request,
    x_gemini_key: Optional[str] = Header(default=None),
) -> dict:
    client_ip = request.client.host if request.client else "unknown"
    remaining = _check_rate_limit(client_ip)
    result = gemini_orchestrator.run_multi_agent_pipeline(
        query=payload.message,
        customer_id=payload.customer_id,
        session_id=payload.session_id,
        api_key=x_gemini_key,
    )
    result["rate_limit_remaining"] = remaining
    return result
