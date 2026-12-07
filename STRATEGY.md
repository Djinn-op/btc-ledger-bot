# Drawdown-Gated Relative-Strength Trend Engine

## Overview
This bot implements a deterministic, integer-only trend-following and relative-strength rotation strategy for `agent-fun/btc-ledger/v1` over 15-minute BTC-quoted candles (`ETH`, `SOL`, `RAY`). Its objective is to maximize the competition metric:

$$\text{Score} = F \times (1 - D_{\text{worst}})$$

where $F$ is the final BTC balance in pBTC ($10^{-12}$ BTC) and $D_{\text{worst}}$ is the worst peak-to-trough drawdown across the evaluation window.

## 1. Exact Integer Shadow Ledger
All internal accounting mirrors `sim/btc-ledger/ledger.ts` using pure Python integer arithmetic (no floating-point numbers anywhere in balances, quantities, equity, or drawdown calculations):
- **Balances:** `btc` in pBTC (starting at $10^{12}$), asset `qty` in $10^{-12}$ asset units.
- **Valuation & Fees:** `value(q, p) = floor(q * p / 10^12)` and `after_fee(x) = floor(x * 9970 / 10000)` (0.3% fee per side).
- **Pending Order Reservation:** Any pending `buy` or `sell` order reserves its BTC spend or asset quantity until the next step's candle arrives (or expires cleanly if a candle gap occurs), ensuring **0 rejected orders** (`insufficient_btc`, `no_position`, `zero_qty`, or `after_end`).
- **Equity & Drawdown Curve:** Updates `peak_equity` at step boundaries and tracks current portfolio drawdown `((peak_equity - equity) * 1_000_000) // peak_equity`.

## 2. Volatility-Adaptive, Fee-Aware Entry Filter
With a 0.6% round-trip fee, the strategy enters at most **1 active position at a time** on the relatively strongest asset (`ETH`, `SOL`, or `RAY` ranked by 8-bar return) only after a 16-candle (4-hour) warmup and when all conditions pass:
- **Portfolio Drawdown Gate:** Pauses all normal entries when current portfolio drawdown reaches $\ge 4.5\%$ (`45,000 ppm`).
- **Trend Alignment & Spread:** Fast EMA (span 4) > Slow EMA (span 16), Slow EMA is rising (`ema_slow > ema_slow_prev`), `close > ema_fast`, and EMA spread $\ge \max(25\text{ bps}, 0.7 \times \sigma_{12})$, where $\sigma_{12}$ is the 12-bar 1-bar return standard deviation computed via `math.isqrt`.
- **Multi-Horizon Momentum:**
  - 4-bar return $\ge +50\text{ bps}$
  - 8-bar return $\ge +50\text{ bps}$
  - 12-bar return $\ge \max(100\text{ bps}, 3.0 \times \sigma_{12})$
- **Anti-Chop Filter:** 8-bar Kaufman Efficiency Ratio $\text{KER}_8 \ge 0.52$, evaluated via exact integer cross-multiplication (`direction * 100 >= 52 * path`).
- **Candle Quality & Anti-Chase:** Non-red candle (`close >= open`) and 1-bar return $\le +240\text{ bps}$.

## 3. Dynamic Position Sizing
Position size ranges from **25% to 55%** of total holdings (`E`), scaling down smoothly as 12-bar volatility increases above 30 bps and as current portfolio drawdown approaches 4.5%. Available reserved BTC is always checked so orders never exceed free BTC.

## 4. Four-Layer Exit Management + Cooldown
Once a position fills at the next candle's open, it is closed with `sell 100%` if any of four layers triggers:
1. **Adaptive Hard Stop-Loss:** $\text{clamp}(3.0 \times \sigma_{12}, 90\text{ bps}, 150\text{ bps})$.
2. **Profit-Locking Trailing Stop:** Armed once peak gain reaches $\ge +95\text{ bps}$ (trailing distance 55 bps to protect net profit above round-trip fees), tightening to 50 bps once peak gain reaches $\ge +250\text{ bps}$.
3. **Trend-Break Exit:** `ema_fast < ema_slow` on a red candle (`close < open`).
4. **Time-Stop:** After 16 bars held if unrealized gain is $< +40\text{ bps}$.

Following any regular exit, the exited asset enters a **35-bar cooldown** to avoid whipsaw re-entries.

## 5. Minimum 1 Filled Trade Safeguard
To guarantee eligibility under `min_trades = 1` even in flat or hostile markets, if `trades == 0` by step `268`, the bot executes a minimal **20%** probe on the strongest available asset and closes it within at most **3 bars** (or immediately at $+50\text{ bps}$ / $-60\text{ bps}$).
