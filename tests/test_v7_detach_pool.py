"""V7 dual-pool architecture (active grid pool + detached parking pool) unit tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from apg.core.config import APGConfig, GridConfig, ProfitConfig, RegimeConfig, SellDelayConfig
from apg.core.strategy import StrategyCore
from apg.core.types import Bar, Fill, OrderKind, Side
from apg.store.sqlite import SQLiteStore


def _bar(ts: datetime, price: float, spread: float = 20.0) -> Bar:
    return Bar(ts=ts, open=price, high=price + spread, low=price - spread, close=price, volume=10.0)


def _warm_strategy(cfg: APGConfig, start_ts: datetime, price: float = 100000.0, n_bars: int = 120) -> StrategyCore:
    strat = StrategyCore(cfg)
    for i in range(n_bars):
        ts = start_ts + timedelta(minutes=5 * i)
        strat.on_indicator_bar(_bar(ts, price), ts_close=ts)
    assert strat.warmup_ready
    return strat


def test_detach_pool_requires_price_dedup():
    with pytest.raises(ValidationError):
        APGConfig(
            grid=GridConfig(
                anchor_policy="ema_band_lower",
                detach_pool_enabled=True,
                price_dedup_gap_frac=0.0,
            )
        )


def test_epoch_slot_isolation_unblocks_near_level_after_anchor_down():
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    def _run(use_epoch: bool) -> list[int]:
        cfg = APGConfig(
            initial_equity=Decimal("6000"),
            regime=RegimeConfig(buy_factor_extreme=1.0),
            grid=GridConfig(
                anchor_policy="ema_band_lower",
                anchor_down_while_holding=True,
                anchor_down_step_pct=0.03,
                anchor_down_cooldown_minutes=0,
                price_dedup_gap_frac=0.0,
                epoch_slot_isolation=use_epoch,
                fixed_delta_pct=0.005,
                w_grid_max=1.0,
            ),
            sell_delay=SellDelayConfig(enabled=False),
        )
        strat = _warm_strategy(cfg, t0, price=100000.0)
        t_fill = t0 + timedelta(minutes=5 * 120)
        strat.on_fill(
            Fill(
                ts=t_fill,
                order_id="o1",
                client_order_id="o1",
                side=Side.BUY,
                price=Decimal("99500"),
                qty=Decimal("0.005"),
                fee=Decimal("0"),
                kind=OrderKind.ENTRY,
                level=1,
                entry_spacing=Decimal("500"),
            )
        )
        # Drop 5% to 95000 and settle for a few bars
        for i in range(1, 5):
            ts = t_fill + timedelta(minutes=5 * i)
            strat.on_indicator_bar(_bar(ts, 95000.0), ts_close=ts)
        assert strat.anchor_price <= Decimal("95000")
        if use_epoch:
            assert strat._anchor_epoch >= 1
        return [i.level for i in strat.desired_intents() if i.kind is OrderKind.ENTRY]

    # Without epoch isolation, old epoch's level=1 lot blocks new epoch's level=1
    assert 1 not in _run(False)
    # With epoch isolation, level=1 is immediately available at the new anchor
    assert 1 in _run(True)


def test_high_stuck_lot_detaches_and_unlocks_anchor():
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    cfg = APGConfig(
        initial_equity=Decimal("6000"),
        grid=GridConfig(
            anchor_policy="ema_band_lower",
            anchor_down_while_holding=False,
            price_dedup_gap_frac=0.7,
            detach_pool_enabled=True,
            detach_above_pct=0.04,
            detach_min_age_hours=6.0,
            reanchor_max_inv_util=0.65,
            reanchor_cooldown_minutes=0,
            fixed_delta_pct=0.005,
            w_grid_max=1.0,
        ),
        sell_delay=SellDelayConfig(enabled=False),
    )
    strat = _warm_strategy(cfg, t0, price=100000.0)
    t_fill = t0 + timedelta(minutes=5 * 120)
    lot = strat.on_fill(
        Fill(
            ts=t_fill,
            order_id="o_high",
            client_order_id="o_high",
            side=Side.BUY,
            price=Decimal("99500"),
            qty=Decimal("0.01"),
            fee=Decimal("0"),
            kind=OrderKind.ENTRY,
            level=1,
            entry_spacing=Decimal("500"),
        )
    )
    assert not lot.is_detached
    # Drop 6% to 94000, wait 7 hours -> lot detaches and anchor unlocks down to ~94000
    t_later = t_fill + timedelta(hours=7)
    strat.on_indicator_bar(_bar(t_later, 94000.0), ts_close=t_later)
    assert lot.is_detached is True
    assert strat.anchor_price == Decimal("94000.0")
    assert strat._anchor_epoch >= 1


def test_rebound_reanchor_respects_inv_util_gate():
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    cfg = APGConfig(
        initial_equity=Decimal("6000"),
        grid=GridConfig(
            anchor_policy="ema_band_lower",
            anchor_down_while_holding=False,
            price_dedup_gap_frac=0.7,
            detach_pool_enabled=True,
            reanchor_up_pct=0.015,
            reanchor_up_max_active_frac=0.25,
            reanchor_max_inv_util=0.40,
            reanchor_cooldown_minutes=0,
            fixed_delta_pct=0.005,
            w_grid_max=1.0,
        ),
        sell_delay=SellDelayConfig(enabled=False),
    )
    strat = _warm_strategy(cfg, t0, price=100000.0)
    t_fill = t0 + timedelta(minutes=5 * 120)
    # Heavy position: 0.04 BTC @ 99000 = 3960 USDC -> inv_util = 66% > 40%
    lot = strat.on_fill(
        Fill(
            ts=t_fill,
            order_id="o_heavy",
            client_order_id="o_heavy",
            side=Side.BUY,
            price=Decimal("99000"),
            qty=Decimal("0.04"),
            fee=Decimal("0"),
            kind=OrderKind.ENTRY,
            level=1,
            entry_spacing=Decimal("500"),
        )
    )
    strat._position_qty = Decimal("0.04")
    # Price rebounds +3% -> must NOT reanchor up because inv_util > reanchor_max_inv_util
    for i in range(1, 80):
        ts = t_fill + timedelta(minutes=5 * i)
        strat.on_indicator_bar(_bar(ts, 103000.0), ts_close=ts)
    assert not lot.is_detached
    assert strat.anchor_price == Decimal("100000.0")


def test_detached_pool_independent_age_decay_and_profit_shave_and_throttle():
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    cfg = APGConfig(
        initial_equity=Decimal("6000"),
        grid=GridConfig(
            anchor_policy="ema_band_lower",
            price_dedup_gap_frac=0.7,
            detach_pool_enabled=True,
            detach_pool_throttle_util=0.25,
            detach_pool_throttle_mult=0.5,
            fixed_delta_pct=0.005,
            w_grid_max=1.0,
        ),
        profit=ProfitConfig(
            g_min=0.01,
            g_max=0.02,
            age_decay_tp_enabled=False,  # active pool keeps full TP
            detached_age_decay_enabled=True,
            detached_age_decay_start_hours=4.0,
            detached_age_decay_span_hours=10.0,
            detached_age_decay_floor_g=0.001,
            profit_shave_enabled=True,
            profit_shave_pool_frac=0.35,
            profit_shave_detached_only=True,
            detached_shave_pool_boost_mult=2.0,
            profit_shave_min_drop_pct=0.01,
            profit_shave_bounce_buffer_pct=0.001,
        ),
        sell_delay=SellDelayConfig(enabled=False),
    )
    strat = _warm_strategy(cfg, t0, price=100000.0)
    t_fill = t0 + timedelta(minutes=5 * 120)
    # 1) Detached stuck lot at 100000 (qty 0.02 -> 2000 USDC = 33.3% > 25% throttle)
    lot_det = strat.on_fill(
        Fill(
            ts=t_fill,
            order_id="o_det",
            client_order_id="o_det",
            side=Side.BUY,
            price=Decimal("100000"),
            qty=Decimal("0.02"),
            fee=Decimal("0"),
            kind=OrderKind.ENTRY,
            level=1,
            entry_spacing=Decimal("500"),
        )
    )
    lot_det.is_detached = True
    # 2) Active lot at 95000
    lot_act = strat.on_fill(
        Fill(
            ts=t_fill,
            order_id="o_act",
            client_order_id="o_act",
            side=Side.BUY,
            price=Decimal("95000"),
            qty=Decimal("0.005"),
            fee=Decimal("0"),
            kind=OrderKind.ENTRY,
            level=2,
            entry_spacing=Decimal("500"),
        )
    )
    # 3) Another active lot closes with +100 profit -> shave pool gets 0.35 * 2.0 = 70% -> +70
    lot_win = strat.on_fill(
        Fill(
            ts=t_fill,
            order_id="o_win",
            client_order_id="o_win",
            side=Side.BUY,
            price=Decimal("94000"),
            qty=Decimal("0.01"),
            fee=Decimal("0"),
            kind=OrderKind.ENTRY,
            level=3,
            entry_spacing=Decimal("500"),
        )
    )
    strat.on_fill(
        Fill(
            ts=t_fill + timedelta(hours=1),
            order_id="s_win",
            client_order_id="s_win",
            side=Side.SELL,
            price=Decimal("104000"),
            qty=Decimal("0.01"),
            fee=Decimal("0"),
            kind=OrderKind.EXIT,
            lot_id=lot_win.lot_id,
        )
    )
    assert strat._shave_pool == Decimal("70")

    # Advance 15h at price 94000 -> detached lot gets shaved below entry (100000 - 70/0.02 = 96500),
    # while active lot keeps its full target_price (no age decay, no shave).
    t_eval = t_fill + timedelta(hours=15)
    strat._last_eval_ts = t_eval
    strat.last_close = Decimal("94000")
    strat.last_ref_price = Decimal("94000")
    intents = strat.desired_intents()
    exits = {i.lot_id: i.price for i in intents if i.kind is OrderKind.EXIT}
    assert exits[lot_act.lot_id] == lot_act.target_price
    assert exits[lot_det.lot_id] < lot_det.entry_price


def test_sqlite_roundtrip_anchor_epoch_and_is_detached(tmp_path):
    db = tmp_path / "apg_v7.db"
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    cfg = APGConfig(
        grid=GridConfig(anchor_policy="ema_band_lower", price_dedup_gap_frac=0.7, detach_pool_enabled=True),
        sell_delay=SellDelayConfig(enabled=False),
    )
    strat = _warm_strategy(cfg, t0, price=100000.0)
    strat._anchor_epoch = 3
    lot = strat.on_fill(
        Fill(
            ts=t0 + timedelta(hours=12),
            order_id="o_db",
            client_order_id="o_db",
            side=Side.BUY,
            price=Decimal("99500"),
            qty=Decimal("0.01"),
            fee=Decimal("0"),
            kind=OrderKind.ENTRY,
            level=1,
            entry_spacing=Decimal("500"),
        )
    )
    lot.is_detached = True
    with SQLiteStore(db) as store:
        store.upsert_lot(lot)
        loaded = store.load_lots()
    assert len(loaded) == 1
    assert loaded[0]["anchor_epoch"] == 3
    assert loaded[0]["is_detached"] is True
