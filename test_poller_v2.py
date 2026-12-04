#!/usr/bin/env python3
"""Local sandbox test for the v2 poller (no server, no Telegram).

Patches BASE paths to /tmp/sp_test, seeds a 3-product config, then:
 1. first --once: baselines seeded, no alerts queued.
 2. tamper DB price for bytevirt:168 to 6.5, run again: must log a
    price-change event and queue a price alert in the outbox.
 3. change config price for bytevirt:168 to 99, reload config: DB
    price must stay at the feed price (7.7), not revert to 99.
"""
import importlib.util
import json
import sqlite3
import os
import sys
import types
from pathlib import Path

# curl_cffi lives in the server venv, not here; stub it (this test only
# exercises the stockping path, which uses plain requests).
stub = types.ModuleType("curl_cffi")
stub.requests = types.ModuleType("curl_cffi.requests")
sys.modules["curl_cffi"] = stub
sys.modules["curl_cffi.requests"] = stub.requests

TEST = Path("/tmp/sp_test")
# Fresh scratch DB every run: run 2's tamper mutates prices, so a
# leftover DB would record a duplicate price event on a second run.
import shutil
shutil.rmtree(TEST, ignore_errors=True)
TEST.mkdir(exist_ok=True)
HERE = Path(__file__).resolve().parent
os.environ["STOCKPING_HOME"] = str(TEST)
spec = importlib.util.spec_from_file_location(
    "poller_v2", str(HERE / "poller.py"))
mod = importlib.util.module_from_spec(spec)
# Patch paths before exec: module reads BASE at import time.
src = (HERE / "poller.py").read_text()
exec(compile(src, "poller_v2", "exec"), mod.__dict__)

cfg = {
    "alert_templates": {
        "note_dedione": "NOTE-DEDIONE",
        "note_dmit": "NOTE-DMIT",
        "note_dmit_price": "NOTE-DMIT-PRICE",
        "note_stockping": "NOTE-STOCKPING",
        "price_label": "Price: ",
        "restock_head": "[RESTOCK]",
        "restock_verb": "in stock!",
        "soldout_head": "[SOLD OUT]",
        "soldout_verb": "sold out.",
        "price_head": "[PRICE]",
        "price_over_line": "NOTE-OVER-LINE",
    },
    "products": [
        {"id": "bytevirt:168", "merchant": "bytevirt",
         "merchant_name": "ByteVirt", "line": "nat-lxc",
         "name": "NAT-512-LXC",
         "url": "https://bytevirt.com/store/nat-lxc/nat-512-lxc",
         "price_amount": 7.7, "price_currency": "USD",
         "price_cycle": "year", "price_text": "$7.7/年",
         "annual_price_usd": 7.7, "spec_text": "test",
         "source": "stockping", "check_interval_s": 300,
         "promo_code": None, "alert": 1},
        {"id": "greencloud:2627", "merchant": "greencloud",
         "merchant_name": "GreenCloud", "line": "premium-kvm-sale",
         "name": "EPYCNYC-1",
         "url": "https://greencloudvps.com/billing/store/premium-kvm-sale/epycnyc-1",
         "price_amount": 25, "price_currency": "USD",
         "price_cycle": "year", "price_text": "$25/年",
         "annual_price_usd": 25, "spec_text": "test",
         "source": "stockping", "check_interval_s": 300,
         "promo_code": None},
        {"id": "dmit:253", "merchant": "dmit",
         "merchant_name": "DMIT", "line": "LAX Pro CN2 GIA",
         "name": "LAX.AS3.Pro.TINY",
         "url": "https://www.dmit.io/cart.php?a=add&pid=253",
         "price_amount": 11.9, "price_currency": "USD",
         "price_cycle": "month", "price_text": "$11.9/month (annual $39.90)",
         "annual_price_usd": 39.9, "spec_text": "test",
         "source": "stockping", "check_interval_s": 300,
         "promo_code": None},
    ],
}
(TEST / "config.json").write_text(json.dumps(cfg), encoding="utf-8")

sys.argv = ["poller.py", "--once"]
mod.DRY_RUN = False  # enqueue writes a real row into the scratch DB;
# there is no network send any more (alerts go to the outbox table).
mod.TEMPLATES.update(cfg["alert_templates"])

# --- run 1: baseline seeding (real StockPing fetch) ---
loaded = mod.load_config()
conn = mod.db()
mod.check_all(conn, loaded)
rows = conn.execute(
    "SELECT id, status, price_amount, price_cycle, last_error FROM products"
    " ORDER BY id").fetchall()
print("== after run 1 ==")
for r in rows:
    print(dict(r))
evs = conn.execute("SELECT product_id, old_status, new_status, note,"
                   " alert_sent FROM events ORDER BY id").fetchall()
print("events:", [dict(e) for e in evs])
assert all(r["status"] in ("in_stock", "sold_out", "preorder")
           for r in rows), "all 3 products must resolve to a real status"
assert all(r["last_error"] is None for r in rows), "no fetch errors expected"

# --- run 2: tamper price, expect price-change event + queued alert ---
conn.execute("UPDATE products SET price_amount=6.5,"
             " price_text='$6.5/yr' WHERE id='bytevirt:168'")
conn.commit()
mod.check_all(conn, loaded)
evs = conn.execute("SELECT id, product_id, old_status, new_status, note,"
                   " alert_sent, alert_msg_id FROM events"
                   " WHERE note LIKE 'price:%'").fetchall()
print("== price events ==", [dict(e) for e in evs])
assert len(evs) == 1, "exactly one price-change event expected"
assert "6.5" in evs[0]["note"] and "7.7" in evs[0]["note"], evs[0]["note"]
assert evs[0]["alert_sent"] == 0  # relay flips it to 1 when it sends
pend = conn.execute(
    "SELECT text FROM pending_alerts WHERE event_id=?",
    (evs[0]["id"],)).fetchall()
assert len(pend) == 1 and "$6.5/yr" in pend[0]["text"], pend
r = conn.execute("SELECT price_amount, price_text FROM products"
                 " WHERE id='bytevirt:168'").fetchone()
assert r["price_amount"] == 7.7, dict(r)

# --- run 3: config price changed to 99; reload must NOT revert DB price ---
cfg["products"][0]["price_amount"] = 99
cfg["products"][0]["price_text"] = "$99/yr"
(TEST / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
mod.load_config()
r = conn.execute("SELECT price_amount, price_text FROM products"
                 " WHERE id='bytevirt:168'").fetchone()
print("== after config reload with $99 ==", dict(r))
assert r["price_amount"] == 7.7, "DB price must stay at feed price"
print("ALL TESTS PASSED")
