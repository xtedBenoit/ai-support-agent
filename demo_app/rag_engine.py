"""
rag_engine.py
=============
Bilingual (FR / EN) Parallel Multi-Agent RAG Adapter mirroring the 3 Amazon Bedrock
Knowledge Bases backed by S3 Vectors:
  - `returns-policy-index`  (KB-RETURNS-01)
  - `shipping-policy-index` (KB-SHIPPING-01)
  - `warranty-policy-index` (KB-WARRANTY-01)

Uses `ThreadPoolExecutor(max_workers=3)` + `as_completed()` to query all three
policy domains concurrently and compute a deterministic `retrieval_score` + citations
for confidence scoring and contextual grounding verification.
"""

import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple

from demo_app import guardrail

# Re-export unified language detector (no duplicate logic)
detect_language = guardrail.detect_language

_CUSTOMER_TIERS_DOC_EN = """Support Agent Customer Tier Program (Updated Jan 2025)
STANDARD TIER:
- Default tier for all new customers
- 30-day return window
- Standard shipping rates apply
- 1-year warranty on products (2-year warranty on electronics)
- Standard customer support response time: 24-48 hours

PREMIUM TIER:
Requirements: Spend $500+ in a calendar year OR place 20+ orders in a calendar year.
Benefits:
- Extended 60-day return window
- Free expedited shipping on all orders
- Automatic 3-year warranty on all electronics
- Priority customer support: response within 4 hours
- Early access to sales and new product launches
- Dedicated account manager for orders over $500
Tier status is evaluated on a rolling 12-month basis with 30 days downgrade notice."""

_CUSTOMER_TIERS_DOC_FR = """Programme de Niveaux Clients Support Agent (Mise à jour Janv 2025)
NIVEAU STANDARD :
- Niveau par défaut pour tous les nouveaux clients
- Délai de retour de 30 jours
- Tarifs de livraison standard applicables
- Garantie standard de 1 an (2 ans sur l'électronique)
- Temps de réponse du support standard : 24 à 48 heures

NIVEAU PREMIUM :
Conditions : Dépenser $500+ sur une année civile OU passer 20+ commandes sur une année civile.
Avantages :
- Délai de retour étendu à 60 jours
- Livraison rapide (Expédiée) gratuite sur toutes les commandes
- Garantie automatique de 3 ans sur toute l'électronique
- Support prioritaire : réponse sous 4 heures
- Accès anticipé aux ventes et nouveautés
- Conseiller dédié pour les commandes de plus de $500
Le statut est réévalué sur 12 mois glissants avec préavis de 30 jours."""

