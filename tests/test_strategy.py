from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from apg.core.config import APGConfig, FillRateConfig, InstrumentConfig, ProfitConfig, RiskConfig
from apg.core.regime import Regime
from apg.core.risk import AccountState
from apg.core.strategy import StrategyCore
from apg.core.types import Bar, Fill, OrderKind, RiskState, Side, TPState

T0 = datetime(2025, 1, 1, tzinfo=timezone.utc)


def _ready_strategy(config: APGConfig | None = None) -> StrategyCore:
    s = StrategyCore(config or APGConfig())
    s.warmup_ready = True
    s.anchor_price = Decimal("50000")
    s.delta = Decimal("100")
    s.last_ref_price = Decimal("50000")
    s.last_close = Decimal("50000")
    s.last_atr = Decimal("125")  # fast rise threshold 1.5 * 125 = 187.5
    s.last_atr_ratio = 0.0025
    s.last_sigma = 0.0
    s.last_vol_pct = 0.5
    s.last_adx = 30.0
    s.current_regime = Regime.RANGE
    return s


def _buy_fill(price="50000", qty="0.005", spacing="100", order_id="E1", ts=T0):
    return Fill(
        ts=ts,
        client_order_id=order_id,
        side=Side.BUY,
        price=Decimal(price),
        qty=Decimal(qty),
        kind=OrderKind.ENTRY,
        level=1,
        entry_spacing=Decimal(spacing),
        order_id=order_id,
    )


def _account(**kw):
    defaults = dict(
        equity=Decimal("10000"),
        available_margin=Decimal("8000"),
        position_qty=Decimal("0"),
        avg_entry_price=Decimal("0"),
        mark_price=Decimal("50000"),
        liquidation_price=None,
        initial_equity=Decimal("10000"),
    )
    defaults.update(kw)
    return AccountState(**defaults)


def test_warmup_not_ready_returns_no_intents():
    s = StrategyCore(APGConfig())
    assert s.desired_intents() == []


def test_desired_intents_builds_buy_ladder():
    cfg = APGConfig()
    cfg.execution.entry_near_count = 10
    cfg.execution.entry_min_gap_pct = 0.0
    s = _ready_strategy(cfg)
    s.evaluate_risk(_account(), ts=T0)
    intents = s.desired_intents()
    assert len(intents) == 10
    assert all(i.kind is OrderKind.ENTRY and i.side is Side.BUY for i in intents)
    assert intents[0].price == Decimal("49900.0")
    assert intents[0].qty == Decimal("0.005")
    assert intents[0].entry_spacing == Decimal("100")


def test_risk_high_risk_blocks_new_buys():
    s = _ready_strategy()
    s.evaluate_risk(_account(position_qty=Decimal("0.4")), ts=T0)
    assert s.risk_state is RiskState.HIGH_RISK
    assert s.desired_intents() == []


def test_entry_fill_sets_anchor_and_target():
    s = _ready_strategy()
    s.evaluate_risk(_account(), ts=T0)
    lot = s.on_fill(_buy_fill(price="49900", qty="0.005", spacing="100"))
    assert lot is not None
    # fill_anchor: anchor follows fill price
    assert s.anchor_price == Decimal("49900")
    # g = clamp(0.6*0.0025)=0.0015 ; cap = 100/49900-0.0005 = 0.001504 ; g=0.0015
    assert abs(float(lot.target_profit_rate) - 0.0015) < 1e-9
    # target = 49900 * 1.0015 = 49974.85 -> ceil tick 0.1 = 49974.9
    assert lot.target_price == Decimal("49974.9")
    events = s.drain_events()
    assert any(e[1] == "lot_opened" for e in events)
    assert any(e[1] == "anchor_fill" for e in events)


def test_coupling_floor_override_event():
    s = _ready_strategy()
    s.evaluate_risk(_account(), ts=T0)
    # spacing 50 -> cap = 50/50000 - 0.0005 = 0.0005 < g_min 0.001
    lot = s.on_fill(_buy_fill(price="50000", qty="0.005", spacing="50"))
    assert lot.target_profit_rate == Decimal("0.001")
    events = s.drain_events()
    assert any(e[1] == "coupling_floor_override" for e in events)


def test_active_lot_creates_sell_intent_and_exit_fill():
    s = _ready_strategy()
    s.evaluate_risk(_account(), ts=T0)
    lot = s.on_fill(_buy_fill())
    s.on_price(T0 + timedelta(minutes=1), 50300.0)
    assert lot.tp_state is TPState.ACTIVE
    # post-only sell must sit above current price: max(target, ceil(price))
    assert lot.sell_price == Decimal("50300.0")
    intents = s.desired_intents()
    sells = [i for i in intents if i.kind is OrderKind.EXIT]
    assert len(sells) == 1
    assert sells[0].lot_id == lot.lot_id
    assert sells[0].price == lot.sell_price
    assert sells[0].qty == lot.remaining_qty

    exit_fill = Fill(
        ts=T0 + timedelta(minutes=2),
        client_order_id="X1",
        side=Side.SELL,
        price=lot.target_price,
        qty=Decimal("0.005"),
        kind=OrderKind.EXIT,
        lot_id=lot.lot_id,
    )
    s.on_fill(exit_fill)
    assert s.ledger.open_lots() == []
    assert s.ledger.realized_pnl > 0


