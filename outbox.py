#!/usr/bin/env python3
"""Pending-alert outbox for StockPing alerts.

The poller never sends Telegram messages itself: it only inserts rows
into pending_alerts. The sender service (sender.py, every ~10 s) claims
rows with `dump`, sends each via the Telegram Bot API, then flips them
sent with `mark-sent`.

Usage (run on the server, usually over ssh):
  outbox.py dump [limit]              claim up to N unsent rows, print JSON
  outbox.py mark-sent <id> <claim> <msg_id>
                                      mark one claimed row sent (+ events row)
  outbox.py count                     print {"pending": N} unsent rows

Claims stop a crashed relay run from double-sending: a claimed row is
invisible to later dumps until its claim goes stale (10 min), when it
is released for another attempt.
"""
import json
import os
import sqlite3
import sys
import uuid
from pathlib import Path

DB_PATH = Path(os.environ.get("STOCKPING_HOME", "/opt/stockping")) / "stockping.db"
STALE_CLAIM_SECS = 600


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def dump(limit=20):
    conn = db()
    claim = uuid.uuid4().hex
    conn.execute(
        "UPDATE pending_alerts SET claim=NULL, claimed_ts=NULL"
        " WHERE sent_ts IS NULL AND claim IS NOT NULL"
        " AND claimed_ts < datetime('now', '-%d seconds', 'localtime')"
        % STALE_CLAIM_SECS)
    rows = conn.execute(
        "SELECT id, event_id, text FROM pending_alerts"
        " WHERE sent_ts IS NULL AND claim IS NULL"
        " ORDER BY id LIMIT ?", (limit,)).fetchall()
    ids = [r["id"] for r in rows]
    if ids:
        conn.execute(
            "UPDATE pending_alerts SET claim=?,"
            " claimed_ts=datetime('now','localtime')"
            " WHERE id IN (%s)" % ",".join("?" * len(ids)),
            [claim, *ids])
        conn.commit()
    conn.close()
    print(json.dumps({"claim": claim,
                      "alerts": [dict(r) for r in rows]},
                     ensure_ascii=False))


def mark_sent(pending_id, claim, msg_id):
    conn = db()
    cur = conn.execute(
        "UPDATE pending_alerts"
        " SET sent_ts=datetime('now','localtime'), msg_id=?"
        " WHERE id=? AND claim=? AND sent_ts IS NULL",
        (msg_id, pending_id, claim))
    if cur.rowcount:
        ev = conn.execute(
            "SELECT event_id FROM pending_alerts WHERE id=?",
            (pending_id,)).fetchone()
        conn.execute(
            "UPDATE events SET alert_sent=1, alert_msg_id=? WHERE id=?",
            (msg_id, ev["event_id"]))
        conn.commit()
        print(json.dumps({"ok": True, "marked": pending_id}))
    else:
        print(json.dumps({"ok": False,
                          "error": "no such claimed unsent row"}))
    conn.close()


def count():
    conn = db()
    n = conn.execute(
        "SELECT COUNT(*) FROM pending_alerts WHERE sent_ts IS NULL"
        ).fetchone()[0]
    print(json.dumps({"pending": n}))
    conn.close()


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    cmd = argv[0]
    if cmd == "dump":
        dump(int(argv[1]) if len(argv) > 1 else 20)
    elif cmd == "mark-sent":
        if len(argv) != 4:
            print("usage: outbox.py mark-sent <id> <claim> <msg_id>")
            return 2
        mark_sent(int(argv[1]), argv[2], argv[3])
    elif cmd == "count":
        count()
    else:
        print("unknown command: %s" % cmd)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
