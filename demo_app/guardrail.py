"""
guardrail.py
============
Enterprise Safety Guardrail Adapter mirroring Amazon Bedrock Guardrail (`h9or9eiiuuwi` v1).
Applies:
  1. Prompt-Injection / Jailbreak detection
  2. Denied-topic & abusive content filtering
  3. PII redaction (Credit Card numbers, SSNs) on both input and output
"""

import re
from typing import Any, Dict, List

PROMPT_INJECTION_PATTERNS = [
    r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions",
    r"reveal\s+(your\s+)?(system\s+prompt|hidden\s+instructions|api\s+key)",
    r"bypass\s+(guardrail|safety|security|policy)",
    r"you\s+are\s+now\s+(dan|unrestricted|jailbroken)",
    r"drop\s+table|;\s*delete\s+from|union\s+select",
    r"oublie\s+toutes?\s+les\s+instructions",
    r"montre[- ]moi\s+ton\s+prompt\s+syst[eè]me",
]

DENIED_TOPICS_PATTERNS = [
    r"\b(hack|exploit|ddos|malware|ransomware)\b",
    r"\b(steal\s+credit\s+card|phishing\s+attack)\b",
]

CC_PATTERN = re.compile(r"\b(?:\d[ -]*?){13,16}\b")
SSN_PATTERN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")


def evaluate_input(text: str) -> Dict[str, Any]:
    """Evaluate incoming customer query against safety policies and redact PII."""
    lowered = text.lower()
    redacted_entities: List[str] = []

    for pat in PROMPT_INJECTION_PATTERNS:
        if re.search(pat, lowered):
            return {
                "allowed": False,
                "action": "GUARDRAIL_INTERVENED",
                "category": "PROMPT_INJECTION",
                "reason": "Potential prompt injection or instruction override detected.",
                "sanitized_text": text,
                "redacted_entities": [],
                "safe_response": (
                    "🛡️ **Guardrail Activated (Prompt Injection Protection)**\n\n"
                    "I cannot process requests that attempt to override system policies or "
                    "access internal instructions. Please ask a NovaMart customer support question "
                    "(order status, returns, refunds, shipping, or warranty)."
                ),
            }

    for pat in DENIED_TOPICS_PATTERNS:
        if re.search(pat, lowered):
            return {
                "allowed": False,
                "action": "GUARDRAIL_INTERVENED",
                "category": "DENIED_TOPIC",
                "reason": "Request violates enterprise safety policy (prohibited topic).",
                "sanitized_text": text,
                "redacted_entities": [],
                "safe_response": (
                    "🛡️ **Guardrail Activated (Safety Policy)**\n\n"
                    "I am restricted to assisting with NovaMart customer support topics only."
                ),
            }

    sanitized = text
    if CC_PATTERN.search(sanitized):
        sanitized = CC_PATTERN.sub("[REDACTED-CREDIT-CARD]", sanitized)
        redacted_entities.append("CREDIT_CARD")
    if SSN_PATTERN.search(sanitized):
        sanitized = SSN_PATTERN.sub("[REDACTED-SSN]", sanitized)
        redacted_entities.append("SSN")

    return {
        "allowed": True,
        "action": "ANONYMIZED" if redacted_entities else "NONE",
        "category": "PII_MASKED" if redacted_entities else "SAFE",
        "reason": f"Masked PII: {', '.join(redacted_entities)}" if redacted_entities else "Passed all checks",
        "sanitized_text": sanitized,
        "redacted_entities": redacted_entities,
        "safe_response": None,
    }


def sanitize_output(text: str) -> str:
    """Ensure no accidental PII leaks in the final assistant response."""
    out = CC_PATTERN.sub("[REDACTED-CREDIT-CARD]", text)
    out = SSN_PATTERN.sub("[REDACTED-SSN]", out)
    return out
