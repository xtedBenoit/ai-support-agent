"""
gemini_orchestrator.py
======================
Live Multi-Agent Orchestration Engine using Google Gemini API (Adapter Pattern).
Mirrors the 5-agent AWS Bedrock AgentCore architecture from `src/agent_orchestrator.py`:

  1. NovaMart-Orchestrator  (temp 0.0) -> Intent classification & routing plan (multi-turn aware)
  2. InventoryAgent         (temp 0.1) -> SQLite/DynamoDB order & customer lookup
  3. RefundAgent            (temp 0.1) -> Return eligibility evaluation & return finalization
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
GEMINI_FALLBACK_MODELS = [GEMINI_MODEL_DEFAULT, "gemini-2.0-flash"]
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
    """Call Google Gemini REST API with automatic model fallback."""
    key = (api_key or os.getenv("GEMINI_API_KEY", "")).strip()
    if not key:
        return None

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

    tried = set()
    for model_name in GEMINI_FALLBACK_MODELS:
        if model_name in tried:
            continue
        tried.add(model_name)
        url = GEMINI_API_URL.format(model=model_name)
        try:
            with httpx.Client(timeout=20.0) as client:
                resp = client.post(url, params={"key": key}, json=payload)
                if resp.status_code != 200:
                    continue
                data = resp.json()
                candidates = data.get("candidates", [])
                if not candidates:
                    continue
                parts = candidates[0].get("content", {}).get("parts", [])
                text = "".join(p.get("text", "") for p in parts).strip()
                if text:
                    return text
        except Exception:
            continue
    return None


def _heuristic_route(query: str, prev_state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Deterministic fallback router mirroring the Orchestrator's 6 routing rules + multi-turn memory."""
    q = query.lower()
    order_match = re.search(r"ord-\d+", q, re.IGNORECASE)
    order_id = order_match.group(0).upper() if order_match else None

    # Small talk / greetings / affection / gratitude -> direct to CommunicationAgent (zero wasted KB calls)
    small_talk_patterns = (
        r"^(hi|hello|hey|bonjour|salut|bonsoir|coucou|yo)[\s!.,?]*$",
        r"\b(i love you|love you|je t'aime|thank you|thanks|merci|awesome|great job|good bot|who are you|qui es[- ]tu|how are you|ça va)\b",
    )
    if any(re.search(p, q) for p in small_talk_patterns) and not order_id:
        return {"intent": "small_talk_greeting", "route": ["CommunicationAgent"], "order_id": None}

    # Human escalation / damaged / lost / angry customer -> EscalationAgent (real ticket creation)
    escalation_keywords = (
        "human", "humain", "agent", "manager", "supervisor", "conseiller",
        "damaged", "broken", "defective", "cassé", "endommagé", "défectueux",
        "lost package", "stolen", "colis perdu", "volé", "never arrived", "jamais reçu",
        "complaint", "plainte", "scam", "arnaque", "unacceptable", "inacceptable",
    )
    if any(k in q for k in escalation_keywords):
        route = ["InventoryAgent", "EscalationAgent", "CommunicationAgent"] if order_id else ["EscalationAgent", "CommunicationAgent"]
        return {"intent": "human_escalation", "route": route, "order_id": order_id}

    # Multi-turn follow-up: if the previous turn asked the customer for their return reason
    pending_refund = (prev_state or {}).get("refund_agent")
    if (
        pending_refund
        and pending_refund.get("awaiting_reason")
        and not order_id
        and not any(k in q for k in ("policy", "politique", "warranty", "garantie", "shipping", "livraison", "discount", "calcul"))
    ):
        return {
            "intent": "return_reason_confirmation",
            "route": ["RefundAgent", "CommunicationAgent"],
            "order_id": pending_refund.get("order_id"),
        }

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
        route = ["CommunicationAgent"]
        intent = "out_of_scope"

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
    session_id: Optional[str] = None,
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Execute the complete end-to-end NovaMart Multi-Agent workflow with multi-turn session memory.
    """
    session_id = (session_id or "").strip() or uuid.uuid4().hex[:8]
    tracer = TraceCollector(session_id=session_id, customer_id=customer_id)
    effective_key = (api_key or os.getenv("GEMINI_API_KEY", "")).strip()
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

    # Load existing multi-turn session state & history (AgentCore Memory parity)
    existing_state = database.read_workflow_state(session_id)
    history = database.get_session_messages(session_id, limit=6)
    database.append_session_message(session_id, "user", sanitized_query)

    # ── STEP 1: Orchestrator Agent (Multi-turn Intent & Routing Plan) ───────
    t_orch = time.perf_counter()
    if existing_state and existing_state.get("customer_id") == customer_id:
        current_version = existing_state.get("version", 0)
        state_transition_label = f"v{current_version} (resumed session)"
    else:
        existing_state = database.init_workflow_state(session_id, customer_id, sanitized_query)
        current_version = 0
        state_transition_label = "v0 (init)"

    orch_plan = None
    if effective_key:
        history_text = "\n".join(f"{m['role'].upper()}: {m['content'][:220]}" for m in history)
        pending_note = ""
        if existing_state.get("refund_agent", {}).get("awaiting_reason"):
            pending_note = (
                f"\nIMPORTANT: The previous turn confirmed return eligibility for order "
                f"{existing_state['refund_agent'].get('order_id')} and asked the customer for their return reason. "
                f"If the customer is now giving a reason (even 'changed mind' / 'don't want it anymore'), "
                f"route with intent 'return_reason_confirmation' to ['RefundAgent', 'CommunicationAgent']."
            )

        orch_raw = _call_gemini(
            system_prompt=(
                "You are NovaMart-Orchestrator (temp=0.0). Classify the customer request and output STRICT JSON:\n"
                '{"intent": "small_talk_greeting|out_of_scope|human_escalation|return_refund_request|return_reason_confirmation|order_status_inquiry|policy_inquiry|price_calculation", '
                '"route": ["InventoryAgent"?, "RefundAgent"?, "PolicyAgent"?, "EscalationAgent"?, "Calculator"?, "CommunicationAgent"], '
                '"order_id": "ORD-XXXXX" or null}\n'
                "Rules:\n"
                "1. Greetings, gratitude, compliments, small talk ('hello', 'thanks', 'I love you') -> intent 'small_talk_greeting', route ['CommunicationAgent'] ONLY (do NOT query KBs).\n"
                "2. Unrelated/off-topic messages -> intent 'out_of_scope', route ['CommunicationAgent'] ONLY.\n"
                "3. Requests for a human agent, damaged/lost items, or angry complaints -> intent 'human_escalation', route ['EscalationAgent', 'CommunicationAgent'] (include 'InventoryAgent' first if order_id present).\n"
                "4. New return/refund requests -> InventoryAgent -> RefundAgent -> CommunicationAgent.\n"
                "5. Follow-up providing a return reason -> intent 'return_reason_confirmation', route ['RefundAgent', 'CommunicationAgent'].\n"
                "6. Order lookups -> InventoryAgent -> CommunicationAgent.\n"
                "7. Policy/warranty/shipping/tier questions -> PolicyAgent -> CommunicationAgent.\n"
                "8. Price/discount calculations -> Calculator -> CommunicationAgent.\n"
                "Always end with CommunicationAgent." + pending_note
            ),
            user_prompt=(
                f"Recent conversation:\n{history_text or '(none)'}\n\n"
                f"Current message [Customer: {customer_id}]: {sanitized_query}"
            ),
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
        orch_plan = _heuristic_route(sanitized_query, existing_state)

    route_steps: List[str] = orch_plan["route"]
    order_id = orch_plan.get("order_id")
    intent = orch_plan.get("intent", "general_support")

    tracer.add_span(
        node="NovaMart-Orchestrator",
        parent="BedrockGuardrail",
        role="Intent Classification & Multi-Agent Routing",
        model=model_label,
        duration_ms=(time.perf_counter() - t_orch) * 1000,
        status="OK",
        summary=f"Intent: {intent} -> {' → '.join(route_steps)}",
        state_transition=state_transition_label,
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
        prev_refund = state_snapshot.get("refund_agent", {})
        customer = inv_ctx.get("customer") or database.get_customer(customer_id)
        order = inv_ctx.get("target_order") or (
            database.get_order(prev_refund["order_id"]) if prev_refund.get("order_id") else None
        )

        tier = customer["tier"] if customer else "Standard"
        window_days = 60 if tier == "Premium" else 30

        # Multi-turn Step B: Customer just supplied their return reason (including "changed mind")
        if intent == "return_reason_confirmation" and prev_refund.get("eligible") and order:
            return_ref = f"RET-{uuid.uuid4().hex[:6].upper()}"
            decision = {
                **prev_refund,
                "status": "RETURN_PROCESSED",
                "awaiting_reason": False,
                "return_reason": sanitized_query,
                "return_reference": return_ref,
                "prepaid_label_url": f"https://novamart.example.com/returns/label/{return_ref}.pdf",
                "refund_eta": "5-7 business days after carrier drop-off",
            }
            ref_summary = f"PROCESSED ({return_ref}) — Reason recorded: changed mind / customer request"
        elif not order:
            decision = {
                "eligible": False,
                "awaiting_reason": False,
                "reason": "No matching order found for this customer.",
                "tier": tier,
                "return_window_days": window_days,
            }
            ref_summary = "INELIGIBLE (order not found)"
        elif order["status"] == "cancelled":
            decision = {
                "eligible": False,
                "awaiting_reason": False,
                "reason": f"Order {order['order_id']} is already cancelled.",
                "tier": tier,
                "return_window_days": window_days,
                "order_id": order["order_id"],
            }
            ref_summary = "INELIGIBLE (order cancelled)"
        elif order["days_ago"] <= window_days:
            decision = {
                "eligible": True,
                "awaiting_reason": True,
                "status": "ELIGIBLE_AWAITING_REASON",
                "reason": (
                    f"Eligible! Order {order['order_id']} ({order['product_name']}) was placed "
                    f"{order['days_ago']} days ago, within the {window_days}-day {tier} return window."
                ),
                "tier": tier,
                "return_window_days": window_days,
                "days_elapsed": order["days_ago"],
                "refund_amount": order["price"],
                "order_id": order["order_id"],
                "product_name": order["product_name"],
            }
            ref_summary = f"ELIGIBLE ({tier}, {window_days}d window) — awaiting return reason"
        else:
            decision = {
                "eligible": False,
                "awaiting_reason": False,
                "reason": (
                    f"Not eligible: Order {order['order_id']} was placed {order['days_ago']} days ago, "
                    f"exceeding the {window_days}-day {tier} return window."
                ),
                "tier": tier,
                "return_window_days": window_days,
                "days_elapsed": order["days_ago"],
                "order_id": order["order_id"],
            }
            ref_summary = f"INELIGIBLE ({order['days_ago']}d > {window_days}d window)"

        database.update_workflow_state_optimistic(
            session_id, "refund_agent", decision, expected_version=current_version
        )
        v_prev = current_version
        current_version += 1

        tracer.add_span(
            node="RefundAgent",
            parent="NovaMart-Orchestrator",
            role="Return Eligibility & Processing",
            model=model_label,
            duration_ms=(time.perf_counter() - t_ref) * 1000,
            status="OK",
            summary=ref_summary,
            state_transition=f"v{v_prev} → v{current_version}",
        )

    # ── STEP 4: PolicyAgent (Parallel Multi-Agent RAG across 3 KBs) ─────────
    if "PolicyAgent" in route_steps:
        t_pol = time.perf_counter()
        rag_res = rag_engine.search_all_policies_parallel(sanitized_query)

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

    # ── STEP 4c: EscalationAgent (Human Handoff & Priority Ticket) ──────────
    if "EscalationAgent" in route_steps:
        t_esc = time.perf_counter()
        customer = database.get_customer(customer_id)
        tier = customer["tier"] if customer else "Standard"
        priority = "URGENT" if tier == "Premium" else "HIGH"
        sla_hours = 4 if tier == "Premium" else 24
        ticket_id = f"TKT-{uuid.uuid4().hex[:6].upper()}"
        ticket = database.create_support_ticket(
            ticket_id=ticket_id,
            session_id=session_id,
            customer_id=customer_id,
            priority=priority,
            category="HUMAN_HANDOFF",
            summary=sanitized_query[:300],
        )
        ticket["sla_hours"] = sla_hours
        ticket["tier"] = tier
        database.update_workflow_state_optimistic(
            session_id, "escalation_agent", ticket, expected_version=current_version
        )
        v_prev = current_version
        current_version += 1
        tracer.add_span(
            node="EscalationAgent",
            parent="NovaMart-Orchestrator",
            role="Human Handoff & SLA Ticketing",
            model=model_label,
            duration_ms=(time.perf_counter() - t_esc) * 1000,
            status="OK",
            summary=f"Created ticket {ticket_id} (Priority: {priority}, SLA: {sla_hours}h)",
            state_transition=f"v{v_prev} → v{current_version}",
        )

    # ── STEP 5: CommunicationAgent (Final Customer-Facing Synthesis) ────────
    t_comm = time.perf_counter()
    full_state = database.read_workflow_state(session_id) or {}
    final_response = None

    if effective_key:
        history_text = "\n".join(f"{m['role'].upper()}: {m['content'][:220]}" for m in history)
        final_response = _call_gemini(
            system_prompt=(
                "You are NovaMart's Communication Agent. Compose a warm, clear, accurate, "
                "and concise customer support response based ONLY on the verified workflow state below. "
                "Respond in the same language as the customer's question (English or French). "
                "Note: NovaMart allows no-questions-asked returns ('changed mind') within the return window "
                "as long as electronics are in original packaging with accessories. "
                "Never expose internal database names, agent names, raw HTML tags, or raw JSON."
            ),
            user_prompt=(
                f"Conversation history:\n{history_text or '(none)'}\n\n"
                f"Latest Customer Message: {sanitized_query}\n\n"
                f"Verified Workflow State:\n{json.dumps(full_state, indent=2)}"
            ),
            temperature=0.3,
            api_key=effective_key,
        )

    if not final_response:
        final_response = _fallback_synthesize(intent, full_state)

    final_response = guardrail.sanitize_output(final_response)

    database.update_workflow_state_optimistic(
        session_id, "communication_agent", final_response, expected_version=current_version
    )
    database.append_session_message(session_id, "assistant", final_response)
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


def _fallback_synthesize(intent: str, state: Dict[str, Any]) -> str:
    """Grounded deterministic response when running without a Gemini API key."""
    if intent == "small_talk_greeting":
        return (
            "That's very kind of you — glad to be helpful! 😊\n\n"
            "I'm NovaMart's AI Support Assistant. Whenever you need help with an **order status**, "
            "a **return/refund**, **shipping & warranty policies**, or connecting with a **human specialist**, just let me know!"
        )

    if intent == "out_of_scope":
        return (
            "I appreciate you reaching out! I'm specifically trained to assist with **NovaMart customer support** "
            "(order tracking, returns & refunds, shipping/warranty policies, and price estimates).\n\n"
            "Could you let me know how I can help with your NovaMart order or account?"
        )

    if intent == "human_escalation" and "escalation_agent" in state:
        tkt = state["escalation_agent"]
        return (
            f"I understand this needs direct attention from a specialist. I have escalated your case and created a priority support ticket:\n\n"
            f"- **Ticket ID:** `{tkt['ticket_id']}`\n"
            f"- **Priority:** **{tkt['priority']}** ({tkt.get('tier', 'Standard')} Tier)\n"
            f"- **Guaranteed Response SLA:** Within **{tkt.get('sla_hours', 24)} hours**\n"
            f"- **Status:** Open — full conversation context attached so you won't have to repeat yourself."
        )

    if intent == "return_reason_confirmation" and "refund_agent" in state:
        ref = state["refund_agent"]
        return (
            f"No problem at all — changing your mind is completely covered under NovaMart's return policy! "
            f"Your return has been **approved and initiated**.\n\n"
            f"- **Return Reference:** `{ref.get('return_reference')}`\n"
            f"- **Order:** `{ref.get('order_id')}` ({ref.get('product_name', 'Item')})\n"
            f"- **Recorded Reason:** Changed mind\n"
            f"- **Refund Amount:** **${ref.get('refund_amount', 0):.2f}** (original payment method within 5–7 business days after receipt)\n"
            f"- **Packaging Note:** Please return the item in its original packaging with all accessories included.\n\n"
            f"Your prepaid return shipping label is ready at `{ref.get('prepaid_label_url')}`."
        )

    if intent == "return_refund_request" and "refund_agent" in state:
        ref = state["refund_agent"]
        inv = state.get("inventory_agent", {})
        order = inv.get("target_order") or {}
        if ref.get("eligible"):
            return (
                f"Great news! Your return request for **{order.get('product_name', 'your item')}** "
                f"(Order `{order.get('order_id', 'N/A')}`) is **eligible for a full refund**.\n\n"
                f"- **Customer Tier:** {ref['tier']} ({ref['return_window_days']}-day return window)\n"
                f"- **Days Since Order:** {ref.get('days_elapsed')} days\n"
                f"- **Estimated Refund:** ${ref.get('refund_amount', 0):.2f} (processed in 5–7 business days)\n\n"
                f"**Next step:** Reply with your reason for returning the item (even simply *changed mind*) and we will issue your prepaid return label right away."
            )
        return (
            f"I reviewed your order `{ref.get('order_id', 'N/A')}` and unfortunately it is **not eligible** for a standard return.\n\n"
            f"- **Reason:** {ref['reason']}\n"
            f"- **Your Tier Policy:** {ref['tier']} customers have a {ref['return_window_days']}-day return window.\n\n"
            f"If the item arrived damaged or defective, please let us know so we can check warranty coverage!"
        )

    if intent == "price_calculation" and "calculator" in state:
        c = state["calculator"]
        return (
            f"Here is your price breakdown:\n\n"
            f"- **Subtotal:** {int(c['quantity']) if c['quantity'].is_integer() else c['quantity']} × ${c['unit_price']:.2f} = **${c['subtotal']:.2f}**\n"
            f"- **Discount ({c['discount_percent']:g}%):** -${c['discount_amount']:.2f}\n"
            f"- **Final Total:** **${c['final_total']:.2f}**"
        )

    if intent in ("policy_inquiry", "general_support") and "policy_agent" in state:
        return (
            "Here is what I retrieved in parallel across NovaMart's **Returns**, **Shipping**, and **Warranty** Knowledge Bases:\n\n"
            "- **Return Window:** 30 days (Standard) | **60 days (Premium)** — includes change-of-mind returns in original packaging.\n"
            "- **Shipping:** Free Standard over $50 | **Free Expedited Shipping (2–3 days) for Premium members**.\n"
            "- **Electronics Warranty:** 2 years (Standard) | **3 years automatic for Premium members**.\n"
            "- **Premium Qualification:** Spend $500+ OR place 20+ orders in a calendar year.\n\n"
            "*(Sources: `policies/returns/return_policy.txt`, `policies/shipping/shipping_policy.txt`, `policies/warranty/warranty_policy.txt`)*"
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
