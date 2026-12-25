"""Unit tests for APG V4 pure-long-grid enhancements and engine/ledger realism."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from apg.backtest.replay import BacktestConfig, run_backtest
from apg.core.config import APGConfig
from apg.core.risk import AccountState
from apg.core.strategy import StrategyCore
from apg.core.types import Bar, Fill, OrderKind, Side
from helpers import make_test_config


def _warm_core(cfg: APGConfig, px: float = 45000.0, n_bars: int = 40) -> tuple[StrategyCore, datetime]:
    cfg.indicators.vol_percentile_window = 20
    core = StrategyCore(cfg)
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for i in range(n_bars):
        b = Bar(ts=t0 + timedelta(minutes=5 * i), open=px, high=px + 40, low=px - 40, close=px, volume=20.0)
        core.on_indicator_bar(b)
    t_now = t0 + timedelta(minutes=5 * n_bars)
    core.on_price(t_now, px)
    return core, t_now


def test_budget_uses_realized_equity_prevents_bottom_shrink_and_compounds() -> None:
    cfg = make_test_config()
    cfg.execution.max_active_entries = None
    core_mark, t_now = _warm_core(cfg.model_copy(deep=True), px=45000.0)
    cfg_real = cfg.model_copy(deep=True)
    cfg_real.grid.budget_uses_realized_equity = True
    core_real, _ = _warm_core(cfg_real, px=45000.0)

    # Simulate an underwater position: 0.05 BTC bought at 45000 (=2250 cost), current mark dropped to 38000 (-350 unrealized)
    for c in (core_mark, core_real):
        c.on_fill(
            Fill(
                ts=t_now,
                client_order_id="E1",
                side=Side.BUY,
                price=Decimal("45000"),
                qty=Decimal("0.050"),
                fee=Decimal("0"),
                kind=OrderKind.ENTRY,
                level=1,
                entry_spacing=Decimal("65"),
                order_id="E1",
            )
        )
        c.on_price(t_now + timedelta(minutes=1), 38000.0)
        acc = AccountState(
            equity=Decimal("5650"),
            available_margin=Decimal("3750"),
            position_qty=Decimal("0.050"),
            avg_entry_price=Decimal("45000"),
            mark_price=Decimal("38000"),
            initial_equity=Decimal("6000"),
        )
        c.evaluate_risk(acc, ts=t_now + timedelta(minutes=1))

    buys_mark = [i for i in core_mark.desired_intents() if i.kind is OrderKind.ENTRY]
    buys_real = [i for i in core_real.desired_intents() if i.kind is OrderKind.ENTRY]
    qty_mark = sum((i.qty for i in buys_mark), Decimal("0"))
    qty_real = sum((i.qty for i in buys_real), Decimal("0"))
    # Realized-equity sizing is not shrunk by temporary -350 floating loss, while total cost stays <= 6000
    assert qty_real >= qty_mark
    rem_notional_real = sum((i.qty * i.price for i in buys_real), Decimal("0"))
    assert Decimal("2250") + rem_notional_real <= Decimal("6000")


def test_asymmetric_tp_bull_wider_than_bear() -> None:
    cfg = make_test_config()
    cfg.profit.asymmetric_tp_enabled = True
    cfg.profit.tp_bull_mult = 1.30
    cfg.profit.tp_bear_mult = 0.75
    cfg.profit.g_min_bear = 0.0012
    core, t_now = _warm_core(cfg, px=45000.0)
    # trend_ema is ~45000 (independent of anchor_band_emas)
    assert core.trend_ema.value is not None
    assert core.trend_ema._period == cfg.grid.trend_ema_bars
    lot_bull = core.on_fill(
        Fill(
            ts=t_now,
            client_order_id="EB",
            side=Side.BUY,
            price=Decimal("45500"),
            qty=Decimal("0.003"),
            kind=OrderKind.ENTRY,
            level=1,
            entry_spacing=Decimal("100"),
            order_id="EB",
        )
    )
    lot_bear = core.on_fill(
        Fill(
            ts=t_now + timedelta(seconds=1),
            client_order_id="ES",
            side=Side.BUY,
            price=Decimal("44000"),
            qty=Decimal("0.003"),
            kind=OrderKind.ENTRY,
            level=2,
            entry_spacing=Decimal("100"),
            order_id="ES",
        )
    )
    assert lot_bull is not None and lot_bear is not None
    assert lot_bull.target_profit_rate > lot_bear.target_profit_rate


def test_age_decay_tp_and_funding_accrual_preserve_positive_net_profit() -> None:
    cfg = make_test_config()
    cfg.profit.age_decay_tp_enabled = True
    cfg.profit.age_decay_start_hours = 10.0
    cfg.profit.age_decay_span_hours = 20.0
    cfg.profit.age_decay_floor_g = 0.0010
    cfg.profit.accrue_funding_to_lot_tp = True
    core, t_now = _warm_core(cfg, px=45000.0)

    lot = core.on_fill(
        Fill(
            ts=t_now,
            client_order_id="E1",
            side=Side.BUY,
            price=Decimal("45000"),
            qty=Decimal("0.010"),
            kind=OrderKind.ENTRY,
            level=5,
            entry_spacing=Decimal("300"),
            order_id="E1",
        )
    )
    assert lot is not None
    core.on_price(t_now + timedelta(hours=1), 44500.0)
    px_initial = [i for i in core.desired_intents() if i.kind is OrderKind.EXIT][0].price

    # After 30 hours, decay hits floor 0.10% (45045.0), then add 1.8 USDC positive funding (+180 USD/BTC -> 45225.0)
    core.on_price(t_now + timedelta(hours=30), 44500.0)
    px_decayed = [i for i in core.desired_intents() if i.kind is OrderKind.EXIT][0].price
    assert Decimal("45000") < px_decayed < px_initial

    paid = core.on_funding(t_now + timedelta(hours=30), 0.004, Decimal("45000"))  # 0.01 * 45000 * 0.004 = 1.80 USDC
    assert paid == Decimal("1.80000")
    px_with_fund = [i for i in core.desired_intents() if i.kind is OrderKind.EXIT][0].price
    assert px_with_fund >= px_decayed + Decimal("180")


def test_profit_shave_never_touches_principal_and_shaves_top_zombie() -> None:
    cfg = make_test_config()
    cfg.profit.profit_shave_enabled = True
    cfg.profit.profit_shave_pool_frac = 0.40
    cfg.profit.profit_shave_min_age_hours = 12.0
    cfg.profit.profit_shave_min_drop_pct = 0.01
    core, t_now = _warm_core(cfg, px=45000.0)

    # 1. Earn +20 USDC realized grid profit -> 8 USDC enters _shave_pool
    lot_win = core.on_fill(
        Fill(
            ts=t_now,
            client_order_id="EW",
            side=Side.BUY,
            price=Decimal("42000"),
            qty=Decimal("0.050"),
            kind=OrderKind.ENTRY,
            level=3,
            entry_spacing=Decimal("150"),
            order_id="EW",
        )
    )
    assert lot_win is not None
    core.on_fill(
        Fill(
            ts=t_now + timedelta(minutes=10),
            client_order_id="XW",
            side=Side.SELL,
            price=Decimal("42400"),
            qty=Decimal("0.050"),
            kind=OrderKind.EXIT,
            lot_id=lot_win.lot_id,
            order_id="XW",
        )
    )
    assert core._shave_pool == Decimal("8.000")

    # 2. Top zombie lot: 0.004 BTC @ 45000 (cost 180 USDC), held 20h while price is 43500
    top_lot = core.on_fill(
        Fill(
            ts=t_now,
            client_order_id="ET",
            side=Side.BUY,
            price=Decimal("45000"),
            qty=Decimal("0.004"),
            kind=OrderKind.ENTRY,
            level=1,
            entry_spacing=Decimal("80"),
            order_id="ET",
        )
    )
    assert top_lot is not None
    core.on_price(t_now + timedelta(hours=20), 43500.0)
    exits = [i for i in core.desired_intents() if i.kind is OrderKind.EXIT]
    assert len(exits) == 1
    shaved_px = exits[0].price
    # 8 USDC pool on 0.004 BTC reduces breakeven by up to 2000 USD/BTC (45000 -> ~43565 bounce floor)
    assert shaved_px < top_lot.target_price

    # Execute the shaved exit and verify total realized PnL remains strictly >= +12 USDC (> 0, principal untouched!)
    core.on_fill(
        Fill(
            ts=t_now + timedelta(hours=20, minutes=5),
            client_order_id="XT",
            side=Side.SELL,
            price=shaved_px,
            qty=Decimal("0.004"),
            kind=OrderKind.EXIT,
            lot_id=top_lot.lot_id,
            order_id="XT",
        )
    )
    assert core.ledger.realized_pnl >= Decimal("12.0")
    assert core._shave_pool >= Decimal("0")


def test_volume_participation_cap_limits_single_bar_fill() -> None:
    cfg = make_test_config()
    cfg.indicators.vol_percentile_window = 10
    cfg.grid.fixed_qty = Decimal("0.020")
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    bars = []
    for i in range(60):
        b = Bar(ts=t0 + timedelta(minutes=i), open=45000.0, high=45050.0, low=44950.0, close=45000.0, volume=1.0)
        bars.append(b)
    # Bar 60 drops deeply with tiny 0.040 BTC bar volume; at 20% volume share max fill is 0.008 BTC (< 0.020 order)
    bars.append(Bar(ts=t0 + timedelta(minutes=60), open=45000.0, high=45010.0, low=44000.0, close=44500.0, volume=0.040))
    res = run_backtest(
        bars,
        cfg,
        BacktestConfig(
            trade_start_ts=t0 + timedelta(minutes=55),
            max_bar_volume_share=0.20,
            record_snapshots=False,
        ),
    )
    last_bar_buys = [f for f in res.fills if f.ts == t0 + timedelta(minutes=60) and f.kind is OrderKind.ENTRY]
    tot_filled = sum((f.qty for f in last_bar_buys), Decimal("0"))
    assert tot_filled <= Decimal("0.008")

