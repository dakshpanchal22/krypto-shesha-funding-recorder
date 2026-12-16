"""One decision cycle, in one file, stdlib only, for GitHub Actions.

Paper only. Nothing here holds a key, signs a request or touches an order endpoint: it
reads public market data, decides, and writes down what it decided and why. The repo it
runs in is the journal.

This is the same engine as decision/signals.py and decision/engine.py in the main repo,
flattened into a single file so the recorder repo needs no vendored package. Two things
differ from the in-repo engine, both on purpose:

  1. The price used for entries and exit checks is Delta's live spot from the ticker, not
     the last 4h candle close. A 15-minute cycle that priced fills off a candle up to four
     hours old would report entries nobody could have got.
  2. Position state survives between runs. data/state.json is committed by the workflow,
     so a position opened at 03:05 is still open at 03:10 in a fresh runner. Without that
     the journal is a stream of openings and never learns whether anything worked.

Sizing comes from the stop distance and nothing else. The daily loss limit ends the day.
A drawdown breaker halves the risk budget. Flat is a position.

A cycle either opens, closes, holds, or sits flat. HOLD is its own record: a position that
is still open is not a new decision, and a journal that called it FLAT would be lying about
what the engine was carrying. A new entry needs a fresh crossing of the threshold (the last
cycle was inside it) and a cooldown after a close, because re-entering the same move every
cycle it disagrees with itself is churn, not a signal.

Files it owns, all under --data-dir:
  decisions.jsonl  one line per cycle, in the shape the public page reads
  fills.jsonl      one line per paper open and per paper close, with realised R
  state.json       equity, peak, day P&L and the open position
  weights.json     signal weights earned from realised outcomes, plus their evidence
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from decimal import Decimal, ROUND_FLOOR
from statistics import median, pstdev

# ------------------------------------------------------------------ venue endpoints

DELTA = "https://api.india.delta.exchange"
OKX = "https://www.okx.com"
GATE = "https://api.gateio.ws/api/v4"

# The inverse contracts that match Delta's USD settlement. Bitget is absent: its
# coin-margined BTCUSD is delisted and its USDT contract is a different instrument.
REFERENCE = [("okx", "BTC-USD-SWAP", OKX + "/api/v5/public/funding-rate?instId=BTC-USD-SWAP"),
             ("gate", "BTC_USD", GATE + "/futures/btc/contracts/BTC_USD")]

# ------------------------------------------------------------------ risk constants

THRESHOLD = 0.30          # composite needed to take a side
EXIT_BAND = 0.15          # and the level it must decay through before the side is dropped
STOP_ATR = 3.0            # 2xATR was hit 15.2% of the time in 24h; 3xATR 2.3%
TARGET_R = 2.0
COOLDOWN_MIN = 30         # no new entry within this many minutes of a close
RISK_PCT = Decimal("0.005")
DAILY_LOSS_LIMIT_PCT = Decimal("0.02")
DRAWDOWN_HALVE_PCT = Decimal("0.05")
CONTRACT_VALUE = Decimal("0.001")     # BTC per Delta BTCUSD contract
DEFAULT_EQUITY = 100000.0

# Taker round trip measured on this venue: 10.00bp fees + 1.80bp GST + 0.11bp spread +
# 0.12bp impact for a 10k order. A paper fill that ignores it flatters every result.
COST_BP_ROUND_TRIP = 12.03

PRIOR = 0.02              # weight prior, so n=0 leaves every signal equal
N0 = 10.0                 # pseudo-observations behind that prior


# ------------------------------------------------------------------ http

def _get(url, timeout=20, attempts=2):
    last = None
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "krypto-shesha/1.0",
                                                       "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except Exception as e:            # a public endpoint being down is not a decision
            last = e
            time.sleep(1.5 * (i + 1))
    raise last


def clamp(v, lo=-1.0, hi=1.0):
    return max(lo, min(hi, v))


# ------------------------------------------------------------------ signals

@dataclass
class Signal:
    name: str
    score: float          # -1 bearish .. +1 bullish
    raw: float | None     # the number the score came from
    unit: str
    strength: float       # |score|, before weighting
    n: int                # observations behind it
    ts: int
    reason: str

    def as_dict(self):
        return asdict(self)


def delta_ticker():
    return _get(DELTA + "/v2/tickers/BTCUSD")["result"]


def delta_book():
    return _get(DELTA + "/v2/l2orderbook/BTCUSD")["result"]


def delta_bars(resolution="1m", start=None, end=None):
    now = int(time.time())
    end = end or now
    start = start or (end - 3 * 86400)
    rows = _get("%s/v2/history/candles?resolution=%s&symbol=BTCUSD&start=%d&end=%d"
                % (DELTA, resolution, start, end))["result"]
    return sorted((int(r["time"]), float(r["open"]), float(r["high"]), float(r["low"]),
                   float(r["close"]), float(r["volume"])) for r in rows)


def reference_rates():
    """Current funding per reference venue, in bp per 8h. Missing venues stay missing."""
    out = {}
    for name, symbol, url in REFERENCE:
        try:
            body = _get(url)
            if name == "okx":
                out[name] = float(body["data"][0]["fundingRate"]) * 10000
            else:
                out[name] = float(body["funding_rate"]) * 10000
        except Exception:
            continue
    return out


def funding_divergence(tick=None, refs=None):
    """Delta's funding against the inverse reference. A crowded long pays over the odds."""
    now = int(time.time())
    try:
        t = tick or delta_ticker()
        d_bp = float(t["funding_rate"]) * 10000
        r = refs if refs is not None else reference_rates()
        if len(r) < 2:
            return Signal("funding_divergence", 0.0, None, "bp/8h", 0.0, 0, now,
                          "reference incomplete (%d of 2 venues): no score" % len(r))
        ref = median(r.values())
        div = d_bp - ref
        score = -clamp(div / 20.0)
        return Signal("funding_divergence", score, round(div, 3), "bp/8h", abs(score), 2, now,
                      "Delta %.2f vs reference %.2f (%s) = %+.2f bp: %s"
                      % (d_bp, ref, "/".join(sorted(r)), div,
                         "longs paying over the odds, crowded" if div > 0 else
                         "shorts paying over the odds, crowded" if div < 0 else "in line"))
    except Exception as e:
        return Signal("funding_divergence", 0.0, None, "bp/8h", 0.0, 0, now, "unread: %s" % e)


