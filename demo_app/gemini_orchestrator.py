"""
gemini_orchestrator.py
======================
Live Multi-Agent Orchestration Engine using Google Gemini API (Adapter Pattern).
Mirrors the 5-agent AWS Bedrock AgentCore architecture from `src/agent_orchestrator.py`:

  1. NovaMart-Orchestrator  (temp 0.0) -> Intent classification & routing plan
  2. InventoryAgent         (temp 0.1) -> SQLite/DynamoDB order & customer lookup
  3. RefundAgent            (temp 0.1) -> Return eligibility evaluation (30d Standard / 60d Premium)
  4. PolicyAgent            (temp 0.2) -> Parallel RAG across 3 KBs via ThreadPoolExecutor(3)
  5. CommunicationAgent     (temp 0.3) -> Customer-facing response synthesis

Every step emits structured X-Ray-style trace spans (node, parent, duration_ms, status,
state_version) so the frontend can render a live interactive Service Map.
"""

import json
import os
import re
import time
import uuid
from typing import Any, Dict, List, Optional

import httpx

from demo_app import database, guardrail, rag_engine

GEMINI_MODEL_DEFAULT = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


class TraceCollector:
    """Collects distributed trace spans mirroring AWS X-Ray segments & subsegments."""

    def __init__(self, session_id: str, customer_id: str):
        self.trace_id = f"1-{int(time.time()):x}-{uuid.uuid4().hex[:24]}"
        self.session_id = session_id
        self.customer_id = customer_id
        self.spans: List[Dict[str, Any]] = []
        self.edges: List[Dict[str, str]] = []
        self.t0 = time.perf_counter()

    def add_span(
        self,
        node: str,
        parent: str,
        role: str,
        model: str,
        duration_ms: float,
        status: str = "OK",
        summary: str = "",
        state_transition: Optional[str] = None,
    ) -> None:
        self.spans.append(
            {
                "node": node,
                "parent": parent,
                "role": role,
                "model": model,
                "duration_ms": round(duration_ms, 1),
                "status": status,
                "summary": summary,
                "state_transition": state_transition,
            }
        )
        edge = {"from": parent, "to": node}
        if edge not in self.edges:
            self.edges.append(edge)

    def finalize(self) -> Dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "total_duration_ms": round((time.perf_counter() - self.t0) * 1000, 1),
            "spans": self.spans,
            "edges": self.edges,
        }


def _call_gemini(
    system_prompt: str,
    user_prompt: str,
    temperature: float,
    api_key: Optional[str] = None,
    json_mode: bool = False,
) -> Optional[str]:
    """Call Google Gemini REST API. Returns None if no API key or on quota/network error."""
    key = api_key or os.getenv("GEMINI_API_KEY", "").strip()
    if not key:
        return None

    url = GEMINI_API_URL.format(model=GEMINI_MODEL_DEFAULT)
    gen_config: Dict[str, Any] = {
        "temperature": temperature,
        "maxOutputTokens": 1024,
    }
    if json_mode:
        gen_config["responseMimeType"] = "application/json"

    payload = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": gen_config,
    }

    try:
        with httpx.Client(timeout=20.0) as client:
            resp = client.post(url, params={"key": key}, json=payload)
            if resp.status_code != 200:
                return None
            data = resp.json()
            candidates = data.get("candidates", [])
            if not candidates:
                return None
            parts = candidates[0].get("content", {}).get("parts", [])
            return "".join(p.get("text", "") for p in parts).strip()
    except Exception:
        return None


