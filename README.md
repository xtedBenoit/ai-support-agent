---
title: NovaMart Multi-Agent AI Support
emoji: 🛡️
colorFrom: indigo
colorTo: emerald
sdk: docker
app_port: 7860
pinned: false
---

# NovaMart — Enterprise Multi-Agent Customer Support System

[![AWS Bedrock](https://img.shields.io/badge/AWS-Bedrock_AgentCore-FF9900?style=flat-square&logo=amazonwebservices&logoColor=white)](https://aws.amazon.com/bedrock/)
[![Strands Agents SDK](https://img.shields.io/badge/SDK-Strands_Agents-6366F1?style=flat-square)](https://strandsagents.com/)
[![FastAPI](https://img.shields.io/badge/Live_Demo-FastAPI_+_Gemini-009688?style=flat-square&logo=fastapi&logoColor=white)](./demo_app)
[![Eval CI](https://img.shields.io/badge/Eval_300_Cases-CI_Gate_Passing-10B981?style=flat-square)](./.github/workflows/eval-ci.yml)

> **Production-grade hierarchical Multi-Agent AI system** automating e-commerce customer support with **Amazon Bedrock AgentCore**, **Strands Agents SDK**, **Parallel Multi-Agent RAG (3 S3 Vectors Knowledge Bases)**, **DynamoDB Optimistic Concurrency Locking**, **Bedrock Guardrails**, and **CloudWatch / X-Ray Distributed Tracing**.
>
> Upgraded to **v2.0 Enterprise Production Platform** (`demo_app/`, `eval/`, `tests/`) featuring **Zero-Trust JWT & RBAC**, **$100 HITL Refund Approval Queue**, **Append-Only PII-Masked Audit Log**, **Contextual Grounding & Calculated Confidence Score**, **Native Bilingual FR/EN**, **SSE Streaming**, **Signed WhatsApp/Telegram Webhooks**, **GDPR Long-Term Memory**, and **Automated 300-Conversation CI Evaluation** at **\$0/month**.

### v2.0 Production Engineering Pillars

- **Zero-Trust JWT Identity & Tenant Isolation (`demo_app/auth.py`)** : HS256 JWT + Cognito JWKS hook; `customer_id` is extracted strictly from JWT `sub` (never from JSON body or LLM args); cross-customer order queries are deterministically denied and audited.
- **Human-in-the-Loop Escalation & Refund Queue (`demo_app/gemini_orchestrator.py`)** : Enriched escalation tickets (intent, detected emotion/anger, fraud flag, confidence score `< 0.65`, PII-masked transcript) + `$100` refund threshold (`AUTO_APPROVED` vs supervisor `PENDING_APPROVAL` RBAC queue).
- **Anti-Hallucination & Calculated Confidence** : Contextual grounding verification on policy claims & citations + deterministic formula (`0.30*retrieval + 0.30*tools + 0.25*grounding + 0.15*intent`).
- **Immutable Audit Log & Metrics (`demo_app/audit.py`)** : Append-only SQLite audit trail protected by `BEFORE UPDATE/DELETE` triggers with automatic Credit Card, SSN, Email & Phone masking, plus P50/P95 latency, cost/conv, and resolution metrics.
- **Pluggable CRM / Ticketing Adapters (`demo_app/crm_adapters/`)** : Provider-agnostic `CRMAdapter` + `CRMRegistry` with **Zendesk Support API v2** (live REST + sandbox mode + bidirectional HMAC-SHA256 webhooks), **Generic Webhook CRM** (Freshdesk / Jira / Custom), and **Local Back-Office**, switchable at runtime via RBAC API.
- **Automated 300-Case Evaluation & CI Gate (`eval/`, `.github/workflows/eval-ci.yml`)** : 150 FR + 150 EN conversations (including 20% adversarial prompt injections, cross-customer theft, fraud & PII) verified automatically on every push.

---

## System Architecture

```mermaid
flowchart LR
    Client((Customer)) --> Guard["🛡️ Bedrock Guardrail<br/>PII Redaction & Prompt Injection"]
    Guard --> Orch["🧠 NovaMart-Orchestrator<br/>Claude Haiku 4.5 (t=0.0)"]

    Orch --> Inv["📦 InventoryAgent<br/>Claude Sonnet 4.5 (t=0.1)"]
    Orch --> Ref["💳 RefundAgent<br/>Claude Sonnet 4.5 (t=0.1)"]
    Orch --> Pol["📚 PolicyAgent<br/>Claude Sonnet 4.5 (t=0.2)"]
    Orch --> Comm["💬 CommunicationAgent<br/>Claude Sonnet 4.5 (t=0.3)"]

    Inv --> DDB[("DynamoDB<br/>Orders / Customers / WorkflowState<br/>(Optimistic Locking)")]
    Ref --> DDB
    Comm --> DDB

    Pol -->|ThreadPoolExecutor| KB1[("KB: Returns<br/>S3 Vectors")]
    Pol -->|ThreadPoolExecutor| KB2[("KB: Shipping<br/>S3 Vectors")]
    Pol -->|ThreadPoolExecutor| KB3[("KB: Warranty<br/>S3 Vectors")]
```

### Live AWS X-Ray Distributed Trace Map

Captured from live end-to-end execution on AWS `us-east-1` with 100% X-Ray Transaction Search sampling:

![AWS X-Ray Service Map](./screenshots/xray_service_map_overview.png)

---

## Production Engineering Highlights

| Concern | Implementation | Why It Matters in Production |
| :--- | :--- | :--- |
| **FinOps Model Tiering** | **Claude Haiku 4.5** (`t=0.0`) as Orchestrator Router; **Claude Sonnet 4.5** (`t=0.1–0.3`) only for specialist reasoning | Cuts routing latency & inference cost by >60% without sacrificing synthesis quality. |
| **Parallel Multi-Agent RAG** | `ThreadPoolExecutor(max_workers=3)` + `as_completed()` across 3 isolated **S3 Vectors** Knowledge Bases (`Returns`, `Shipping`, `Warranty`) | Queries all 3 policy domains concurrently instead of sequentially (~3× faster RAG). |
| **Concurrency Safety** | Shared `workflow-state` table with **Optimistic Locking** (`version` check `v0 → v1 → v2 → v3`) | Prevents race conditions and lost updates when multiple specialist agents write state. |
| **Enterprise Guardrails** | Bedrock Guardrail (v1) + Demo Adapter filter for **Prompt Injection**, **Denied Topics**, and **PII Redaction** (Credit Cards, SSNs) | Protects customer data and blocks jailbreak attempts before reaching LLMs. |
| **Full Observability** | AWS CloudWatch Logs (`INFO`) + AWS X-Ray distributed traces (`aws/spans`) + Live SVG Service Map in the web console | End-to-end visibility into every agent hop, tool call, and Knowledge Base query. |
| **Cloud-Agnostic Adapter** | Dual-mode architecture: **AWS Bedrock Production** (`src/`) + **Zero-Cost Live Demo** (`demo_app/` with FastAPI, SQLite, Gemini API & IP Rate-Limiting) | Enables safe public demonstrations without exposing AWS credentials or risking runaway Bedrock bills. |

---

## Quick Start — Live Interactive Web Console (FastAPI + Gemini API)

Run the live web console with an interactive X-Ray-style Service Map in 30 seconds:

```bash
# 1. Install lightweight demo dependencies
pip install -r demo_app/requirements.txt

# 2. (Optional) Add your free Google Gemini API key to .env
#    Get a free key at https://aistudio.google.com/apikey
echo "GEMINI_API_KEY=your_gemini_api_key_here" >> .env

# 3. Launch the server
uvicorn demo_app.server:app --reload --port 8000
```

Open **`http://localhost:8000`** in your browser. *(Works immediately even without an API key via the built-in deterministic fallback adapter, or with live Gemini 2.5 Flash inference once `GEMINI_API_KEY` is configured.)*

---

## 1-Click Free Online Deployment (Hugging Face Spaces / Render)

This repository includes a production `Dockerfile` ready for free hosting:

- **Hugging Face Spaces (Recommended, 16 GB RAM Free)**:
  1. Create a new Space → SDK: **Docker**.
  2. Connect this GitHub repository (or push directly).
  3. In **Settings → Variables and secrets**, add `GEMINI_API_KEY` (and optionally `RATE_LIMIT_PER_HOUR=20`).
  4. Your live Multi-Agent Console is online at `https://<username>-novamart-ai.hf.space`!
- **Render (Free Web Service)**:
  1. Connect this repo as a **Docker** service.
  2. Add `GEMINI_API_KEY` in Environment Variables.

---

## AWS Production Deployment (`src/`)

For full AWS Bedrock AgentCore deployment (`DynamoDB`, `S3 Vectors`, `3 Bedrock KBs`, `Bedrock Guardrail`, `AgentCore Runtime`, `CloudWatch & X-Ray`):

```bash
# 1. Deploy CloudFormation stack & seed data
aws cloudformation create-stack --stack-name udacity-agentcore --template-body file://infrastructure/starter_stack.yaml --capabilities CAPABILITY_NAMED_IAM
python infrastructure/seed_data.py

# 2. Deploy Guardrail, AgentCore Runtime, Memory & Observability
python src/agent_orchestrator.py deploy

# 3. Run full end-to-end test suite (120/120 pts)
python tests/test_agent.py all
```

---

## Repository Structure

```text
ai-support-agent/
├── src/                        # AWS Production Multi-Agent Engine (Bedrock AgentCore + Strands SDK)
│   ├── agent_orchestrator.py   # 5-Agent Graph, Parallel RAG, Guardrail & Runtime Deployment
│   ├── agent_observability.py  # CloudWatch Logs & X-Ray Distributed Tracing
│   └── bedrock_kb_retrieval.py # Amazon Bedrock Knowledge Base retriever
├── demo_app/                   # Public Live Showcase (FastAPI + Gemini API + Interactive Console)
│   ├── server.py               # FastAPI API + IP Rate-Limiting
│   ├── gemini_orchestrator.py  # Gemini API Adapter + Live Trace Collector
│   ├── database.py             # SQLite Adapter with Optimistic Locking (v0 -> v3)
│   ├── rag_engine.py           # Parallel 3-KB RAG via ThreadPoolExecutor
│   ├── guardrail.py            # Prompt Injection & PII Redaction Filter
│   └── static/index.html       # Interactive Dark-Mode Console & Live SVG Service Map
├── infrastructure/             # AWS CloudFormation IaC & deterministic seed script
├── tests/                      # Automated integration & grading suite (120/120)
├── screenshots/                # Verified AWS Console, X-Ray Service Map & Test outputs
└── Dockerfile                  # Zero-config container for Hugging Face Spaces / Render
```

---

## Author

**Teddy Benoit** — Cloud & Agentic AI Engineer  
GitHub: [@xtedBenoit](https://github.com/xtedBenoit)
