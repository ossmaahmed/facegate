"""Postgres access. The web app (Django) owns the schema; this service reads and writes
the `employees` table only (embedding column)."""
import os

import psycopg2


def _connect():
    return psycopg2.connect(
        host=os.environ.get("POSTGRES_HOST", "postgres"),
        port=int(os.environ.get("POSTGRES_PORT", "5432")),
        dbname=os.environ["POSTGRES_DB"],
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        connect_timeout=5,
    )


def save_embedding(employee_id: int, name: str, embedding_bytes: bytes) -> bool:
    conn = _connect()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE employees SET embedding = %s, name = %s WHERE id = %s",
                (psycopg2.Binary(embedding_bytes), name, employee_id),
            )
            return cur.rowcount == 1
    finally:
        conn.close()


def active_embeddings():
    """Return [(id, name, embedding_bytes)] for active employees that have an embedding."""
    conn = _connect()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id, name, embedding FROM employees "
                "WHERE active = TRUE AND embedding IS NOT NULL ORDER BY id"
            )
            return [(r[0], r[1], bytes(r[2])) for r in cur.fetchall()]
    finally:
        conn.close()


def count_active() -> int:
    conn = _connect()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM employees WHERE active = TRUE AND embedding IS NOT NULL"
            )
            return cur.fetchone()[0]
    finally:
        conn.close()