def test_sell_delay_waits_in_fast_rise_uptrend_then_pullback():
    s = _ready_strategy()
    s.current_regime = Regime.UP_TREND
    s._ind_closes.extend([50000.0, 50100.0, 50200.0, 50400.0])  # rise 400 >= 187.5
    s.evaluate_risk(_account(), ts=T0)
    lot = s.on_fill(_buy_fill(price="50000", qty="0.005", spacing="100"))
    # target 50000*1.0015=50075 -> 50075.0
    assert lot.target_price == Decimal("50075.0")
    s.on_price(T0 + timedelta(minutes=1), 50080.0)
    assert lot.tp_state is TPState.WAIT_PULLBACK
    assert lot.high_water == Decimal("50080")
    # no sell intent while waiting
    assert not [i for i in s.desired_intents() if i.kind is OrderKind.EXIT]

    # new high
    s.on_price(T0 + timedelta(minutes=2), 50500.0)
    assert lot.high_water == Decimal("50500")
    # pullback 0.5*ATR = 62.5 -> 50437.5 triggers
    s.on_price(T0 + timedelta(minutes=3), 50437.5)
    assert lot.tp_state is TPState.ACTIVE
    assert lot.sell_price == Decimal("50437.5")
    events = s.drain_events()
    reasons = [e[2].get("reason") for e in events if e[1] == "tp_active"]
    assert "pullback" in reasons


def test_sell_delay_activates_when_falling_back_below_target():
    s = _ready_strategy()
    s.current_regime = Regime.UP_TREND
    s._ind_closes.extend([50000.0, 50100.0, 50200.0, 50400.0])
    s.evaluate_risk(_account(), ts=T0)
    lot = s.on_fill(_buy_fill())
    s.on_price(T0 + timedelta(minutes=1), 50080.0)
    assert lot.tp_state is TPState.WAIT_PULLBACK
    s.on_price(T0 + timedelta(minutes=2), 50070.0)  # below target 50075
    assert lot.tp_state is TPState.ACTIVE
    assert lot.sell_price == lot.target_price
    events = s.drain_events()
    assert any(e[1] == "tp_active" and e[2]["reason"] == "fell_below_target" for e in events)


def test_sell_delay_timeout():
    s = _ready_strategy()
    s.current_regime = Regime.UP_TREND
    s._ind_closes.extend([50000.0, 50100.0, 50200.0, 50400.0])
    s.evaluate_risk(_account(), ts=T0)
    lot = s.on_fill(_buy_fill())
    t = T0 + timedelta(minutes=1)
    s.on_price(t, 50080.0)
    assert lot.tp_state is TPState.WAIT_PULLBACK
    s.on_price(t + timedelta(minutes=61), 50090.0)
    assert lot.tp_state is TPState.ACTIVE
    events = s.drain_events()
    assert any(e[1] == "tp_active" and e[2]["reason"] == "timeout" for e in events)


def test_sell_delay_disabled_sells_immediately():
    cfg = APGConfig()
    cfg.sell_delay.enabled = False
    s = _ready_strategy(cfg)
    s.current_regime = Regime.UP_TREND
    s._ind_closes.extend([50000.0, 50100.0, 50200.0, 50400.0])
    s.evaluate_risk(_account(), ts=T0)
    lot = s.on_fill(_buy_fill())
    s.on_price(T0 + timedelta(minutes=1), 50080.0)
    assert lot.tp_state is TPState.ACTIVE


def test_sell_delay_not_triggered_without_fast_rise():
    s = _ready_strategy()
    s.current_regime = Regime.UP_TREND
    s._ind_closes.extend([50000.0, 50010.0, 50020.0, 50040.0])  # slow rise
    s.evaluate_risk(_account(), ts=T0)
    lot = s.on_fill(_buy_fill())
    s.on_price(T0 + timedelta(minutes=1), 50080.0)
    assert lot.tp_state is TPState.ACTIVE


def test_regime_exit_activates_waiting_lot():
    s = _ready_strategy()
    s.current_regime = Regime.UP_TREND
    s._ind_closes.extend([50000.0, 50100.0, 50200.0, 50400.0])
    s.evaluate_risk(_account(), ts=T0)
    lot = s.on_fill(_buy_fill())
    s.on_price(T0 + timedelta(minutes=1), 50080.0)
    assert lot.tp_state is TPState.WAIT_PULLBACK
    s.current_regime = Regime.RANGE
    s.drain_events()
    s._activate_lot(lot, T0 + timedelta(minutes=2), "regime_exit")
    assert lot.tp_state is TPState.ACTIVE


