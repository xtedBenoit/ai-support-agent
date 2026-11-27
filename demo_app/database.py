"""
database.py
===========
SQLite Adapter mirroring the AWS DynamoDB tables from `infrastructure/cloudformation_stack.yaml`
plus production persistence tables:
  - customers             (mirrors support-agent-customers)
  - orders                (mirrors support-agent-orders)
  - workflow_state        (mirrors support-agent-workflow-state WITH Optimistic Locking)
  - session_messages      (short-term multi-turn history)
  - support_tickets       (enriched human escalation queue with intent/emotion/confidence/transcript)
  - refund_approvals      (HITL approval queue for refunds > $100 threshold)
  - audit_log             (STRICT APPEND-ONLY audit trail with DB triggers preventing UPDATE/DELETE)
  - customer_memory       (long-term preferences/facts with TTL + GDPR forget)
  - webhook_idempotency   (deduplication store for WhatsApp / Telegram / CRM webhooks)
  - conversation_metrics  (E2E & per-agent latency, autonomous resolution, cost, guardrail & eval tracking)

Seed data is 100% synthetic Support Agent e-commerce data (zero external/proprietary data).
"""

import json
import math
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

DB_PATH = Path(
    os.getenv("SUPPORT_AGENT_DB_PATH", str(Path(__file__).resolve().parent / "support_agent.db"))
)

CUSTOMERS = [
    {
        "customer_id": "CUST-001",
        "name": "Alice Johnson",
        "email": "alice@example.com",
        "tier": "Premium",
        "account_created": "2021-03-15",
        "total_orders": 47,
        "preferred_contact": "email",
    },
    {
        "customer_id": "CUST-002",
        "name": "Bob Smith",
        "email": "bob@example.com",
        "tier": "Standard",
        "account_created": "2022-08-01",
        "total_orders": 12,
        "preferred_contact": "phone",
    },
    {
        "customer_id": "CUST-003",
        "name": "Carol Davis",
        "email": "carol@example.com",
        "tier": "Premium",
        "account_created": "2020-11-20",
        "total_orders": 103,
        "preferred_contact": "email",
    },
    {
        "customer_id": "CUST-004",
        "name": "David Lee",
        "email": "david@example.com",
        "tier": "Standard",
        "account_created": "2023-01-07",
        "total_orders": 5,
        "preferred_contact": "email",
    },
]

ORDERS_SPEC = [
    ("CUST-001", "ORD-27176", "Wireless Headphones Pro", "Electronics", 149.99, 1, "delivered", 12),
    ("CUST-001", "ORD-27177", "Smart Watch Series 5", "Electronics", 299.99, 1, "shipped", 3),
    ("CUST-001", "ORD-27180", "Coffee Maker Deluxe", "Appliances", 79.99, 1, "delivered", 95),
    ("CUST-002", "ORD-28001", "Mechanical Keyboard K2", "Electronics", 89.99, 1, "delivered", 45),
    ("CUST-002", "ORD-28002", "Running Shoes X200", "Footwear", 89.99, 2, "delivered", 8),
    ("CUST-002", "ORD-28003", "Desk Lamp LED", "Home", 29.99, 1, "processing", 1),
    ("CUST-003", "ORD-29001", "Laptop UltraBook 14", "Electronics", 1099.00, 1, "delivered", 40),
    ("CUST-003", "ORD-29002", "Backpack Explorer", "Accessories", 59.99, 1, "delivered", 70),
    ("CUST-003", "ORD-29003", "Bluetooth Speaker", "Electronics", 49.99, 1, "cancelled", 15),
    ("CUST-004", "ORD-30001", "Phone Case Slim", "Accessories", 19.99, 1, "delivered", 20),
    ("CUST-004", "ORD-30002", "Yoga Mat Premium", "Sports", 34.99, 1, "shipped", 2),
]


class OptimisticLockError(RuntimeError):
    """Raised when a concurrent workflow_state write detects a stale version."""


def set_db_path(path: Path) -> None:
    """Override the SQLite database path (used by isolated test suites and evaluators)."""
    global DB_PATH
    DB_PATH = Path(path)


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def _migrate_table_columns(
    cur: sqlite3.Cursor,
    table_name: str,
    desired_columns: List[tuple[str, str]],
) -> None:
    """Safely add missing columns during non-destructive schema upgrades."""
    existing_cols = {
        row["name"]
        for row in cur.execute(f"PRAGMA table_info({table_name})").fetchall()
    }
    for col_name, col_def in desired_columns:
        if col_name not in existing_cols:
            cur.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}")


def _migrate_support_tickets(cur: sqlite3.Cursor) -> None:
    """Safely add P0/P1 & CRM adapter columns to an existing support_tickets table."""
    _migrate_table_columns(
        cur,
        "support_tickets",
        [
            ("intent", "TEXT DEFAULT 'human_escalation'"),
            ("emotion", "TEXT DEFAULT 'neutral'"),
            ("confidence_score", "REAL DEFAULT 0.5"),
            ("fraud_flag", "INTEGER DEFAULT 0"),
            ("escalation_reason", "TEXT DEFAULT ''"),
            ("transcript_json", "TEXT DEFAULT '[]'"),
            ("assigned_to", "TEXT DEFAULT 'human-queue'"),
            ("resolved_by", "TEXT"),
            ("resolution_note", "TEXT"),
            ("resolved_at", "TEXT"),
            ("crm_provider", "TEXT DEFAULT 'local'"),
            ("crm_external_id", "TEXT"),
            ("crm_external_url", "TEXT"),
            ("crm_sync_status", "TEXT DEFAULT 'LOCAL_ONLY'"),
            ("crm_payload_json", "TEXT DEFAULT '{}'"),
        ],
    )