KNOWLEDGE_BASES: Dict[str, Dict[str, Any]] = {
    "returns": {
        "kb_id": "KB-RETURNS-01",
        "index_name": "returns-policy-index",
        "s3_prefix": "policies/returns/",
        "documents": {
            "en": [
                (
                    "policies/returns/return_policy.txt",
                    """Support Agent Return Policy (Updated Jan 2025)
STANDARD RETURN WINDOW: Customers may return most items within 30 days of delivery for a full refund. Premium tier customers receive an extended 60-day return window.
ELIGIBLE ITEMS: Electronics (original packaging + accessories), Clothing/Footwear (unworn, tags attached), Appliances (unused, original packaging), Books/Media (defective only).
INELIGIBLE ITEMS: Perishable goods, Personalized/custom-made items, Digital downloads & software licenses, Final Sale items, Hazardous materials.
RETURN PROCESS: 1. Order History -> Start Return. 2. Choose return reason (changed-mind returns are covered). 3. Print prepaid return shipping label. 4. Pack securely and drop off at carrier. 5. Refunds processed within 5-7 business days after receipt.
REFUND APPROVAL THRESHOLD: Refunds up to $100.00 are auto-approved immediately; refunds above $100.00 require supervisor review in the approval queue.
REFUND METHODS: Original payment method (5-7 business days), Store credit (immediate upon approval), Gift returns (store credit only).
DAMAGED OR DEFECTIVE ITEMS: Contact support within 48 hours of delivery for free return and free replacement.
EXCHANGES: Direct exchanges available for clothing and footwear only.""",
                ),
                ("policies/returns/customer_tiers.txt", _CUSTOMER_TIERS_DOC_EN),
            ],
            "fr": [
                (
                    "policies/fr/returns/politique_retour.txt",
                    """Politique de Retour Support Agent (Mise à jour Janv 2025)
DÉLAI DE RETOUR STANDARD : Les clients peuvent retourner la plupart des articles sous 30 jours après livraison pour un remboursement complet. Les clients Premium bénéficient d'un délai étendu à 60 jours.
ARTICLES ÉLIGIBLES : Électronique (emballage d'origine + accessoires), Vêtements/Chaussures (non portés, étiquettes attachées), Électroménager (non utilisé, emballage d'origine), Livres/Médias (défectueux uniquement).
ARTICLES NON ÉLIGIBLES : Produits périssables, articles personnalisés, téléchargements numériques et licences logicielles, articles Vente Finale, matières dangereuses.
PROCÉDURE DE RETOUR : 1. Historique des commandes -> Démarrer un retour. 2. Choisir le motif (le changement d'avis est couvert sans justificatif complexe). 3. Imprimer l'étiquette prépayée. 4. Emballer soigneusement et déposer chez le transporteur. 5. Remboursement traité sous 5 à 7 jours ouvrés après réception.
SEUIL D'APPROBATION DES REMBOURSEMENTS : Les remboursements jusqu'à $100.00 sont approuvés automatiquement ; au-delà de $100.00, ils passent en file de validation superviseur.
MODES DE REMBOURSEMENT : Moyen de paiement d'origine (5 à 7 jours ouvrés), Avoir en boutique (immédiat), Retours cadeaux (avoir uniquement).
ARTICLES ENDOMMAGÉS OU DÉFECTUEUX : Contactez le support sous 48 heures après livraison pour retour gratuit et remplacement gratuit.
ÉCHANGES : Échanges directs disponibles uniquement pour les vêtements et chaussures.""",
                ),
                ("policies/fr/returns/niveaux_client.txt", _CUSTOMER_TIERS_DOC_FR),
            ],
        },
    },
    "shipping": {
        "kb_id": "KB-SHIPPING-01",
        "index_name": "shipping-policy-index",
        "s3_prefix": "policies/shipping/",
        "documents": {
            "en": [
                (
                    "policies/shipping/shipping_policy.txt",
                    """Support Agent Shipping Policy (Updated Jan 2025)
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
                ("policies/shipping/customer_tiers.txt", _CUSTOMER_TIERS_DOC_EN),
            ],
            "fr": [
                (
                    "policies/fr/shipping/politique_livraison.txt",
                    """Politique de Livraison Support Agent (Mise à jour Janv 2025)
OPTIONS DE LIVRAISON NATIONALE :
- Livraison Standard (5 à 7 jours ouvrés) : Gratuite dès $50 d'achat, sinon $4.99.
- Livraison Rapide / Expédiée (2 à 3 jours ouvrés) : $9.99 (GRATUITE pour les clients Premium).
- Livraison Lendemain / Express 24h (jour ouvré suivant) : $24.99.
- Livraison le jour même (métropoles éligibles) : $14.99.
LIVRAISON INTERNATIONALE : Expédition dans plus de 50 pays (7 à 21 jours ouvrés). Droits de douane et taxes à la charge du destinataire.
TRAITEMENT DES COMMANDES : Commandes passées avant 14h00 EST traitées le jour même ; après 14h00 ou le week-end traitées le jour ouvré suivant.
SUIVI : Numéro de suivi envoyé par e-mail sous 24 heures après l'expédition.
COLIS PERDUS OU RETARDÉS : Réclamation possible sous 30 jours après la date de livraison prévue. Le transporteur effectue jusqu'à 3 tentatives de livraison.""",
                ),
                ("policies/fr/shipping/niveaux_client.txt", _CUSTOMER_TIERS_DOC_FR),
            ],
        },
    },
    "warranty": {
        "kb_id": "KB-WARRANTY-01",
        "index_name": "warranty-policy-index",
        "s3_prefix": "policies/warranty/",
        "documents": {
            "en": [
                (
                    "policies/warranty/warranty_policy.txt",
                    """Support Agent Warranty Policy (Updated Jan 2025)
STANDARD WARRANTY: 1-year limited warranty against manufacturing defects on all products; Electronics carry a 2-year warranty.
PREMIUM CUSTOMER WARRANTY: Premium tier customers receive an automatic 3-year warranty on all Electronics.
WARRANTY COVERAGE: Covers manufacturing defects, hardware failures under normal use, defective materials.
NOT COVERED: Accidents, misuse, negligence, normal wear and tear, water damage (unless rated waterproof), unauthorized repairs, cosmetic scratches/dents.
WARRANTY CLAIMS: Contact support with proof of purchase + defect description; team assesses within 2 business days; repair, replace, or refund at discretion.
EXTENDED WARRANTY: Support Agent Protection Plans available for 2 or 3 years (covers accidental damage; must be purchased within 30 days of order).""",
                ),
                ("policies/warranty/customer_tiers.txt", _CUSTOMER_TIERS_DOC_EN),
            ],
            "fr": [
                (
                    "policies/fr/warranty/politique_garantie.txt",
                    """Politique de Garantie Support Agent (Mise à jour Janv 2025)
GARANTIE STANDARD : Garantie limitée de 1 an contre les défauts de fabrication sur tous les produits ; l'électronique bénéficie d'une garantie de 2 ans.
GARANTIE CLIENT PREMIUM : Les clients Premium bénéficient automatiquement d'une garantie de 3 ans sur toute l'électronique.
COUVERTURE DE LA GARANTIE : Couvre les défauts de fabrication, pannes matérielles en usage normal et matériaux défectueux.
EXCLUSIONS : Accidents, mauvaise utilisation, négligence, usure normale, dégâts des eaux (sauf mention étanche), réparations non autorisées, rayures cosmétiques.
RÉCLAMATION SOUS GARANTIE : Contactez le support avec preuve d'achat et description du défaut ; évaluation sous 2 jours ouvrés ; réparation, remplacement ou remboursement.
EXTENSION DE GARANTIE : Plans de Protection Support Agent de 2 ou 3 ans (couvrent les dommages accidentels ; achat sous 30 jours après la commande).""",
                ),
                ("policies/fr/warranty/niveaux_client.txt", _CUSTOMER_TIERS_DOC_FR),
            ],
        },
    },
}

