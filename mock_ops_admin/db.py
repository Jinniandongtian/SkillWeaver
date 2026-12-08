import os
import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).parent / "ops_admin.db"

SEED_PRODUCTS = [
    ("SKU-1001", "Noise-Canceling Headphones Pro", "electronics", 299.0, 42, 0),
    ("SKU-1002", "Mechanical Keyboard 75%", "electronics", 149.0, 18, 10),
    ("SKU-1003", "USB-C 100W GaN Charger", "accessories", 59.0, 120, 0),
    ("SKU-1004", "4K Webcam Ultra", "electronics", 189.0, 9, 5),
    ("SKU-1005", "Ergonomic Mouse Wireless", "accessories", 79.0, 65, 0),
    ("SKU-1006", "Standing Desk Mat", "home", 45.0, 30, 15),
    ("SKU-1007", "Aluminum Laptop Stand", "accessories", 39.0, 88, 0),
    ("SKU-1008", "Smart Desk Lamp LED", "home", 69.0, 24, 0),
    ("SKU-1009", "Thunderbolt 4 Dock", "electronics", 249.0, 14, 0),
    ("SKU-1010", "Braided USB-C Cable 2m", "accessories", 19.0, 200, 0),
]

SEED_ORDERS = [
    ("ORD-2026-001", "Alice Chen", "alice@corp.local", "SKU-1001", 1, 299.0, "paid", "", "Priority shipping requested"),
    ("ORD-2026-002", "Bob Wang", "bob@corp.local", "SKU-1002", 2, 268.2, "pending", "", "Awaiting payment confirmation"),
    ("ORD-2026-003", "Carol Liu", "carol@corp.local", "SKU-1003", 3, 177.0, "shipped", "SF100928371", "Dispatched from Shenzhen"),
    ("ORD-2026-004", "David Zhang", "david@corp.local", "SKU-1004", 1, 179.55, "paid", "", "Include invoice"),
    ("ORD-2026-005", "Eva Sun", "eva@corp.local", "SKU-1005", 1, 79.0, "completed", "JD88271625", "Delivered"),
    ("ORD-2026-006", "Frank Wu", "frank@corp.local", "SKU-1006", 2, 76.5, "paid", "", ""),
    ("ORD-2026-007", "Grace Lin", "grace@corp.local", "SKU-1009", 1, 249.0, "shipped", "SF100928499", ""),
    ("ORD-2026-008", "Henry Zhao", "henry@corp.local", "SKU-1001", 1, 299.0, "completed", "SF100928110", "Customer reported battery issue"),
    ("ORD-2026-009", "Ivy Zhou", "ivy@corp.local", "SKU-1007", 4, 156.0, "pending", "", "Bulk office order"),
    ("ORD-2026-010", "Jack Ma", "jack@corp.local", "SKU-1008", 1, 69.0, "refunded", "JD88271001", "Refunded due to transit damage"),
]

SEED_TICKETS = [
    ("TKT-501", "ORD-2026-008", "Henry Zhao", "Defective battery on arrival", "high", "open", "unassigned", ""),
    ("TKT-502", "ORD-2026-003", "Carol Liu", "Tracking not updating for 48h", "medium", "in_progress", "ops_lin", "Checking with carrier"),
    ("TKT-503", "ORD-2026-001", "Alice Chen", "Change shipping address before dispatch", "high", "open", "unassigned", ""),
    ("TKT-504", "ORD-2026-004", "David Zhang", "Need VAT invoice PDF", "low", "open", "ops_mei", ""),
    ("TKT-505", "ORD-2026-005", "Eva Sun", "Requesting partial refund for late delivery", "medium", "open", "unassigned", ""),
    ("TKT-506", "ORD-2026-010", "Jack Ma", "Damaged package claim", "high", "resolved", "ops_lin", "Full refund issued"),
]


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(reset: bool = False) -> None:
    if reset and DB_PATH.exists():
        os.remove(DB_PATH)

    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS products (
            sku TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            price REAL NOT NULL,
            stock INTEGER NOT NULL,
            discount_pct INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS orders (
            order_id TEXT PRIMARY KEY,
            customer_name TEXT NOT NULL,
            customer_email TEXT NOT NULL,
            sku TEXT NOT NULL,
            qty INTEGER NOT NULL,
            total_amount REAL NOT NULL,
            status TEXT NOT NULL,
            tracking_no TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT ''
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS tickets (
            ticket_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            customer_name TEXT NOT NULL,
            issue TEXT NOT NULL,
            priority TEXT NOT NULL,
            status TEXT NOT NULL,
            assignee TEXT NOT NULL DEFAULT 'unassigned',
            resolution_note TEXT NOT NULL DEFAULT ''
        )
        """
    )

    if cur.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
        cur.executemany("INSERT INTO products VALUES (?, ?, ?, ?, ?, ?)", SEED_PRODUCTS)
    if cur.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0:
        cur.executemany("INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", SEED_ORDERS)
    if cur.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 0:
        cur.executemany("INSERT INTO tickets VALUES (?, ?, ?, ?, ?, ?, ?, ?)", SEED_TICKETS)

    conn.commit()
    conn.close()
