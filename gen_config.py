#!/usr/bin/env python3
"""Regenerate the stockping config from a fresh StockPing catalog snapshot.

FULL catalog (v4): every merchant and product in the StockPing public
directory is included in config.json, not just the ones inside the configured
price lines. The price line only decides the per-product "alert" flag:
  alert=1  in line  -> Telegram alerts on restock / sold-out / price change
  alert=0  out of line -> tracked silently (status + price recorded,
           visible through the API, never alerted)

Reads: sp_products_full.json + sp_merchants_full.json (fresh snapshots;
       refresh first:
         curl -s https://stockping.meowvps.com/v1/products -o sp_products_full.json
         curl -s https://stockping.meowvps.com/v1/merchants -o sp_merchants_full.json)
       config.json (current config; its products are kept byte-identical
       except the added "alert" flag, which is True for all of them)
Writes: config.json (kept products + every catalog product not in it)

Price-line rules (same as the poller price-line check):
  - annual price in USD <= $25 (DMIT optimized lines <= $40)
  - cycles are annualized: year x1, semiannual x2, quarter x4, month x12
  - FX (config fx_rates, line-check only): EUR 1.15, CNY 0.139
    (USD/CNY 7.2); CAD 0.71, HKD 0.129, GBP 1.34 are approximate
    2026-12-03 rates, only used for the line check
  - DMIT feed prices are monthly; the annual price is not in the feed,
    so new DMIT products are judged on monthly x12 (conservative).
    The $40 line applies only to optimized lines (Pro / EB in the
    product name); Tier 1 ordinary BGP stays on the $25 line, so the
    T1 WEE annuals at $36.90/yr are out of line.
    The 4 manual DMIT products stay as they are.
  - products with no price, or a currency with no FX rate, are out of line.
New products are baseline-seeded silently on first sight (no alert).
Run: python3 gen_config.py
Then: diff the new config.json, copy it to the server, restart stockping.
"""
import json
from collections import Counter
from pathlib import Path

HERE = Path(__file__).parent
CATALOG = HERE / "sp_products_full.json"
MERCHANTS = HERE / "sp_merchants_full.json"
CURRENT = HERE / "config.json"

FX = {"EUR": 1.15, "CNY": 0.139, "CAD": 0.71, "HKD": 0.129, "GBP": 1.34}
CYCLE_MULT = {"year": 1, "annually": 1, "semiannual": 2, "quarter": 4,
              "month": 12}
LINE_USD = 25
DMIT_LINE_USD = 40
GREEN_LINE_USD = 20  # GreenCloud only under $20/yr (tighter cap for this merchant)


def money(amount):
    return "%g" % amount


def annual_usd(amount, cycle, currency):
    if not isinstance(amount, (int, float)):
        return None
    if cycle not in CYCLE_MULT:
        return None
    if currency != "USD" and currency not in FX:
        return None
    rate = 1.0 if currency == "USD" else FX[currency]
    return round(amount * CYCLE_MULT[cycle] * rate, 2)


def in_line(merchant, name, amount, cycle, currency):
    ann = annual_usd(amount, cycle, currency)
    if ann is None:
        return False
    if merchant == "greencloud":
        return ann <= GREEN_LINE_USD
    if merchant == "dmit" and (".Pro." in (name or "")
                               or ".EB." in (name or "")):
        return ann <= DMIT_LINE_USD
    return ann <= LINE_USD


def main():
    d = json.loads(CATALOG.read_text(encoding="utf-8"))
    prods = d if isinstance(d, list) else d.get("products", d.get("data", []))
    m = json.loads(MERCHANTS.read_text(encoding="utf-8"))
    merchants = m if isinstance(m, list) else m.get("merchants", [])
    cfg = json.loads(CURRENT.read_text(encoding="utf-8"))
    keep = {p["id"]: dict(p) for p in cfg["products"]}
    # Kept products keep their alert flag as-is. (An earlier version
    # forced alert=True for every kept product; that was harmless when
    # all kept products were in-line, but now most kept products are
    # out-of-line silent ones and forcing True would spam alerts for
    # the whole catalog on the next regen.)

    feed_by_id = {p["id"]: p for p in prods}
    missing = [pid for pid in keep if pid not in feed_by_id
               and not pid.startswith(("dedione:", "ionswitch:",
                                       "spartanhost:"))]
    if missing:
        print("WARNING: kept products missing from fresh catalog:", missing)

    new = []
    near_line_fx = []
    for p in prods:
        pid = p["id"]
        if pid in keep:
            continue
        pr = p.get("price") or {}
        amount = pr.get("amount")
        cycle = pr.get("cycle")
        currency = pr.get("currency")
        merchant = p["merchant"]
        ann = annual_usd(amount, cycle, currency)
        if merchant == "dmit":
            # Feed only has monthly prices; annual billing is
            # discounted, so no real annual price is stored.
            ann = None
        alert = in_line(merchant, p.get("name"), amount, cycle, currency)
        text = pr.get("text") or ""
        if not text and isinstance(amount, (int, float)):
            sym = {"USD": "$", "EUR": "\u20ac", "CNY": "\u00a5",
                   "CAD": "C$", "HKD": "HK$", "GBP": "\u00a3"}.get(
                       currency, "")
            cyc = {"year": "\u5e74", "annually": "\u5e74",
                   "semiannual": "\u534a\u5e74", "quarter": "\u5b63",
                   "month": "\u6708"}.get(cycle, cycle or "")
            text = "%s%s/%s" % (sym, money(amount), cyc)
        if (currency in ("CAD", "HKD", "GBP") and ann is not None
                and abs(ann - LINE_USD) / LINE_USD <= 0.2):
            near_line_fx.append((pid, currency, amount, cycle, ann))
        new.append({
            "id": pid,
            "merchant": merchant,
            "merchant_name": p.get("merchant_name") or merchant,
            "line": p.get("line") or "",
            "name": p.get("name") or pid,
            "url": p.get("url") or "",
            "price_amount": amount,
            "price_currency": currency,
            "price_cycle": cycle,
            "price_text": text,
            "annual_price_usd": ann,
            "spec_text": p.get("spec_text") or "",
            "source": "stockping",
            "check_interval_s": 300,
            "promo_code": None,
            "alert": alert,
        })

    products = list(keep.values()) + sorted(
        new, key=lambda x: (x["merchant"], x["id"]))
    cfg["products"] = products
    cfg["fx_rates"] = dict(FX)
    cfg["fx_basis"] = (
        "EUR/USD 1.15，USD/CNY 7.2（CNY/USD 0.139）；CAD/USD 0.71、"
        "HKD/USD 0.129、GBP/USD 1.34 为 2026-12-03 粗略汇率，仅用于把非美元"
        "价格折算成美元比价钱线（$25/年，DMIT 优化线路 $40/年），原生价格"
        "字段不改写。")
    CURRENT.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                       encoding="utf-8")
    feed_status = {p["id"]: p.get("status") for p in prods}
    print("kept:", len(keep))
    print("new added:", len(new), Counter(p["merchant"] for p in new))
    print("total:", len(products))
    if near_line_fx:
        print("WARNING: near-line FX products (within 20% of $25):",
              near_line_fx)


if __name__ == "__main__":
    main()
