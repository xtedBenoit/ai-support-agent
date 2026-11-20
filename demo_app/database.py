"""
database.py
===========
SQLite Adapter mirroring the AWS DynamoDB tables from `infrastructure/starter_stack.yaml`:
  - customers       (mirrors udacity-agentcore-customers)
  - orders          (mirrors udacity-agentcore-orders)
  - workflow_state  (mirrors udacity-agentcore-workflow-state WITH Optimistic Locking)

Seed data is 100% identical to `infrastructure/seed_data.py`.
"""

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

DB_PATH = Path(__file__).resolve().parent / "novamart_demo.db"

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


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """Create tables and seed deterministic NovaMart customers & orders."""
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
                created_at TEXT NOT NULL
            );
            """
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


def get_session_messages(session_id: str, limit: int = 10) -> List[Dict[str, str]]:
    """Retrieve the most recent conversation turns for a session."""
    conn = _connect()
    try:
        rows = conn.execute(
            """
            SELECT role, content FROM session_messages
            WHERE session_id = ?
            ORDER BY id DESC LIMIT ?
            """,
            (session_id, limit),
        ).fetchall()
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]
    finally:
        conn.close()


def create_support_ticket(
    ticket_id: str,
    session_id: str,
    customer_id: str,
    priority: str,
    category: str,
    summary: str,
) -> Dict[str, Any]:
    """Create a real escalated support ticket for human agent handoff."""
    now = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    try:
        conn.execute(
            """
            INSERT INTO support_tickets
            (ticket_id, session_id, customer_id, priority, category, summary, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 'OPEN', ?)
            """,
            (ticket_id, session_id, customer_id, priority, category, summary, now),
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
        }
    finally:
        conn.close()
