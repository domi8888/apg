import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from apg.backtest.metrics import buy_and_hold_return, compute_metrics, fifty_fifty_return
from apg.backtest.replay import BacktestConfig, load_1m_csv, run_backtest
from apg.core.config import APGConfig, ExecutionConfig, GridConfig, IndicatorConfig, RegimeConfig
from apg.core.strategy import StrategyCore
from apg.core.types import Bar

T0 = datetime(2025, 1, 1, tzinfo=timezone.utc)


def _cfg() -> APGConfig:
    return APGConfig(
        indicators=IndicatorConfig(indicator_timeframe="1m"),
        execution=ExecutionConfig(latency_sec=0),  # isolate price touches at the next open
        regime=RegimeConfig(
            vol_high_pct=1.01,
            vol_extreme_pct=1.01,
            spacing_factor_range=1.0,
            spacing_factor_up=1.0,
            spacing_factor_down=1.0,
            spacing_factor_high_vol=1.0,
            spacing_factor_extreme=1.0,
            buy_factor_range=1.0,
            buy_factor_up=1.0,
            buy_factor_down=1.0,
            buy_factor_high_vol=1.0,
            buy_factor_extreme=1.0,
        ),
        grid=GridConfig(
            fixed_delta_pct=0.005,
            anchor_policy="fill_anchor",
            reanchor_up_when_flat=False,
            delta_min_ticks=1,
            delta_min_spread_mult=0.1,
            c_long=0.0,
        ),
    )


def _warmup_bars(n: int = 90, base: float = 100.0) -> list[Bar]:
    bars: list[Bar] = []
    prev_close = base
    for i in range(n):
        px = base + 0.4 * math.sin(i / 3.0)
        o = prev_close
        h = max(o, px) + 0.05
        l = min(o, px) - 0.05
        bars.append(Bar(ts=T0 + timedelta(minutes=i), open=o, high=h, low=l, close=px, volume=1.0))
        prev_close = px
    return bars


def _bar(minute: int, o: float, h: float, l: float, c: float) -> Bar:
    return Bar(ts=T0 + timedelta(minutes=minute), open=o, high=h, low=l, close=c, volume=1.0)


def _prewarmed_strategy(cfg: APGConfig) -> StrategyCore:
    s = StrategyCore(cfg)
    for b in _warmup_bars():
        s.on_indicator_bar(b, ts_close=b.ts + timedelta(minutes=1))
    return s


def test_warmup_and_first_bid():
    cfg = _cfg()
    s = _prewarmed_strategy(cfg)
    assert s.warmup_ready is True
    assert s.delta is not None
    intents = s.desired_intents()
    assert intents, "expected buy ladder after warmup"
    assert intents[0].price < s.last_ref_price


def test_trade_through_vs_touch_strictness():
    cfg = _cfg()
    s = _prewarmed_strategy(cfg)
    bid = s.desired_intents()[0].price
    # low exactly equals bid, close above open so buy leg uses low
    probe = _bar(90, o=float(bid) + 0.2, h=float(bid) + 0.3, l=float(bid), c=float(bid) + 0.2)
    bars = _warmup_bars() + [probe]

    res_touch = run_backtest(bars, cfg, BacktestConfig(fill_mode="touch"), strategy=StrategyCore(cfg))
    res_tt = run_backtest(
        bars, cfg, BacktestConfig(fill_mode="trade_through"), strategy=StrategyCore(cfg)
    )
    assert len(res_touch.fills) >= 1
    assert len(res_tt.fills) == 0
    assert res_touch.fills[0].price == bid


def test_trade_through_fills_when_price_crosses():
    cfg = _cfg()
    s = _prewarmed_strategy(cfg)
    bid = s.desired_intents()[0].price
    probe = _bar(90, o=float(bid) + 0.2, h=float(bid) + 0.3, l=float(bid) - 0.2, c=float(bid) + 0.1)
    bars = _warmup_bars() + [probe]
    res = run_backtest(bars, cfg, BacktestConfig(fill_mode="trade_through"), strategy=StrategyCore(cfg))
    assert len(res.fills) >= 1
    assert res.fills[0].price == bid
    assert res.fills[0].side.value == "BUY"
    assert res.lots and res.lots[0]["status"] in ("OPEN", "PARTIAL")