def _heuristic_route(query: str) -> Dict[str, Any]:
    """Deterministic fallback router mirroring the Orchestrator's 6 routing rules."""
    q = query.lower()
    order_match = re.search(r"ord-\d+", q, re.IGNORECASE)
    order_id = order_match.group(0).upper() if order_match else None

    is_return_action = (
        any(k in q for k in ("return my", "refund my", "want to return", "retourner ma", "rembourser ma", "renvoyer"))
        or (bool(order_id) and any(k in q for k in ("return", "refund", "retour", "rembours")))
    )
    is_order = bool(order_id) or any(k in q for k in ("my order", "ma commande", "order status", "track", "suivi", "colis"))
    is_policy = any(
        k in q
        for k in (
            "policy", "politique", "warranty", "garantie", "shipping", "livraison",
            "premium", "standard", "tier", "window", "délai", "frais", "benefit", "avantage",
        )
    )
    is_math = bool(re.search(r"\d+\s*(items?|articles?|x|\*|×).*\d", q)) or any(
        k in q for k in ("discount", "réduction", "remise", "calcul", "how much", "combien")
    )

    if is_return_action:
        route = ["InventoryAgent", "RefundAgent", "CommunicationAgent"]
        intent = "return_refund_request"
    elif is_policy and not is_order:
        route = ["PolicyAgent", "CommunicationAgent"]
        intent = "policy_inquiry"
    elif is_order:
        route = ["InventoryAgent", "CommunicationAgent"]
        intent = "order_status_inquiry"
    elif is_math:
        route = ["Calculator", "CommunicationAgent"]
        intent = "price_calculation"
    else:
        route = ["PolicyAgent", "CommunicationAgent"]
        intent = "general_support"

    return {"intent": intent, "route": route, "order_id": order_id}


def _safe_calculate_price(query: str) -> Optional[Dict[str, Any]]:
    """Extract quantity, unit price, and optional discount percentage from a query."""
    nums = [float(n.replace(",", ".")) for n in re.findall(r"\d+(?:[.,]\d+)?", query)]
    if len(nums) >= 2:
        qty = nums[0]
        unit_price = nums[1]
        discount_pct = nums[2] if len(nums) >= 3 else 0.0
        subtotal = round(qty * unit_price, 2)
        discount_amt = round(subtotal * (discount_pct / 100.0), 2)
        total = round(subtotal - discount_amt, 2)
        return {
            "quantity": qty,
            "unit_price": unit_price,
            "discount_percent": discount_pct,
            "subtotal": subtotal,
            "discount_amount": discount_amt,
            "final_total": total,
        }
    return None


