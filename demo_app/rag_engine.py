"""
rag_engine.py
=============
Parallel Multi-Agent RAG Adapter mirroring the 3 Amazon Bedrock Knowledge Bases
backed by S3 Vectors (`returns-policy-index`, `shipping-policy-index`, `warranty-policy-index`).

Uses `ThreadPoolExecutor(max_workers=3)` + `as_completed()` to query all three
policy domains concurrently and return scored passages with citations and latency metrics.
"""

import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Tuple

_CUSTOMER_TIERS_DOC = """NovaMart Customer Tier Program (Updated Jan 2025)
STANDARD TIER:
- Default tier for all new customers
- 30-day return window
- Standard shipping rates apply
- 1-year warranty on electronics
- Standard customer support response time: 24-48 hours

PREMIUM TIER:
Requirements: Spend $500+ in a calendar year OR place 20+ orders in a calendar year.
Benefits:
- Extended 60-day return window
- Free expedited shipping on all orders
- 3-year warranty on electronics
- Priority customer support: response within 4 hours
- Early access to sales and new product launches
- Dedicated account manager for orders over $500
Tier status is evaluated on a rolling 12-month basis with 30 days downgrade notice."""

KNOWLEDGE_BASES: Dict[str, Dict[str, Any]] = {
    "returns": {
        "kb_id": "IDG2DDMQSR",
        "index_name": "returns-policy-index",
        "s3_prefix": "policies/returns/",
        "documents": [
            (
                "policies/returns/return_policy.txt",
                """NovaMart Return Policy (Updated Jan 2025)
STANDARD RETURN WINDOW: Customers may return most items within 30 days of delivery for a full refund. Premium tier customers receive an extended 60-day return window.
ELIGIBLE ITEMS: Electronics (original packaging + accessories), Clothing/Footwear (unworn, tags attached), Appliances (unused, original packaging), Books/Media (defective only).
INELIGIBLE ITEMS: Perishable goods, Personalized/custom-made items, Digital downloads & software licenses, Final Sale items, Hazardous materials.
RETURN PROCESS: 1. Order History -> Start Return. 2. Choose return reason. 3. Print prepaid return shipping label. 4. Pack securely and drop off at carrier. 5. Refunds processed within 5-7 business days after receipt.
REFUND METHODS: Original payment method (5-7 business days), Store credit (immediate upon approval), Gift returns (store credit only).
DAMAGED OR DEFECTIVE ITEMS: Contact support within 48 hours of delivery for free return and free replacement.
EXCHANGES: Direct exchanges available for clothing and footwear only.""",
            ),
            ("policies/returns/customer_tiers.txt", _CUSTOMER_TIERS_DOC),
        ],
    },
    "shipping": {
        "kb_id": "JIQN6DFVLD",
        "index_name": "shipping-policy-index",
        "s3_prefix": "policies/shipping/",
        "documents": [
            (
                "policies/shipping/shipping_policy.txt",
                """NovaMart Shipping Policy (Updated Jan 2025)
DOMESTIC SHIPPING OPTIONS:
- Standard Shipping (5-7 business days): Free on orders over $50, $4.99 otherwise.
- Expedited Shipping (2-3 business days): $9.99 (FREE for Premium tier customers).
- Overnight Shipping (next business day): $24.99.
- Same-Day Delivery (select metros): $14.99.
INTERNATIONAL SHIPPING: Ships to over 50 countries (7-21 business days). Import duties and taxes are the recipient's responsibility.
ORDER PROCESSING: Orders before 2:00 PM EST on business days process same day; after 2:00 PM or weekends process next business day.
TRACKING: Tracking number emailed within 24 hours of shipment.
DELIVERY ISSUES: Lost packages claim within 30 days of expected delivery. Carrier attempts delivery up to 3 times.""",
            ),
            ("policies/shipping/customer_tiers.txt", _CUSTOMER_TIERS_DOC),
        ],
    },
    "warranty": {
        "kb_id": "DYO8SB7L3Q",
        "index_name": "warranty-policy-index",
        "s3_prefix": "policies/warranty/",
        "documents": [
            (
                "policies/warranty/warranty_policy.txt",
                """NovaMart Warranty Policy (Updated Jan 2025)
STANDARD WARRANTY: 1-year limited warranty against manufacturing defects on all products; Electronics carry a 2-year warranty.
PREMIUM CUSTOMER WARRANTY: Premium tier customers receive an automatic 3-year warranty on all Electronics.
WARRANTY COVERAGE: Covers manufacturing defects, hardware failures under normal use, defective materials.
NOT COVERED: Accidents, misuse, negligence, normal wear and tear, water damage (unless rated waterproof), unauthorized repairs, cosmetic scratches/dents.
WARRANTY CLAIMS: Contact support with proof of purchase + defect description; team assesses within 2 business days; repair, replace, or refund at discretion.
EXTENDED WARRANTY: NovaMart Protection Plans available for 2 or 3 years (covers accidental damage; must be purchased within 30 days of order).""",
            ),
            ("policies/warranty/customer_tiers.txt", _CUSTOMER_TIERS_DOC),
        ],
    },
}

