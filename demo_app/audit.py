"""
audit.py
========
Append-Only, PII-Masked Enterprise Audit Log for Support Agent.

Every security event, agent routing decision, tool invocation, guardrail action,
escalation, refund decision, and GDPR erasure is recorded immutably with `trace_id`.
SQLite triggers (`trg_audit_no_update`, `trg_audit_no_delete`) enforce append-only
integrity at the database layer; this module deliberately exposes NO update or delete APIs.
"""

import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from demo_app import database, guardrail


def mask_pii(value: Any) -> Any:
    """Recursively redact sensitive PII (credit cards, SSNs, emails, phones) in inputs/outputs."""
    if value is None:
        return None
    if isinstance(value, str):
        masked, _ = guardrail.mask_pii_text(value, mask_emails=True, mask_phones=True)
        return masked
    if isinstance(value, dict):
        return {str(k): mask_pii(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [mask_pii(item) for item in value]
    return value


def record_audit(
    trace_id: str,
    session_id: str,
    actor_id: str,
    actor_role: str,
    action: str,
    tool_name: str,
    input_data: Any,
    output_data: Any,
    decision: str,
    latency_ms: float = 0.0,
) -> int:
    """Append an immutable, PII-masked audit log entry linked to `trace_id`."""
    now = datetime.now(timezone.utc).isoformat()
    masked_in = json.dumps(mask_pii(input_data), ensure_ascii=False, default=str)[:4000]
    masked_out = json.dumps(mask_pii(output_data), ensure_ascii=False, default=str)[:4000]

    conn = database._connect()
    try:
        cur = conn.execute(
            """
            INSERT INTO audit_log
            (timestamp, trace_id, session_id, actor_id, actor_role, action, tool_name,
             input_masked_json, output_masked_json, decision, latency_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now,
                trace_id or "no-trace",
                session_id or "no-session",
                actor_id or "anonymous",
                actor_role or "unknown",
                action,
                tool_name,
                masked_in,
                masked_out,
                decision,
                round(float(latency_ms), 2),
            ),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def list_audit_logs(
    limit: int = 100,
    trace_id: Optional[str] = None,
    action: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Read audit log entries in reverse chronological order."""
    conn = database._connect()
    try:
        clauses = []
        params: List[Any] = []
        if trace_id:
            clauses.append("trace_id = ?")
            params.append(trace_id)
        if action:
            clauses.append("action = ?")
            params.append(action)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        rows = conn.execute(
            f"SELECT * FROM audit_log {where_sql} ORDER BY id DESC LIMIT ?",
            tuple(params),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()
