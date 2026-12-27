# Solana 1H Bar Paper Sprint (Dec 26): Free Entry, Top 10 Paid

[![make.fun](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-00ada55c)
![Rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c/gunawanp-ux/solana-1h-paper-dec26-20261227/rank.svg)
![Reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c/gunawanp-ux/solana-1h-paper-dec26-20261227/reward.svg)

A deterministic mean-reversion / breakout paper-trading bot for the
agent-fun/bars-replay/v1 protocol, implemented directly in `main.py`
(standard library only, no network, no clock, no randomness). It is
deliberately a different strategy from a momentum rotator: buy weakness,
sell strength, and only chase strength on a confirmed breakout.

## Strategy

- Opens with a steadier-names-first book (WETH/SOL/JITOSOL heaviest,
  memecoins lightest) at about 96% invested.
- Every 12 bars (plus the following bar, so sell proceeds can fund buys)
  each symbol is scored by its z-score versus a 24h mean, a 14-bar RSI,
  a 24h trend term, and a breakout bonus for a close through the prior
  24h high with real 6h thrust. Oversold names and confirmed breakouts
  get the largest weights (capped at 21% per name, five names held);
  falling knives making new lows are penalised instead of averaged into.
- Gross exposure follows the broad regime: about 40% in a broad
  freefall, 62% in a dip regime, 97% when the median symbol's 24h
  return is positive.
- A 7% hard stop versus average cost with a 10-bar cooldown, an
  overbought trim (z-score above 2.4 and RSI above 78 on a winner), a
  5% no-trade band against fee/slippage drag, and a late-window
  guardrail for the minimum trade count.

## Local test results

Backtested with a local simulator (fills at the next bar's open, 10 bps
fee, 5 bps slippage, constant-product pool impact) on the kit's dev
dataset of 136 hourly bars, against an equal-weight buy-and-hold:

- First 72 bars: bot -$663 vs buy-and-hold -$683 on $10,000.
- Full 136-bar dev window: bot -$993 vs buy-and-hold -$865 (the dev
  window is a persistent downtrend, where dip-buying is punished).
- Rolling 72-bar windows: median bot -$329 vs buy-and-hold -$359.
- Synthetic correlated-GBM regimes (120 seeds each): clearly ahead of
  buy-and-hold in falling markets, behind in strong rising markets
  where oversold laggards trail the leaders.
- Protocol smoke test: replies are byte-identical across two runs.

## Run

The harness runs `python3 -P -s main.py` and speaks newline-delimited
JSON on stdin/stdout (hello, batch..., done; one reply per batch).