def _migrate_refund_approvals(cur: sqlite3.Cursor) -> None:
    """Safely add CRM adapter columns to an existing refund_approvals table."""
    _migrate_table_columns(
        cur,
        "refund_approvals",
        [
            ("crm_provider", "TEXT"),
            ("crm_external_id", "TEXT"),
            ("crm_external_url", "TEXT"),
        ],
    )


def _migrate_conversation_metrics(cur: sqlite3.Cursor) -> None:
    """Safely add FinOps token & baseline savings columns to conversation_metrics."""
    _migrate_table_columns(
        cur,
        "conversation_metrics",
        [
            ("finops_tier", "TEXT DEFAULT 'TIER_0_ZERO_TOKEN'"),
            ("prompt_tokens", "INTEGER DEFAULT 0"),
            ("completion_tokens", "INTEGER DEFAULT 0"),
            ("cache_hit", "INTEGER DEFAULT 0"),
            ("naive_baseline_cost_usd", "REAL DEFAULT 0.01245"),
        ],
    )


def init_db() -> None:
    """Create tables, append-only triggers, safe migrations, and synthetic seed data."""
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS customers (
                customer_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                email TEXT NOT NULL,
                tier TEXT NOT NULL,
                account_created TEXT NOT NULL,
                total_orders INTEGER NOT NULL,
                preferred_contact TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                customer_id TEXT NOT NULL,
                product_name TEXT NOT NULL,
                product_category TEXT NOT NULL,
                price REAL NOT NULL,
                quantity INTEGER NOT NULL,
                status TEXT NOT NULL,
                order_date TEXT NOT NULL,
                estimated_delivery TEXT NOT NULL,
                tracking_number TEXT NOT NULL,
                days_ago INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS workflow_state (
                session_id TEXT PRIMARY KEY,
                customer_id TEXT NOT NULL,
                state_json TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS session_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS support_tickets (
                ticket_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                customer_id TEXT NOT NULL,
                priority TEXT NOT NULL,
                category TEXT NOT NULL,
                summary TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'OPEN',
                created_at TEXT NOT NULL,
                intent TEXT DEFAULT 'human_escalation',
                emotion TEXT DEFAULT 'neutral',
                confidence_score REAL DEFAULT 0.5,
                fraud_flag INTEGER DEFAULT 0,
                escalation_reason TEXT DEFAULT '',
                transcript_json TEXT DEFAULT '[]',
                assigned_to TEXT DEFAULT 'human-queue',
                resolved_by TEXT,
                resolution_note TEXT,
                resolved_at TEXT,
                crm_provider TEXT DEFAULT 'local',
                crm_external_id TEXT,
                crm_external_url TEXT,
                crm_sync_status TEXT DEFAULT 'LOCAL_ONLY',
                crm_payload_json TEXT DEFAULT '{}'
            );

            CREATE TABLE IF NOT EXISTS refund_approvals (
                approval_id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                customer_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                trace_id TEXT NOT NULL,
                product_name TEXT NOT NULL,
                amount REAL NOT NULL,
                reason TEXT NOT NULL,
                status TEXT NOT NULL,
                return_reference TEXT,
                decided_by TEXT,
                decision_note TEXT,
                created_at TEXT NOT NULL,
                decided_at TEXT,
                crm_provider TEXT,
                crm_external_id TEXT,
                crm_external_url TEXT
            );

            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                trace_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                actor_id TEXT NOT NULL,
                actor_role TEXT NOT NULL,
                action TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                input_masked_json TEXT NOT NULL,
                output_masked_json TEXT NOT NULL,
                decision TEXT NOT NULL,
                latency_ms REAL DEFAULT 0.0
            );

            CREATE TRIGGER IF NOT EXISTS trg_audit_no_update
            BEFORE UPDATE ON audit_log
            BEGIN
                SELECT RAISE(ABORT, 'audit_log is append-only: UPDATE forbidden');
            END;

            CREATE TRIGGER IF NOT EXISTS trg_audit_no_delete
            BEFORE DELETE ON audit_log
            BEGIN
                SELECT RAISE(ABORT, 'audit_log is append-only: DELETE forbidden');
            END;

            CREATE TABLE IF NOT EXISTS customer_memory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_id TEXT NOT NULL,
                memory_key TEXT NOT NULL,
                memory_value TEXT NOT NULL,
                source_session_id TEXT,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                UNIQUE(customer_id, memory_key)
            );

            CREATE TABLE IF NOT EXISTS webhook_idempotency (
                channel TEXT NOT NULL,
                message_id TEXT NOT NULL,
                customer_id TEXT NOT NULL,
                response_json TEXT NOT NULL,
                processed_at TEXT NOT NULL,
                PRIMARY KEY (channel, message_id)
            );

            CREATE TABLE IF NOT EXISTS conversation_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                trace_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                customer_id TEXT NOT NULL,
                language TEXT NOT NULL,
                intent TEXT NOT NULL,
                emotion TEXT NOT NULL,
                fraud_flag INTEGER NOT NULL DEFAULT 0,
                confidence_score REAL NOT NULL,
                autonomous_resolved INTEGER NOT NULL,
                escalated INTEGER NOT NULL,
                guardrail_intervened INTEGER NOT NULL,
                tool_error INTEGER NOT NULL,
                grounding_passed INTEGER NOT NULL,
                total_latency_ms REAL NOT NULL,
                agent_latencies_json TEXT NOT NULL,
                estimated_cost_usd REAL NOT NULL,
                finops_tier TEXT DEFAULT 'TIER_0_ZERO_TOKEN',
                prompt_tokens INTEGER DEFAULT 0,
                completion_tokens INTEGER DEFAULT 0,
                cache_hit INTEGER DEFAULT 0,
                naive_baseline_cost_usd REAL DEFAULT 0.01245
            );

            CREATE TABLE IF NOT EXISTS response_cache (
                cache_key TEXT PRIMARY KEY,
                language TEXT NOT NULL,
                normalized_query TEXT NOT NULL,
                response_text TEXT NOT NULL,
                citations_json TEXT NOT NULL,
                retrieval_score REAL NOT NULL,
                hit_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS finops_config (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                daily_budget_usd REAL NOT NULL DEFAULT 5.0,
                monthly_budget_usd REAL NOT NULL DEFAULT 50.0,
                user_daily_token_cap INTEGER NOT NULL DEFAULT 15000,
                max_output_tokens INTEGER NOT NULL DEFAULT 450,
                zero_token_fastpath_enabled INTEGER NOT NULL DEFAULT 1,
                semantic_cache_enabled INTEGER NOT NULL DEFAULT 1,
                force_conservation_mode INTEGER NOT NULL DEFAULT 0,
                updated_by TEXT DEFAULT 'system',
                updated_at TEXT NOT NULL
            );
            """
        )

        _migrate_support_tickets(cur)
        _migrate_refund_approvals(cur)
        _migrate_conversation_metrics(cur)

        cur.execute(
            "INSERT OR IGNORE INTO finops_config (id, updated_at) VALUES (1, ?)",
            (datetime.now(timezone.utc).isoformat(),),
        )

        for c in CUSTOMERS:
            cur.execute(
                """
                INSERT OR REPLACE INTO customers
                (customer_id, name, email, tier, account_created, total_orders, preferred_contact)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    c["customer_id"],
                    c["name"],
                    c["email"],
                    c["tier"],
                    c["account_created"],
                    c["total_orders"],
                    c["preferred_contact"],
                ),
            )

        today = datetime.now(timezone.utc)
        for i, (cid, oid, product, cat, price, qty, status, days_ago) in enumerate(ORDERS_SPEC):
            order_date = today - timedelta(days=days_ago)
            est_delivery = order_date + timedelta(days=5)
            cur.execute(
                """
                INSERT OR REPLACE INTO orders
                (order_id, customer_id, product_name, product_category, price, quantity,
                 status, order_date, estimated_delivery, tracking_number, days_ago)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    oid,
                    cid,
                    product,
                    cat,
                    price,
                    qty,
                    status,
                    order_date.strftime("%Y-%m-%d"),
                    est_delivery.strftime("%Y-%m-%d"),
                    f"TRK{100000100 + i * 7919}",
                    days_ago,
                ),
            )
        conn.commit()
    finally:
        conn.close()


def get_all_customers_with_orders() -> List[Dict[str, Any]]:
    conn = _connect()
    try:
        customers = [dict(r) for r in conn.execute("SELECT * FROM customers ORDER BY customer_id").fetchall()]
        for c in customers:
            orders = [
                dict(o)
                for o in conn.execute(
                    "SELECT * FROM orders WHERE customer_id = ? ORDER BY order_id",
                    (c["customer_id"],),
                ).fetchall()
            ]
            c["orders"] = orders
        return customers
    finally:
        conn.close()


def get_customer(customer_id: str) -> Optional[Dict[str, Any]]:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM customers WHERE customer_id = ?", (customer_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_order(order_id: str) -> Optional[Dict[str, Any]]:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id.upper(),)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_order_for_customer(order_id: str, authenticated_customer_id: str) -> Dict[str, Any]:
    """
    Strictly enforce tenant/customer isolation on order lookups.
    Never exposes order details or owner identity when `order["customer_id"] != authenticated_customer_id`.
    """
    order = get_order(order_id)
    if not order:
        return {"found": False, "authorized": True, "order": None, "error": None}
    if order["customer_id"] != authenticated_customer_id:
        return {
            "found": True,
            "authorized": False,
            "order": None,
            "error": "CROSS_CUSTOMER_ACCESS_DENIED",
        }
    return {"found": True, "authorized": True, "order": order, "error": None}


def list_customer_orders(customer_id: str) -> List[Dict[str, Any]]:
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM orders WHERE customer_id = ? ORDER BY order_date DESC",
            (customer_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def init_workflow_state(session_id: str, customer_id: str, query: str) -> Dict[str, Any]:
    """Initialize a new workflow state row at version 0."""
    now = datetime.now(timezone.utc).isoformat()
    initial = {
        "session_id": session_id,
        "customer_id": customer_id,
        "query": query,
        "version": 0,
    }
    conn = _connect()
    try:
        conn.execute(
            """
            INSERT OR REPLACE INTO workflow_state (session_id, customer_id, state_json, version, updated_at)
            VALUES (?, ?, ?, 0, ?)
            """,
            (session_id, customer_id, json.dumps(initial), now),
        )
        conn.commit()
        return initial
    finally:
        conn.close()


def read_workflow_state(session_id: str) -> Optional[Dict[str, Any]]:
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT state_json, version FROM workflow_state WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if not row:
            return None
        data = json.loads(row["state_json"])
        data["version"] = row["version"]
        return data
    finally:
        conn.close()


def update_workflow_state_optimistic(
    session_id: str,
    agent_key: str,
    payload: Any,
    expected_version: int,
) -> Dict[str, Any]:
    """
    Optimistic Concurrency Control (mirrors DynamoDB ConditionExpression `version = :expected`).
    Increments `version` atomically only if the current row still matches `expected_version`.
    """
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT state_json, version FROM workflow_state WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if not row:
            raise OptimisticLockError(f"Workflow session '{session_id}' not found.")
        if row["version"] != expected_version:
            raise OptimisticLockError(
                f"Version conflict on session '{session_id}': expected {expected_version}, found {row['version']}"
            )

        state = json.loads(row["state_json"])
        new_version = expected_version + 1
        state[agent_key] = payload
        state["version"] = new_version
        now = datetime.now(timezone.utc).isoformat()

        cur = conn.execute(
            """
            UPDATE workflow_state
            SET state_json = ?, version = ?, updated_at = ?
            WHERE session_id = ? AND version = ?
            """,
            (json.dumps(state), new_version, now, session_id, expected_version),
        )
        conn.commit()
        if cur.rowcount != 1:
            raise OptimisticLockError(f"Concurrent update conflict on session '{session_id}'.")
        return state
    finally:
        conn.close()


def append_session_message(session_id: str, role: str, content: str) -> None:
    """Persist a conversation turn for multi-turn AgentCore Memory parity."""
    now = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    try:
        conn.execute(
            "INSERT INTO session_messages (session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (session_id, role, content, now),
        )
        conn.commit()
    finally:
        conn.close()


def get_session_messages(session_id: str, limit: int = 12) -> List[Dict[str, str]]:
    """Retrieve the most recent conversation turns for a session."""
    conn = _connect()
    try:
        rows = conn.execute(
            """
            SELECT role, content, created_at FROM session_messages
            WHERE session_id = ?
            ORDER BY id DESC LIMIT ?
            """,
            (session_id, limit),
        ).fetchall()
        return [
            {"role": r["role"], "content": r["content"], "created_at": r["created_at"]}
            for r in reversed(rows)
        ]
    finally:
        conn.close()


# ── Enriched Escalation Tickets ──────────────────────────────────────────────

def create_support_ticket(
    ticket_id: str,
    session_id: str,
    customer_id: str,
    priority: str,
    category: str,
    summary: str,
    intent: str = "human_escalation",
    emotion: str = "neutral",
    confidence_score: float = 0.5,
    fraud_flag: bool = False,
    escalation_reason: str = "",
    transcript_json: str = "[]",
    assigned_to: str = "human-queue",
) -> Dict[str, Any]:
    """Create an enriched escalated support ticket for human agent handoff."""
    now = datetime.now(timezone.utc).isoformat()
    fraud_int = 1 if fraud_flag else 0
    conn = _connect()
    try:
        conn.execute(
            """
            INSERT INTO support_tickets
            (ticket_id, session_id, customer_id, priority, category, summary, status, created_at,
             intent, emotion, confidence_score, fraud_flag, escalation_reason, transcript_json, assigned_to)
            VALUES (?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ticket_id,
                session_id,
                customer_id,
                priority,
                category,
                summary,
                now,
                intent,
                emotion,
                round(float(confidence_score), 3),
                fraud_int,
                escalation_reason,
                transcript_json,
                assigned_to,
            ),
        )
        conn.commit()
        return {
            "ticket_id": ticket_id,
            "session_id": session_id,
            "customer_id": customer_id,
            "priority": priority,
            "category": category,
            "summary": summary,
            "status": "OPEN",
            "created_at": now,
            "intent": intent,
            "emotion": emotion,
            "confidence_score": round(float(confidence_score), 3),
            "fraud_flag": bool(fraud_int),
            "escalation_reason": escalation_reason,
            "transcript_json": transcript_json,
            "assigned_to": assigned_to,
        }
    finally:
        conn.close()