def test_reconcile_mismatch_event():
    s = _ready_strategy()
    s.evaluate_risk(_account(), ts=T0)
    s.on_fill(_buy_fill(qty="0.005"))
    assert s.reconcile(Decimal("0.005"), ts=T0) is True
    assert s.reconcile(Decimal("0.004"), ts=T0) is False
    events = s.drain_events()
    assert any(e[1] == "reconcile_mismatch" for e in events)


def test_position_from_lots():
    s = _ready_strategy()
    s.evaluate_risk(_account(), ts=T0)
    s.on_fill(_buy_fill(price="50000", qty="0.005", order_id="E1"))
    s.on_fill(_buy_fill(price="49900", qty="0.005", order_id="E2"))
    qty, avg = s.position_from_lots()
    assert qty == Decimal("0.01")
    assert avg == Decimal("49950")


def test_config_validation():
    with pytest.raises(ValueError):
        APGConfig(fill_rate=FillRateConfig(c_min=1.5, c_max=2.0))
    with pytest.raises(ValueError):
        APGConfig(risk=RiskConfig(warning_inventory_utilization=1.0, high_risk_inventory_utilization=0.5))
    with pytest.raises(ValueError):
        APGConfig(instrument=InstrumentConfig(leverage=0))
    assert APGConfig().instrument.leverage == 3
    assert APGConfig().instrument.margin_mode == "isolated"


def test_fixed_anchor_never_moves():
    cfg = APGConfig()
    cfg.grid.anchor_policy = "fixed"
    s = StrategyCore(cfg)
    s._update_anchor(Decimal("50000"), Decimal("100"), T0)
    assert s.anchor_price == Decimal("50000.0")
    s._update_anchor(Decimal("55000"), Decimal("100"), T0 + timedelta(minutes=5))
    assert s.anchor_price == Decimal("50000.0")


def test_fixed_anchor_price_overrides_market_and_restored_anchor():
    cfg = APGConfig()
    cfg.grid.anchor_policy = "fixed"
    cfg.grid.fixed_anchor_price = Decimal("48500")
    s = StrategyCore(cfg)
    s._update_anchor(Decimal("50000"), Decimal("100"), T0)
    assert s.anchor_price == Decimal("48500.0")
    s._update_anchor(Decimal("55000"), Decimal("100"), T0 + timedelta(minutes=5))
    assert s.anchor_price == Decimal("48500.0")
    # 重启后从 SQLite 恢复的旧锚点也必须被配置固定值覆盖
    s.anchor_price = Decimal("44000.0")
    s._update_anchor(Decimal("43900"), Decimal("100"), T0 + timedelta(minutes=10))
    assert s.anchor_price == Decimal("48500.0")


def test_fixed_anchor_price_requires_positive():
    cfg = APGConfig()
    cfg.grid.anchor_policy = "fixed"
    cfg.grid.fixed_anchor_price = Decimal("0")
    with pytest.raises(ValueError):
        APGConfig.model_validate(cfg.model_dump())


def test_cycle_anchor_follows_only_when_flat():
    cfg = APGConfig()
    cfg.grid.anchor_policy = "cycle"
    s = StrategyCore(cfg)
    s._update_anchor(Decimal("50000"), Decimal("100"), T0)
    s._update_anchor(Decimal("51000"), Decimal("100"), T0 + timedelta(minutes=5))
    assert s.anchor_price == Decimal("51000.0")
    # open a lot -> anchor freezes
    s.evaluate_risk(_account(), ts=T0)
    s.on_fill(_buy_fill(price="50500", qty="0.005", spacing="100"))
    s._update_anchor(Decimal("52000"), Decimal("100"), T0 + timedelta(minutes=10))
    assert s.anchor_price == Decimal("51000.0")


def test_anchor_offset_atr_daily():
    cfg = APGConfig()
    cfg.grid.anchor_offset_atr_daily = 0.6
    cfg.indicators.indicator_timeframe = "5m"
    s = StrategyCore(cfg)
    s.last_atr = 126.877  # daily ATR frac = 126.877/47306 * sqrt(288) = 4.55%
    s._update_anchor(Decimal("47306"), Decimal("100"), T0)
    expected = Decimal("47306") * (Decimal("1") - Decimal("0.6") * Decimal("0.0455"))
    assert abs(float(s.anchor_price) - float(expected)) < 20


def test_tp_spacing_mult_allows_multi_grid_target():
    from apg.core.profit import apply_spacing_coupling
    cfg = ProfitConfig(cost_buffer=0.0005, tp_spacing_mult=2.0)
    g = apply_spacing_coupling(Decimal("0.01"), Decimal("2"), Decimal("100"), cfg)
    # cap = 2*2/100 - 0.0005 = 0.0395
    assert g == Decimal("0.01")