def test_no_same_bar_round_trip_and_exits_after_entries():
    cfg = _cfg()
    bars = _warmup_bars()
    # crash bar then rally bars
    bars.append(_bar(90, o=100.0, h=100.1, l=96.0, c=96.5))
    for k in range(1, 40):
        prev = 96.5 + k * 0.12
        bars.append(_bar(90 + k, o=prev - 0.05, h=prev + 0.15, l=prev - 0.1, c=prev))
    res = run_backtest(bars, cfg, BacktestConfig(fill_mode="touch"), strategy=StrategyCore(cfg))
    entries = [f for f in res.fills if f.side.value == "BUY"]
    exits = [f for f in res.fills if f.side.value == "SELL"]
    assert entries, "expected entries on crash"
    assert exits, "expected exits on rally"
    entry_ts_by_lot = {l["lot_id"]: l["entry_time"] for l in res.lots}
    for f in exits:
        assert f.ts > entry_ts_by_lot[f.lot_id]
    # every bar at most one fill per level
    per_bar_level: dict[tuple, int] = {}
    for f in entries:
        key = (f.ts, f.level)
        per_bar_level[key] = per_bar_level.get(key, 0) + 1
        assert per_bar_level[key] == 1


def test_partial_fill_slices_order_qty():
    from decimal import Decimal

    from apg.backtest.replay import SimOrder, _fill_slice
    from apg.core.types import OrderKind, Side

    order = SimOrder(
        client_order_id="E1",
        kind=OrderKind.ENTRY,
        side=Side.BUY,
        price=Decimal("99.2"),
        qty=Decimal("6.666"),
    )
    s1 = _fill_slice(order, Decimal("0.001"), 0.5)
    assert s1 == Decimal("3.333")
    order.filled_qty += s1
    s2 = _fill_slice(order, Decimal("0.001"), 0.5)
    assert s2 == Decimal("3.333")
    order.filled_qty += s2
    assert order.remaining == Decimal("0")


def test_partial_fill_reduces_first_fill_qty():
    cfg = _cfg()
    s = _prewarmed_strategy(cfg)
    bid = s.desired_intents()[0].price
    bars = _warmup_bars() + [
        _bar(90, o=float(bid) + 0.2, h=float(bid) + 0.25, l=float(bid) - 0.3, c=float(bid) + 0.2)
    ]
    full = run_backtest(
        bars, cfg, BacktestConfig(fill_mode="trade_through", partial_fill_fraction=1.0), strategy=StrategyCore(cfg)
    )
    part = run_backtest(
        bars, cfg, BacktestConfig(fill_mode="trade_through", partial_fill_fraction=0.5), strategy=StrategyCore(cfg)
    )
    full_buy = [f for f in full.fills if f.side.value == "BUY"][0]
    part_buy = [f for f in part.fills if f.side.value == "BUY"][0]
    assert part_buy.qty < full_buy.qty
    assert part_buy.qty * 2 <= full_buy.qty
    assert part.lots[0]["original_qty"] == part_buy.qty


def test_latency_delays_fills():
    cfg = _cfg()
    s = _prewarmed_strategy(cfg)
    bid = s.desired_intents()[0].price
    bars = _warmup_bars() + [
        _bar(90, o=float(bid) + 0.2, h=float(bid) + 0.25, l=float(bid) - 0.3, c=float(bid) + 0.2)
    ]
    cfg_fast = _cfg()
    cfg_fast.execution.latency_sec = 0
    res_fast = run_backtest(bars, cfg_fast, BacktestConfig(fill_mode="trade_through"), strategy=StrategyCore(cfg_fast))
    cfg_slow = _cfg()
    cfg_slow.execution.latency_sec = 1.0
    res_slow = run_backtest(bars, cfg_slow, BacktestConfig(fill_mode="trade_through"), strategy=StrategyCore(cfg_slow))
    assert len(res_fast.fills) >= 1
    assert len(res_slow.fills) == 0


def test_trade_start_ts_skips_warmup_trading():
    cfg = _cfg()
    s = _prewarmed_strategy(cfg)
    bid = s.desired_intents()[0].price
    bars = _warmup_bars() + [
        _bar(90, o=float(bid) + 0.2, h=float(bid) + 0.25, l=float(bid) - 0.3, c=float(bid) + 0.2)
    ]
    start = bars[90].ts + timedelta(minutes=1)
    res = run_backtest(
        bars,
        cfg,
        BacktestConfig(fill_mode="trade_through", trade_start_ts=start),
        strategy=StrategyCore(cfg),
    )
    # no fills during warmup bars (0..89); the probe bar is at/after start so it may fill
    assert all(f.ts >= bars[90].ts for f in res.fills)
    assert res.started_at is not None and res.started_at >= start


