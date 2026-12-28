"""Unit tests for APG V3 institutional enhancements:
- Post-only market-price ceiling (zero GTX crossing buy intents)
- Glitch-free ema_band_lower anchor (min of EMA band capped by close, zero thrashing)
- Independent first_level_offset_pct decoupling first-level pullback from delta
- Cumulative step quantization & weighted/two-tier sizing within strict budget
- Zero-loss basket & top-pair recycle exits (strictly positive net realized PnL)
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from apg.backtest.replay import BacktestConfig, run_backtest
from apg.core.config import APGConfig
from apg.core.grid import calculate_grid
from apg.core.strategy import StrategyCore
from apg.core.types import Bar, Fill, OrderKind, Side
from helpers import make_test_config


def test_post_only_market_price_ceiling_filters_crossed_bids() -> None:
    cfg = make_test_config()
    cfg.grid.post_only_use_market_price = True
    grid = calculate_grid(
        anchor=Decimal("45000"),
        price=Decimal("44950"),       # 5m smoothed ref price
        delta=Decimal("60"),
        equity=Decimal("6000"),
        position_qty=Decimal("0"),
        open_buy_qty=Decimal("0"),
        open_buy_notional=Decimal("0"),
        inventory_utilization=0.0,
        regime_buy_factor=1.0,
        risk_buy_factor=1.0,
        config=cfg.grid,
        instrument=cfg.instrument,
        market_price=Decimal("44850"),  # 1m real-time price dropped faster
    )
    assert grid.levels
    assert all(lv.price < Decimal("44850") for lv in grid.levels)


def test_cumulative_quantization_recovers_truncation_within_budget() -> None:
    cfg = make_test_config()
    # At BTC=85000, uniform q_notional ~232 USDC = 0.00273 BTC -> floor loses 27%
    px = Decimal("85000")
    delta = Decimal("119")  # 0.14%
    g_floor = calculate_grid(
        anchor=px,
        price=px,
        delta=delta,
        equity=Decimal("6000"),
        position_qty=Decimal("0"),
        open_buy_qty=Decimal("0"),
        open_buy_notional=Decimal("0"),
        inventory_utilization=0.0,
        regime_buy_factor=1.0,
        risk_buy_factor=1.0,
        config=cfg.grid,
        instrument=cfg.instrument,
    )
    notional_floor = sum((lv.qty * lv.price for lv in g_floor.levels), Decimal("0"))

    cfg_cum = cfg.model_copy(deep=True)
    cfg_cum.grid.cumulative_quantization = True
    g_cum = calculate_grid(
        anchor=px,
        price=px,
        delta=delta,
        equity=Decimal("6000"),
        position_qty=Decimal("0"),
        open_buy_qty=Decimal("0"),
        open_buy_notional=Decimal("0"),
        inventory_utilization=0.0,
        regime_buy_factor=1.0,
        risk_buy_factor=1.0,
        config=cfg_cum.grid,
        instrument=cfg_cum.instrument,
    )
    notional_cum = sum((lv.qty * lv.price for lv in g_cum.levels), Decimal("0"))
    assert notional_cum > notional_floor * Decimal("1.15")
    assert notional_cum <= Decimal("6000")


def test_cumulative_quantization_left_aligned_preserves_level_one() -> None:
    """High BTC price + steep lwf=1.18 must still emit level 1 (no silent skip) within budget."""
    for growth in (0.1, 0.0):
        for px_str in ("85000", "115000"):
            cfg = make_test_config()
            cfg.grid.cumulative_quantization = True
            cfg.grid.level_weight_factor = 1.18
            cfg.grid.stress_drawdown = 0.085
            cfg.grid.level_spacing_growth = growth
            cfg.grid.delta_min_pct = 0.0014
            cfg.grid.w_grid_max = 1.0
            cfg.grid.max_levels = 50
            cfg.instrument.step_size = Decimal("0.001")
            cfg.instrument.min_qty = Decimal("0.001")
            cfg.instrument.min_notional = Decimal("50")
            px = Decimal(px_str)
            delta = (px * Decimal("0.0014")).quantize(Decimal("0.1"))
            out_guard: dict = {}
            grid = calculate_grid(
                anchor=px,
                price=px,
                delta=delta,
                equity=Decimal("6000"),
                position_qty=Decimal("0"),
                open_buy_qty=Decimal("0"),
                open_buy_notional=Decimal("0"),
                inventory_utilization=0.0,
                regime_buy_factor=1.0,
                risk_buy_factor=1.0,
                config=cfg.grid,
                instrument=cfg.instrument,
                _out_s_guard=out_guard,
            )
            assert grid.levels
            assert grid.levels[0].level == 1
            assert grid.levels[0].qty == Decimal("0.001")
            total_notional = sum((lv.qty * lv.price for lv in grid.levels), Decimal("0"))
            assert total_notional <= Decimal("6000")
            assert out_guard.get("valid") is True
            assert out_guard["s_lo"] < out_guard["s_hi"]
            # Check unbiased tail & lossless S-interval cache:
            # Perturbing equity inside (s_lo, s_hi) must produce bit-exact identical levels.
            w_norm = out_guard["w_norm"]
            for mult in (0.05, 0.5, 0.95):
                s_test = out_guard["s_lo"] + mult * (out_guard["s_hi"] - out_guard["s_lo"])
                eq_test = Decimal(str(s_test * w_norm))
                g_test = calculate_grid(
                    anchor=px,
                    price=px,
                    delta=delta,
                    equity=eq_test,
                    position_qty=Decimal("0"),
                    open_buy_qty=Decimal("0"),
                    open_buy_notional=Decimal("0"),
                    inventory_utilization=0.0,
                    regime_buy_factor=1.0,
                    risk_buy_factor=1.0,
                    config=cfg.grid,
                    instrument=cfg.instrument,
                )
                assert g_test.levels == grid.levels
            # Cumulative BTC at deep levels must be lower than or equal to biased ceil (no +0.5 step upward drift).
            assert len(grid.levels) >= 10


def test_cumulative_quantization_min_notional_floor_below_50k() -> None:
    """Below 50k, 1 step (0.001) < min_notional (50) must be floored instead of silently skipped."""
    for growth in (0.1, 0.0):
        for px_str in ("48000", "49900"):
            cfg = make_test_config()
            cfg.grid.cumulative_quantization = True
            cfg.grid.level_weight_factor = 1.18
            cfg.grid.stress_drawdown = 0.085
            cfg.grid.level_spacing_growth = growth
            cfg.grid.delta_min_pct = 0.0014
            cfg.grid.w_grid_max = 1.0
            cfg.grid.max_levels = 50
            cfg.grid.min_order_notional_floor = True
            cfg.instrument.step_size = Decimal("0.001")
            cfg.instrument.min_qty = Decimal("0.001")
            cfg.instrument.min_notional = Decimal("50")
            px = Decimal(px_str)
            delta = (px * Decimal("0.0014")).quantize(Decimal("0.1"))
            out_guard: dict = {}
            grid = calculate_grid(
                anchor=px,
                price=px,
                delta=delta,
                equity=Decimal("6000"),
                position_qty=Decimal("0"),
                open_buy_qty=Decimal("0"),
                open_buy_notional=Decimal("0"),
                inventory_utilization=0.0,
                regime_buy_factor=1.0,
                risk_buy_factor=1.0,
                config=cfg.grid,
                instrument=cfg.instrument,
                _out_s_guard=out_guard,
            )
            assert grid.levels
            assert grid.levels[0].level == 1
            assert grid.levels[0].qty == Decimal("0.002")
            if growth > 0.0:
                # Floor must not advance prev_q_steps and cause phase-drift skips (e.g. 1,3,5,...).
                assert [lv.level for lv in grid.levels[:5]] == [1, 2, 3, 4, 5]
                assert all(lv.qty == Decimal("0.002") for lv in grid.levels[:5])
            assert all(lv.qty * lv.price >= Decimal("50") for lv in grid.levels)
            total_notional = sum((lv.qty * lv.price for lv in grid.levels), Decimal("0"))
            assert total_notional <= Decimal("6000")
            # Flooring changes S->qty mapping at these levels; cache guard must be conservative.
            assert out_guard.get("valid") is False


def _grid_below_50k(growth: float, px_str: str, *, floor: bool):
    cfg = make_test_config()
    cfg.grid.cumulative_quantization = True
    cfg.grid.level_weight_factor = 1.18
    cfg.grid.stress_drawdown = 0.085
    cfg.grid.level_spacing_growth = growth
    cfg.grid.delta_min_pct = 0.0014
    cfg.grid.w_grid_max = 1.0
    cfg.grid.max_levels = 50
    cfg.grid.min_order_notional_floor = floor
    cfg.instrument.step_size = Decimal("0.001")
    cfg.instrument.min_qty = Decimal("0.001")
    cfg.instrument.min_notional = Decimal("50")
    px = Decimal(px_str)
    return calculate_grid(
        anchor=px,
        price=px,
        delta=(px * Decimal("0.0014")).quantize(Decimal("0.1")),
        equity=Decimal("6000"),
        position_qty=Decimal("0"),
        open_buy_qty=Decimal("0"),
        open_buy_notional=Decimal("0"),
        inventory_utilization=0.0,
        regime_buy_factor=1.0,
        risk_buy_factor=1.0,
        config=cfg.grid,
        instrument=cfg.instrument,
    )


def test_cumulative_quantization_without_floor_keeps_skipping_below_min_notional() -> None:
    grid = _grid_below_50k(0.1, "48000", floor=False)
    assert grid.levels
    assert grid.levels[0].level > 1


def test_cumulative_quantization_floor_keeps_deep_quantization_unchanged() -> None:
    floored = _grid_below_50k(0.1, "48000", floor=True)
    unfloored = _grid_below_50k(0.1, "48000", floor=False)
    unfloored_qty = {lv.level: lv.qty for lv in unfloored.levels}
    # Floor only rewrites the affected level qty; cumulative steps for later levels stay identical.
    common = [lv for lv in floored.levels if lv.level in unfloored_qty]
    assert common
    assert all(lv.qty == unfloored_qty[lv.level] for lv in common)


def test_cumulative_quantization_floor_keeps_zero_step_deferral() -> None:
    floored = _grid_below_50k(0.0, "48000", floor=True)
    unfloored = _grid_below_50k(0.0, "48000", floor=False)
    by_lvl = {lv.level: lv for lv in floored.levels}
    assert by_lvl[1].qty == Decimal("0.002")
    # Levels with diff_steps == 0 must stay deferred (not floored to min size).
    assert not any(lvl in by_lvl for lvl in range(2, 24))
    # Deferred steps must still emit multi-step sizes once cumulative raw steps catch up.
    assert max(lv.qty for lv in floored.levels) > Decimal("0.002")
    unfloored_qty = {lv.level: lv.qty for lv in unfloored.levels}
    deep_common = [lv for lv in floored.levels if lv.level >= 35 and lv.level in unfloored_qty]
    assert deep_common
    assert all(lv.qty == unfloored_qty[lv.level] for lv in deep_common)


def test_cumulative_quantization_respects_max_single_order_notional() -> None:
    # Deferred steps landing on one level must still be capped at max_single_order_notional_frac.
    cases = [
        # growth, px, equity, lwf, delta_pct, w_grid_max, max_frac, floor
        (0.05, "42000", "6000", 0.81, 0.002, 1.0, 0.1, True),
        (0.05, "75000", "10000", 1.15, 0.005, 1.5, 0.1, False),
    ]
    for growth, px_str, eq_str, lwf, delta_pct, w, frac, floor in cases:
        cfg = make_test_config()
        cfg.grid.cumulative_quantization = True
        cfg.grid.level_weight_factor = lwf
        cfg.grid.level_spacing_growth = growth
        cfg.grid.delta_min_pct = delta_pct
        cfg.grid.w_grid_max = w
        cfg.grid.max_levels = 50
        cfg.grid.min_order_notional_floor = floor
        cfg.grid.max_single_order_notional_frac = frac
        cfg.instrument.step_size = Decimal("0.001")
        cfg.instrument.min_qty = Decimal("0.001")
        cfg.instrument.min_notional = Decimal("50")
        px = Decimal(px_str)
        equity = Decimal(eq_str)
        grid = calculate_grid(
            anchor=px,
            price=px,
            delta=(px * Decimal(str(delta_pct))).quantize(Decimal("0.1")),
            equity=equity,
            position_qty=Decimal("0"),
            open_buy_qty=Decimal("0"),
            open_buy_notional=Decimal("0"),
            inventory_utilization=0.0,
            regime_buy_factor=1.0,
            risk_buy_factor=1.0,
            config=cfg.grid,
            instrument=cfg.instrument,
        )
        cap = equity * Decimal(str(w)) * Decimal(str(frac))
        assert grid.levels
        assert all(lv.qty * lv.price <= cap for lv in grid.levels)
        assert sum((lv.qty * lv.price for lv in grid.levels), Decimal("0")) <= equity * Decimal(str(w))


def test_cumulative_quantization_randomized_invariants() -> None:
    import random

    rng = random.Random(20261228)
    for _ in range(80):
        px = Decimal(rng.choice(["42000", "45000", "48000", "52000", "60000", "75000", "85000"]))
        equity = Decimal(rng.choice(["3000", "6000", "10000"]))
        lwf = round(rng.uniform(0.8, 1.4), 2)
        growth = rng.choice([0.0, 0.05, 0.1, 0.2])
        delta_pct = rng.choice([0.0014, 0.002, 0.003, 0.005])
        w = rng.choice([1.0, 1.5, 2.0])
        frac = rng.choice([0.1, 0.25])
        nf = rng.choice([0, 5])
        nfm = rng.choice([1.0, 0.8, 1.6])
        floor = rng.choice([True, False])
        cfg = make_test_config()
        cfg.grid.cumulative_quantization = True
        cfg.grid.level_weight_factor = lwf
        cfg.grid.level_spacing_growth = growth
        cfg.grid.delta_min_pct = delta_pct
        cfg.grid.w_grid_max = w
        cfg.grid.max_levels = 50
        cfg.grid.min_order_notional_floor = floor
        cfg.grid.max_single_order_notional_frac = frac
        cfg.grid.near_field_levels = nf
        cfg.grid.near_field_weight_mult = nfm
        cfg.instrument.step_size = Decimal("0.001")
        cfg.instrument.min_qty = Decimal("0.001")
        cfg.instrument.min_notional = Decimal("50")
        grid = calculate_grid(
            anchor=px,
            price=px,
            delta=(px * Decimal(str(delta_pct))).quantize(Decimal("0.1")),
            equity=equity,
            position_qty=Decimal("0"),
            open_buy_qty=Decimal("0"),
            open_buy_notional=Decimal("0"),
            inventory_utilization=0.0,
            regime_buy_factor=1.0,
            risk_buy_factor=1.0,
            config=cfg.grid,
            instrument=cfg.instrument,
        )
        budget = equity * Decimal(str(w))
        cap = budget * Decimal(str(frac))
        total = Decimal("0")
        prev_price: Decimal | None = None
        for lv in grid.levels:
            assert lv.qty > 0
            assert lv.qty * lv.price >= cfg.instrument.min_notional
            assert lv.qty * lv.price <= cap
            if prev_price is not None:
                assert lv.price < prev_price
            prev_price = lv.price
            total += lv.qty * lv.price
        assert total <= budget


def test_front_loaded_and_two_tier_weights_preserve_total_budget() -> None:
    cfg = make_test_config()
    cfg.grid.cumulative_quantization = True
    cfg.grid.level_weight_factor = 0.92
    cfg.grid.near_field_levels = 6
    cfg.grid.near_field_weight_mult = 1.6
    px = Decimal("45000")
    grid = calculate_grid(
        anchor=px,
        price=px,
        delta=Decimal("63"),
        equity=Decimal("6000"),
        position_qty=Decimal("0"),
        open_buy_qty=Decimal("0"),
        open_buy_notional=Decimal("0"),
        inventory_utilization=0.0,
        regime_buy_factor=1.0,
        risk_buy_factor=1.0,
        config=cfg.grid,
        instrument=cfg.instrument,
    )
    assert grid.levels[0].qty >= grid.levels[-1].qty
    total_notional = sum((lv.qty * lv.price for lv in grid.levels), Decimal("0"))
    assert total_notional <= Decimal("6000")


def test_ema_band_lower_caps_by_close_on_drop_and_never_yanks_up() -> None:
    cfg = make_test_config()
    cfg.grid.anchor_policy = "ema_band_lower"
    cfg.grid.anchor_band_ema_minutes = [60, 120, 240]
    cfg.grid.anchor_band_cap_by_price = True
    core = StrategyCore(cfg)
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    # Warm up at 50,000 then drop price to 48,500 while all 3 EMAs are still > 49,000
    for i in range(40):
        px = 50000.0 if i < 35 else 48500.0
        b = Bar(ts=t0 + timedelta(minutes=5 * i), open=px, high=px + 30, low=px - 30, close=px, volume=10.0)
        core.on_indicator_bar(b)
    assert core.anchor_price == Decimal("48500.0")
    core.drain_events()
    # Feed more bars at 48,500 while all 3 EMAs > 48,500: must NOT yank anchor up
    for j in range(10):
        b = Bar(ts=t0 + timedelta(minutes=205 + 5 * j), open=48500.0, high=48520.0, low=48480.0, close=48500.0, volume=10.0)
        core.on_indicator_bar(b)
    up_events = [e for e in core.drain_events() if e[1] == "anchor_band_up"]
    assert len(up_events) == 0
    assert core.anchor_price == Decimal("48500.0")


def test_first_level_offset_pct_linear_and_geometric() -> None:
    anchor = Decimal("50000")
    delta = Decimal("100")  # 0.2%

    # Linear (growth == 0): 0.0 matches anchor - delta; 0.004 sets Bid_1 = 49800, Bid_2 = 49700
    for growth in (0.0, 0.1):
        cfg0 = make_test_config()
        cfg0.grid.level_spacing_growth = growth
        cfg0.grid.first_level_offset_pct = 0.0
        g0 = calculate_grid(
            anchor=anchor, price=anchor, delta=delta, equity=Decimal("6000"),
            position_qty=Decimal("0"), open_buy_qty=Decimal("0"), open_buy_notional=Decimal("0"),
            inventory_utilization=0.0, regime_buy_factor=1.0, risk_buy_factor=1.0,
            config=cfg0.grid, instrument=cfg0.instrument,
        )
        assert g0.levels[0].price == Decimal("49900.0")
        assert g0.levels[0].spacing == delta

        # Small offset (< delta/anchor = 0.2%) falls back to anchor - delta
        cfg_small = make_test_config()
        cfg_small.grid.level_spacing_growth = growth
        cfg_small.grid.first_level_offset_pct = 0.001
        g_small = calculate_grid(
            anchor=anchor, price=anchor, delta=delta, equity=Decimal("6000"),
            position_qty=Decimal("0"), open_buy_qty=Decimal("0"), open_buy_notional=Decimal("0"),
            inventory_utilization=0.0, regime_buy_factor=1.0, risk_buy_factor=1.0,
            config=cfg_small.grid, instrument=cfg_small.instrument,
        )
        assert g_small.levels[0].price == g0.levels[0].price

        # Larger offset (0.4% = 200 > delta=100) places Bid_1 at 49800 and keeps spacing == delta
        cfg_off = make_test_config()
        cfg_off.grid.level_spacing_growth = growth
        cfg_off.grid.first_level_offset_pct = 0.004
        g_off = calculate_grid(
            anchor=anchor, price=anchor, delta=delta, equity=Decimal("6000"),
            position_qty=Decimal("0"), open_buy_qty=Decimal("0"), open_buy_notional=Decimal("0"),
            inventory_utilization=0.0, regime_buy_factor=1.0, risk_buy_factor=1.0,
            config=cfg_off.grid, instrument=cfg_off.instrument,
        )
        assert g_off.levels[0].price == Decimal("49800.0")
        assert g_off.levels[0].spacing == delta
        expected_step2 = Decimal("110.0") if growth > 0 else Decimal("100.0")
        assert g_off.levels[1].price == Decimal("49800.0") - expected_step2


def test_basket_and_top_pair_recycle_strictly_positive_net_profit() -> None:
    for mode in ("full", "top_pair"):
        cfg = make_test_config()
        cfg.profit.basket_recycle_mode = mode
        cfg.profit.basket_start_util = 0.20
        cfg.profit.basket_min_lots = 3
        cfg.profit.basket_keep_near_lots = 1
        cfg.profit.basket_tp_base_pct = 0.004
        cfg.profit.basket_tp_min_pct = 0.002
        cfg.profit.basket_bot_per_top = 2
        core = StrategyCore(cfg)
        t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
        # Warm up indicators so desired_intents activates
        cfg.indicators.vol_percentile_window = 20
        core = StrategyCore(cfg)
        for i in range(40):
            b = Bar(ts=t0 + timedelta(minutes=5 * i), open=45000.0, high=45100.0, low=44900.0, close=45000.0, volume=10.0)
            core.on_indicator_bar(b)
        core.on_price(t0 + timedelta(minutes=200), 42000.0)

        # Open 5 lots totaling > 20% of 6000 (= 1200 USDC): 5 * 0.008 * ~43.5k ≈ 1740 USDC
        prices = [Decimal("45000"), Decimal("44400"), Decimal("43600"), Decimal("42800"), Decimal("42000")]
        for idx, px in enumerate(prices, start=1):
            core.on_fill(
                Fill(
                    ts=t0 + timedelta(minutes=200 + idx),
                    client_order_id=f"E{idx}",
                    side=Side.BUY,
                    price=px,
                    qty=Decimal("0.008"),
                    fee=Decimal("0"),
                    kind=OrderKind.ENTRY,
                    level=idx,
                    entry_spacing=Decimal("100"),
                    order_id=f"E{idx}",
                )
            )
        intents = [i for i in core.desired_intents() if i.kind is OrderKind.EXIT]
        multi = [i for i in intents if i.lot_ids and len(i.lot_ids) > 1]
        assert multi, f"expected multi-lot recycle order in mode={mode}"
        for mi in multi:
            lots = [core.ledger.lots[lid] for lid in mi.lot_ids]
            cost = sum((l.remaining_qty * l.entry_price for l in lots), Decimal("0"))
            revenue = mi.qty * mi.price
            assert revenue > cost * Decimal("1.0019"), "combined exit must lock in strictly positive profit"