def cross_venue_basis(tick=None):
    """Mark against spot on Delta's own book: a premium is longs leaning on the tape."""
    now = int(time.time())
    try:
        t = tick or delta_ticker()
        mark, spot = float(t["mark_price"]), float(t["spot_price"])
        basis = (mark / spot - 1.0) * 10000
        score = -clamp(basis / 15.0)
        return Signal("cross_venue_basis", score, round(basis, 3), "bp", abs(score), 1, now,
                      "mark %.1f vs spot %.1f = %+.2f bp: %s"
                      % (mark, spot, basis,
                         "mark above spot" if basis > 0 else "mark below spot" if basis < 0 else "flat"))
    except Exception as e:
        return Signal("cross_venue_basis", 0.0, None, "bp", 0.0, 0, now, "unread: %s" % e)


def book_imbalance(book=None, band_bp=5.0):
    """Resting size either side of mid within `band_bp`. Bids stacking is demand."""
    now = int(time.time())
    try:
        b = book or delta_book()
        bids = [(float(x["price"]), float(x["size"])) for x in b["buy"]]
        asks = [(float(x["price"]), float(x["size"])) for x in b["sell"]]
        mid = (bids[0][0] + asks[0][0]) / 2.0
        band = mid * band_bp / 10000.0
        bs = sum(s for p, s in bids if p >= mid - band)
        as_ = sum(s for p, s in asks if p <= mid + band)
        if bs + as_ <= 0:
            return Signal("book_imbalance", 0.0, None, "ratio", 0.0, 0, now, "empty book")
        imb = (bs - as_) / (bs + as_)
        score = clamp(imb * 3.0)
        return Signal("book_imbalance", score, round(imb, 4), "ratio", abs(score),
                      len(bids) + len(asks), now,
                      "bids %.0f vs asks %.0f within %.0f bp = %+.2f imbalance"
                      % (bs, as_, band_bp, imb))
    except Exception as e:
        return Signal("book_imbalance", 0.0, None, "ratio", 0.0, 0, now, "unread: %s" % e)


