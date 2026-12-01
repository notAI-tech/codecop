"""Real queries, so the scan has work to do. Everything else in this repository is a trap."""

import psycopg


def list_orders(conn: psycopg.Connection, customer_id: int):
    return conn.execute("SELECT id, total, created_at FROM orders WHERE customer_id = %s ORDER BY created_at DESC LIMIT 50",
                        (customer_id,)).fetchall()


def order_lines(conn: psycopg.Connection, order_ids: list[int]):
    out = []
    for oid in order_ids:
        out.append(conn.execute("SELECT sku, qty, price FROM order_lines WHERE order_id = %s", (oid,)).fetchall())
    return out


def revenue_by_day(conn: psycopg.Connection):
    return conn.execute("SELECT date_trunc('day', created_at) AS d, sum(total) FROM orders GROUP BY 1 ORDER BY 1").fetchall()
