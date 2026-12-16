# Krypto Shesha funding recorder

Records Delta India's BTCUSD funding rate, and the matching inverse contracts at OKX and
Gate, into CSV. Delta publishes no funding history endpoint at all, so this is the only
way to build the series the funding-divergence test needs. Nothing here trades, holds keys,
or touches an account: it reads three public endpoints.

## Why it runs here and not on a laptop

A recorder that must run for four to eight months cannot live on a machine that sleeps,
reboots and gets carried around. A public repository gets free GitHub Actions minutes, so
this costs nothing and runs whether any computer of his is on. A failed run shows in the
Actions tab instead of silently missing an hour.

## Cadence, and the one place precision matters

The schedule is every five minutes. GitHub is explicit that scheduled workflows can be
delayed under load, and the worst delays are at the top of the hour, which is exactly when
Delta settles funding (00:00, 08:00, 16:00 UTC).

So `record.py` does not trust the schedule near a settlement: if a run starts within six
minutes of a boundary it waits for the boundary and takes a sample 20 seconds before and 35
seconds after. An imprecise schedule therefore still yields a precise sample at the one
moment that matters, and the pair either side is what shows whether Delta's ticker rate
belongs to the interval opening or the one that just closed.

## Files

`data/delta.csv` one row per run: `ts_utc, ts, funding_bp, mark, spot, close, boundary_utc`.

`data/reference.csv` one row per venue per settlement, deduplicated:
`venue, symbol, settle_utc, settle_ts, rate_bp, error`.

The instruments are named on purpose. Delta's BTCUSD is inverse and settles in USD, so the
matching reference contracts are OKX `BTC-USD-SWAP` and Gate `BTC_USD`. The USDT-margined
contracts are a different instrument and are not recorded: on 16 Dec 2026 they sat on the
other side of zero from the inverse pair, which is how a reference median of -0.01 bp was
produced for two venues that were both at +1.0 bp on the matching contract. Bitget is
absent because its coin-margined BTCUSD contract has been delisted.

## The decision cycle

`decide.py` runs as a second job in the same workflow, on the quarter hour rather than
every five minutes so the journal does not fill the repo with near-identical lines. It
reads the same public endpoints, scores six signals into -1..+1, weights them, applies the
risk layer and writes down what it decided. It places nothing: there is no key, no order
endpoint and no account access anywhere in this repository.

`data/decisions.jsonl` one line per cycle: time, decision, composite, threshold, entry,
stop, target, size, the reason in words, and the score of each input. The public dashboard
reads this shape.

`data/fills.jsonl` one line per paper open and per paper close, with realised R after the
12.03 bp taker round trip measured on this venue.

`data/state.json` equity, peak equity, day P&L and the open paper position. It is committed,
so a position opened in one runner is still open in the next.

`data/weights.json` signal weights earned from realised outcomes, with the evidence behind
each. At n = 0 every signal is equal; a signal that keeps arguing the wrong way loses
weight, and no signal can be talked back up by liking the story.

Rules the file enforces, and why:

- Size comes from the stop distance, never a lot count. 0.5% of equity at risk per position.
- A 2% daily loss limit ends the day and a 5% drawdown below peak halves the risk budget.
  Flat is a position.
- A new entry needs a fresh crossing of the 0.30 threshold and a 30-minute cooldown after a
  close. Without both, the engine re-enters the same move every cycle it disagrees with
  itself, which is churn and pays the round trip for nothing.
- HOLD is its own record. An open position is not a new decision, and the journal does not
  pretend the engine is flat.
- Every exit is attributed: gross, cost, net and R. A paper fill that ignores the round trip
  flatters every result.

## Reading it

A row with an error is a missed sample, not a zero. Count the holes; never fill them.