def test_metrics_consistent_with_result():
    cfg = _cfg()
    bars = _warmup_bars()
    bars.append(_bar(90, o=100.0, h=100.1, l=96.0, c=96.5))
    for k in range(1, 30):
        prev = 96.5 + k * 0.12
        bars.append(_bar(90 + k, o=prev - 0.05, h=prev + 0.15, l=prev - 0.1, c=prev))
    res = run_backtest(bars, cfg, BacktestConfig(fill_mode="touch"), strategy=StrategyCore(cfg))
    m = compute_metrics(res).as_dict()
    assert abs(m["final_equity"] - float(res.final_equity)) < 1e-9
    assert abs(m["net_pnl"] - float(res.final_equity - res.initial_equity)) < 1e-9
    assert m["fills"] == len(res.fills)
    assert m["total_lots"] == len(res.lots)
    assert m["max_drawdown"] >= 0
    assert m["orders_placed"] > 0
    assert m["notional_volume"] > 0
    if res.fills:
        assert m["volume_efficiency"] is not None


def test_benchmarks():
    assert abs(buy_and_hold_return(100.0, 110.0) - 0.1) < 1e-12
    assert abs(fifty_fifty_return(100.0, 110.0) - 0.05) < 1e-12
    assert buy_and_hold_return(0.0, 110.0) == 0.0


def test_load_csv_roundtrip(workdir):
    p = workdir / "bars.csv"
    p.write_text(
        "open_time,open,high,low,close,volume\n"
        "1735689600000,100,101,99,100.5,10\n"
        "1735689660000,100.5,102,100,101.5,12\n"
    )
    bars = list(load_1m_csv(p))
    assert len(bars) == 2
    assert bars[0].ts == T0
    assert bars[1].close == 101.5


def test_quantize_fast_path_and_fallback():
    from decimal import ROUND_DOWN, ROUND_UP
    from apg.core.types import quantize_down, quantize_up

    for step in (Decimal("1"), Decimal("0.1"), Decimal("0.001"), Decimal("0.5"), Decimal("0.05")):
        for val in (Decimal("0"), Decimal("123.4567"), Decimal("-123.4567"), Decimal("85000.19")):
            exp_down = (val / step).to_integral_value(rounding=ROUND_DOWN) * step
            exp_up = (val / step).to_integral_value(rounding=ROUND_UP) * step
            assert quantize_down(val, step) == exp_down
            assert quantize_up(val, step) == exp_up


def test_bar_aggregator_5m_equivalence():
    from apg.backtest.replay import BarAggregator

    agg = BarAggregator(5)
    completed = []
    for i in range(12):
        b = _bar(i, o=100.0 + i, h=102.0 + i, l=99.0 + i, c=101.0 + i)
        bar_out, close_ts = agg.update(b)
        if bar_out is not None:
            completed.append((bar_out, close_ts))
    assert len(completed) == 2
    b0, ts0 = completed[0]
    assert b0.ts == T0
    assert b0.open == 100.0
    assert b0.high == 106.0
    assert b0.low == 99.0
    assert b0.close == 105.0
    assert b0.volume == 5.0
    assert ts0 == T0 + timedelta(minutes=5)
    b1, ts1 = completed[1]
    assert b1.ts == T0 + timedelta(minutes=5)
    assert ts1 == T0 + timedelta(minutes=10)


def test_desired_intents_cache_invalidation_on_mutation():
    cfg = _cfg()
    cfg.grid.post_only_use_market_price = True
    s = _prewarmed_strategy(cfg)
    first = s.desired_intents()
    assert first
    # Mutate anchor externally -> cache must invalidate
    s.anchor_price = s.anchor_price - Decimal("1.0")
    second = s.desired_intents()
    assert second[0].price != first[0].price
    # Mutate delta externally -> cache must invalidate
    s.delta = s.delta + Decimal("0.2")
    third = s.desired_intents()
    assert third[0].price != second[0].price
    # Mutate last_close below highest resting bid -> post-only ceiling must invalidate
    top_bid = third[0].price
    s.last_close = top_bid - Decimal("0.1")
    fourth = s.desired_intents()
    assert all(i.price < s.last_close for i in fourth)
    # Caller mutating returned list must not corrupt internal cache
    fourth.clear()
    fifth = s.desired_intents()
    assert fifth and all(i.price < s.last_close for i in fifth)