def test_occupied_level_not_rearmed_until_lot_closed():
    cfg = APGConfig()
    cfg.grid.anchor_policy = "fixed"
    cfg.grid.fixed_delta_pct = 0.01
    cfg.grid.max_levels = 5
    cfg.profit.k_a = 0.0
    cfg.profit.g_min = 0.002
    cfg.profit.g_max = 0.002
    s = _ready_strategy(cfg)
    s.anchor_price = Decimal("50000")
    s.evaluate_risk(_account(), ts=T0)
    first = s.desired_intents()
    assert first[0].level == 1
    fill = Fill(
        ts=T0, client_order_id="E1", side=Side.BUY, price=first[0].price, qty=Decimal("0.005"),
        kind=OrderKind.ENTRY, level=1, entry_spacing=first[0].entry_spacing, order_id="E1",
    )
    lot = s.on_fill(fill)
    s.evaluate_risk(_account(position_qty=Decimal("0.005")), ts=T0 + timedelta(minutes=1))
    levels = [i.level for i in s.desired_intents() if i.kind is OrderKind.ENTRY]
    assert 1 not in levels
    # activate and sell the lot -> level 1 re-armed
    s.on_price(T0 + timedelta(minutes=2), float(first[0].price) * 1.01)
    s.on_fill(
        Fill(
            ts=T0 + timedelta(minutes=3), client_order_id="X1", side=Side.SELL,
            price=lot.sell_price or lot.target_price, qty=lot.remaining_qty, kind=OrderKind.EXIT, lot_id=lot.lot_id,
        )
    )
    s.evaluate_risk(_account(), ts=T0 + timedelta(minutes=4))
    levels2 = [i.level for i in s.desired_intents() if i.kind is OrderKind.ENTRY]
    assert 1 in levels2


def test_immediate_tp_when_sell_delay_disabled():
    cfg = APGConfig()
    cfg.sell_delay.enabled = False
    s = _ready_strategy(cfg)
    s.evaluate_risk(_account(), ts=T0)
    lot = s.on_fill(_buy_fill(price="50000", qty="0.005", spacing="100"))
    # 成交后立刻 ACTIVE，卖价=max(目标价, 成交价向上取整)
    assert lot.tp_state is TPState.ACTIVE
    assert lot.sell_price == max(lot.target_price, Decimal("50000.0"))
    intents = s.desired_intents()
    assert any(i.kind is OrderKind.EXIT and i.lot_id == lot.lot_id for i in intents)


def test_active_entry_and_tp_caps():
    cfg = APGConfig()
    cfg.grid.anchor_policy = "fixed"
    cfg.grid.fixed_delta_pct = 0.01
    cfg.grid.max_levels = 20
    cfg.grid.fixed_qty = Decimal("0.002")
    cfg.profit.k_a = 0.0
    cfg.profit.g_min = 0.002
    cfg.profit.g_max = 0.002
    cfg.sell_delay.enabled = False
    cfg.execution.max_active_entries = 3
    cfg.execution.max_active_tp = 2
    s = _ready_strategy(cfg)
    s.anchor_price = Decimal("50000")
    s.evaluate_risk(_account(), ts=T0)
    entries = [i for i in s.desired_intents() if i.kind is OrderKind.ENTRY]
    assert len(entries) == 3
    assert [i.level for i in entries] == [1, 2, 3]
    # open 4 lots at different prices/times
    for k in range(4):
        s.on_fill(
            Fill(
                ts=T0 + timedelta(minutes=k), client_order_id=f"E{k}", side=Side.BUY,
                price=Decimal("50000") - Decimal(k), qty=Decimal("0.002"), kind=OrderKind.ENTRY,
                level=k + 1, entry_spacing=Decimal("500"), order_id=f"E{k}",
            )
        )
    s.evaluate_risk(_account(position_qty=Decimal("0.008")), ts=T0 + timedelta(minutes=5))
    exits = [i for i in s.desired_intents() if i.kind is OrderKind.EXIT]
    assert len(exits) == 2
    # lowest_target priority picks the two lowest-priced lots (E3, E2)
    assert {i.lot_id for i in exits} == {"L000003", "L000004"}
    cfg.execution.tp_priority = "oldest"
    exits_old = [i for i in s.desired_intents() if i.kind is OrderKind.EXIT]
    assert {i.lot_id for i in exits_old} == {"L000001", "L000002"}


def test_stale_tp_price_repriced_to_post_only_market_floor():
    cfg = APGConfig()
    cfg.grid.anchor_policy = "fixed"
    cfg.grid.fixed_delta_pct = 0.01
    cfg.grid.fixed_qty = Decimal("0.002")
    cfg.profit.k_a = 0.0
    cfg.profit.g_min = 0.002
    cfg.profit.g_max = 0.002
    cfg.sell_delay.enabled = False
    cfg.execution.max_active_tp = 1
    s = _ready_strategy(cfg)
    s.anchor_price = Decimal("50000")
    s.evaluate_risk(_account(), ts=T0)
    lot = s.on_fill(_buy_fill(price="50000", qty="0.002", spacing="100"))
    # price rallies well above target while the lot waits for a TP slot
    s.last_close = Decimal("51000")
    exits = [i for i in s.desired_intents() if i.kind is OrderKind.EXIT]
    assert len(exits) == 1
    assert exits[0].price >= Decimal("51000")


