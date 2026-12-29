"""Tests for proven HF spot-reset controls: anchor_max_price, net-buy rate limit, guard_keep_deep_entries, deep_entry_tp_g."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from apg.core.config import (
    APGConfig,
    ExecutionConfig,
    FillRateConfig,
    GridConfig,
    InstrumentConfig,
    ProfitConfig,
    RegimeConfig,
    RiskConfig,
    SellDelayConfig,
)
from apg.core.risk import AccountState
from apg.core.strategy import StrategyCore
from apg.core.types import Bar, Fill, OrderKind, Side


def _make_cfg(**overrides) -> APGConfig:
    grid_kw = dict(
        fixed_delta_pct=0.002,
        fixed_qty=Decimal("0.002"),
        w_grid_max=1.0,
        max_levels=100,
        anchor_policy="elastic",
        anchor_max_price=Decimal("50000"),
        reanchor_up_when_flat=True,
        reanchor_up_threshold_delta=1.0,
        reanchor_down_when_flat=False,
        inventory_decay=False,
        budget_uses_realized_equity=True,
        min_order_notional_floor=True,
    )
    grid_kw.update(overrides.pop("grid", {}))
    exec_kw = dict(
        max_active_entries=7,
        entry_near_count=3,
        entry_min_gap_pct=0.015,
        fast_move_guard=False,
        max_net_buy_per_15m=0,
        max_net_buy_per_1h=0,
        guard_keep_deep_entries=False,
    )
    exec_kw.update(overrides.pop("execution", {}))
    profit_kw = dict(
        k_a=0.0,
        k_sigma=0.0,
        g_min=0.002,
        g_max=0.015,
        cost_buffer=0.0001,
        tp_spacing_mult=2.0,
        deep_entry_tp_g=0.0,
    )
    profit_kw.update(overrides.pop("profit", {}))
    inst = overrides.pop("instrument", InstrumentConfig(leverage=1, margin_mode="cross"))
    return APGConfig(
        initial_equity=Decimal("8000"),
        instrument=inst,
        grid=GridConfig(**grid_kw),
        execution=ExecutionConfig(**exec_kw),
        profit=ProfitConfig(**profit_kw),
        fill_rate=FillRateConfig(enabled=False),
        sell_delay=SellDelayConfig(enabled=False),
        regime=RegimeConfig(buy_factor_up=1.0, buy_factor_down=1.0, buy_factor_high_vol=1.0, buy_factor_extreme=0.0),
        risk=RiskConfig(high_risk_vol_percentile=0.999, extreme_vol_min_atr_ratio=0.015, warning_buy_factor=1.0),
        **overrides,
    )


def _warmup(core: StrategyCore, price: float, n_bars: int = 60) -> datetime:
    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    for i in range(n_bars):
        ts = t0 + timedelta(minutes=5 * i)
        amp = 0.002 if i < 20 else 0.0005
        p = price + (10.0 if i % 2 == 0 else -10.0) if i < n_bars - 1 else price
        bar = Bar(ts=ts, open=p, high=p * (1 + amp), low=p * (1 - amp), close=p, volume=10.0)
        core.on_indicator_bar(bar)
        core.on_price(ts + timedelta(minutes=5), p, bar.high, bar.low)
    return t0 + timedelta(minutes=5 * n_bars)


def _acc(price: Decimal, equity: Decimal = Decimal("8000"), pos_qty: Decimal = Decimal("0")) -> AccountState:
    return AccountState(
        equity=equity,
        available_margin=equity,
        position_qty=pos_qty,
        avg_entry_price=price if pos_qty > 0 else Decimal("0"),
        mark_price=price,
        initial_equity=Decimal("8000"),
    )


def test_anchor_max_price_caps_upward_reanchor() -> None:
    cfg = _make_cfg(grid={"anchor_max_price": Decimal("50000")})
    core = StrategyCore(cfg)
    ts = _warmup(core, 49000.0)
    assert core.anchor_price is not None and core.anchor_price <= Decimal("49100")

    for i in range(1, 20):
        px = 49000.0 + i * 150.0
        t = ts + timedelta(minutes=5 * i)
        bar = Bar(ts=t, open=px, high=px, low=px, close=px, volume=10.0)
        core.on_indicator_bar(bar)
        core.on_price(t + timedelta(minutes=5), px, px, px)

    assert core.anchor_price == Decimal("50000.0")


def test_net_buy_rate_limit_ignores_balanced_chop_and_pauses_waterfall() -> None:
    cfg = _make_cfg(execution={"max_net_buy_per_15m": 2, "max_net_buy_per_1h": 4})
    core = StrategyCore(cfg)
    ts = _warmup(core, 49000.0)
    core.evaluate_risk(_acc(Decimal("49000")), ts=ts)
    entries = [i for i in core.desired_intents() if i.kind is OrderKind.ENTRY]
    assert len(entries) == 7

    # Balanced buys & sells: 3 buys - 2 sells = net +1 (< 2) -> stays active
    for k in range(2):
        lvl = entries[k]
        lot = core.on_fill(
            Fill(order_id=f"b{k}", client_order_id=f"cb{k}", side=Side.BUY, kind=OrderKind.ENTRY, price=lvl.price, qty=lvl.qty, fee=Decimal("0"), ts=ts + timedelta(minutes=2 * k + 1), level=lvl.level)
        )
        core.on_fill(
            Fill(order_id=f"s{k}", client_order_id=f"cs{k}", side=Side.SELL, kind=OrderKind.EXIT, price=lot.target_price, qty=lvl.qty, fee=Decimal("0"), ts=ts + timedelta(minutes=2 * k + 2), lot_id=lot.lot_id)
        )
    t_b3 = ts + timedelta(minutes=5)
    core.on_price(t_b3, 48900.0)
    core.on_fill(
        Fill(order_id="b3", client_order_id="cb3", side=Side.BUY, kind=OrderKind.ENTRY, price=entries[0].price, qty=entries[0].qty, fee=Decimal("0"), ts=t_b3, level=entries[0].level)
    )
    core.evaluate_risk(_acc(Decimal("48900"), pos_qty=Decimal("0.002")), ts=t_b3)
    assert len([i for i in core.desired_intents() if i.kind is OrderKind.ENTRY]) > 0

    # One more buy -> net +2 >= 2 -> pauses entries while keeping TP exits alive
    t_b4 = ts + timedelta(minutes=6)
    core.on_price(t_b4, 48800.0)
    core.on_fill(
        Fill(order_id="b4", client_order_id="cb4", side=Side.BUY, kind=OrderKind.ENTRY, price=entries[1].price, qty=entries[1].qty, fee=Decimal("0"), ts=t_b4, level=entries[1].level)
    )
    core.evaluate_risk(_acc(Decimal("48800"), pos_qty=Decimal("0.004")), ts=t_b4)
    paused = core.desired_intents()
    assert [i for i in paused if i.kind is OrderKind.ENTRY] == []
    assert len([i for i in paused if i.kind is OrderKind.EXIT]) == 2

    # Window expires after 16m -> resumes
    t_res = ts + timedelta(minutes=23)
    core.on_price(t_res, 48800.0)
    core.evaluate_risk(_acc(Decimal("48800"), pos_qty=Decimal("0.004")), ts=t_res)
    assert len([i for i in core.desired_intents() if i.kind is OrderKind.ENTRY]) > 0


def test_deep_entry_tp_g_only_boosts_deep_layer() -> None:
    cfg = _make_cfg(profit={"deep_entry_tp_g": 0.005})
    core = StrategyCore(cfg)
    ts = _warmup(core, 49000.0)
    core.evaluate_risk(_acc(Decimal("49000")), ts=ts)
    entries = [i for i in core.desired_intents() if i.kind is OrderKind.ENTRY]
    assert len(entries) == 7
    shallow, deep = entries[0], entries[-1]
    assert shallow.level not in core._deep_entry_levels
    assert deep.level in core._deep_entry_levels

    lot_s = core.on_fill(
        Fill(order_id="s1", client_order_id="cs1", side=Side.BUY, kind=OrderKind.ENTRY, price=shallow.price, qty=shallow.qty, fee=Decimal("0"), ts=ts + timedelta(minutes=1), level=shallow.level)
    )
    lot_d = core.on_fill(
        Fill(order_id="d1", client_order_id="cd1", side=Side.BUY, kind=OrderKind.ENTRY, price=deep.price, qty=deep.qty, fee=Decimal("0"), ts=ts + timedelta(minutes=1), level=deep.level)
    )
    assert lot_s.target_profit_rate == Decimal("0.002")
    assert lot_d.target_profit_rate == Decimal("0.005")


def test_guard_keep_deep_entries_preserves_deep_orders_during_fast_drop() -> None:
    cfg = _make_cfg(execution={"fast_move_guard": True, "fast_move_pct": 0.005, "guard_keep_deep_entries": True})
    core = StrategyCore(cfg)
    ts = _warmup(core, 49000.0)
    t1 = ts + timedelta(seconds=30)
    core.on_price(t1, 48600.0, 49000.0, 48500.0)
    assert core._guard_active is True
    core.evaluate_risk(_acc(Decimal("48600")), ts=t1)
    entries = [i for i in core.desired_intents() if i.kind is OrderKind.ENTRY]
    assert len(entries) == 4
    assert all(i.level in core._deep_entry_levels for i in entries)
