#!/usr/bin/env python3
"""stockping self-hosted: VPS stock monitor.

Monitors the FULL StockPing catalog (39 merchants, ~1758 products as of
2026-12-03) from the free public StockPing API, plus directly fetched
products: DediOne plan page (1), IonSwitch LagomOrderForm API (2),
SpartanHost billing store pages (72, added 2026-12-03). Only products
matching the configured price lines get Telegram alerts (annual <= $25, DMIT
optimized lines <= $40/yr); every other product is tracked silently
(status + price recorded, no alerts) but is queryable through the API.
Exception: SpartanHost's 3 Seattle groups alert by explicit
per-merchant override (configured for the merchant; all its plans are
$60+/yr, so none is inside the $25 line). Non-USD prices are converted to USD only for the price-line check, using
config fx_rates (EUR/USD 1.15, USD/CNY 7.2, plus approximate CAD/HKD/GBP
rates); native currency and cycle are stored and shown as-is. Non-annual
cycles (quarter/semiannual/month) are annualized for the line check and
shown with their annual equivalent in alerts. State in SQLite; alerts
are queued into a pending_alerts outbox for the stockping-sender
service on this server (systemd stockping-sender, every ~10 s, Telegram
Bot API, token in the .env file under STOCKPING_HOME, 600) on restock/sold-out
transitions and on annual price changes. No ordering, no payment, no
secrets in code or config (the Bot API token lives only in .env).

Data sources per product (config "source" field):
  direct    - fetched straight from the merchant (DediOne plan page,
              IonSwitch LagomOrderForm API, SpartanHost billing store
              pages: one GET per product group, stock signal is the
              per-card "N Available" count).
  stockping - fetched from the free public StockPing API
              (stockping.meowvps.com/v1/products, one GET per cycle
              for all such products). Used where the merchant site
              blocks the server with Cloudflare 403 or carries no parseable
              stock signal in static HTML. If StockPing is down, those
              products degrade to 'unknown' instead of inventing data.
"""
import json
import logging
import os
import re
import sqlite3
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

import requests
from curl_cffi import requests as creq

BASE = Path(os.environ.get("STOCKPING_HOME", "/opt/stockping"))
DB_PATH = BASE / "stockping.db"
CONFIG_PATH = BASE / "config.json"
LOG_PATH = BASE / "poller.log"
STOCKPING_PRODUCTS_URL = "https://stockping.meowvps.com/v1/products"

log = logging.getLogger("stockping")
log.setLevel(logging.INFO)
_fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
_fh = RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
_fh.setFormatter(_fmt)
log.addHandler(_fh)
_sh = logging.StreamHandler(sys.stdout)
_sh.setFormatter(_fmt)
log.addHandler(_sh)

