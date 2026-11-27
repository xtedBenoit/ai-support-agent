"""
finops.py
=========
Enterprise FinOps Cost-Control & Zero-Waste Token Engine for Support Agent.

Solves real enterprise cost blocking points on high ticket volumes:
  1. Tier 0 Zero-Token Fast-Path: handles greetings, order tracking, price math,
     guardrail blocks, structured returns & escalations at $0.00 LLM cost.
  2. Tier 1 Semantic Policy Cache: normalizes multilingual (FR/EN) policy FAQs so
     repeated questions are served identically at $0.00 / 0 tokens.
  3. Tier 2 Economy LLM + Budget Circuit Breaker: enforces daily/monthly USD spend
     caps, per-customer daily token quotas, `max_output_tokens` capping, and auto-
     conservation mode (`TIER_0_BUDGET_GUARD`) so spend can never spiral out of control.
"""

import hashlib
import re
import unicodedata
from typing import Any, Dict, Tuple

from demo_app import database

# Industry baseline: uncached all-LLM dual-call flow (~$0.01245 / conversation)
NAIVE_ALL_LLM_COST_PER_CONV_USD = 0.01245

# USD price per 1M tokens (input / output)
MODEL_PRICING_PER_1M_TOKENS: Dict[str, Dict[str, float]] = {
    "gemini-2.5-flash": {"input": 0.15, "output": 0.60},
    "gemini-2.0-flash": {"input": 0.10, "output": 0.40},
    "gemini-2.0-flash-lite": {"input": 0.075, "output": 0.30},
}

# Structured or deterministic intents resolved with 0 LLM tokens when fast-path is active
ZERO_TOKEN_FASTPATH_INTENTS = {
    "small_talk_greeting",
    "out_of_scope",
    "order_status_inquiry",
    "price_calculation",
    "return_refund_request",
    "return_reason_confirmation",
    "human_escalation",
    "fraud_escalation",
}

_CACHE_NOISE_WORDS = {
    "bonjour", "salut", "bonsoir", "hello", "hi", "hey", "merci", "thanks", "thank",
    "please", "svp", "stp", "plait", "plaît", "could", "would", "can", "you", "tell",
    "what", "are", "is", "the", "a", "an", "for", "with", "about", "how", "do", "i",
    "of", "to", "in", "on", "de", "du", "la", "le", "au", "aux",
    "quels", "quelles", "quel", "quelle", "sont", "est", "les", "des", "une", "un",
    "pour", "avec", "dans", "sur", "moi", "pouvez", "vous", "savoir", "connaitre",
    "connaître", "comment", "che", "chez", "support", "agent", "policy", "politique",
    "policies", "politiques", "details", "détails", "info", "information",
}

_CANONICAL_SYNONYMS = {
    "retours": "retour",
    "returns": "return",
    "remboursements": "remboursement",
    "refunds": "refund",
    "cout": "frais",
    "coutent": "frais",
    "tarif": "frais",
    "tarifs": "frais",
    "price": "cost",
    "fees": "cost",
    "fee": "cost",
    "clients": "client",
    "customers": "customer",
    "membres": "client",
    "members": "customer",
    "niveaux": "tier",
    "niveau": "tier",
    "tiers": "tier",
    "avantages": "avantage",
    "benefits": "benefit",
    "delais": "delai",
    "fenetre": "delai",
    "windows": "window",
    "expedition": "livraison",
    "garanties": "garantie",
    "warranties": "warranty",
}


def calculate_token_cost_usd(
    model_name: str,
    prompt_tokens: int,
    completion_tokens: int,
) -> float:
    """Compute real token cost in USD from model pricing table."""
    if prompt_tokens <= 0 and completion_tokens <= 0:
        return 0.0
    pricing = MODEL_PRICING_PER_1M_TOKENS.get(
        model_name,
        MODEL_PRICING_PER_1M_TOKENS["gemini-2.5-flash"],
    )
    in_cost = (prompt_tokens / 1_000_000.0) * pricing["input"]
    out_cost = (completion_tokens / 1_000_000.0) * pricing["output"]
    return round(in_cost + out_cost, 6)


def compute_policy_cache_key(query: str, language: str) -> Tuple[str, str]:
    """
    Produce a stable semantic normalization key for public (non-PII) FAQ / policy queries.
    For instance: 'Quels sont les frais de livraison ?' and 'frais livraison svp' map to
    the same canonical token set.
    """
    stripped = unicodedata.normalize("NFKD", query.lower())
    ascii_q = "".join(ch for ch in stripped if not unicodedata.combining(ch))
    raw_tokens = re.findall(r"[a-z0-9]{2,}", ascii_q)

    canon_tokens = []
    for tok in raw_tokens:
        if tok in _CACHE_NOISE_WORDS:
            continue
        mapped = _CANONICAL_SYNONYMS.get(tok, tok)
        if mapped not in _CACHE_NOISE_WORDS:
            canon_tokens.append(mapped)

    unique_sorted = sorted(set(canon_tokens))
    normalized = f"{language}:" + " ".join(unique_sorted) if unique_sorted else f"{language}:generic"
    cache_key = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]
    return cache_key, normalized


def check_llm_budget(customer_id: str) -> Dict[str, Any]:
    """
    Hard FinOps circuit breaker: verifies global daily/monthly USD caps,
    force conservation toggle, and per-user daily token quota before any LLM call.
    """
    cfg = database.get_finops_config()
    usage = database.get_spend_and_token_usage(customer_id=customer_id)

    if cfg["force_conservation_mode"]:
        return {
            "allowed": False,
            "reason": "FORCE_CONSERVATION_MODE",
            "max_output_tokens": cfg["max_output_tokens"],
            "usage": usage,
            "config": cfg,
        }
    if usage["monthly_spend_usd"] >= cfg["monthly_budget_usd"]:
        return {
            "allowed": False,
            "reason": "MONTHLY_BUDGET_EXCEEDED",
            "max_output_tokens": cfg["max_output_tokens"],
            "usage": usage,
            "config": cfg,
        }
    if usage["daily_spend_usd"] >= cfg["daily_budget_usd"]:
        return {
            "allowed": False,
            "reason": "DAILY_BUDGET_EXCEEDED",
            "max_output_tokens": cfg["max_output_tokens"],
            "usage": usage,
            "config": cfg,
        }
    if usage["user_today_tokens"] >= cfg["user_daily_token_cap"]:
        return {
            "allowed": False,
            "reason": "USER_DAILY_TOKEN_QUOTA_EXCEEDED",
            "max_output_tokens": cfg["max_output_tokens"],
            "usage": usage,
            "config": cfg,
        }
    return {
        "allowed": True,
        "reason": "WITHIN_BUDGET",
        "max_output_tokens": cfg["max_output_tokens"],
        "usage": usage,
        "config": cfg,
    }


def get_finops_dashboard_data() -> Dict[str, Any]:
    """Combine active FinOps config, real-time spend, cache size, and circuit status."""
    cfg = database.get_finops_config()
    usage = database.get_spend_and_token_usage(customer_id=None)
    budget_status = "CONSERVATION_ACTIVE" if (
        cfg["force_conservation_mode"]
        or usage["monthly_spend_usd"] >= cfg["monthly_budget_usd"]
        or usage["daily_spend_usd"] >= cfg["daily_budget_usd"]
    ) else "NORMAL"
    return {
        "config": cfg,
        "usage": usage,
        "budget_status": budget_status,
        "naive_baseline_cost_per_conv_usd": NAIVE_ALL_LLM_COST_PER_CONV_USD,
        "model_pricing_per_1m_tokens": MODEL_PRICING_PER_1M_TOKENS,
    }