def run_multi_agent_pipeline(
    query: str,
    customer_id: str = "CUST-001",
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Execute the complete end-to-end NovaMart Multi-Agent workflow and return:
      - response text
      - execution mode (`GEMINI_LIVE` or `DEMO_FALLBACK`)
      - guardrail status
      - live X-Ray trace graph (spans, edges, durations)
      - final workflow_state snapshot (with optimistic locking version)
    """
    session_id = uuid.uuid4().hex[:8]
    tracer = TraceCollector(session_id=session_id, customer_id=customer_id)
    effective_key = api_key or os.getenv("GEMINI_API_KEY", "").strip()
    active_mode = "GEMINI_LIVE" if effective_key else "DEMO_FALLBACK"
    model_label = f"gemini ({GEMINI_MODEL_DEFAULT})" if effective_key else "deterministic-demo"

    # ── STEP 0: Enterprise Safety Guardrail ─────────────────────────────────
    t_g = time.perf_counter()
    g_res = guardrail.evaluate_input(query)
    tracer.add_span(
        node="BedrockGuardrail",
        parent="Client",
        role="Safety, Prompt Injection & PII Filter",
        model="Guardrail v1",
        duration_ms=(time.perf_counter() - t_g) * 1000,
        status="BLOCKED" if not g_res["allowed"] else "OK",
        summary=g_res["reason"],
    )

    if not g_res["allowed"]:
        return {
            "session_id": session_id,
            "customer_id": customer_id,
            "mode": active_mode,
            "guardrail": g_res,
            "response": g_res["safe_response"],
            "workflow_state": {"session_id": session_id, "blocked": True, "version": 0},
            "trace": tracer.finalize(),
        }

    sanitized_query = g_res["sanitized_text"]

    # ── STEP 1: Orchestrator Agent (Intent & Routing Plan) ──────────────────
    t_orch = time.perf_counter()
    database.init_workflow_state(session_id, customer_id, sanitized_query)
    current_version = 0

    orch_plan = None
    if effective_key:
        orch_raw = _call_gemini(
            system_prompt=(
                "You are NovaMart-Orchestrator (temp=0.0). Classify the customer request and output STRICT JSON:\n"
                '{"intent": "return_refund_request|order_status_inquiry|policy_inquiry|price_calculation|general_support", '
                '"route": ["InventoryAgent"?, "RefundAgent"?, "PolicyAgent"?, "Calculator"?, "CommunicationAgent"], '
                '"order_id": "ORD-XXXXX" or null}\n'
                "Rules:\n"
                "1. Return/refund requests MUST route to InventoryAgent -> RefundAgent -> CommunicationAgent.\n"
                "2. Order lookups route to InventoryAgent -> CommunicationAgent.\n"
                "3. Policy/warranty/shipping/tier questions route to PolicyAgent -> CommunicationAgent.\n"
                "4. Price/discount calculations route to Calculator -> CommunicationAgent.\n"
                "Always end with CommunicationAgent."
            ),
            user_prompt=f"[Customer: {customer_id}] {sanitized_query}",
            temperature=0.0,
            api_key=effective_key,
            json_mode=True,
        )
        if orch_raw:
            try:
                parsed = json.loads(orch_raw)
                if isinstance(parsed.get("route"), list) and parsed["route"]:
                    orch_plan = parsed
            except json.JSONDecodeError:
                orch_plan = None

    if not orch_plan:
        orch_plan = _heuristic_route(sanitized_query)

    route_steps: List[str] = orch_plan["route"]
    order_id = orch_plan.get("order_id")

    tracer.add_span(
        node="NovaMart-Orchestrator",
        parent="BedrockGuardrail",
        role="Intent Classification & Multi-Agent Routing",
        model=model_label,
        duration_ms=(time.perf_counter() - t_orch) * 1000,
        status="OK",
        summary=f"Intent: {orch_plan['intent']} -> {' → '.join(route_steps)}",
        state_transition="v0 (init)",
    )

    # ── STEP 2: InventoryAgent (if routed) ──────────────────────────────────
    if "InventoryAgent" in route_steps:
        t_inv = time.perf_counter()
        customer = database.get_customer(customer_id)
        orders = database.list_customer_orders(customer_id)
        target_order = database.get_order(order_id) if order_id else (orders[0] if orders else None)

        inv_payload = {
            "customer": customer,
            "target_order": target_order,
            "total_orders_found": len(orders),
            "all_orders": orders[:5],
        }
        database.update_workflow_state_optimistic(
            session_id, "inventory_agent", inv_payload, expected_version=current_version
        )
        v_prev = current_version
        current_version += 1

        order_summary = (
            f"{target_order['order_id']} ({target_order['product_name']}, {target_order['status']}, "
            f"{target_order['days_ago']}d ago) | Tier: {customer['tier'] if customer else 'Unknown'}"
            if target_order
            else f"{len(orders)} orders retrieved for {customer_id}"
        )
        tracer.add_span(
            node="InventoryAgent",
            parent="NovaMart-Orchestrator",
            role="Order & Customer Tier Lookup (SQLite/DynamoDB)",
            model=model_label,
            duration_ms=(time.perf_counter() - t_inv) * 1000,
            status="OK",
            summary=order_summary,
            state_transition=f"v{v_prev} → v{current_version}",
        )

    # ── STEP 3: RefundAgent (if routed) ─────────────────────────────────────
    if "RefundAgent" in route_steps:
        t_ref = time.perf_counter()
        state_snapshot = database.read_workflow_state(session_id) or {}
        inv_ctx = state_snapshot.get("inventory_agent", {})
        customer = inv_ctx.get("customer") or database.get_customer(customer_id)
        order = inv_ctx.get("target_order")

        tier = customer["tier"] if customer else "Standard"
        window_days = 60 if tier == "Premium" else 30

        if not order:
            decision = {
                "eligible": False,
                "reason": "No matching order found for this customer.",
                "tier": tier,
                "return_window_days": window_days,
            }
        elif order["status"] == "cancelled":
            decision = {
                "eligible": False,
                "reason": f"Order {order['order_id']} is already cancelled.",
                "tier": tier,
                "return_window_days": window_days,
                "order_id": order["order_id"],
            }
        elif order["days_ago"] <= window_days:
            decision = {
                "eligible": True,
                "reason": (
                    f"Eligible! Order {order['order_id']} ({order['product_name']}) was placed "
                    f"{order['days_ago']} days ago, within the {window_days}-day {tier} return window."
                ),
                "tier": tier,
                "return_window_days": window_days,
                "days_elapsed": order["days_ago"],
                "refund_amount": order["price"],
                "order_id": order["order_id"],
            }
        else:
            decision = {
                "eligible": False,
                "reason": (
                    f"Not eligible: Order {order['order_id']} was placed {order['days_ago']} days ago, "
                    f"exceeding the {window_days}-day {tier} return window."
                ),
                "tier": tier,
                "return_window_days": window_days,
                "days_elapsed": order["days_ago"],
                "order_id": order["order_id"],
            }

        database.update_workflow_state_optimistic(
            session_id, "refund_agent", decision, expected_version=current_version
        )
        v_prev = current_version
        current_version += 1

        tracer.add_span(
            node="RefundAgent",
            parent="NovaMart-Orchestrator",
            role="Return Eligibility & Policy Evaluation",
            model=model_label,
            duration_ms=(time.perf_counter() - t_ref) * 1000,
            status="OK",
            summary=f"{'ELIGIBLE' if decision['eligible'] else 'INELIGIBLE'} ({tier}, {window_days}d window)",
            state_transition=f"v{v_prev} → v{current_version}",
        )

    # ── STEP 4: PolicyAgent (Parallel Multi-Agent RAG across 3 KBs) ─────────
    if "PolicyAgent" in route_steps:
        t_pol = time.perf_counter()
        rag_res = rag_engine.search_all_policies_parallel(sanitized_query)

        # Record the 3 parallel Knowledge Base sub-spans
        for domain in ("returns", "shipping", "warranty"):
            kb_info = rag_res["domains"][domain]
            tracer.add_span(
                node=f"KnowledgeBase:{domain}",
                parent="PolicyAgent",
                role=f"S3 Vectors Index ({kb_info['index_name']})",
                model="Titan Embed v2 / Local Adapter",
                duration_ms=kb_info["elapsed_ms"],
                status="OK",
                summary=f"KB {kb_info['kb_id']} — {len(kb_info['passages'])} passage(s) retrieved",
            )

        database.update_workflow_state_optimistic(
            session_id,
            "policy_agent",
            {
                "parallel_elapsed_ms": rag_res["total_elapsed_ms"],
                "context": rag_res["combined_context"],
            },
            expected_version=current_version,
        )
        v_prev = current_version
        current_version += 1

        tracer.add_span(
            node="PolicyAgent",
            parent="NovaMart-Orchestrator",
            role="Parallel Multi-Agent RAG Coordinator (3 threads)",
            model=model_label,
            duration_ms=(time.perf_counter() - t_pol) * 1000,
            status="OK",
            summary=f"Queried 3 KBs in parallel ({rag_res['total_elapsed_ms']} ms)",
            state_transition=f"v{v_prev} → v{current_version}",
        )

    # ── STEP 4b: Direct Calculation (if routed) ─────────────────────────────
    if "Calculator" in route_steps:
        t_calc = time.perf_counter()
        calc = _safe_calculate_price(sanitized_query)
        if calc:
            database.update_workflow_state_optimistic(
                session_id, "calculator", calc, expected_version=current_version
            )
            v_prev = current_version
            current_version += 1
            tracer.add_span(
                node="CalculatorTool",
                parent="NovaMart-Orchestrator",
                role="Deterministic Price & Discount Tool",
                model="Python Tool",
                duration_ms=(time.perf_counter() - t_calc) * 1000,
                status="OK",
                summary=f"Subtotal ${calc['subtotal']:.2f} - {calc['discount_percent']}% = ${calc['final_total']:.2f}",
                state_transition=f"v{v_prev} → v{current_version}",
            )

    # ── STEP 5: CommunicationAgent (Final Customer-Facing Synthesis) ────────
    t_comm = time.perf_counter()
    full_state = database.read_workflow_state(session_id) or {}
    final_response = None

    if effective_key:
        final_response = _call_gemini(
            system_prompt=(
                "You are NovaMart's Communication Agent. Compose a warm, clear, accurate, "
                "and concise customer support response based ONLY on the verified workflow state below. "
                "Respond in the same language as the customer's question (English or French). "
                "Never expose internal database names, agent names, or raw JSON."
            ),
            user_prompt=(
                f"Customer Query: {sanitized_query}\n\n"
                f"Verified Workflow State:\n{json.dumps(full_state, indent=2)}"
            ),
            temperature=0.3,
            api_key=effective_key,
        )

    if not final_response:
        # Clean deterministic fallback synthesis when GEMINI_API_KEY is absent
        final_response = _fallback_synthesize(sanitized_query, full_state)

    final_response = guardrail.sanitize_output(final_response)

    database.update_workflow_state_optimistic(
        session_id, "communication_agent", final_response, expected_version=current_version
    )
    v_prev = current_version
    current_version += 1

    tracer.add_span(
        node="CommunicationAgent",
        parent="NovaMart-Orchestrator",
        role="Customer-Facing Response Synthesis",
        model=model_label,
        duration_ms=(time.perf_counter() - t_comm) * 1000,
        status="OK",
        summary="Composed final grounded response",
        state_transition=f"v{v_prev} → v{current_version}",
    )

    return {
        "session_id": session_id,
        "customer_id": customer_id,
        "mode": active_mode,
        "guardrail": g_res,
        "response": final_response,
        "workflow_state": database.read_workflow_state(session_id),
        "trace": tracer.finalize(),
    }


def _fallback_synthesize(query: str, state: Dict[str, Any]) -> str:
    """Grounded deterministic response when running without a Gemini API key."""
    if "refund_agent" in state:
        ref = state["refund_agent"]
        inv = state.get("inventory_agent", {})
        order = inv.get("target_order") or {}
        if ref.get("eligible"):
            return (
                f"Great news! Your return request for **{order.get('product_name', 'your item')}** "
                f"(Order `{order.get('order_id', 'N/A')}`) is **eligible for a full refund**.\n\n"
                f"- **Customer Tier:** {ref['tier']} ({ref['return_window_days']}-day return window)\n"
                f"- **Days Since Order:** {ref.get('days_elapsed')} days\n"
                f"- **Estimated Refund:** ${ref.get('refund_amount', 0):.2f} (processed in 5-7 business days)\n\n"
                f"**Next step:** Reply with your reason for returning the item and we will issue your prepaid return label right away."
            )
        return (
            f"I reviewed your order `{ref.get('order_id', 'N/A')}` and unfortunately it is **not eligible** for a standard return.\n\n"
            f"- **Reason:** {ref['reason']}\n"
            f"- **Your Tier Policy:** {ref['tier']} customers have a {ref['return_window_days']}-day return window.\n\n"
            f"If the item arrived damaged or defective, please let us know so we can check warranty coverage!"
        )

    if "calculator" in state:
        c = state["calculator"]
        return (
            f"Here is your price breakdown:\n\n"
            f"- **Subtotal:** {int(c['quantity']) if c['quantity'].is_integer() else c['quantity']} × ${c['unit_price']:.2f} = **${c['subtotal']:.2f}**\n"
            f"- **Discount ({c['discount_percent']:g}%):** -${c['discount_amount']:.2f}\n"
            f"- **Final Total:** **${c['final_total']:.2f}**"
        )

    if "policy_agent" in state:
        ctx = state["policy_agent"]["context"]
        return (
            "Here is what I found across NovaMart's **Returns**, **Shipping**, and **Warranty** Knowledge Bases:\n\n"
            "- **Return Window:** 30 days (Standard) | **60 days (Premium)**\n"
            "- **Shipping:** Free Standard over $50 | **Free Expedited Shipping for Premium members**\n"
            "- **Electronics Warranty:** 2 years (Standard) | **3 years automatic for Premium members**\n"
            "- **How to Qualify for Premium:** Spend $500+ OR place 20+ orders in a calendar year.\n\n"
            f"<details><summary>Retrieved Knowledge Base Passages</summary>\n\n```\n{ctx[:900]}\n```\n</details>"
        )

    if "inventory_agent" in state:
        order = state["inventory_agent"].get("target_order")
        cust = state["inventory_agent"].get("customer") or {}
        if order:
            return (
                f"Here are the details for your order **`{order['order_id']}`**:\n\n"
                f"- **Product:** {order['product_name']}\n"
                f"- **Status:** {order['status'].capitalize()}\n"
                f"- **Order Date:** {order['order_date']} ({order['days_ago']} days ago)\n"
                f"- **Price:** ${order['price']:.2f}\n"
                f"- **Tracking Number:** `{order['tracking_number']}`\n"
                f"- **Account Tier:** {cust.get('tier', 'Standard')}"
            )

    return "Welcome to NovaMart Support! Ask me about an order, a return/refund request, or our shipping & warranty policies."
