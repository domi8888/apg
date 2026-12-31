from decimal import Decimal

from apg.core.config import GridConfig, InstrumentConfig
from apg.core.grid import calculate_grid, compute_delta


def test_compute_delta_bounds():
    cfg = GridConfig()
    inst = InstrumentConfig()
    delta, base, dmin, dmax = compute_delta(
        atr=100.0, price=50000.0, fill_factor=1.0, regime_factor=1.0,
        avg_spread=1.0, sigma_long=0.0, config=cfg, instrument=inst,
    )
    # base = 0.8 * 100 = 80; min = max(3*1, 5*0.1, 0) = 3; max = 1500
    assert float(base) == 80.0
    assert float(dmin) == 3.0
    assert float(dmax) == 1500.0
    assert float(delta) == 80.0

    # ATR tiny -> clamped to delta_min
    delta2, *_ = compute_delta(
        atr=1.0, price=50000.0, fill_factor=1.0, regime_factor=1.0,
        avg_spread=1.0, sigma_long=0.0, config=cfg, instrument=inst,
    )
    assert delta2 == Decimal("3.000000")

    # huge ATR -> clamped to delta_max
    delta3, *_ = compute_delta(
        atr=10000.0, price=50000.0, fill_factor=1.0, regime_factor=1.0,
        avg_spread=1.0, sigma_long=0.0, config=cfg, instrument=inst,
    )
    assert delta3 == Decimal("1500.000000")


def test_compute_delta_fill_and_regime_factors_scale():
    cfg = GridConfig()
    inst = InstrumentConfig()
    d1, *_ = compute_delta(100.0, 50000.0, 1.0, 1.0, 1.0, 0.0, cfg, inst)
    d2, *_ = compute_delta(100.0, 50000.0, 0.5, 2.0, 1.0, 0.0, cfg, inst)
    assert d1 == d2  # factors multiply


def test_calculate_grid_levels_and_sizing():
    cfg = GridConfig()
    inst = InstrumentConfig()
    res = calculate_grid(
        anchor=Decimal("50000"), price=Decimal("50000"), delta=Decimal("100"),
        equity=Decimal("10000"), position_qty=Decimal("0"), open_buy_qty=Decimal("0"),
        open_buy_notional=Decimal("0"), inventory_utilization=0.0,
        regime_buy_factor=1.0, risk_buy_factor=1.0, config=cfg, instrument=inst,
    )
    # budget 20000, q_notional = 20000*100/(0.15*50000) = 266.666
    assert abs(float(res.q_notional) - 266.6667) < 1e-3
    # qty = 266.666/50000 = 0.00533 -> 0.005, notional 250 >= 100
    assert res.levels[0].qty == Decimal("0.005")
    # remaining budget 20000 // 266.67 = 75 -> capped at max_levels 10
    assert len(res.levels) == 10
    assert res.levels[0].price == Decimal("49900.0")
    assert res.levels[-1].price == Decimal("49000.0")
    assert all(l.price < Decimal("50000") for l in res.levels)


def test_calculate_grid_inventory_factor_decay():
    cfg = GridConfig()
    inst = InstrumentConfig()
    res0 = calculate_grid(
        anchor=Decimal("50000"), price=Decimal("50000"), delta=Decimal("100"),
        equity=Decimal("10000"), position_qty=Decimal("0"), open_buy_qty=Decimal("0"),
        open_buy_notional=Decimal("0"), inventory_utilization=0.0,
        regime_buy_factor=1.0, risk_buy_factor=1.0, config=cfg, instrument=inst,
    )
    res_half = calculate_grid(
        anchor=Decimal("50000"), price=Decimal("50000"), delta=Decimal("100"),
        equity=Decimal("10000"), position_qty=Decimal("0"), open_buy_qty=Decimal("0"),
        open_buy_notional=Decimal("0"), inventory_utilization=0.5,
        regime_buy_factor=1.0, risk_buy_factor=1.0, config=cfg, instrument=inst,
    )
    assert float(res_half.inventory_factor) == 0.75  # 1 - 0.5^2
    # qty 0.00533*0.75 = 0.004 -> quantized 0.004
    assert res_half.levels[0].qty == Decimal("0.004")
    assert res0.levels[0].qty == Decimal("0.005")