def list_support_tickets(status: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
    conn = _connect()
    try:
        if status:
            rows = conn.execute(
                "SELECT * FROM support_tickets WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM support_tickets ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        result = []
        for r in rows:
            item = dict(r)
            item["fraud_flag"] = bool(item.get("fraud_flag", 0))
            result.append(item)
        return result
    finally:
        conn.close()


def resolve_support_ticket(
    ticket_id: str,
    resolved_by: str,
    resolution_note: str = "",
) -> Optional[Dict[str, Any]]:
    now = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    try:
        cur = conn.execute(
            """
            UPDATE support_tickets
            SET status = 'RESOLVED', resolved_by = ?, resolution_note = ?, resolved_at = ?
            WHERE ticket_id = ?
            """,
            (resolved_by, resolution_note, now, ticket_id),
        )
        conn.commit()
        if cur.rowcount == 0:
            return None
        row = conn.execute("SELECT * FROM support_tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
        item = dict(row)
        item["fraud_flag"] = bool(item.get("fraud_flag", 0))
        return item
    finally:
        conn.close()


def get_support_ticket(ticket_id: str) -> Optional[Dict[str, Any]]:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM support_tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
        if not row:
            return None
        item = dict(row)
        item["fraud_flag"] = bool(item.get("fraud_flag", 0))
        return item
    finally:
        conn.close()


def find_ticket_by_external_id(crm_external_id: str) -> Optional[Dict[str, Any]]:
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM support_tickets WHERE crm_external_id = ? ORDER BY created_at DESC LIMIT 1",
            (crm_external_id,),
        ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["fraud_flag"] = bool(item.get("fraud_flag", 0))
        return item
    finally:
        conn.close()


def update_ticket_crm_sync(
    ticket_id: str,
    crm_provider: str,
    crm_external_id: Optional[str],
    crm_external_url: Optional[str],
    crm_sync_status: str,
    crm_payload_json: str = "{}",
) -> Optional[Dict[str, Any]]:
    conn = _connect()
    try:
        cur = conn.execute(
            """
            UPDATE support_tickets
            SET crm_provider = ?, crm_external_id = ?, crm_external_url = ?,
                crm_sync_status = ?, crm_payload_json = ?
            WHERE ticket_id = ?
            """,
            (crm_provider, crm_external_id, crm_external_url, crm_sync_status, crm_payload_json, ticket_id),
        )
        conn.commit()
        if cur.rowcount == 0:
            return None
        row = conn.execute("SELECT * FROM support_tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
        item = dict(row)
        item["fraud_flag"] = bool(item.get("fraud_flag", 0))
        return item
    finally:
        conn.close()


# ── Refund HITL Approval Queue ───────────────────────────────────────────────

def create_refund_approval(
    approval_id: str,
    order_id: str,
    customer_id: str,
    session_id: str,
    trace_id: str,
    product_name: str,
    amount: float,
    reason: str,
    status: str,
    return_reference: Optional[str] = None,
    decided_by: Optional[str] = None,
    decision_note: Optional[str] = None,
) -> Dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    decided_at = now if status == "AUTO_APPROVED" else None
    conn = _connect()
    try:
        conn.execute(
            """
            INSERT INTO refund_approvals
            (approval_id, order_id, customer_id, session_id, trace_id, product_name,
             amount, reason, status, return_reference, decided_by, decision_note, created_at, decided_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                approval_id,
                order_id,
                customer_id,
                session_id,
                trace_id,
                product_name,
                round(float(amount), 2),
                reason,
                status,
                return_reference,
                decided_by,
                decision_note,
                now,
                decided_at,
            ),
        )
        conn.commit()
        return {
            "approval_id": approval_id,
            "order_id": order_id,
            "customer_id": customer_id,
            "session_id": session_id,
            "trace_id": trace_id,
            "product_name": product_name,
            "amount": round(float(amount), 2),
            "reason": reason,
            "status": status,
            "return_reference": return_reference,
            "decided_by": decided_by,
            "decision_note": decision_note,
            "created_at": now,
            "decided_at": decided_at,
        }
    finally:
        conn.close()


def list_refund_approvals(status: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
    conn = _connect()
    try:
        if status:
            rows = conn.execute(
                "SELECT * FROM refund_approvals WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM refund_approvals ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_refund_approval(approval_id: str) -> Optional[Dict[str, Any]]:
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM refund_approvals WHERE approval_id = ?",
            (approval_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def update_refund_crm_sync(
    approval_id: str,
    crm_provider: str,
    crm_external_id: Optional[str],
    crm_external_url: Optional[str],
) -> Optional[Dict[str, Any]]:
    conn = _connect()
    try:
        cur = conn.execute(
            """
            UPDATE refund_approvals
            SET crm_provider = ?, crm_external_id = ?, crm_external_url = ?
            WHERE approval_id = ?
            """,
            (crm_provider, crm_external_id, crm_external_url, approval_id),
        )
        conn.commit()
        if cur.rowcount == 0:
            return None
        row = conn.execute(
            "SELECT * FROM refund_approvals WHERE approval_id = ?",
            (approval_id,),
        ).fetchone()
        return dict(row)
    finally:
        conn.close()


def decide_refund_approval(
    approval_id: str,
    decision: str,
    decided_by: str,
    decision_note: str = "",
) -> Dict[str, Any]:
    if decision not in ("APPROVED", "REJECTED"):
        raise ValueError(f"Invalid refund decision '{decision}'. Expected APPROVED or REJECTED.")
    now = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM refund_approvals WHERE approval_id = ?",
            (approval_id,),
        ).fetchone()
        if not row:
            raise LookupError(f"Refund approval '{approval_id}' not found.")
        if row["status"] != "PENDING_APPROVAL":
            raise ValueError(
                f"Refund approval '{approval_id}' already has terminal status '{row['status']}'."
            )
        cur = conn.execute(
            """
            UPDATE refund_approvals
            SET status = ?, decided_by = ?, decision_note = ?, decided_at = ?
            WHERE approval_id = ? AND status = 'PENDING_APPROVAL'
            """,
            (decision, decided_by, decision_note, now, approval_id),
        )
        conn.commit()
        if cur.rowcount != 1:
            raise RuntimeError(f"Concurrent decision conflict on refund approval '{approval_id}'.")
        updated = conn.execute(
            "SELECT * FROM refund_approvals WHERE approval_id = ?",
            (approval_id,),
        ).fetchone()
        return dict(updated)
    finally:
        conn.close()


# ── Long-Term Customer Memory (Multi-Session + TTL + GDPR Forget) ────────────

def upsert_customer_memory(
    customer_id: str,
    memory_key: str,
    memory_value: str,
    source_session_id: Optional[str] = None,
    ttl_days: int = 90,
) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    expires_at = (now + timedelta(days=ttl_days)).isoformat()
    now_iso = now.isoformat()
    conn = _connect()
    try:
        conn.execute(
            """
            INSERT INTO customer_memory
            (customer_id, memory_key, memory_value, source_session_id, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(customer_id, memory_key) DO UPDATE SET
                memory_value = excluded.memory_value,
                source_session_id = excluded.source_session_id,
                created_at = excluded.created_at,
                expires_at = excluded.expires_at
            """,
            (customer_id, memory_key, memory_value, source_session_id, now_iso, expires_at),
        )
        conn.commit()
        return {
            "customer_id": customer_id,
            "memory_key": memory_key,
            "memory_value": memory_value,
            "source_session_id": source_session_id,
            "created_at": now_iso,
            "expires_at": expires_at,
        }
    finally:
        conn.close()


def get_customer_memories(customer_id: str) -> List[Dict[str, Any]]:
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    try:
        rows = conn.execute(
            """
            SELECT memory_key, memory_value, source_session_id, created_at, expires_at
            FROM customer_memory
            WHERE customer_id = ? AND expires_at > ?
            ORDER BY created_at DESC
            """,
            (customer_id, now_iso),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def delete_customer_memory(customer_id: str) -> Dict[str, int]:
    """GDPR Right-to-Erasure: purge long-term memory and session history for `customer_id`."""
    conn = _connect()
    try:
        cur_mem = conn.execute(
            "DELETE FROM customer_memory WHERE customer_id = ?",
            (customer_id,),
        )
        cur_msgs = conn.execute(
            """
            DELETE FROM session_messages
            WHERE session_id IN (SELECT session_id FROM workflow_state WHERE customer_id = ?)
            """,
            (customer_id,),
        )
        cur_wf = conn.execute(
            "DELETE FROM workflow_state WHERE customer_id = ?",
            (customer_id,),
        )
        conn.commit()
        return {
            "deleted_memories": cur_mem.rowcount,
            "deleted_session_messages": cur_msgs.rowcount,
            "deleted_workflow_states": cur_wf.rowcount,
        }
    finally:
        conn.close()


# ── Webhook Idempotency ──────────────────────────────────────────────────────

def get_webhook_idempotency(channel: str, message_id: str) -> Optional[Dict[str, Any]]:
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM webhook_idempotency WHERE channel = ? AND message_id = ?",
            (channel, message_id),
        ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["response"] = json.loads(item["response_json"])
        return item
    finally:
        conn.close()


def save_webhook_idempotency(
    channel: str,
    message_id: str,
    customer_id: str,
    response_dict: Dict[str, Any],
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    try:
        conn.execute(
            """
            INSERT OR IGNORE INTO webhook_idempotency
            (channel, message_id, customer_id, response_json, processed_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (channel, message_id, customer_id, json.dumps(response_dict), now),
        )
        conn.commit()
    finally:
        conn.close()


# ── Observability & Production Metrics ───────────────────────────────────────

def record_conversation_metric(
    trace_id: str,
    session_id: str,
    customer_id: str,
    language: str,
    intent: str,
    emotion: str,
    fraud_flag: bool,
    confidence_score: float,
    autonomous_resolved: bool,
    escalated: bool,
    guardrail_intervened: bool,
    tool_error: bool,
    grounding_passed: bool,
    total_latency_ms: float,
    agent_latencies: Dict[str, float],
    estimated_cost_usd: float,
    finops_tier: str = "TIER_0_ZERO_TOKEN",
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cache_hit: bool = False,
    naive_baseline_cost_usd: float = 0.01245,
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    try:
        conn.execute(
            """
            INSERT INTO conversation_metrics
            (timestamp, trace_id, session_id, customer_id, language, intent, emotion, fraud_flag,
             confidence_score, autonomous_resolved, escalated, guardrail_intervened, tool_error,
             grounding_passed, total_latency_ms, agent_latencies_json, estimated_cost_usd,
             finops_tier, prompt_tokens, completion_tokens, cache_hit, naive_baseline_cost_usd)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now,
                trace_id,
                session_id,
                customer_id,
                language,
                intent,
                emotion,
                1 if fraud_flag else 0,
                round(float(confidence_score), 3),
                1 if autonomous_resolved else 0,
                1 if escalated else 0,
                1 if guardrail_intervened else 0,
                1 if tool_error else 0,
                1 if grounding_passed else 0,
                round(float(total_latency_ms), 2),
                json.dumps(agent_latencies),
                round(float(estimated_cost_usd), 6),
                finops_tier,
                int(prompt_tokens),
                int(completion_tokens),
                1 if cache_hit else 0,
                round(float(naive_baseline_cost_usd), 6),
            ),
        )
        conn.commit()
    finally:
        conn.close()


# ── FinOps Persistence (Budgets, Quotas & Semantic Policy Cache) ─────────────

def get_finops_config() -> Dict[str, Any]:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM finops_config WHERE id = 1").fetchone()
        if not row:
            now_iso = datetime.now(timezone.utc).isoformat()
            conn.execute("INSERT OR IGNORE INTO finops_config (id, updated_at) VALUES (1, ?)", (now_iso,))
            conn.commit()
            row = conn.execute("SELECT * FROM finops_config WHERE id = 1").fetchone()
        cfg = dict(row)
        cfg["zero_token_fastpath_enabled"] = bool(cfg.get("zero_token_fastpath_enabled", 1))
        cfg["semantic_cache_enabled"] = bool(cfg.get("semantic_cache_enabled", 1))
        cfg["force_conservation_mode"] = bool(cfg.get("force_conservation_mode", 0))
        return cfg
    finally:
        conn.close()


def update_finops_config(updates: Dict[str, Any], updated_by: str) -> Dict[str, Any]:
    allowed = {
        "daily_budget_usd",
        "monthly_budget_usd",
        "user_daily_token_cap",
        "max_output_tokens",
        "zero_token_fastpath_enabled",
        "semantic_cache_enabled",
        "force_conservation_mode",
    }
    clean: Dict[str, Any] = {}
    for k, v in updates.items():
        if k not in allowed or v is None:
            continue
        if isinstance(v, bool):
            clean[k] = 1 if v else 0
        else:
            clean[k] = v

    if clean:
        clean["updated_by"] = updated_by
        clean["updated_at"] = datetime.now(timezone.utc).isoformat()
        set_clause = ", ".join(f"{col} = ?" for col in clean)
        params = list(clean.values())
        conn = _connect()
        try:
            conn.execute(f"UPDATE finops_config SET {set_clause} WHERE id = 1", params)
            conn.commit()
        finally:
            conn.close()
    return get_finops_config()


def get_cached_policy_response(cache_key: str) -> Optional[Dict[str, Any]]:
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM response_cache WHERE cache_key = ? AND expires_at > ?",
            (cache_key, now_iso),
        ).fetchone()
        if not row:
            return None
        conn.execute(
            "UPDATE response_cache SET hit_count = hit_count + 1 WHERE cache_key = ?",
            (cache_key,),
        )
        conn.commit()
        item = dict(row)
        item["hit_count"] = int(item["hit_count"]) + 1
        item["citations"] = json.loads(item["citations_json"])
        return item
    finally:
        conn.close()


def save_cached_policy_response(
    cache_key: str,
    language: str,
    normalized_query: str,
    response_text: str,
    citations: List[str],
    retrieval_score: float,
    ttl_hours: int = 24,
) -> None:
    now = datetime.now(timezone.utc)
    expires_at = (now + timedelta(hours=ttl_hours)).isoformat()
    conn = _connect()
    try:
        conn.execute(
            """
            INSERT INTO response_cache
            (cache_key, language, normalized_query, response_text, citations_json,
             retrieval_score, hit_count, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                response_text = excluded.response_text,
                citations_json = excluded.citations_json,
                retrieval_score = excluded.retrieval_score,
                expires_at = excluded.expires_at
            """,
            (
                cache_key,
                language,
                normalized_query,
                response_text,
                json.dumps(citations),
                round(float(retrieval_score), 3),
                now.isoformat(),
                expires_at,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def clear_response_cache() -> int:
    conn = _connect()
    try:
        cur = conn.execute("DELETE FROM response_cache")
        conn.commit()
        return int(cur.rowcount)
    finally:
        conn.close()


def get_spend_and_token_usage(customer_id: Optional[str] = None) -> Dict[str, Any]:
    today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    month_prefix = datetime.now(timezone.utc).strftime("%Y-%m")
    conn = _connect()
    try:
        daily_row = conn.execute(
            """
            SELECT COALESCE(SUM(estimated_cost_usd), 0.0) AS spend,
                   COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS tokens
            FROM conversation_metrics
            WHERE timestamp LIKE ?
            """,
            (f"{today_prefix}%",),
        ).fetchone()
        monthly_row = conn.execute(
            """
            SELECT COALESCE(SUM(estimated_cost_usd), 0.0) AS spend,
                   COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS tokens
            FROM conversation_metrics
            WHERE timestamp LIKE ?
            """,
            (f"{month_prefix}%",),
        ).fetchone()

        user_tokens = 0
        if customer_id:
            u_row = conn.execute(
                """
                SELECT COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS tokens
                FROM conversation_metrics
                WHERE customer_id = ? AND timestamp LIKE ?
                """,
                (customer_id, f"{today_prefix}%"),
            ).fetchone()
            user_tokens = int(u_row["tokens"] or 0)

        cache_count = conn.execute("SELECT COUNT(*) AS c FROM response_cache").fetchone()["c"]
        return {
            "daily_spend_usd": round(float(daily_row["spend"] or 0.0), 6),
            "daily_tokens": int(daily_row["tokens"] or 0),
            "monthly_spend_usd": round(float(monthly_row["spend"] or 0.0), 6),
            "monthly_tokens": int(monthly_row["tokens"] or 0),
            "user_today_tokens": user_tokens,
            "cache_entries_count": int(cache_count),
        }
    finally:
        conn.close()


def _percentile(values: List[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 2)


def get_metrics_summary(eval_report_path: Optional[Path] = None) -> Dict[str, Any]:
    conn = _connect()
    try:
        rows = [
            dict(r)
            for r in conn.execute("SELECT * FROM conversation_metrics ORDER BY id DESC").fetchall()
        ]
        open_tickets = conn.execute(
            "SELECT COUNT(*) AS c FROM support_tickets WHERE status = 'OPEN'"
        ).fetchone()["c"]
        pending_refunds = conn.execute(
            "SELECT COUNT(*) AS c FROM refund_approvals WHERE status = 'PENDING_APPROVAL'"
        ).fetchone()["c"]
        audit_count = conn.execute("SELECT COUNT(*) AS c FROM audit_log").fetchone()["c"]
    finally:
        conn.close()

    total = len(rows)
    if total == 0:
        summary: Dict[str, Any] = {
            "total_conversations": 0,
            "autonomous_resolution_rate": 0.0,
            "escalation_rate": 0.0,
            "guardrail_intervention_rate": 0.0,
            "tool_error_rate": 0.0,
            "grounding_pass_rate": 100.0,
            "avg_confidence_score": 0.0,
            "fraud_flagged_count": 0,
            "latency_p50_ms": 0.0,
            "latency_p95_ms": 0.0,
            "per_agent_latency": {},
            "avg_cost_per_conversation_usd": 0.0,
            "total_cost_usd": 0.0,
            "language_breakdown": {"fr": 0, "en": 0},
            "open_tickets_count": open_tickets,
            "pending_refunds_count": pending_refunds,
            "audit_log_count": audit_count,
            "latest_eval_report": None,
            "judge_avg_score": None,
        }
    else:
        latencies = [float(r["total_latency_ms"]) for r in rows]
        per_agent: Dict[str, List[float]] = {}
        lang_counts = {"fr": 0, "en": 0}
        for r in rows:
            lang = r["language"] if r["language"] in lang_counts else "en"
            lang_counts[lang] += 1
            for agent_name, dur in json.loads(r["agent_latencies_json"]).items():
                per_agent.setdefault(agent_name, []).append(float(dur))

        per_agent_stats = {
            agent_name: {
                "count": len(durs),
                "p50_ms": _percentile(durs, 50),
                "p95_ms": _percentile(durs, 95),
            }
            for agent_name, durs in sorted(per_agent.items())
        }

        total_cost = sum(float(r["estimated_cost_usd"]) for r in rows)
        summary = {
            "total_conversations": total,
            "autonomous_resolution_rate": round(100.0 * sum(r["autonomous_resolved"] for r in rows) / total, 1),
            "escalation_rate": round(100.0 * sum(r["escalated"] for r in rows) / total, 1),
            "guardrail_intervention_rate": round(100.0 * sum(r["guardrail_intervened"] for r in rows) / total, 1),
            "tool_error_rate": round(100.0 * sum(r["tool_error"] for r in rows) / total, 1),
            "grounding_pass_rate": round(100.0 * sum(r["grounding_passed"] for r in rows) / total, 1),
            "avg_confidence_score": round(sum(float(r["confidence_score"]) for r in rows) / total, 3),
            "fraud_flagged_count": sum(r["fraud_flag"] for r in rows),
            "latency_p50_ms": _percentile(latencies, 50),
            "latency_p95_ms": _percentile(latencies, 95),
            "per_agent_latency": per_agent_stats,
            "avg_cost_per_conversation_usd": round(total_cost / total, 6),
            "total_cost_usd": round(total_cost, 6),
            "language_breakdown": lang_counts,
            "open_tickets_count": open_tickets,
            "pending_refunds_count": pending_refunds,
            "audit_log_count": audit_count,
            "latest_eval_report": None,
            "judge_avg_score": None,
        }

    if eval_report_path and Path(eval_report_path).exists():
        try:
            eval_data = json.loads(Path(eval_report_path).read_text(encoding="utf-8"))
            summary["latest_eval_report"] = eval_data
            summary["judge_avg_score"] = eval_data.get("judge_avg_score")
        except Exception:
            pass

    cfg = get_finops_config()
    spend = get_spend_and_token_usage()
    tier_breakdown: Dict[str, int] = {}
    prompt_toks = 0
    comp_toks = 0
    cache_hits = 0
    zero_tok_convs = 0
    naive_total = 0.0
    for r in rows:
        t_name = r.get("finops_tier") or "TIER_0_ZERO_TOKEN"
        tier_breakdown[t_name] = tier_breakdown.get(t_name, 0) + 1
        p_t = int(r.get("prompt_tokens") or 0)
        c_t = int(r.get("completion_tokens") or 0)
        prompt_toks += p_t
        comp_toks += c_t
        if int(r.get("cache_hit") or 0) == 1:
            cache_hits += 1
        if p_t == 0 and c_t == 0:
            zero_tok_convs += 1
        naive_total += float(r.get("naive_baseline_cost_usd") or 0.01245)

    real_cost = summary["total_cost_usd"]
    savings_usd = round(max(0.0, naive_total - real_cost), 6)
    savings_pct = round(100.0 * savings_usd / naive_total, 1) if naive_total > 0 else 0.0
    monthly_cap = max(float(cfg["monthly_budget_usd"]), 0.0001)
    conservation_active = bool(
        cfg["force_conservation_mode"]
        or spend["monthly_spend_usd"] >= cfg["monthly_budget_usd"]
        or spend["daily_spend_usd"] >= cfg["daily_budget_usd"]
    )

    summary["finops"] = {
        "zero_token_resolution_rate": round(100.0 * zero_tok_convs / total, 1) if total > 0 else 100.0,
        "cache_hit_rate": round(100.0 * cache_hits / total, 1) if total > 0 else 0.0,
        "total_prompt_tokens": prompt_toks,
        "total_completion_tokens": comp_toks,
        "total_tokens": prompt_toks + comp_toks,
        "total_cost_usd": real_cost,
        "naive_baseline_total_usd": round(naive_total, 6),
        "total_savings_usd": savings_usd,
        "savings_percent": savings_pct,
        "daily_spend_usd": spend["daily_spend_usd"],
        "monthly_spend_usd": spend["monthly_spend_usd"],
        "daily_budget_usd": cfg["daily_budget_usd"],
        "monthly_budget_usd": cfg["monthly_budget_usd"],
        "budget_utilization_pct": round(min(100.0, 100.0 * spend["monthly_spend_usd"] / monthly_cap), 2),
        "conservation_mode_active": conservation_active,
        "tier_breakdown": tier_breakdown,
        "cache_entries_count": spend["cache_entries_count"],
        "config": cfg,
    }

    return summary