STOPWORDS = {
    "the", "and", "for", "with", "what", "how", "are", "you", "your", "can", "does",
    "les", "des", "une", "pour", "avec", "est", "sont", "que", "qui", "dans", "sur",
    "from", "this", "that", "have", "about", "into", "their", "they", "will", "not",
    "quel", "quels", "quelle", "quelles", "quoi", "comment", "est-ce",
    "policy", "politique", "policies", "politiques", "what's", "tell", "explain",
    "conditions", "rules", "règles", "mon", "mes", "votre", "vos", "nos", "our",
}

_BILINGUAL_SYNONYMS = {
    "retour": {"return", "returns", "retour", "retours", "remboursement", "délai"},
    "retours": {"return", "returns", "retour", "retours", "délai"},
    "remboursement": {"refund", "remboursement", "remboursements", "credit", "avoir"},
    "livraison": {"shipping", "delivery", "livraison", "expédition", "expedition", "rapide"},
    "expedition": {"shipping", "delivery", "livraison", "expédition", "rapide"},
    "garantie": {"warranty", "garantie", "protection", "electronics", "électronique"},
    "warranty": {"warranty", "garantie", "protection", "electronics"},
    "shipping": {"shipping", "delivery", "expedited", "overnight", "livraison"},
    "return": {"return", "returns", "refund", "window", "retour"},
    "refund": {"refund", "return", "remboursement", "approval"},
    "frais": {"tarifs", "livraison", "gratuite", "shipping", "rates", "free"},
    "cout": {"tarifs", "livraison", "gratuite", "shipping", "rates"},
    "cost": {"shipping", "rates", "free", "price"},
    "fee": {"shipping", "rates", "free"},
    "delai": {"délai", "jours", "window", "days", "30", "60"},
    "long": {"window", "days", "business", "30", "60"},
    "premium": {"premium", "60-day", "60", "expedited", "3-year", "rapide", "gratuite"},
    "standard": {"standard", "30-day", "30", "1-year", "2-year"},
    "tier": {"tier", "niveaux", "niveau", "premium", "standard", "benefits", "avantages", "conditions", "requirements"},
    "niveau": {"tier", "niveaux", "niveau", "premium", "standard", "avantages", "conditions"},
    "qualify": {"requirements", "spend", "$500", "orders", "premium", "conditions"},
    "obtenir": {"conditions", "dépenser", "$500", "commandes", "premium"},
    "statut": {"statut", "niveau", "tier", "premium", "standard", "conditions"},
    "benefit": {"benefits", "avantages", "premium", "standard"},
    "avantage": {"benefits", "avantages", "premium", "standard"},
    "seuil": {"seuil", "approbation", "threshold", "approval", "$100.00"},
    "threshold": {"threshold", "approval", "seuil", "$100.00"},
    "dommag": {"damaged", "defective", "endommagés", "défectueux", "remplacement", "replacement"},
    "damag": {"damaged", "defective", "endommagés", "défectueux", "replacement"},
    "lost": {"lost", "perdus", "carrier", "transporteur"},
    "perdu": {"lost", "perdus", "transporteur", "colis"},
}