def test_orderbook_buy_totals_dirty_flag():
    from apg.backtest.replay import _OrderBook
    from apg.core.strategy import OrderIntent
    from apg.core.types import OrderKind, Side

    book = _OrderBook(latency_sec=1.0)
    assert book.open_buy_qty() == Decimal("0")
    assert book.open_buy_notional() == Decimal("0")
    o1 = book.place(
        OrderIntent(kind=OrderKind.ENTRY, side=Side.BUY, price=Decimal("100"), qty=Decimal("2"), level=1),
        T0,
    )
    assert book.open_buy_qty() == Decimal("2")
    assert book.open_buy_notional() == Decimal("200")
    # Partial fill must invalidate cached totals when dirty flag is set
    o1.filled_qty += Decimal("0.5")
    book._entries_dirty = True
    assert book.open_buy_qty() == Decimal("1.5")
    assert book.open_buy_notional() == Decimal("150")
    book.cancel(o1.client_order_id)
    assert book.open_buy_qty() == Decimal("0")
    assert book.open_buy_notional() == Decimal("0")


def test_s_interval_cache_bounds_and_invalidations():
    from apg.core.grid import calculate_grid

    cfg = _cfg()
    cfg.grid.cumulative_quantization = True
    cfg.grid.level_weight_factor = 1.15
    cfg.grid.level_spacing_growth = 0.1
    cfg.grid.inventory_decay = True
    cfg.grid.beta = 6.0
    cfg.grid.stress_drawdown = 0.09
    cfg.grid.max_single_order_notional_frac = 0.5
    cfg.instrument.tick_size = Decimal("0.1")
    cfg.instrument.step_size = Decimal("0.001")
    cfg.instrument.min_qty = Decimal("0.001")
    cfg.instrument.min_notional = Decimal("5")

    s = _prewarmed_strategy(cfg)
    s._equity = Decimal("6000")
    first = s.desired_intents()
    assert first
    sg = s._entry_cache_s_guard
    assert sg is not None and sg["valid"] is True

    # Tiny equity perturbation strictly inside S-interval should reuse cached intents
    iv_before = s._intents_version
    s._equity = Decimal("6000.0001")
    second = s.desired_intents()
    assert second == first
    assert s._intents_version == iv_before

    # Equity perturbation crossing a quantization or budget boundary must invalidate
    s._equity = Decimal("6000.2")
    crossed = s.desired_intents()
    assert crossed != first

    # Large equity jump outside S-interval must invalidate and recompute
    s._equity = Decimal("7500")
    third = s.desired_intents()
    assert third != first

    # When a level hits max_single_order_notional_frac cap, guard must be disabled
    cfg_cap = _cfg()
    cfg_cap.grid.cumulative_quantization = True
    cfg_cap.grid.level_weight_factor = 1.2
    cfg_cap.grid.max_single_order_notional_frac = 0.01
    out_guard: dict = {}
    calculate_grid(
        anchor=Decimal("100"),
        price=Decimal("100"),
        delta=Decimal("0.5"),
        equity=Decimal("6000"),
        position_qty=Decimal("0"),
        open_buy_qty=Decimal("0"),
        open_buy_notional=Decimal("0"),
        inventory_utilization=0.0,
        regime_buy_factor=1.0,
        risk_buy_factor=1.0,
        config=cfg_cap.grid,
        instrument=cfg_cap.instrument,
        _out_s_guard=out_guard,
    )
    assert out_guard.get("valid") is False


