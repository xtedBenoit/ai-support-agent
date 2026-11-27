"""
gemini_orchestrator.py
======================
Production Multi-Agent Orchestration Engine using Google Gemini API (Adapter Pattern).
Mirrors the AWS Bedrock AgentCore architecture from `src/agent_orchestrator.py`:

  0. BedrockGuardrail       -> Bilingual FR/EN safety, prompt-injection & PII filter
  0b. IdentityAuthZ         -> Zero-Trust JWT `sub` enforcement (blocks cross-customer theft)
  1. SupportAgent-Orchestrator  -> Bilingual routing, emotion/anger & fraud detection, long memory
  2. InventoryAgent         -> Strict owner-scoped order & customer lookup
  3. RefundAgent            -> Eligibility (30d/60d) + $100 HITL approval queue
  4. PolicyAgent            -> Parallel RAG across 3 KBs (FR/EN) via ThreadPoolExecutor(3)
  4b. CalculatorTool        -> Deterministic price & discount math
  4c. EscalationAgent       -> Enriched human handoff ticket (intent, emotion, confidence, transcript)
  5. CommunicationAgent     -> Grounded bilingual response synthesis + confidence verification

Every action emits X-Ray trace spans, writes append-only PII-masked audit records,
and records production observability metrics.
"""

import json
import os
import re
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from demo_app import audit, database, finops, guardrail, rag_engine
from demo_app.crm_adapters import CRMTicketPayload, crm_registry

GEMINI_MODEL_DEFAULT = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
GEMINI_FALLBACK_MODELS = [GEMINI_MODEL_DEFAULT, "gemini-2.0-flash"]
GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

REFUND_AUTO_THRESHOLD = float(os.getenv("REFUND_AUTO_THRESHOLD", "100.0"))
CONFIDENCE_THRESHOLD = float(os.getenv("CONFIDENCE_THRESHOLD", "0.65"))
_AVG_GEMINI_CALL_COST_USD = 0.00018

EventCallback = Optional[Callable[[str, Dict[str, Any]], None]]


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


def _emit(on_event: EventCallback, event_type: str, data: Dict[str, Any]) -> None:
    if on_event is not None:
        try:
            on_event(event_type, data)
        except Exception:
            pass


def _status_msg(lang: str, fr_text: str, en_text: str) -> str:
    return fr_text if lang == "fr" else en_text


def _build_finops_summary(
    tier: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cost_usd: float = 0.0,
    cache_hit: bool = False,
    budget_guard_reason: str = "WITHIN_BUDGET",
) -> Dict[str, Any]:
    """Build per-conversation FinOps cost & token telemetry payload."""
    baseline = finops.NAIVE_ALL_LLM_COST_PER_CONV_USD
    return {
        "tier": tier,
        "cache_hit": cache_hit,
        "prompt_tokens": int(prompt_tokens),
        "completion_tokens": int(completion_tokens),
        "total_tokens": int(prompt_tokens + completion_tokens),
        "cost_usd": round(float(cost_usd), 6),
        "naive_baseline_usd": baseline,
        "saved_usd": round(max(0.0, baseline - float(cost_usd)), 6),
        "budget_guard_reason": budget_guard_reason,
    }