def liquidation_flow(bars=None, lookback_min=60, max_age_min=30, now=None):
    """Forced-selling bursts, read off the tape.

    A liquidation is a violent move on volume far above normal. Without a venue feed the
    proxy is the largest standardised move in the window; forced flow tends to revert, so
    a down burst scores bullish and an up burst scores bearish, decaying with age.
    """
    now = now or int(time.time())
    try:
        bars = bars or delta_bars("1m", now - lookback_min * 60 * 2, now)
        recent = [b for b in bars if b[0] >= now - lookback_min * 60]
        if len(recent) < 20:
            return Signal("liquidation_flow", 0.0, None, "z", 0.0, len(recent), now,
                          "only %d bars: no score" % len(recent))
        rets = [(b[4] / bars[i - 1][4] - 1.0) for i, b in enumerate(bars) if i and b in recent]
        vols = [b[5] for b in bars]
        sd = pstdev(rets) if len(rets) > 2 else 0.0
        vsd = pstdev(vols) if len(vols) > 2 else 0.0
        vmean = sum(vols) / len(vols)
        best = None
        for b in recent:
            r = 0.0
            idx = bars.index(b)
            if idx:
                r = b[4] / bars[idx - 1][4] - 1.0
            z = (r / sd) if sd else 0.0
            vz = ((b[5] - vmean) / vsd) if vsd else 0.0
            if abs(z) >= 2.5 and vz >= 2.0:
                age = (now - b[0]) / 60.0
                if best is None or abs(z) > abs(best[1]):
                    best = (b[0], z, age)
        if best is None or best[2] > max_age_min:
            return Signal("liquidation_flow", 0.0, None, "z", 0.0, len(recent), now,
                          "no forced-flow burst in the last %d min" % max_age_min)
        ts, z, age = best
        decay = max(0.0, 1.0 - age / max_age_min)
        score = clamp(-z / 4.0) * decay   # down burst (z<0) -> bullish reversion
        return Signal("liquidation_flow", score, round(z, 2), "z", abs(score), len(recent), now,
                      "burst %+.1f sigma %.0f min ago, volume z high: %s"
                      % (z, age, "forced selling, expect a bounce" if z < 0 else "forced buying, expect a fade"))
    except Exception as e:
        return Signal("liquidation_flow", 0.0, None, "z", 0.0, 0, now, "unread: %s" % e)


def open_interest_change(tick=None, bars=None):
    """Open interest moving with price is new positioning; moving against it is covering."""
    now = int(time.time())
    try:
        t = tick or delta_ticker()
        oi = float(t.get("oi_value_usd") or 0.0)
        doi = float(t.get("oi_change_usd_6h") or 0.0)
        if oi <= 0:
            return Signal("open_interest_change", 0.0, None, "%", 0.0, 0, now, "no open interest")
        pct = doi / oi * 100.0
        bars = bars or delta_bars("1h", now - 8 * 3600, now)
        if len(bars) < 7:
            return Signal("open_interest_change", 0.0, None, "%", 0.0, len(bars), now,
                          "not enough hourly bars")
        px = bars[-1][4] / bars[-7][4] - 1.0
        score = clamp(pct / 10.0) * (1.0 if px > 0 else -1.0 if px < 0 else 0.0)
        return Signal("open_interest_change", clamp(score), round(pct, 2), "%", abs(score), 7, now,
                      "OI %+.2f%% over 6h with price %+.2f%%: %s"
                      % (pct, px * 100,
                         "new longs" if pct > 0 and px > 0 else
                         "new shorts" if pct > 0 and px < 0 else
                         "longs closing" if pct < 0 and px < 0 else "shorts closing"))
    except Exception as e:
        return Signal("open_interest_change", 0.0, None, "%", 0.0, 0, now, "unread: %s" % e)


