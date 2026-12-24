"""Framework-agnostic strategy core: orchestrates indicators, regime, grid, ledger, risk."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from apg.core.config import APGConfig
from apg.core.fill_rate import FillRateController
from apg.core.grid import calculate_grid, compute_delta
from apg.core.indicators import ADX, ATR, EMA, EWMAVolatility, VolPercentile
from apg.core.lots import Lot, LotLedger
from apg.core.profit import (
    apply_spacing_coupling,
    compute_target_rate,
    profit_rate_for_spacing,
)
from apg.core.regime import Regime, RegimeEngine
from apg.core.risk import AccountState, RiskEngine, RiskEvaluation, RiskInputs
from apg.core.types import (
    Bar,
    Fill,
    OrderKind,
    RiskState,
    Side,
    TPState,
    quantize_up,
    to_decimal,
)
from apg.core.vip import VipModel


@dataclass(frozen=True)
class OrderIntent:
    kind: OrderKind
    side: Side
    price: Decimal
    qty: Decimal
    level: int | None = None
    lot_id: str | None = None
    entry_spacing: Decimal | None = None
    lot_ids: tuple[str, ...] | None = None


class StrategyCore:
    def __init__(self, config: APGConfig | None = None) -> None:
        self.config = config or APGConfig()
        ic = self.config.indicators
        self.atr = ATR(ic.atr_period)
        self.ewma = EWMAVolatility(ic.ewma_lambda)
        self.vol_pct = VolPercentile(ic.vol_percentile_window)
        self.ema_fast = EMA(ic.ema_fast)
        self.ema_slow = EMA(ic.ema_slow)
        self.adx = ADX(ic.adx_period)
        self.ref_ema = EMA(ic.reference_ema_period)
        self.anchor_ema = EMA(max(1, self.config.grid.anchor_ema_bars))
        self.anchor_macro_ema = (
            EMA(self.config.grid.anchor_macro_ema_bars)
            if self.config.grid.anchor_macro_ema_bars > 0
            else None
        )
        self.regime_engine = RegimeEngine(self.config.regime)
        self.fill_rate = FillRateController(self.config.fill_rate)
        self.ledger = LotLedger(self.config.instrument.tick_size)
        self.risk_engine = RiskEngine(self.config.risk, self.config.grid, self.config.instrument)
        self.vip = VipModel(self.config.vip)

        self._ema_fast_hist: deque[float] = deque(maxlen=ic.slope_lookback + 1)
        self._ind_closes: deque[float] = deque(maxlen=self.config.sell_delay.fast_rise_bars + 1)
        self._spread_obs: deque[tuple[datetime, float]] = deque()
        self._spread_sum: float = 0.0
        self._recent_fill_ts: deque[datetime] = deque()
        self._recent_entry_ts: deque[datetime] = deque()
        # 快速行情重挂保护状态（用单调队列 O(1) 维护滑动窗口最高/最低价，避免高频 tick 下 O(N) 扫描打满 CPU）
        self._price_window: deque[tuple[datetime, float]] = deque()
        self._price_max_dq: deque[tuple[int, float]] = deque()
        self._price_min_dq: deque[tuple[int, float]] = deque()
        self._price_seq: int = 0
        self._price_head_seq: int = 0
        self._guard_active: bool = False
        self._guard_dir: int = 0
        self._guard_extreme: float | None = None
        self._guard_started: datetime | None = None
        self._guard_last_extreme_ts: datetime | None = None
        self._rearm_allowance: int | None = None
        # 分层挂单的粘性槽位：避免每根 bar 重算导致撤改单
        self._entry_slots: set[int] = set()
        self._tp_slots: dict[str, None] = {}
        self._last_delta_update_ts: datetime | None = None

        self.current_regime: Regime = Regime.RANGE
        self.anchor_price: Decimal | None = None
        self.delta: Decimal | None = None
        self.delta_base: Decimal = Decimal("0")
        self.delta_min: Decimal = Decimal("0")
        self.delta_max: Decimal = Decimal("0")

        self.last_atr: float | None = None
        self.last_atr_ratio: float | None = None
        self.last_sigma: float | None = None
        self.last_vol_pct: float | None = None
        self.last_adx: float | None = None
        self.last_slope: float | None = None
        self.last_ref_price: Decimal | None = None
        self.last_close: Decimal | None = None
        self.indicator_bars: int = 0

        self.risk_state: RiskState = RiskState.NORMAL
        self.last_risk_eval: RiskEvaluation | None = None
        self.profit_below_floor: bool = False
        self._open_buy_qty: Decimal = Decimal("0")
        self._open_buy_notional: Decimal = Decimal("0")
        self._equity: Decimal = self.config.initial_equity
        self._position_qty: Decimal = Decimal("0")
        self._avg_entry_price: Decimal = Decimal("0")
        self._events: list[tuple[datetime, str, dict]] = []
        self._last_fill_rate_records: int = 0
        self._closed_lot_history: list[tuple[Decimal, Decimal]] = []
        self._flat_bars_streak: int = 0
        self._shave_pool: Decimal = Decimal("0")
        self._lot_funding: dict[str, Decimal] = {}
        self._last_eval_ts: datetime | None = None
        self._last_reconcile_mismatch_key: tuple[Decimal, Decimal] | None = None
        self._last_reconcile_mismatch_ts: datetime | None = None
        self.effective_stress_drawdown: float = self.config.grid.stress_drawdown
        self.warmup_ready: bool = False

    # ------------------------------------------------------------------ helpers
    @property
    def _tf_minutes(self) -> int:
        return self.config.indicators.timeframe_minutes

    @property
    def bars_per_day(self) -> float:
        return 1440.0 / self._tf_minutes

    def _event(self, ts: datetime, event_type: str, payload: dict | None = None) -> None:
        self._events.append((ts, event_type, payload or {}))

    def drain_events(self) -> list[tuple[datetime, str, dict]]:
        events = self._events
        self._events = []
        return events

    def _prune_spread_obs(self, now: datetime) -> None:
        window_start = now - timedelta(minutes=self.config.grid.avg_spread_window_minutes)
        while self._spread_obs and self._spread_obs[0][0] <= window_start:
            _, old_s = self._spread_obs.popleft()
            self._spread_sum -= old_s
        if not self._spread_obs:
            self._spread_sum = 0.0

    def observe_spread(self, ts: datetime, spread: float) -> None:
        if spread > 0:
            self._spread_obs.append((ts, spread))
            self._spread_sum += spread
            self._prune_spread_obs(ts)

    def avg_spread(self, now: datetime) -> float:
        self._prune_spread_obs(now)
        if self._spread_obs:
            return max(0.0, self._spread_sum) / len(self._spread_obs)
        price = float(self.last_ref_price or 0)
        return self.config.grid.backtest_spread_bps / 10000.0 * price

    def reset_price_window(self) -> None:
        """Clear fast-move sliding window and its O(1) monotonic extremum deques."""
        self._price_window.clear()
        self._price_max_dq.clear()
        self._price_min_dq.clear()
        self._price_head_seq = self._price_seq

    def _fill_timestamps(self, now: datetime) -> list[datetime]:
        cfg = self.config.fill_rate
        source = self._recent_entry_ts if cfg.count_fills == "entries" else self._recent_fill_ts
        cutoff = now - timedelta(minutes=cfg.window_minutes)
        while source and source[0] <= cutoff:
            source.popleft()
        return list(source)

    # ------------------------------------------------------------------ bar update
    def on_indicator_bar(self, bar: Bar, ts_close: datetime | None = None) -> None:
        ic = self.config.indicators
        close = float(bar.close)
        ts_close = ts_close or (bar.ts + timedelta(minutes=self._tf_minutes))

        atr_val = self.atr.update(bar.high, bar.low, close)
        sigma = self.ewma.update(close)
        self.ema_fast.update(close)
        self.ema_slow.update(close)
        adx_val = self.adx.update(bar.high, bar.low, close)
        ref_ema_val = self.ref_ema.update(close)
        self.anchor_ema.update(close)
        if self.anchor_macro_ema is not None:
            self.anchor_macro_ema.update(close)

        if atr_val is not None and close > 0:
            atr_ratio = atr_val / close
            vol_pct_val = self.vol_pct.update(atr_ratio)
        else:
            atr_ratio = None
            vol_pct_val = None

        slope: float | None = None
        if self.ema_fast.value is not None:
            self._ema_fast_hist.append(self.ema_fast.value)
        if len(self._ema_fast_hist) == ic.slope_lookback + 1 and atr_val and atr_val > 0:
            slope = (self._ema_fast_hist[-1] - self._ema_fast_hist[0]) / (ic.slope_lookback * atr_val)

        regime = self.regime_engine.update(adx_val, slope, vol_pct_val)

        self.last_atr = atr_val
        self.last_atr_ratio = atr_ratio
        self.last_sigma = sigma
        self.last_vol_pct = vol_pct_val
        self.last_adx = adx_val
        self.last_slope = slope
        self.current_regime = regime
        self._ind_closes.append(close)
        self.indicator_bars += 1

        if ic.reference_price_mode == "ema" and ref_ema_val is not None:
            ref_float = ref_ema_val
        else:
            ref_float = close
        ref_price = to_decimal(ref_float)
        self.last_ref_price = ref_price
        self.last_close = to_decimal(close)

        self.warmup_ready = bool(
            self.atr.initialized
            and self.adx.initialized
            and self.ema_fast.initialized
            and self.vol_pct.initialized
            and slope is not None
            and atr_val is not None
            and atr_val > 0
            and sigma is not None
        )

        if self.ledger.open_lots():
            self._flat_bars_streak = 0
        else:
            self._flat_bars_streak += 1
        self._last_eval_ts = ts_close

        if self.config.grid.dynamic_stress_drawdown_enabled and sigma is not None:
            gcfg = self.config.grid
            sigma_daily = sigma * math.sqrt(self.bars_per_day)
            bear = (
                self.anchor_ema.value is not None
                and float(ref_price) < float(self.anchor_ema.value)
            )
            raw_d = gcfg.dynamic_d_vol_mult * sigma_daily + (gcfg.dynamic_d_bear_Bonus if bear else 0.0)
            clamped_d = max(gcfg.dynamic_d_min, min(gcfg.dynamic_d_max, raw_d))
            # 按 0.5% 台阶量化，防止每根 5m K 线微抖动触发改单
            self.effective_stress_drawdown = round(clamped_d * 200.0) / 200.0
        else:
            self.effective_stress_drawdown = self.config.grid.stress_drawdown

        # grid spacing (before fill-rate update)
        if atr_val is not None and atr_val > 0 and ref_float > 0:
            sigma_long = (sigma or 0.0) * math.sqrt(self.bars_per_day)
            avg_spread = self.avg_spread(ts_close)
            delta, delta_base, delta_min, delta_max = compute_delta(
                atr=atr_val,
                price=ref_float,
                fill_factor=self.fill_rate.factor,
                regime_factor=self.regime_engine.spacing_factor(regime),
                avg_spread=avg_spread,
                sigma_long=sigma_long,
                config=self.config.grid,
                instrument=self.config.instrument,
            )
            self.delta_base, self.delta_min, self.delta_max = delta_base, delta_min, delta_max

            grid_cfg = self.config.grid
            if grid_cfg.dynamic_spacing_enabled:
                atr_frac = atr_val / ref_float
                target_pct = grid_cfg.spacing_vol_mult * atr_frac
                target_pct = max(grid_cfg.dynamic_delta_min_pct, min(grid_cfg.dynamic_delta_max_pct, target_pct))
                is_weekend = ts_close.weekday() >= 5
                if is_weekend:
                    target_pct *= grid_cfg.weekend_spacing_mult
                target_delta = to_decimal(ref_float * target_pct).quantize(Decimal("0.000001"))
                new_delta = self.delta if self.delta is not None else target_delta
                if self.delta is None:
                    new_delta = target_delta
                    self._last_delta_update_ts = ts_close
                else:
                    change = abs(float(target_delta / self.delta) - 1.0) if self.delta > 0 else 1.0
                    elapsed_ok = self._last_delta_update_ts is None or (
                        ts_close - self._last_delta_update_ts
                    ) >= timedelta(minutes=grid_cfg.delta_update_min_interval_min)
                    if change >= grid_cfg.delta_update_threshold and elapsed_ok:
                        new_delta = target_delta
                        self._last_delta_update_ts = ts_close
                        self._event(
                            ts_close,
                            "delta_update",
                            {"delta": str(new_delta), "delta_pct": round(float(new_delta / ref_price), 6), "weekend": is_weekend},
                        )
                delta = delta_base = delta_min = delta_max = new_delta
                self.delta_base, self.delta_min, self.delta_max = new_delta, new_delta, new_delta
                self.delta = new_delta
                self._update_anchor(ref_price, new_delta, ts_close)
                if self.current_regime is not Regime.UP_TREND:
                    for lot in self.ledger.open_lots():
                        if lot.tp_state is TPState.WAIT_PULLBACK:
                            self._activate_lot(lot, ts_close, reason="regime_exit")
                return

            if grid_cfg.fixed_delta_pct is not None:
                fixed = to_decimal(ref_float * grid_cfg.fixed_delta_pct).quantize(
                    Decimal("0.000001")
                )
                delta = delta_base = delta_min = delta_max = fixed
                self.delta_base, self.delta_min, self.delta_max = fixed, fixed, fixed
                self.delta = fixed
                self._update_anchor(ref_price, fixed, ts_close)
                if self.current_regime is not Regime.UP_TREND:
                    for lot in self.ledger.open_lots():
                        if lot.tp_state is TPState.WAIT_PULLBACK:
                            self._activate_lot(lot, ts_close, reason="regime_exit")
                return

            # fill-rate controller
            inv_util = self._inventory_utilization(ref_price)
            profit_cfg = self.config.profit
            floor_rate = self.config.fill_rate.min_profit_floor_rate
            if floor_rate is None:
                floor_rate = profit_cfg.g_min
            prev_records = len(self.fill_rate.history)
            factor = self.fill_rate.update(
                now=ts_close,
                fill_timestamps=self._fill_timestamps(ts_close),
                delta_base=float(delta_base),
                regime_factor=self.regime_engine.spacing_factor(regime),
                delta_min=float(delta_min),
                delta_max=float(delta_max),
                profit_at_spacing=lambda s: profit_rate_for_spacing(
                    s, ref_float, self.config.grid.k_atr, profit_cfg
                ),
                min_profit_floor_rate=floor_rate,
                inventory_utilization=inv_util,
            )
            if len(self.fill_rate.history) > prev_records:
                rec = self.fill_rate.history[-1]
                self._event(
                    ts_close,
                    "fill_rate_adjust",
                    {
                        "factor_before": rec.factor_before,
                        "factor_after": rec.factor_after,
                        "spacing_before": rec.spacing_before,
                        "spacing_after": rec.spacing_after,
                        "f_actual": rec.f_actual,
                        "f_target": rec.f_target,
                        "window_fills": rec.window_fills,
                        "reason": rec.reason,
                    },
                )
                self.profit_below_floor = rec.reason == "blocked_profit_floor"

            inv_clamped = max(0.0, min(1.0, inv_util))
            inv_spacing_factor = (
                1.0 + grid_cfg.inv_spacing_mult * (inv_clamped ** grid_cfg.inv_spacing_power)
                if grid_cfg.inv_spacing_mult > 0
                else 1.0
            )
            is_weekend = ts_close.weekday() >= 5
            wk_factor = (
                grid_cfg.weekend_spacing_mult
                if (grid_cfg.adaptive_unified_enabled and is_weekend)
                else 1.0
            )

            target_delta, delta_base, delta_min, delta_max = compute_delta(
                atr=atr_val,
                price=ref_float,
                fill_factor=factor,
                regime_factor=self.regime_engine.spacing_factor(regime),
                avg_spread=avg_spread,
                sigma_long=sigma_long,
                config=self.config.grid,
                instrument=self.config.instrument,
                inv_factor=inv_spacing_factor,
                weekend_factor=wk_factor,
            )
            self.delta_base, self.delta_min, self.delta_max = delta_base, delta_min, delta_max
            if grid_cfg.adaptive_unified_enabled:
                if self.delta is None:
                    self.delta = target_delta
                    self._last_delta_update_ts = ts_close
                else:
                    change = abs(float(target_delta / self.delta) - 1.0) if self.delta > 0 else 1.0
                    elapsed_ok = self._last_delta_update_ts is None or (
                        ts_close - self._last_delta_update_ts
                    ) >= timedelta(minutes=grid_cfg.delta_update_min_interval_min)
                    if change >= grid_cfg.delta_update_threshold and elapsed_ok:
                        self.delta = target_delta
                        self._last_delta_update_ts = ts_close
                        self._event(
                            ts_close,
                            "delta_update",
                            {
                                "delta": str(target_delta),
                                "delta_pct": round(float(target_delta / ref_price), 6),
                                "inv_factor": round(inv_spacing_factor, 3),
                                "fill_factor": round(factor, 3),
                                "weekend": is_weekend,
                            },
                        )
            else:
                self.delta = target_delta

            # anchor policy
            self._update_anchor(ref_price, self.delta, ts_close)
        else:
            if self.anchor_price is None:
                self.anchor_price = ref_price

        # regime exit -> activate delayed lots
        if self.current_regime is not Regime.UP_TREND:
            for lot in self.ledger.open_lots():
                if lot.tp_state is TPState.WAIT_PULLBACK:
                    self._activate_lot(lot, ts_close, reason="regime_exit")

    def _update_anchor(self, ref_price: Decimal, delta: Decimal, ts_close: datetime) -> None:
        if self.config.grid.anchor_policy == "fixed" and self.config.grid.fixed_anchor_price is not None:
            fixed = to_decimal(self.config.grid.fixed_anchor_price).quantize(Decimal("0.1"))
            if self.anchor_price != fixed:
                old = self.anchor_price
                self.anchor_price = fixed
                payload = {"anchor": str(fixed)}
                if old is not None:
                    payload["from"] = str(old)
                self._event(ts_close, "anchor_init", payload)
            return
        if self.anchor_price is None:
            base_px = ref_price
            if self.config.grid.anchor_init_use_min_ema and self.anchor_ema.value is not None:
                base_px = min(ref_price, to_decimal(self.anchor_ema.value))
            offset = to_decimal(self.config.grid.anchor_offset_pct)
            k = self.config.grid.anchor_offset_atr_daily
            if k > 0 and self.last_atr and base_px > 0:
                daily_atr_frac = (float(self.last_atr) / float(base_px)) * math.sqrt(self.bars_per_day)
                offset = to_decimal(k * daily_atr_frac)
            self.anchor_price = (base_px * (Decimal("1") - offset)).quantize(Decimal("0.1"))
            self._event(ts_close, "anchor_init", {"anchor": str(self.anchor_price)})
            return
        policy = self.config.grid.anchor_policy
        if policy == "rolling":
            self.anchor_price = ref_price
        elif policy == "down_only":
            threshold = to_decimal(self.config.grid.reanchor_down_threshold_delta) * delta
            if ref_price < self.anchor_price - threshold:
                old = self.anchor_price
                self.anchor_price = ref_price
                self._event(ts_close, "anchor_down", {"from": str(old), "to": str(ref_price)})
        elif policy == "cycle":
            # 空仓时锚点跟随参考价（每轮重新定锚）；持仓期间锚点固定，槽位复用
            if not self.ledger.open_lots() and ref_price != self.anchor_price:
                old = self.anchor_price
                self.anchor_price = ref_price
                self._event(ts_close, "anchor_cycle", {"from": str(old), "to": str(ref_price)})
        elif policy == "fixed":
            # 部署时定锚后固定不动，槽位复用
            return
        elif policy == "ema_elastic":
            # 慢均线弹性锚点：有普通网格持仓锁锚不追高；空仓（或仅剩留底仓 Runner 时）用慢均线温和跟涨/跟跌
            allow_runner_reanchor = self.config.profit.runner_allow_reanchor_when_only_runners
            blocking_lots = [
                lot for lot in self.ledger.open_lots()
                if not (allow_runner_reanchor and lot.is_runner)
            ]
            if not blocking_lots and self.anchor_ema.value is not None:
                slow = to_decimal(self.anchor_ema.value)
                up_thresh = to_decimal(self.config.grid.reanchor_up_threshold_delta) * delta
                down_thresh = to_decimal(self.config.grid.reanchor_down_threshold_delta) * delta
                up_off = to_decimal(self.config.grid.reanchor_up_offset_pct)
                dn_off = to_decimal(self.config.grid.anchor_offset_pct)
                if self.config.grid.reanchor_up_use_min_ref:
                    eff_slow = slow
                    fast_n = self.config.grid.flat_fast_reanchor_bars
                    if (
                        fast_n > 0
                        and self._flat_bars_streak >= fast_n
                        and self.ema_slow.value is not None
                    ):
                        eff_slow = max(slow, to_decimal(self.ema_slow.value))
                    up_ref = min(ref_price, eff_slow)
                    if self.anchor_macro_ema is not None and self.anchor_macro_ema.value is not None:
                        macro_cap = to_decimal(self.anchor_macro_ema.value) * (
                            Decimal("1") + to_decimal(self.config.grid.anchor_macro_band_pct)
                        )
                        up_ref = min(up_ref, macro_cap)
                    cand_up = (up_ref * (Decimal("1") - up_off)).quantize(Decimal("0.1"))
                    dn_ref = min(ref_price, slow)
                    cand_dn = (dn_ref * (Decimal("1") - dn_off)).quantize(Decimal("0.1"))
                    if self.config.grid.reanchor_up_when_flat and cand_up > self.anchor_price + up_thresh:
                        old = self.anchor_price
                        self.anchor_price = cand_up
                        self._event(ts_close, "anchor_ema_up", {"from": str(old), "to": str(self.anchor_price)})
                    elif self.config.grid.reanchor_down_when_flat and cand_dn < self.anchor_price - down_thresh:
                        old = self.anchor_price
                        self.anchor_price = cand_dn
                        self._event(ts_close, "anchor_ema_down", {"from": str(old), "to": str(self.anchor_price)})
                else:
                    if self.config.grid.reanchor_up_when_flat and slow > self.anchor_price + up_thresh:
                        old = self.anchor_price
                        self.anchor_price = (slow * (Decimal("1") - up_off)).quantize(Decimal("0.1"))
                        self._event(ts_close, "anchor_ema_up", {"from": str(old), "to": str(self.anchor_price)})
                    elif self.config.grid.reanchor_down_when_flat and slow < self.anchor_price - down_thresh:
                        old = self.anchor_price
                        self.anchor_price = (slow * (Decimal("1") - dn_off)).quantize(Decimal("0.1"))
                        self._event(ts_close, "anchor_ema_down", {"from": str(old), "to": str(self.anchor_price)})
        elif policy == "elastic":
            # 弹性有界锚点：有持仓时锚点锁定（槽位复用、不追高）；空仓且偏离超阈值时温和跟随
            allow_runner_reanchor = self.config.profit.runner_allow_reanchor_when_only_runners
            blocking_lots = [
                lot for lot in self.ledger.open_lots()
                if not (allow_runner_reanchor and lot.is_runner)
            ]
            if not blocking_lots:
                up_thresh = to_decimal(self.config.grid.reanchor_up_threshold_delta) * delta
                down_thresh = to_decimal(self.config.grid.reanchor_down_threshold_delta) * delta
                if self.config.grid.reanchor_up_when_flat and ref_price > self.anchor_price + up_thresh:
                    old = self.anchor_price
                    up_off = to_decimal(self.config.grid.reanchor_up_offset_pct)
                    self.anchor_price = (ref_price * (Decimal("1") - up_off)).quantize(Decimal("0.1"))
                    self._event(ts_close, "anchor_elastic_up", {"from": str(old), "to": str(self.anchor_price)})
                elif self.config.grid.reanchor_down_when_flat and ref_price < self.anchor_price - down_thresh:
                    old = self.anchor_price
                    dn_off = to_decimal(self.config.grid.anchor_offset_pct)
                    self.anchor_price = (ref_price * (Decimal("1") - dn_off)).quantize(Decimal("0.1"))
                    self._event(ts_close, "anchor_elastic_down", {"from": str(old), "to": str(self.anchor_price)})
        else:  # fill_anchor
            if (
                self.config.grid.reanchor_up_when_flat
                and not self.ledger.open_lots()
                and ref_price
                > self.anchor_price
                + to_decimal(self.config.grid.reanchor_up_threshold_delta) * delta
            ):
                old = self.anchor_price
                self.anchor_price = ref_price
                self._event(ts_close, "anchor_up_flat", {"from": str(old), "to": str(ref_price)})

    def _inventory_utilization(self, price: Decimal) -> float:
        if price <= 0:
            return 0.0
        q_max = self._equity * to_decimal(self.config.grid.w_grid_max) / price
        if q_max <= 0:
            return 0.0
        return float(self.ledger.open_lots_qty / q_max)

    # ------------------------------------------------------------------ price / sell delay
    def _fast_rise(self) -> bool:
        cfg = self.config.sell_delay
        n = cfg.fast_rise_bars
        if len(self._ind_closes) < n + 1 or self.last_atr is None or self.last_atr <= 0:
            return False
        rise = self._ind_closes[-1] - self._ind_closes[-(n + 1)]
        adx_ok = self.last_adx is None or float(self.last_adx) >= cfg.adx_min
        return rise >= cfg.fast_rise_atr_mult * float(self.last_atr) and adx_ok

    def _activate_lot(self, lot: Lot, ts: datetime, reason: str, price: Decimal | None = None) -> None:
        tick = self.config.instrument.tick_size
        ref = price if price is not None else (self.last_close or lot.target_price)
        lot.tp_state = TPState.ACTIVE
        lot.sell_price = max(lot.target_price, quantize_up(ref, tick))
        lot.high_water = None
        lot.wait_started_ts = None
        self._event(
            ts,
            "tp_active",
            {"lot_id": lot.lot_id, "sell_price": str(lot.sell_price), "reason": reason},
        )

    def _update_fast_move_guard(
        self, ts: datetime, price: float, high: float | None, low: float | None
    ) -> None:
        cfg = self.config.execution
        window = self._price_window
        max_dq = self._price_max_dq
        min_dq = self._price_min_dq
        if not window:
            max_dq.clear()
            min_dq.clear()
            self._price_head_seq = self._price_seq

        seq = self._price_seq
        self._price_seq += 1
        window.append((ts, price))
        while max_dq and max_dq[-1][1] <= price:
            max_dq.pop()
        max_dq.append((seq, price))
        while min_dq and min_dq[-1][1] >= price:
            min_dq.pop()
        min_dq.append((seq, price))

        if cfg.fast_move_lookback_sec > 0:
            cutoff = ts - timedelta(seconds=cfg.fast_move_lookback_sec)
            while len(window) > 1 and window[0][0] < cutoff:
                window.popleft()
                self._price_head_seq += 1
            head_seq = self._price_head_seq
            while max_dq and max_dq[0][0] < head_seq:
                max_dq.popleft()
            while min_dq and min_dq[0][0] < head_seq:
                min_dq.popleft()
        if not cfg.fast_move_guard:
            return
        ref = window[0][1] if len(window) > 1 else price
        hi = high if high is not None else max_dq[0][1]
        lo = low if low is not None else min_dq[0][1]
        rise = (hi / ref - 1.0) if ref > 0 else 0.0
        drop = (1.0 - lo / ref) if ref > 0 else 0.0

        if not self._guard_active:
            if rise >= cfg.fast_move_pct:
                self._guard_active = True
                self._guard_dir = 1
                self._guard_extreme = hi
                self._guard_started = ts
                self._guard_last_extreme_ts = ts
                self._rearm_allowance = 0
                self._event(ts, "rearm_pause", {"dir": "up", "rise": round(rise, 6), "price": price})
            elif drop >= cfg.fast_move_pct:
                self._guard_active = True
                self._guard_dir = -1
                self._guard_extreme = lo
                self._guard_started = ts
                self._guard_last_extreme_ts = ts
                self._rearm_allowance = 0
                self._event(ts, "rearm_pause", {"dir": "down", "drop": round(drop, 6), "price": price})
            elif self._rearm_allowance is not None:
                cap = cfg.max_active_entries if cfg.max_active_entries is not None else self.config.grid.max_levels
                self._rearm_allowance = min(cap, self._rearm_allowance + max(1, cfg.rearm_levels_per_bar))
                if self._rearm_allowance >= cap:
                    self._rearm_allowance = None
            return

        # 保护中：更新极值并检查恢复条件
        ext = self._guard_extreme if self._guard_extreme is not None else price
        if self._guard_dir > 0:
            if hi > ext:
                ext = hi
                self._guard_last_extreme_ts = ts
            resumed = price <= ext * (1.0 - cfg.rearm_pullback_pct)
        else:
            if lo < ext:
                ext = lo
                self._guard_last_extreme_ts = ts
            resumed = price >= ext * (1.0 + cfg.rearm_pullback_pct)
        self._guard_extreme = ext
        if not resumed and self._guard_last_extreme_ts is not None:
            resumed = (ts - self._guard_last_extreme_ts) >= timedelta(seconds=cfg.rearm_stable_sec)
        if not resumed and self._guard_started is not None:
            resumed = (ts - self._guard_started) >= timedelta(seconds=cfg.rearm_max_pause_sec)
        if resumed:
            self._guard_active = False
            cap = cfg.max_active_entries if cfg.max_active_entries is not None else self.config.grid.max_levels
            self._rearm_allowance = min(cap, max(1, cfg.rearm_levels_per_bar))
            if self._rearm_allowance >= cap:
                self._rearm_allowance = None
            self._event(ts, "rearm_resume", {"price": price, "extreme": ext})

    def on_price(self, ts: datetime, price: float, high: float | None = None, low: float | None = None) -> None:
        """Called at each execution bar close (1m) and on live quote updates."""
        self._last_eval_ts = ts
        price_dec = to_decimal(price)
        self.last_close = price_dec
        self._update_fast_move_guard(ts, price, high, low)
        if not self.ledger.open_lots():
            return
        atr_dec = to_decimal(float(self.last_atr or 0.0))
        sd = self.config.sell_delay
        for lot in self.ledger.open_lots():
            if lot.tp_state is TPState.UNQUALIFIED:
                if price_dec >= lot.target_price:
                    if sd.enabled and self.current_regime is Regime.UP_TREND and self._fast_rise():
                        lot.tp_state = TPState.WAIT_PULLBACK
                        lot.high_water = price_dec
                        lot.wait_started_ts = ts
                        self._event(
                            ts,
                            "sell_delay_wait",
                            {"lot_id": lot.lot_id, "price": str(price_dec), "target": str(lot.target_price)},
                        )
                    else:
                        self._activate_lot(lot, ts, reason="target_reached", price=price_dec)
            elif lot.tp_state is TPState.WAIT_PULLBACK:
                if lot.high_water is None or price_dec > lot.high_water:
                    lot.high_water = price_dec
                if price_dec < lot.target_price:
                    self._activate_lot(lot, ts, reason="fell_below_target", price=price_dec)
                    continue
                pullback_level = lot.high_water - atr_dec * to_decimal(sd.pullback_atr_frac)
                if atr_dec > 0 and price_dec <= pullback_level:
                    self._activate_lot(lot, ts, reason="pullback", price=price_dec)
                    continue
                if lot.wait_started_ts is not None and (
                    ts - lot.wait_started_ts >= timedelta(minutes=sd.max_wait_minutes)
                ):
                    self._activate_lot(lot, ts, reason="timeout", price=price_dec)

    # ------------------------------------------------------------------ fills
    def on_fill(self, fill: Fill) -> Lot | None:
        tick = self.config.instrument.tick_size
        if fill.side is Side.BUY and fill.kind is OrderKind.ENTRY:
            profit_cfg = self.config.profit
            atr_ratio = float(self.last_atr_ratio or 0.0)
            sigma = float(self.last_sigma or 0.0)
            delta_entry = fill.entry_spacing or self.delta or Decimal("0")
            g_min = to_decimal(profit_cfg.g_min)
            if profit_cfg.dynamic_profit_enabled and fill.price > 0:
                delta_pct = delta_entry / fill.price
                eff_ratio = profit_cfg.profit_spacing_ratio
                eff_g_min = profit_cfg.g_min
                if profit_cfg.asymmetric_tp_enabled and self.anchor_ema.value is not None:
                    if float(fill.price) >= float(self.anchor_ema.value):
                        eff_ratio *= profit_cfg.tp_bull_mult
                    else:
                        eff_ratio *= profit_cfg.tp_bear_mult
                        eff_g_min = min(eff_g_min, profit_cfg.g_min_bear)
                g_min = to_decimal(eff_g_min)
                g_raw = delta_pct * to_decimal(eff_ratio)
                g = max(g_min, min(to_decimal(profit_cfg.g_max), g_raw))
            else:
                g = compute_target_rate(atr_ratio, sigma, profit_cfg)
            g_coupled = apply_spacing_coupling(g, delta_entry, fill.price, profit_cfg)
            if g_coupled < g_min:
                self._event(
                    fill.ts,
                    "coupling_floor_override",
                    {"lot_price": str(fill.price), "g_coupled": str(g_coupled), "g_min": str(g_min)},
                )
                g_rate = g_min
            else:
                g_rate = g_coupled
            if (
                profit_cfg.tiered_tp_enabled
                and fill.level is not None
                and profit_cfg.trend_tp_level_mod > 0
                and fill.level % profit_cfg.trend_tp_level_mod == 0
                and fill.price > 0
            ):
                cap = (
                    to_decimal(profit_cfg.trend_tp_coupling_mult) * delta_entry / fill.price
                    - to_decimal(profit_cfg.cost_buffer)
                )
                if profit_cfg.trend_tp_ratio_mult > 0:
                    target_trend = min(
                        to_decimal(profit_cfg.trend_tp_g_max),
                        g_rate * to_decimal(profit_cfg.trend_tp_ratio_mult),
                    )
                else:
                    target_trend = to_decimal(profit_cfg.trend_tp_g)
                g_rate = max(g_min, min(target_trend, cap))
                self._event(fill.ts, "trend_tp_lot", {"lot_level": fill.level, "g_rate": str(g_rate)})
            is_runner = False
            if (
                profit_cfg.runner_enabled
                and fill.level is not None
                and profit_cfg.runner_level_mod > 0
                and fill.level % profit_cfg.runner_level_mod == 0
                and fill.price > 0
                and self.anchor_price is not None
                and self.anchor_price > 0
            ):
                drop_from_anchor = float((self.anchor_price - fill.price) / self.anchor_price)
                if drop_from_anchor >= profit_cfg.runner_min_drop_pct:
                    open_runners = [l for l in self.ledger.open_lots() if l.is_runner]
                    runner_notional = sum((l.remaining_qty * l.entry_price for l in open_runners), Decimal("0"))
                    budget = self._equity * to_decimal(self.config.grid.w_grid_max)
                    max_runner_notional = budget * to_decimal(profit_cfg.runner_max_budget_frac)
                    if runner_notional + fill.price * fill.qty <= max_runner_notional:
                        is_runner = True
                        if profit_cfg.runner_target_mode == "anchor_plus_ladder":
                            step_idx = len(open_runners)
                            above_pct = min(
                                profit_cfg.runner_tp_max_above_anchor_pct,
                                profit_cfg.runner_tp_base_pct + step_idx * profit_cfg.runner_tp_step_pct,
                            )
                            desired_exit = self.anchor_price * (Decimal("1") + to_decimal(above_pct))
                            runner_g = (desired_exit - fill.price) / fill.price
                        else:
                            runner_g = to_decimal(profit_cfg.runner_gain_pct)
                        g_rate = max(g_min, runner_g)
                        self._event(
                            fill.ts,
                            "runner_lot_opened",
                            {
                                "lot_level": fill.level,
                                "entry_price": str(fill.price),
                                "anchor": str(self.anchor_price),
                                "g_rate": str(g_rate.quantize(Decimal("0.000001"))),
                                "open_runners": len(open_runners) + 1,
                            },
                        )

            existing = self.ledger._order_to_lot.get(fill.order_id or fill.client_order_id)
            lot = self.ledger.add_entry_fill(fill, g_rate, is_runner=is_runner)
            if existing is None:
                self._event(
                    fill.ts,
                    "lot_opened",
                    {
                        "lot_id": lot.lot_id,
                        "price": str(lot.entry_price),
                        "qty": str(lot.original_qty),
                        "target_price": str(lot.target_price),
                        "g_rate": str(lot.target_profit_rate),
                    },
                )
            else:
                self._event(fill.ts, "lot_merged", {"lot_id": lot.lot_id, "qty": str(lot.original_qty)})
            self._recent_fill_ts.append(fill.ts)
            self._recent_entry_ts.append(fill.ts)
            self.vip.record_fill(fill.ts, fill.price * fill.qty, fill.fee)
            if not self.config.sell_delay.enabled:
                # 不延迟卖出：成交后立刻挂目标价卖单（post-only，卖价不低于成交价）
                lot.tp_state = TPState.ACTIVE
                lot.sell_price = max(lot.target_price, quantize_up(fill.price, tick))
                self._event(
                    fill.ts,
                    "tp_active",
                    {"lot_id": lot.lot_id, "sell_price": str(lot.sell_price), "reason": "immediate_tp"},
                )
            if self.config.grid.anchor_policy == "fill_anchor":
                self.anchor_price = fill.price
                self._event(fill.ts, "anchor_fill", {"anchor": str(fill.price), "lot_id": lot.lot_id})
            return lot

        if fill.side is Side.SELL and fill.kind is OrderKind.EXIT:
            if fill.lot_id is None:
                raise ValueError("exit fill requires lot_id")
            prev_realized = self.ledger.lots[fill.lot_id].realized_pnl if fill.lot_id in self.ledger.lots else Decimal("0")
            lot = self.ledger.apply_exit_fill(
                lot_id=fill.lot_id,
                qty=fill.qty,
                price=fill.price,
                fee=fill.fee,
                ts=fill.ts,
            )
            delta_realized = lot.realized_pnl - prev_realized
            if self.config.profit.profit_shave_enabled:
                if delta_realized > 0:
                    self._shave_pool += delta_realized * to_decimal(self.config.profit.profit_shave_pool_frac)
                elif delta_realized < 0:
                    self._shave_pool = max(Decimal("0"), self._shave_pool + delta_realized)
            self._recent_fill_ts.append(fill.ts)
            self.vip.record_fill(fill.ts, fill.price * fill.qty, fill.fee)
            if lot.remaining_qty <= 0:
                self._lot_funding.pop(lot.lot_id, None)
                self._closed_lot_history.append((lot.realized_pnl, lot.entry_notional))
                self._event(
                    fill.ts,
                    "lot_closed",
                    {"lot_id": lot.lot_id, "realized_pnl": str(lot.realized_pnl), "exit_price": str(fill.price)},
                )
            else:
                self._event(
                    fill.ts,
                    "lot_partial_exit",
                    {"lot_id": lot.lot_id, "remaining_qty": str(lot.remaining_qty), "exit_price": str(fill.price)},
                )
            return lot

        raise ValueError("unsupported fill")

    def on_funding(self, ts: datetime, rate: float, mark_price: Decimal) -> Decimal:
        """Accrue 8h funding settlement across open lots (rate > 0 means long pays)."""
        open_lots = self.ledger.open_lots()
        if not open_lots or mark_price <= 0 or rate == 0.0:
            return Decimal("0")
        r_dec = to_decimal(rate)
        total = Decimal("0")
        for lot in open_lots:
            cost_f = lot.remaining_qty * mark_price * r_dec
            self._lot_funding[lot.lot_id] = self._lot_funding.get(lot.lot_id, Decimal("0")) + cost_f
            total += cost_f
        return total

    # ------------------------------------------------------------------ risk & intents
    def evaluate_risk(
        self,
        account: AccountState,
        reconcile_ok: bool = True,
        data_ok: bool = True,
        ts: datetime | None = None,
    ) -> RiskEvaluation:
        self._equity = account.equity
        self._position_qty = account.position_qty
        self._avg_entry_price = account.avg_entry_price
        self._open_buy_qty = account.open_buy_qty
        self._open_buy_notional = account.open_buy_notional

        grid_bottom = Decimal("0")
        if self.anchor_price is not None:
            if self.config.grid.grid_bottom_drawdown is not None and self.config.grid.grid_bottom_drawdown > 0:
                grid_bottom = self.anchor_price * (Decimal("1") - to_decimal(self.config.grid.grid_bottom_drawdown))
            elif self.delta is not None:
                grid_bottom = self.anchor_price - self.delta * self.config.grid.max_levels
        daily_atr = to_decimal(float(self.last_atr or 0.0) * math.sqrt(self.bars_per_day))
        prev_state = self.risk_state
        evaluation = self.risk_engine.evaluate(
            RiskInputs(
                account=account,
                close_price=self.last_close or account.mark_price,
                grid_bottom=grid_bottom,
                daily_atr=daily_atr,
                vol_percentile=self.last_vol_pct,
                regime=self.current_regime,
                reconcile_ok=reconcile_ok,
                data_ok=data_ok,
                profit_below_floor=self.profit_below_floor,
                atr_ratio=self.last_atr_ratio,
            )
        )
        self.risk_state = evaluation.state
        self.last_risk_eval = evaluation
        if evaluation.state is not prev_state:
            self._event(
                ts or datetime.utcnow(),
                "risk_state_change",
                {"from": prev_state.value, "to": evaluation.state.value, "reasons": evaluation.reasons},
            )
        return evaluation

    def desired_intents(self) -> list[OrderIntent]:
        if not self.warmup_ready or self.anchor_price is None or self.delta is None:
            return []
        intents: list[OrderIntent] = []

        if self.risk_state in (RiskState.NORMAL, RiskState.WARNING) and self.last_ref_price is not None:
            buy_factor = self.last_risk_eval.buy_factor if self.last_risk_eval else 1.0
            inv_util = self._inventory_utilization(self.last_ref_price)
            open_lots = self.ledger.open_lots()
            occupied = {
                lot.level
                for lot in open_lots
                if lot.level is not None
            }
            lot_prices = [
                lot.entry_price
                for lot in open_lots
                if not (self.config.profit.runner_ignore_in_dedup and lot.is_runner)
            ]
            sizing_delta = (
                max(self.delta_base, self.delta_min)
                if (self.config.grid.sizing_uses_base_delta and self.delta_base > 0)
                else self.delta
            )
            if self.config.grid.budget_uses_realized_equity:
                realized_eq = self.config.initial_equity + self.ledger.realized_pnl
                sizing_eq = max(self._equity, realized_eq)
                pos_cost = sum((l.remaining_qty * l.entry_price for l in open_lots), Decimal("0"))
            else:
                sizing_eq = self._equity
                pos_cost = None
            grid = calculate_grid(
                anchor=self.anchor_price,
                price=self.last_ref_price,
                delta=self.delta,
                equity=sizing_eq,
                position_qty=self._position_qty,
                open_buy_qty=Decimal("0"),
                open_buy_notional=Decimal("0"),
                inventory_utilization=inv_util,
                regime_buy_factor=self.regime_engine.buy_factor(self.current_regime),
                risk_buy_factor=buy_factor,
                config=self.config.grid,
                instrument=self.config.instrument,
                occupied_levels=occupied,
                open_lot_prices=lot_prices,
                sizing_delta=sizing_delta,
                market_price=self.last_close,
                stress_drawdown_override=self.effective_stress_drawdown,
                position_cost=pos_cost,
            )
            cfg = self.config.execution
            all_levels = sorted(grid.levels, key=lambda l: l.level)
            eff_max_entries = cfg.max_active_entries
            if cfg.skew_enabled:
                span = max(1e-9, cfg.skew_full_util - cfg.skew_start_util)
                frac = max(0.0, min(1.0, (inv_util - cfg.skew_start_util) / span))
                skip = int(round(cfg.skew_max_skip_levels * frac))
                if skip > 0:
                    all_levels = all_levels[skip:]
                if eff_max_entries is not None:
                    factor = 1.0 - (1.0 - cfg.skew_min_entry_factor) * frac
                    eff_max_entries = max(1, int(round(eff_max_entries * factor)))
            entry_levels = self._select_entry_levels(all_levels, eff_max_entries)
            if self._guard_active:
                entry_levels = []
                self._entry_slots.clear()
            else:
                if self._rearm_allowance is not None:
                    entry_levels = entry_levels[: max(0, self._rearm_allowance)]
                if eff_max_entries is not None:
                    entry_levels = entry_levels[: max(0, eff_max_entries)]
                self._entry_slots = {lvl.level for lvl in entry_levels}
            for lvl in entry_levels:
                intents.append(
                    OrderIntent(
                        kind=OrderKind.ENTRY,
                        side=Side.BUY,
                        price=lvl.price,
                        qty=lvl.qty,
                        level=lvl.level,
                        entry_spacing=lvl.spacing,
                    )
                )

        tick = self.config.instrument.tick_size
        market_floor = (
            quantize_up(self.last_close, tick) if self.last_close is not None else None
        )
        pcfg = self.config.profit
        now_ts = self._last_eval_ts
        open_active = [
            lot
            for lot in self.ledger.open_lots()
            if lot.tp_state is TPState.ACTIVE and lot.sell_price is not None and lot.remaining_qty > 0
        ]
        shave_lot_id: str | None = None
        shave_sell_px: Decimal | None = None
        if (
            pcfg.profit_shave_enabled
            and self._shave_pool > 0
            and now_ts is not None
            and self.current_regime is not Regime.UP_TREND
        ):
            non_runners = [l for l in open_active if not l.is_runner]
            if non_runners:
                top_lot = max(non_runners, key=lambda l: (l.entry_price, l.lot_id))
                ref_cmp = self.last_close or self.last_ref_price or top_lot.entry_price
                age_h = (now_ts - top_lot.entry_time).total_seconds() / 3600.0
                drop_pct = float((top_lot.entry_price - ref_cmp) / top_lot.entry_price) if top_lot.entry_price > 0 else 0.0
                if age_h >= pcfg.profit_shave_min_age_hours and drop_pct >= pcfg.profit_shave_min_drop_pct:
                    top_cost = top_lot.remaining_qty * top_lot.entry_price
                    fund_acc = max(Decimal("0"), self._lot_funding.get(top_lot.lot_id, Decimal("0")))
                    # 仅在解锁池足以把目标卖价压低至少 0.2% 时才介入，避免无意义微改单
                    if self._shave_pool >= top_cost * Decimal("0.002"):
                        sub = min(self._shave_pool, top_cost)
                        raw_shave = (top_cost + top_lot.entry_fee + fund_acc - sub) / top_lot.remaining_qty
                        bounce_floor = ref_cmp * (Decimal("1") + to_decimal(pcfg.profit_shave_bounce_buffer_pct))
                        cand_px = quantize_up(max(raw_shave, bounce_floor), tick)
                        if cand_px < (top_lot.sell_price or top_lot.target_price):
                            shave_lot_id = top_lot.lot_id
                            shave_sell_px = cand_px

        candidates: list[tuple[Lot, OrderIntent]] = []
        for lot in open_active:
            price = lot.sell_price
            assert price is not None
            fund_acc = (
                max(Decimal("0"), self._lot_funding.get(lot.lot_id, Decimal("0")))
                if pcfg.accrue_funding_to_lot_tp
                else Decimal("0")
            )
            if (
                pcfg.age_decay_tp_enabled
                and (not lot.is_runner or pcfg.age_decay_apply_to_runners)
                and now_ts is not None
                and lot.lot_id != shave_lot_id
            ):
                age_h_step = math.floor((now_ts - lot.entry_time).total_seconds() / 3600.0)
                if age_h_step > pcfg.age_decay_start_hours:
                    span = max(1.0, pcfg.age_decay_span_hours)
                    alpha = min(1.0, (age_h_step - pcfg.age_decay_start_hours) / span)
                    g0 = float(lot.target_profit_rate)
                    gf = pcfg.age_decay_floor_g
                    if g0 > gf:
                        g_eff = to_decimal(max(gf, g0 - alpha * (g0 - gf)))
                        decayed_profit = lot.entry_price * lot.remaining_qty * g_eff
                        price = quantize_up(
                            (lot.entry_price * lot.remaining_qty + lot.entry_fee + fund_acc + decayed_profit)
                            / lot.remaining_qty,
                            tick,
                        )
                    elif fund_acc > 0:
                        price = quantize_up(price + fund_acc / lot.remaining_qty, tick)
                elif fund_acc > 0:
                    price = quantize_up(price + fund_acc / lot.remaining_qty, tick)
            elif lot.lot_id == shave_lot_id and shave_sell_px is not None:
                price = shave_sell_px
            elif fund_acc > 0:
                price = quantize_up(price + fund_acc / lot.remaining_qty, tick)

            # post-only：新挂出的卖单不能低于当前价；若被限速延迟挂单时价格已涨过目标，按当前价挂
            if market_floor is not None and price < market_floor:
                price = market_floor
            candidates.append(
                (
                    lot,
                    OrderIntent(
                        kind=OrderKind.EXIT,
                        side=Side.SELL,
                        price=price,
                        qty=lot.remaining_qty,
                        lot_id=lot.lot_id,
                    ),
                )
            )
        selected_input = self._apply_basket_recycle(candidates, market_floor)
        selected = self._select_exit_slots(selected_input)
        if self.config.execution.tp_aggregate_enabled and len(selected) > 1:
            selected = self._aggregate_exits(selected)
        intents.extend(intent for _, intent in selected)
        return intents

    def _make_group_exit_pair(
        self,
        group: list[Lot],
        g_recycle: float,
        market_floor: Decimal | None,
    ) -> tuple[Lot, OrderIntent]:
        tick = self.config.instrument.tick_size
        maker_fee = self.config.instrument.maker_fee_rate
        ordered = sorted(group, key=lambda l: l.lot_id)
        total_qty = sum((l.remaining_qty for l in ordered), Decimal("0"))
        total_cost = sum((l.remaining_qty * l.entry_price for l in ordered), Decimal("0"))
        total_fee = sum((l.entry_fee for l in ordered), Decimal("0"))
        target_profit = total_cost * to_decimal(g_recycle)
        denom = total_qty * (Decimal("1") - maker_fee) if maker_fee < Decimal("1") else total_qty
        raw_px = (total_cost + total_fee + target_profit) / denom
        sell_px = quantize_up(raw_px, tick)
        if market_floor is not None and sell_px < market_floor:
            sell_px = market_floor
        lids = tuple(l.lot_id for l in ordered)
        rep = min(ordered, key=lambda l: (l.entry_price, l.lot_id))
        return (
            rep,
            OrderIntent(
                kind=OrderKind.EXIT,
                side=Side.SELL,
                price=sell_px,
                qty=total_qty,
                lot_id=lids[0],
                lot_ids=lids,
            ),
        )

    def _apply_basket_recycle(
        self,
        candidates: list[tuple[Lot, OrderIntent]],
        market_floor: Decimal | None,
    ) -> list[tuple[Lot, OrderIntent]]:
        """V3 零亏损均价合单止盈回收：高库存时将低位便宜 Lot 与高位被套 Lot 按加权成本 + 正利润合并挂 post-only 止盈。"""
        pcfg = self.config.profit
        mode = pcfg.basket_recycle_mode
        if mode == "off" or len(candidates) < max(2, pcfg.basket_min_lots):
            return candidates
        ref_px = self.last_ref_price or self.last_close or Decimal("0")
        inv_util = self._inventory_utilization(ref_px)
        if inv_util < pcfg.basket_start_util:
            return candidates

        runner_pairs = [p for p in candidates if p[0].is_runner]
        normal_pairs = [p for p in candidates if not p[0].is_runner]
        if len(normal_pairs) < max(2, pcfg.basket_min_lots):
            return candidates

        normal_sorted = sorted(normal_pairs, key=lambda p: (p[1].price, p[0].entry_price, p[0].lot_id))
        keep_n = max(0, min(pcfg.basket_keep_near_lots, len(normal_sorted) - 2))
        kept_near = normal_sorted[:keep_n]
        pool = normal_sorted[keep_n:]
        if len(pool) < 2:
            return candidates

        g_rec = max(
            pcfg.basket_tp_min_pct,
            pcfg.basket_tp_base_pct - pcfg.basket_tp_util_slope * max(0.0, inv_util - pcfg.basket_start_util),
        )

        if mode == "full":
            grp = [p[0] for p in pool]
            return runner_pairs + kept_near + [self._make_group_exit_pair(grp, g_rec, market_floor)]

        # mode == "top_pair": 用低位 k_bot 个 Lot 与最高成本 1 个 Lot 配对合单止盈，中间 Lot 保持独立止盈
        k_bot = max(1, pcfg.basket_bot_per_top)
        max_pairs = max(1, pcfg.basket_pair_max_top_lots)
        lo_idx = 0
        hi_idx = len(pool) - 1
        paired_out: list[tuple[Lot, OrderIntent]] = []
        pairs_formed = 0
        while pairs_formed < max_pairs and (hi_idx - lo_idx + 1) >= (k_bot + 1):
            bot_slice = [pool[lo_idx + j][0] for j in range(k_bot)]
            top_lot, top_intent = pool[hi_idx]
            grp = bot_slice + [top_lot]
            rep, grp_intent = self._make_group_exit_pair(grp, g_rec, market_floor)
            if grp_intent.price >= top_intent.price:
                break
            paired_out.append((rep, grp_intent))
            lo_idx += k_bot
            hi_idx -= 1
            pairs_formed += 1
        middle = pool[lo_idx : hi_idx + 1]
        return runner_pairs + kept_near + middle + paired_out

    def _aggregate_exits(self, selected: list[tuple[Lot, OrderIntent]]) -> list[tuple[Lot, OrderIntent]]:
        """把目标价相差不超过 tol 的活跃 Lot 合并成一张卖单，卖价取组内最高目标价（保证每个 Lot 净利）。"""
        tol = to_decimal(self.config.execution.tp_aggregate_tol_pct)
        ordered = sorted(selected, key=lambda x: (x[1].price, x[0].lot_id))
        groups: list[list[tuple[Lot, OrderIntent]]] = []
        for pair in ordered:
            if not groups:
                groups.append([pair])
                continue
            last = groups[-1]
            group_max = max(x[1].price for x in last)
            if pair[1].price <= group_max * (Decimal("1") + tol):
                last.append(pair)
            else:
                groups.append([pair])
        out: list[tuple[Lot, OrderIntent]] = []
        for group in groups:
            if len(group) == 1:
                out.append(group[0])
                continue
            price = max(x[1].price for x in group)
            qty = sum((x[0].remaining_qty for x in group), Decimal("0"))
            lot_ids = tuple(x[0].lot_id for x in group)
            first_lot = group[0][0]
            out.append(
                (
                    first_lot,
                    OrderIntent(
                        kind=OrderKind.EXIT,
                        side=Side.SELL,
                        price=price,
                        qty=qty,
                        lot_id=first_lot.lot_id,
                        lot_ids=lot_ids,
                    ),
                )
            )
        return out

    def _gap_ok(self, price: Decimal, selected_prices: list[Decimal], gap: Decimal) -> bool:
        if gap <= 0:
            return True
        for p in selected_prices:
            hi = max(p, price)
            if abs(p - price) < gap * hi:
                return False
        return True

    def _select_entry_levels(self, levels: list, max_n_override: int | None = None) -> list:
        """近场 near_count 张 + 其余按最小价格间隔拉开，带粘性槽位。"""
        cfg = self.config.execution
        max_n = max_n_override if max_n_override is not None else cfg.max_active_entries
        if max_n is None:
            return levels
        max_n = max(0, max_n)
        if max_n == 0 or not levels:
            return []
        near_k = max(0, min(cfg.entry_near_count, max_n))
        gap = to_decimal(cfg.entry_min_gap_pct)
        valid = {lvl.level: lvl for lvl in levels}
        self._entry_slots = {lv for lv in self._entry_slots if lv in valid}

        selected: list = list(levels[:near_k])
        selected_levels = {lvl.level for lvl in selected}

        # 保留粘性的远场档位（按档位从近到远；不满足间隔或超上限则放弃）
        for lvl in levels:
            if len(selected) >= max_n:
                break
            if lvl.level not in self._entry_slots or lvl.level in selected_levels:
                continue
            prices = [x.price for x in selected]
            if self._gap_ok(lvl.price, prices, gap):
                selected.append(lvl)
                selected_levels.add(lvl.level)
        # 补满剩余槽位
        for lvl in levels:
            if len(selected) >= max_n:
                break
            if lvl.level in selected_levels:
                continue
            prices = [x.price for x in selected]
            if self._gap_ok(lvl.price, prices, gap):
                selected.append(lvl)
                selected_levels.add(lvl.level)
        selected.sort(key=lambda l: l.level)
        return selected

    def _select_exit_slots(self, candidates: list[tuple[Lot, OrderIntent]]) -> list[tuple[Lot, OrderIntent]]:
        """近场 near_count 张 + 其余按最小价格间隔拉开，带粘性槽位。"""
        cfg = self.config.execution
        if not candidates:
            self._tp_slots.clear()
            return []
        if cfg.max_active_tp is None:
            return sorted(candidates, key=lambda x: (x[1].price, x[0].lot_id))
        max_n = max(0, cfg.max_active_tp)
        if max_n == 0:
            self._tp_slots.clear()
            return []
        near_k = max(0, min(cfg.tp_near_count, max_n))
        gap = to_decimal(cfg.tp_min_gap_pct)
        if cfg.tp_priority == "oldest":
            by_priority = sorted(candidates, key=lambda x: (x[0].entry_time, x[0].lot_id))
            near = by_priority[:near_k]
        elif cfg.tp_priority == "highest_cost":
            by_priority = sorted(candidates, key=lambda x: (-x[0].entry_price, x[0].lot_id))
            near = by_priority[:near_k]
        else:
            by_priority = sorted(candidates, key=lambda x: (x[1].price, x[0].lot_id))
            near = by_priority[:near_k]
        selected: list[tuple[Lot, OrderIntent]] = list(near)
        selected_ids = {lot.lot_id for lot, _ in selected}
        valid_ids = {lot.lot_id for lot, _ in candidates}
        self._tp_slots = {lid: None for lid in self._tp_slots if lid in valid_ids}
        by_price = sorted(candidates, key=lambda x: (x[1].price, x[0].lot_id))

        # 保留粘性槽位（按价格从低到高）
        for pair in by_price:
            lot, intent = pair
            if len(selected) >= max_n:
                break
            if lot.lot_id not in self._tp_slots or lot.lot_id in selected_ids:
                continue
            prices = [x[1].price for x in selected]
            if self._gap_ok(intent.price, prices, gap):
                selected.append(pair)
                selected_ids.add(lot.lot_id)
        # 补满剩余槽位（按价格从低到高）
        for pair in by_price:
            lot, intent = pair
            if len(selected) >= max_n:
                break
            if lot.lot_id in selected_ids:
                continue
            prices = [x[1].price for x in selected]
            if self._gap_ok(intent.price, prices, gap):
                selected.append(pair)
                selected_ids.add(lot.lot_id)
        self._tp_slots = {lot.lot_id: None for lot, _ in selected}
        return sorted(selected, key=lambda x: (x[1].price, x[0].lot_id))

    def reconcile(self, exchange_position_qty: Decimal, ts: datetime | None = None) -> bool:
        ok = self.ledger.is_reconciled(exchange_position_qty)
        if ok:
            self._last_reconcile_mismatch_key = None
            self._last_reconcile_mismatch_ts = None
            return True
        if ts is not None:
            key = (self.ledger.open_lots_qty, exchange_position_qty)
            elapsed_ok = (
                self._last_reconcile_mismatch_ts is None
                or (ts - self._last_reconcile_mismatch_ts) >= timedelta(minutes=5)
            )
            if key != self._last_reconcile_mismatch_key or elapsed_ok:
                self._last_reconcile_mismatch_key = key
                self._last_reconcile_mismatch_ts = ts
                self._event(
                    ts,
                    "reconcile_mismatch",
                    {
                        "ledger_qty": str(self.ledger.open_lots_qty),
                        "exchange_qty": str(exchange_position_qty),
                    },
                )
        return False

    def position_from_lots(self) -> tuple[Decimal, Decimal]:
        """Return (total_qty, weighted_avg_entry) of open lots."""
        qty = Decimal("0")
        cost = Decimal("0")
        for lot in self.ledger.open_lots():
            qty += lot.remaining_qty
            cost += lot.remaining_qty * lot.entry_price
        if qty <= 0:
            return Decimal("0"), Decimal("0")
        return qty, cost / qty
