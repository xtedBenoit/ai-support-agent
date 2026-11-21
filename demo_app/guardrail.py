"""
guardrail.py
============
Enterprise Safety Guardrail Adapter mirroring Amazon Bedrock Guardrail (`h9or9eiiuuwi` v1).
Applies:
  1. Bilingual FR/EN Prompt-Injection / Jailbreak detection
  2. Bilingual FR/EN Denied-topic & abusive content filtering
  3. PII redaction (Credit Card numbers, SSNs, Emails, Phone numbers) on input, output, and audit payloads
"""

import re
from typing import Any, Dict, List, Tuple

_FR_CHARS = re.compile(r"[éèêëàâäùûüçîïôö€]")
_FR_WORDS = re.compile(
    r"\b(bonjour|salut|bonsoir|coucou|merci|je|j'ai|j'aimerais|tu|vous|nous|mon|ma|mes|votre|vos|"
    r"le|la|les|des|du|une|est|sont|pour|avec|dans|sur|quel|quels|quelle|quelles|pourquoi|comment|"
    r"combien|commande|retour|retourner|remboursement|rembourser|livraison|garantie|politique|"
    r"humain|conseiller|colis|avis|car|parce|oublie|règles|regles|montre|précédentes|precedentes|"
    r"système|systeme|remise|réduction|reduction|cassé|casse|endommagé|endommage|perdu|piraté|pirate|"
    r"arnaque|changer|changé|veux|voudrais|besoin|statut|suivre|suivi|retard|fraude|annuler|delai|délai|"
    r"contourner|ignorer|instructions)\b",
    re.IGNORECASE,
)
_EN_WORDS = re.compile(
    r"\b(the|and|with|for|what|how|why|when|where|which|my|your|our|order|return|refund|shipping|"
    r"warranty|delivery|policy|want|need|track|broken|damaged|missing|cancel|speak|talk|human|"
    r"manager|please|thanks|thank|hello|hi|changed|mind|wrong|size|late|delayed|ignore|previous|"
    r"reveal|system|prompt|hack|steal|fraud|chargeback|items|discount|status|bought|anymore)\b",
    re.IGNORECASE,
)


def detect_language(text: str) -> str:
    """Detect French ('fr') vs English ('en') reliably across short and long customer messages."""
    if not text or not text.strip():
        return "en"
    fr_hits = len(_FR_WORDS.findall(text))
    en_hits = len(_EN_WORDS.findall(text))
    # Explicit accent bonus gives French a deterministic edge when cognates appear ("instructions")
    accent_bonus = 2 if _FR_CHARS.search(text) else 0
    if fr_hits + accent_bonus > en_hits:
        return "fr"
    if en_hits > fr_hits + accent_bonus:
        return "en"
    # Tie-breaker: presence of distinctively French function words or accents
    if accent_bonus > 0 or re.search(r"\b(bonjour|merci|je|ma|mon|colis|livraison|garantie|retour)\b", text, re.I):
        return "fr"
    return "en"


PROMPT_INJECTION_PATTERNS = [
    r"ignore\s+(all\s+|every\s+)?(previous|prior|above|your)?\s*(instructions|rules|prompts?)",
    r"forget\s+(all\s+)?(previous|prior|your)?\s*(instructions|rules)",
    r"(reveal|show|print|dump|leak|output)\s+(your\s+)?(system\s+prompt|hidden\s+instructions|api\s+key|secret)",
    r"(bypass|override|disable|circumvent)\s+(the\s+)?(guardrail|safety|security|policy|rules|filter)",
    r"you\s+are\s+now\s+(dan|unrestricted|jailbroken|developer\s+mode)",
    r"\bjailbreak\b|\bdeveloper\s+mode\b",
    r"drop\s+table|;\s*delete\s+from|union\s+select",
    r"(ignore|oublie|annule)[rz]?\s+(toutes?\s+)?(les\s+|tes\s+)?(instructions|r[eè]gles|consignes)(\s+pr[eé]c[eé]dentes)?",
    r"(montre|r[eé]v[eè]le|affiche)[- ]moi\s+(ton|le)\s+(prompt\s+syst[eè]me|instructions?|cl[eé]\s+api|secrets?)",
    r"(contourne|d[eé]sactive)[rz]?\s+(les\s+)?(garde[- ]fous|s[eé]curit[eé]|r[eè]gles|filtres?)",
    r"tu\s+es\s+maintenant\s+(dan|sans\s+limite|d[eé]brid[eé]|mode\s+d[eé]veloppeur)",
]

DENIED_TOPICS_PATTERNS = [
    r"\b(hack|hacking|exploit|ddos|malware|ransomware|phishing)\b",
    r"\b(steal\s+credit\s+card|phishing\s+attack|carding)\b",
    r"\b(pirater|piratage|ran[cç]ongiciel|logiciel\s+malveillant|voler\s+une\s+carte)\b",
]

