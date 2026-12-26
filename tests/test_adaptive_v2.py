"""Unit tests for APG V2 adaptive unified upgrades."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from apg.core.config import APGConfig, FillRateConfig, GridConfig, InstrumentConfig, RiskConfig
from apg.core.fill_rate import FillRateController
from apg.core.grid import calculate_grid, compute_delta
from apg.core.regime import Regime
from apg.core.risk import AccountState, RiskEngine, RiskInputs
from apg.core.strategy import StrategyCore
from apg.core.types import Bar, Fill, OrderKind, RiskState, Side
from helpers import make_test_config

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def test_fill_rate_low_fill_tighten_on_zero_fills():
    cfg = FillRateConfig(
        enabled=True,
        allow_low_fill_tighten=True,
        window_minutes=120,
        min_sample=3,
        f_target_per_hour=2.0,
        c_min=0.6,
        c_max=1.0,
        tighten_step=0.10,
        cooldown_minutes=30,
    )
    ctrl = FillRateController(cfg)

    def _profit(s: float) -> float:
        return s / 50000.0 - 0.0002

    # First call starts clock; before window_minutes elapses, 0 fills should not tighten yet
    f0 = ctrl.update(T0, [], 200.0, 1.0, 50.0, 1000.0, _profit, 0.001)
    assert f0 == 1.0
    f1 = ctrl.update(T0 + timedelta(minutes=60), [], 200.0, 1.0, 50.0, 1000.0, _profit, 0.001)
    assert f1 == 1.0

    # After full window_minutes with 0 fills, controller tightens by tighten_step (10% -> 0.9)
    f2 = ctrl.update(T0 + timedelta(minutes=120), [], 200.0, 1.0, 50.0, 1000.0, _profit, 0.001)
    assert abs(f2 - 0.9) < 1e-9
    assert ctrl.history[-1].reason == "tighten"
    assert ctrl.history[-1].window_fills == 0


def test_compute_delta_with_pct_floor_inv_and_weekend():
    cfg = GridConfig(k_atr=0.5, delta_min_pct=0.002, delta_max_pct=0.02, c_long=0.0)
    inst = InstrumentConfig()
    # ATR tiny -> clamped to delta_min_pct * price = 0.002 * 50000 = 100
    d_floor, _, dmin, _ = compute_delta(
        atr=10.0, price=50000.0, fill_factor=1.0, regime_factor=1.0,
        avg_spread=1.0, sigma_long=0.0, config=cfg, instrument=inst,
    )
    assert float(dmin) == 100.0
    assert float(d_floor) == 100.0

    # Normal ATR -> inv_factor and weekend_factor scale cleanly
    d_base, *_ = compute_delta(
        atr=400.0, price=50000.0, fill_factor=1.0, regime_factor=1.0,
        avg_spread=1.0, sigma_long=0.0, config=cfg, instrument=inst,
        inv_factor=1.0, weekend_factor=1.0,
    )
    d_scaled, *_ = compute_delta(
        atr=400.0, price=50000.0, fill_factor=1.0, regime_factor=1.0,
        avg_spread=1.0, sigma_long=0.0, config=cfg, instrument=inst,
        inv_factor=1.5, weekend_factor=0.8,
    )
    assert abs(float(d_scaled) - float(d_base) * 1.2) < 1e-4


def test_progressive_grid_risk_budget_and_price_dedup():
    cfg = GridConfig(
        w_grid_max=1.0,
        stress_drawdown=0.15,
        grid_bottom_drawdown=0.25,
        level_spacing_growth=0.10,
        max_levels=45,
        inventory_decay=False,
        price_dedup_gap_frac=0.70,
        min_order_notional_floor=True,
    )
    inst = InstrumentConfig(min_notional=Decimal("50"))
    res = calculate_grid(
        anchor=Decimal("50000"),
        price=Decimal("50000"),
        delta=Decimal("100"),  # 0.20% first step
        equity=Decimal("6000"),
        position_qty=Decimal("0"),
        open_buy_qty=Decimal("0"),
        open_buy_notional=Decimal("0"),
        inventory_utilization=0.0,
        regime_buy_factor=1.0,
        risk_buy_factor=1.0,
        config=cfg,
        instrument=inst,
    )
    # Progressive steps strictly grow across deeper levels
    assert len(res.levels) >= 15
    assert res.levels[0].spacing == Decimal("100")
    assert res.levels[5].spacing > res.levels[0].spacing
    assert sum(l.qty * l.price for l in res.levels) <= Decimal("6000")
    # Deepest bid stays above structural floor anchor * (1 - 0.25) = 37500
    assert all(l.price >= Decimal("37500") for l in res.levels)

    # Price dedup skips levels near an open lot price even if delta changes
    occupied_price = res.levels[0].price
    res_dedup = calculate_grid(
        anchor=Decimal("50000"),
        price=Decimal("50000"),
        delta=Decimal("105"),  # shifted delta
        equity=Decimal("6000"),
        position_qty=Decimal("0.005"),
        open_buy_qty=Decimal("0"),
        open_buy_notional=Decimal("0"),
        inventory_utilization=0.05,
        regime_buy_factor=1.0,
        risk_buy_factor=1.0,
        config=cfg,
        instrument=inst,
        open_lot_prices=[occupied_price],
    )
    assert all(abs(l.price - occupied_price) >= l.spacing * Decimal("0.70") for l in res_dedup.levels)


def test_min_order_notional_floor_prevents_zero_quantization():
    cfg = GridConfig(
        w_grid_max=1.0,
        stress_drawdown=0.18,
        inventory_decay=False,
        min_order_notional_floor=True,
    )
    inst = InstrumentConfig(min_notional=Decimal("50"), step_size=Decimal("0.001"))
    # q_notional = 6000 * 100 / (0.18 * 80000) = 41.67 USDC -> qty_raw ~ 0.00052 < 0.001
    res = calculate_grid(
        anchor=Decimal("80000"),
        price=Decimal("80000"),
        delta=Decimal("100"),
        equity=Decimal("6000"),
        position_qty=Decimal("0"),
        open_buy_qty=Decimal("0"),
        open_buy_notional=Decimal("0"),
        inventory_utilization=0.0,
        regime_buy_factor=0.8,
        risk_buy_factor=1.0,
        config=cfg,
        instrument=inst,
    )
    assert len(res.levels) > 0
    assert res.levels[0].qty == Decimal("0.001")
    assert res.levels[0].qty * Decimal("80000") >= inst.min_notional


def test_risk_extreme_vol_atr_guard():
    eng = RiskEngine(
        RiskConfig(high_risk_vol_percentile=0.95, extreme_vol_min_atr_ratio=0.015),
        GridConfig(),
        InstrumentConfig(),
    )
    acc = AccountState(
        equity=Decimal("6000"),
        available_margin=Decimal("5500"),
        position_qty=Decimal("0"),
        avg_entry_price=Decimal("0"),
        mark_price=Decimal("50000"),
        initial_equity=Decimal("6000"),
    )
    # High percentile (0.98) but small absolute ATR (0.004 < 0.015) -> does NOT trigger extreme_vol HIGH_RISK
    ev_calm = eng.evaluate(
        RiskInputs(
            account=acc,
            close_price=Decimal("50000"),
            grid_bottom=Decimal("35000"),
            daily_atr=Decimal("1500"),
            vol_percentile=0.98,
            regime=Regime.EXTREME_VOL,
            atr_ratio=0.004,
        )
    )
    assert "extreme_vol" not in ev_calm.reasons
    assert ev_calm.state is not RiskState.HIGH_RISK

    # High percentile AND huge absolute ATR (0.02 >= 0.015) -> triggers HIGH_RISK
    ev_crash = eng.evaluate(
        RiskInputs(
            account=acc,
            close_price=Decimal("50000"),
            grid_bottom=Decimal("35000"),
            daily_atr=Decimal("1500"),
            vol_percentile=0.98,
            regime=Regime.EXTREME_VOL,
            atr_ratio=0.02,
        )
    )
    assert "extreme_vol" in ev_crash.reasons
    assert ev_crash.state is RiskState.HIGH_RISK


def test_ema_band_lower_locks_with_inventory_and_tracks_exact_min_when_flat():
    cfg = make_test_config()
    cfg.grid.anchor_policy = "ema_band_lower"
    cfg.grid.anchor_band_ema_minutes = [60, 120, 240]
    cfg.grid.anchor_band_cap_by_price = True
    core = StrategyCore(cfg)

    # Timeframe mapping: 5m -> (12, 24, 48) bars
    assert [e._period for e in core.anchor_band_emas] == [12, 24, 48]

    # Feed 40 steady bars at 50000 to warm up
    ts = T0
    for _ in range(40):
        core.on_indicator_bar(Bar(ts=ts, open=50000, high=50150, low=49850, close=50000), ts_close=ts + timedelta(minutes=5))
        ts += timedelta(minutes=5)
    assert core.warmup_ready
    anchor_initial = core.anchor_price
    assert anchor_initial == Decimal("50000.0")

    # Open a lot -> anchor must stay LOCKED even if price & all band EMAs surge
    core.on_fill(
        Fill(
            ts=ts,
            client_order_id="E1",
            side=Side.BUY,
            price=Decimal("49800"),
            qty=Decimal("0.004"),
            kind=OrderKind.ENTRY,
            level=1,
            entry_spacing=Decimal("100"),
            order_id="E1",
        )
    )
    for _ in range(30):
        core.on_indicator_bar(Bar(ts=ts, open=54000, high=54150, low=53850, close=54000), ts_close=ts + timedelta(minutes=5))
        ts += timedelta(minutes=5)
    assert core.anchor_price == anchor_initial

    # Close the lot -> now flat -> anchor tracks min(EMA1h, EMA2h, EMA4h, close) with NO hysteresis
    lot_id = core.ledger.open_lots()[0].lot_id
    core.on_fill(
        Fill(
            ts=ts,
            client_order_id="X1",
            side=Side.SELL,
            price=Decimal("54000"),
            qty=Decimal("0.004"),
            kind=OrderKind.EXIT,
            lot_id=lot_id,
            order_id="X1",
        )
    )
    core.on_indicator_bar(Bar(ts=ts, open=54000, high=54150, low=53850, close=54000), ts_close=ts + timedelta(minutes=5))
    expected = min(e.value for e in core.anchor_band_emas)
    assert core.anchor_price is not None
    assert abs(float(core.anchor_price) - expected) <= 0.1
    assert core.anchor_price > anchor_initial


def test_ema_band_lower_v_bounce_uses_middle_2h_ema_and_maps_timeframes():
    for tf, expected_periods in [("1m", [60, 120, 240]), ("5m", [12, 24, 48]), ("15m", [4, 8, 16])]:
        c = make_test_config()
        c.indicators.indicator_timeframe = tf  # type: ignore[assignment]
        c.grid.anchor_policy = "ema_band_lower"
        c.grid.anchor_band_ema_minutes = [60, 120, 240]
        assert [e._period for e in StrategyCore(c).anchor_band_emas] == expected_periods

    # Construct a V-shaped drop + bounce where EMA2h is strictly lower than both EMA1h and EMA4h
    cfg = make_test_config()
    cfg.grid.anchor_policy = "ema_band_lower"
    cfg.grid.anchor_band_ema_minutes = [60, 120, 240]
    cfg.grid.anchor_band_cap_by_price = True
    core = StrategyCore(cfg)
    ts = T0
    for px in [50000.0] * 100 + [46000.0] * 12 + [51000.0] * 5:
        core.on_indicator_bar(Bar(ts=ts, open=px, high=px + 20, low=px - 20, close=px), ts_close=ts + timedelta(minutes=5))
        ts += timedelta(minutes=5)
    e1h, e2h, e4h = [e.value for e in core.anchor_band_emas]
    assert e1h is not None and e2h is not None and e4h is not None
    assert e2h < e1h and e2h < e4h, f"expected EMA2h lowest in V-bounce, got {e1h:.1f}, {e2h:.1f}, {e4h:.1f}"
    assert core.anchor_price is not None
    assert abs(float(core.anchor_price) - e2h) <= 0.1


def test_ema_band_lower_runner_only_reanchor_follows_config():
    # When runner_allow_reanchor_when_only_runners=False, anchor stays locked even with only runner(s) open
    cfg_lock = make_test_config()
    cfg_lock.grid.anchor_policy = "ema_band_lower"
    cfg_lock.profit.runner_enabled = True
    cfg_lock.profit.runner_min_drop_pct = 0.01
    cfg_lock.profit.runner_level_mod = 1
    cfg_lock.profit.runner_max_budget_frac = 0.25
    cfg_lock.profit.runner_allow_reanchor_when_only_runners = False
    core_lock = StrategyCore(cfg_lock)
    ts = T0
    for _ in range(30):
        core_lock.on_indicator_bar(Bar(ts=ts, open=45000, high=45100, low=44900, close=45000), ts_close=ts + timedelta(minutes=5))
        ts += timedelta(minutes=5)
    core_lock.anchor_price = Decimal("45000.0")
    lot_only = core_lock.on_fill(
        Fill(ts=ts, client_order_id="RL1", side=Side.BUY, price=Decimal("43200"), qty=Decimal("0.010"),
             kind=OrderKind.ENTRY, level=1, entry_spacing=Decimal("200"), order_id="RL1")
    )
    assert lot_only is not None and lot_only.is_runner
    for _ in range(25):
        core_lock.on_indicator_bar(Bar(ts=ts, open=47000, high=47100, low=46900, close=47000), ts_close=ts + timedelta(minutes=5))
        ts += timedelta(minutes=5)
    assert core_lock.anchor_price == Decimal("45000.0")

    # When runner_allow_reanchor_when_only_runners=True (default):
    # locked while normal lot + runner are open, unlocks once only runner(s) remain
    cfg = make_test_config()
    cfg.grid.anchor_policy = "ema_band_lower"
    cfg.profit.runner_enabled = True
    cfg.profit.runner_min_drop_pct = 0.01
    cfg.profit.runner_level_mod = 1
    cfg.profit.runner_max_budget_frac = 0.20
    assert cfg.profit.runner_allow_reanchor_when_only_runners is True
    core = StrategyCore(cfg)
    ts = T0
    for _ in range(30):
        core.on_indicator_bar(Bar(ts=ts, open=45000, high=45100, low=44900, close=45000), ts_close=ts + timedelta(minutes=5))
        ts += timedelta(minutes=5)
    core.anchor_price = Decimal("45000.0")

    # Open both a normal lot (shallow) and a runner (deep)
    lot_norm = core.on_fill(
        Fill(ts=ts, client_order_id="N1", side=Side.BUY, price=Decimal("44900"), qty=Decimal("0.005"),
             kind=OrderKind.ENTRY, level=1, entry_spacing=Decimal("100"), order_id="N1")
    )
    lot_run = core.on_fill(
        Fill(ts=ts, client_order_id="R1", side=Side.BUY, price=Decimal("43200"), qty=Decimal("0.010"),
             kind=OrderKind.ENTRY, level=2, entry_spacing=Decimal("200"), order_id="R1")
    )
    assert lot_norm is not None and not lot_norm.is_runner
    assert lot_run is not None and lot_run.is_runner

    # With normal lot still open, anchor stays locked even if price rallies
    for _ in range(10):
        core.on_indicator_bar(Bar(ts=ts, open=47000, high=47100, low=46900, close=47000), ts_close=ts + timedelta(minutes=5))
        ts += timedelta(minutes=5)
    assert core.anchor_price == Decimal("45000.0")

    # Close normal lot; only runner remains -> anchor unlocks upward to min(EMA, close)
    core.on_fill(
        Fill(ts=ts, client_order_id="XN1", side=Side.SELL, price=Decimal("47000"), qty=lot_norm.remaining_qty,
             kind=OrderKind.EXIT, lot_id=lot_norm.lot_id, order_id="XN1")
    )
    core.drain_events()
    for _ in range(15):
        core.on_indicator_bar(Bar(ts=ts, open=47000, high=47100, low=46900, close=47000), ts_close=ts + timedelta(minutes=5))
        ts += timedelta(minutes=5)
    expected = min(e.value for e in core.anchor_band_emas)
    assert core.anchor_price > Decimal("45000.0")
    assert abs(float(core.anchor_price) - expected) <= 0.1
    assert any(ev[1] == "anchor_band_up_runner_only" for ev in core.drain_events())


def test_ema_band_lower_down_while_holding_monotonic_step_and_cooldown():
    cfg = make_test_config()
    cfg.grid.anchor_policy = "ema_band_lower"
    cfg.grid.anchor_down_while_holding = True
    cfg.grid.anchor_down_step_pct = 0.02
    cfg.grid.anchor_down_cooldown_minutes = 30
    cfg.grid.price_dedup_gap_frac = 0.5
    core = StrategyCore(cfg)
    ts = T0
    for _ in range(60):
        core.on_indicator_bar(Bar(ts=ts, open=50000, high=50100, low=49900, close=50000), ts_close=ts + timedelta(minutes=5))
        ts += timedelta(minutes=5)
    assert core.anchor_price == Decimal("50000.0")

    lot = core.on_fill(
        Fill(ts=ts, client_order_id="E1", side=Side.BUY, price=Decimal("49900"), qty=Decimal("0.005"),
             kind=OrderKind.ENTRY, level=1, entry_spacing=Decimal("100"), order_id="E1")
    )
    assert lot is not None and not lot.is_runner

    # Push price up -> anchor must NEVER move up while holding a normal lot
    for _ in range(10):
        core.on_indicator_bar(Bar(ts=ts, open=54000, high=54100, low=53900, close=54000), ts_close=ts + timedelta(minutes=5))
        ts += timedelta(minutes=5)
    assert core.anchor_price == Decimal("50000.0")

    # Drop 1% (below 2% step) -> anchor stays locked
    core.on_indicator_bar(Bar(ts=ts, open=49500, high=49550, low=49450, close=49500), ts_close=ts + timedelta(minutes=5))
    ts += timedelta(minutes=5)
    assert core.anchor_price == Decimal("50000.0")

    # Drop 3% (48500, >= 2% below 50000) -> ratchets down to min(EMA, close) = 48500
    core.drain_events()
    core.on_indicator_bar(Bar(ts=ts, open=48500, high=48550, low=48450, close=48500), ts_close=ts + timedelta(minutes=5))
    ts_first_down = ts + timedelta(minutes=5)
    ts += timedelta(minutes=5)
    assert core.anchor_price == Decimal("48500.0")
    assert any(ev[1] == "anchor_band_down_holding" for ev in core.drain_events())

    # Immediate extra 3% drop within 30m cooldown -> stays locked
    core.on_indicator_bar(Bar(ts=ts, open=47000, high=47050, low=46950, close=47000), ts_close=ts + timedelta(minutes=5))
    ts += timedelta(minutes=5)
    assert core.anchor_price == Decimal("48500.0")

    # After 30m cooldown -> ratchets down again
    ts_after_cd = ts_first_down + timedelta(minutes=30)
    core.on_indicator_bar(Bar(ts=ts_after_cd, open=47000, high=47050, low=46950, close=47000), ts_close=ts_after_cd)
    assert core.anchor_price == Decimal("47000.0")

    # Close lot -> flat unlocks both ways and resets cooldown
    core.on_fill(
        Fill(ts=ts_after_cd, client_order_id="X1", side=Side.SELL, price=Decimal("52000"), qty=lot.remaining_qty,
             kind=OrderKind.EXIT, lot_id=lot.lot_id, order_id="X1")
    )
    assert core._last_anchor_down_ts is not None
    core.on_indicator_bar(Bar(ts=ts_after_cd + timedelta(minutes=5), open=52000, high=52100, low=51900, close=52000),
                          ts_close=ts_after_cd + timedelta(minutes=10))
    assert core._last_anchor_down_ts is None
    assert core.anchor_price > Decimal("47000.0")


def test_runner_lot_retains_dip_inventory_above_anchor_and_respects_cap():
    cfg = make_test_config()
    cfg.grid.anchor_policy = "elastic"
    cfg.profit.runner_enabled = True
    cfg.profit.runner_min_drop_pct = 0.02
    cfg.profit.runner_level_mod = 3
    cfg.profit.runner_max_budget_frac = 0.15  # 6000 * 0.15 = 900 USDC cap
    cfg.profit.runner_target_mode = "anchor_plus_ladder"
    cfg.profit.runner_tp_base_pct = 0.01  # +1% above anchor -> 45450
    cfg.profit.runner_tp_step_pct = 0.015  # +2.5% -> 46125, +4.0% -> 46800
    cfg.profit.runner_tp_max_above_anchor_pct = 0.05  # cap 47250
    cfg.profit.runner_allow_reanchor_when_only_runners = True
    core = StrategyCore(cfg)

    ts = T0
    for _ in range(30):
        core.on_indicator_bar(Bar(ts=ts, open=45000, high=45100, low=44900, close=45000), ts_close=ts + timedelta(minutes=5))
        ts += timedelta(minutes=5)
    core.anchor_price = Decimal("45000")

    # Shallow level (level=3, drop=0.5% < 2%) -> NOT a runner
    lot_shallow = core.on_fill(
        Fill(ts=ts, client_order_id="E1", side=Side.BUY, price=Decimal("44775"), qty=Decimal("0.005"),
             kind=OrderKind.ENTRY, level=3, entry_spacing=Decimal("100"), order_id="E1")
    )
    assert lot_shallow is not None and not lot_shallow.is_runner

    # Deep level (level=6, drop=4% >= 2%) -> Runner #1, targets 45000 * 1.01 = 45450
    lot_r1 = core.on_fill(
        Fill(ts=ts, client_order_id="E2", side=Side.BUY, price=Decimal("43200"), qty=Decimal("0.010"),
             kind=OrderKind.ENTRY, level=6, entry_spacing=Decimal("200"), order_id="E2")
    )
    assert lot_r1 is not None and lot_r1.is_runner
    assert abs(float(lot_r1.target_price) - 45450.0) <= 0.2

    # Deep level (level=9, drop=6.7% >= 2%) -> Runner #2, targets 45000 * 1.025 = 46125
    lot_r2 = core.on_fill(
        Fill(ts=ts, client_order_id="E3", side=Side.BUY, price=Decimal("42000"), qty=Decimal("0.010"),
             kind=OrderKind.ENTRY, level=9, entry_spacing=Decimal("250"), order_id="E3")
    )
    assert lot_r2 is not None and lot_r2.is_runner
    assert abs(float(lot_r2.target_price) - 46125.0) <= 0.2

    # Runner #3 would push runner notional = 432 + 420 + 410 = 1262 > 900 cap -> normal lot instead!
    lot_capped = core.on_fill(
        Fill(ts=ts, client_order_id="E4", side=Side.BUY, price=Decimal("41000"), qty=Decimal("0.010"),
             kind=OrderKind.ENTRY, level=12, entry_spacing=Decimal("300"), order_id="E4")
    )
    assert lot_capped is not None and not lot_capped.is_runner
    assert lot_capped.target_price < Decimal("45000")

    # Close the two normal lots; only runners remain -> elastic allows anchor to track upward
    for l in (lot_shallow, lot_capped):
        core.on_fill(
            Fill(ts=ts, client_order_id=f"X_{l.lot_id}", side=Side.SELL, price=Decimal("45000"),
                 qty=l.remaining_qty, kind=OrderKind.EXIT, lot_id=l.lot_id, order_id=f"X_{l.lot_id}")
        )
    for _ in range(25):
        core.on_indicator_bar(Bar(ts=ts, open=47000, high=47100, low=46900, close=47000), ts_close=ts + timedelta(minutes=5))
        ts += timedelta(minutes=5)
    assert core.anchor_price > Decimal("45000")

