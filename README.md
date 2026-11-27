---
title: Support Agent
emoji: 🛡️
colorFrom: indigo
colorTo: emerald
sdk: docker
app_port: 7860
pinned: false
---

# Support Agent — Enterprise Multi-Agent Customer Support Platform

[![AWS Bedrock](https://img.shields.io/badge/AWS-Bedrock_AgentCore-FF9900?style=flat-square&logo=amazonwebservices&logoColor=white)](https://aws.amazon.com/bedrock/)
[![FastAPI](https://img.shields.io/badge/Backend-FastAPI_+_Gemini-009688?style=flat-square&logo=fastapi&logoColor=white)](./demo_app)
[![Zendesk Ready](https://img.shields.io/badge/CRM-Pluggable_(Zendesk_v2)-03363D?style=flat-square)](./demo_app/crm_adapters)
[![Eval CI](https://img.shields.io/badge/Eval_300_Cases-100%25_Passing-10B981?style=flat-square)](./.github/workflows/eval-ci.yml)

> **Production-grade hierarchical Multi-Agent AI system** automating customer support with **Zero-Trust JWT & RBAC**, **$100 HITL Refund Approval Queue**, **Pluggable CRM Adapters (Zendesk Support API v2 default)**, **Append-Only PII-Masked Audit Log**, **Contextual Grounding & Calculated Confidence**, **Native Bilingual FR/EN Parallel RAG**, **SSE Streaming**, **Signed Webhooks**, and **Automated 300-Conversation CI Evaluation**.

---

## System Architecture

```mermaid
flowchart LR
    Client["Client (Web SSE / WhatsApp / Telegram)"] --> Auth["🔐 JWT Auth & Bilingual Guardrail"]
    Auth --> Orch["🧠 SupportAgent-Orchestrator<br/>Intent, Emotion, Fraud & Confidence"]

    Orch --> Inv["📦 InventoryAgent<br/>Owner-Scoped Orders"]
    Orch --> Ref["💳 RefundAgent<br/><= $100 Auto | > $100 HITL"]
    Orch --> Pol["📚 PolicyAgent<br/>Parallel RAG (3 KBs FR/EN)"]
    Orch --> Esc["🚨 EscalationAgent<br/>SLA Ticketing & Transcript"]
    Orch --> Comm["💬 CommunicationAgent<br/>Grounding & Citations"]

    Esc --> CRM["🔌 CRMRegistry (Zendesk / Webhook CRM / Local)"]
    Inv & Ref & Esc & Comm --> DB[("SQLite / DynamoDB + Append-Only Audit Log")]
```

---

## Core Production Engineering Pillars

- **Zero-Trust JWT Identity & Tenant Isolation ([auth.py](./demo_app/auth.py))** : HS256 JWT + Cognito JWKS hook; `customer_id` is extracted strictly from `jwt_payload["sub"]` (never from request JSON or LLM arguments). Cross-customer order access attempts are blocked and audited (`CROSS_CUSTOMER_ACCESS_DENIED`).
- **Human-in-the-Loop Escalation & Refund Approval Queue ([gemini_orchestrator.py](./demo_app/gemini_orchestrator.py))** : Enriched tickets (`intent`, `emotion`, `confidence_score`, `fraud_flag`, PII-masked transcript) + `$100.00` refund threshold (`AUTO_APPROVED` vs supervisor `PENDING_APPROVAL` RBAC queue).
- **Pluggable CRM / Ticketing Adapters ([demo_app/crm_adapters](./demo_app/crm_adapters))** : Provider-agnostic `CRMAdapter` + `CRMRegistry` shipping with **Zendesk Support API v2** (live REST + sandbox mode + bidirectional HMAC-SHA256 webhooks), **Generic Webhook CRM** (Freshdesk / Jira / Custom), and **Local Back-Office**, switchable at runtime by supervisors/admins.
- **FinOps Cost-Control & Zero-Waste Token Engine ([demo_app/finops.py](./demo_app/finops.py))** : 3-tier routing cutting LLM spend to near-zero (**Tier 0** deterministic `$0.00` fast-path for greetings, order tracking, price math, returns, and guardrail blocks; **Tier 1** 24h semantic FAQ cache at `$0.00`; **Tier 2** bounded economy LLM with real `usageMetadata` tracking, hard daily/monthly USD caps, per-user token quotas, automatic `TIER_0_BUDGET_GUARD` circuit breaker, and interactive USD/FCFA ROI simulator).
- **Anti-Hallucination & Calculated Confidence** : Contextual grounding checks verify policy numbers and source citations alongside a deterministic confidence score (`0.30*retrieval + 0.30*tools + 0.25*grounding + 0.15*intent`, auto-escalating below `0.65`).
- **Immutable Audit Log & Real-Time Metrics ([audit.py](./demo_app/audit.py), [database.py](./demo_app/database.py))** : Append-only SQLite audit log protected by `BEFORE UPDATE/DELETE` triggers with Credit Card, SSN, Email & Phone redaction, plus P50/P95 latency, autonomous resolution %, and cost/conversation metrics.
- **Bilingual FR/EN, SSE Streaming, Memory & Webhooks** : Real-time Server-Sent Events (`POST /api/chat/stream`), bilingual FR/EN policy KBs, GDPR long-term memory erasure (`DELETE /api/memory`), and signed WhatsApp & Telegram webhooks with idempotency.
- **Automated 300-Case Evaluation & CI Gate ([eval/](./eval), [.github/workflows/eval-ci.yml](./.github/workflows/eval-ci.yml))** : 150 FR + 150 EN labeled conversations (including 20% adversarial prompt injection, cross-customer theft, fraud, and PII cases) verified on every push.

---

## Quick Start (Local & Docker)

```bash
# 1. Install dependencies
pip install -r demo_app/requirements.txt

# 2. (Optional) Configure .env for live Gemini 2.5 Flash or Zendesk REST API v2
cp .env.example .env

# 3. Start the server (works immediately even without API keys via deterministic adapters)
uvicorn demo_app.server:app --reload --port 8000
```

Open **`http://localhost:8000`** to access all three tabs:
1. **Support Client (SSE + JWT)** — Live streaming chat, X-Ray service map, JWT customer switcher, GDPR memory controls.
2. **Back-Office (RBAC)** — `agent` / `supervisor` / `admin` role switcher, HITL refund queue, escalated tickets, pluggable CRM switcher (Zendesk / Webhook CRM / Local), WhatsApp webhook simulator, and immutable audit log.
3. **Métriques & Eval CI** — Live KPIs, per-agent P50/P95 latencies, and the 300-case evaluation benchmark report.

### Run Automated Tests & 300-Case CI Evaluation

```bash
pytest tests/test_production_features.py tests/test_crm_adapters.py -v
python -X utf8 eval/generate_dataset.py
python -X utf8 eval/evaluator.py --ci
```

---

## Cloud Deployment

- **Hugging Face Spaces / Docker** : Ready out of the box via [Dockerfile](./Dockerfile) (`PORT=7860`). Optionally set `GEMINI_API_KEY`, `ZENDESK_SUBDOMAIN`, `ZENDESK_EMAIL`, and `ZENDESK_API_TOKEN` in **Settings → Variables and secrets**.
- **AWS Bedrock AgentCore (`src/` & `infrastructure/`)** : Deploy production DynamoDB, S3, S3 Vectors, IAM, and CloudWatch infrastructure using [cloudformation_stack.yaml](./infrastructure/cloudformation_stack.yaml) and [agent_orchestrator.py](./src/agent_orchestrator.py).

---

## Repository Structure

```text
ai-support-agent/
├── demo_app/
│   ├── server.py               # FastAPI server, SSE streaming & RBAC endpoints
│   ├── auth.py                 # HS256 JWT + AWS Cognito JWKS auth & RBAC deps
│   ├── database.py             # SQLite tables, optimistic locking, HITL queue & metrics
│   ├── audit.py                # Append-only PII-masked audit log writer
│   ├── guardrail.py            # Bilingual FR/EN safety, prompt-injection & PII filter
│   ├── rag_engine.py           # Parallel 3-KB RAG engine (FR/EN)
│   ├── gemini_orchestrator.py  # Multi-agent router, confidence, grounding & escalation
│   ├── webhooks.py             # WhatsApp, Telegram & bidirectional CRM webhooks
│   ├── crm_adapters/           # Pluggable CRMAdapter + Zendesk API v2 + Registry
│   └── static/index.html       # 3-tab Web Console + Live X-Ray SVG Service Map
├── eval/                       # 300-case FR/EN benchmark generator & CI evaluator
├── tests/                      # Production security, RBAC, HITL & CRM adapter tests
├── src/                        # AWS Bedrock AgentCore & CloudWatch/X-Ray runtime
├── infrastructure/             # AWS CloudFormation IaC, seed & cleanup scripts
├── .github/workflows/          # GitHub Actions CI gate (pytest + 300-case eval)
└── Dockerfile                  # Container image for Hugging Face Spaces / Render
```

---

## Author

**Teddy Benoit** — Cloud & Agentic AI Engineer  
GitHub: [@xtedBenoit](https://github.com/xtedBenoit)
