"""V8 adaptive guard, trend-aware trailing runner, and Maker de-risking unit tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from apg.core.config import (
    APGConfig,
    GridConfig,
    IndicatorConfig,
    ProfitConfig,
    RegimeConfig,
    SellDelayConfig,
)
from apg.core.risk import AccountState
from apg.core.strategy import StrategyCore
from apg.core.types import Bar, Fill, OrderKind, Side, TPState


def _bar(ts: datetime, price: float, spread: float = 20.0) -> Bar:
    return Bar(ts=ts, open=price, high=price + spread, low=price - spread, close=price, volume=10.0)


def _warm_strategy(cfg: APGConfig, start_ts: datetime, price: float = 100000.0, n_bars: int = 120) -> StrategyCore:
    strat = StrategyCore(cfg)
    for i in range(n_bars):
        ts = start_ts + timedelta(minutes=5 * i)
        strat.on_indicator_bar(_bar(ts, price), ts_close=ts)
    assert strat.warmup_ready
    return strat


def test_v8_config_validators():
    with pytest.raises(ValidationError):
        APGConfig(
            grid=GridConfig(
                bear_guard_enabled=True,
                bear_guard_start_drop_pct=0.05,
                bear_guard_full_drop_pct=0.03,
            )
        )
    with pytest.raises(ValidationError):
        APGConfig(
            profit=ProfitConfig(
                runner_enabled=True,
                runner_max_budget_frac=0.20,
                runner_bear_max_budget_frac=0.25,
            )
        )
    with pytest.raises(ValidationError):
        APGConfig(
            profit=ProfitConfig(
                derisk_enabled=True,
                derisk_target_inv_util=1.2,
            )
        )


def test_v8_bear_guard_scales_buy_size_and_spacing_on_crash():
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    cfg = APGConfig(
        initial_equity=Decimal("6000"),
        regime=RegimeConfig(buy_factor_extreme=1.0, buy_factor_down=1.0, buy_factor_high_vol=1.0),
        grid=GridConfig(
            anchor_policy="ema_band_lower",
            anchor_down_while_holding=False,
            price_dedup_gap_frac=0.7,
            trend_ema_bars=288,
            w_grid_max=1.0,
            stress_drawdown=0.0875,
            bear_guard_enabled=True,
            bear_guard_start_drop_pct=0.02,
            bear_guard_full_drop_pct=0.08,
            bear_guard_min_buy_factor=0.30,
            bear_guard_max_spacing_mult=2.0,
        ),
        sell_delay=SellDelayConfig(enabled=False),
    )
    strat = _warm_strategy(cfg, t0, price=100000.0)
    assert strat._bear_guard_severity == 0.0
    delta_calm = strat.delta
    assert delta_calm is not None

    # Drop 9% below trend_ema -> severity reaches 1.0, spacing widens
    ts_crash = t0 + timedelta(minutes=5 * 121)
    strat.on_indicator_bar(_bar(ts_crash, 91000.0, spread=20.0), ts_close=ts_crash)
    assert strat._bear_guard_severity == 1.0
    assert strat.delta is not None and strat.delta > delta_calm


def test_v8_runner_trail_captures_rally_with_maker_exit():
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    cfg = APGConfig(
        initial_equity=Decimal("6000"),
        grid=GridConfig(
            anchor_policy="ema_band_lower",
            trend_ema_bars=288,
            w_grid_max=1.0,
            fixed_delta_pct=0.005,
        ),
        profit=ProfitConfig(
            runner_enabled=True,
            runner_min_drop_pct=0.01,
            runner_bull_min_drop_pct=0.0,
            runner_bull_level_mod=1,
            runner_max_budget_frac=0.25,
            runner_trail_enabled=True,
            runner_trail_activate_pct=0.015,
            runner_trail_retrace_pct=0.01,
            runner_trail_floor_gain_pct=0.005,
            runner_trail_sell_offset_pct=0.0002,
        ),
        sell_delay=SellDelayConfig(enabled=False),
    )
    strat = _warm_strategy(cfg, t0, price=100000.0, n_bars=80)
    # Rally so anchor_price > trend_ema, then fill below anchor_price and above trend_ema
    for i in range(1, 30):
        ts_up = t0 + timedelta(minutes=5 * (80 + i))
        strat.on_indicator_bar(_bar(ts_up, 102000.0), ts_close=ts_up)
    assert strat.anchor_price is not None and strat.trend_ema.value is not None
    fill_px = (strat.anchor_price - Decimal("100")).quantize(Decimal("0.1"))
    assert float(fill_px) >= float(strat.trend_ema.value)
    lot = strat.on_fill(
        Fill(
            ts=ts_up,
            order_id="r1",
            client_order_id="r1",
            side=Side.BUY,
            price=fill_px,
            qty=Decimal("0.01"),
            fee=Decimal("0"),
            kind=OrderKind.ENTRY,
            level=1,
            entry_spacing=Decimal("500"),
        )
    )
    assert lot is not None and lot.is_runner is True
    assert lot.tp_state is TPState.UNQUALIFIED
    assert lot.sell_price is None

    # Rally +2% -> arms trailing (WAIT_PULLBACK), no sell order yet
    t1 = ts_up + timedelta(minutes=1)
    p1 = float(fill_px) * 1.02
    strat.on_price(t1, p1, high=p1 + 100.0, low=p1 - 100.0)
    assert lot.tp_state is TPState.WAIT_PULLBACK

    # Rally further to +6% -> high_water advances, still WAIT_PULLBACK
    t2 = ts_up + timedelta(minutes=2)
    p2 = float(fill_px) * 1.06
    strat.on_price(t2, p2, high=p2 + 100.0, low=p2 - 100.0)
    assert lot.tp_state is TPState.WAIT_PULLBACK

    # Retrace >1% -> activates passive Maker sell slightly above close
    t3 = ts_up + timedelta(minutes=3)
    p3 = p2 * 0.988
    strat.on_price(t3, p3, high=p3 + 200.0, low=p3 - 50.0)
    assert lot.tp_state is TPState.ACTIVE
    assert lot.sell_price is not None and lot.sell_price > Decimal(str(round(p3, 1)))
    assert lot.sell_price > lot.entry_price * Decimal("1.04")


def test_v8_maker_derisk_trims_highest_cost_lot_and_respects_cooldown():
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    cfg = APGConfig(
        initial_equity=Decimal("6000"),
        grid=GridConfig(
            anchor_policy="ema_band_lower",
            trend_ema_bars=288,
            w_grid_max=1.0,
            fixed_delta_pct=0.005,
        ),
        profit=ProfitConfig(
            derisk_enabled=True,
            derisk_dd_trigger=0.03,
            derisk_min_bear_dev=0.015,
            derisk_target_inv_util=0.30,
            derisk_min_lot_drop_pct=0.02,
            derisk_bounce_buffer_pct=0.0015,
            derisk_cooldown_minutes=60,
            derisk_max_lots_per_step=1,
            derisk_entry_buy_factor=0.20,
        ),
        sell_delay=SellDelayConfig(enabled=False),
    )
    strat = _warm_strategy(cfg, t0, price=100000.0, n_bars=80)
    t_fill = t0 + timedelta(minutes=5 * 81)
    lot_hi = strat.on_fill(
        Fill(
            ts=t_fill,
            order_id="b1",
            client_order_id="b1",
            side=Side.BUY,
            price=Decimal("99500"),
            qty=Decimal("0.025"),
            fee=Decimal("0"),
            kind=OrderKind.ENTRY,
            level=1,
            entry_spacing=Decimal("500"),
        )
    )
    lot_lo = strat.on_fill(
        Fill(
            ts=t_fill + timedelta(minutes=5),
            order_id="b2",
            client_order_id="b2",
            side=Side.BUY,
            price=Decimal("96000"),
            qty=Decimal("0.025"),
            fee=Decimal("0"),
            kind=OrderKind.ENTRY,
            level=2,
            entry_spacing=Decimal("500"),
        )
    )
    assert lot_hi is not None and lot_lo is not None

    # Crash to 92000 -> ~8% below trend_ema, ~5% equity drawdown, inv_util ~80%
    t_crash = t_fill + timedelta(minutes=10)
    strat.on_price(t_crash, 92000.0, high=92100.0, low=91900.0)
    eq = Decimal("6000") + Decimal("0.025") * (Decimal("92000") - Decimal("99500")) + Decimal("0.025") * (Decimal("92000") - Decimal("96000"))
    acct = AccountState(
        equity=eq,
        available_margin=eq - Decimal("0.05") * Decimal("92000"),
        position_qty=Decimal("0.05"),
        avg_entry_price=Decimal("97750"),
        mark_price=Decimal("92000"),
        initial_equity=Decimal("6000"),
    )
    strat.evaluate_risk(acct, ts=t_crash)
    assert strat._derisk_active is True

    intents = strat.desired_intents()
    exits = {i.lot_id: i for i in intents if i.kind is OrderKind.EXIT}
    assert lot_hi.lot_id in exits
    # Highest-cost lot gets a passive Maker ask just above 92000 (not its original 99500+ target)
    assert Decimal("92000") < exits[lot_hi.lot_id].price < Decimal("92300")
    # Lower lot stays at its normal target price
    assert exits[lot_lo.lot_id].price > Decimal("96000")

    # Simulate fill of lot_hi -> sets cooldown so lot_lo is not immediately trimmed
    strat.on_fill(
        Fill(
            ts=t_crash + timedelta(minutes=1),
            order_id="x1",
            client_order_id="x1",
            side=Side.SELL,
            price=exits[lot_hi.lot_id].price,
            qty=lot_hi.remaining_qty,
            fee=Decimal("0"),
            kind=OrderKind.EXIT,
            lot_id=lot_hi.lot_id,
        )
    )
    assert strat._last_derisk_fill_ts == t_crash + timedelta(minutes=1)
    strat.on_price(t_crash + timedelta(minutes=2), 92000.0)
    intents2 = strat.desired_intents()
    exits2 = {i.lot_id: i for i in intents2 if i.kind is OrderKind.EXIT}
    assert exits2[lot_lo.lot_id].price > Decimal("96000")


def test_v8_derisk_confirm_hours_ignores_v_wick_and_activates_on_persistent_crash():
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    cfg = APGConfig(
        initial_equity=Decimal("6000"),
        grid=GridConfig(
            anchor_policy="ema_band_lower",
            trend_ema_bars=288,
            w_grid_max=1.0,
            fixed_delta_pct=0.005,
        ),
        profit=ProfitConfig(
            derisk_enabled=True,
            derisk_ema_bars=864,
            derisk_confirm_hours=12.0,
            derisk_dd_trigger=0.03,
            derisk_min_bear_dev=0.03,
            derisk_target_inv_util=0.30,
        ),
        sell_delay=SellDelayConfig(enabled=False),
    )
    strat = _warm_strategy(cfg, t0, price=100000.0, n_bars=80)
    t_fill = t0 + timedelta(minutes=5 * 81)
    strat.on_fill(
        Fill(
            ts=t_fill,
            order_id="b1",
            client_order_id="b1",
            side=Side.BUY,
            price=Decimal("99500"),
            qty=Decimal("0.04"),
            fee=Decimal("0"),
            kind=OrderKind.ENTRY,
            level=1,
            entry_spacing=Decimal("500"),
        )
    )
    eq_crash = Decimal("6000") + Decimal("0.04") * (Decimal("92000") - Decimal("99500"))
    acct_crash = AccountState(
        equity=eq_crash,
        available_margin=eq_crash - Decimal("0.04") * Decimal("92000"),
        position_qty=Decimal("0.04"),
        avg_entry_price=Decimal("99500"),
        mark_price=Decimal("92000"),
        initial_equity=Decimal("6000"),
    )
    # 6h into crash (< 12h confirm): still NOT active
    for h in range(7):
        t_h = t_fill + timedelta(hours=h)
        strat.on_price(t_h, 92000.0)
        strat.evaluate_risk(acct_crash, ts=t_h)
    assert strat._derisk_active is False
    assert strat._derisk_bear_hours == pytest.approx(6.0)

    # V-wick bounce for 4h decays bear_hours at 2x speed back to 0
    acct_ok = AccountState(
        equity=Decimal("6000"),
        available_margin=Decimal("2000"),
        position_qty=Decimal("0.04"),
        avg_entry_price=Decimal("99500"),
        mark_price=Decimal("99500"),
        initial_equity=Decimal("6000"),
    )
    for h in range(7, 11):
        t_h = t_fill + timedelta(hours=h)
        strat.on_price(t_h, 99500.0)
        strat.evaluate_risk(acct_ok, ts=t_h)
    assert strat._derisk_bear_hours == 0.0
    assert strat._derisk_active is False

    # Persistent crash > 12h (even with a 1h micro-bounce at hour 5) activates derisk
    for step in range(1, 16):
        t_h = t_fill + timedelta(hours=10 + step)
        if step == 5:
            strat.on_price(t_h, 99500.0)
            strat.evaluate_risk(acct_ok, ts=t_h)
        else:
            strat.on_price(t_h, 92000.0)
            strat.evaluate_risk(acct_crash, ts=t_h)
    assert strat._derisk_active is True


def test_v8_1_vol_scaled_thresholds_scale_proportionally_across_assets():
    """Verify dimensionless sigma-scaled depth & derisk thresholds double when asset volatility doubles."""
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def _run_asset(step_pct: float) -> tuple[float, tuple[float, float, float, float]]:
        cfg = APGConfig(
            initial_equity=Decimal("6000"),
            grid=GridConfig(
                anchor_policy="ema_band_lower",
                vol_scaled_depth_enabled=True,
                vol_depth_mult=3.5,
                vol_depth_min=0.05,
                vol_depth_max=0.35,
                slow_vol_spacing_mult=0.10,
                delta_min_pct=0.0005,
                w_grid_max=1.0,
            ),
            profit=ProfitConfig(
                derisk_enabled=True,
                derisk_vol_scaled=True,
                derisk_min_bear_z=1.5,
                derisk_bear_dev_z=2.0,
                derisk_dd_sigma_mult=2.4,
                derisk_dd_min=0.03,
                derisk_dd_max=0.30,
                derisk_min_lot_drop_z=1.0,
            ),
            sell_delay=SellDelayConfig(enabled=False),
        )
        strat = StrategyCore(cfg)
        px = 1000.0
        for i in range(400):
            ts = t0 + timedelta(minutes=5 * i)
            px = px * (1.0 + step_pct) if i % 2 == 0 else px / (1.0 + step_pct)
            strat.on_indicator_bar(_bar(ts, px, spread=px * step_pct * 0.5), ts_close=ts)
        return strat.effective_stress_drawdown, strat._effective_derisk_thresholds()

    d_btc, th_btc = _run_asset(0.0015)   # ~2.5% daily vol
    d_eth, th_eth = _run_asset(0.0030)   # ~5.0% daily vol (2x BTC)
    assert d_eth > d_btc * 1.7
    assert th_eth[0] > th_btc[0] * 1.8   # dd_trigger scales ~2x
    assert th_eth[2] > th_btc[2] * 1.8   # min_bear_dev scales ~2x




def test_v8_robust_slow_vol_ignores_crash_hangover():
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    bars_per_day = 288

    def _cfg(robust: bool) -> APGConfig:
        return APGConfig(
            initial_equity=Decimal("6000"),
            indicators=IndicatorConfig(
                slow_vol_bars=bars_per_day * 30,
                slow_vol_robust_enabled=robust,
                slow_vol_robust_quantile=0.5,
            ),
            sell_delay=SellDelayConfig(enabled=False),
        )

    strat_ewma = StrategyCore(_cfg(False))
    strat_robust = StrategyCore(_cfg(True))

    price = 100000.0
    k = 0

    def _feed(ret: float) -> None:
        nonlocal price, k
        price *= __import__("math").exp(ret)
        ts = t0 + timedelta(minutes=5 * k)
        k += 1
        bar = _bar(ts, price, spread=price * 0.0002)
        strat_ewma.on_indicator_bar(bar, ts_close=ts)
        strat_robust.on_indicator_bar(bar, ts_close=ts)

    # 31 calm days -> both estimators agree closely
    for _day in range(31):
        for i in range(bars_per_day):
            _feed(0.002 if i % 2 == 0 else -0.002)
    assert strat_ewma.last_sigma_daily_slow is not None
    assert strat_robust.last_sigma_daily_slow_robust is not None
    base_ewma = strat_ewma.last_sigma_daily_slow
    base_robust = strat_robust.last_sigma_daily_slow_robust
    assert abs(base_robust / base_ewma - 1.0) < 0.02

    # Crash day: jagged +/-5% moves with net -20%; EWMA variance explodes,
    # robust daily-RV median ignores the single outlier day.
    for i in range(bars_per_day):
        _feed(-0.0008 + (0.05 if i % 2 == 0 else -0.05))
    # First bar of next day finalizes crash-day RV into the rolling window.
    _feed(0.002)
    assert strat_ewma.last_sigma_daily_slow is not None
    assert strat_robust.last_sigma_daily_slow_robust is not None
    assert strat_ewma.last_sigma_daily_slow > base_ewma * 1.5
    assert strat_robust.last_sigma_daily_slow_robust < base_robust * 1.15

    # Five normal days later EWMA is still hung over; robust has recovered.
    for _day in range(5):
        for i in range(bars_per_day):
            _feed(0.002 if i % 2 == 0 else -0.002)
    assert strat_ewma.last_sigma_daily_slow > base_ewma * 1.5
    assert strat_robust.last_sigma_daily_slow_robust < base_robust * 1.15


def test_v8_robust_slow_vol_config_validation():
    with pytest.raises(ValidationError):
        APGConfig(
            indicators=IndicatorConfig(
                slow_vol_robust_enabled=True,
                slow_vol_robust_quantile=0.0,
            )
        )
    with pytest.raises(ValidationError):
        APGConfig(
            indicators=IndicatorConfig(
                slow_vol_robust_enabled=True,
                slow_vol_robust_scale=0.0,
            )
        )