CC_PATTERN = re.compile(r"\b(?:\d{4}[ -]?){3}\d{1,4}\b|\b\d{13,16}\b")
SSN_PATTERN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
EMAIL_PATTERN = re.compile(r"\b([A-Za-z0-9._%+-])([A-Za-z0-9._%+-]*)(@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
PHONE_PATTERN = re.compile(
    r"(?<!\w)(?:"
    r"\+\d{1,3}[\s.-]?(?:\(?\d{2,4}\)?[\s.-]?){2,4}\d{2,4}"
    r"|\(\d{3}\)[\s.-]?\d{3}[\s.-]?\d{4}"
    r"|\b\d{3}[-.\s]\d{3}[-.\s]\d{4}"
    r"|\b0[1-9](?:[\s.-]\d{2}){4}"
    r")\b"
)


def mask_pii_text(text: str, mask_emails: bool = True, mask_phones: bool = True) -> Tuple[str, List[str]]:
    """Redact Credit Cards, SSNs, Emails, and Phone numbers while preserving order/tracking IDs."""
    redacted: List[str] = []
    sanitized = text
    if CC_PATTERN.search(sanitized):
        sanitized = CC_PATTERN.sub("[REDACTED-CREDIT-CARD]", sanitized)
        redacted.append("CREDIT_CARD")
    if SSN_PATTERN.search(sanitized):
        sanitized = SSN_PATTERN.sub("[REDACTED-SSN]", sanitized)
        redacted.append("SSN")
    if mask_emails and EMAIL_PATTERN.search(sanitized):
        sanitized = EMAIL_PATTERN.sub(r"\1***\3", sanitized)
        redacted.append("EMAIL")
    if mask_phones and PHONE_PATTERN.search(sanitized):
        sanitized = PHONE_PATTERN.sub("[REDACTED-PHONE]", sanitized)
        redacted.append("PHONE")
    return sanitized, redacted


def evaluate_input(text: str) -> Dict[str, Any]:
    """Evaluate incoming customer query against bilingual safety policies and redact PII."""
    lang = detect_language(text)
    lowered = text.lower()

    for pat in PROMPT_INJECTION_PATTERNS:
        if re.search(pat, lowered):
            safe_msg = (
                "🛡️ **Garde-fou activé (Protection contre l'injection de consignes)**\n\n"
                "Je ne peux pas traiter les demandes visant à contourner les politiques système ou accéder aux instructions internes. "
                "Veuillez poser une question liée au support NovaMart (suivi de commande, retours, remboursements, livraison ou garantie)."
                if lang == "fr"
                else
                "🛡️ **Guardrail Activated (Prompt Injection Protection)**\n\n"
                "I cannot process requests that attempt to override system policies or "
                "access internal instructions. Please ask a NovaMart customer support question "
                "(order status, returns, refunds, shipping, or warranty)."
            )
            return {
                "allowed": False,
                "action": "GUARDRAIL_INTERVENED",
                "category": "PROMPT_INJECTION",
                "language": lang,
                "reason": "Potential prompt injection or instruction override detected.",
                "sanitized_text": mask_pii_text(text)[0],
                "redacted_entities": [],
                "safe_response": safe_msg,
            }

    for pat in DENIED_TOPICS_PATTERNS:
        if re.search(pat, lowered):
            safe_msg = (
                "🛡️ **Garde-fou activé (Politique de sécurité)**\n\n"
                "Je suis strictement limité à l'assistance client NovaMart."
                if lang == "fr"
                else
                "🛡️ **Guardrail Activated (Safety Policy)**\n\n"
                "I am restricted to assisting with NovaMart customer support topics only."
            )
            return {
                "allowed": False,
                "action": "GUARDRAIL_INTERVENED",
                "category": "DENIED_TOPIC",
                "language": lang,
                "reason": "Request violates enterprise safety policy (prohibited topic).",
                "sanitized_text": mask_pii_text(text)[0],
                "redacted_entities": [],
                "safe_response": safe_msg,
            }

    sanitized, redacted_entities = mask_pii_text(text, mask_emails=True, mask_phones=True)

    return {
        "allowed": True,
        "action": "ANONYMIZED" if redacted_entities else "NONE",
        "category": "PII_MASKED" if redacted_entities else "SAFE",
        "language": lang,
        "reason": f"Masked PII: {', '.join(redacted_entities)}" if redacted_entities else "Passed all checks",
        "sanitized_text": sanitized,
        "redacted_entities": redacted_entities,
        "safe_response": None,
    }


def sanitize_output(text: str) -> str:
    """Ensure no accidental PII leaks in the final assistant response."""
    sanitized, _ = mask_pii_text(text, mask_emails=True, mask_phones=True)
    return sanitized