def test_fast_move_guard_pauses_and_gradually_rearms():
    cfg = APGConfig()
    cfg.grid.anchor_policy = "fixed"
    cfg.grid.fixed_delta_pct = 0.01
    cfg.grid.max_levels = 10
    cfg.grid.fixed_qty = Decimal("0.002")
    cfg.profit.k_a = 0.0
    cfg.profit.g_min = 0.002
    cfg.profit.g_max = 0.002
    cfg.sell_delay.enabled = False
    cfg.execution.max_active_entries = 5
    cfg.execution.fast_move_guard = True
    cfg.execution.fast_move_pct = 0.004
    cfg.execution.rearm_pullback_pct = 0.002
    cfg.execution.rearm_stable_sec = 3600
    cfg.execution.rearm_max_pause_sec = 3600
    cfg.execution.rearm_levels_per_bar = 2
    s = _ready_strategy(cfg)
    s.anchor_price = Decimal("50000")
    s.evaluate_risk(_account(), ts=T0)
    lot = s.on_fill(_buy_fill(price="50000", qty="0.002", spacing="500"))
    assert lot is not None
    # normal bar: entries available
    s.on_price(T0, 50000.0, high=50000.0, low=50000.0)
    assert len([i for i in s.desired_intents() if i.kind is OrderKind.ENTRY]) == 5
    # fast rise +1%: pause, no entry orders
    t1 = T0 + timedelta(seconds=60)
    s.on_price(t1, 50500.0, high=50500.0, low=50000.0)
    assert s._guard_active is True
    assert [i for i in s.desired_intents() if i.kind is OrderKind.ENTRY] == []
    # pullback 0.4% from high -> resume with gradual re-arm (2 orders)
    t2 = t1 + timedelta(seconds=60)
    s.on_price(t2, 50300.0, high=50400.0, low=50250.0)
    assert s._guard_active is False
    assert len([i for i in s.desired_intents() if i.kind is OrderKind.ENTRY]) == 2
    # next bar: 4 orders
    t3 = t2 + timedelta(seconds=60)
    s.on_price(t3, 50300.0, high=50350.0, low=50250.0)
    assert len([i for i in s.desired_intents() if i.kind is OrderKind.ENTRY]) == 4


def test_fast_move_guard_resume_resets_window_and_rearms_per_bar():
    cfg = APGConfig()
    cfg.grid.anchor_policy = "fixed"
    cfg.grid.fixed_delta_pct = 0.01
    cfg.grid.max_levels = 10
    cfg.grid.fixed_qty = Decimal("0.002")
    cfg.profit.k_a = 0.0
    cfg.profit.g_min = 0.002
    cfg.profit.g_max = 0.002
    cfg.sell_delay.enabled = False
    cfg.execution.max_active_entries = 5
    cfg.execution.fast_move_guard = True
    cfg.execution.fast_move_pct = 0.004
    cfg.execution.rearm_pullback_pct = 0.002
    cfg.execution.rearm_stable_sec = 3600
    cfg.execution.rearm_max_pause_sec = 3600
    cfg.execution.rearm_levels_per_bar = 2

    for direction in ("up", "down"):
        s = _ready_strategy(cfg.model_copy(deep=True))
        s.evaluate_risk(_account(), ts=T0)
        s.on_price(T0, 50000.0, high=50000.0, low=50000.0)
        s.drain_events()
        t1 = T0 + timedelta(seconds=60)
        if direction == "up":
            s.on_price(t1, 50250.0, high=50250.0, low=50000.0)
            assert s._guard_active is True
            t2 = t1 + timedelta(seconds=1)
            s.on_price(t2, 50120.0, high=50120.0, low=50120.0)
            assert s._guard_active is False
            assert s._rearm_allowance == 2
            for i in range(1, 30):
                t = t2 + timedelta(milliseconds=20 * i)
                s.on_price(t, 50120.0 + ((i % 3) - 1) * 5.0)
                assert s._guard_active is False
            assert s._rearm_allowance == 2
            # Next bar's high still contains the pre-resume extreme; must not re-trigger.
            t3 = t2 + timedelta(seconds=5)
            s.on_price(t3, 50120.0, high=50250.0, low=50100.0)
            assert s._guard_active is False
            assert s._rearm_allowance == 4
        else:
            s.on_price(t1, 49750.0, high=50000.0, low=49750.0)
            assert s._guard_active is True
            t2 = t1 + timedelta(seconds=1)
            s.on_price(t2, 49880.0, high=49880.0, low=49880.0)
            assert s._guard_active is False
            assert s._rearm_allowance == 2
            for i in range(1, 30):
                t = t2 + timedelta(milliseconds=20 * i)
                s.on_price(t, 49880.0 + ((i % 3) - 1) * 5.0)
                assert s._guard_active is False
            assert s._rearm_allowance == 2
            t3 = t2 + timedelta(seconds=5)
            s.on_price(t3, 49880.0, high=49900.0, low=49750.0)
            assert s._guard_active is False
            assert s._rearm_allowance == 4
        guard_events = [e[1] for e in s.drain_events() if e[1].startswith("rearm_")]
        assert guard_events == ["rearm_pause", "rearm_resume"]


