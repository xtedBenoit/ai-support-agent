# NovaMart Enterprise Multi-Agent Customer Support System
## Capstone Project Submission — Resubmission Update

**Developer:** Teddy Benoit  
**Repository:** [https://github.com/xtedBenoit/ai-support-agent.git](https://github.com/xtedBenoit/ai-support-agent.git)  
**AWS Account ID:** `079639428503` | **AWS Region:** `us-east-1`

---

## 1. Reviewer Feedback & Resolution Matrix

| Reviewer Request / Item | Status | Evidence / Screenshots |
| :--- | :---: | :--- |
| **1. Knowledge Bases S3 Vectors & Sync Status**<br>Show each KB uses S3 Vectors backing store and data source is synced | **RESOLVED** | • `screenshots/aws_kb_00_all_knowledge_bases_list.png`<br>• `screenshots/aws_kb_01_returns_overview.png`<br>• `screenshots/aws_kb_02_returns_sync_indexed.png`<br>• `screenshots/aws_kb_03_shipping_overview.png`<br>• `screenshots/aws_kb_04_shipping_sync_indexed.png`<br>• `screenshots/aws_kb_05_warranty_overview.png`<br>• `screenshots/aws_kb_06_warranty_sync_indexed.png` |
| **2. Terminal Execution of `agent_orchestrator.py test`**<br>Include screenshots for the executing results of `python src/agent_orchestrator.py test` | **RESOLVED** | • `screenshots/terminal_orchestrator_test_01_start.png`<br>• `screenshots/terminal_orchestrator_test_02_inventory.png`<br>• `screenshots/terminal_orchestrator_test_03_refund.png`<br>• `screenshots/terminal_orchestrator_test_04_communication.png`<br>• `screenshots/terminal_orchestrator_test_05_response.png`<br>• `screenshots/terminal_orchestrator_test_06_calc_steps.png`<br>• `screenshots/terminal_orchestrator_test_07_calc_response.png`<br>• `screenshots/terminal_orchestrator_test_08_complete_trace.png` |
| **3. X-Ray Service Map Trace Graph**<br>Orchestrator connected to worker agents & KBs | **APPROVED BY REVIEWER** | • `screenshots/xray_service_map_overview.png`<br>• `screenshots/xray_service_map_detail_refund_comm.png`<br>• `screenshots/xray_service_map_detail_inventory_policy.png` |
| **4. Multi-Agent Implementation & Automated Tests**<br>Score 120/120 pts (100%) | **APPROVED BY REVIEWER** | • `screenshots/test_results_120_120.png`<br>• `src/agent_orchestrator.py` |

---

## 2. Configured AWS Resources (`.env`)

```ini
AWS_REGION=us-east-1
PROJECT_NAME=udacity-agentcore

# Bedrock Knowledge Bases (Task 5)
RETURNS_KB_ID=IDG2DDMQSR
SHIPPING_KB_ID=JIQN6DFVLD
WARRANTY_KB_ID=DYO8SB7L3Q

# AgentCore Runtime (Task 3)
AGENTCORE_RUNTIME_ARN=arn:aws:bedrock-agentcore:us-east-1:079639428503:runtime/udacity_agentcore_runtime-yg9SceAUsU

# Bedrock Guardrail (Task 3)
GUARDRAIL_ID=h9or9eiiuuwi
GUARDRAIL_VERSION=1

# Observability (Task 6)
AGENT_LOG_GROUP=/aws/bedrock/agentcore/udacity-agentcore
AGENT_LOG_LEVEL=INFO
AGENT_LOG_TO_CLOUDWATCH=true
AGENT_TRACING_ENABLED=true
AGENT_TRACE_SAMPLING_RATE=1.0
```

---

## 3. Knowledge Base Infrastructure Details

1. **Returns Knowledge Base (`novamart-returns-kb`)**
   - **ID:** `IDG2DDMQSR` | **Status:** `ACTIVE` (`Disponible`)
   - **Embedding Model:** `amazon.titan-embed-text-v2:0`
   - **Vector Store:** `S3_VECTORS` (`udacity-agentcore-vectors-079639428503-b32e4e80`)
   - **Index Name:** `returns-policy-index`
   - **Data Source:** `returns-docs` (S3 prefix: `policies/returns/`) | **Sync:** `COMPLETE` (2 documents `INDEXED`)

2. **Shipping Knowledge Base (`novamart-shipping-kb`)**
   - **ID:** `JIQN6DFVLD` | **Status:** `ACTIVE` (`Disponible`)
   - **Embedding Model:** `amazon.titan-embed-text-v2:0`
   - **Vector Store:** `S3_VECTORS` (`udacity-agentcore-vectors-079639428503-b32e4e80`)
   - **Index Name:** `shipping-policy-index`
   - **Data Source:** `shipping-docs` (S3 prefix: `policies/shipping/`) | **Sync:** `COMPLETE` (2 documents `INDEXED`)

3. **Warranty Knowledge Base (`novamart-warranty-kb`)**
   - **ID:** `DYO8SB7L3Q` | **Status:** `ACTIVE` (`Disponible`)
   - **Embedding Model:** `amazon.titan-embed-text-v2:0`
   - **Vector Store:** `S3_VECTORS` (`udacity-agentcore-vectors-079639428503-b32e4e80`)
   - **Index Name:** `warranty-policy-index`
   - **Data Source:** `warranty-docs` (S3 prefix: `policies/warranty/`) | **Sync:** `COMPLETE` (2 documents `INDEXED`)

---

## 4. Screenshot Evidence Directory (`screenshots/`)

### A. AWS Bedrock Knowledge Bases
- `aws_kb_00_all_knowledge_bases_list.png`: All 3 Knowledge Bases active in Amazon Bedrock Console.
- `aws_kb_01_returns_overview.png`: `novamart-returns-kb` configuration & status.
- `aws_kb_02_returns_sync_indexed.png`: `returns-docs` synchronization history (`Terminer`) with 2 documents `INDEXED`.
- `aws_kb_03_shipping_overview.png`: `novamart-shipping-kb` configuration & status.
- `aws_kb_04_shipping_sync_indexed.png`: `shipping-docs` synchronization history (`Terminer`) with 2 documents `INDEXED`.
- `aws_kb_05_warranty_overview.png`: `novamart-warranty-kb` configuration & status.
- `aws_kb_06_warranty_sync_indexed.png`: `warranty-docs` synchronization history (`Terminer`) with 2 documents `INDEXED`.

### B. Local Orchestrator Test Execution (`python src/agent_orchestrator.py test`)
- `terminal_orchestrator_test_01_start.png`: Start of local test, Session CUST-001 initialization.
- `terminal_orchestrator_test_02_inventory.png`: Step 01 InventoryAgent order retrieval.
- `terminal_orchestrator_test_03_refund.png`: Step 02 RefundAgent eligibility check.
- `terminal_orchestrator_test_04_communication.png`: Step 03 CommunicationAgent synthesis.
- `terminal_orchestrator_test_05_response.png`: Final response for Scenario 1.
- `terminal_orchestrator_test_06_calc_steps.png`: Step 06 CommunicationAgent calculation reasoning.
- `terminal_orchestrator_test_07_calc_response.png`: Price breakdown response.
- `terminal_orchestrator_test_08_complete_trace.png`: Final X-Ray trace published and clean exit code 0.

### C. AWS CloudWatch X-Ray Distributed Tracing
- `xray_service_map_overview.png`: Full distributed Service Map showing `Client` → `NovaMart-Orchestrator` → 4 Specialists → 3 KBs.
- `xray_service_map_detail_refund_comm.png`: Detail zoom of Refund and Communication chains.
- `xray_service_map_detail_inventory_policy.png`: Detail zoom of Inventory and Policy parallel RAG chains.

### D. Automated Benchmark Score
- `test_results_120_120.png`: `python tests/test_agent.py all` verifying 120/120 pts (100%).
