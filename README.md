# stockping-monitor

Self-hosted VPS stock monitor. It polls the free public
[StockPing](https://stockping.meowvps.com) catalog (all merchants and
products, ~1,800 at last count) plus a few directly fetched merchants
(DediOne, IonSwitch, SpartanHost), records stock and price changes in
SQLite, and sends Telegram alerts only for products inside your price
lines. It never orders anything and never pays.

## How it works

- **poller.py** — runs every 5 minutes. One GET to the StockPing
  `/v1/products` feed covers every API-tracked product; direct fetches
  add DediOne (plan page), IonSwitch (LagomOrderForm API) and
  SpartanHost (billing store pages, `N Available` per group). New
  products are baseline-seeded silently; only real transitions
  (restock / sold out / annual price change) create events, and only
  for products with `alert=1` in `config.json`.
- **api.py** — read-only local API on `127.0.0.1:8091`:
  `GET /health`, `/v1/merchants`, `/v1/products` (`?merchant=`,
  `?in_stock=1`, `?alert=1`, `?q=`), `/v1/events`.
- **sender.py** + **outbox.py** — the poller only queues alert texts
  into a `pending_alerts` outbox. The sender service claims a batch
  every ~10 s and delivers it via the Telegram Bot API. Claims expire
  after 10 minutes, so a failed send is retried, never duplicated.
- **gen_config.py** — regenerates `config.json` from a fresh StockPing
  catalog snapshot (`sp_products_full.json` + `sp_merchants_full.json`),
  keeping existing products and their `alert` flags.

## Price lines (what gets alerted)

- Annual price ≤ **$25/yr** alerts; everything else is tracked
  silently (status + price recorded, queryable via the API, never
  alerted).
- **DMIT optimized lines** (Pro / EB in the product name): ≤ **$40/yr**.
  Tier 1 ordinary BGP stays on the $25 line.
- **GreenCloud**: ≤ **$20/yr** (tighter cap for this merchant).
- SpartanHost's Seattle groups alert by explicit per-merchant override.
- Non-annual cycles are annualized for the line check (month ×12,
  quarter ×4, semiannual ×2); non-USD prices use the `fx_rates` in
  `config.json` for the check only — native currency and cycle are
  stored and shown as-is.

## Setup

```bash
# 1. Clone, create a venv, install deps
python3 -m venv .venv && .venv/bin/pip install requests curl_cffi

# 2. Config: copy the example and extend it (or generate the full catalog)
cp config.example.json config.json
#    ... add your products, or run gen_config.py after fetching fresh
#    snapshots from https://stockping.meowvps.com/v1/products and
#    https://stockping.meowvps.com/v1/merchants

# 3. Secrets: create .env (600) in the install dir — never commit it
TELEGRAM_BOT_TOKEN=<your bot token>
TELEGRAM_CHAT_ID=<your Telegram chat id>
#    The sender also reads TELEGRAM_CHAT_ID from the environment.

# 4. Install the systemd units (edit paths first)
sudo cp *.service /etc/systemd/system/
sudo systemctl enable --now stockping stockping-api stockping-sender
```

`STOCKPING_HOME` (default `/opt/stockping`) overrides the install
directory for all scripts. Set `TZ=Asia/Shanghai` in the poller unit
if your server clock is UTC, so log timestamps match local time.

Direct-fetch notes: merchants that Cloudflare-block your server IP
(GreenCloud, DMIT, ByteVirt, …) are only reachable through the
StockPing API; if StockPing is down those products degrade to
`unknown` instead of inventing data.

## Tests

```bash
python3 test_poller_v2.py   # sandbox test: baseline, price change, no dup alerts
python3 verify_full.py      # live-state sanity check against a running install
```

## License

MIT — see `LICENSE`.