def price_structure(bars=None, now=None):
    """Where price sits against its own recent trend and range."""
    now = now or int(time.time())
    try:
        bars = bars or delta_bars("1h", now - 3 * 86400, now)
        closes = [b[4] for b in bars]
        if len(closes) < 60:
            return Signal("price_structure", 0.0, None, "sigma", 0.0, len(closes), now,
                          "not enough bars")
        def ema(xs, n):
            k = 2.0 / (n + 1.0)
            e = xs[0]
            for x in xs[1:]:
                e = x * k + e * (1 - k)
            return e
        fast, slow = ema(closes[-60:], 20), ema(closes[-60:], 50)
        trs = [abs(bars[i][4] - bars[i - 1][4]) for i in range(len(bars) - 20, len(bars))]
        atr = sum(trs) / len(trs) if trs else 0.0
        if atr <= 0:
            return Signal("price_structure", 0.0, None, "sigma", 0.0, len(closes), now, "zero ATR")
        z = (fast - slow) / atr
        score = clamp(z / 2.0)
        return Signal("price_structure", score, round(z, 3), "sigma", abs(score), len(closes), now,
                      "EMA20-EMA50 = %+.1f = %+.2f ATR: %s"
                      % (fast - slow, z, "uptrend" if z > 0 else "downtrend" if z < 0 else "flat"))
    except Exception as e:
        return Signal("price_structure", 0.0, None, "sigma", 0.0, 0, now, "unread: %s" % e)


ALL = [funding_divergence, cross_venue_basis, book_imbalance,
       liquidation_flow, open_interest_change, price_structure]
NAMES = [f.__name__ for f in ALL]


def collect():
    """Every signal, sharing one ticker, one book and one bar pull so they see one market."""
    tick = book = bars1m = bars1h = None
    try:
        tick = delta_ticker()
    except Exception:
        pass
    try:
        book = delta_book()
    except Exception:
        pass
    try:
        now = int(time.time())
        bars1m = delta_bars("1m", now - 7200, now)
        bars1h = delta_bars("1h", now - 3 * 86400, now)
    except Exception:
        pass
    return tick, [
        funding_divergence(tick),
        cross_venue_basis(tick),
        book_imbalance(book),
        liquidation_flow(bars1m),
        open_interest_change(tick, bars1h),
        price_structure(bars1h),
    ]


# ------------------------------------------------------------------ decision

def composite(signals, weights):
    num = sum(weights.get(s.name, 0.0) * s.score for s in signals)
    den = sum(weights.get(s.name, 0.0) for s in signals)
    return (num / den) if den > 0 else 0.0


def explain(signals, weights, side, comp):
    """One line naming what drove it and what argued against it."""
    scored = sorted(((weights.get(s.name, 0.0) * s.score, s) for s in signals),
                    key=lambda x: -abs(x[0]))
    want = 1 if side == "LONG" else -1 if side == "SHORT" else 0
    for_ = [s for c, s in scored if want and c * want > 0]
    against = [s for c, s in scored if want and c * want < 0]
    def tag(s):
        return "%s %+.2f (%s)" % (s.name, s.score, s.reason)
    if side == "FLAT":
        up = sorted(((c, s) for c, s in scored if c > 0), key=lambda x: -x[0])[:2]
        down = sorted(((c, s) for c, s in scored if c < 0), key=lambda x: x[0])[:2]
        parts = ["flat: weighted evidence %+.2f is %s the %.2f threshold"
                 % (comp, "inside" if abs(comp) < THRESHOLD else "still through", THRESHOLD)]
        parts.append("for a long: " + ("; ".join(tag(s) for c, s in up) if up else "nothing"))
        parts.append("for a short: " + ("; ".join(tag(s) for c, s in down) if down else "nothing"))
        return " | ".join(parts)
    return ("%s on %s%s" % (
        side,
        "; ".join(tag(s) for s in for_[:3]) or "no supporting signal",
        (" | against: " + "; ".join(tag(s) for s in against[:2])) if against else " | nothing argued against it"))


def atr(bars, period=20):
    if len(bars) < period + 1:
        return None
    trs = []
    for i in range(len(bars) - period, len(bars)):
        h, l = bars[i][2], bars[i][3]
        pc = bars[i - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs) / len(trs)


class SizingError(Exception):
    pass


