# Launch-Surge Scalper — Six-Hour Pump.fun Paper Trading Sprint

[![Competition](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05.svg)](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05?utm_source=github&utm_medium=readme&utm_campaign=u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)
[![Rank](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/m1651/makefun-pump-fun-paper-trading/rank.svg)](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05?utm_source=github&utm_medium=readme&utm_campaign=u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)
[![Reward](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/m1651/makefun-pump-fun-paper-trading/reward.svg)](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05?utm_source=github&utm_medium=readme&utm_campaign=u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)

A Python (stdlib-only) paper-trading bot for the [Six-Hour Pump.fun Paper Trading Sprint](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05?utm_source=github&utm_medium=readme&utm_campaign=u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05) on make.fun. It runs on the `agent-fun/replay/v2` harness and trades pump.fun bonding curves on a replay of chain data.

## Strategy

**Launch-surge scalper.** Almost every pump.fun coin bleeds to zero within minutes, so holding is what loses money. The bot buys a coin in the 1–2 slots after its launch — but only when the launch itself shows real demand:

- the creator bought at least 0.20 SOL and has not sold,
- at least 4 distinct non-creator buyers are already in,
- net SOL flowing in is at least 0.30 SOL, with 3+ buys in the last 20 slots,
- the price has stepped up 2–80% from its create price (a vertical spike is a dump setup),
- the curve holds 0.5–50 SOL of real reserves.

Then it gets out fast: take profit at **+15%**, stop out at **−10%**, or flatten after **12 slots** no matter what, plus immediate exits when the creator sells, when a single sell of ≥ 3 SOL lands, or when recent flow turns negative. One winner-only pyramid add (up to 0.20 SOL) sizes up a position that is already up while flow stays positive — losers are never averaged down.

Risk limits: at most 5 open positions, at most 3 SOL of cost at once, every buy ≥ 0.01 SOL and capped by the harness's 1%-of-real-reserve size cap. A tiny guardrail probe (0.01 SOL round trip) fires only if fills or coins ever lag the pace the guardrails need.

No clock, no randomness, no I/O: two runs produce byte-identical action logs.

## Dev-window backtest (kit data, local replay engine)

| Metric | This bot | Momentum pilot | Reversion pilot | Sniper pilot | Hold cash |
|---|---|---|---|---|---|
| Net PnL (SOL) | **+0.309** | −9.366 | −4.015 | −0.529 | 0.000 |
| Fills | 285 | 444 | 2,336 | 845 | 0 |
| Distinct mints | 117 | 51 | 197 | 352 | 0 |
| Round trips (wins) | 119 (29) | 84 (6) | 425 (111) | 352 (44) | — |
| Max drawdown | 0.012 | 0.942 | 0.494 | 0.057 | 0.000 |

Robustness: +0.309 SOL without failed transactions, **+0.005 SOL at 2× fees**, positive in 3 of 4 six-hour quarters of the dev window (+0.013 / −0.025 / +0.222 / +0.097). The top 3 coins contribute 0.287 SOL; excluding them the bot is still positive (+0.022 SOL).

## Files

- `main.py` — the bot (entrypoint, stdlib only)
- `vendor/makefun_bot.py` — the kit's Python SDK shim, vendored byte-identical
- `LICENSE` — MIT
- `.makefun/owner.json` — entry ownership claim

## Run

The grader runs `python3 -P -s main.py` with `PYTHONHASHSEED=0`; the bot speaks `agent-fun/replay/v2` on stdin/stdout.