def test_tp_min_gap_spreads_active_tps():
    cfg = APGConfig()
    cfg.grid.anchor_policy = "fixed"
    cfg.grid.fixed_delta_pct = 0.01
    cfg.grid.fixed_qty = Decimal("0.002")
    cfg.profit.k_a = 0.0
    cfg.profit.g_min = 0.002
    cfg.profit.g_max = 0.002
    cfg.sell_delay.enabled = False
    cfg.execution.max_active_tp = 10
    cfg.execution.tp_near_count = 1
    cfg.execution.tp_min_gap_pct = 0.001
    cfg.execution.fast_move_guard = False
    s = _ready_strategy(cfg)
    s.anchor_price = Decimal("50000")
    s.evaluate_risk(_account(), ts=T0)
    for k, px in enumerate(["50000", "49960", "49920", "49880"]):
        s.on_fill(
            Fill(
                ts=T0 + timedelta(seconds=k), client_order_id=f"E{k}", side=Side.BUY,
                price=Decimal(px), qty=Decimal("0.002"), kind=OrderKind.ENTRY,
                level=k + 1, entry_spacing=Decimal("500"), order_id=f"E{k}",
            )
        )
    s.evaluate_risk(_account(position_qty=Decimal("0.008")), ts=T0 + timedelta(seconds=5))
    s.last_close = Decimal("49000")  # keep post-only market floor below targets
    exits = [i for i in s.desired_intents() if i.kind is OrderKind.EXIT]
    # targets ~49980, 50020, 50060, 50100; min gap 0.1% (~50) keeps 49980 and 50060
    assert len(exits) == 2
    prices = sorted(float(i.price) for i in exits)
    assert abs(prices[0] - 49980) < 10
    assert abs(prices[1] - 50060) < 10


def test_layered_tp_near_plus_gap_selection_and_sticky():
    cfg = APGConfig()
    cfg.grid.anchor_policy = "fixed"
    cfg.grid.fixed_delta_pct = 0.0008
    cfg.grid.fixed_qty = Decimal("0.002")
    cfg.profit.k_a = 0.0
    cfg.profit.g_min = 0.0005
    cfg.profit.g_max = 0.0005
    cfg.sell_delay.enabled = False
    cfg.execution.fast_move_guard = False
    cfg.execution.max_active_tp = 5
    cfg.execution.tp_near_count = 3
    cfg.execution.tp_min_gap_pct = 0.005
    s = _ready_strategy(cfg)
    s.anchor_price = Decimal("50000")
    s.last_close = Decimal("40000")  # keep post-only floor low
    s.evaluate_risk(_account(), ts=T0)
    # 20 lots at targets spaced 0.08% apart: 44000..44152 (entries 43978..44130)
    for k in range(20):
        entry = Decimal("43978") + Decimal("35") * k
        s.on_fill(
            Fill(
                ts=T0 + timedelta(seconds=k), client_order_id=f"E{k}", side=Side.BUY,
                price=entry, qty=Decimal("0.002"), kind=OrderKind.ENTRY,
                level=k + 1, entry_spacing=Decimal("35"), order_id=f"E{k}",
            )
        )
    s.evaluate_risk(_account(position_qty=Decimal("0.04")), ts=T0 + timedelta(seconds=30))
    exits = [i for i in s.desired_intents() if i.kind is OrderKind.EXIT]
    assert len(exits) == 5
    prices = [float(i.price) for i in exits]
    # near 3 are lowest consecutive; remaining two are at least 0.5% apart
    assert prices[:3] == sorted(prices)[:3]
    assert (prices[3] / prices[2] - 1) >= 0.005 - 1e-9
    assert (prices[4] / prices[3] - 1) >= 0.005 - 1e-9
    # sticky: repeated call keeps same lots
    ids1 = [i.lot_id for i in exits]
    ids2 = [i.lot_id for i in s.desired_intents() if i.kind is OrderKind.EXIT]
    assert ids1 == ids2


def test_layered_entry_near_plus_gap_selection():
    cfg = APGConfig()
    cfg.grid.anchor_policy = "fixed"
    cfg.grid.fixed_delta_pct = 0.001  # 0.1% = 50 USDC at 50000
    cfg.grid.max_levels = 20
    cfg.grid.fixed_qty = Decimal("0.002")
    cfg.execution.fast_move_guard = False
    cfg.execution.max_active_entries = 6
    cfg.execution.entry_near_count = 2
    cfg.execution.entry_min_gap_pct = 0.005
    s = _ready_strategy(cfg)
    s.anchor_price = Decimal("50000")
    s.evaluate_risk(_account(), ts=T0)
    entries = [i for i in s.desired_intents() if i.kind is OrderKind.ENTRY]
    assert 4 <= len(entries) <= 6
    levels = [i.level for i in entries]
    # near 2 = levels 1,2
    assert levels[:2] == [1, 2]
    assert levels[2] >= 4
    prices = [float(i.price) for i in entries]
    # every non-near entry at least 0.5% below every selected price above it
    for idx in range(2, len(prices)):
        assert all((prices[j] - prices[idx]) / prices[j] >= 0.005 - 1e-9 for j in range(idx))