STOPWORDS = {
    "the", "and", "for", "with", "what", "how", "are", "you", "your", "can", "does",
    "les", "des", "une", "pour", "avec", "est", "sont", "que", "qui", "dans", "sur",
    "from", "this", "that", "have", "about", "into", "their", "they", "will", "not",
}


def _tokenize(text: str) -> set:
    words = re.findall(r"[a-zA-Z0-9éèêàùçôîû]{3,}", text.lower())
    return {w for w in words if w not in STOPWORDS}


def _query_single_kb(domain: str, query: str) -> Tuple[str, Dict[str, Any]]:
    """Retrieve the best matching chunks from a single Knowledge Base domain."""
    t0 = time.perf_counter()
    kb = KNOWLEDGE_BASES[domain]
    q_tokens = _tokenize(query)

    # Bilingual keyword hints so French queries also match English policy docs cleanly
    bilingual_boost = {
        "retour": {"return", "refund", "window", "eligible"},
        "remboursement": {"refund", "return", "days", "credit"},
        "livraison": {"shipping", "delivery", "expedited", "overnight", "days"},
        "expedition": {"shipping", "delivery", "international"},
        "garantie": {"warranty", "electronics", "coverage", "protection"},
        "premium": {"premium", "60-day", "expedited", "3-year"},
        "standard": {"standard", "30-day", "1-year"},
    }
    expanded_tokens = set(q_tokens)
    for fr_key, en_terms in bilingual_boost.items():
        if any(fr_key in t for t in q_tokens):
            expanded_tokens.update(en_terms)

    passages: List[Dict[str, Any]] = []
    for source_path, full_text in kb["documents"]:
        paragraphs = [p.strip() for p in full_text.split("\n") if p.strip()]
        for para in paragraphs:
            p_tokens = _tokenize(para)
            overlap = expanded_tokens.intersection(p_tokens)
            score = round(len(overlap) / max(len(expanded_tokens), 1), 3)
            if score > 0:
                passages.append({"source": source_path, "score": score, "text": para})

    passages.sort(key=lambda x: x["score"], reverse=True)
    top_passages = passages[:4] if passages else [
        {"source": kb["documents"][0][0], "score": 0.15, "text": kb["documents"][0][1][:450]}
    ]

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    return domain, {
        "domain": domain,
        "kb_id": kb["kb_id"],
        "index_name": kb["index_name"],
        "elapsed_ms": elapsed_ms,
        "passages": top_passages,
    }


def search_all_policies_parallel(query: str) -> Dict[str, Any]:
    """
    Query Returns, Shipping, and Warranty Knowledge Bases IN PARALLEL
    using ThreadPoolExecutor(max_workers=3) and as_completed().
    """
    t_start = time.perf_counter()
    results: Dict[str, Dict[str, Any]] = {}

    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = {
            executor.submit(_query_single_kb, domain, query): domain
            for domain in ("returns", "shipping", "warranty")
        }
        for future in as_completed(futures):
            domain, data = future.result()
            results[domain] = data

    total_ms = round((time.perf_counter() - t_start) * 1000, 1)
    combined_lines = []
    for domain in ("returns", "shipping", "warranty"):
        kb_data = results[domain]
        combined_lines.append(f"=== {domain.upper()} KB ({kb_data['kb_id']} / {kb_data['index_name']}) ===")
        for p in kb_data["passages"]:
            combined_lines.append(f"[{p['source']}] {p['text']}")

    return {
        "total_elapsed_ms": total_ms,
        "domains": results,
        "combined_context": "\n".join(combined_lines),
    }