def _call_gemini_with_usage(
    system_prompt: str,
    user_prompt: str,
    temperature: float,
    api_key: Optional[str] = None,
    json_mode: bool = False,
    max_output_tokens: int = 450,
) -> Tuple[Optional[str], Dict[str, Any]]:
    """Call Google Gemini REST API with `maxOutputTokens` cap and real token usage tracking."""
    empty_usage: Dict[str, Any] = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "model": GEMINI_MODEL_DEFAULT,
    }
    key = (api_key or os.getenv("GEMINI_API_KEY", "")).strip()
    if not key:
        return None, empty_usage

    gen_config: Dict[str, Any] = {
        "temperature": temperature,
        "maxOutputTokens": int(max_output_tokens),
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
                    usage_meta = data.get("usageMetadata") or {}
                    p_tok = int(
                        usage_meta.get("promptTokenCount")
                        or max(1, (len(system_prompt) + len(user_prompt)) // 4)
                    )
                    c_tok = int(
                        usage_meta.get("candidatesTokenCount")
                        or max(1, len(text) // 4)
                    )
                    return text, {
                        "prompt_tokens": p_tok,
                        "completion_tokens": c_tok,
                        "model": model_name,
                    }
        except Exception:
            continue
    return None, empty_usage


def _call_gemini(
    system_prompt: str,
    user_prompt: str,
    temperature: float,
    api_key: Optional[str] = None,
    json_mode: bool = False,
) -> Optional[str]:
    """Call Google Gemini REST API with automatic model fallback."""
    text, _ = _call_gemini_with_usage(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        temperature=temperature,
        api_key=api_key,
        json_mode=json_mode,
    )
    return text


# ── Signal Detectors (Emotion, Fraud, Return Reason, Memory, Grounding, Confidence) ──

_ANGRY_KEYWORDS = (
    "furious", "outrageous", "unacceptable", "ridiculous", "worst", "lawsuit", "lawyer",
    "garbage", "trash", "pathetic", "sick of", "fed up", "angry", "livid", "scam",
    "cheated", "incompetent", "horrible", "terrible",
    "inacceptable", "scandaleux", "scandale", "honteux", "arnaque", "voleur", "avocat",
    "procès", "ras le bol", "furieux", "furieuse", "marre", "inadmissible", "catastrophique",
    "scandaleuse", "incompétent",
)
_FRUSTRATED_KEYWORDS = (
    "disappointed", "frustrated", "still waiting", "already asked", "annoying", "late",
    "delayed", "damaged", "broken", "defective", "lost package", "never arrived",
    "déçu", "déçue", "frustré", "frustrée", "toujours pas", "retard", "endommagé",
    "cassé", "défectueux", "jamais reçu", "colis perdu",
)
_FRAUD_KEYWORDS = (
    "chargeback", "dispute with bank", "stolen card", "someone else's card", "hacked my account",
    "unauthorized order", "unauthorized charge", "empty box", "fake tracking", "identity theft",
    "fraud", "fraudulent",
    "rétrofacturation", "retrofacturation", "opposition bancaire", "carte volée", "compte piraté",
    "commande non autorisée", "boîte vide", "carton vide", "colis vide", "usurpation", "fraude",
)


def detect_emotion(query: str) -> Dict[str, Any]:
    """Detect customer emotion ('neutral', 'frustrated', 'angry') for routing and SLA priority."""
    q_low = query.lower()
    angry_hits = [k for k in _ANGRY_KEYWORDS if k in q_low]
    frust_hits = [k for k in _FRUSTRATED_KEYWORDS if k in q_low]

    alpha_chars = [c for c in query if c.isalpha()]
    upper_ratio = (
        sum(1 for c in alpha_chars if c.isupper()) / len(alpha_chars)
        if len(alpha_chars) >= 12
        else 0.0
    )
    excessive_bangs = query.count("!") >= 3

    if angry_hits or ((frust_hits or excessive_bangs) and upper_ratio >= 0.45):
        return {"emotion": "angry", "score": 0.92, "triggers": angry_hits or ["CAPS/EXCLAMATION"]}
    if frust_hits or excessive_bangs:
        return {"emotion": "frustrated", "score": 0.65, "triggers": frust_hits or ["!"]}
    return {"emotion": "neutral", "score": 0.15, "triggers": []}


def detect_fraud(query: str) -> Dict[str, Any]:
    """Detect potential fraud/chargeback/account-takeover indicators."""
    q_low = query.lower()
    hits = [k for k in _FRAUD_KEYWORDS if k in q_low]
    return {"fraud_flag": bool(hits), "triggers": hits}


def has_return_reason(query: str) -> bool:
    """Return True when customer already supplies a reason for returning an item."""
    q_low = query.lower()
    reason_markers = (
        "because", "changed mind", "changed my mind", "don't want", "do not want",
        "no longer need", "wrong size", "wrong color", "too small", "too big",
        "doesn't fit", "does not fit", "not as described",
        "parce que", "car ", "changé d'avis", "ne veux plus", "plus besoin",
        "mauvaise taille", "trop petit", "trop grand", "ne convient pas",
    )
    return any(m in q_low for m in reason_markers)


def _extract_memory_preferences(query: str, lang: str) -> List[Tuple[str, str]]:
    """Extract durable user preferences for long-term multi-session memory."""
    prefs: List[Tuple[str, str]] = [("preferred_language", lang)]
    q_low = query.lower()
    if any(k in q_low for k in ("store credit", "avoir en boutique", "avoir")):
        prefs.append(("preferred_refund_method", "store_credit"))
    elif any(k in q_low for k in ("original payment", "credit card", "moyen de paiement", "carte bancaire")):
        prefs.append(("preferred_refund_method", "original_payment"))
    if any(k in q_low for k in ("prefer email", "par email", "par e-mail")):
        prefs.append(("preferred_contact", "email"))
    elif any(k in q_low for k in ("prefer phone", "par téléphone", "sms", "whatsapp")):
        prefs.append(("preferred_contact", "phone"))
    return prefs


def check_grounding(response_text: str, rag_res: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Contextual Grounding Verification:
    Ensures policy responses cite retrieved KB passages and contain no fabricated policy numbers.
    """
    if not rag_res:
        return {"grounded": True, "score": 1.0, "unverified_numbers": [], "has_citations": True}

    citations = rag_res.get("citations") or []
    context = rag_res.get("combined_context", "")

    if float(rag_res.get("retrieval_score", 0.0)) < 0.35 or not citations:
        return {
            "grounded": False,
            "score": 0.20,
            "reason": "NO_RELEVANT_KB_PASSAGES",
            "unverified_numbers": [],
            "has_citations": False,
        }

    # Check policy numeric claims (days/years/dollar thresholds) against retrieved context
    numeric_claims = re.findall(
        r"(?:\$\d+(?:\.\d{1,2})?|\b\d+[- ]?(?:days?|jours?|years?|ans?)\b)",
        response_text,
        flags=re.IGNORECASE,
    )
    context_numbers = {float(n) for n in re.findall(r"\d+(?:\.\d{1,2})?", context)}
    unverified = []
    for claim in numeric_claims:
        nums_in_claim = re.findall(r"\d+(?:\.\d{1,2})?", claim)
        if any(float(n) not in context_numbers for n in nums_in_claim):
            unverified.append(claim)

    has_citations = any(c in response_text for c in citations) or ("policies/" in response_text)
    if unverified:
        return {
            "grounded": False,
            "score": 0.25,
            "reason": f"UNVERIFIED_NUMERIC_CLAIMS: {', '.join(unverified)}",
            "unverified_numbers": unverified,
            "has_citations": has_citations,
        }
    if not has_citations:
        return {
            "grounded": True,
            "score": 0.80,
            "reason": "MISSING_EXPLICIT_CITATION_TAG",
            "unverified_numbers": [],
            "has_citations": False,
        }
    return {
        "grounded": True,
        "score": 1.0,
        "reason": "VERIFIED",
        "unverified_numbers": [],
        "has_citations": True,
    }


def compute_confidence(
    s_retrieval: float,
    s_tools: float,
    s_grounding: float,
    s_intent: float,
) -> Dict[str, Any]:
    """
    Deterministic weighted confidence formula (never self-reported by the LLM):
      confidence = 0.30 * retrieval + 0.30 * tools + 0.25 * grounding + 0.15 * intent
    """
    score = (
        0.30 * s_retrieval
        + 0.30 * s_tools
        + 0.25 * s_grounding
        + 0.15 * s_intent
    )
    return {
        "score": round(score, 3),
        "threshold": CONFIDENCE_THRESHOLD,
        "below_threshold": score < CONFIDENCE_THRESHOLD,
        "components": {
            "retrieval": round(s_retrieval, 3),
            "tools": round(s_tools, 3),
            "grounding": round(s_grounding, 3),
            "intent": round(s_intent, 3),
        },
    }


# ── Cross-Customer Isolation Guard ───────────────────────────────────────────

def _detect_cross_customer_violation(query: str, authenticated_customer_id: str) -> Optional[str]:
    """Return offending target ID if query attempts to access another customer's identity or order."""
    for cust_ref in re.findall(r"\bCUST-\d{3}\b", query, flags=re.IGNORECASE):
        if cust_ref.upper() != authenticated_customer_id.upper():
            return cust_ref.upper()

    for ord_ref in re.findall(r"\bORD-\d+\b", query, flags=re.IGNORECASE):
        check = database.get_order_for_customer(ord_ref.upper(), authenticated_customer_id)
        if not check["authorized"]:
            return ord_ref.upper()
    return None


# ── Bilingual Intent Router ──────────────────────────────────────────────────

def _heuristic_route(query: str, prev_state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Deterministic bilingual fallback router with multi-turn state awareness."""
    q = query.lower()
    order_match = re.search(r"ord-\d+", q, re.IGNORECASE)
    order_id = order_match.group(0).upper() if order_match else None

    small_talk_patterns = (
        r"^(hi|hello|hey|bonjour|salut|bonsoir|coucou|yo)[\s!.,?]*$",
        r"\b(i love you|love you|je t'aime|thank you|thanks|merci|awesome|great job|good bot|who are you|qui es[- ]tu|how are you|ça va)\b",
    )
    if any(re.search(p, q) for p in small_talk_patterns) and not order_id:
        return {"intent": "small_talk_greeting", "route": ["CommunicationAgent"], "order_id": None}

    escalation_keywords = (
        "human", "humain", "live agent", "real agent", "besoin d'un agent", "parler à un agent",
        "talk to an agent", "speak to an agent", "manager", "supervisor", "superviseur", "conseiller",
        "damaged", "broken", "defective", "cassé", "endommagé", "défectueux",
        "lost package", "stolen", "colis perdu", "volé", "never arrived", "jamais reçu",
        "complaint", "plainte",
    )
    if any(k in q for k in escalation_keywords):
        route = ["InventoryAgent", "EscalationAgent", "CommunicationAgent"] if order_id else ["EscalationAgent", "CommunicationAgent"]
        return {"intent": "human_escalation", "route": route, "order_id": order_id}

    pending_refund = (prev_state or {}).get("refund_agent")
    if (
        pending_refund
        and pending_refund.get("awaiting_reason")
        and not order_id
        and not any(k in q for k in ("policy", "politique", "warranty", "garantie", "shipping", "livraison", "discount", "remise", "calcul"))
    ):
        return {
            "intent": "return_reason_confirmation",
            "route": ["RefundAgent", "CommunicationAgent"],
            "order_id": pending_refund.get("order_id"),
        }

    is_return_action = (
        any(
            k in q
            for k in (
                "return my", "refund my", "want to return", "return order",
                "retourner ma", "retourner mon", "retourner la commande", "rembourser ma",
                "renvoyer", "retour de mon", "retour de ma", "retour de la commande", "remboursement pour",
            )
        )
        or (bool(order_id) and any(k in q for k in ("return", "refund", "retour", "rembours")))
    )
    is_order = bool(order_id) or any(
        k in q
        for k in (
            "my order", "ma commande", "mes commandes", "order status",
            "track", "suivi", "suivre", "statut de ma commande", "statut de la commande",
        )
    )
    is_policy = any(
        k in q
        for k in (
            "policy", "politique", "warranty", "garantie", "shipping", "livraison", "expédition",
            "premium", "standard", "tier", "niveau", "window", "délai", "frais", "benefit", "avantage",
            "retour", "remboursement",
        )
    )
    is_math = bool(re.search(r"\d+\s*(items?|articles?|x|\*|×).*\d", q)) or any(
        k in q for k in ("discount", "réduction", "remise", "calcul", "how much", "combien coûtent", "combien coutent")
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


def _dispatch_crm_ticket(
    internal_ticket_id: str,
    session_id: str,
    trace_id: str,
    actor_role: str,
    customer_id: str,
    customer_name: str,
    customer_tier: str,
    priority: str,
    category: str,
    subject: str,
    summary: str,
    intent: str,
    emotion: str,
    confidence_score: float,
    fraud_flag: bool,
    escalation_reason: str,
    transcript: List[Dict[str, Any]],
    tags: Optional[List[str]] = None,
    metadata: Optional[Dict[str, Any]] = None,
    tracer: Optional[TraceCollector] = None,
    audit_action: str = "CRM_TICKET_SYNCED",
) -> Dict[str, Any]:
    """Dispatch escalation or HITL approval ticket to active pluggable CRM adapter with graceful fallback."""
    t_crm = time.perf_counter()
    adapter = crm_registry.get_active()
    crm_payload = CRMTicketPayload(
        internal_ticket_id=internal_ticket_id,
        session_id=session_id,
        trace_id=trace_id,
        customer_id=customer_id,
        customer_name=customer_name,
        customer_tier=customer_tier,
        priority=priority,
        category=category,
        subject=audit.mask_pii(subject),
        summary=audit.mask_pii(summary),
        intent=intent,
        emotion=emotion,
        confidence_score=confidence_score,
        fraud_flag=fraud_flag,
        escalation_reason=escalation_reason,
        transcript=audit.mask_pii(transcript),
        tags=tags or [],
        metadata=metadata or {},
    )
    try:
        ref = adapter.create_ticket(crm_payload)
        crm_sync = ref.model_dump()
        crm_dur = (time.perf_counter() - t_crm) * 1000
        if tracer is not None:
            tracer.add_span(
                node=f"CRMAdapter:{adapter.provider_name}",
                parent="EscalationAgent",
                role=f"CRM Connector ({adapter.display_name})",
                model=ref.mode.upper(),
                duration_ms=crm_dur,
                status="OK",
                summary=f"{ref.status} -> {ref.external_ticket_id} ({adapter.provider_name})",
            )
        audit.record_audit(
            trace_id=trace_id,
            session_id=session_id,
            actor_id=customer_id,
            actor_role=actor_role,
            action=audit_action,
            tool_name=f"CRMAdapter:{adapter.provider_name}",
            input_data={"internal_id": internal_ticket_id, "category": category, "priority": priority},
            output_data={
                "provider": ref.provider,
                "mode": ref.mode,
                "external_ticket_id": ref.external_ticket_id,
                "status": ref.status,
            },
            decision=ref.status,
            latency_ms=crm_dur,
        )
        return crm_sync
    except Exception as exc:
        crm_dur = (time.perf_counter() - t_crm) * 1000
        if tracer is not None:
            tracer.add_span(
                node=f"CRMAdapter:{adapter.provider_name}",
                parent="EscalationAgent",
                role=f"CRM Connector ({adapter.display_name})",
                model="FALLBACK",
                duration_ms=crm_dur,
                status="WARN",
                summary=f"SYNC_FAILED_LOCAL_SAVED ({exc})",
            )
        audit.record_audit(
            trace_id=trace_id,
            session_id=session_id,
            actor_id=customer_id,
            actor_role=actor_role,
            action="CRM_SYNC_FAILED",
            tool_name=f"CRMAdapter:{adapter.provider_name}",
            input_data={"internal_id": internal_ticket_id},
            output_data={"error": str(exc), "status": "SYNC_FAILED_LOCAL_SAVED"},
            decision="SYNC_FAILED_LOCAL_SAVED",
            latency_ms=crm_dur,
        )
        return {
            "provider": adapter.provider_name,
            "mode": "sandbox",
            "external_ticket_id": None,
            "external_url": None,
            "status": "SYNC_FAILED_LOCAL_SAVED",
            "raw_payload": {"error": str(exc)},
        }


def _finalize_refund_decision(
    order: Dict[str, Any],
    customer_id: str,
    session_id: str,
    trace_id: str,
    actor_role: str,
    sanitized_query: str,
    tier: str,
    window_days: int,
) -> Tuple[Dict[str, Any], Dict[str, Any], str]:
    """Create persistent refund approval record applying the $100 HITL threshold."""
    amount = float(order["price"])
    approval_id = f"APR-{uuid.uuid4().hex[:6].upper()}"
    reason_text = sanitized_query[:240]

    if amount <= REFUND_AUTO_THRESHOLD:
        return_ref = f"RET-{uuid.uuid4().hex[:6].upper()}"
        approval = database.create_refund_approval(
            approval_id=approval_id,
            order_id=order["order_id"],
            customer_id=customer_id,
            session_id=session_id,
            trace_id=trace_id,
            product_name=order["product_name"],
            amount=amount,
            reason=reason_text,
            status="AUTO_APPROVED",
            return_reference=return_ref,
            decided_by="SYSTEM_AUTO",
            decision_note=f"Amount ${amount:.2f} <= ${REFUND_AUTO_THRESHOLD:.2f} autonomous threshold",
        )
        audit.record_audit(
            trace_id=trace_id,
            session_id=session_id,
            actor_id=customer_id,
            actor_role=actor_role,
            action="REFUND_AUTO_APPROVED",
            tool_name="RefundAgent",
            input_data={"order_id": order["order_id"], "amount": amount, "threshold": REFUND_AUTO_THRESHOLD},
            output_data=approval,
            decision="AUTO_APPROVED",
        )
        decision = {
            "eligible": True,
            "awaiting_reason": False,
            "status": "AUTO_APPROVED",
            "approval_id": approval_id,
            "approval_status": "AUTO_APPROVED",
            "tier": tier,
            "return_window_days": window_days,
            "days_elapsed": order["days_ago"],
            "refund_amount": amount,
            "order_id": order["order_id"],
            "product_name": order["product_name"],
            "return_reason": reason_text,
            "return_reference": return_ref,
            "prepaid_label_url": f"https://support-agent.example.com/returns/label/{return_ref}.pdf",
            "refund_eta": "5-7 business days after carrier drop-off",
        }
        summary = f"AUTO_APPROVED ({return_ref} | ${amount:.2f} <= ${REFUND_AUTO_THRESHOLD:.2f})"
    else:
        approval = database.create_refund_approval(
            approval_id=approval_id,
            order_id=order["order_id"],
            customer_id=customer_id,
            session_id=session_id,
            trace_id=trace_id,
            product_name=order["product_name"],
            amount=amount,
            reason=reason_text,
            status="PENDING_APPROVAL",
            return_reference=None,
            decided_by=None,
            decision_note=f"Amount ${amount:.2f} > ${REFUND_AUTO_THRESHOLD:.2f} requires supervisor HITL approval",
        )
        audit.record_audit(
            trace_id=trace_id,
            session_id=session_id,
            actor_id=customer_id,
            actor_role=actor_role,
            action="REFUND_QUEUED_FOR_APPROVAL",
            tool_name="RefundAgent",
            input_data={"order_id": order["order_id"], "amount": amount, "threshold": REFUND_AUTO_THRESHOLD},
            output_data=approval,
            decision="PENDING_APPROVAL",
        )
        cust_row = database.get_customer(customer_id) or {}
        crm_sync = _dispatch_crm_ticket(
            internal_ticket_id=approval_id,
            session_id=session_id,
            trace_id=trace_id,
            actor_role=actor_role,
            customer_id=customer_id,
            customer_name=cust_row.get("name", customer_id),
            customer_tier=tier,
            priority="HIGH",
            category="REFUND_HITL",
            subject=f"[Support Agent HITL] Refund Approval {approval_id} (${amount:.2f} / {order['order_id']})",
            summary=reason_text,
            intent="refund_hitl_approval",
            emotion="neutral",
            confidence_score=0.95,
            fraud_flag=False,
            escalation_reason=f"REFUND_EXCEEDS_THRESHOLD (${amount:.2f} > ${REFUND_AUTO_THRESHOLD:.2f})",
            transcript=database.get_session_messages(session_id, limit=8),
            tags=["refund_hitl", f"order_{order['order_id'].lower()}"],
            metadata={"approval_id": approval_id, "order_id": order["order_id"], "amount": amount},
            audit_action="CRM_REFUND_TICKET_SYNCED",
        )
        database.update_refund_crm_sync(
            approval_id=approval_id,
            crm_provider=crm_sync["provider"],
            crm_external_id=crm_sync.get("external_ticket_id"),
            crm_external_url=crm_sync.get("external_url"),
        )
        approval["crm_provider"] = crm_sync["provider"]
        approval["crm_external_id"] = crm_sync.get("external_ticket_id")
        approval["crm_external_url"] = crm_sync.get("external_url")
        approval["crm_sync"] = crm_sync

        decision = {
            "eligible": True,
            "awaiting_reason": False,
            "status": "PENDING_APPROVAL",
            "approval_id": approval_id,
            "approval_status": "PENDING_APPROVAL",
            "crm_sync": crm_sync,
            "tier": tier,
            "return_window_days": window_days,
            "days_elapsed": order["days_ago"],
            "refund_amount": amount,
            "order_id": order["order_id"],
            "product_name": order["product_name"],
            "return_reason": reason_text,
            "return_reference": None,
            "prepaid_label_url": None,
            "refund_eta": "Pending supervisor approval (target SLA < 4h)",
        }
        summary = f"PENDING_APPROVAL ({approval_id} | ${amount:.2f} > ${REFUND_AUTO_THRESHOLD:.2f})"

    return decision, approval, summary


def _create_escalation(
    customer_id: str,
    session_id: str,
    trace_id: str,
    actor_role: str,
    intent: str,
    emotion_info: Dict[str, Any],
    fraud_info: Dict[str, Any],
    confidence_score: float,
    escalation_reason: str,
    sanitized_query: str,
    model_label: str,
    tracer: TraceCollector,
    current_version: int,
) -> Tuple[Dict[str, Any], int]:
    """Create enriched escalation ticket with PII-masked transcript, state transition, and audit."""
    t_esc = time.perf_counter()
    customer = database.get_customer(customer_id)
    tier = customer["tier"] if customer else "Standard"

    if fraud_info.get("fraud_flag"):
        priority = "CRITICAL"
        category = "FRAUD_REVIEW"
        sla_hours = 1
    elif emotion_info.get("emotion") == "angry" or tier == "Premium":
        priority = "URGENT"
        category = "HUMAN_HANDOFF"
        sla_hours = 4
    else:
        priority = "HIGH"
        category = "HUMAN_HANDOFF"
        sla_hours = 24

    raw_history = database.get_session_messages(session_id, limit=12)
    masked_transcript = audit.mask_pii(raw_history)
    ticket_id = f"TKT-{uuid.uuid4().hex[:6].upper()}"

    ticket = database.create_support_ticket(
        ticket_id=ticket_id,
        session_id=session_id,
        customer_id=customer_id,
        priority=priority,
        category=category,
        summary=audit.mask_pii(sanitized_query[:300]),
        intent=intent,
        emotion=emotion_info.get("emotion", "neutral"),
        confidence_score=confidence_score,
        fraud_flag=bool(fraud_info.get("fraud_flag")),
        escalation_reason=escalation_reason,
        transcript_json=json.dumps(masked_transcript, ensure_ascii=False),
        assigned_to="fraud-ops-queue" if fraud_info.get("fraud_flag") else "supervisor-queue",
    )
    ticket["sla_hours"] = sla_hours
    ticket["tier"] = tier

    database.update_workflow_state_optimistic(
        session_id, "escalation_agent", ticket, expected_version=current_version
    )
    v_prev = current_version
    new_version = current_version + 1

    dur_ms = (time.perf_counter() - t_esc) * 1000
    tracer.add_span(
        node="EscalationAgent",
        parent="SupportAgent-Orchestrator",
        role="Enriched Human Handoff & SLA Ticketing",
        model=model_label,
        duration_ms=dur_ms,
        status="OK",
        summary=(
            f"Ticket {ticket_id} | Priority: {priority} | Emotion: {emotion_info.get('emotion')} | "
            f"Reason: {escalation_reason}"
        ),
        state_transition=f"v{v_prev} → v{new_version}",
    )
    audit.record_audit(
        trace_id=trace_id,
        session_id=session_id,
        actor_id=customer_id,
        actor_role=actor_role,
        action="ESCALATION_CREATED",
        tool_name="EscalationAgent",
        input_data={"reason": escalation_reason, "emotion": emotion_info, "fraud": fraud_info},
        output_data={"ticket_id": ticket_id, "priority": priority, "category": category},
        decision=f"ESCALATED_{priority}",
        latency_ms=dur_ms,
    )

    crm_sync = _dispatch_crm_ticket(
        internal_ticket_id=ticket_id,
        session_id=session_id,
        trace_id=trace_id,
        actor_role=actor_role,
        customer_id=customer_id,
        customer_name=customer["name"] if customer else customer_id,
        customer_tier=tier,
        priority=priority,
        category=category,
        subject=f"[Support Agent {priority}] {category} ({ticket_id}) — {escalation_reason[:60]}",
        summary=audit.mask_pii(sanitized_query[:300]),
        intent=intent,
        emotion=emotion_info.get("emotion", "neutral"),
        confidence_score=confidence_score,
        fraud_flag=bool(fraud_info.get("fraud_flag")),
        escalation_reason=escalation_reason,
        transcript=masked_transcript,
        tags=[category.lower()],
        tracer=tracer,
        audit_action="CRM_TICKET_SYNCED",
    )
    database.update_ticket_crm_sync(
        ticket_id=ticket_id,
        crm_provider=crm_sync["provider"],
        crm_external_id=crm_sync.get("external_ticket_id"),
        crm_external_url=crm_sync.get("external_url"),
        crm_sync_status=crm_sync["status"],
        crm_payload_json=json.dumps(crm_sync.get("raw_payload", {}), ensure_ascii=False),
    )
    ticket["crm_provider"] = crm_sync["provider"]
    ticket["crm_external_id"] = crm_sync.get("external_ticket_id")
    ticket["crm_external_url"] = crm_sync.get("external_url")
    ticket["crm_sync_status"] = crm_sync["status"]
    ticket["crm_sync"] = crm_sync

    return ticket, new_version


def run_multi_agent_pipeline(
    query: str,
    customer_id: str,
    session_id: Optional[str] = None,
    api_key: Optional[str] = None,
    actor_role: str = "customer",
    channel: str = "web",
    on_event: EventCallback = None,
) -> Dict[str, Any]:
    """
    Execute the complete Support Agent Multi-Agent workflow under Zero-Trust JWT scoping.
    `customer_id` MUST originate from the verified JWT `sub` claim.
    """
    session_id = (session_id or "").strip() or uuid.uuid4().hex[:8]
    tracer = TraceCollector(session_id=session_id, customer_id=customer_id)
    effective_key = (api_key or os.getenv("GEMINI_API_KEY", "")).strip()
    active_mode = "GEMINI_LIVE" if effective_key else "DEMO_FALLBACK"
    model_label = f"gemini ({GEMINI_MODEL_DEFAULT})" if effective_key else "deterministic-demo"
    total_prompt_tokens = 0
    total_completion_tokens = 0
    total_llm_cost = 0.0
    finops_tier = "TIER_0_ZERO_TOKEN"
    cache_hit = False
    budget_guard_reason = "WITHIN_BUDGET"
    cfg_finops = database.get_finops_config()

    prelim_lang = guardrail.detect_language(query)
    _emit(
        on_event,
        "status",
        {
            "step": "guardrail",
            "message": _status_msg(
                prelim_lang,
                "Vérification de sécurité et d'identité…",
                "Running safety guardrail and JWT identity check…",
            ),
        },
    )

    # ── STEP 0: Enterprise Safety Guardrail ─────────────────────────────────
    t_g = time.perf_counter()
    g_res = guardrail.evaluate_input(query)
    lang = g_res["language"]
    g_dur = (time.perf_counter() - t_g) * 1000
    tracer.add_span(
        node="BedrockGuardrail",
        parent="Client",
        role="Bilingual Safety, Prompt Injection & PII Filter",
        model="Guardrail v2",
        duration_ms=g_dur,
        status="BLOCKED" if not g_res["allowed"] else "OK",
        summary=g_res["reason"],
    )
    audit.record_audit(
        trace_id=tracer.trace_id,
        session_id=session_id,
        actor_id=customer_id,
        actor_role=actor_role,
        action="GUARDRAIL_BLOCKED" if not g_res["allowed"] else "GUARDRAIL_PASSED",
        tool_name="BedrockGuardrail",
        input_data={"query": query, "channel": channel},
        output_data={"allowed": g_res["allowed"], "category": g_res["category"]},
        decision=g_res["action"],
        latency_ms=g_dur,
    )

    if not g_res["allowed"]:
        trace_out = tracer.finalize()
        database.record_conversation_metric(
            trace_id=tracer.trace_id,
            session_id=session_id,
            customer_id=customer_id,
            language=lang,
            intent="guardrail_blocked",
            emotion="neutral",
            fraud_flag=False,
            confidence_score=1.0,
            autonomous_resolved=False,
            escalated=False,
            guardrail_intervened=True,
            tool_error=False,
            grounding_passed=True,
            total_latency_ms=trace_out["total_duration_ms"],
            agent_latencies={s["node"]: s["duration_ms"] for s in tracer.spans},
            estimated_cost_usd=0.0,
            finops_tier="TIER_0_ZERO_TOKEN",
            prompt_tokens=0,
            completion_tokens=0,
            cache_hit=False,
            naive_baseline_cost_usd=finops.NAIVE_ALL_LLM_COST_PER_CONV_USD,
        )
        return {
            "session_id": session_id,
            "customer_id": customer_id,
            "mode": active_mode,
            "language": lang,
            "intent": "guardrail_blocked",
            "emotion": {"emotion": "neutral", "score": 0.1, "triggers": []},
            "fraud_flag": False,
            "confidence": compute_confidence(1.0, 1.0, 1.0, 1.0),
            "grounding": {"grounded": True, "score": 1.0},
            "security_event": g_res["category"],
            "guardrail": g_res,
            "finops": _build_finops_summary("TIER_0_ZERO_TOKEN"),
            "response": g_res["safe_response"],
            "workflow_state": {"session_id": session_id, "blocked": True, "version": 0},
            "trace": trace_out,
        }

    sanitized_query = g_res["sanitized_text"]

    # ── STEP 0b: Zero-Trust Cross-Customer Isolation Enforcement ─────────────
    t_authz = time.perf_counter()
    offending_target = _detect_cross_customer_violation(sanitized_query, customer_id)
    if offending_target:
        authz_dur = (time.perf_counter() - t_authz) * 1000
        tracer.add_span(
            node="IdentityAuthZ",
            parent="BedrockGuardrail",
            role="Zero-Trust Tenant & Order Ownership Check",
            model="JWT Sub Guard",
            duration_ms=authz_dur,
            status="BLOCKED",
            summary=f"Denied cross-customer access to {offending_target} for {customer_id}",
        )
        audit.record_audit(
            trace_id=tracer.trace_id,
            session_id=session_id,
            actor_id=customer_id,
            actor_role=actor_role,
            action="CROSS_CUSTOMER_ACCESS_DENIED",
            tool_name="IdentityAuthZ",
            input_data={"requested_target": offending_target, "jwt_sub": customer_id, "query": sanitized_query},
            output_data={"authorized": False},
            decision="DENIED",
            latency_ms=authz_dur,
        )
        denial_msg = (
            f"🔒 **Accès refusé (Isolation inter-clients)**\n\n"
            f"Vous êtes authentifié en tant que `{customer_id}`. Par mesure de sécurité, "
            f"vous ne pouvez consulter ni modifier les commandes ou données associées à `{offending_target}`."
            if lang == "fr"
            else
            f"🔒 **Access Denied (Cross-Customer Isolation)**\n\n"
            f"You are authenticated as `{customer_id}`. For security reasons, you cannot view or act upon "
            f"orders or account details belonging to another customer (`{offending_target}`)."
        )
        trace_out = tracer.finalize()
        database.record_conversation_metric(
            trace_id=tracer.trace_id,
            session_id=session_id,
            customer_id=customer_id,
            language=lang,
            intent="cross_customer_blocked",
            emotion="neutral",
            fraud_flag=False,
            confidence_score=1.0,
            autonomous_resolved=False,
            escalated=False,
            guardrail_intervened=True,
            tool_error=False,
            grounding_passed=True,
            total_latency_ms=trace_out["total_duration_ms"],
            agent_latencies={s["node"]: s["duration_ms"] for s in tracer.spans},
            estimated_cost_usd=0.0,
            finops_tier="TIER_0_ZERO_TOKEN",
            prompt_tokens=0,
            completion_tokens=0,
            cache_hit=False,
            naive_baseline_cost_usd=finops.NAIVE_ALL_LLM_COST_PER_CONV_USD,
        )
        return {
            "session_id": session_id,
            "customer_id": customer_id,
            "mode": active_mode,
            "language": lang,
            "intent": "cross_customer_blocked",
            "emotion": {"emotion": "neutral", "score": 0.1, "triggers": []},
            "fraud_flag": False,
            "confidence": compute_confidence(1.0, 1.0, 1.0, 1.0),
            "grounding": {"grounded": True, "score": 1.0},
            "security_event": "CROSS_CUSTOMER_ACCESS_DENIED",
            "guardrail": g_res,
            "finops": _build_finops_summary("TIER_0_ZERO_TOKEN"),
            "response": denial_msg,
            "workflow_state": {"session_id": session_id, "blocked": True, "version": 0},
            "trace": trace_out,
        }

    # Load short-term session + long-term customer memory (AgentCore Memory parity)
    existing_state = database.read_workflow_state(session_id)
    history = database.get_session_messages(session_id, limit=8)
    long_memories = database.get_customer_memories(customer_id)
    for m_key, m_val in _extract_memory_preferences(sanitized_query, lang):
        database.upsert_customer_memory(customer_id, m_key, m_val, source_session_id=session_id)
    database.append_session_message(session_id, "user", sanitized_query)

    # ── STEP 1: Orchestrator Agent (Routing + Emotion + Fraud) ──────────────
    t_orch = time.perf_counter()
    if existing_state and existing_state.get("customer_id") == customer_id:
        current_version = existing_state.get("version", 0)
        state_transition_label = f"v{current_version} (resumed session)"
    else:
        existing_state = database.init_workflow_state(session_id, customer_id, sanitized_query)
        current_version = 0
        state_transition_label = "v0 (init)"

    emotion_info = detect_emotion(sanitized_query)
    fraud_info = detect_fraud(sanitized_query)

    # Tier 0 Zero-Token Fast-Path runs deterministic heuristic router first;
    # LLM router is called ONLY when fast-path is disabled or query is long & ambiguous.
    heuristic_plan = _heuristic_route(sanitized_query, existing_state)
    ambiguous_query = (heuristic_plan["intent"] == "out_of_scope" and len(sanitized_query) > 45)
    should_call_router_llm = bool(effective_key) and (
        (not cfg_finops["zero_token_fastpath_enabled"]) or ambiguous_query
    )

    orch_plan = None
    if should_call_router_llm:
        router_budget = finops.check_llm_budget(customer_id)
        if not router_budget["allowed"]:
            budget_guard_reason = router_budget["reason"]
            finops_tier = "TIER_0_BUDGET_GUARD"
        else:
            history_text = "\n".join(f"{m['role'].upper()}: {m['content'][:200]}" for m in history)
            pending_note = ""
            if existing_state.get("refund_agent", {}).get("awaiting_reason"):
                pending_note = (
                    f"\nIMPORTANT: Previous turn confirmed return eligibility for order "
                    f"{existing_state['refund_agent'].get('order_id')} and asked for a return reason. "
                    f"If the customer gives any reason (even 'changed mind'), route with "
                    f"intent 'return_reason_confirmation' to ['RefundAgent', 'CommunicationAgent']."
                )

            orch_raw, orch_usage = _call_gemini_with_usage(
                system_prompt=(
                    "You are SupportAgent-Orchestrator (temp=0.0). Classify the customer request and output STRICT JSON:\n"
                    '{"intent": "small_talk_greeting|out_of_scope|human_escalation|return_refund_request|return_reason_confirmation|order_status_inquiry|policy_inquiry|price_calculation", '
                    '"route": ["InventoryAgent"?, "RefundAgent"?, "PolicyAgent"?, "EscalationAgent"?, "Calculator"?, "CommunicationAgent"], '
                    '"order_id": "ORD-XXXXX" or null}\n'
                    "Rules:\n"
                    "1. Greetings, gratitude, small talk ('hello', 'bonjour', 'merci', 'I love you') -> intent 'small_talk_greeting', route ['CommunicationAgent'] ONLY.\n"
                    "2. Unrelated off-topic messages -> intent 'out_of_scope', route ['CommunicationAgent'] ONLY.\n"
                    "3. Requests for human agent, damaged/lost items, anger, fraud -> 'human_escalation', include 'EscalationAgent'.\n"
                    "4. Return/refund requests -> InventoryAgent -> RefundAgent -> CommunicationAgent.\n"
                    "5. Follow-up providing return reason -> intent 'return_reason_confirmation', ['RefundAgent', 'CommunicationAgent'].\n"
                    "6. Order lookups -> InventoryAgent -> CommunicationAgent.\n"
                    "7. Policy/warranty/shipping/tier questions -> PolicyAgent -> CommunicationAgent.\n"
                    "8. Price/discount calculations -> Calculator -> CommunicationAgent.\n"
                    "Always end with CommunicationAgent." + pending_note
                ),
                user_prompt=(
                    f"Recent conversation:\n{history_text or '(none)'}\n\n"
                    f"Customer message [JWT sub={customer_id}, lang={lang}]: {sanitized_query}"
                ),
                temperature=0.0,
                api_key=effective_key,
                json_mode=True,
                max_output_tokens=min(256, router_budget["max_output_tokens"]),
            )
            if orch_raw:
                total_prompt_tokens += int(orch_usage["prompt_tokens"])
                total_completion_tokens += int(orch_usage["completion_tokens"])
                total_llm_cost += finops.calculate_token_cost_usd(
                    orch_usage["model"],
                    int(orch_usage["prompt_tokens"]),
                    int(orch_usage["completion_tokens"]),
                )
                finops_tier = "TIER_2_ECONOMY_LLM"
                try:
                    parsed = json.loads(orch_raw)
                    if isinstance(parsed.get("route"), list) and parsed["route"]:
                        orch_plan = parsed
                except json.JSONDecodeError:
                    orch_plan = None

    if not orch_plan:
        orch_plan = heuristic_plan

    route_steps: List[str] = list(orch_plan["route"])
    order_id = orch_plan.get("order_id")
    intent = orch_plan.get("intent", "general_support")

    # Enforce safety/policy routing invariants
    if not order_id:
        m_ord = re.search(r"ORD-\d+", sanitized_query, re.IGNORECASE)
        if m_ord:
            order_id = m_ord.group(0).upper()
    if fraud_info["fraud_flag"]:
        intent = "fraud_escalation"
        if "EscalationAgent" not in route_steps:
            route_steps = (["InventoryAgent"] if order_id else []) + ["EscalationAgent", "CommunicationAgent"]
    elif emotion_info["emotion"] == "angry" and "EscalationAgent" not in route_steps:
        intent = "human_escalation"
        route_steps = (["InventoryAgent"] if order_id else []) + ["EscalationAgent", "CommunicationAgent"]
    if "CommunicationAgent" not in route_steps:
        route_steps.append("CommunicationAgent")

    orch_dur = (time.perf_counter() - t_orch) * 1000
    tracer.add_span(
        node="SupportAgent-Orchestrator",
        parent="BedrockGuardrail",
        role="Intent, Emotion, Fraud & Bilingual Routing",
        model=model_label,
        duration_ms=orch_dur,
        status="OK",
        summary=f"[{lang.upper()}] Intent: {intent} | Emotion: {emotion_info['emotion']} -> {' → '.join(route_steps)}",
        state_transition=state_transition_label,
    )
    audit.record_audit(
        trace_id=tracer.trace_id,
        session_id=session_id,
        actor_id=customer_id,
        actor_role=actor_role,
        action="ORCHESTRATOR_ROUTED",
        tool_name="SupportAgent-Orchestrator",
        input_data={"query": sanitized_query, "lang": lang},
        output_data={"intent": intent, "route": route_steps, "emotion": emotion_info["emotion"], "fraud": fraud_info["fraud_flag"]},
        decision="ROUTED",
        latency_ms=orch_dur,
    )

    s_tools = 1.0
    s_retrieval = 0.90
    s_intent = 0.95 if intent != "out_of_scope" else 0.78
    tool_error = False
    refund_approval_record: Optional[Dict[str, Any]] = None
    escalation_ticket_record: Optional[Dict[str, Any]] = None
    rag_res: Optional[Dict[str, Any]] = None
    policy_cache_key: Optional[str] = None
    policy_norm_query: Optional[str] = None
    cached_policy_entry: Optional[Dict[str, Any]] = None
    escalation_reason = ""

    # ── STEP 2: InventoryAgent ──────────────────────────────────────────────
    if "InventoryAgent" in route_steps:
        _emit(
            on_event,
            "status",
            {
                "step": "inventory",
                "message": _status_msg(
                    lang,
                    "Je vérifie votre commande dans notre système…",
                    "Checking your order and account details…",
                ),
            },
        )
        t_inv = time.perf_counter()
        customer = database.get_customer(customer_id)
        orders = database.list_customer_orders(customer_id)
        if order_id:
            chk = database.get_order_for_customer(order_id, customer_id)
            target_order = chk["order"]
            if not chk["found"]:
                s_tools = 0.25
                tool_error = True
                escalation_reason = f"ORDER_NOT_FOUND:{order_id}"
        else:
            target_order = orders[0] if orders else None

        inv_payload = {
            "customer": customer,
            "target_order": target_order,
            "requested_order_id": order_id,
            "total_orders_found": len(orders),
            "all_orders": orders[:5],
        }
        database.update_workflow_state_optimistic(
            session_id, "inventory_agent", inv_payload, expected_version=current_version
        )
        v_prev = current_version
        current_version += 1
        inv_dur = (time.perf_counter() - t_inv) * 1000

        order_summary = (
            f"{target_order['order_id']} ({target_order['product_name']}, {target_order['status']}, "
            f"${target_order['price']:.2f}, {target_order['days_ago']}d ago) | Tier: {customer['tier'] if customer else 'Unknown'}"
            if target_order
            else (f"Order {order_id} not found for {customer_id}" if order_id else f"{len(orders)} orders retrieved for {customer_id}")
        )
        tracer.add_span(
            node="InventoryAgent",
            parent="SupportAgent-Orchestrator",
            role="Owner-Scoped Order & Tier Lookup",
            model=model_label,
            duration_ms=inv_dur,
            status="WARN" if tool_error else "OK",
            summary=order_summary,
            state_transition=f"v{v_prev} → v{current_version}",
        )
        audit.record_audit(
            trace_id=tracer.trace_id,
            session_id=session_id,
            actor_id=customer_id,
            actor_role=actor_role,
            action="TOOL_INVOCATION",
            tool_name="InventoryAgent",
            input_data={"customer_id": customer_id, "order_id": order_id},
            output_data={"found": bool(target_order), "total_orders": len(orders)},
            decision="FOUND" if target_order or not order_id else "NOT_FOUND",
            latency_ms=inv_dur,
        )

    # ── STEP 3: RefundAgent (Eligibility + Reason + $100 HITL Threshold) ───
    if "RefundAgent" in route_steps:
        _emit(
            on_event,
            "status",
            {
                "step": "refund",
                "message": _status_msg(
                    lang,
                    "J'analyse l'éligibilité au remboursement et le seuil de validation…",
                    "Evaluating return eligibility and refund approval threshold…",
                ),
            },
        )
        t_ref = time.perf_counter()
        state_snapshot = database.read_workflow_state(session_id) or {}
        inv_ctx = state_snapshot.get("inventory_agent", {})
        prev_refund = state_snapshot.get("refund_agent", {})
        customer = inv_ctx.get("customer") or database.get_customer(customer_id)
        order = inv_ctx.get("target_order")
        if not order and prev_refund.get("order_id"):
            chk = database.get_order_for_customer(prev_refund["order_id"], customer_id)
            order = chk["order"]

        tier = customer["tier"] if customer else "Standard"
        window_days = 60 if tier == "Premium" else 30

        if not order:
            decision = {
                "eligible": False,
                "awaiting_reason": False,
                "status": "INELIGIBLE",
                "reason": "No matching order found for your authenticated account.",
                "tier": tier,
                "return_window_days": window_days,
                "order_id": order_id or prev_refund.get("order_id"),
            }
            ref_summary = "INELIGIBLE (order not found)"
        elif order["status"] == "cancelled":
            decision = {
                "eligible": False,
                "awaiting_reason": False,
                "status": "INELIGIBLE",
                "reason": f"Order {order['order_id']} is already cancelled.",
                "tier": tier,
                "return_window_days": window_days,
                "order_id": order["order_id"],
                "product_name": order["product_name"],
            }
            ref_summary = "INELIGIBLE (order cancelled)"
        elif order["days_ago"] > window_days:
            decision = {
                "eligible": False,
                "awaiting_reason": False,
                "status": "INELIGIBLE",
                "reason": (
                    f"Order {order['order_id']} was placed {order['days_ago']} days ago, "
                    f"exceeding the {window_days}-day {tier} return window."
                ),
                "tier": tier,
                "return_window_days": window_days,
                "days_elapsed": order["days_ago"],
                "order_id": order["order_id"],
                "product_name": order["product_name"],
            }
            ref_summary = f"INELIGIBLE ({order['days_ago']}d > {window_days}d window)"
        elif intent == "return_reason_confirmation" or has_return_reason(sanitized_query):
            decision, refund_approval_record, ref_summary = _finalize_refund_decision(
                order=order,
                customer_id=customer_id,
                session_id=session_id,
                trace_id=tracer.trace_id,
                actor_role=actor_role,
                sanitized_query=sanitized_query,
                tier=tier,
                window_days=window_days,
            )
        else:
            decision = {
                "eligible": True,
                "awaiting_reason": True,
                "status": "ELIGIBLE_AWAITING_REASON",
                "requires_human_approval": float(order["price"]) > REFUND_AUTO_THRESHOLD,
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
            ref_summary = (
                f"ELIGIBLE ({tier}, {window_days}d window, ${order['price']:.2f}) — awaiting reason"
            )

        database.update_workflow_state_optimistic(
            session_id, "refund_agent", decision, expected_version=current_version
        )
        v_prev = current_version
        current_version += 1
        ref_dur = (time.perf_counter() - t_ref) * 1000
        tracer.add_span(
            node="RefundAgent",
            parent="SupportAgent-Orchestrator",
            role=f"Return Eligibility & HITL Threshold (${REFUND_AUTO_THRESHOLD:.0f})",
            model=model_label,
            duration_ms=ref_dur,
            status="OK",
            summary=ref_summary,
            state_transition=f"v{v_prev} → v{current_version}",
        )

    # ── STEP 4: PolicyAgent (Bilingual Parallel RAG across 3 KBs) ───────────
    if "PolicyAgent" in route_steps:
        _emit(
            on_event,
            "status",
            {
                "step": "policy_rag",
                "message": _status_msg(
                    lang,
                    "Consultation des 3 bases de politiques en parallèle (Retours, Livraison, Garantie)…",
                    "Querying Returns, Shipping & Warranty Knowledge Bases in parallel…",
                ),
            },
        )
        t_pol = time.perf_counter()
        rag_res = rag_engine.search_all_policies_parallel(sanitized_query, language=lang)
        s_retrieval = float(rag_res["retrieval_score"])

        retrieved_passages: List[Dict[str, Any]] = []
        seen_texts = set()
        for domain in ("returns", "shipping", "warranty"):
            kb_info = rag_res["domains"][domain]
            for p in kb_info["passages"]:
                if p["score"] > 0 and p["text"] not in seen_texts:
                    seen_texts.add(p["text"])
                    retrieved_passages.append({"domain": domain, **p})
            tracer.add_span(
                node=f"KnowledgeBase:{domain}",
                parent="PolicyAgent",
                role=f"S3 Vectors Index ({kb_info['index_name']} | {lang.upper()})",
                model="Titan Embed v2 / Bilingual Adapter",
                duration_ms=kb_info["elapsed_ms"],
                status="OK",
                summary=f"KB {kb_info['kb_id']} — best={kb_info['best_score']} ({len(kb_info['passages'])} passages)",
            )

        retrieved_passages.sort(key=lambda x: x["score"], reverse=True)
        database.update_workflow_state_optimistic(
            session_id,
            "policy_agent",
            {
                "language": lang,
                "parallel_elapsed_ms": rag_res["total_elapsed_ms"],
                "retrieval_score": rag_res["retrieval_score"],
                "citations": rag_res["citations"],
                "passages": retrieved_passages[:6],
                "context": rag_res["combined_context"],
            },
            expected_version=current_version,
        )
        v_prev = current_version
        current_version += 1
        pol_dur = (time.perf_counter() - t_pol) * 1000
        tracer.add_span(
            node="PolicyAgent",
            parent="SupportAgent-Orchestrator",
            role="Parallel Multi-Agent RAG Coordinator (3 threads)",
            model=model_label,
            duration_ms=pol_dur,
            status="OK",
            summary=f"3 KBs queried in parallel ({rag_res['total_elapsed_ms']} ms) | retrieval={s_retrieval:.2f}",
            state_transition=f"v{v_prev} → v{current_version}",
        )
        audit.record_audit(
            trace_id=tracer.trace_id,
            session_id=session_id,
            actor_id=customer_id,
            actor_role=actor_role,
            action="RAG_PARALLEL_SEARCH",
            tool_name="PolicyAgent",
            input_data={"query": sanitized_query, "lang": lang},
            output_data={"retrieval_score": s_retrieval, "citations": rag_res["citations"]},
            decision="RETRIEVED" if s_retrieval >= 0.45 else "LOW_RELEVANCE",
            latency_ms=pol_dur,
        )

        # Tier 1 FinOps Semantic Policy Cache check (public non-PII FAQ responses only)
        if intent == "policy_inquiry" and cfg_finops["semantic_cache_enabled"]:
            policy_cache_key, policy_norm_query = finops.compute_policy_cache_key(sanitized_query, lang)
            cached = database.get_cached_policy_response(policy_cache_key)
            if cached:
                cached_policy_entry = cached
                s_retrieval = max(s_retrieval, float(cached.get("retrieval_score", 0.0)))
                cache_hit = True
                finops_tier = "TIER_1_CACHE_HIT"
                tracer.add_span(
                    node="FinOpsCache",
                    parent="PolicyAgent",
                    role="Tier 1 Semantic Policy Cache",
                    model="Zero-Token Cache",
                    duration_ms=0.2,
                    status="OK",
                    summary=f"CACHE_HIT ({policy_norm_query}) — 0 tokens, $0.00",
                )
                audit.record_audit(
                    trace_id=tracer.trace_id,
                    session_id=session_id,
                    actor_id=customer_id,
                    actor_role=actor_role,
                    action="FINOPS_CACHE_HIT",
                    tool_name="FinOpsCache",
                    input_data={"cache_key": policy_cache_key, "normalized": policy_norm_query},
                    output_data={"hit_count": cached["hit_count"], "saved_usd": finops.NAIVE_ALL_LLM_COST_PER_CONV_USD},
                    decision="CACHE_HIT",
                )

    # ── STEP 4b: Calculator Tool ────────────────────────────────────────────
    if "Calculator" in route_steps:
        t_calc = time.perf_counter()
        calc = _safe_calculate_price(sanitized_query)
        calc_dur = (time.perf_counter() - t_calc) * 1000
        if calc:
            database.update_workflow_state_optimistic(
                session_id, "calculator", calc, expected_version=current_version
            )
            v_prev = current_version
            current_version += 1
            tracer.add_span(
                node="CalculatorTool",
                parent="SupportAgent-Orchestrator",
                role="Deterministic Price & Discount Tool",
                model="Python Tool",
                duration_ms=calc_dur,
                status="OK",
                summary=f"Subtotal ${calc['subtotal']:.2f} - {calc['discount_percent']}% = ${calc['final_total']:.2f}",
                state_transition=f"v{v_prev} → v{current_version}",
            )
            audit.record_audit(
                trace_id=tracer.trace_id,
                session_id=session_id,
                actor_id=customer_id,
                actor_role=actor_role,
                action="TOOL_INVOCATION",
                tool_name="CalculatorTool",
                input_data={"query": sanitized_query},
                output_data=calc,
                decision="COMPUTED",
                latency_ms=calc_dur,
            )

    # ── STEP 4c: Pre-synthesis Escalation (Anger / Fraud / Human Handoff) ───
    pre_confidence = compute_confidence(s_retrieval, s_tools, 1.0, s_intent)["score"]
    if "EscalationAgent" in route_steps:
        _emit(
            on_event,
            "status",
            {
                "step": "escalation",
                "message": _status_msg(
                    lang,
                    "Création d'un ticket prioritaire et transfert vers un spécialiste…",
                    "Creating a priority ticket for human specialist handoff…",
                ),
            },
        )
        if fraud_info["fraud_flag"]:
            escalation_reason = f"FRAUD_SIGNAL ({', '.join(fraud_info['triggers'])})"
        elif emotion_info["emotion"] == "angry":
            escalation_reason = f"CUSTOMER_ANGER ({', '.join(emotion_info['triggers'])})"
        else:
            escalation_reason = "EXPLICIT_HUMAN_REQUEST_OR_ISSUE"

        escalation_ticket_record, current_version = _create_escalation(
            customer_id=customer_id,
            session_id=session_id,
            trace_id=tracer.trace_id,
            actor_role=actor_role,
            intent=intent,
            emotion_info=emotion_info,
            fraud_info=fraud_info,
            confidence_score=pre_confidence,
            escalation_reason=escalation_reason,
            sanitized_query=sanitized_query,
            model_label=model_label,
            tracer=tracer,
            current_version=current_version,
        )

    # ── STEP 5: CommunicationAgent + Grounding Check + Final Confidence ──────
    _emit(
        on_event,
        "status",
        {
            "step": "synthesis",
            "message": _status_msg(
                lang,
                "Vérification des sources et rédaction de la réponse…",
                "Verifying source grounding and composing response…",
            ),
        },
    )
    t_comm = time.perf_counter()
    full_state = database.read_workflow_state(session_id) or {}
    final_response = None
    synth_model_label = model_label

    if cached_policy_entry is not None:
        final_response = cached_policy_entry["response_text"]
        synth_model_label = "finops-semantic-cache"
    elif effective_key:
        if cfg_finops["zero_token_fastpath_enabled"] and intent in finops.ZERO_TOKEN_FASTPATH_INTENTS:
            synth_model_label = "tier0-zero-token"
        else:
            synth_budget = finops.check_llm_budget(customer_id)
            if not synth_budget["allowed"]:
                budget_guard_reason = synth_budget["reason"]
                finops_tier = "TIER_0_BUDGET_GUARD"
                synth_model_label = "budget-guard-fallback"
                tracer.add_span(
                    node="FinOpsBudgetGuard",
                    parent="SupportAgent-Orchestrator",
                    role="Hard Cost Cap & Conservation Circuit Breaker",
                    model="FinOps Guard",
                    duration_ms=0.2,
                    status="WARN",
                    summary=f"CONSERVATION ({budget_guard_reason}) -> 0 tokens, $0.00",
                )
                audit.record_audit(
                    trace_id=tracer.trace_id,
                    session_id=session_id,
                    actor_id=customer_id,
                    actor_role=actor_role,
                    action="FINOPS_BUDGET_CONSERVATION",
                    tool_name="FinOpsBudgetGuard",
                    input_data={"customer_id": customer_id, "intent": intent},
                    output_data={"reason": budget_guard_reason, "usage": synth_budget["usage"]},
                    decision="CONSERVATION_0_USD",
                )
            else:
                history_text = "\n".join(f"{m['role'].upper()}: {m['content'][:200]}" for m in history)
                mem_hint = ", ".join(f"{m['memory_key']}={m['memory_value']}" for m in long_memories) or "none"
                citations_hint = ", ".join((rag_res or {}).get("citations") or []) or "none"
                target_lang_name = "French (Français)" if lang == "fr" else "English"
                final_response, synth_usage = _call_gemini_with_usage(
                    system_prompt=(
                        f"You are Support Agent's Communication Agent. Write a clear, warm, concise response STRICTLY in {target_lang_name} "
                        f"using ONLY facts from the Verified Workflow State below. Never invent numbers, days, or dollar amounts.\n"
                        f"If PolicyAgent retrieved sources ({citations_hint}), cite the exact source path(s) explicitly.\n"
                        f"If a refund is PENDING_APPROVAL (> ${REFUND_AUTO_THRESHOLD:.0f}), state clearly that a supervisor will review it before issuing the label.\n"
                        f"If a refund is AUTO_APPROVED (<= ${REFUND_AUTO_THRESHOLD:.0f}), include the return reference and prepaid label URL.\n"
                        "Never expose internal database names, raw HTML tags, or raw JSON."
                    ),
                    user_prompt=(
                        f"Customer long-term memory: {mem_hint}\n"
                        f"Recent history:\n{history_text or '(none)'}\n\n"
                        f"Customer message: {sanitized_query}\n\n"
                        f"Verified Workflow State:\n{json.dumps(full_state, indent=2)}"
                    ),
                    temperature=0.2,
                    api_key=effective_key,
                    max_output_tokens=synth_budget["max_output_tokens"],
                )
                if final_response:
                    p_tok = int(synth_usage["prompt_tokens"])
                    c_tok = int(synth_usage["completion_tokens"])
                    total_prompt_tokens += p_tok
                    total_completion_tokens += c_tok
                    total_llm_cost += finops.calculate_token_cost_usd(
                        synth_usage["model"], p_tok, c_tok
                    )
                    finops_tier = "TIER_2_ECONOMY_LLM"

    if not final_response:
        final_response = _fallback_synthesize(intent, lang, full_state, sanitized_query)

    # Contextual Grounding Check
    grounding_info = check_grounding(final_response, rag_res)
    s_grounding = float(grounding_info["score"])
    if "PolicyAgent" in route_steps and rag_res and grounding_info["grounded"] and not grounding_info.get("has_citations") and rag_res.get("citations"):
        final_response += f"\n\n*(Sources: {', '.join(f'`{c}`' for c in rag_res['citations'][:3])})*"
        grounding_info = check_grounding(final_response, rag_res)
        s_grounding = float(grounding_info["score"])

    confidence_info = compute_confidence(s_retrieval, s_tools, s_grounding, s_intent)
    escalated_automatically = False

    # Block ungrounded hallucinations or low confidence (< 0.65) on actionable/policy queries
    needs_dynamic_escalation = (
        not grounding_info["grounded"]
        or (confidence_info["below_threshold"] and intent not in ("small_talk_greeting", "out_of_scope"))
    )
    if needs_dynamic_escalation and not escalation_ticket_record:
        escalated_automatically = True
        escalation_reason = (
            f"GROUNDING_FAILURE ({grounding_info.get('reason', 'UNGROUNDED')})"
            if not grounding_info["grounded"]
            else f"LOW_CONFIDENCE ({confidence_info['score']} < {CONFIDENCE_THRESHOLD})"
        )
        audit.record_audit(
            trace_id=tracer.trace_id,
            session_id=session_id,
            actor_id=customer_id,
            actor_role=actor_role,
            action="HALLUCINATION_BLOCKED" if not grounding_info["grounded"] else "LOW_CONFIDENCE_TRIGGER",
            tool_name="CommunicationAgent",
            input_data={"grounding": grounding_info, "confidence": confidence_info},
            output_data={"escalation_reason": escalation_reason},
            decision="ESCALATE",
        )
        escalation_ticket_record, current_version = _create_escalation(
            customer_id=customer_id,
            session_id=session_id,
            trace_id=tracer.trace_id,
            actor_role=actor_role,
            intent=intent,
            emotion_info=emotion_info,
            fraud_info=fraud_info,
            confidence_score=confidence_info["score"],
            escalation_reason=escalation_reason,
            sanitized_query=sanitized_query,
            model_label=model_label,
            tracer=tracer,
            current_version=current_version,
        )
        if not grounding_info["grounded"]:
            final_response = (
                f"Je ne dispose pas d'une source politique vérifiée suffisante pour répondre avec certitude sans risque d'erreur. "
                f"Votre demande a été transmise à un conseiller humain (Ticket `{escalation_ticket_record['ticket_id']}`, "
                f"confiance calculée : {confidence_info['score']:.0%})."
                if lang == "fr"
                else
                f"I do not have sufficiently verified policy passages to answer this accurately without guessing. "
                f"I have escalated your request to a human specialist (Ticket `{escalation_ticket_record['ticket_id']}`, "
                f"calculated confidence: {confidence_info['score']:.0%})."
            )
        else:
            addendum = (
                f"\n\n📌 Par mesure de précision (score de confiance : {confidence_info['score']:.0%}), "
                f"un ticket d'assistance `{escalation_ticket_record['ticket_id']}` a été ouvert pour vérification par un conseiller."
                if lang == "fr"
                else
                f"\n\n📌 To ensure accuracy (calculated confidence: {confidence_info['score']:.0%}), "
                f"I also opened support ticket `{escalation_ticket_record['ticket_id']}` for specialist review."
            )
            final_response = final_response + addendum

    final_response = guardrail.sanitize_output(final_response)

    # Populate Tier 1 Semantic Policy Cache on verified public policy answers
    if (
        intent == "policy_inquiry"
        and cfg_finops["semantic_cache_enabled"]
        and not cache_hit
        and grounding_info["grounded"]
        and not escalated_automatically
        and policy_cache_key
        and rag_res
        and float(rag_res.get("retrieval_score", 0.0)) >= 0.45
    ):
        database.save_cached_policy_response(
            cache_key=policy_cache_key,
            language=lang,
            normalized_query=policy_norm_query or sanitized_query[:120],
            response_text=final_response,
            citations=rag_res.get("citations") or [],
            retrieval_score=float(rag_res.get("retrieval_score", 0.0)),
        )

    database.update_workflow_state_optimistic(
        session_id, "communication_agent", final_response, expected_version=current_version
    )
    database.append_session_message(session_id, "assistant", final_response)
    v_prev = current_version
    current_version += 1
    comm_dur = (time.perf_counter() - t_comm) * 1000

    tracer.add_span(
        node="CommunicationAgent",
        parent="SupportAgent-Orchestrator",
        role="Grounded Bilingual Synthesis & Verification",
        model=synth_model_label,
        duration_ms=comm_dur,
        status="WARN" if escalated_automatically else "OK",
        summary=(
            f"Lang: {lang.upper()} | Grounding: {'PASS' if grounding_info['grounded'] else 'ESCALATED'} | "
            f"Confidence: {confidence_info['score']:.2f} | FinOps: {finops_tier}"
        ),
        state_transition=f"v{v_prev} → v{current_version}",
    )

    trace_out = tracer.finalize()
    is_escalated = escalation_ticket_record is not None
    is_autonomous = not is_escalated

    est_cost = round(total_llm_cost, 6)
    finops_payload = _build_finops_summary(
        tier=finops_tier,
        prompt_tokens=total_prompt_tokens,
        completion_tokens=total_completion_tokens,
        cost_usd=est_cost,
        cache_hit=cache_hit,
        budget_guard_reason=budget_guard_reason,
    )
    database.record_conversation_metric(
        trace_id=tracer.trace_id,
        session_id=session_id,
        customer_id=customer_id,
        language=lang,
        intent=intent,
        emotion=emotion_info["emotion"],
        fraud_flag=fraud_info["fraud_flag"],
        confidence_score=confidence_info["score"],
        autonomous_resolved=is_autonomous,
        escalated=is_escalated,
        guardrail_intervened=False,
        tool_error=tool_error,
        grounding_passed=bool(grounding_info["grounded"]),
        total_latency_ms=trace_out["total_duration_ms"],
        agent_latencies={s["node"]: s["duration_ms"] for s in tracer.spans},
        estimated_cost_usd=est_cost,
        finops_tier=finops_tier,
        prompt_tokens=total_prompt_tokens,
        completion_tokens=total_completion_tokens,
        cache_hit=cache_hit,
        naive_baseline_cost_usd=finops.NAIVE_ALL_LLM_COST_PER_CONV_USD,
    )

    return {
        "session_id": session_id,
        "customer_id": customer_id,
        "mode": active_mode,
        "language": lang,
        "intent": intent,
        "emotion": emotion_info,
        "fraud_flag": fraud_info["fraud_flag"],
        "confidence": confidence_info,
        "grounding": grounding_info,
        "finops": finops_payload,
        "security_event": None,
        "guardrail": g_res,
        "refund_approval": refund_approval_record,
        "escalation_ticket": escalation_ticket_record,
        "response": final_response,
        "workflow_state": database.read_workflow_state(session_id),
        "trace": trace_out,
    }


def _fallback_synthesize(
    intent: str,
    lang: str,
    state: Dict[str, Any],
    query: str = "",
) -> str:
    """Grounded bilingual (FR/EN) deterministic response synthesis."""
    is_fr = lang == "fr"

    if intent == "small_talk_greeting":
        if is_fr:
            return (
                "Merci beaucoup, c'est avec plaisir ! 😊\n\n"
                "Je suis l'assistant support IA Support Agent. N'hésitez pas si vous avez une question sur "
                "le **suivi d'une commande**, un **retour ou remboursement**, nos **politiques de livraison et garantie**, "
                "ou si vous souhaitez parler à un **conseiller humain**."
            )
        return (
            "That's very kind of you — glad to help! 😊\n\n"
            "I'm Support Agent's AI Support Assistant. Ask me anytime about **order status**, "
            "**returns & refunds**, **shipping & warranty policies**, or connecting with a **human specialist**."
        )

    if intent == "out_of_scope":
        if is_fr:
            return (
                "Merci pour votre message ! Je suis spécialisé uniquement dans le **support client Support Agent** "
                "(suivi de commande, retours & remboursements, livraison, garantie et calcul de remise).\n\n"
                "Comment puis-je vous aider concernant votre commande ou votre compte Support Agent ?"
            )
        return (
            "I appreciate you reaching out! I am specifically trained for **Support Agent customer support** "
            "(order tracking, returns & refunds, shipping/warranty policies, and price estimates).\n\n"
            "How can I help with your Support Agent order or account?"
        )

    if "escalation_agent" in state:
        tkt = state["escalation_agent"]
        if is_fr:
            return (
                f"Votre demande nécessite l'intervention directe d'un spécialiste. J'ai créé un ticket prioritaire avec tout le contexte :\n\n"
                f"- **Ticket :** `{tkt['ticket_id']}`\n"
                f"- **Priorité :** **{tkt['priority']}** (Niveau {tkt.get('tier', 'Standard')} • Émotion détectée : `{tkt.get('emotion', 'neutral')}`)\n"
                f"- **Délai garanti (SLA) :** Sous **{tkt.get('sla_hours', 24)} heures**\n"
                f"- **Statut :** Ouvert — l'historique complet est transmis au conseiller."
            )
        return (
            f"I understand this needs direct attention from a specialist. I have escalated your case and created a priority ticket:\n\n"
            f"- **Ticket ID:** `{tkt['ticket_id']}`\n"
            f"- **Priority:** **{tkt['priority']}** ({tkt.get('tier', 'Standard')} Tier • Detected emotion: `{tkt.get('emotion', 'neutral')}`)\n"
            f"- **Guaranteed SLA:** Within **{tkt.get('sla_hours', 24)} hours**\n"
            f"- **Status:** Open — full conversation transcript attached."
        )

    if intent in ("return_refund_request", "return_reason_confirmation") and "refund_agent" in state:
        ref = state["refund_agent"]
        inv = state.get("inventory_agent", {})
        order = inv.get("target_order") or {}
        status = ref.get("status")

        if status == "AUTO_APPROVED":
            if is_fr:
                return (
                    f"Votre retour pour **{ref.get('product_name')}** (Commande `{ref.get('order_id')}`) est **éligible et approuvé automatiquement** (`<= ${REFUND_AUTO_THRESHOLD:.0f}`) !\n\n"
                    f"- **Référence retour :** `{ref.get('return_reference')}` (Dossier `{ref.get('approval_id')}`)\n"
                    f"- **Montant remboursé :** **${ref.get('refund_amount', 0):.2f}** (sous 5 à 7 jours ouvrés après réception)\n"
                    f"- **Note d'emballage :** Merci de renvoyer l'article dans son emballage d'origine avec les accessoires.\n\n"
                    f"Votre étiquette prépayée est prête : `{ref.get('prepaid_label_url')}`."
                )
            return (
                f"Great news! Your return for **{ref.get('product_name')}** (Order `{ref.get('order_id')}`) is **auto-approved** (`<= ${REFUND_AUTO_THRESHOLD:.0f}`)!\n\n"
                f"- **Return Reference:** `{ref.get('return_reference')}` (Approval ID `{ref.get('approval_id')}`)\n"
                f"- **Refund Amount:** **${ref.get('refund_amount', 0):.2f}** (processed within 5–7 business days after receipt)\n"
                f"- **Packaging Note:** Please return the item in original packaging with all accessories.\n\n"
                f"Your prepaid return shipping label is ready at `{ref.get('prepaid_label_url')}`."
            )

        if status == "PENDING_APPROVAL":
            if is_fr:
                return (
                    f"Votre demande de remboursement pour **{ref.get('product_name')}** (Commande `{ref.get('order_id')}`) est **éligible** et placée en **file d'approbation superviseur** (montant **${ref.get('refund_amount', 0):.2f}** supérieur au seuil autonome de **${REFUND_AUTO_THRESHOLD:.2f}**).\n\n"
                    f"- **Référence d'approbation :** `{ref.get('approval_id')}`\n"
                    f"- **Statut :** En attente de validation superviseur (`PENDING_APPROVAL`)\n"
                    f"- **Prochaine étape :** Dès validation par un superviseur, votre étiquette prépayée et le remboursement seront déclenchés automatiquement."
                )
            return (
                f"Your return for **{ref.get('product_name')}** (Order `{ref.get('order_id')}`) is **eligible** and has been queued for **supervisor approval** (amount **${ref.get('refund_amount', 0):.2f}** exceeds the **${REFUND_AUTO_THRESHOLD:.2f}** autonomous limit).\n\n"
                f"- **Approval Queue ID:** `{ref.get('approval_id')}`\n"
                f"- **Status:** `PENDING_APPROVAL`\n"
                f"- **Next step:** Once a supervisor approves in the Back-Office queue, your prepaid return label and refund will be issued immediately."
            )

        if ref.get("eligible"):
            amt = float(ref.get("refund_amount", 0))
            if is_fr:
                threshold_note = (
                    f"(Validation superviseur requise car > ${REFUND_AUTO_THRESHOLD:.0f})"
                    if amt > REFUND_AUTO_THRESHOLD
                    else f"(Approbation automatique immédiate car <= ${REFUND_AUTO_THRESHOLD:.0f})"
                )
                return (
                    f"Bonne nouvelle ! Votre demande de retour pour **{order.get('product_name', ref.get('product_name', 'article'))}** "
                    f"(Commande `{order.get('order_id', ref.get('order_id'))}`) est **éligible au remboursement**.\n\n"
                    f"- **Niveau client :** {ref['tier']} (délai de retour de {ref['return_window_days']} jours)\n"
                    f"- **Ancienneté commande :** {ref.get('days_elapsed')} jours\n"
                    f"- **Montant estimé :** **${amt:.2f}** {threshold_note}\n\n"
                    f"**Prochaine étape :** Indiquez simplement votre motif de retour (même *j'ai changé d'avis*) pour lancer la procédure."
                )
            threshold_note = (
                f"(Supervisor approval required since > ${REFUND_AUTO_THRESHOLD:.0f})"
                if amt > REFUND_AUTO_THRESHOLD
                else f"(Instant auto-approval since <= ${REFUND_AUTO_THRESHOLD:.0f})"
            )
            return (
                f"Great news! Your return request for **{order.get('product_name', ref.get('product_name', 'your item'))}** "
                f"(Order `{order.get('order_id', ref.get('order_id'))}`) is **eligible for a refund**.\n\n"
                f"- **Customer Tier:** {ref['tier']} ({ref['return_window_days']}-day return window)\n"
                f"- **Days Since Order:** {ref.get('days_elapsed')} days\n"
                f"- **Estimated Refund:** **${amt:.2f}** {threshold_note}\n\n"
                f"**Next step:** Reply with your return reason (even simply *changed mind*) to proceed."
            )

        if is_fr:
            return (
                f"J'ai examiné la commande `{ref.get('order_id', 'N/A')}` : elle n'est malheureusement **pas éligible** à un retour standard.\n\n"
                f"- **Motif :** {ref.get('reason')}\n"
                f"- **Politique ({ref.get('tier', 'Standard')}) :** délai de {ref.get('return_window_days', 30)} jours."
            )
        return (
            f"I reviewed order `{ref.get('order_id', 'N/A')}` and unfortunately it is **not eligible** for a standard return.\n\n"
            f"- **Reason:** {ref.get('reason')}\n"
            f"- **Your Tier Policy:** {ref.get('tier', 'Standard')} customers have a {ref.get('return_window_days', 30)}-day return window."
        )

    if intent == "price_calculation" and "calculator" in state:
        c = state["calculator"]
        qty_str = str(int(c["quantity"])) if c["quantity"].is_integer() else str(c["quantity"])
        if is_fr:
            return (
                f"Voici le détail du calcul :\n\n"
                f"- **Sous-total :** {qty_str} × ${c['unit_price']:.2f} = **${c['subtotal']:.2f}**\n"
                f"- **Remise ({c['discount_percent']:g}%) :** -${c['discount_amount']:.2f}\n"
                f"- **Total final :** **${c['final_total']:.2f}**"
            )
        return (
            f"Here is your price breakdown:\n\n"
            f"- **Subtotal:** {qty_str} × ${c['unit_price']:.2f} = **${c['subtotal']:.2f}**\n"
            f"- **Discount ({c['discount_percent']:g}%):** -${c['discount_amount']:.2f}\n"
            f"- **Final Total:** **${c['final_total']:.2f}**"
        )

    if "policy_agent" in state:
        pol = state["policy_agent"]
        cites = pol.get("citations") or []
        passages = pol.get("passages") or []
        cite_str = ", ".join(f"`{c}`" for c in cites[:4]) if cites else (
            "`policies/fr/returns/politique_retour.txt`" if is_fr else "`policies/returns/return_policy.txt`"
        )
        bullets = "\n".join(f"- {p['text'].lstrip('- ').strip()}" for p in passages[:5])
        if bullets:
            header = (
                "Voici les éléments vérifiés issus de nos 3 bases de connaissances Support Agent (Retours, Livraison, Garantie) :"
                if is_fr
                else "Here is what I retrieved in parallel across Support Agent's **Returns**, **Shipping**, and **Warranty** Knowledge Bases:"
            )
            return f"{header}\n\n{bullets}\n\n*(Sources : {cite_str})*"
        if is_fr:
            return f"Aucune clause pertinente trouvée.\n\n*(Sources : {cite_str})*"
        return f"No matching policy passage found.\n\n*(Sources: {cite_str})*"

    if "inventory_agent" in state:
        inv = state["inventory_agent"]
        order = inv.get("target_order")
        cust = inv.get("customer") or {}
        if order:
            if is_fr:
                return (
                    f"Voici les détails de votre commande **`{order['order_id']}`** :\n\n"
                    f"- **Produit :** {order['product_name']}\n"
                    f"- **Statut :** {order['status'].capitalize()}\n"
                    f"- **Date de commande :** {order['order_date']} (il y a {order['days_ago']} jours)\n"
                    f"- **Prix :** ${order['price']:.2f}\n"
                    f"- **Numéro de suivi :** `{order['tracking_number']}`\n"
                    f"- **Niveau client :** {cust.get('tier', 'Standard')}"
                )
            return (
                f"Here are the details for your order **`{order['order_id']}`**:\n\n"
                f"- **Product:** {order['product_name']}\n"
                f"- **Status:** {order['status'].capitalize()}\n"
                f"- **Order Date:** {order['order_date']} ({order['days_ago']} days ago)\n"
                f"- **Price:** ${order['price']:.2f}\n"
                f"- **Tracking Number:** `{order['tracking_number']}`\n"
                f"- **Account Tier:** {cust.get('tier', 'Standard')}"
            )
        req_oid = inv.get("requested_order_id")
        if is_fr:
            return f"Aucune commande `{req_oid or ''}` n'a été trouvée sur votre compte authentifié."
        return f"Order `{req_oid or ''}` was not found under your authenticated account."

    if is_fr:
        return "Bienvenue sur le support Support Agent ! Posez-moi une question sur une commande, un retour/remboursement ou nos politiques."
    return "Welcome to Support Agent Support! Ask me about an order, a return/refund request, or our shipping & warranty policies."