def test_dynamic_spacing_weekend_and_dynamic_profit():
    cfg = APGConfig()
    cfg.grid.anchor_policy = "fixed"
    cfg.grid.fixed_delta_pct = None
    cfg.grid.dynamic_spacing_enabled = True
    cfg.grid.spacing_vol_mult = 0.30
    cfg.grid.dynamic_delta_min_pct = 0.0004
    cfg.grid.dynamic_delta_max_pct = 0.0015
    cfg.grid.weekend_spacing_mult = 0.70
    cfg.grid.delta_update_min_interval_min = 30
    cfg.grid.delta_update_threshold = 0.15
    cfg.profit.dynamic_profit_enabled = True
    cfg.profit.k_a = 0.0
    cfg.profit.k_sigma = 0.0
    cfg.profit.g_min = 0.0004
    cfg.profit.g_max = 0.0012
    cfg.profit.profit_spacing_ratio = 0.625
    cfg.sell_delay.enabled = False
    s = StrategyCore(cfg)
    base = datetime(2025, 1, 6, tzinfo=timezone.utc)  # Monday
    for i in range(20):
        ts = base + timedelta(minutes=5 * i)
        b = Bar(ts=ts, open=50000.0, high=50050.0, low=49950.0, close=50000.0, volume=1.0)
        s.on_indicator_bar(b, ts_close=ts + timedelta(minutes=5))
    # ATR ~100 on 50000 => delta_pct = 0.3*0.002 = 0.0006 => delta ~30
    assert s.delta is not None and abs(float(s.delta) - 30.0) < 1.0
    # Saturday bar: weekend multiplier 0.7 => delta ~21
    sat = datetime(2025, 1, 11, tzinfo=timezone.utc)
    b = Bar(ts=sat, open=50000.0, high=50050.0, low=49950.0, close=50000.0, volume=1.0)
    s.on_indicator_bar(b, ts_close=sat + timedelta(minutes=5))
    assert abs(float(s.delta) - 21.0) < 1.0
    # dynamic profit: g = 0.625 * delta/entry clamped [0.0004, 0.0012]
    s.evaluate_risk(_account(), ts=sat)
    fill = _buy_fill(price="50000", qty="0.002", spacing="21")
    lot = s.on_fill(fill)
    assert lot is not None
    expected = max(0.0004, 0.625 * 21 / 50000)  # clamped by g_min
    assert abs(float(lot.target_profit_rate) - expected) < 1e-6


def test_inventory_skew_reduces_entries_and_skips_levels():
    cfg = APGConfig()
    # Warning scales the order to 0.001 BTC. Keep the test focused on skew.
    cfg.instrument.min_notional = Decimal("40")
    cfg.grid.anchor_policy = "fixed"
    cfg.grid.fixed_delta_pct = 0.001
    cfg.grid.max_levels = 30
    cfg.grid.fixed_qty = Decimal("0.002")
    cfg.grid.w_grid_max = 1.0
    cfg.execution.fast_move_guard = False
    cfg.execution.max_active_entries = 10
    cfg.execution.entry_near_count = 10
    cfg.execution.entry_min_gap_pct = 0.0
    cfg.execution.skew_enabled = True
    cfg.execution.skew_start_util = 0.4
    cfg.execution.skew_full_util = 0.9
    cfg.execution.skew_max_skip_levels = 5
    cfg.execution.skew_min_entry_factor = 0.4
    s = _ready_strategy(cfg)
    s.anchor_price = Decimal("50000")
    s.evaluate_risk(_account(position_qty=Decimal("0.0")), ts=T0)
    full = [i for i in s.desired_intents() if i.kind is OrderKind.ENTRY]
    assert len(full) == 10
    # util=0.8: frac=(0.8-0.4)/0.5=0.8 => skip 4, entries ~ round(10*(1-0.6*0.8))=5
    # ledger open lots qty drives inventory utilization
    for k in range(80):
        s.ledger.add_entry_fill(
            Fill(
                ts=T0, client_order_id=f"P{k}", side=Side.BUY, price=Decimal("50000"),
                qty=Decimal("0.002"), kind=OrderKind.ENTRY, level=1,
                entry_spacing=Decimal("500"), order_id=f"P{k}",
            ),
            Decimal("0.0005"),
        )
    s.evaluate_risk(_account(position_qty=Decimal("0.16")), ts=T0 + timedelta(minutes=1))
    skewed = [i for i in s.desired_intents() if i.kind is OrderKind.ENTRY]
    assert len(skewed) == 5
    assert skewed[0].level >= 5