def test_calculate_grid_respects_remaining_budget_and_min_notional():
    cfg = GridConfig()
    inst = InstrumentConfig()
    # open buy notional eats budget -> fewer levels
    res = calculate_grid(
        anchor=Decimal("50000"), price=Decimal("50000"), delta=Decimal("100"),
        equity=Decimal("10000"), position_qty=Decimal("0"), open_buy_qty=Decimal("0.01"),
        open_buy_notional=Decimal("19800"), inventory_utilization=0.0,
        regime_buy_factor=1.0, risk_buy_factor=1.0, config=cfg, instrument=inst,
    )
    # remaining = 200 -> 0 levels
    assert res.levels == []
    # tiny equity -> qty below min_notional
    res2 = calculate_grid(
        anchor=Decimal("50000"), price=Decimal("50000"), delta=Decimal("100"),
        equity=Decimal("10"), position_qty=Decimal("0"), open_buy_qty=Decimal("0"),
        open_buy_notional=Decimal("0"), inventory_utilization=0.0,
        regime_buy_factor=1.0, risk_buy_factor=1.0, config=cfg, instrument=inst,
    )
    assert res2.levels == []


def test_calculate_grid_skips_bids_not_below_price():
    cfg = GridConfig()
    inst = InstrumentConfig()
    res = calculate_grid(
        anchor=Decimal("50000"), price=Decimal("49950"), delta=Decimal("100"),
        equity=Decimal("10000"), position_qty=Decimal("0"), open_buy_qty=Decimal("0"),
        open_buy_notional=Decimal("0"), inventory_utilization=0.0,
        regime_buy_factor=1.0, risk_buy_factor=1.0, config=cfg, instrument=inst,
    )
    # level 1 bid 49900 < 49950 kept
    assert res.levels[0].price == Decimal("49900.0")
    assert all(l.price < Decimal("49950") for l in res.levels)


def test_calculate_grid_buy_factor_zero_no_orders():
    cfg = GridConfig()
    inst = InstrumentConfig()
    res = calculate_grid(
        anchor=Decimal("50000"), price=Decimal("50000"), delta=Decimal("100"),
        equity=Decimal("10000"), position_qty=Decimal("0"), open_buy_qty=Decimal("0"),
        open_buy_notional=Decimal("0"), inventory_utilization=0.0,
        regime_buy_factor=0.0, risk_buy_factor=1.0, config=cfg, instrument=inst,
    )
    assert res.levels == []


def test_calculate_grid_skips_occupied_levels_and_rearms_after_sell():
    cfg = GridConfig()
    inst = InstrumentConfig()
    res = calculate_grid(
        anchor=Decimal("50000"), price=Decimal("50000"), delta=Decimal("100"),
        equity=Decimal("10000"), position_qty=Decimal("0"), open_buy_qty=Decimal("0"),
        open_buy_notional=Decimal("0"), inventory_utilization=0.0,
        regime_buy_factor=1.0, risk_buy_factor=1.0, config=cfg, instrument=inst,
        occupied_levels={1, 2},
    )
    levels = [l.level for l in res.levels]
    assert 1 not in levels and 2 not in levels
    assert levels[0] == 3
    assert len(levels) == 8
    assert levels[-1] == 10


def test_calculate_grid_budget_caps_ladder_not_level_count():
    cfg = GridConfig(max_levels=48, stress_drawdown=0.08, w_grid_max=1.0)
    inst = InstrumentConfig()
    res = calculate_grid(
        anchor=Decimal("47000"), price=Decimal("47000"), delta=Decimal("200"),
        equity=Decimal("6000"), position_qty=Decimal("0"), open_buy_qty=Decimal("0"),
        open_buy_notional=Decimal("0"), inventory_utilization=0.0,
        regime_buy_factor=1.0, risk_buy_factor=1.0, config=cfg, instrument=inst,
    )
    total = sum(l.qty * l.price for l in res.levels)
    assert total <= Decimal("6000")
    assert len(res.levels) >= 10


