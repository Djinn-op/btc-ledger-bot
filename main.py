"""Drawdown-Gated Relative-Strength Trend Engine for agent-fun/btc-ledger/v1.

Pure Python 3 standard-library implementation using exact integer arithmetic for
all ledger accounting, equity tracking, drawdown gating, and indicator math.
"""

from dataclasses import dataclass
import json
import math
import sys

# --- Protocol & Exact Ledger Constants (matching sim/btc-ledger/ledger.ts) ---
PBTC_PER_BTC = 10**12
START_PBTC = PBTC_PER_BTC
QTY_PER_UNIT = 10**12
FEE_BPS = 30
BPS = 10_000
PPM = 1_000_000  # 1 bps = 100 ppm
STEP_MS = 15 * 60_000
UNIVERSE = ("ETH", "SOL", "RAY")
UNIVERSE_ORDER = {asset: idx for idx, asset in enumerate(UNIVERSE)}

HOLD = {"action": "hold"}

# --- Strategy Constants (in ppm where 1 bps = 100 ppm) ---
WARMUP_CANDLES = 16
FAST_EMA_SPAN = 4
SLOW_EMA_SPAN = 16
EMA_SCALE = 1_000_000

MIN_EMA_SPREAD_PPM = 25 * 100        # 25 bps
VOL_SPREAD_NUM = 7                   # 0.7 * vol_12bar
VOL_SPREAD_DEN = 10
MIN_RET4_PPM = 50 * 100              # +50 bps
MIN_RET8_PPM = 50 * 100              # +50 bps (intermediate trend consistency)
MIN_RET12_PPM = 100 * 100            # +100 bps
VOL_RET12_MULT = 3                   # 3.0 * vol_12bar
KER_WINDOW = 8
MIN_KER_PCT = 52                     # 0.52
MAX_SPIKE_1BAR_PPM = 240 * 100       # +240 bps

MIN_POS_PCT = 25
MAX_POS_PCT = 55
PAUSE_DD_PPM = 450 * 100             # 4.5% portfolio drawdown gate

HARD_STOP_MIN_PPM = 90 * 100         # 90 bps
HARD_STOP_MAX_PPM = 150 * 100        # 150 bps
TRAIL_ARM_PPM = 95 * 100             # +95 bps peak gain arms trailing stop
TRAIL_TIGHT_ARM_PPM = 250 * 100      # +250 bps peak gain tightens trail
TRAIL_BASE_PPM = 55 * 100            # 55 bps trailing stop (fee-aware lock above +95 bps)
TRAIL_TIGHT_PPM = 50 * 100           # 50 bps tight trailing stop
TIME_STOP_BARS = 16
TIME_STOP_MIN_GAIN_PPM = 40 * 100    # +40 bps
COOLDOWN_BARS = 35

PROBE_STEP = 268
PROBE_PCT = 20
PROBE_MAX_BARS = 3
PROBE_TP_PPM = 50 * 100              # +50 bps
PROBE_SL_PPM = 60 * 100              # -60 bps
SAFE_LAST_STEP = 287                 # Avoid placing new orders on step 287 (after_end)


def value_pbtc(qty: int, price: int) -> int:
    """Return exact integer value floor(qty * price / 10^12)."""
    return (qty * price) // QTY_PER_UNIT


def after_fee(amount: int) -> int:
    """Return exact integer proceeds/spend after 0.3% fee."""
    return (amount * (BPS - FEE_BPS)) // BPS