def test_tiered_tp_and_highest_cost_priority():
    cfg = APGConfig()
    cfg.grid.anchor_policy = "fixed"
    cfg.grid.fixed_delta_pct = 0.01
    cfg.grid.fixed_qty = Decimal("0.002")
    cfg.profit.k_a = 0.0
    cfg.profit.k_sigma = 0.0
    cfg.profit.g_min = 0.0005
    cfg.profit.g_max = 0.0005
    cfg.profit.tiered_tp_enabled = True
    cfg.profit.trend_tp_level_mod = 4
    cfg.profit.trend_tp_g = 0.003
    cfg.profit.trend_tp_coupling_mult = 5.0
    cfg.sell_delay.enabled = False
    cfg.execution.fast_move_guard = False
    cfg.execution.max_active_tp = 1
    cfg.execution.tp_priority = "highest_cost"
    s = _ready_strategy(cfg)
    s.anchor_price = Decimal("50000")
    s.last_close = Decimal("40000")
    s.evaluate_risk(_account(), ts=T0)
    for k in range(4):
        s.on_fill(
            Fill(
                ts=T0 + timedelta(seconds=k), client_order_id=f"E{k}", side=Side.BUY,
                price=Decimal("50000") - Decimal("100") * k, qty=Decimal("0.002"),
                kind=OrderKind.ENTRY, level=k + 1, entry_spacing=Decimal("500"), order_id=f"E{k}",
            )
        )
    lots = s.ledger.open_lots()
    assert lots[0].target_profit_rate == Decimal("0.0005")
    assert lots[3].target_profit_rate == Decimal("0.003")  # level 4 -> trend tranche
    s.evaluate_risk(_account(position_qty=Decimal("0.008")), ts=T0 + timedelta(seconds=10))
    exits = [i for i in s.desired_intents() if i.kind is OrderKind.EXIT]
    assert len(exits) == 1
    # highest_cost priority picks the highest entry lot (E0 at 50000)
    assert exits[0].lot_id == lots[0].lot_id


def test_aggregate_tp_merges_selected_lots():
    cfg = APGConfig()
    cfg.grid.anchor_policy = "fixed"
    cfg.grid.fixed_delta_pct = 0.01
    cfg.grid.fixed_qty = Decimal("0.002")
    cfg.profit.k_a = 0.0
    cfg.profit.g_min = 0.0005
    cfg.profit.g_max = 0.0005
    cfg.sell_delay.enabled = False
    cfg.execution.fast_move_guard = False
    cfg.execution.max_active_tp = 10
    cfg.execution.tp_near_count = 10
    cfg.execution.tp_min_gap_pct = 0.0
    cfg.execution.tp_aggregate_enabled = True
    cfg.execution.tp_aggregate_tol_pct = 0.01
    s = _ready_strategy(cfg)
    s.anchor_price = Decimal("50000")
    s.last_close = Decimal("40000")
    s.evaluate_risk(_account(), ts=T0)
    for k in range(4):
        s.on_fill(
            Fill(
                ts=T0 + timedelta(seconds=k), client_order_id=f"E{k}", side=Side.BUY,
                price=Decimal("50000") - Decimal("100") * k, qty=Decimal("0.002"),
                kind=OrderKind.ENTRY, level=k + 1, entry_spacing=Decimal("500"), order_id=f"E{k}",
            )
        )
    s.evaluate_risk(_account(position_qty=Decimal("0.008")), ts=T0 + timedelta(seconds=10))
    exits = [i for i in s.desired_intents() if i.kind is OrderKind.EXIT]
    assert len(exits) == 1
    assert exits[0].lot_ids is not None and len(exits[0].lot_ids) == 4
    assert exits[0].qty == Decimal("0.008")
    # aggregated sell price = max target price among the 4 lots
    max_target = max(l.target_price for l in s.ledger.open_lots())
    assert exits[0].price == max_target


def test_fill_and_restored_anchor_obey_tick_aligned_ceiling():
    cfg = APGConfig()
    cfg.grid.anchor_max_price = Decimal("49900.09")
    s = _ready_strategy(cfg)
    s.desired_intents()
    assert s.anchor_price == Decimal("49900.0")
    s.on_fill(_buy_fill())
    assert s.anchor_price == Decimal("49900.0")
    cfg.grid.anchor_policy = "fixed"
    cfg.grid.fixed_anchor_price = Decimal("50000")
    s._update_anchor(s.last_close, s.delta, T0)
    assert s.anchor_price == Decimal("50000")


def test_restore_entry_flow_windows_expire_and_keep_tp_intents():
    cfg = APGConfig()
    cfg.execution.max_net_buy_per_15m = 1
    cfg.sell_delay.enabled = False
    s = _ready_strategy(cfg)
    fill = _buy_fill()
    s.on_fill(fill)
    restored = _ready_strategy(cfg)
    restored.ledger.restore_lots(s.ledger.snapshot_rows())
    restored.restore_fill_window([(fill.ts, fill.side.value)], T0)
    restored.on_price(T0, float(fill.price))
    assert [i.kind for i in restored.desired_intents()] == [OrderKind.EXIT]
    restored.on_price(T0 + timedelta(minutes=15), float(fill.price))
    assert any(i.kind == OrderKind.ENTRY for i in restored.desired_intents())
