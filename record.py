#!/usr/bin/env python3
"""Funding recorder: one sample per run, appended to CSV, committed by the workflow.

Delta publishes no funding history at all, so every run that does not happen is a data
point that no venue will ever publish again. This therefore records what it can and says
what it missed: a venue that fails writes an error row rather than being skipped silently.

Stdlib only. No keys, no orders, no positions.
"""
import csv
import json
import os
import time
import urllib.request
from datetime import datetime, timezone

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
DELTA_CSV = os.path.join(DATA, "delta.csv")
REF_CSV = os.path.join(DATA, "reference.csv")
SETTLE = 8 * 3600


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "krypto-shesha-recorder/1.0",
                                               "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def append(path, header, row):
    new = not os.path.exists(path)
    os.makedirs(DATA, exist_ok=True)
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(header)
        w.writerow(row)


def delta_sample():
    d = get("https://api.india.delta.exchange/v2/tickers/BTCUSD")["result"]
    ts = int(time.time())
    rate = float(d["funding_rate"])
    append(DELTA_CSV,
           ["ts_utc", "ts", "funding_bp", "mark", "spot", "close", "boundary_utc"],
           [iso(ts), ts, round(rate * 10000, 6), d.get("mark_price"), d.get("spot_price"),
            d.get("close"), iso((ts // SETTLE + 1) * SETTLE)])
    return "delta %.4f bp" % (rate * 10000)


def known_settlements():
    if not os.path.exists(REF_CSV):
        return set()
    with open(REF_CSV) as f:
        return {(r["venue"], r["settle_ts"]) for r in csv.DictReader(f)}


def reference_sample():
    have = known_settlements()
    out = []
    venues = [
        ("okx", "BTC-USD-SWAP",
         "https://www.okx.com/api/v5/public/funding-rate-history?instId=BTC-USD-SWAP&limit=2"),
        ("gate", "BTC_USD",
         "https://api.gateio.ws/api/v4/futures/btc/funding_rate?contract=BTC_USD&limit=2"),
    ]
    for venue, symbol, url in venues:
        try:
            body = get(url)
            if venue == "okx":
                rows = [(int(r["fundingTime"]) // 1000, float(r["fundingRate"])) for r in body["data"]]
            else:
                rows = [(int(r["t"]), float(r["r"])) for r in body]
        except Exception as e:
            append(REF_CSV, ["venue", "symbol", "settle_utc", "settle_ts", "rate_bp", "error"],
                   [venue, symbol, "", "", "", str(e)[:200]])
            out.append("%s FAILED" % venue)
            continue
        for settle_ts, rate in rows:
            if (venue, str(settle_ts)) in have:
                continue
            append(REF_CSV, ["venue", "symbol", "settle_utc", "settle_ts", "rate_bp", "error"],
                   [venue, symbol, iso(settle_ts), settle_ts, round(rate * 10000, 6), ""])
            out.append("%s %.3f bp" % (venue, rate * 10000))
    return ", ".join(out) or "reference: nothing new"


def seconds_to_boundary(now):
    """Seconds until the next 8-hour settlement, always positive."""
    return (int(now) // SETTLE + 1) * SETTLE - now


def main():
    """Sample once, or twice straddling the settlement if a run lands near one.

    Cron on a shared runner is not precise: GitHub says scheduled workflows can be delayed
    under load, and the worst delays are at the top of the hour, which is exactly when
    Delta settles. So a run that starts within six minutes of a boundary waits for it and
    takes a sample either side. That turns an imprecise schedule into a precise sample at
    the one moment that matters, without needing a machine that is always on.
    """
    wait = seconds_to_boundary(time.time())
    if 0 < wait <= 360:
        print("boundary in %.0fs: waiting for it" % wait)
        time.sleep(max(0.0, wait - 20))
        for name, fn in (("delta-pre", delta_sample), ("reference", reference_sample)):
            try:
                print("%-9s %s" % (name, fn()))
            except Exception as e:
                print("%-9s FAILED %s" % (name, e))
        time.sleep(35)
        try:
            print("%-9s %s" % ("delta-post", delta_sample()))
        except Exception as e:
            print("delta-post FAILED %s" % e)
        return
    for name, fn in (("delta", delta_sample), ("reference", reference_sample)):
        try:
            print("%-9s %s" % (name, fn()))
        except Exception as e:
            print("%-9s FAILED %s" % (name, e))


if __name__ == "__main__":
    main()