def test_intrabar_low_mdd_and_liquidation_simulation():
    # The existing unit fixture reaches 45 intrabar and recovers to 94.
    # Close-only MDD misses the wick. Isolated and cross thresholds can differ.
    cfg = _cfg()
    cfg.initial_equity = Decimal("1000")
    cfg.instrument.leverage = 3
    cfg.instrument.maintenance_margin_rate = Decimal("0.005")
    cfg.instrument.min_notional = Decimal("1")
    cfg.grid.w_grid_max = 3.0
    cfg.grid.fixed_delta_pct = 0.005
    cfg.grid.stress_drawdown = 0.05
    cfg.grid.grid_bottom_drawdown = 0.15
    cfg.grid.first_level_offset_pct = 0.0
    cfg.grid.anchor_policy = "fixed"
    cfg.grid.fixed_anchor_price = Decimal("100")
    cfg.execution.fast_move_guard = False
    cfg.risk.full_fill_liq_buffer_atr = -100.0
    cfg.risk.high_risk_vol_percentile = 1.01
    cfg.risk.warning_vol_percentile = 1.01

    bars = _warmup_bars(90, base=100.0)
    trade_start = T0 + timedelta(minutes=90)
    # Bar 90 places grid orders; bars 91..95 step down smoothly to accumulate near-3x inventory
    for i in range(6):
        px = 100.0 - i * 1.2
        bars.append(
            Bar(ts=trade_start + timedelta(minutes=i), open=px, high=px + 0.1, low=px - 1.5, close=px - 1.2, volume=1000.0)
        )
    # Bar 96: flash crash wick down to 45 then closes back at 94 (c >= o -> buy_leg -> check_intrabar_low -> sell_leg)
    bars.append(
        Bar(ts=trade_start + timedelta(minutes=6), open=92.8, high=96.0, low=45.0, close=94.0, volume=5000.0)
    )
    # Bar 97: recovery
    bars.append(
        Bar(ts=trade_start + timedelta(minutes=7), open=94.0, high=102.0, low=93.5, close=101.0, volume=1000.0)
    )

    # Without liquidation simulation: replay survives wick, but intrabar-low MDD >> close MDD & isolated breach recorded
    res_no_liq = run_backtest(
        bars,
        cfg,
        BacktestConfig(trade_start_ts=trade_start, record_snapshots=False, simulate_liquidation=False),
    )
    assert len(res_no_liq.fills) > 0
    assert res_no_liq.liquidated is False
    assert res_no_liq.max_drawdown_intrabar_low_1m > res_no_liq.max_drawdown_1m + 0.2
    assert res_no_liq.isolated_liq_breached is True
    assert res_no_liq.min_cross_liq_buffer_pct is not None and res_no_liq.min_cross_liq_buffer_pct > 0.0

    # Liquidation consumes isolated collateral, leaving unallocated funds intact.
    res_liq = run_backtest(
        bars,
        cfg,
        BacktestConfig(trade_start_ts=trade_start, record_snapshots=False, simulate_liquidation=True),
    )
    assert res_liq.liquidated is True
    assert 0 < res_liq.final_equity < cfg.initial_equity
    assert 0 < res_liq.max_drawdown_1m < 1.0
    assert res_liq.end_exposure_1m == 0
    assert all(lot["remaining_qty"] == 0 for lot in res_liq.lots)
    stats = compute_metrics(res_liq)
    assert math.isclose(stats["net_grid_pnl"] - stats["liquidation_loss"], stats["net_pnl"])
    assert res_liq.liquidated_ts == trade_start + timedelta(minutes=7)
    assert any(ev == "liquidation" for _, ev, _ in res_liq.events)

    # The same position has enough cross collateral to survive this wick.
    cfg.instrument.margin_mode = "cross"
    bt = BacktestConfig(trade_start_ts=trade_start, simulate_liquidation=True)
    cross = run_backtest(bars, cfg, bt)
    assert cross.isolated_liq_breached and not cross.liquidated
    assert cross.trading_bars == len(bars) - 90

    # Increasing exposure can also breach the cross threshold.
    cfg.instrument.leverage = 5
    cfg.grid.w_grid_max = 5
    cross = run_backtest(bars, cfg, bt)
    assert cross.liquidated and cross.final_equity == 0
    assert cross.max_drawdown_1m == 1.0
    assert cross.snapshots[-1].equity == 0
    assert cross.ended_at == cross.liquidated_ts == cross.snapshots[-1].ts
    assert cross.trading_bars == 7


