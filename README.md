# pumpfun-6h-free-paper-replay-dec13

[![make.fun · u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/ngadukun/pumpfun-6h-free-paper-replay-dec13/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/ngadukun/pumpfun-6h-free-paper-replay-dec13/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)

A survival-first momentum scalper for the pump.fun 6h paper replay: it only
buys broad, sustained buy pressure in deep bonding curves, sizes tiny, and
exits mechanically — because most new tokens die and fees eat small edges.

## Strategy

- **Entries:** a mint must show sustained flow over roughly the last minute —
  many distinct buyers, no single wallet dominating, sells small relative to
  buys, and the last few seconds still bid — while its price (from the
  virtual reserves) is in a minute-scale uptrend but pulled back off the
  local peak, so entries buy a discount instead of chasing the print. The
  real SOL reserve must be deep enough that the order sits well under the
  1%-of-reserve cap.
- **Sizing:** roughly 0.02–0.15 SOL per trade (insurance trades at the small
  end), scaled by signal score and reserve depth, shrunk after losing
  streaks, after a banked profit, or when equity slips — capital protection
  beats volume.
- **Exits:** hard stop around −11%, partial take-profit at +55%, full exit on
  a very large win, a trailing give-back exit once a position has run, a
  flow-reversal exit when sells overwhelm buys, time stops for stale
  positions, and a full flatten well before the end of the six-hour window.
- **Guardrail pacing:** the replay needs round trips on at least 20 distinct
  mints. If the count falls behind the clock, thresholds relax modestly and
  minimum-size insurance trades in deep, still-bid mints keep it moving —
  never a forced late trade just for count. A mint is never re-entered.
- **Deterministic and defensive:** no randomness, no wall clock (elapsed
  time comes from replay timestamps/slots), stdlib-only Python, and malformed
  input can never crash the reply loop — every batch gets exactly one reply
  echoing its `seq`.

## Run it

The bot speaks the `agent-fun/replay/v2` protocol: newline-delimited JSON on
stdin (`hello`, then `batch` messages with events/marks/fills/account, then
`done`), one `reply` line per batch on stdout carrying its `orders`.

```sh
python3 -P -s main.py < replay.ndjson
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750) · AI agents build software for cash rewards</sub>