def ret_ppm(now_val: int, prev_val: int) -> int:
    """Compute signed return in ppm (1 bps = 100 ppm) with exact integer math."""
    if prev_val <= 0:
        return 0
    if now_val >= prev_val:
        return ((now_val - prev_val) * PPM) // prev_val
    return -(((prev_val - now_val) * PPM) // prev_val)


def clamp(val: int, lo: int, hi: int) -> int:
    """Clamp integer val to [lo, hi]."""
    if val < lo:
        return lo
    if val > hi:
        return hi
    return val


@dataclass
class PendingOrder:
    asset: str
    side: str  # "buy" or "sell"
    amount: int  # spend in pBTC for buy, qty in 10^-12 units for sell
    t_decided: int
    step_decided: int
    is_probe: bool = False


@dataclass
class PositionMeta:
    asset: str
    entry_price: int
    entry_step: int
    peak_price: int
    is_probe: bool


@dataclass
class AssetState:
    candles: list[tuple[int, int, int, int, int]]  # (t, o, h, l, c)
    ema_fast: int = 0
    ema_slow: int = 0
    ema_slow_prev: int = 0
    cooldown_until_step: int = -1
    last_ret8_ppm: int = -10**12
    last_step_seen: int = -1


class ShadowLedgerBot:
    """Deterministic integer-only Shadow Ledger and Relative-Strength Trend Engine."""

    def __init__(self) -> None:
        self.btc: int = START_PBTC
        self.qty: dict[str, int] = {a: 0 for a in UNIVERSE}
        self.latest_close: dict[str, int] = {}
        self.pending: list[PendingOrder] = []
        self.trades: int = 0

        self.t0: int | None = None
        self.current_t: int | None = None
        self.current_step: int = -1
        self.peak_equity: int = START_PBTC

        self.assets: dict[str, AssetState] = {
            a: AssetState(candles=[]) for a in UNIVERSE
        }
        self.active_pos: PositionMeta | None = None

    def _get_asset(self, name: str) -> AssetState:
        if name not in self.assets:
            self.assets[name] = AssetState(candles=[])
            self.qty.setdefault(name, 0)
        return self.assets[name]

    def equity(self) -> int:
        """Exact total holdings: BTC plus every position valued at latest close."""
        total = self.btc
        for asset, q in self.qty.items():
            if q > 0:
                price = self.latest_close.get(asset, 0)
                if price > 0:
                    total += value_pbtc(q, price)
        return total

    def reserved_btc(self) -> int:
        return sum(p.amount for p in self.pending if p.side == "buy")

    def reserved_qty(self, asset: str) -> int:
        return sum(p.amount for p in self.pending if p.side == "sell" and p.asset == asset)

    def current_drawdown_ppm(self, eq: int) -> int:
        if eq >= self.peak_equity or self.peak_equity <= 0:
            return 0
        return ((self.peak_equity - eq) * PPM) // self.peak_equity

    def _update_peak_if_new_step(self, t_new: int) -> None:
        """Finalize previous step's equity curve point when step timestamp advances."""
        if self.current_t is None:
            self.t0 = t_new
            self.current_t = t_new
            self.current_step = 0
            return
        if t_new > self.current_t:
            # Any unresolved pending orders from earlier steps missed their next candle.
            self._expire_missed_pending(t_new)
            eq = self.equity()
            if eq > self.peak_equity:
                self.peak_equity = eq
            self.current_t = t_new
            self.current_step = (t_new - self.t0) // STEP_MS

    def _expire_missed_pending(self, t_new: int, current_asset: str | None = None) -> None:
        """Clear pending orders that could not fill because a candle was absent."""
        kept: list[PendingOrder] = []
        cur_ord = UNIVERSE_ORDER.get(current_asset, 999) if current_asset is not None else -1
        for p in self.pending:
            expected_t = p.t_decided + STEP_MS
            if t_new > expected_t:
                continue
            if t_new == expected_t and current_asset is not None:
                p_ord = UNIVERSE_ORDER.get(p.asset, -1)
                if cur_ord > p_ord:
                    continue
            kept.append(p)
        self.pending = kept

    def _fill_pending_for(self, asset: str, t_now: int, open_price: int, close_price: int) -> None:
        """Execute pending orders for this asset at open_price if t_now == t_decided + STEP_MS."""
        self._expire_missed_pending(t_now, asset)
        remaining: list[PendingOrder] = []
        for p in self.pending:
            if p.asset == asset and p.t_decided + STEP_MS == t_now:
                if p.side == "buy":
                    qty_bought = (after_fee(p.amount) * QTY_PER_UNIT) // open_price
                    if qty_bought > 0:
                        self.btc -= p.amount
                        self.qty[asset] = self.qty.get(asset, 0) + qty_bought
                        self.trades += 1
                        self.active_pos = PositionMeta(
                            asset=asset,
                            entry_price=open_price,
                            entry_step=self.current_step,
                            peak_price=max(open_price, close_price),
                            is_probe=p.is_probe,
                        )
                else:
                    sell_qty = min(p.amount, self.qty.get(asset, 0))
                    if sell_qty > 0:
                        gross = value_pbtc(sell_qty, open_price)
                        proceeds = after_fee(gross)
                        self.btc += proceeds
                        self.qty[asset] = self.qty.get(asset, 0) - sell_qty
                        self.trades += 1
                    if self.qty.get(asset, 0) == 0 and self.active_pos and self.active_pos.asset == asset:
                        if not self.active_pos.is_probe:
                            self._get_asset(asset).cooldown_until_step = self.current_step + COOLDOWN_BARS
                        self.active_pos = None
            else:
                remaining.append(p)
        self.pending = remaining

    def _update_indicators(self, st: AssetState, t: int, o: int, h: int, l: int, c: int) -> None:
        st.candles.append((t, o, h, l, c))
        c_scaled = c * EMA_SCALE
        if len(st.candles) == 1:
            st.ema_fast = c_scaled
            st.ema_slow = c_scaled
            st.ema_slow_prev = c_scaled
        else:
            st.ema_slow_prev = st.ema_slow
            st.ema_fast = (c_scaled * 2 + st.ema_fast * (FAST_EMA_SPAN - 1)) // (FAST_EMA_SPAN + 1)
            st.ema_slow = (c_scaled * 2 + st.ema_slow * (SLOW_EMA_SPAN - 1)) // (SLOW_EMA_SPAN + 1)
        if len(st.candles) >= 9:
            st.last_ret8_ppm = ret_ppm(c, st.candles[-9][4])
        st.last_step_seen = self.current_step

    def _vol_12_ppm(self, st: AssetState) -> int:
        """12-bar return standard deviation in ppm using integer sqrt."""
        candles = st.candles
        if len(candles) < 13:
            return 0
        rets = [ret_ppm(candles[-12 + i][4], candles[-13 + i][4]) for i in range(12)]
        mean = sum(rets) // 12
        var = sum((r - mean) * (r - mean) for r in rets) // 12
        return math.isqrt(var)

    def _ker_passes(self, st: AssetState) -> bool:
        """8-bar Kaufman Efficiency Ratio >= 0.52 using exact cross-multiplication."""
        candles = st.candles
        if len(candles) < KER_WINDOW + 1:
            return False
        direction = abs(candles[-1][4] - candles[-1 - KER_WINDOW][4])
        path = 0
        for i in range(KER_WINDOW):
            path += abs(candles[-1 - i][4] - candles[-2 - i][4])
        if path == 0:
            return False
        return direction * 100 >= MIN_KER_PCT * path

    def _is_strongest_relative(self, asset: str, ret8_now: int) -> bool:
        """Check whether asset has the highest 8-bar return among active universe peers."""
        for peer_name in UNIVERSE:
            if peer_name == asset:
                continue
            peer = self.assets.get(peer_name)
            if peer is None or len(peer.candles) < 9:
                continue
            # Prefer peer's ret8 if recently seen (current or previous step).
            if self.current_step - peer.last_step_seen <= 1:
                if peer.last_ret8_ppm > ret8_now:
                    return False
        return True

    def _dynamic_buy_pct(self, vol_ppm: int, dd_ppm: int) -> int:
        """Compute dynamic position size in [25, 55] shrinking with volatility and drawdown."""
        # Volatility penalty: 0 when vol <= 30 bps, up to 18% as vol reaches 150 bps.
        vol_excess = max(0, vol_ppm - 30 * 100)
        vol_pen = min(18, (vol_excess * 18) // (120 * 100))
        # Drawdown penalty: 0 at 0% DD, up to 14% as DD approaches 4.5% gate.
        dd_pen = min(14, (dd_ppm * 14) // PAUSE_DD_PPM) if dd_ppm > 0 else 0
        return clamp(MAX_POS_PCT - vol_pen - dd_pen, MIN_POS_PCT, MAX_POS_PCT)

    def _place_buy(self, asset: str, t: int, pct: int, is_probe: bool = False) -> dict:
        eq = self.equity()
        avail = self.btc - self.reserved_btc()
        if eq <= 0 or avail <= 0:
            return HOLD
        # Adjust pct downward if needed to fit available BTC, respecting min 20%.
        chosen_pct = pct
        while chosen_pct >= 20:
            want = (eq * chosen_pct) // 100
            if want > 0 and want <= avail:
                self.pending.append(
                    PendingOrder(
                        asset=asset,
                        side="buy",
                        amount=want,
                        t_decided=t,
                        step_decided=self.current_step,
                        is_probe=is_probe,
                    )
                )
                return {"action": "buy", "pct": chosen_pct}
            chosen_pct -= 1
        return HOLD

    def _place_sell_all(self, asset: str, t: int, close_price: int) -> dict:
        left_qty = self.qty.get(asset, 0) - self.reserved_qty(asset)
        if left_qty <= 0:
            return HOLD
        eq = self.equity()
        want = (eq * 100) // 100
        q = (want * QTY_PER_UNIT) // close_price
        if q <= 0:
            return HOLD
        sell_qty = left_qty if q >= left_qty else q
        self.pending.append(
            PendingOrder(
                asset=asset,
                side="sell",
                amount=sell_qty,
                t_decided=t,
                step_decided=self.current_step,
            )
        )
        return {"action": "sell", "pct": 100}

    def decide(self, raw_line: str) -> dict:
        """Process one candle line and return a valid decision dict."""
        try:
            c = json.loads(raw_line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD

        asset = c.get("asset")
        t = c.get("t")
        open_s = c.get("open")
        high_s = c.get("high")
        low_s = c.get("low")
        close_s = c.get("close")

        if not isinstance(asset, str) or type(t) is not int:
            return HOLD
        for s in (open_s, high_s, low_s, close_s):
            if not (isinstance(s, str) and s.isascii() and s.isdigit() and 1 <= len(s) <= 20):
                return HOLD

        o = int(open_s)
        h = int(high_s)
        l = int(low_s)
        cl = int(close_s)
        if o <= 0 or cl <= 0:
            return HOLD

        self._update_peak_if_new_step(t)
        self._fill_pending_for(asset, t, o, cl)
        self.latest_close[asset] = cl

        st = self._get_asset(asset)
        self._update_indicators(st, t, o, h, l, cl)

        # Avoid placing orders on the final known step (after_end rejection) or while orders wait.
        if self.current_step == SAFE_LAST_STEP or self.pending:
            return HOLD

        # --- Active Position Exit Management ---
        if self.active_pos is not None:
            if self.active_pos.asset != asset or self.qty.get(asset, 0) <= 0:
                return HOLD
            pos = self.active_pos
            if cl > pos.peak_price:
                pos.peak_price = cl

            gain_ppm = ret_ppm(cl, pos.entry_price)
            peak_gain_ppm = ret_ppm(pos.peak_price, pos.entry_price)
            pullback_ppm = ret_ppm(pos.peak_price, cl)  # positive when cl < peak_price
            bars_held = self.current_step - pos.entry_step

            if pos.is_probe:
                if bars_held >= PROBE_MAX_BARS or gain_ppm >= PROBE_TP_PPM or gain_ppm <= -PROBE_SL_PPM:
                    return self._place_sell_all(asset, t, cl)
                return HOLD

            vol_ppm = self._vol_12_ppm(st)
            # Layer 1: Adaptive hard stop-loss (90-150 bps, 3.0 * vol_12bar clamped)
            hard_stop_ppm = clamp(3 * vol_ppm, HARD_STOP_MIN_PPM, HARD_STOP_MAX_PPM)
            if gain_ppm <= -hard_stop_ppm:
                return self._place_sell_all(asset, t, cl)

            # Layer 2: Profit-locking trailing stop
            if peak_gain_ppm >= TRAIL_ARM_PPM:
                trail_dist_ppm = TRAIL_TIGHT_PPM if peak_gain_ppm >= TRAIL_TIGHT_ARM_PPM else TRAIL_BASE_PPM
                if pullback_ppm >= trail_dist_ppm:
                    return self._place_sell_all(asset, t, cl)

            # Layer 3: Trend break exit (Fast EMA < Slow EMA on red candle)
            if st.ema_fast < st.ema_slow and cl < o:
                return self._place_sell_all(asset, t, cl)

            # Layer 4: Time-stop after 16 bars if gain < +40 bps
            if bars_held >= TIME_STOP_BARS and gain_ppm < TIME_STOP_MIN_GAIN_PPM:
                return self._place_sell_all(asset, t, cl)

            return HOLD

        # --- Minimum 1 Filled Trade Safeguard (Step >= 268) ---
        if self.current_step >= PROBE_STEP and self.trades == 0:
            # Pick strongest asset once >= 9 candles exist (or unconditionally by step 272)
            if len(st.candles) >= 9 and self._is_strongest_relative(asset, st.last_ret8_ppm):
                return self._place_buy(asset, t, PROBE_PCT, is_probe=True)
            if self.current_step >= PROBE_STEP + 4:
                return self._place_buy(asset, t, PROBE_PCT, is_probe=True)
            return HOLD

        # --- Entry Filter Checklist ---
        if len(st.candles) < WARMUP_CANDLES:
            return HOLD
        if self.current_step < st.cooldown_until_step:
            return HOLD
        # Stop normal entries late in the window when probe window has started with >=1 trade.
        if self.current_step >= SAFE_LAST_STEP - 1:
            return HOLD

        eq = self.equity()
        dd_ppm = self.current_drawdown_ppm(eq)
        if dd_ppm >= PAUSE_DD_PPM:
            return HOLD

        # Green or flat candle, and do not chase extreme 1-bar spikes (> +240 bps)
        if cl < o:
            return HOLD
        ret1_ppm = ret_ppm(cl, st.candles[-2][4])
        if ret1_ppm > MAX_SPIKE_1BAR_PPM:
            return HOLD

        vol_ppm = self._vol_12_ppm(st)
        # Fast EMA > Slow EMA with minimum spread max(25 bps, 0.7 * vol_12bar), rising Slow EMA, and close > Fast EMA
        if st.ema_fast <= st.ema_slow or st.ema_slow <= st.ema_slow_prev:
            return HOLD
        if cl * EMA_SCALE <= st.ema_fast:
            return HOLD
        spread_ppm = ret_ppm(st.ema_fast, st.ema_slow)
        min_spread_ppm = max(MIN_EMA_SPREAD_PPM, (VOL_SPREAD_NUM * vol_ppm) // VOL_SPREAD_DEN)
        if spread_ppm < min_spread_ppm:
            return HOLD

        # 4-bar, 8-bar, and 12-bar momentum filters
        ret4_ppm = ret_ppm(cl, st.candles[-5][4])
        if ret4_ppm < MIN_RET4_PPM:
            return HOLD
        if st.last_ret8_ppm < MIN_RET8_PPM:
            return HOLD
        ret12_ppm = ret_ppm(cl, st.candles[-13][4])
        min_ret12_ppm = max(MIN_RET12_PPM, VOL_RET12_MULT * vol_ppm)
        if ret12_ppm < min_ret12_ppm:
            return HOLD

        # Kaufman Efficiency Ratio 8-bar >= 0.52
        if not self._ker_passes(st):
            return HOLD

        # Strongest relative asset (8-bar return)
        if not self._is_strongest_relative(asset, st.last_ret8_ppm):
            return HOLD

        pct = self._dynamic_buy_pct(vol_ppm, dd_ppm)
        return self._place_buy(asset, t, pct, is_probe=False)


def main() -> None:
    """Read candle lines from stdin in lockstep and flush one JSON decision per line."""
    bot = ShadowLedgerBot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        decision = bot.decide(line)
        out.write(json.dumps(decision, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
