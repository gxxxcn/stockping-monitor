import json
import os
import sqlite3
import urllib.request

c = sqlite3.connect(os.path.join(os.environ.get("STOCKPING_HOME", "/opt/stockping"), "stockping.db"))
c.row_factory = sqlite3.Row
print("baseline events (old unknown):",
      c.execute("SELECT COUNT(*) FROM events WHERE old_status='unknown'").fetchone()[0])
print("new alert_sent=1 (id>83):",
      c.execute("SELECT COUNT(*) FROM events WHERE id>83 AND alert_sent=1").fetchone()[0])
print("in-line in_stock (alert=1):",
      c.execute("SELECT COUNT(*) FROM products WHERE alert=1 AND status='in_stock'").fetchone()[0])
for r in c.execute("SELECT id, merchant_name, name, price_text FROM products "
                   "WHERE alert=1 AND status='in_stock' ORDER BY merchant, id"):
    print("  in-stock inline:", r["id"], "|", r["merchant_name"],
          r["name"], "|", r["price_text"])
print("old-81 in_stock now:",
      c.execute("SELECT COUNT(*) FROM products WHERE alert=1 AND status='in_stock'").fetchone()[0])
print("products with last_change set:",
      c.execute("SELECT COUNT(*) FROM products WHERE last_change IS NOT NULL").fetchone()[0])

base = "http://127.0.0.1:8091"
print("health:", json.load(urllib.request.urlopen(base + "/health")))
m = json.load(urllib.request.urlopen(base + "/v1/merchants"))
print("merchants:", len(m["merchants"]))
p = json.load(urllib.request.urlopen(base + "/v1/products"))
print("products total:", p["count"])
a = json.load(urllib.request.urlopen(base + "/v1/products?alert=1"))
print("alert=1:", a["count"])
s = json.load(urllib.request.urlopen(base + "/v1/products?in_stock=1"))
print("in_stock total:", s["count"])
sa = json.load(urllib.request.urlopen(base + "/v1/products?in_stock=1&alert=1"))
print("in_stock AND alert=1:", sa["count"])
e = json.load(urllib.request.urlopen(base + "/v1/events?limit=3"))
print("latest event ids:", [x["id"] for x in e["events"]],
      "alert_sent:", [x["alert_sent"] for x in e["events"]])