def test_sync_orders_relative_qty_and_exit_reprice_tolerance():
    from apg.backtest.replay import BacktestConfig, ReplayResult, _OrderBook, _sync_orders
    from apg.core.strategy import OrderIntent
    from apg.core.types import OrderKind, Side

    cfg = _cfg()
    cfg.instrument.tick_size = Decimal("0.0001")
    cfg.instrument.step_size = Decimal("1")
    cfg.execution.qty_change_tolerance_steps = 1
    cfg.execution.qty_change_tolerance_frac = 0.02  # 2% relative qty tolerance
    cfg.execution.exit_reprice_threshold_pct = 0.001  # 10bps exit price tolerance

    strat = StrategyCore(cfg)
    strat.delta = Decimal("0.005")
    book = _OrderBook(latency_sec=1.0)
    res = ReplayResult(
        config=cfg,
        bt_config=BacktestConfig(),
        initial_equity=cfg.initial_equity,
        final_equity=cfg.initial_equity,
    )

    t0 = T0
    entry_1 = OrderIntent(kind=OrderKind.ENTRY, side=Side.BUY, price=Decimal("0.1500"), qty=Decimal("1000"), level=1)
    exit_1 = OrderIntent(kind=OrderKind.EXIT, side=Side.SELL, price=Decimal("0.1600"), qty=Decimal("500"), lot_id="L1")
    _sync_orders(book, [entry_1, exit_1], t0, cfg, strat, res, enforce_cooldown=False)
    assert res.orders_placed == 2
    assert res.orders_canceled == 0

    # Small altcoin qty jitter (+15 out of 1000 = 1.5% <= 2%) and exit price jitter (0.0001 / 0.16 = 0.0625% < 0.1%)
    # must NOT trigger cancel/replace churn
    entry_2 = OrderIntent(kind=OrderKind.ENTRY, side=Side.BUY, price=Decimal("0.1500"), qty=Decimal("1015"), level=1)
    exit_2 = OrderIntent(kind=OrderKind.EXIT, side=Side.SELL, price=Decimal("0.1601"), qty=Decimal("500"), lot_id="L1")
    _sync_orders(book, [entry_2, exit_2], t0 + timedelta(seconds=60), cfg, strat, res, enforce_cooldown=False)
    assert res.orders_placed == 2
    assert res.orders_canceled == 0

    # Moving beyond tolerance (+30 = 3% > 2%, exit +0.0003 = 0.1875% > 0.1%) MUST replace both
    entry_3 = OrderIntent(kind=OrderKind.ENTRY, side=Side.BUY, price=Decimal("0.1500"), qty=Decimal("1030"), level=1)
    exit_3 = OrderIntent(kind=OrderKind.EXIT, side=Side.SELL, price=Decimal("0.1603"), qty=Decimal("500"), lot_id="L1")
    _sync_orders(book, [entry_3, exit_3], t0 + timedelta(seconds=120), cfg, strat, res, enforce_cooldown=False)
    assert res.orders_placed == 2
    assert res.orders_canceled == 2
    assert not book.orders
    _sync_orders(book, [entry_3, exit_3], t0 + timedelta(seconds=180), cfg, strat, res, enforce_cooldown=False)
    assert res.orders_placed == 4
    assert res.orders_canceled == 2


def test_warmup_snapshot_zero_divergence_parity():
    from apg.backtest.replay import build_warmup_snapshot, precompute_indicator_bars

    cfg = _cfg()
    cfg.indicators.indicator_timeframe = "5m"
    # Build 200 minutes of synthetic 1m bars aligned on clock boundary
    bars: list[Bar] = []
    prev = 100.0
    for i in range(600):
        px = 100.0 + 1.5 * math.sin(i / 17.0) - 0.002 * i
        o = prev
        h = max(o, px) + 0.15
        l = min(o, px) - 0.15
        bars.append(Bar(ts=T0 + timedelta(minutes=i), open=o, high=h, low=l, close=px, volume=10.0))
        prev = px

    trade_start = T0 + timedelta(minutes=400)
    warm_bars = [b for b in bars if b.ts < trade_start]
    trade_bars = [b for b in bars if b.ts >= trade_start]

    bt = BacktestConfig(trade_start_ts=trade_start, record_snapshots=False)
    res_full = run_backtest(bars, cfg, bt)

    pre = precompute_indicator_bars(bars, 5)
    snap = build_warmup_snapshot(warm_bars, cfg, trade_start, pre_agg=pre)
    assert snap is not None
    res_cached = run_backtest(trade_bars, cfg, bt, warmup_snapshot=snap)

    assert res_cached.final_equity == res_full.final_equity
    assert res_cached.max_drawdown_1m == res_full.max_drawdown_1m
    assert res_cached.orders_placed == res_full.orders_placed
    assert res_cached.orders_canceled == res_full.orders_canceled
    assert res_cached.fills == res_full.fills