def test_fixed_qty_mode_scales_with_factors_and_can_gate():
    cfg = GridConfig(fixed_qty=Decimal("0.002"), w_grid_max=0.8, max_levels=100)
    inst = InstrumentConfig(min_notional=Decimal("40"))
    base = dict(
        anchor=Decimal("47000"), price=Decimal("47000"), delta=Decimal("38"),
        equity=Decimal("6000"), position_qty=Decimal("0"), open_buy_qty=Decimal("0"),
        open_buy_notional=Decimal("0"), inventory_utilization=0.0,
        config=cfg, instrument=inst,
    )
    res = calculate_grid(regime_buy_factor=1.0, risk_buy_factor=1.0, **base)
    assert res.levels[0].qty == Decimal("0.002")
    half = calculate_grid(regime_buy_factor=1.0, risk_buy_factor=0.5, **base)
    assert half.levels[0].qty == Decimal("0.001")
    zero = calculate_grid(regime_buy_factor=1.0, risk_buy_factor=0.0, **base)
    assert zero.levels == []
    # budget 4800 / (~0.002*47k=94) => ~51 levels
    assert 45 <= len(res.levels) <= 55


def test_actual_bid_respects_minimum_and_fixed_qty_is_never_increased():
    from apg.core.types import quantize_down, quantize_up

    for step in ("0.001", "0.0010", "0.00100"):
        assert quantize_down(Decimal("0.0019"), Decimal(step)) == Decimal("0.001")
        assert quantize_up(Decimal("0.0019"), Decimal(step)) == Decimal("0.002")

    inst = InstrumentConfig()
    for growth in (0.0, 0.1):
        cfg = GridConfig(fixed_qty=inst.min_qty, level_spacing_growth=growth, min_order_notional_floor=True)
        result = calculate_grid(
            Decimal("50000"), Decimal("50000"), inst.tick_size, Decimal("6000"),
            Decimal("0"), Decimal("0"), Decimal("0"), 0, 1, 1, cfg, inst,
        )
        assert result.levels == []


def test_low_inv_boost_step_and_cutoff():
    inst = InstrumentConfig(step_size=Decimal("0.001"), min_qty=Decimal("0.001"), min_notional=Decimal("50"))
    cfg = GridConfig(
        fixed_qty=Decimal("0.002"),
        w_grid_max=1.0,
        inventory_decay=False,
        low_inv_boost_max_util=0.15,
        low_inv_boost_mult=2.0,
        low_inv_boost_taper=False,
    )
    # Below threshold -> 2x (0.004)
    res_low = calculate_grid(
        Decimal("70000"), Decimal("70000"), Decimal("140"), Decimal("8000"),
        Decimal("0"), Decimal("0"), Decimal("0"), 0.05, 1.0, 1.0, cfg, inst,
    )
    assert res_low.levels and res_low.levels[0].qty == Decimal("0.004")

    # At or above threshold -> back to 1x (0.002)
    res_hi = calculate_grid(
        Decimal("70000"), Decimal("70000"), Decimal("140"), Decimal("8000"),
        Decimal("0.02"), Decimal("0"), Decimal("0"), 0.15, 1.0, 1.0, cfg, inst,
    )
    assert res_hi.levels and res_hi.levels[0].qty == Decimal("0.002")


def test_low_inv_boost_taper():
    inst = InstrumentConfig(step_size=Decimal("0.001"), min_qty=Decimal("0.001"), min_notional=Decimal("50"))
    cfg = GridConfig(
        fixed_qty=Decimal("0.002"),
        w_grid_max=1.0,
        inventory_decay=False,
        low_inv_boost_max_util=0.20,
        low_inv_boost_mult=2.0,
        low_inv_boost_taper=True,
    )
    # inv=0.0 -> 2.0x = 0.004
    r0 = calculate_grid(
        Decimal("70000"), Decimal("70000"), Decimal("140"), Decimal("8000"),
        Decimal("0"), Decimal("0"), Decimal("0"), 0.0, 1.0, 1.0, cfg, inst,
    )
    assert r0.levels[0].qty == Decimal("0.004")
    # inv=0.10 -> midpoint 1.5x = 0.003
    r_mid = calculate_grid(
        Decimal("70000"), Decimal("70000"), Decimal("140"), Decimal("8000"),
        Decimal("0.01"), Decimal("0"), Decimal("0"), 0.10, 1.0, 1.0, cfg, inst,
    )
    assert r_mid.levels[0].qty == Decimal("0.003")
    # inv=0.15 -> 1.25x = 0.0025 -> quantize_down to 0.002
    r_hi = calculate_grid(
        Decimal("70000"), Decimal("70000"), Decimal("140"), Decimal("8000"),
        Decimal("0.015"), Decimal("0"), Decimal("0"), 0.15, 1.0, 1.0, cfg, inst,
    )
    assert r_hi.levels[0].qty == Decimal("0.002")
