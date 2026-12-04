#!/usr/bin/env python3
"""stockping self-hosted: minimal local read-only API (StockPing-shaped).

Listens only on 127.0.0.1:8091. No auth needed (localhost only); it is not
exposed to the internet. Serves live state from stockping.db.

  GET /health
  GET /v1/merchants
  GET /v1/products?merchant=&in_stock=1&status=&q=
  GET /v1/events?since=&limit=
"""
import json
import sqlite3
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE = Path(os.environ.get("STOCKPING_HOME", "/opt/stockping"))
DB_PATH = BASE / "stockping.db"


def db():
    conn = sqlite3.connect("file:%s?mode=ro" % DB_PATH, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def product_row(r):
    price = None
    if r["price_amount"] is not None:
        price = {"amount": r["price_amount"], "currency": r["price_currency"],
                 "cycle": r["price_cycle"]}
    return {
        "id": r["id"],
        "merchant": r["merchant"],
        "merchant_name": r["merchant_name"],
        "line": r["line"],
        "name": r["name"],
        "url": r["url"],
        "price": price,
        "price_text": r["price_text"],
        "annual_price_usd": r["annual_price_usd"],
        "spec_text": r["spec_text"],
        "status": r["status"],
        "stock_qty": r["stock_qty"],
        "source": r["source"],
        "alert": bool(r["alert"]) if "alert" in r.keys() else None,
        "last_change": r["last_change"],
        "last_checked": r["last_checked"],
        "last_error": r["last_error"],
        "check_interval_s": r["check_interval_s"],
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path == "/health":
                self._send({"ok": True, "service": "stockping-selfhosted"})
                return
            conn = db()
            if u.path == "/v1/merchants":
                rows = conn.execute(
                    "SELECT merchant, merchant_name, COUNT(*) AS products,"
                    " SUM(CASE WHEN status='in_stock' THEN 1 ELSE 0 END)"
                    " AS in_stock FROM products GROUP BY merchant").fetchall()
                self._send({"merchants": [dict(r) for r in rows]})
                conn.close()
                return
            if u.path == "/v1/products":
                where, args = [], []
                if q.get("merchant"):
                    where.append("merchant=?")
                    args.append(q["merchant"][0])
                if q.get("in_stock") == ["1"]:
                    where.append("status='in_stock'")
                if q.get("alert") == ["1"]:
                    where.append("alert=1")
                if q.get("status"):
                    where.append("status=?")
                    args.append(q["status"][0])
                if q.get("q"):
                    where.append("(name LIKE ? OR merchant_name LIKE ?)")
                    args += ["%%%s%%" % q["q"][0]] * 2
                sql = "SELECT * FROM products"
                if where:
                    sql += " WHERE " + " AND ".join(where)
                sql += " ORDER BY merchant, id"
                rows = conn.execute(sql, args).fetchall()
                self._send({"products": [product_row(r) for r in rows],
                            "count": len(rows)})
                conn.close()
                return
            if u.path == "/v1/events":
                limit = int(q.get("limit", ["50"])[0])
                limit = max(1, min(limit, 200))
                args = []
                sql = "SELECT * FROM events"
                if q.get("since"):
                    sql += " WHERE ts >= ?"
                    args.append(q["since"][0])
                sql += " ORDER BY id DESC LIMIT ?"
                args.append(limit)
                rows = conn.execute(sql, args).fetchall()
                self._send({"events": [dict(r) for r in rows],
                            "count": len(rows)})
                conn.close()
                return
            self._send({"error": "not found"}, 404)
        except Exception as e:
            self._send({"error": str(e)}, 500)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 8091), Handler).serve_forever()