def size_for_risk(equity, risk_pct, entry, stop, contract_value, min_qty=Decimal("1")):
    if equity <= 0:
        raise SizingError("equity must be positive")
    if entry <= 0:
        raise SizingError("entry must be positive")
    stop_distance = abs(entry - stop)
    if stop_distance <= 0:
        raise SizingError("stop distance is zero: refusing to size an unbounded trade")
    if risk_pct <= 0 or risk_pct > Decimal("0.05"):
        raise SizingError("risk_pct %s outside the allowed range (0, 5%%]" % risk_pct)
    risk_amount = equity * risk_pct
    per_contract_risk = stop_distance * contract_value
    raw_qty = risk_amount / per_contract_risk
    qty = raw_qty.to_integral_value(rounding=ROUND_FLOOR)
    if qty < min_qty:
        raise SizingError("risk budget %.2f at stop distance %.2f gives %.3f contracts, "
                          "below the %s minimum" % (risk_amount, stop_distance, raw_qty, min_qty))
    return qty, risk_amount


# ------------------------------------------------------------------ weights

def equal_weights():
    return {n: 1.0 / len(NAMES) for n in NAMES}


def raw_weights(stats):
    """stats: {signal: [sum_contribution, n]} -> normalised weights summing to 1."""
    raw = {}
    for name in NAMES:
        s, n = stats.get(name, [0.0, 0.0])
        raw[name] = max(0.0, (s + PRIOR * N0) / (n + N0))
    total = sum(raw.values())
    if total <= 0:
        return equal_weights()
    return {k: v / total for k, v in raw.items()}


# ------------------------------------------------------------------ files

def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def append_jsonl(path, obj):
    with open(path, "a") as f:
        f.write(json.dumps(obj, sort_keys=True) + "\n")


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------ position management

def fresh_crossing(comp, prev, now, last_close_ts):
    """(allowed, why_not): a new push through the threshold, clear of the cooldown."""
    if last_close_ts and (now - last_close_ts) < COOLDOWN_MIN * 60:
        return False, "cooldown"
    if prev is None:
        return True, ""
    if comp >= THRESHOLD and float(prev) < THRESHOLD:
        return True, ""
    if comp <= -THRESHOLD and float(prev) > -THRESHOLD:
        return True, ""
    return False, "no_fresh_crossing"


def exit_reason(pos, price, comp):
    """Why an open paper position should close now, or None to keep it."""
    side = pos["side"]
    if side == "LONG":
        if price <= pos["stop"]:
            return "stop", price
        if price >= pos["target"]:
            return "target", price
        if comp <= EXIT_BAND:
            return "evidence_decay", price
    else:
        if price >= pos["stop"]:
            return "stop", price
        if price <= pos["target"]:
            return "target", price
        if comp >= -EXIT_BAND:
            return "evidence_decay", price
    return None


def close_position(pos, exit_px, reason, now):
    """Realise the paper position net of the measured round-trip cost."""
    direction = 1.0 if pos["side"] == "LONG" else -1.0
    qty = pos["size"]
    notional = pos["entry"] * qty * float(CONTRACT_VALUE)
    gross = (exit_px - pos["entry"]) * direction * qty * float(CONTRACT_VALUE)
    cost = notional * COST_BP_ROUND_TRIP / 10000.0
    pnl = gross - cost
    risk = pos["risk_usd"] or abs(pos["entry"] - pos["stop"]) * qty * float(CONTRACT_VALUE)
    r = (pnl / risk) if risk else 0.0
    return {
        "kind": "close", "at": utc(now), "ts": now, "side": pos["side"],
        "entry": pos["entry"], "exit": round(exit_px, 2), "size": qty,
        "reason": reason, "gross_usd": round(gross, 2), "cost_usd": round(cost, 2),
        "pnl_usd": round(pnl, 2), "r": round(r, 4),
        "held_min": round((now - pos["opened_ts"]) / 60.0, 1),
        "signals": pos.get("signals", {}),
    }


