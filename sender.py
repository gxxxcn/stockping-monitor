#!/usr/bin/env python3
"""Server-side sender for StockPing alerts via a Telegram bot.

The poller only queues alert texts into the pending_alerts outbox.
This loop (systemd stockping-sender, every ~10 s) claims a batch with
outbox.py, sends each via the Telegram Bot API with the token from
the .env file under STOCKPING_HOME (600, root only), and marks each sent. The token
never leaves this server and is never logged. At-most-once delivery
via claims (see outbox.py): a failed send leaves the row claimed and
the claim expires after 10 minutes for a retry. Logs to sender.log.
"""
import json
import logging
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from logging.handlers import RotatingFileHandler
from pathlib import Path

BASE = Path(os.environ.get("STOCKPING_HOME", "/opt/stockping"))
ENV_PATH = BASE / ".env"
LOG_PATH = BASE / "sender.log"
OUTBOX = [sys.executable, str(BASE / "outbox.py")]
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")
if not CHAT_ID:
    raise SystemExit("TELEGRAM_CHAT_ID is not set (set it in the environment or in the .env file)")
SLEEP_SECS = 10

log = logging.getLogger("stockping-sender")
log.setLevel(logging.INFO)
_fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s",
                         "%Y-%m-%d %H:%M:%S")
_fh = RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=3,
                         encoding="utf-8")
_fh.setFormatter(_fmt)
log.addHandler(_fh)
_sh = logging.StreamHandler(sys.stdout)
_sh.setFormatter(_fmt)
log.addHandler(_sh)


def read_token():
    try:
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            if line.startswith("TELEGRAM_BOT_TOKEN="):
                return line.split("=", 1)[1].strip() or None
    except OSError as e:
        log.error("cannot read %s: %s", ENV_PATH, e)
    return None


def outbox(*args):
    cp = subprocess.run([*OUTBOX, *[str(a) for a in args]],
                        capture_output=True, timeout=60)
    if cp.returncode != 0:
        raise RuntimeError("outbox %s failed rc=%s stderr=%s"
                           % (args[0], cp.returncode,
                              cp.stderr.decode("utf-8", "ignore")[:300]))
    return json.loads(cp.stdout.decode("utf-8"))


def send(token, text):
    """Send one message via the Bot API. Returns message_id or None.
    Never logs the token: URL errors are reported by code only."""
    req = urllib.request.Request(
        "https://api.telegram.org/bot%s/sendMessage" % token,
        data=json.dumps({"chat_id": int(CHAT_ID),
                         "text": text}).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8")[:300]
        except Exception:
            body = ""
        log.error("telegram send HTTP %s: %s", e.code, body)
        return None
    except Exception as e:
        log.error("telegram send failed: %s", type(e).__name__)
        return None
    if not result.get("ok"):
        log.error("telegram send failed: %s",
                  json.dumps(result, ensure_ascii=False)[:300])
        return None
    return result["result"]["message_id"]


def run_once(token):
    data = outbox("dump")
    alerts = data.get("alerts", [])
    claim = data.get("claim")
    if not alerts:
        return 0
    sent = failed = 0
    for a in alerts:
        msg_id = send(token, a["text"])
        if msg_id is None:
            failed += 1
            continue
        try:
            marked = outbox("mark-sent", a["id"], claim, msg_id)
        except Exception as e:
            log.error("mark-sent failed for pending %s: %r", a["id"], e)
            failed += 1
            continue
        if marked.get("ok"):
            sent += 1
            log.info("sent pending %s as TG %s", a["id"], msg_id)
        else:
            log.error("mark-sent refused for pending %s: %s",
                      a["id"], marked)
            failed += 1
    log.info("sender batch done: sent=%d failed=%d", sent, failed)
    return failed


def main(argv):
    if "--test" in argv:
        token = read_token()
        if not token:
            print("no token in .env")
            return 1
        msg_id = send(token, "【StockPing 测试】服务器直发通道已通，本条为测试，忽略即可。")
        if msg_id is None:
            return 1
        print("test message_id=%s" % msg_id)
        return 0
    token = None
    while True:
        try:
            if token is None:
                token = read_token()
                if token is None:
                    log.error("no TELEGRAM_BOT_TOKEN in %s", ENV_PATH)
                else:
                    log.info("token loaded, sender running")
            if token is not None:
                run_once(token)
        except Exception:
            log.exception("sender cycle failed")
        time.sleep(SLEEP_SECS)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