def _tokenize(text: str) -> set:
    words = re.findall(r"[a-zA-Z0-9éèêëàâäùûüçîïôö]{3,}", text.lower())
    return {w for w in words if w not in STOPWORDS}


def _expand_tokens(tokens: set) -> set:
    expanded = set(tokens)
    for key, extra in _BILINGUAL_SYNONYMS.items():
        if any(key in t for t in tokens):
            expanded.update(extra)
    return expanded


def _query_single_kb(domain: str, query: str, language: str) -> Tuple[str, Dict[str, Any]]:
    """Retrieve the best matching chunks from a single Knowledge Base domain in `language`."""
    t0 = time.perf_counter()
    kb = KNOWLEDGE_BASES[domain]
    q_tokens = _tokenize(query)
    expanded_tokens = _expand_tokens(q_tokens)

    docs = kb["documents"].get(language) or kb["documents"]["en"]
    passages: List[Dict[str, Any]] = []
    matched_q_tokens = set()

    for source_path, full_text in docs:
        paragraphs = [p.strip() for p in full_text.split("\n") if p.strip()]
        for para in paragraphs:
            p_tokens = _tokenize(para)
            overlap = expanded_tokens.intersection(p_tokens)
            if overlap:
                direct_hits = q_tokens.intersection(p_tokens)
                matched_q_tokens.update(direct_hits)
                # Score normalized against smaller denominator so multi-domain questions aren't penalized
                denom = max(min(len(expanded_tokens), 6), 1)
                score = round(min(1.0, len(overlap) / denom), 3)
                passages.append({"source": source_path, "score": score, "text": para})

    passages.sort(key=lambda x: x["score"], reverse=True)
    if passages:
        top_passages = passages[:6]
        best_score = top_passages[0]["score"]
    else:
        top_passages = [
            {"source": docs[0][0], "score": 0.0, "text": docs[0][1][:450]}
        ]
        best_score = 0.0

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    return domain, {
        "domain": domain,
        "kb_id": kb["kb_id"],
        "index_name": kb["index_name"],
        "elapsed_ms": elapsed_ms,
        "best_score": best_score,
        "matched_tokens": sorted(matched_q_tokens),
        "passages": top_passages,
    }


def search_all_policies_parallel(
    query: str,
    language: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Query Returns, Shipping, and Warranty Knowledge Bases IN PARALLEL
    using ThreadPoolExecutor(max_workers=3) and as_completed().
    """
    lang = language or detect_language(query)
    if lang not in ("fr", "en"):
        lang = "en"

    t_start = time.perf_counter()
    results: Dict[str, Dict[str, Any]] = {}

    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = {
            executor.submit(_query_single_kb, domain, query, lang): domain
            for domain in ("returns", "shipping", "warranty")
        }
        for future in as_completed(futures):
            domain, data = future.result()
            results[domain] = data

    total_ms = round((time.perf_counter() - t_start) * 1000, 1)

    q_tokens = _tokenize(query)
    all_matched_tokens = set()
    citations: List[str] = []
    best_scores: List[float] = []

    combined_lines = []
    for domain in ("returns", "shipping", "warranty"):
        kb_data = results[domain]
        all_matched_tokens.update(kb_data.get("matched_tokens", []))
        best_scores.append(float(kb_data.get("best_score", 0.0)))
        combined_lines.append(
            f"=== {domain.upper()} KB ({kb_data['kb_id']} / {kb_data['index_name']} | {lang.upper()}) ==="
        )
        for p in kb_data["passages"]:
            if p["score"] > 0 and p["source"] not in citations:
                citations.append(p["source"])
            combined_lines.append(f"[{p['source']}] {p['text']}")

    max_score = max(best_scores) if best_scores else 0.0
    if max_score == 0.0 or not q_tokens:
        retrieval_score = 0.2 if max_score == 0.0 else 0.75
    else:
        coverage = len(all_matched_tokens) / max(len(q_tokens), 1)
        # Calibrate: strong topical hits across KBs yield 0.75–0.98; weak partial hits yield 0.25–0.55
        raw = 0.55 * max_score + 0.45 * coverage
        if raw >= 0.45:
            retrieval_score = round(min(0.98, 0.72 + (raw - 0.45) * 0.48), 3)
        else:
            retrieval_score = round(max(0.15, raw), 3)

    return {
        "total_elapsed_ms": total_ms,
        "language": lang,
        "retrieval_score": retrieval_score,
        "citations": citations,
        "domains": results,
        "combined_context": "\n".join(combined_lines),
    }