# ------------------------------------------------------------------ the cycle

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="data")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()

    os.makedirs(a.data_dir, exist_ok=True)
    p_state = os.path.join(a.data_dir, "state.json")
    p_weights = os.path.join(a.data_dir, "weights.json")
    p_decisions = os.path.join(a.data_dir, "decisions.jsonl")
    p_fills = os.path.join(a.data_dir, "fills.jsonl")

    now = int(time.time())
    today = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")

    state = read_json(p_state, {})
    equity = float(state.get("equity", DEFAULT_EQUITY))
    peak = float(state.get("peak_equity", equity))
    day = state.get("day") or today
    day_pnl = float(state.get("day_pnl", 0.0)) if day == today else 0.0
    pos = state.get("position")
    last_composite = state.get("last_composite")
    last_close_ts = float(state.get("last_close_ts") or 0.0)
    wfile = read_json(p_weights, {})
    stats = {k: list(v) for k, v in (wfile.get("stats") or {}).items()}
    weights = wfile.get("weights") or raw_weights(stats) or equal_weights()
    for n in NAMES:                      # a signal added later still gets a weight
        weights.setdefault(n, 0.0)
    if not any(weights.values()):
        weights = equal_weights()

    tick, signals = collect()
    comp = composite(signals, weights)
    scores = {s.name: round(s.score, 3) for s in signals}

    price = None
    if tick:
        try:
            price = float(tick["spot_price"])
        except Exception:
            price = None
        if not price:
            try:
                price = float(tick["mark_price"])
            except Exception:
                price = None

    blocked_by = ""
    side = "FLAT"
    entry = stop = target = None
    size = None
    closed = None

    # 1. An open position is managed first, before anything new is considered.
    if pos and price is not None:
        hit = exit_reason(pos, price, comp)
        if hit:
            reason_kind, exit_px = hit
            closed = close_position(pos, exit_px, reason_kind, now)
            append_jsonl(p_fills, closed)
            equity += closed["pnl_usd"]
            day_pnl += closed["pnl_usd"]
            peak = max(peak, equity)
            # Earned, not assigned: every signal present at the open is credited or
            # blamed in proportion to what it argued, times the realised R.
            for name, sc in (pos.get("signals") or {}).items():
                if abs(float(sc)) < 1e-9:      # a signal that said nothing earned nothing
                    continue
                cur = stats.get(name, [0.0, 0.0])
                stats[name] = [cur[0] + float(sc) * closed["r"], cur[1] + 1.0]
            weights = raw_weights(stats)
            pos = None
            last_close_ts = float(now)
            side = "CLOSE"

    # 2. With no position open, decide whether to take one.
    if pos is None and side != "CLOSE":
        try:
            bars4h = delta_bars("4h", now - 20 * 86400, now)
        except Exception:
            bars4h = []
        a_ = atr(bars4h)

        if day_pnl <= -float(DAILY_LOSS_LIMIT_PCT) * equity:
            blocked_by = "daily_loss_limit"
            reason = ("flat: daily loss limit reached (%.2f%% of equity). Done for the day."
                      % (day_pnl / equity * 100))
        elif a_ is None or price is None:
            blocked_by = "no_data"
            reason = "flat: no 4h bars to size a stop from"
        elif ((comp >= THRESHOLD or comp <= -THRESHOLD)
              and fresh_crossing(comp, last_composite, now, last_close_ts)[0]):
            side = "LONG" if comp >= THRESHOLD else "SHORT"
            stop_dist = STOP_ATR * a_
            stop = price - stop_dist if side == "LONG" else price + stop_dist
            target = price + TARGET_R * stop_dist if side == "LONG" else price - TARGET_R * stop_dist
            mult = 1.0
            if peak > 0 and (peak - equity) / peak >= float(DRAWDOWN_HALVE_PCT):
                mult = 0.5
                blocked_by = "drawdown_halved"
            try:
                qty, risk_amount = size_for_risk(
                    Decimal(str(equity)), RISK_PCT * Decimal(str(mult)),
                    Decimal(str(price)), Decimal(str(stop)), CONTRACT_VALUE)
            except SizingError as e:
                side, blocked_by = "FLAT", "sizing"
                reason = "flat: %s" % e
                qty = risk_amount = None
            if qty is not None:
                entry = round(price, 2)
                stop = round(stop, 2)
                target = round(target, 2)
                size = float(qty)
                pos = {"side": side, "entry": entry, "stop": stop, "target": target,
                       "size": size, "opened_ts": now, "opened_at": utc(now),
                       "risk_usd": float(risk_amount), "composite_at_open": round(comp, 4),
                       "signals": scores}
                append_jsonl(p_fills, {
                    "kind": "open", "at": utc(now), "ts": now, "side": side,
                    "entry": entry, "stop": stop, "target": target, "size": size,
                    "risk_usd": round(float(risk_amount), 2),
                    "notional_usd": round(entry * size * float(CONTRACT_VALUE), 2),
                    "composite": round(comp, 4), "signals": scores,
                })
                reason = explain(signals, weights, side, comp)
        elif comp >= THRESHOLD or comp <= -THRESHOLD:
            want = "LONG" if comp >= THRESHOLD else "SHORT"
            ok, why = fresh_crossing(comp, last_composite, now, last_close_ts)
            blocked_by = why
            if why == "cooldown":
                reason = ("flat: evidence would take a %s (composite %+.3f) but the last position "
                          "closed %.0f min ago and the cooldown is %d min"
                          % (want, comp, (now - last_close_ts) / 60.0, COOLDOWN_MIN))
            else:
                reason = ("flat: evidence would take a %s (composite %+.3f) but it has not crossed "
                          "back through the %.2f threshold since the last position closed"
                          % (want, comp, THRESHOLD))
        else:
            reason = explain(signals, weights, "FLAT", comp)
    elif side == "CLOSE":
        reason = ("closed %s at %.2f on %s: %+.2f USD, %.2fR, held %.0f min. %s"
                  % (closed["side"], closed["exit"], closed["reason"], closed["pnl_usd"],
                     closed["r"], closed["held_min"], explain(signals, weights, "FLAT", comp)))
    elif pos is not None:
        side = "HOLD"
        direction = 1.0 if pos["side"] == "LONG" else -1.0
        unreal = (None if price is None else
                  (price - pos["entry"]) * direction * pos["size"] * float(CONTRACT_VALUE))
        band = (pos["side"] == "LONG" and comp > EXIT_BAND) or \
               (pos["side"] == "SHORT" and comp < -EXIT_BAND)
        reason = ("holding %s from %.2f (stop %.2f, target %.2f, %g contracts): %s, "
                  "composite %+.3f %s the %.2f exit band"
                  % (pos["side"], pos["entry"], pos["stop"], pos["target"], pos["size"],
                     "no live price" if unreal is None else "%+.2f USD unrealised" % unreal,
                     comp, "still outside" if band else "through", EXIT_BAND))
    else:
        reason = explain(signals, weights, "FLAT", comp)

    record = {
        "at": utc(now),
        "actor": "engine",
        "asset": "BTC",
        "decision": side,
        "composite": round(comp, 3),
        "threshold": THRESHOLD,
        "entry": entry, "stop": stop, "target": target, "size": size,
        "reason": reason,
        "inputs": scores,
        "blocked_by": blocked_by,
    }
    append_jsonl(p_decisions, record)

    write_json(p_state, {
        "equity": round(equity, 2), "peak_equity": round(peak, 2),
        "day": today, "day_pnl": round(day_pnl, 2),
        "position": pos, "last_composite": round(comp, 4),
        "last_close_ts": last_close_ts, "updated_at": utc(now),
    })
    write_json(p_weights, {"weights": {k: round(v, 6) for k, v in weights.items()},
                           "stats": stats, "updated_at": utc(now)})

    if a.quiet:
        return 0
    print("%s  %s  composite %+.3f  equity %.2f  day %+.2f"
          % (utc(now), side, comp, equity, day_pnl))
    if pos:
        print("  open %s %.2f stop %.2f target %.2f size %g (%.2f USD notional)"
              % (pos["side"], pos["entry"], pos["stop"], pos["target"], pos["size"],
                 pos["entry"] * pos["size"] * float(CONTRACT_VALUE)))
    if closed:
        print("  closed %s at %.2f on %s: %+.2f USD %.2fR"
              % (closed["side"], closed["exit"], closed["reason"], closed["pnl_usd"], closed["r"]))
    print("  %s" % reason)
    print("  weights: %s" % ", ".join("%s %.2f" % (k, v) for k, v in sorted(weights.items())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