DRY_RUN = "--dry-run" in sys.argv


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS products(
      id TEXT PRIMARY KEY, merchant TEXT, merchant_name TEXT, line TEXT,
      name TEXT, url TEXT, price_amount REAL, price_currency TEXT,
      price_cycle TEXT, price_text TEXT, annual_price_usd REAL,
      spec_text TEXT, status TEXT, stock_qty INTEGER, source TEXT,
      last_change TEXT, last_checked TEXT, last_error TEXT,
      check_interval_s INTEGER, promo_code TEXT,
      alert INTEGER NOT NULL DEFAULT 1);
    CREATE TABLE IF NOT EXISTS events(
      id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, product_id TEXT,
      old_status TEXT, new_status TEXT, note TEXT,
      alert_sent INTEGER DEFAULT 0, alert_msg_id TEXT);
    CREATE TABLE IF NOT EXISTS pending_alerts(
      id INTEGER PRIMARY KEY AUTOINCREMENT, event_id INTEGER UNIQUE,
      text TEXT NOT NULL, created_ts TEXT, claim TEXT, claimed_ts TEXT,
      sent_ts TEXT, msg_id TEXT);
    """)
    # v4 migration: pre-v4 DBs have no alert column (1 = in price line,
    # alerts on; 0 = tracked silently). Existing rows default to 1,
    # which is correct: v3 only stored in-line products.
    try:
        conn.execute("ALTER TABLE products ADD COLUMN"
                     " alert INTEGER NOT NULL DEFAULT 1")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():
            raise
    conn.commit()
    return conn


def load_config():
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    conn = db()
    # For stockping-sourced products the feed is authoritative on price:
    # keep the last feed-seen price in the DB so a restart does not
    # revert a recorded price change and re-alert on it. Config prices
    # for those products are only seeds for brand-new rows.
    existing = {r["id"]: dict(r) for r in conn.execute(
        "SELECT id, price_amount, price_currency, price_cycle, price_text,"
        " annual_price_usd FROM products").fetchall()}
    for p in cfg["products"]:
        params = {**p, "source": p.get("source", "direct")}
        # alert flag (1 = in price line, TG alerts on; 0 = tracked
        # silently). Missing in an old/hand-edited config means silent.
        params.setdefault("alert", 0)
        if params["source"] == "stockping" and params["id"] in existing:
            old = existing[params["id"]]
            if old["price_amount"] is not None:
                params["price_amount"] = old["price_amount"]
                params["price_currency"] = old["price_currency"]
                params["price_cycle"] = old["price_cycle"]
                params["price_text"] = old["price_text"]
            if old["annual_price_usd"] is not None:
                params["annual_price_usd"] = old["annual_price_usd"]
        conn.execute(
            """INSERT INTO products(id, merchant, merchant_name, line, name, url,
                 price_amount, price_currency, price_cycle, price_text,
                 annual_price_usd, spec_text, status, stock_qty, source,
                 last_change, last_checked, last_error, check_interval_s, promo_code,
                 alert)
               VALUES(:id, :merchant, :merchant_name, :line, :name, :url,
                 :price_amount, :price_currency, :price_cycle, :price_text,
                 :annual_price_usd, :spec_text, 'unknown', NULL, :source,
                 NULL, NULL, NULL, :check_interval_s, :promo_code, :alert)
               ON CONFLICT(id) DO UPDATE SET
                 merchant_name=excluded.merchant_name, line=excluded.line,
                 name=excluded.name, url=excluded.url,
                 price_amount=excluded.price_amount,
                 price_currency=excluded.price_currency,
                 price_cycle=excluded.price_cycle, price_text=excluded.price_text,
                 annual_price_usd=excluded.annual_price_usd,
                 spec_text=excluded.spec_text, source=excluded.source,
                 check_interval_s=excluded.check_interval_s,
                 promo_code=excluded.promo_code, alert=excluded.alert""",
            params)
    conn.commit()
    conn.close()
    return cfg


def fetch_dedione(product):
    """WHMCS plan page. Sold out pages contain 'Out of Stock'; in-stock
    pages show the order form. Same signal the dedione hook uses."""
    try:
        r = creq.get(product["url"], impersonate="chrome", timeout=25)
    except Exception as e:
        return ("unknown", None, None, None, "fetch error: %r" % e)
    if r.status_code != 200:
        return ("unknown", None, None, None, "HTTP %s" % r.status_code)
    low = r.text.lower()
    if "just a moment" in low or "attention required" in low:
        return ("unknown", None, None, None, "Cloudflare challenge page")
    price = 12.99 if re.search(r"\$\s*12\.99", r.text) else None
    if "out of stock" in low:
        return ("sold_out", price, None, None, None)
    if any(t in low for t in ("order now", "add to cart", "btn-order", "product-price")):
        return ("in_stock", price, None, None, None)
    return ("unknown", price, None, None, "no stock signal in page")


def fetch_stockping(products):
    """One GET of the full public StockPing product list per cycle,
    mapped by product id. Covers every source='stockping' product
    (DMIT / ByteVirt / GreenCloud). A StockPing outage degrades all
    of them to 'unknown' with an error note; no data is invented."""
    try:
        r = requests.get(STOCKPING_PRODUCTS_URL, timeout=30)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        return {p["id"]: ("unknown", None, None, None,
                          "stockping error: %r" % e) for p in products}
    by_id = {}
    for sp in data.get("products", []):
        by_id[sp["id"]] = sp
    out = {}
    for p in products:
        sp = by_id.get(p["id"])
        if not sp:
            out[p["id"]] = ("unknown", None, None, None,
                            "not in stockping response")
            continue
        st = sp.get("status") or "unknown"
        if st not in ("in_stock", "sold_out", "preorder", "unknown"):
            st = "unknown"
        pr = sp.get("price") or {}
        amount = pr.get("amount") if isinstance(pr, dict) else None
        cycle = pr.get("cycle") if isinstance(pr, dict) else None
        text = pr.get("text") if isinstance(pr, dict) else None
        out[p["id"]] = (st, amount, cycle, text, None)
    return out


ION_API = ("https://clients.ionswitch.com/modules/addons/LagomOrderForm"
           "/api/index.php/cart/configuration/get")


def fetch_ionswitch(product):
    """LagomOrderForm API used by the IonSwitch Vue order form.
    appState.outOfStock is the stock flag for the requested pid."""
    pid = int(product["id"].split(":")[1])
    params = {"a": "add", "pid": pid, "billingcycle": "annually",
              "promocode": product["promo_code"]}
    try:
        r = creq.get(ION_API, params=params, impersonate="chrome", timeout=25)
    except Exception as e:
        return ("unknown", None, None, None, "fetch error: %r" % e)
    if r.status_code != 200:
        return ("unknown", None, None, None, "HTTP %s" % r.status_code)
    if "Just a moment" in r.text or "Attention Required" in r.text:
        return ("unknown", None, None, None, "Cloudflare challenge page")
    try:
        d = json.loads(r.text)
    except Exception:
        return ("unknown", None, None, None, "response is not JSON")
    if d.get("status") != "success":
        return ("unknown", None, None, "api status=%r" % (d.get("status"),))
    app = d.get("appState") or {}
    if app.get("pid") not in (pid, str(pid)):
        return ("unknown", None, None, None, "pid mismatch: %r" % (app.get("pid"),))
    if "outOfStock" not in app:
        return ("unknown", None, None, None, "no outOfStock field")
    return (("sold_out" if app["outOfStock"] else "in_stock"),
            None, None, None, None)


_SP_NAME = re.compile(r'id="product(\d+)-name">([^<]+)</span>')
_SP_QTY = re.compile(r'<span class="qty">\s*(\d+)\s*Available\s*</span>')
_SP_PRICE = re.compile(r'<span class="price">\$([0-9]+(?:\.[0-9]{2})?) USD</span>')
_SP_CYCLE = re.compile(r"\b(Monthly|Annually|Quarterly|Semi-Annually)\b")
_SP_CYCLE_MAP = {"monthly": "month", "annually": "annually",
                 "quarterly": "quarter", "semi-annually": "semiannual"}


def fetch_spartanhost(products):
    """SpartanHost billing store pages. Each product card carries
    <span class="qty">N Available</span>; 0 = sold out. One GET per
    product group (7 groups), parsed by WHMCS product id. A product
    missing from its group page is 'unknown' (never a false alert)."""
    by_group = {}
    for p in products:
        by_group.setdefault(p["url"].rsplit("/", 1)[0], []).append(p)
    out = {}
    for group_url, ps in by_group.items():
        try:
            r = creq.get(group_url, impersonate="chrome", timeout=25)
        except Exception as e:
            for p in ps:
                out[p["id"]] = ("unknown", None, None, None,
                                "fetch error: %r" % e)
            continue
        if r.status_code != 200:
            for p in ps:
                out[p["id"]] = ("unknown", None, None, None,
                                "HTTP %s" % r.status_code)
            continue
        low = r.text.lower()
        if "just a moment" in low or "attention required" in low:
            for p in ps:
                out[p["id"]] = ("unknown", None, None, None,
                                "Cloudflare challenge page")
            continue
        cards = {}
        for m in _SP_NAME.finditer(r.text):
            window = r.text[m.end():m.end() + 6000]
            q = _SP_QTY.search(window)
            pr = _SP_PRICE.search(window)
            cy = _SP_CYCLE.search(window, pr.end()) if pr else None
            if q and pr and cy:
                cards[int(m.group(1))] = (
                    int(q.group(1)), float(pr.group(1)),
                    _SP_CYCLE_MAP[cy.group(1).lower()])
        for p in ps:
            pid = int(p["id"].split(":")[1])
            card = cards.get(pid)
            if not card:
                out[p["id"]] = ("unknown", None, None, None,
                                "not on group page")
                continue
            qty, amount, cycle = card
            out[p["id"]] = (("in_stock" if qty > 0 else "sold_out"),
                            amount, cycle, None, None)
    return out


TEMPLATES = {}


FX_RATES = {}
PRICE_LINE_USD = 25
DMIT_LINE_USD = 40
CYCLE_MULT = {"year": 1, "annually": 1, "semiannual": 2,
              "quarter": 4, "month": 12}


def annual_usd(amount, cycle, currency):
    """Annual price in USD for the price-line check only. Native amount
    and cycle are never rewritten; this is just the comparison metric."""
    if amount is None:
        return None
    mult = CYCLE_MULT.get(cycle or "year", 1)
    rate = FX_RATES.get(currency or "USD", 1.0)
    return round(amount * mult * rate, 2)


def display_price(amount, cycle, currency, text):
    """Native price text; for non-annual cycles append the annual USD
    equivalent, e.g. '$6/quarter (equiv $24/yr)' via the config template."""
    if not text:
        return ""
    if (cycle or "year") in ("year", "annually"):
        return text
    equiv = annual_usd(amount, cycle, currency)
    if equiv is None:
        return text
    return "%s%s" % (text, TEMPLATES.get(
        "price_annual_equiv", " (equiv $%s/yr)") % ("%g" % equiv))


def enqueue_alert(conn, text, event_id):
    """Queue an alert for the stockping-sender service instead of
    sending it.

    The sender runs on this server (systemd stockping-sender, every
    ~10 s): it claims pending rows, sends each via the Telegram Bot
    API (token in the .env file under STOCKPING_HOME, 600), then marks
    the row sent and flips events.alert_sent=1 with the message id.
    INSERT OR IGNORE + UNIQUE(event_id) makes this idempotent, so a
    retry can never queue the same event twice. Returns True when the
    alert is queued (or was already queued).
    """
    if DRY_RUN:
        log.info("[DRY-RUN] would queue TG alert:\n%s", text)
        return True
    cur = conn.execute(
        "INSERT OR IGNORE INTO pending_alerts(event_id, text, created_ts)"
        " VALUES(?,?, datetime('now','localtime'))",
        (event_id, text))
    conn.commit()
    if cur.rowcount:
        log.info("alert queued for event %s", event_id)
    else:
        log.debug("alert for event %s already queued", event_id)
    return True


def alert_text(product, old, new):
    # Chinese wording lives in config.json alert_templates (kept out of
    # this file so the source stays ASCII-only).
    if new == "in_stock":
        head = TEMPLATES.get("restock_head", "[RESTOCK]")
        verb = TEMPLATES.get("restock_verb", "in stock!")
    else:
        head = TEMPLATES.get("soldout_head", "[SOLD OUT]")
        verb = TEMPLATES.get("soldout_verb", "sold out.")
    name = "%s %s" % (product["merchant_name"], product["name"])
    lines = ["%s%s %s" % (head, name, verb)]
    if product["price_text"]:
        if product["merchant"] == "dmit":
            # DMIT monthly x12 is NOT the annual price (annual billing
            # is discounted); config price_text already carries the note.
            disp = product["price_text"]
        else:
            disp = display_price(product.get("price_amount"),
                                 product.get("price_cycle"),
                                 product.get("price_currency"),
                                 product["price_text"])
        lines.append("%s%s" % (TEMPLATES.get("price_label", "Price: "), disp))
    if product["merchant"] == "dedione":
        lines.append(TEMPLATES.get("note_dedione", ""))
    if product["merchant"] == "dmit":
        lines.append(TEMPLATES.get("note_dmit", ""))
        if product["annual_price_usd"] is None:
            lines.append(TEMPLATES.get("note_dmit_price", ""))
    elif product["merchant"] == "vps":
        lines.append(TEMPLATES.get("note_vps", ""))
    elif product.get("source") == "stockping":
        lines.append(TEMPLATES.get("note_stockping", ""))
    if product["url"]:
        lines.append(product["url"])
    return "\n".join([ln for ln in lines if ln])


def price_alert_text(product, old_disp, new_disp, over_line, fx_note=""):
    head = TEMPLATES.get("price_head", "[PRICE]")
    name = "%s %s" % (product["merchant_name"], product["name"])
    lines = ["%s%s %s -> %s" % (head, name, old_disp, new_disp)]
    if fx_note:
        lines.append(fx_note)
    elif over_line:
        lines.append(TEMPLATES.get("price_over_line", ""))
    if product["merchant"] == "vps":
        lines.append(TEMPLATES.get("note_vps", ""))
    elif product.get("source") == "stockping":
        lines.append(TEMPLATES.get("note_stockping", ""))
    if product["url"]:
        lines.append(product["url"])
    return "\n".join([ln for ln in lines if ln])


def check_all(conn, cfg):
    now = time.strftime("%Y-%m-%dT%H:%M:%S+08:00", time.localtime())
    # Full catalog: 1833 products per cycle. Per-product "unchanged"
    # lines would fill the 1MB log rotation in under an hour, so only
    # real changes/failures get their own line; the rest is one summary.
    n_checked = n_unchanged = n_changed = n_failed = n_alerts = 0
    results = {}
    sp_products = [p for p in cfg["products"]
                   if p.get("source") == "stockping"]
    if sp_products:
        results.update(fetch_stockping(sp_products))
    spartan_products = [p for p in cfg["products"]
                        if p["merchant"] == "spartanhost"]
    if spartan_products:
        results.update(fetch_spartanhost(spartan_products))
    for p in cfg["products"]:
        if p["merchant"] == "dedione":
            results[p["id"]] = fetch_dedione(p)
        elif p["merchant"] == "ionswitch":
            results[p["id"]] = fetch_ionswitch(p)
        elif p["merchant"] == "spartanhost":
            continue  # batch-fetched above
        elif p.get("source") != "stockping":
            log.warning("no fetcher for %s", p["id"])
            continue
    for p in cfg["products"]:
        status, feed_amount, feed_cycle, feed_text, err = results.get(
            p["id"], ("unknown", None, None, None, "no result"))
        row = conn.execute(
            "SELECT status, price_amount, price_cycle, price_text"
            " FROM products WHERE id=?", (p["id"],)).fetchone()
        old_status = row["status"] if row else "unknown"
        old_amount = row["price_amount"] if row else None
        old_cycle = row["price_cycle"] if row else None
        old_text = row["price_text"] if row else ""
        conn.execute(
            "UPDATE products SET status=?, last_checked=?, last_error=? "
            "WHERE id=?",
            (status if status != "unknown" else old_status, now, err, p["id"]))
        n_checked += 1
        if status == "unknown":
            log.warning("%s: check failed (%s)", p["id"], err)
            n_failed += 1
            conn.commit()
            continue
        status_changed = False
        if status == old_status:
            n_unchanged += 1
        else:
            n_changed += 1
            conn.execute(
                "UPDATE products SET status=?, last_change=? WHERE id=?",
                (status, now, p["id"]))
            cur = conn.execute(
                "INSERT INTO events(ts, product_id, old_status, new_status, note)"
                " VALUES(?,?,?,?,?)",
                (now, p["id"], old_status, status, err or ""))
            ev_id = cur.lastrowid
            conn.commit()
            log.info("%s: %s -> %s", p["id"], old_status, status)
            status_changed = True
            if old_status == "unknown":
                log.debug("%s: baseline seeded, no alert", p["id"])
            else:
                # Alerts only for in-line products (config "alert"=1).
                # Out-of-line products are tracked silently: status is
                # recorded and the event is kept, but nothing is sent.
                alertable = (bool(p.get("alert")) and
                             ((old_status in ("sold_out", "preorder")
                               and status == "in_stock")
                              or (old_status == "in_stock"
                                  and status in ("sold_out", "preorder"))))
                if alertable:
                    prod_row = conn.execute(
                        "SELECT * FROM products WHERE id=?",
                        (p["id"],)).fetchone()
                    if enqueue_alert(conn, alert_text(dict(prod_row),
                                                     old_status, status),
                                     ev_id):
                        n_alerts += 1
                    # events.alert_sent stays 0 until the sender sends
                    # this and flips it to 1 with the message id.
        # Price handling for stockping-sourced products. The feed price is
        # authoritative; non-annual cycles are annualized (and FX-converted
        # for non-USD) only for the price-line check. Native amount, cycle
        # and text are stored as-is.
        if p.get("source") == "stockping" and feed_amount is not None:
            if (feed_cycle in ("year", "annually", "semiannual",
                               "quarter", "month")
                    and p["merchant"] != "dmit"):
                cur = p.get("price_currency") or "USD"
                new_ann = annual_usd(feed_amount, feed_cycle, cur)
                if (old_amount is not None
                        and (feed_amount, feed_cycle) != (old_amount, old_cycle)):
                    new_text = feed_text or old_text
                    note = "price: %s -> %s" % (old_text, new_text)
                    over_line = (new_ann is not None
                                 and new_ann > PRICE_LINE_USD)
                    cur_ev = conn.execute(
                        "INSERT INTO events(ts, product_id, old_status,"
                        " new_status, note) VALUES(?,?,?,?,?)",
                        (now, p["id"], status, status, note))
                    price_ev = cur_ev.lastrowid
                    conn.commit()
                    log.info("%s: %s", p["id"], note)
                    if not status_changed and bool(p.get("alert")):
                        prod_row = conn.execute(
                            "SELECT * FROM products WHERE id=?",
                            (p["id"],)).fetchone()
                        old_disp = display_price(old_amount, old_cycle,
                                                 cur, old_text)
                        new_disp = display_price(feed_amount, feed_cycle,
                                                 cur, new_text)
                        fx_note = ""
                        if cur != "USD" and new_ann is not None:
                            tmpl = ("price_fx_over" if over_line
                                    else "price_fx_within")
                            fx_note = TEMPLATES.get(tmpl, "") % (
                                "%g" % new_ann, "%g" % PRICE_LINE_USD)
                        if enqueue_alert(conn, price_alert_text(
                                dict(prod_row), old_disp, new_disp,
                                over_line, fx_note), price_ev):
                            n_alerts += 1
                        # events.alert_sent stays 0 until the sender
                        # sends this and flips it to 1 with the msg id.
                    elif not status_changed:
                        # Out-of-line product: price change recorded in
                        # the event above, no alert sent.
                        log.debug("%s: price change recorded, no alert"
                                  " (out of line)", p["id"])
                    else:
                        log.info("%s: price change folded into status alert",
                                 p["id"])
                conn.execute(
                    "UPDATE products SET price_amount=?, price_cycle=?,"
                    " price_text=?, annual_price_usd=? WHERE id=?",
                    (feed_amount, feed_cycle, feed_text or old_text,
                     new_ann, p["id"]))
            elif p["merchant"] == "dmit":
                # DMIT feed prices are monthly; config price_text keeps
                # the annual note, so only the amount is refreshed.
                conn.execute("UPDATE products SET price_amount=? WHERE id=?",
                             (feed_amount, p["id"]))
        conn.commit()
    log.info("cycle done: checked=%d unchanged=%d changed=%d failed=%d"
             " alerts=%d", n_checked, n_unchanged, n_changed, n_failed,
             n_alerts)


def retry_pending_alerts(conn):
    """Re-queue restock alerts that never reached the outbox (e.g. the
    poller crashed between recording the event and enqueueing it).
    Only events from the last 24h are retried; older ones are left
    as-is. Price-change events (note starting with 'price:') are
    excluded: they are not restock alerts and must not be re-queued
    with restock wording. The LEFT JOIN + INSERT OR IGNORE makes this
    idempotent: an event already queued is never queued twice."""
    rows = conn.execute(
        "SELECT e.*, p.merchant_name, p.name, p.price_text, p.url, p.merchant,"
        " p.annual_price_usd, p.price_amount, p.price_cycle,"
        " p.price_currency FROM events e JOIN products p ON p.id=e.product_id"
        " LEFT JOIN pending_alerts pa ON pa.event_id=e.id"
        " WHERE e.alert_sent=0 AND e.old_status!='unknown'"
        " AND e.new_status='in_stock'"
        " AND e.note NOT LIKE 'price:%'"
        " AND p.alert=1 AND pa.event_id IS NULL"
        " AND e.ts >= datetime('now', '-24 hours', 'localtime')"
        " ORDER BY e.id").fetchall()
    for r in rows:
        enqueue_alert(conn, alert_text(dict(r), r["old_status"],
                                       r["new_status"]), r["id"])


def main():
    cfg = load_config()
    TEMPLATES.update(cfg.get("alert_templates", {}))
    FX_RATES.update(cfg.get("fx_rates") or {})
    log.info("stockping poller starting, %d products", len(cfg["products"]))
    if "--once" in sys.argv:
        conn = db()
        check_all(conn, cfg)
        conn.close()
        log.info("one-shot cycle done")
        return
    interval = 300
    while True:
        try:
            conn = db()
            check_all(conn, cfg)
            retry_pending_alerts(conn)
            conn.close()
        except Exception:
            log.exception("cycle failed")
        time.sleep(interval)


if __name__ == "__main__":
    main()
