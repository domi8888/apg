"""Framework-agnostic strategy core: orchestrates indicators, regime, grid, ledger, risk."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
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
    quantize_down,
    quantize_up,
    to_decimal,
)
from apg.core.vip import VipModel


@dataclass(frozen=True, slots=True)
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
        slow_lam = 1.0 - 2.0 / (max(2, ic.slow_vol_bars) + 1.0)
        self.slow_vol = EWMAVolatility(slow_lam)
        self._slow_vol_prev_close: float | None = None
        self._slow_vol_robust_day: object | None = None
        self._slow_vol_robust_day_sumsq: float = 0.0
        self._slow_vol_robust_day_n: int = 0
        self._slow_vol_robust_window_days: int = max(
            1, int(round(ic.slow_vol_bars / self.bars_per_day))
        )
        self._slow_vol_robust_daily_vars: deque[float] = deque(
            maxlen=self._slow_vol_robust_window_days
        )
        self._slow_vol_robust_daily: float | None = None
        self._slow_vol_ewma_daily: float | None = None
        self.vol_pct = VolPercentile(ic.vol_percentile_window)
        self.ema_fast = EMA(ic.ema_fast)
        self.ema_slow = EMA(ic.ema_slow)
        self.adx = ADX(ic.adx_period)
        self.ref_ema = EMA(ic.reference_ema_period)
        self.trend_ema = EMA(max(1, self.config.grid.trend_ema_bars))
        self.derisk_ema = EMA(max(1, self.config.profit.derisk_ema_bars))
        tf_min = self.config.indicators.timeframe_minutes
        self.anchor_band_emas: list[EMA] = [
            EMA(max(1, round(m / tf_min))) for m in self.config.grid.anchor_band_ema_minutes
        ]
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
        self._inv_flow_events: deque[tuple[datetime, int]] = deque()
        self._entry_rate_limited: bool = False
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
        self._deep_entry_levels: set[int] = set()
        self._tp_slots: dict[str, None] = {}
        self._last_delta_update_ts: datetime | None = None

        self.current_regime: Regime = Regime.RANGE
        self.anchor_price: Decimal | None = None
        self._last_anchor_down_ts: datetime | None = None
        self._anchor_epoch: int = 0
        self._last_reanchor_ts: datetime | None = None
        self.delta: Decimal | None = None
        self.delta_base: Decimal = Decimal("0")
        self.delta_min: Decimal = Decimal("0")
        self.delta_max: Decimal = Decimal("0")

        self.last_atr: float | None = None
        self.last_atr_ratio: float | None = None
        self.last_sigma: float | None = None
        self.last_sigma_daily_slow: float | None = None
        self.last_sigma_daily_slow_robust: float | None = None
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
        self._shave_pool: Decimal = Decimal("0")
        self._lot_funding: dict[str, Decimal] = {}
        self._last_eval_ts: datetime | None = None
        self._last_reconcile_mismatch_key: tuple[Decimal, Decimal] | None = None
        self._last_reconcile_mismatch_ts: datetime | None = None
        self.effective_stress_drawdown: float = self.config.grid.stress_drawdown
        self.warmup_ready: bool = False
        # 实例级缓存（绝不使用模块级全局变量，保证多进程/跨候选完全隔离）
        self._grid_cache: dict = {}
        self._tp_state_version: int = 0
        self._intents_version: int = 0
        self._entry_cache_key: tuple | None = None
        self._entry_cache_bounds: list[Decimal | None] = [None, None]
        self._entry_cache_intents: list[OrderIntent] = []
        self._entry_cache_ref_price: Decimal | None = None
        self._entry_cache_sizing_eq: Decimal | None = None
        self._entry_cache_inv_util: float | None = None
        self._entry_cache_s_guard: dict | None = None
        self._exit_cache_key: tuple | str | None = None
        self._exit_cache_any_floored: bool = False
        self._exit_cache_min_raw_px: Decimal | None = None
        self._exit_cache_next_age_ts: datetime | None = None
        self._exit_cache_intents: list[OrderIntent] = []
        self._last_entry_intents: list[OrderIntent] = []
        self._last_exit_intents: list[OrderIntent] = []
        # 实例级按值校验的 Decimal 常量缓存（兼容外部动态改 config）
        self._wgm_f: float | None = None
        self._wgm_d: Decimal = Decimal("0")
        self._gbdd_f: float | None = None
        self._gbdd_d: Decimal = Decimal("0")
        self._foff_f: float | None = None
        self._foff_d: Decimal = Decimal("0")
        self._daily_atr_key: tuple[float | None, int] | None = None
        self._daily_atr_d: Decimal = Decimal("0")
        # V8 状态：峰值权益、宏观逆势护栏强度、Maker 逆势降险状态与粘性挂单价
        self._peak_equity: Decimal = self.config.initial_equity
        self._bear_guard_severity: float = 0.0
        self._derisk_active: bool = False
        self._derisk_bear_hours: float = 0.0
        self._derisk_last_eval_ts: datetime | None = None
        self._derisk_lot_prices: dict[str, Decimal] = {}
        self._last_derisk_fill_ts: datetime | None = None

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

    def _compute_ema_band_lower(self, close_price: Decimal) -> Decimal | None:
        vals = [to_decimal(ema.value) for ema in self.anchor_band_emas if ema.value is not None]
        if not vals:
            return None
        target = min(vals)
        if self.config.grid.anchor_band_cap_by_price:
            target = min(target, close_price)
        return target.quantize(self.config.instrument.tick_size)

    @property
    def anchor_band_lower(self) -> Decimal | None:
        if self.last_close is None:
            return None
        return self._compute_ema_band_lower(self.last_close)

    def _current_bear_dev(self, price_float: float) -> float:
        ema_val = self.trend_ema.value
        if ema_val is None or ema_val <= 0.0 or price_float <= 0.0:
            return 0.0
        if price_float >= ema_val:
            return 0.0
        return (ema_val - price_float) / ema_val

    def _current_derisk_bear_dev(self, price_float: float) -> float:
        ema_val = self.derisk_ema.value
        if ema_val is None or ema_val <= 0.0 or price_float <= 0.0:
            return 0.0
        if price_float >= ema_val:
            return 0.0
        return (ema_val - price_float) / ema_val

    def _effective_derisk_thresholds(self) -> tuple[float, float, float, float]:
        """Return (dd_trigger, bear_dev_trigger, min_bear_dev, min_lot_drop)."""
        pcfg = self.config.profit
        if pcfg.derisk_vol_scaled and self.last_sigma_daily_slow and self.last_sigma_daily_slow > 0.0:
            sd = self.last_sigma_daily_slow
            dd_trig = max(pcfg.derisk_dd_min, min(pcfg.derisk_dd_max, pcfg.derisk_dd_sigma_mult * sd))
            bear_trig = pcfg.derisk_bear_dev_z * sd
            min_bear = pcfg.derisk_min_bear_z * sd
            min_drop = pcfg.derisk_min_lot_drop_z * sd
            return dd_trig, bear_trig, min_bear, min_drop
        return (
            pcfg.derisk_dd_trigger,
            pcfg.derisk_bear_dev_trigger,
            pcfg.derisk_min_bear_dev,
            pcfg.derisk_min_lot_drop_pct,
        )

    def _current_port_dd(self) -> float:
        if self._peak_equity <= 0 or self._equity >= self._peak_equity:
            return 0.0
        return float((self._peak_equity - self._equity) / self._peak_equity)

    def _compute_bear_guard_severity(self, price_float: float) -> float:
        gcfg = self.config.grid
        if not gcfg.bear_guard_enabled:
            return 0.0
        bear_dev = self._current_bear_dev(price_float)
        span_b = max(1e-9, gcfg.bear_guard_full_drop_pct - gcfg.bear_guard_start_drop_pct)
        b_sev = max(0.0, min(1.0, (bear_dev - gcfg.bear_guard_start_drop_pct) / span_b))
        dd_sev = 0.0
        if gcfg.bear_guard_dd_start > 0.0:
            port_dd = self._current_port_dd()
            span_d = max(1e-9, gcfg.bear_guard_dd_full - gcfg.bear_guard_dd_start)
            dd_sev = max(0.0, min(1.0, (port_dd - gcfg.bear_guard_dd_start) / span_d))
        raw = max(b_sev, dd_sev)
        # 量化到 0.05 台阶，防止每根 K 线微抖动破坏入口缓存或频繁改单
        return round(raw * 20.0) / 20.0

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
        prev_slow_close = self._slow_vol_prev_close
        slow_bar_ret = (
            math.log(close / prev_slow_close)
            if prev_slow_close is not None and prev_slow_close > 0.0 and close > 0.0
            else None
        )
        self._slow_vol_prev_close = close
        slow_sigma_bar = self.slow_vol.update(close)
        if slow_bar_ret is not None:
            bar_day = (
                bar.ts.astimezone(timezone.utc).date()
                if bar.ts.tzinfo is not None
                else bar.ts.date()
            )
            if self._slow_vol_robust_day is None:
                self._slow_vol_robust_day = bar_day
            elif bar_day != self._slow_vol_robust_day:
                if self._slow_vol_robust_day_n > 0:
                    daily_var = (
                        self._slow_vol_robust_day_sumsq
                        / self._slow_vol_robust_day_n
                        * self.bars_per_day
                    )
                    self._slow_vol_robust_daily_vars.append(daily_var)
                self._slow_vol_robust_day = bar_day
                self._slow_vol_robust_day_sumsq = 0.0
                self._slow_vol_robust_day_n = 0
            self._slow_vol_robust_day_sumsq += slow_bar_ret * slow_bar_ret
            self._slow_vol_robust_day_n += 1
        self.ema_fast.update(close)
        self.ema_slow.update(close)
        adx_val = self.adx.update(bar.high, bar.low, close)
        ref_ema_val = self.ref_ema.update(close)
        self.trend_ema.update(close)
        self.derisk_ema.update(close)
        for ema in self.anchor_band_emas:
            ema.update(close)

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
        ewma_daily = (
            slow_sigma_bar * math.sqrt(self.bars_per_day) if slow_sigma_bar is not None else None
        )
        self._slow_vol_ewma_daily = ewma_daily
        robust_daily: float | None = None
        if (
            ic.slow_vol_robust_enabled
            and len(self._slow_vol_robust_daily_vars) >= self._slow_vol_robust_window_days
        ):
            vals = sorted(self._slow_vol_robust_daily_vars)
            q = ic.slow_vol_robust_quantile
            pos = q * (len(vals) - 1)
            lo = int(math.floor(pos))
            hi = min(len(vals) - 1, int(math.ceil(pos)))
            frac = pos - lo
            qvar = vals[lo] * (1.0 - frac) + vals[hi] * frac
            robust_daily = math.sqrt(max(0.0, qvar)) * ic.slow_vol_robust_scale
        self._slow_vol_robust_daily = robust_daily
        self.last_sigma_daily_slow = ewma_daily
        if ic.slow_vol_robust_enabled and robust_daily is not None:
            if ic.slow_vol_robust_mode == "cap" and ewma_daily is not None:
                self.last_sigma_daily_slow_robust = min(ewma_daily, robust_daily)
            else:
                self.last_sigma_daily_slow_robust = robust_daily
        else:
            self.last_sigma_daily_slow_robust = ewma_daily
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

        self._last_eval_ts = ts_close

        if self.config.grid.vol_scaled_depth_enabled and self.last_sigma_daily_slow is not None:
            gcfg = self.config.grid
            raw_d = gcfg.vol_depth_mult * self.last_sigma_daily_slow
            clamped_d = max(gcfg.vol_depth_min, min(gcfg.vol_depth_max, raw_d))
            # 按 0.5% 台阶量化，7 日慢波动率天然平滑无日内抖动
            self.effective_stress_drawdown = round(clamped_d * 200.0) / 200.0
        elif self.config.grid.dynamic_stress_drawdown_enabled and sigma is not None:
            gcfg = self.config.grid
            sigma_daily = sigma * math.sqrt(self.bars_per_day)
            bear = (
                self.trend_ema.value is not None
                and float(ref_price) < float(self.trend_ema.value)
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
            slow_vol_for_spacing = (
                self.last_sigma_daily_slow_robust
                if ic.slow_vol_robust_scope in ("spacing_detach", "spacing")
                else self.last_sigma_daily_slow
            )
            if (
                self.config.grid.slow_vol_spacing_mult > 0.0
                and slow_vol_for_spacing is not None
                and self.config.grid.c_long > 0.0
            ):
                sigma_long = max(
                    sigma_long,
                    (self.config.grid.slow_vol_spacing_mult / self.config.grid.c_long) * slow_vol_for_spacing,
                )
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
            prev_ff = self.fill_rate.factor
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
            if grid_cfg.bear_guard_enabled:
                self._bear_guard_severity = self._compute_bear_guard_severity(close)
                if self._bear_guard_severity > 0.0 and grid_cfg.bear_guard_max_spacing_mult > 1.0:
                    inv_spacing_factor *= (
                        1.0 + (grid_cfg.bear_guard_max_spacing_mult - 1.0) * self._bear_guard_severity
                    )
            else:
                self._bear_guard_severity = 0.0
            is_weekend = ts_close.weekday() >= 5
            wk_factor = (
                grid_cfg.weekend_spacing_mult
                if (grid_cfg.adaptive_unified_enabled and is_weekend)
                else 1.0
            )

            if factor == prev_ff and inv_spacing_factor == 1.0 and wk_factor == 1.0:
                target_delta = delta
            else:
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
            if self.config.grid.anchor_policy == "ema_band_lower":
                self._update_anchor(ref_price, Decimal("0"), ts_close)
            elif self.anchor_price is None:
                self.anchor_price = self._cap_anchor(ref_price)

        # regime exit -> activate delayed lots
        if self.current_regime is not Regime.UP_TREND:
            for lot in self.ledger.open_lots():
                if lot.tp_state is TPState.WAIT_PULLBACK:
                    self._activate_lot(lot, ts_close, reason="regime_exit")

    def _cap_anchor(self, price: Decimal) -> Decimal:
        cap = self.config.grid.anchor_max_price
        if cap is None or self.config.grid.anchor_policy == "fixed":
            return price
        cap_dec = quantize_down(to_decimal(cap), self.config.instrument.tick_size)
        return cap_dec if price > cap_dec else price

    def _update_entry_rate_limit(self, ts: datetime | None) -> bool:
        ecfg = self.config.execution
        nlim15 = ecfg.max_net_buy_per_15m
        nlim60 = ecfg.max_net_buy_per_1h
        if nlim15 <= 0 and nlim60 <= 0:
            self._entry_rate_limited = False
            return False
        if ts is None:
            return self._entry_rate_limited
        cutoff_60 = ts - timedelta(minutes=60)
        cutoff_15 = ts - timedelta(minutes=15)
        while self._inv_flow_events and self._inv_flow_events[0][0] <= cutoff_60:
            self._inv_flow_events.popleft()
        net_15 = 0
        net_60 = 0
        for t, sign in self._inv_flow_events:
            net_60 += sign
            if t > cutoff_15:
                net_15 += sign
        limited = (nlim15 > 0 and net_15 >= nlim15) or (nlim60 > 0 and net_60 >= nlim60)
        if limited != self._entry_rate_limited:
            self._entry_rate_limited = limited
            self._event(
                ts,
                "entry_rate_limit_pause" if limited else "entry_rate_limit_resume",
                {"net_15m": net_15, "net_1h": net_60, "lim_15m": nlim15, "lim_1h": nlim60},
            )
        return limited

    def _update_anchor(self, ref_price: Decimal, delta: Decimal, ts_close: datetime) -> None:
        if self.anchor_price is not None:
            self.anchor_price = self._cap_anchor(self.anchor_price)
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
        policy = self.config.grid.anchor_policy
        if policy == "ema_band_lower":
            gcfg = self.config.grid
            price_for_cap = self.last_close if self.last_close is not None else ref_price
            target = self._compute_ema_band_lower(price_for_cap)
            if target is None:
                target = price_for_cap.quantize(self.config.instrument.tick_size)
            target = self._cap_anchor(target)
            if self.anchor_price is None:
                self.anchor_price = target
                self._last_anchor_down_ts = None
                self._event(ts_close, "anchor_init", {"anchor": str(self.anchor_price)})
                return
            open_lots = self.ledger.open_lots()
            use_epoch = gcfg.epoch_slot_isolation or gcfg.detach_pool_enabled
            if not open_lots:
                self._last_anchor_down_ts = None
                if target != self.anchor_price:
                    old = self.anchor_price
                    self.anchor_price = target
                    if use_epoch:
                        self._anchor_epoch += 1
                    ev = "anchor_band_up" if target > old else "anchor_band_down"
                    self._event(ts_close, ev, {"from": str(old), "to": str(self.anchor_price)})
                return
            if self.config.profit.runner_allow_reanchor_when_only_runners and all(lot.is_runner for lot in open_lots):
                self._last_anchor_down_ts = None
                if target != self.anchor_price:
                    old = self.anchor_price
                    self.anchor_price = target
                    if use_epoch:
                        self._anchor_epoch += 1
                    ev = "anchor_band_up_runner_only" if target > old else "anchor_band_down_runner_only"
                    self._event(ts_close, ev, {"from": str(old), "to": str(self.anchor_price)})
                return
            if gcfg.detach_pool_enabled:
                inv_util = self._inventory_utilization(price_for_cap)
                reanchor_cd_ok = (
                    gcfg.reanchor_cooldown_minutes <= 0
                    or self._last_reanchor_ts is None
                    or (ts_close - self._last_reanchor_ts) >= timedelta(minutes=gcfg.reanchor_cooldown_minutes)
                )
                detached_any = False
                # 1) 高位套牢单迁入冻结解套池
                eff_detach_pct = gcfg.detach_above_pct
                slow_vol_for_detach = (
                    self.last_sigma_daily_slow_robust
                    if self.config.indicators.slow_vol_robust_scope in ("spacing_detach", "detach")
                    else self.last_sigma_daily_slow
                )
                if gcfg.detach_above_sigma_mult > 0.0 and slow_vol_for_detach:
                    eff_detach_pct = max(0.03, min(0.25, gcfg.detach_above_sigma_mult * slow_vol_for_detach))
                above_thresh = target * (Decimal("1") + to_decimal(eff_detach_pct))
                for lot in open_lots:
                    if lot.is_runner or lot.is_detached:
                        continue
                    age_h = (ts_close - lot.entry_time).total_seconds() / 3600.0
                    if lot.entry_price >= above_thresh and age_h >= gcfg.detach_min_age_hours:
                        lot.is_detached = True
                        detached_any = True
                        self._event(
                            ts_close,
                            "lot_detached_high",
                            {"lot_id": lot.lot_id, "entry_price": str(lot.entry_price), "target": str(target)},
                        )
                # 2) 低位反弹滞留解锁：价格反弹脱离旧锚，且剩余活跃普通单占总预算比例足够小
                up_thresh = self.anchor_price * (Decimal("1") + to_decimal(gcfg.reanchor_up_pct))
                if target >= up_thresh and reanchor_cd_ok and inv_util <= gcfg.reanchor_max_inv_util:
                    active_normals = [l for l in open_lots if not l.is_runner and not l.is_detached]
                    if active_normals:
                        budget = max(Decimal("1"), self._equity * self._w_grid_max_dec())
                        active_notional = sum((l.remaining_qty * l.entry_price for l in active_normals), Decimal("0"))
                        if float(active_notional / budget) <= gcfg.reanchor_up_max_active_frac:
                            for lot in active_normals:
                                lot.is_detached = True
                                detached_any = True
                                self._event(
                                    ts_close,
                                    "lot_detached_rebound",
                                    {"lot_id": lot.lot_id, "entry_price": str(lot.entry_price), "target": str(target)},
                                )
                if detached_any:
                    self.ledger._version += 1
                    self._tp_state_version += 1
                # 3) 当所有未平单均为 Runner 或冻结解套池单时，按仓位水位门控解锁锚点
                allow_runner = self.config.profit.runner_allow_reanchor_when_only_runners
                if all((allow_runner and lot.is_runner) or lot.is_detached for lot in open_lots):
                    if target != self.anchor_price:
                        can_move = reanchor_cd_ok and (
                            target < self.anchor_price or inv_util <= gcfg.reanchor_max_inv_util
                        )
                        if can_move:
                            old = self.anchor_price
                            self.anchor_price = target
                            self._anchor_epoch += 1
                            self._last_reanchor_ts = ts_close
                            self._last_anchor_down_ts = None
                            ev = "anchor_band_up_detached" if target > old else "anchor_band_down_detached"
                            self._event(
                                ts_close,
                                ev,
                                {
                                    "from": str(old),
                                    "to": str(self.anchor_price),
                                    "epoch": self._anchor_epoch,
                                    "inv_util": round(inv_util, 4),
                                },
                            )
                    return
            if gcfg.anchor_down_while_holding and target < self.anchor_price:
                drop_needed = Decimal("0")
                if gcfg.anchor_down_step_pct > 0:
                    drop_needed = max(drop_needed, self.anchor_price * to_decimal(gcfg.anchor_down_step_pct))
                if gcfg.anchor_down_step_delta > 0 and delta > 0:
                    drop_needed = max(drop_needed, to_decimal(gcfg.anchor_down_step_delta) * delta)
                cooldown_ok = (
                    gcfg.anchor_down_cooldown_minutes <= 0
                    or self._last_anchor_down_ts is None
                    or (ts_close - self._last_anchor_down_ts) >= timedelta(minutes=gcfg.anchor_down_cooldown_minutes)
                )
                if cooldown_ok and (self.anchor_price - target) >= drop_needed:
                    old = self.anchor_price
                    self.anchor_price = target
                    if use_epoch:
                        self._anchor_epoch += 1
                    self._last_anchor_down_ts = ts_close
                    self._event(ts_close, "anchor_band_down_holding", {"from": str(old), "to": str(self.anchor_price)})
            return
        if self.anchor_price is None:
            base_px = ref_price
            offset = to_decimal(self.config.grid.anchor_offset_pct)
            k = self.config.grid.anchor_offset_atr_daily
            if k > 0 and self.last_atr and base_px > 0:
                daily_atr_frac = (float(self.last_atr) / float(base_px)) * math.sqrt(self.bars_per_day)
                offset = to_decimal(k * daily_atr_frac)
            self.anchor_price = self._cap_anchor(
                (base_px * (Decimal("1") - offset)).quantize(Decimal("0.1"))
            )
            self._event(ts_close, "anchor_init", {"anchor": str(self.anchor_price)})
            return
        if policy == "rolling":
            self.anchor_price = self._cap_anchor(ref_price)
        elif policy == "down_only":
            threshold = to_decimal(self.config.grid.reanchor_down_threshold_delta) * delta
            if ref_price < self.anchor_price - threshold:
                old = self.anchor_price
                self.anchor_price = self._cap_anchor(ref_price)
                self._event(ts_close, "anchor_down", {"from": str(old), "to": str(self.anchor_price)})
        elif policy == "cycle":
            # 空仓时锚点跟随参考价（每轮重新定锚）；持仓期间锚点固定，槽位复用
            cand = self._cap_anchor(ref_price)
            if not self.ledger.open_lots() and cand != self.anchor_price:
                old = self.anchor_price
                self.anchor_price = cand
                self._event(ts_close, "anchor_cycle", {"from": str(old), "to": str(cand)})
        elif policy == "fixed":
            # 部署时定锚后固定不动，槽位复用
            return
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
                    up_off = to_decimal(self.config.grid.reanchor_up_offset_pct)
                    cand_up = self._cap_anchor((ref_price * (Decimal("1") - up_off)).quantize(Decimal("0.1")))
                    if cand_up > self.anchor_price:
                        old = self.anchor_price
                        self.anchor_price = cand_up
                        self._event(ts_close, "anchor_elastic_up", {"from": str(old), "to": str(self.anchor_price)})
                elif self.config.grid.reanchor_down_when_flat and ref_price < self.anchor_price - down_thresh:
                    dn_off = to_decimal(self.config.grid.anchor_offset_pct)
                    cand_dn = self._cap_anchor((ref_price * (Decimal("1") - dn_off)).quantize(Decimal("0.1")))
                    if cand_dn != self.anchor_price:
                        old = self.anchor_price
                        self.anchor_price = cand_dn
                        self._event(ts_close, "anchor_elastic_down", {"from": str(old), "to": str(self.anchor_price)})
        else:  # fill_anchor
            if (
                self.config.grid.reanchor_up_when_flat
                and not self.ledger.open_lots()
                and ref_price
                > self.anchor_price
                + to_decimal(self.config.grid.reanchor_up_threshold_delta) * delta
            ):
                cand_up = self._cap_anchor(ref_price)
                if cand_up > self.anchor_price:
                    old = self.anchor_price
                    self.anchor_price = cand_up
                    self._event(ts_close, "anchor_up_flat", {"from": str(old), "to": str(self.anchor_price)})

    def _w_grid_max_dec(self) -> Decimal:
        wgm = self.config.grid.w_grid_max
        if wgm != self._wgm_f:
            self._wgm_f = wgm
            self._wgm_d = to_decimal(wgm)
        return self._wgm_d

    def _inventory_utilization(self, price: Decimal) -> float:
        if price <= 0:
            return 0.0
        q_max = self._equity * self._w_grid_max_dec() / price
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
        self._tp_state_version += 1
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
                # 只在 bar 收盘（携带 high/low）推进恢复档数，避免高频 quote tick 瞬间放满
                if high is not None or low is not None:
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
            # 恢复后清空旧 60s 窗口，避免同一段急涨/急跌在下一 tick 再次触发 pause，
            # 造成 rearm_pause/rearm_resume 每 tick 抖动刷屏；之后从恢复后的价格重新累计。
            self.reset_price_window()
            self._event(ts, "rearm_resume", {"price": price, "extreme": ext})

    def on_price(
        self,
        ts: datetime,
        price: float,
        high: float | None = None,
        low: float | None = None,
        *,
        _price_dec: Decimal | None = None,
    ) -> None:
        """Called at each execution bar close (1m) and on live quote updates."""
        self._last_eval_ts = ts
        price_dec = _price_dec if _price_dec is not None else to_decimal(price)
        self.last_close = price_dec
        self._update_fast_move_guard(ts, price, high, low)
        open_ids = self.ledger._open_ids
        if not open_ids:
            return
        lots = self.ledger.lots
        atr_dec: Decimal | None = None
        sd = self.config.sell_delay
        pcfg = self.config.profit
        tick = self.config.instrument.tick_size
        bar_hi_dec = to_decimal(high) if high is not None else price_dec
        in_bear_trend = (
            self.trend_ema.value is not None and price < float(self.trend_ema.value)
        )
        for lot_id in list(open_ids):
            lot = lots[lot_id]
            # V8 Runner 独立 Maker 追踪止盈状态机
            if lot.is_runner and pcfg.runner_trail_enabled:
                sd_slow = self.last_sigma_daily_slow if (pcfg.runner_vol_scaled and self.last_sigma_daily_slow) else None
                eff_floor_g = (
                    pcfg.runner_trail_floor_sigma_mult * sd_slow
                    if sd_slow is not None
                    else pcfg.runner_trail_floor_gain_pct
                )
                floor_px = quantize_up(
                    lot.entry_price * (Decimal("1") + to_decimal(eff_floor_g)),
                    tick,
                )
                sell_off = Decimal("1") + to_decimal(pcfg.runner_trail_sell_offset_pct)
                if lot.tp_state is TPState.UNQUALIFIED:
                    if (
                        pcfg.runner_trail_bear_exit_gain_pct is not None
                        and in_bear_trend
                        and price_dec >= lot.entry_price * (Decimal("1") + to_decimal(pcfg.runner_trail_bear_exit_gain_pct))
                    ):
                        lot.tp_state = TPState.ACTIVE
                        lot.sell_price = max(floor_px, quantize_up(price_dec * sell_off, tick))
                        lot.high_water = None
                        lot.wait_started_ts = None
                        self._tp_state_version += 1
                        self._event(
                            ts,
                            "runner_trail_active",
                            {"lot_id": lot.lot_id, "sell_price": str(lot.sell_price), "reason": "bear_exit"},
                        )
                    elif bar_hi_dec >= lot.target_price:
                        lot.tp_state = TPState.WAIT_PULLBACK
                        lot.high_water = bar_hi_dec
                        lot.wait_started_ts = ts
                        self._event(
                            ts,
                            "runner_trail_arm",
                            {"lot_id": lot.lot_id, "high_water": str(bar_hi_dec), "target": str(lot.target_price)},
                        )
                elif lot.tp_state is TPState.WAIT_PULLBACK:
                    if lot.high_water is None or bar_hi_dec > lot.high_water:
                        lot.high_water = bar_hi_dec
                    retrace_pct = (
                        pcfg.runner_trail_retrace_sigma_mult * sd_slow
                        if sd_slow is not None
                        else pcfg.runner_trail_retrace_pct
                    )
                    if pcfg.runner_trail_atr_mult > 0.0 and self.last_atr and float(lot.high_water) > 0.0:
                        retrace_pct = max(
                            retrace_pct,
                            pcfg.runner_trail_atr_mult * float(self.last_atr) / float(lot.high_water),
                        )
                    trail_trigger = lot.high_water * (Decimal("1") - to_decimal(retrace_pct))
                    hit_cap = (
                        pcfg.runner_trail_max_gain_pct is not None
                        and price_dec >= lot.entry_price * (Decimal("1") + to_decimal(pcfg.runner_trail_max_gain_pct))
                    )
                    hit_bear_exit = (
                        pcfg.runner_trail_bear_exit_gain_pct is not None
                        and in_bear_trend
                        and price_dec >= lot.entry_price * (Decimal("1") + to_decimal(pcfg.runner_trail_bear_exit_gain_pct))
                    )
                    if price_dec <= trail_trigger or hit_cap or hit_bear_exit or price_dec < floor_px:
                        reason = (
                            "max_gain"
                            if hit_cap
                            else ("bear_exit" if hit_bear_exit else ("floor" if price_dec < floor_px else "trail_retrace"))
                        )
                        lot.tp_state = TPState.ACTIVE
                        lot.sell_price = max(floor_px, quantize_up(price_dec * sell_off, tick))
                        lot.high_water = None
                        lot.wait_started_ts = None
                        self._tp_state_version += 1
                        self._event(
                            ts,
                            "runner_trail_active",
                            {"lot_id": lot.lot_id, "sell_price": str(lot.sell_price), "reason": reason},
                        )
                elif lot.tp_state is TPState.ACTIVE and lot.sell_price is not None:
                    # 仍处于利润区但尚未成交时，按最小改单阈值温和下移 Maker 卖价，防止挂单高悬错失落袋
                    cand = max(floor_px, quantize_up(price_dec * sell_off, tick))
                    if cand < lot.sell_price and float((lot.sell_price - cand) / lot.sell_price) >= 0.002:
                        lot.sell_price = cand
                        self._tp_state_version += 1
                continue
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
                if atr_dec is None:
                    atr_dec = to_decimal(float(self.last_atr or 0.0))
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
                if profit_cfg.asymmetric_tp_enabled and self.trend_ema.value is not None:
                    if float(fill.price) >= float(self.trend_ema.value):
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
            if (
                profit_cfg.deep_entry_tp_g > 0
                and fill.level is not None
                and fill.level in self._deep_entry_levels
            ):
                deep_g = to_decimal(profit_cfg.deep_entry_tp_g)
                if deep_g > g_rate:
                    g_rate = deep_g
                    self._event(
                        fill.ts,
                        "deep_entry_tp_lot",
                        {"lot_level": fill.level, "g_rate": str(g_rate), "entry_price": str(fill.price)},
                    )
            is_runner = False
            if (
                profit_cfg.runner_enabled
                and fill.level is not None
                and fill.price > 0
                and self.anchor_price is not None
                and self.anchor_price > 0
            ):
                in_bull = (
                    self.trend_ema.value is not None
                    and float(fill.price) >= float(self.trend_ema.value)
                )
                eff_mod = (
                    profit_cfg.runner_bull_level_mod
                    if (in_bull and profit_cfg.runner_bull_level_mod is not None)
                    else profit_cfg.runner_level_mod
                )
                sd_slow = self.last_sigma_daily_slow if (profit_cfg.runner_vol_scaled and self.last_sigma_daily_slow) else None
                base_min_drop = (
                    profit_cfg.runner_min_drop_sigma_mult * sd_slow
                    if sd_slow is not None
                    else profit_cfg.runner_min_drop_pct
                )
                eff_min_drop = (
                    profit_cfg.runner_bull_min_drop_pct
                    if (in_bull and profit_cfg.runner_bull_min_drop_pct is not None)
                    else base_min_drop
                )
                eff_runner_cap = (
                    profit_cfg.runner_bear_max_budget_frac
                    if (not in_bull and self.trend_ema.value is not None and profit_cfg.runner_bear_max_budget_frac is not None)
                    else profit_cfg.runner_max_budget_frac
                )
                drop_from_anchor = float((self.anchor_price - fill.price) / self.anchor_price)
                if eff_mod > 0 and fill.level % eff_mod == 0 and drop_from_anchor >= eff_min_drop and eff_runner_cap > 0.0:
                    open_runners = [l for l in self.ledger.open_lots() if l.is_runner]
                    runner_notional = sum((l.remaining_qty * l.entry_price for l in open_runners), Decimal("0"))
                    budget = self._equity * to_decimal(self.config.grid.w_grid_max)
                    max_runner_notional = budget * to_decimal(eff_runner_cap)
                    if runner_notional + fill.price * fill.qty <= max_runner_notional:
                        is_runner = True
                        if profit_cfg.runner_trail_enabled:
                            act_pct = (
                                profit_cfg.runner_trail_activate_sigma_mult * sd_slow
                                if sd_slow is not None
                                else profit_cfg.runner_trail_activate_pct
                            )
                            runner_g = to_decimal(act_pct)
                        elif profit_cfg.runner_target_mode == "anchor_plus_ladder":
                            step_idx = len(open_runners)
                            above_pct = min(
                                profit_cfg.runner_tp_max_above_anchor_pct,
                                profit_cfg.runner_tp_base_pct + step_idx * profit_cfg.runner_tp_step_pct,
                            )
                            desired_exit = self.anchor_price * (Decimal("1") + to_decimal(above_pct))
                            runner_g = (desired_exit - fill.price) / fill.price
                        else:
                            gain_pct = (
                                profit_cfg.runner_gain_sigma_mult * sd_slow
                                if sd_slow is not None
                                else profit_cfg.runner_gain_pct
                            )
                            runner_g = to_decimal(gain_pct)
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
                                "trail": profit_cfg.runner_trail_enabled,
                            },
                        )

            existing = self.ledger._order_to_lot.get(fill.order_id or fill.client_order_id)
            lot = self.ledger.add_entry_fill(
                fill,
                g_rate,
                is_runner=is_runner,
                anchor_epoch=self._anchor_epoch,
            )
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
            ecfg = self.config.execution
            if ecfg.max_net_buy_per_15m > 0 or ecfg.max_net_buy_per_1h > 0:
                self._inv_flow_events.append((fill.ts, 1))
                self._update_entry_rate_limit(fill.ts)
            self.vip.record_fill(fill.ts, fill.price * fill.qty, fill.fee)
            if not self.config.sell_delay.enabled and not (lot.is_runner and profit_cfg.runner_trail_enabled):
                # 不延迟卖出：成交后立刻挂目标价卖单（post-only，卖价不低于成交价）
                lot.tp_state = TPState.ACTIVE
                lot.sell_price = max(lot.target_price, quantize_up(fill.price, tick))
                self._event(
                    fill.ts,
                    "tp_active",
                    {"lot_id": lot.lot_id, "sell_price": str(lot.sell_price), "reason": "immediate_tp"},
                )
            if self.config.grid.anchor_policy == "fill_anchor":
                self.anchor_price = self._cap_anchor(fill.price)
                self._event(fill.ts, "anchor_fill", {"anchor": str(self.anchor_price), "lot_id": lot.lot_id})
            self._tp_state_version += 1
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
                client_order_id=fill.client_order_id,
                order_id=fill.order_id,
            )
            delta_realized = lot.realized_pnl - prev_realized
            if self.config.profit.profit_shave_enabled:
                if delta_realized > 0:
                    pool_frac = self.config.profit.profit_shave_pool_frac
                    if (
                        self.config.profit.detached_shave_pool_boost_mult > 1.0
                        and any(l.is_detached for l in self.ledger.open_lots())
                    ):
                        pool_frac = min(1.0, pool_frac * self.config.profit.detached_shave_pool_boost_mult)
                    self._shave_pool += delta_realized * to_decimal(pool_frac)
                elif delta_realized < 0:
                    self._shave_pool = max(Decimal("0"), self._shave_pool + delta_realized)
            self._recent_fill_ts.append(fill.ts)
            self.vip.record_fill(fill.ts, fill.price * fill.qty, fill.fee)
            ecfg = self.config.execution
            if ecfg.max_net_buy_per_15m > 0 or ecfg.max_net_buy_per_1h > 0:
                self._inv_flow_events.append((fill.ts, -1))
                self._update_entry_rate_limit(fill.ts)
            if fill.lot_id in self._derisk_lot_prices:
                self._derisk_lot_prices.pop(fill.lot_id, None)
                self._last_derisk_fill_ts = fill.ts
                self._event(
                    fill.ts,
                    "derisk_lot_trimmed",
                    {"lot_id": lot.lot_id, "exit_price": str(fill.price), "realized_pnl": str(delta_realized)},
                )
            if lot.remaining_qty > 0 and lot.lot_id in self._lot_funding:
                self._lot_funding[lot.lot_id] *= lot.remaining_qty / (lot.remaining_qty + fill.qty)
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
            self._tp_state_version += 1
            return lot

        raise ValueError("unsupported fill")

    def restore_fill_window(self, rows: list[tuple[datetime, str]], now: datetime) -> None:
        self._recent_fill_ts = deque(ts for ts, _ in rows)
        self._recent_entry_ts = deque(ts for ts, side in rows if side == "BUY")
        self._inv_flow_events = deque((ts, 1 if side == "BUY" else -1) for ts, side in rows)
        self._update_entry_rate_limit(now)

    def allocate_funding(self, cost: Decimal, balances: dict[str, Decimal]) -> None:
        """Use quantities at settlement, even if income is received after a partial exit."""
        total = sum(balances.values(), Decimal("0"))
        if total <= 0:
            return
        for lid, qty in balances.items():
            lot = self.ledger.lots.get(lid)
            if lot is not None and lot.remaining_qty > 0:
                share = cost * min(qty, lot.remaining_qty) / total
                self._lot_funding[lid] = self._lot_funding.get(lid, Decimal("0")) + share
        self._tp_state_version += 1

    def on_funding(self, ts: datetime, rate: Decimal | float, mark_price: Decimal) -> Decimal:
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
        self._tp_state_version += 1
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
        if account.equity > self._peak_equity:
            self._peak_equity = account.equity
        self._position_qty = account.position_qty
        self._avg_entry_price = account.avg_entry_price
        self._open_buy_qty = account.open_buy_qty
        self._open_buy_notional = account.open_buy_notional

        mark_f = float(self.last_close or account.mark_price)
        if self.config.grid.bear_guard_enabled and mark_f > 0.0:
            self._bear_guard_severity = self._compute_bear_guard_severity(mark_f)
        else:
            self._bear_guard_severity = 0.0

        pcfg = self.config.profit
        if pcfg.derisk_enabled and mark_f > 0.0:
            inv_u = self._inventory_utilization(self.last_close or account.mark_price)
            bear_d = self._current_derisk_bear_dev(mark_f)
            port_dd = self._current_port_dd()
            dd_trig, bear_trig, min_bear, _ = self._effective_derisk_thresholds()
            eval_ts = ts or self._last_eval_ts or datetime.utcnow()
            if self._derisk_last_eval_ts is not None:
                dt_h = max(0.0, min(1.0, (eval_ts - self._derisk_last_eval_ts).total_seconds() / 3600.0))
            else:
                dt_h = 0.0
            self._derisk_last_eval_ts = eval_ts
            if bear_d >= min_bear:
                cap_h = max(pcfg.derisk_confirm_hours * 1.5, 48.0)
                self._derisk_bear_hours = min(cap_h, self._derisk_bear_hours + dt_h)
            else:
                self._derisk_bear_hours = max(0.0, self._derisk_bear_hours - 2.0 * dt_h)

            if not self._derisk_active:
                trig = (
                    port_dd >= dd_trig
                    or (inv_u >= pcfg.derisk_high_inv_trigger and bear_d >= bear_trig)
                )
                if (
                    trig
                    and bear_d >= min_bear
                    and inv_u > pcfg.derisk_target_inv_util
                    and self._derisk_bear_hours >= pcfg.derisk_confirm_hours
                ):
                    self._derisk_active = True
                    self._event(
                        eval_ts,
                        "derisk_enter",
                        {
                            "port_dd": round(port_dd, 4),
                            "inv_util": round(inv_u, 4),
                            "bear_dev": round(bear_d, 4),
                            "bear_h": round(self._derisk_bear_hours, 2),
                            "dd_trig": round(dd_trig, 4),
                            "min_bear": round(min_bear, 4),
                        },
                    )
            else:
                if inv_u <= pcfg.derisk_target_inv_util or bear_d < min_bear * 0.5:
                    self._derisk_active = False
                    self._derisk_lot_prices.clear()
                    self._event(
                        eval_ts,
                        "derisk_exit",
                        {"port_dd": round(port_dd, 4), "inv_util": round(inv_u, 4), "bear_dev": round(bear_d, 4)},
                    )
        else:
            self._derisk_active = False
            self._derisk_bear_hours = 0.0
            self._derisk_last_eval_ts = None
            if self._derisk_lot_prices:
                self._derisk_lot_prices.clear()

        grid_bottom = Decimal("0")
        gcfg = self.config.grid
        if self.anchor_price is not None:
            gbdd = gcfg.grid_bottom_drawdown
            if gbdd is not None and gbdd > 0:
                if gbdd != self._gbdd_f:
                    self._gbdd_f = gbdd
                    self._gbdd_d = to_decimal(gbdd)
                grid_bottom = self.anchor_price * (Decimal("1") - self._gbdd_d)
            elif self.delta is not None:
                foff = gcfg.first_level_offset_pct
                if foff > 0:
                    if foff != self._foff_f:
                        self._foff_f = foff
                        self._foff_d = to_decimal(foff)
                    first_gap = max(self.delta, self.anchor_price * self._foff_d)
                else:
                    first_gap = self.delta
                grid_bottom = self.anchor_price - first_gap - self.delta * max(0, gcfg.max_levels - 1)
        da_key = (self.last_atr, self._tf_minutes)
        if da_key != self._daily_atr_key:
            self._daily_atr_key = da_key
            self._daily_atr_d = to_decimal(float(self.last_atr or 0.0) * math.sqrt(self.bars_per_day))
        daily_atr = self._daily_atr_d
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

        gcfg = self.config.grid
        ecfg = self.config.execution
        pcfg = self.config.profit
        recomputed = False

        self.anchor_price = self._cap_anchor(self.anchor_price)
        # ---------------- Entry side (exact interval cache) ----------------
        if self.risk_state in (RiskState.NORMAL, RiskState.WARNING) and self.last_ref_price is not None:
            buy_factor = self.last_risk_eval.buy_factor if self.last_risk_eval else 1.0
            detach_throttle_factor = 1.0
            if gcfg.detach_pool_enabled and gcfg.detach_pool_throttle_util > 0:
                budget_ref = self._equity * self._w_grid_max_dec()
                if budget_ref > 0:
                    detached_notional = sum(
                        (l.remaining_qty * l.entry_price for l in self.ledger.open_lots() if l.is_detached),
                        Decimal("0"),
                    )
                    if float(detached_notional / budget_ref) > gcfg.detach_pool_throttle_util:
                        detach_throttle_factor = gcfg.detach_pool_throttle_mult
            eff_buy_factor = buy_factor * detach_throttle_factor
            low_inv_boost_on = gcfg.low_inv_boost_max_util > 0.0 and gcfg.low_inv_boost_mult > 1.0
            need_inv = gcfg.inventory_decay or ecfg.skew_enabled or gcfg.bear_guard_enabled or low_inv_boost_on
            inv_util = self._inventory_utilization(self.last_ref_price) if need_inv else 0.0
            if gcfg.bear_guard_enabled and self._bear_guard_severity > 0.0:
                bg_scale = 1.0 - self._bear_guard_severity * (1.0 - gcfg.bear_guard_min_buy_factor)
                eff_buy_factor *= bg_scale
                if inv_util >= gcfg.bear_guard_soft_inv_cap:
                    eff_buy_factor *= gcfg.bear_guard_cap_buy_factor
            if self._derisk_active:
                eff_buy_factor = min(eff_buy_factor, pcfg.derisk_entry_buy_factor)
            sizing_delta = (
                max(self.delta_base, self.delta_min)
                if (gcfg.sizing_uses_base_delta and self.delta_base > 0)
                else self.delta
            )
            if gcfg.budget_uses_realized_equity:
                realized_eq = self.config.initial_equity + self.ledger.realized_pnl - self.ledger.cash_costs
                sizing_eq = max(self._equity, realized_eq)
            else:
                sizing_eq = self._equity

            eff_ceiling = self.last_ref_price
            if gcfg.post_only_use_market_price and self.last_close is not None and self.last_close > 0:
                eff_ceiling = min(self.last_ref_price, self.last_close)

            use_weighted_cfg = (
                gcfg.fixed_qty is None
                and (
                    gcfg.cumulative_quantization
                    or gcfg.level_weight_factor != 1.0
                    or (gcfg.near_field_levels > 0 and gcfg.near_field_weight_mult != 1.0)
                )
            )
            key_ref_price = (
                None
                if (use_weighted_cfg and gcfg.budget_uses_realized_equity and not ecfg.skew_enabled)
                else self.last_ref_price
            )
            rate_limited = self._update_entry_rate_limit(self._last_eval_ts)
            struct_entry_key = (
                self.warmup_ready,
                self.anchor_price,
                self._anchor_epoch,
                self.delta,
                sizing_delta,
                self.risk_state,
                eff_buy_factor,
                gcfg.epoch_slot_isolation,
                gcfg.detach_pool_enabled,
                self.current_regime,
                key_ref_price,
                self.effective_stress_drawdown,
                self._guard_active,
                rate_limited,
                self._rearm_allowance,
                self.ledger._version,
                self.ledger._open_qty,
                gcfg.post_only_use_market_price,
                gcfg.w_grid_max,
                gcfg.level_weight_factor,
                gcfg.level_spacing_growth,
                gcfg.max_levels,
                gcfg.first_level_offset_pct,
                gcfg.grid_bottom_drawdown,
                gcfg.inventory_decay,
                gcfg.beta,
                gcfg.low_inv_boost_max_util,
                gcfg.low_inv_boost_mult,
                gcfg.low_inv_boost_taper,
                gcfg.budget_uses_realized_equity,
                gcfg.max_single_order_notional_frac,
                gcfg.cumulative_quantization,
                gcfg.min_order_notional_floor,
                gcfg.near_field_levels,
                gcfg.near_field_weight_mult,
                ecfg.max_active_entries,
                ecfg.entry_min_gap_pct,
                ecfg.entry_near_count,
                ecfg.skew_enabled,
                pcfg.runner_ignore_in_dedup,
            )
            max_below, min_above = self._entry_cache_bounds
            entry_hit = False
            if (
                struct_entry_key == self._entry_cache_key
                and (max_below is None or eff_ceiling > max_below)
                and (min_above is None or eff_ceiling <= min_above)
            ):
                ref_same = self.last_ref_price == self._entry_cache_ref_price
                if ref_same and sizing_eq == self._entry_cache_sizing_eq and inv_util == self._entry_cache_inv_util:
                    entry_hit = True
                elif (
                    not ecfg.skew_enabled
                    and self._entry_cache_s_guard
                    and self._entry_cache_s_guard.get("valid")
                    and self.last_ref_price > 0
                ):
                    sg = self._entry_cache_s_guard
                    if ref_same:
                        w_norm_new = sg["w_norm"]
                    else:
                        r_f = float(sizing_delta / self.last_ref_price)
                        d_f = sg["eff_d"]
                        growth_f = gcfg.level_spacing_growth
                        if r_f > 0.0 and d_f > 0.0:
                            if growth_f > 0.0:
                                n_eff_w = max(1.0, math.log1p(d_f * growth_f / r_f) / math.log1p(growth_f))
                            else:
                                n_eff_w = max(1.0, d_f / r_f)
                        else:
                            n_eff_w = 1.0
                        m_cov = max(1, min(gcfg.max_levels, int(math.ceil(n_eff_w))))
                        frac_last = max(0.0, min(1.0, n_eff_w - (m_cov - 1)))
                        if frac_last <= 0.0:
                            frac_last = 1.0
                        rw = sg["raw_weights"]
                        w_norm_new = sum(rw[: m_cov - 1]) + frac_last * rw[m_cov - 1]
                        if w_norm_new <= 0.0:
                            w_norm_new = 1.0
                    budget_new = sizing_eq * self._w_grid_max_dec()
                    if gcfg.inventory_decay and inv_util > 0.0:
                        inv_c = 1.0 if inv_util > 1.0 else inv_util
                        inv_fac_f = max(0.0, 1.0 - inv_c ** gcfg.beta)
                    else:
                        inv_fac_f = 1.0
                    low_inv_boost_f = 1.0
                    if (
                        gcfg.low_inv_boost_max_util > 0.0
                        and gcfg.low_inv_boost_mult > 1.0
                        and inv_util < gcfg.low_inv_boost_max_util
                    ):
                        if gcfg.low_inv_boost_taper:
                            low_inv_boost_f = 1.0 + (gcfg.low_inv_boost_mult - 1.0) * (
                                1.0 - inv_util / gcfg.low_inv_boost_max_util
                            )
                        else:
                            low_inv_boost_f = gcfg.low_inv_boost_mult
                    buy_scale_f = (
                        inv_fac_f
                        * low_inv_boost_f
                        * max(0.0, self.regime_engine.buy_factor(self.current_regime))
                        * max(0.0, eff_buy_factor)
                    )
                    budget_new_f = float(budget_new)
                    s_new = budget_new_f * buy_scale_f / w_norm_new
                    m_new = budget_new_f * float(gcfg.max_single_order_notional_frac)
                    if (
                        sg["s_lo"] < s_new < sg["s_hi"]
                        and sg["w_max"] * s_new < m_new * (1.0 - 1e-7)
                    ):
                        rem_new = max(Decimal("0"), budget_new - sg["pos_notional"])
                        if (
                            rem_new > 0
                            and rem_new >= sg["used"]
                            and (sg["break_total"] is None or rem_new < sg["break_total"])
                        ):
                            entry_hit = True
            if entry_hit:
                entry_intents = self._entry_cache_intents
            else:
                recomputed = True
                if rate_limited or (self._guard_active and not ecfg.guard_keep_deep_entries):
                    self._entry_slots.clear()
                    self._deep_entry_levels.clear()
                    entry_intents = []
                    self._entry_cache_bounds[:] = [None, None]
                    self._entry_cache_s_guard = None
                else:
                    open_lots = self.ledger.open_lots()
                    if gcfg.epoch_slot_isolation or gcfg.detach_pool_enabled:
                        occupied = {
                            lot.level
                            for lot in open_lots
                            if lot.level is not None
                            and not lot.is_detached
                            and lot.anchor_epoch == self._anchor_epoch
                        }
                    else:
                        occupied = {lot.level for lot in open_lots if lot.level is not None}
                    lot_prices = [
                        lot.entry_price
                        for lot in open_lots
                        if not (pcfg.runner_ignore_in_dedup and lot.is_runner)
                    ]
                    pos_cost = (
                        sum((l.remaining_qty * l.entry_price for l in open_lots), Decimal("0"))
                        if gcfg.budget_uses_realized_equity
                        else None
                    )
                    bounds: list[Decimal | None] = [None, None]
                    s_guard: dict = {}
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
                        risk_buy_factor=eff_buy_factor,
                        config=gcfg,
                        instrument=self.config.instrument,
                        occupied_levels=occupied,
                        open_lot_prices=lot_prices,
                        sizing_delta=sizing_delta,
                        market_price=self.last_close,
                        stress_drawdown_override=self.effective_stress_drawdown,
                        position_cost=pos_cost,
                        _cache=self._grid_cache,
                        _out_bounds=bounds,
                        _out_s_guard=s_guard if not ecfg.skew_enabled else None,
                    )
                    all_levels = sorted(grid.levels, key=lambda l: l.level)
                    eff_max_entries = ecfg.max_active_entries
                    if ecfg.skew_enabled:
                        span = max(1e-9, ecfg.skew_full_util - ecfg.skew_start_util)
                        frac = max(0.0, min(1.0, (inv_util - ecfg.skew_start_util) / span))
                        skip = int(round(ecfg.skew_max_skip_levels * frac))
                        if skip > 0:
                            all_levels = all_levels[skip:]
                        if eff_max_entries is not None:
                            factor = 1.0 - (1.0 - ecfg.skew_min_entry_factor) * frac
                            eff_max_entries = max(1, int(round(eff_max_entries * factor)))
                    entry_levels = self._select_entry_levels(all_levels, eff_max_entries)
                    if self._guard_active and ecfg.guard_keep_deep_entries:
                        # 急跌保护中仅保留深单接针，暂停浅单追跌
                        entry_levels = [lvl for lvl in entry_levels if lvl.level in self._deep_entry_levels]
                    if self._rearm_allowance is not None and not (self._guard_active and ecfg.guard_keep_deep_entries):
                        entry_levels = entry_levels[: max(0, self._rearm_allowance)]
                    if eff_max_entries is not None:
                        entry_levels = entry_levels[: max(0, eff_max_entries)]
                    self._entry_slots = {lvl.level for lvl in entry_levels}
                    entry_intents = [
                        OrderIntent(
                            kind=OrderKind.ENTRY,
                            side=Side.BUY,
                            price=lvl.price,
                            qty=lvl.qty,
                            level=lvl.level,
                            entry_spacing=lvl.spacing,
                        )
                        for lvl in entry_levels
                    ]
                    self._entry_cache_bounds[:] = bounds
                    self._entry_cache_s_guard = s_guard if s_guard.get("valid") else None
                self._entry_cache_key = struct_entry_key
                self._entry_cache_ref_price = self.last_ref_price
                self._entry_cache_sizing_eq = sizing_eq
                self._entry_cache_inv_util = inv_util
                self._entry_cache_intents = entry_intents
        else:
            entry_key = ("inactive", self.risk_state, self.last_ref_price)
            if self._entry_cache_key != entry_key:
                recomputed = True
                self._entry_cache_key = entry_key
                self._entry_cache_bounds[:] = [None, None]
                self._entry_cache_intents = []
            entry_intents = []

        # ---------------- Exit side (exact interval & time cache) ----------------
        if not self.ledger._open_ids:
            if self._tp_slots:
                self._tp_slots.clear()
            if self._exit_cache_key != "empty":
                recomputed = True
                self._exit_cache_key = "empty"
                self._exit_cache_any_floored = False
                self._exit_cache_min_raw_px = None
                self._exit_cache_next_age_ts = None
                self._exit_cache_intents = []
            if recomputed and (entry_intents != self._last_entry_intents or self._last_exit_intents):
                self._last_entry_intents = entry_intents
                self._last_exit_intents = []
                self._intents_version += 1
            return list(entry_intents)

        tick = self.config.instrument.tick_size
        market_floor = quantize_up(self.last_close, tick) if self.last_close is not None else None
        now_ts = self._last_eval_ts
        shave_possible = (
            pcfg.profit_shave_enabled
            and self._shave_pool > 0
            and now_ts is not None
            and self.current_regime is not Regime.UP_TREND
            and (
                not pcfg.profit_shave_detached_only
                or any(self.ledger.lots[lid].is_detached for lid in self.ledger._open_ids)
            )
        )
        derisk_cd_ok = (
            self._derisk_active
            and now_ts is not None
            and (
                pcfg.derisk_cooldown_minutes <= 0
                or self._last_derisk_fill_ts is None
                or (now_ts - self._last_derisk_fill_ts) >= timedelta(minutes=pcfg.derisk_cooldown_minutes)
            )
        )
        exit_inv = (
            self._inventory_utilization(self.last_ref_price or self.last_close or Decimal("0"))
            if pcfg.basket_recycle_mode != "off"
            else 0.0
        )
        exit_key = (
            self.ledger._version,
            self._tp_state_version,
            self.current_regime,
            exit_inv,
            shave_possible,
            derisk_cd_ok,
            pcfg.age_decay_tp_enabled,
            pcfg.age_decay_apply_to_runners,
            pcfg.age_decay_start_hours,
            pcfg.age_decay_span_hours,
            pcfg.age_decay_floor_g,
            pcfg.detached_age_decay_enabled,
            pcfg.detached_age_decay_start_hours,
            pcfg.detached_age_decay_span_hours,
            pcfg.detached_age_decay_floor_g,
            pcfg.profit_shave_detached_only,
            pcfg.accrue_funding_to_lot_tp,
            pcfg.basket_recycle_mode,
            ecfg.max_active_tp,
            ecfg.tp_min_gap_pct,
            ecfg.tp_near_count,
            ecfg.tp_priority,
            ecfg.tp_aggregate_enabled,
        )
        if not shave_possible and not derisk_cd_ok:
            exit_hit = (
                exit_key == self._exit_cache_key
                and not self._exit_cache_any_floored
                and (
                    market_floor is None
                    or self._exit_cache_min_raw_px is None
                    or market_floor <= self._exit_cache_min_raw_px
                )
                and (
                    (not pcfg.age_decay_tp_enabled and not pcfg.detached_age_decay_enabled)
                    or self._exit_cache_next_age_ts is None
                    or (now_ts is not None and now_ts < self._exit_cache_next_age_ts)
                )
            )
            if exit_hit:
                if recomputed and (entry_intents != self._last_entry_intents or self._exit_cache_intents != self._last_exit_intents):
                    self._last_entry_intents = entry_intents
                    self._last_exit_intents = self._exit_cache_intents
                    self._intents_version += 1
                return entry_intents + self._exit_cache_intents

        recomputed = True
        all_open_lots = self.ledger.open_lots()
        derisk_overrides: dict[str, Decimal] = {}
        if derisk_cd_ok:
            ref_cmp = self.last_close or self.last_ref_price
            if ref_cmp is not None and ref_cmp > 0:
                _, _, _, eff_min_lot_drop = self._effective_derisk_thresholds()
                dr_cands = [
                    l
                    for l in all_open_lots
                    if l.remaining_qty > 0
                    and (pcfg.derisk_include_runners or not l.is_runner)
                    and l.entry_price > ref_cmp
                    and float((l.entry_price - ref_cmp) / l.entry_price) >= eff_min_lot_drop
                ]
                dr_cands.sort(key=lambda l: (-l.entry_price, l.entry_time, l.lot_id))
                chosen = dr_cands[: pcfg.derisk_max_lots_per_step]
                chosen_ids = {l.lot_id for l in chosen}
                # 清理不再被选中的历史粘性价
                for stale_id in list(self._derisk_lot_prices):
                    if stale_id not in chosen_ids:
                        self._derisk_lot_prices.pop(stale_id, None)
                bounce_px = quantize_up(
                    ref_cmp * (Decimal("1") + to_decimal(pcfg.derisk_bounce_buffer_pct)),
                    tick,
                )
                for lot in chosen:
                    prev_px = self._derisk_lot_prices.get(lot.lot_id)
                    if prev_px is None:
                        ask_px = bounce_px
                    elif market_floor is not None and prev_px < market_floor:
                        ask_px = max(bounce_px, market_floor)
                    elif bounce_px < prev_px and float((prev_px - bounce_px) / prev_px) >= pcfg.derisk_reprice_min_pct:
                        ask_px = bounce_px
                    else:
                        ask_px = prev_px
                    # 不高于原本正常止盈价
                    orig_px = lot.sell_price or lot.target_price
                    if orig_px > 0 and ask_px > orig_px:
                        ask_px = orig_px
                    self._derisk_lot_prices[lot.lot_id] = ask_px
                    derisk_overrides[lot.lot_id] = ask_px
        elif self._derisk_lot_prices:
            self._derisk_lot_prices.clear()

        open_active = [
            lot
            for lot in all_open_lots
            if lot.remaining_qty > 0
            and (
                (lot.tp_state is TPState.ACTIVE and lot.sell_price is not None)
                or lot.lot_id in derisk_overrides
            )
        ]
        shave_lot_id: str | None = None
        shave_sell_px: Decimal | None = None
        if shave_possible:
            if pcfg.profit_shave_detached_only:
                shave_pool_candidates = [l for l in open_active if l.is_detached]
            else:
                shave_pool_candidates = [l for l in open_active if not l.is_runner]
            if shave_pool_candidates:
                top_lot = max(shave_pool_candidates, key=lambda l: (l.entry_price, l.lot_id))
                ref_cmp = self.last_close or self.last_ref_price or top_lot.entry_price
                age_h = (now_ts - top_lot.entry_time).total_seconds() / 3600.0
                drop_pct = float((top_lot.entry_price - ref_cmp) / top_lot.entry_price) if top_lot.entry_price > 0 else 0.0
                min_age_ok = pcfg.profit_shave_detached_only or (age_h >= pcfg.profit_shave_min_age_hours)
                if min_age_ok and drop_pct >= pcfg.profit_shave_min_drop_pct:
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
        any_floored = False
        min_raw_px: Decimal | None = None
        next_age_ts: datetime | None = None
        age_start_h = pcfg.age_decay_start_hours
        age_start_next_step = math.floor(age_start_h) + 1
        det_age_start_h = pcfg.detached_age_decay_start_hours
        det_age_start_next_step = math.floor(det_age_start_h) + 1
        for lot in open_active:
            if lot.lot_id in derisk_overrides:
                price = derisk_overrides[lot.lot_id]
                if min_raw_px is None or price < min_raw_px:
                    min_raw_px = price
                if market_floor is not None and price < market_floor:
                    price = market_floor
                    any_floored = True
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
                continue
            price = lot.sell_price
            assert price is not None
            fund_acc = (
                max(Decimal("0"), self._lot_funding.get(lot.lot_id, Decimal("0")))
                if pcfg.accrue_funding_to_lot_tp
                else Decimal("0")
            )
            use_det_decay = (
                lot.is_detached
                and pcfg.detached_age_decay_enabled
                and now_ts is not None
                and lot.lot_id != shave_lot_id
            )
            use_std_decay = (
                not use_det_decay
                and pcfg.age_decay_tp_enabled
                and (not lot.is_runner or pcfg.age_decay_apply_to_runners)
                and now_ts is not None
                and lot.lot_id != shave_lot_id
            )
            if use_det_decay or use_std_decay:
                eff_start_h = det_age_start_h if use_det_decay else age_start_h
                eff_next_step = det_age_start_next_step if use_det_decay else age_start_next_step
                eff_span = max(1.0, pcfg.detached_age_decay_span_hours if use_det_decay else pcfg.age_decay_span_hours)
                eff_floor_g = pcfg.detached_age_decay_floor_g if use_det_decay else pcfg.age_decay_floor_g
                age_h_step = math.floor((now_ts - lot.entry_time).total_seconds() / 3600.0)
                if age_h_step > eff_start_h:
                    lot_next_ts = lot.entry_time + timedelta(hours=age_h_step + 1)
                    alpha = min(1.0, (age_h_step - eff_start_h) / eff_span)
                    g0 = float(lot.target_profit_rate)
                    if g0 > eff_floor_g:
                        g_eff = to_decimal(max(eff_floor_g, g0 - alpha * (g0 - eff_floor_g)))
                        decayed_profit = lot.entry_price * lot.remaining_qty * g_eff
                        price = quantize_up(
                            (lot.entry_price * lot.remaining_qty + lot.entry_fee + fund_acc + decayed_profit)
                            / lot.remaining_qty,
                            tick,
                        )
                    elif fund_acc > 0:
                        price = quantize_up(price + fund_acc / lot.remaining_qty, tick)
                else:
                    lot_next_ts = lot.entry_time + timedelta(hours=eff_next_step)
                    if fund_acc > 0:
                        price = quantize_up(price + fund_acc / lot.remaining_qty, tick)
                if next_age_ts is None or lot_next_ts < next_age_ts:
                    next_age_ts = lot_next_ts
            elif lot.lot_id == shave_lot_id and shave_sell_px is not None:
                price = shave_sell_px
            elif fund_acc > 0:
                price = quantize_up(price + fund_acc / lot.remaining_qty, tick)

            if min_raw_px is None or price < min_raw_px:
                min_raw_px = price
            # post-only：新挂出的卖单不能低于当前价；若被限速延迟挂单时价格已涨过目标，按当前价挂
            if market_floor is not None and price < market_floor:
                price = market_floor
                any_floored = True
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
        selected_input = self._apply_basket_recycle(candidates, market_floor, exclude_ids=set(derisk_overrides))
        selected = self._select_exit_slots(selected_input)
        if ecfg.tp_aggregate_enabled and len(selected) > 1:
            selected = self._aggregate_exits(selected)
        exit_intents = [intent for _, intent in selected]

        if not shave_possible and not derisk_cd_ok and pcfg.basket_recycle_mode == "off":
            self._exit_cache_key = exit_key
            self._exit_cache_any_floored = any_floored
            self._exit_cache_min_raw_px = min_raw_px
            self._exit_cache_next_age_ts = next_age_ts
            self._exit_cache_intents = exit_intents
        elif not shave_possible and not derisk_cd_ok:
            # basket_recycle 内部也可能受 market_floor 影响，保守检查 any_floored / min_raw_px
            self._exit_cache_key = exit_key
            self._exit_cache_any_floored = True
            self._exit_cache_min_raw_px = min_raw_px
            self._exit_cache_next_age_ts = next_age_ts
            self._exit_cache_intents = exit_intents
        else:
            self._exit_cache_key = None
            self._exit_cache_intents = []

        if recomputed and (entry_intents != self._last_entry_intents or exit_intents != self._last_exit_intents):
            self._last_entry_intents = entry_intents
            self._last_exit_intents = exit_intents
            self._intents_version += 1
        return entry_intents + exit_intents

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
        exclude_ids: set[str] | None = None,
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

        excl = exclude_ids or ()
        runner_pairs = [p for p in candidates if p[0].is_runner or p[0].lot_id in excl]
        normal_pairs = [p for p in candidates if not p[0].is_runner and p[0].lot_id not in excl]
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
        has_gap = gap > 0
        valid_levels = {lvl.level for lvl in levels}
        self._entry_slots = {lv for lv in self._entry_slots if lv in valid_levels}

        selected: list = list(levels[:near_k])
        selected_levels = {lvl.level for lvl in selected}
        selected_prices = [x.price for x in selected]

        # 保留粘性的远场档位（按档位从近到远；不满足间隔或超上限则放弃）
        for lvl in levels:
            if len(selected) >= max_n:
                break
            if lvl.level not in self._entry_slots or lvl.level in selected_levels:
                continue
            ok = True
            if has_gap:
                px = lvl.price
                for p in selected_prices:
                    hi = p if p >= px else px
                    if abs(p - px) < gap * hi:
                        ok = False
                        break
            if ok:
                selected.append(lvl)
                selected_levels.add(lvl.level)
                selected_prices.append(lvl.price)
        # 补满剩余槽位
        for lvl in levels:
            if len(selected) >= max_n:
                break
            if lvl.level in selected_levels:
                continue
            ok = True
            if has_gap:
                px = lvl.price
                for p in selected_prices:
                    hi = p if p >= px else px
                    if abs(p - px) < gap * hi:
                        ok = False
                        break
            if ok:
                selected.append(lvl)
                selected_levels.add(lvl.level)
                selected_prices.append(lvl.price)
        selected.sort(key=lambda l: l.level)
        near_levels = {lvl.level for lvl in levels[:near_k]}
        self._deep_entry_levels = {lvl.level for lvl in selected if lvl.level not in near_levels}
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
        has_gap = gap > 0
        by_price = sorted(candidates, key=lambda x: (x[1].price, x[0].lot_id))
        if cfg.tp_priority == "oldest":
            by_priority = sorted(candidates, key=lambda x: (x[0].entry_time, x[0].lot_id))
            near = by_priority[:near_k]
        elif cfg.tp_priority == "highest_cost":
            by_priority = sorted(candidates, key=lambda x: (-x[0].entry_price, x[0].lot_id))
            near = by_priority[:near_k]
        else:
            near = by_price[:near_k]
        selected: list[tuple[Lot, OrderIntent]] = list(near)
        selected_ids = {lot.lot_id for lot, _ in selected}
        selected_prices = [x[1].price for x in selected]
        valid_ids = {lot.lot_id for lot, _ in candidates}
        self._tp_slots = {lid: None for lid in self._tp_slots if lid in valid_ids}

        # 保留粘性槽位（按价格从低到高）
        for pair in by_price:
            lot, intent = pair
            if len(selected) >= max_n:
                break
            if lot.lot_id not in self._tp_slots or lot.lot_id in selected_ids:
                continue
            ok = True
            if has_gap:
                px = intent.price
                for p in selected_prices:
                    hi = p if p >= px else px
                    if abs(p - px) < gap * hi:
                        ok = False
                        break
            if ok:
                selected.append(pair)
                selected_ids.add(lot.lot_id)
                selected_prices.append(intent.price)
        # 补满剩余槽位（按价格从低到高）
        for pair in by_price:
            lot, intent = pair
            if len(selected) >= max_n:
                break
            if lot.lot_id in selected_ids:
                continue
            ok = True
            if has_gap:
                px = intent.price
                for p in selected_prices:
                    hi = p if p >= px else px
                    if abs(p - px) < gap * hi:
                        ok = False
                        break
            if ok:
                selected.append(pair)
                selected_ids.add(lot.lot_id)
                selected_prices.append(intent.price)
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
