"""Integration smoke tests for APGNautilusStrategy & TradingNode assembly on nautilus_trader 1.231.0."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

nautilus_trader = pytest.importorskip("nautilus_trader")

from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig  # noqa: E402
from nautilus_trader.model.currencies import BTC, USDC  # noqa: E402
from nautilus_trader.model.data import Bar, BarSpecification, BarType  # noqa: E402
from nautilus_trader.model.enums import (  # noqa: E402
    AccountType,
    AggregationSource,
    BarAggregation,
    OmsType,
    PriceType,
)
from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue  # noqa: E402
from nautilus_trader.model.instruments import CryptoPerpetual  # noqa: E402
from nautilus_trader.model.objects import Money, Price, Quantity  # noqa: E402

from nautilus.live import build_node  # noqa: E402
from nautilus.state import StateReader  # noqa: E402
from nautilus.strategy import APGNautilusConfig, APGNautilusStrategy  # noqa: E402


def _btcusdc_perp() -> CryptoPerpetual:
    return CryptoPerpetual(
        instrument_id=InstrumentId.from_str("BTCUSDC-PERP.BINANCE"),
        raw_symbol=Symbol("BTCUSDC"),
        base_currency=BTC,
        quote_currency=USDC,
        settlement_currency=USDC,
        is_inverse=False,
        price_precision=1,
        size_precision=3,
        price_increment=Price.from_str("0.1"),
        size_increment=Quantity.from_str("0.001"),
        min_quantity=Quantity.from_str("0.001"),
        min_notional=Money(50, USDC),
        margin_init=Decimal("0.05"),
        margin_maint=Decimal("0.005"),
        maker_fee=Decimal("0"),
        taker_fee=Decimal("0"),
        ts_event=0,
        ts_init=0,
    )


def test_nautilus_backtest_engine_smoke(tmp_path: Path):
    cfg_path = Path(__file__).resolve().parent / "fixtures" / "test_config.json"
    engine = BacktestEngine(config=BacktestEngineConfig(trader_id="APG-BT-TEST"))
    binance = Venue("BINANCE")
    engine.add_venue(
        venue=binance,
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=USDC,
        starting_balances=[Money(6000, USDC)],
        default_leverage=Decimal("1"),
    )
    inst = _btcusdc_perp()
    engine.add_instrument(inst)

    bar_1m_type = BarType(
        inst.id, BarSpecification(1, BarAggregation.MINUTE, PriceType.LAST), AggregationSource.EXTERNAL
    )
    bar_5m_type = BarType(
        inst.id, BarSpecification(5, BarAggregation.MINUTE, PriceType.LAST), AggregationSource.EXTERNAL
    )

    # Feed 250 minutes of synthetic oscillation (test-only smoke, not a backtest evaluation)
    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    bars_1m = []
    bars_5m = []
    for i in range(250):
        ts_ns = int((t0 + timedelta(minutes=i + 1)).timestamp() * 1_000_000_000)
        # Gentle dip then bounce to trigger warmup -> entries -> fills -> TP
        if i < 180:
            px = 45000.0 + (40.0 if i % 4 < 2 else -40.0)
        elif i < 220:
            px = 45000.0 - (i - 180) * 20.0  # dip down to 44200
        else:
            px = 44200.0 + (i - 220) * 35.0  # rebound to 45250
        o = Price.from_str(f"{px:.1f}")
        h = Price.from_str(f"{px + 60.0:.1f}")
        l = Price.from_str(f"{px - 60.0:.1f}")
        c = Price.from_str(f"{px:.1f}")
        v = Quantity.from_str("10.000")
        bars_1m.append(Bar(bar_1m_type, o, h, l, c, v, ts_ns, ts_ns))
        if (i + 1) % 5 == 0:
            bars_5m.append(Bar(bar_5m_type, o, h, l, c, v, ts_ns, ts_ns))

    engine.add_data(bars_1m)
    engine.add_data(bars_5m)

    data_dir = tmp_path / "rt"
    strat = APGNautilusStrategy(
        config=APGNautilusConfig(
            config_path=str(cfg_path),
            data_dir=str(data_dir),
            env_name="testnet",
            warmup_days=1,
            heartbeat_secs=60,
        )
    )
    engine.add_strategy(strat)
    engine.run()
    engine.dispose()

    reader = StateReader(data_dir)
    snap = reader.read_snapshot()
    assert snap is not None
    assert snap["status"] == "STOPPED"
    assert snap["warmup_ready"] is True
    actions = reader.read_actions(limit=5000)
    action_types = {a["type"] for a in actions}
    assert "bot_started" in action_types
    assert "warmup_ready" in action_types
    assert "order_submit" in action_types
    assert "fill_buy" in action_types
    assert "fill_sell" in action_types
    assert "lot_closed" in action_types
    assert "bot_stopped" in action_types


def test_fixed_anchor_price_is_used_by_runtime(tmp_path: Path):
    src_cfg = Path(__file__).resolve().parent / "fixtures" / "test_config.json"
    raw = json.loads(src_cfg.read_text(encoding="utf-8"))
    raw["grid"]["anchor_policy"] = "fixed"
    raw["grid"]["fixed_anchor_price"] = "48500"
    cfg_path = tmp_path / "fixed_anchor_config.json"
    cfg_path.write_text(json.dumps(raw), encoding="utf-8")

    engine = BacktestEngine(config=BacktestEngineConfig(trader_id="APG-FIXED-ANCHOR-TEST"))
    engine.add_venue(
        venue=Venue("BINANCE"),
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=USDC,
        starting_balances=[Money(6000, USDC)],
        default_leverage=Decimal("1"),
    )
    inst = _btcusdc_perp()
    engine.add_instrument(inst)
    bar_1m_type = BarType(
        inst.id, BarSpecification(1, BarAggregation.MINUTE, PriceType.LAST), AggregationSource.EXTERNAL
    )
    bar_5m_type = BarType(
        inst.id, BarSpecification(5, BarAggregation.MINUTE, PriceType.LAST), AggregationSource.EXTERNAL
    )
    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    bars_1m = []
    bars_5m = []
    for i in range(250):
        ts_ns = int((t0 + timedelta(minutes=i + 1)).timestamp() * 1_000_000_000)
        px = 45000.0 + (40.0 if i % 4 < 2 else -40.0)
        o = Price.from_str(f"{px:.1f}")
        h = Price.from_str(f"{px + 60.0:.1f}")
        l = Price.from_str(f"{px - 60.0:.1f}")
        v = Quantity.from_str("10.000")
        bars_1m.append(Bar(bar_1m_type, o, h, l, o, v, ts_ns, ts_ns))
        if (i + 1) % 5 == 0:
            bars_5m.append(Bar(bar_5m_type, o, h, l, o, v, ts_ns, ts_ns))
    engine.add_data(bars_1m)
    engine.add_data(bars_5m)

    data_dir = tmp_path / "rt"
    strat = APGNautilusStrategy(
        config=APGNautilusConfig(
            config_path=str(cfg_path),
            data_dir=str(data_dir),
            env_name="testnet",
            warmup_days=1,
            heartbeat_secs=60,
        )
    )
    engine.add_strategy(strat)
    engine.run()
    engine.dispose()

    reader = StateReader(data_dir)
    snap = reader.read_snapshot()
    assert snap is not None
    assert snap["grid"]["anchor"] == "48500.0"


def test_trading_node_testnet_assembly(tmp_path: Path, monkeypatch):
    cfg_path = Path(__file__).resolve().parent / "fixtures" / "test_config.json"
    monkeypatch.setenv("BINANCE_TESTNET_API_KEY", "dummy_key_for_build_check")
    monkeypatch.setenv("BINANCE_TESTNET_API_SECRET", "dummy_secret_for_build_check")
    node = build_node(cfg_path, "testnet", tmp_path / "node_rt", dry_run=True)
    try:
        assert node is not None
        assert len(node.trader.strategies()) == 1
        client = next(iter(node._config.exec_clients.values()))
        assert client.futures_leverages is None
        assert client.futures_margin_types is None
    finally:
        node.dispose()


def test_cross_thread_heartbeat_marshals_to_main_loop(tmp_path: Path):
    """Test real Nautilus LiveClock (Rust worker thread) marshaling _on_heartbeat onto main asyncio loop."""
    import asyncio
    import threading

    from nautilus_trader.common.component import LiveClock

    cfg_path = Path(__file__).resolve().parent / "fixtures" / "test_config.json"
    data_dir = tmp_path / "hb_rt"
    strat = APGNautilusStrategy(
        config=APGNautilusConfig(
            config_path=str(cfg_path),
            data_dir=str(data_dir),
            env_name="testnet",
            dry_run=True,
        )
    )
    strat._status = "RUNNING"
    strat.core._event(datetime.now(timezone.utc), "delta_update", {"delta": "70.0"})

    async def _run():
        main_tid = threading.get_ident()
        step_tids: list[int] = []
        live_clock = LiveClock()
        strat._loop = asyncio.get_running_loop()

        orig_clock = type(strat).clock
        try:
            type(strat).clock = property(lambda _self: live_clock)

            def _fake_step(_now):
                step_tids.append(threading.get_ident())
                strat._drain_core_events()
                strat._publish_snapshot()

            strat._step_cycle = _fake_step
            strat.core.warmup_ready = True

            live_clock.set_timer("apg-hb-test", timedelta(milliseconds=150), callback=strat._on_heartbeat)
            await asyncio.sleep(0.55)
            live_clock.cancel_timers()
        finally:
            type(strat).clock = orig_clock

        assert len(step_tids) >= 2
        assert all(tid == main_tid for tid in step_tids)

    try:
        asyncio.run(_run())
        reader = StateReader(data_dir)
        snap = reader.read_snapshot()
        assert snap is not None
        assert snap["status"] == "RUNNING"
        actions = reader.read_actions(limit=20)
        assert any(a["type"] == "delta_update" for a in actions)
    finally:
        strat.store.close()


def test_restart_requires_ownership_before_managing_tagless_exit(tmp_path: Path):
    """Matching price/qty is insufficient. Only locally recorded orders may be managed."""
    from types import SimpleNamespace

    from nautilus_trader.model.enums import OrderSide

    from apg.core.strategy import OrderIntent
    from apg.core.types import Fill, OrderKind, Side

    cfg_path = Path(__file__).resolve().parent / "fixtures" / "test_config.json"
    data_dir = tmp_path / "restart_rt"
    strat = APGNautilusStrategy(
        config=APGNautilusConfig(
            config_path=str(cfg_path),
            data_dir=str(data_dir),
            env_name="testnet",
            dry_run=False,
        )
    )
    try:
        t0 = datetime(2026, 12, 22, 2, 22, 0, tzinfo=timezone.utc)
        lot = strat.core.on_fill(
            Fill(
                ts=t0,
                client_order_id="O-BUY-1",
                side=Side.BUY,
                price=Decimal("44992.8"),
                qty=Decimal("0.005"),
                fee=Decimal("0"),
                kind=OrderKind.ENTRY,
                level=5,
                entry_spacing=Decimal("116.6"),
                order_id="O-BUY-1",
            )
        )
        assert lot is not None
        strat.store.upsert_lot(lot)
        strat.store.commit()
        tp_px = lot.sell_price or lot.target_price

        # An unrecognized matching SELL must never be adopted.
        fake_open_sell = SimpleNamespace(
            client_order_id=SimpleNamespace(value="O-RECON-SELL-1"),
            side=OrderSide.SELL,
            is_reduce_only=True,
            price=tp_px,
            leaves_qty=Decimal("0.005"),
            quantity=Decimal("0.005"),
            tags=None,
        )
        canceled: list[str] = []
        submitted: list[OrderIntent] = []

        class _FakeCache:
            def orders_open(self, **_kw):
                return [fake_open_sell]

            def orders_closed(self, **_kw):
                return []

            def positions_open(self, **_kw):
                return [SimpleNamespace(is_long=True, quantity="0.005", avg_px_open="44992.8")]

        strat._instrument = _btcusdc_perp()
        strat.core.delta = Decimal("70")
        strat.cancel_order = lambda o: canceled.append(o.client_order_id.value)
        strat._submit_limit = lambda intent, px, now: submitted.append(intent)
        # Monkeypatch cache via property override on instance class proxy not needed; test _sync_orders directly
        orig_cache = type(strat).cache
        try:
            type(strat).cache = property(lambda _self: _FakeCache())
            intent = OrderIntent(
                kind=OrderKind.EXIT,
                side=Side.SELL,
                price=tp_px,
                qty=Decimal("0.005"),
                lot_id=lot.lot_id,
                lot_ids=(lot.lot_id,),
            )
            strat._sync_orders([intent], t0)
            assert canceled == []
            assert submitted == []
            assert "O-RECON-SELL-1" not in strat._order_meta
            strat._order_meta["O-RECON-SELL-1"] = {"kind": OrderKind.EXIT, "lot_id": lot.lot_id}
            strat._sync_orders([intent], t0)
            assert canceled == submitted == []

            # Case 2: Exchange position is now 0 and SELL order is in orders_closed (filled offline)
            fake_closed_sell = SimpleNamespace(
                client_order_id=SimpleNamespace(value="O-RECON-SELL-1"),
                venue_order_id=SimpleNamespace(value="999999"),
                side=OrderSide.SELL,
                price=tp_px,
                avg_px=tp_px,
                filled_qty=Decimal("0.005"),
                ts_last=int((t0 + timedelta(minutes=2)).timestamp() * 1_000_000_000),
                tags=None,
            )

            class _FakeCacheOfflineFilled:
                def orders_open(self, **_kw):
                    return []

                def orders_closed(self, **_kw):
                    return [fake_closed_sell]

                def positions_open(self, **_kw):
                    return []

            type(strat).cache = property(lambda _self: _FakeCacheOfflineFilled())
            strat._reconcile_offline_fills()
            assert len(strat.core.ledger.open_lots()) == 0
            assert strat.core.ledger.realized_pnl > 0
            assert strat.store.has_fill_for_client_order("O-RECON-SELL-1")
            actions = StateReader(data_dir).read_actions(limit=20)
            assert any(a["type"] == "offline_fill_reconciled" for a in actions)
        finally:
            type(strat).cache = orig_cache
    finally:
        strat.on_dispose()


def test_review_fixes_two_phase_replace_partial_fill_backoff_and_history_gate(tmp_path: Path):
    """Covers review findings #1, #2 (P0), #3 (P0), #5 (delta & offline buy), #6, #7, and extras."""
    from types import SimpleNamespace

    from nautilus_trader.model.currencies import BNB
    from nautilus_trader.model.enums import OrderSide

    from apg.core.strategy import OrderIntent
    from apg.core.types import Fill, OrderKind, Side

    cfg_path = Path(__file__).resolve().parent / "fixtures" / "test_config.json"
    data_dir = tmp_path / "review_rt"
    strat = APGNautilusStrategy(
        config=APGNautilusConfig(
            config_path=str(cfg_path),
            data_dir=str(data_dir),
            env_name="testnet",
            dry_run=False,
        )
    )
    inst = _btcusdc_perp()
    strat._instrument = inst
    strat.core.delta = Decimal("70")
    t0 = datetime(2026, 12, 22, 3, 0, 0, tzinfo=timezone.utc)

    orig_cache = type(strat).cache
    try:
        # ---- #3 Historical replay gate: warmup_ready must NOT trigger _step_cycle or RUNNING before callback
        strat._replaying_history = True
        strat._status = "WARMING_UP"
        bar_5m_type = BarType(
            inst.id, BarSpecification(5, BarAggregation.MINUTE, PriceType.LAST), AggregationSource.EXTERNAL
        )
        strat._bar_ind_type = bar_5m_type
        for i in range(60):
            ts_ns = int((t0 + timedelta(minutes=5 * (i + 1))).timestamp() * 1_000_000_000)
            px = 45000.0 + (20.0 if i % 2 == 0 else -20.0)
            b = Bar(
                bar_5m_type,
                Price.from_str(f"{px:.1f}"),
                Price.from_str(f"{px + 30:.1f}"),
                Price.from_str(f"{px - 30:.1f}"),
                Price.from_str(f"{px:.1f}"),
                Quantity.from_str("5.000"),
                ts_ns,
                ts_ns,
            )
            strat.on_historical_data(b)
        assert strat.core.warmup_ready is True
        assert strat._replaying_history is True
        assert strat._status == "WARMING_UP"
        # Artificially tighten fill_rate as 10d history would, then finish replay
        strat.core.fill_rate.factor = 0.65
        strat._on_warmup_bars_finished("req-1")
        assert strat._replaying_history is False
        assert strat._status == "RUNNING"
        assert strat.core.fill_rate.factor == 1.0
        assert strat.store.get_kv("anchor_price") is not None

        # ---- #2 Two-phase cancel-then-wait (never overlap PENDING_CANCEL with new order)
        canceled: list[str] = []
        submitted: list[tuple[OrderIntent, Decimal]] = []
        strat.cancel_order = lambda o: canceled.append(o.client_order_id.value)
        strat._submit_limit = lambda intent, px, now: submitted.append((intent, px))

        old_buy = SimpleNamespace(
            client_order_id=SimpleNamespace(value="O-BUY-OLD"),
            side=OrderSide.BUY,
            is_reduce_only=False,
            is_pending_cancel=False,
            is_pending_update=False,
            price=Decimal("44500.0"),
            quantity=Decimal("0.005"),
            leaves_qty=Decimal("0.005"),
            filled_qty=Decimal("0"),
            tags=["APG", "ENTRY", "LVL:6"],
        )

        class _CacheWithOrders:
            def __init__(self, opens, closed=None, positions=None, order_map=None):
                self._opens = opens
                self._closed = closed or []
                self._positions = positions or []
                self._order_map = order_map or {}

            def orders_open(self, **_kw):
                return list(self._opens)

            def orders_closed(self, **_kw):
                return list(self._closed)

            def positions_open(self, **_kw):
                return list(self._positions)

            def order(self, coid):
                return self._order_map.get(coid.value)

        strat._order_meta["O-BUY-OLD"] = {"kind": OrderKind.ENTRY, "level": 6}
        type(strat).cache = property(lambda _self: _CacheWithOrders([old_buy]))
        new_intent = OrderIntent(
            kind=OrderKind.ENTRY,
            side=Side.BUY,
            price=Decimal("44800.0"),
            qty=Decimal("0.005"),
            level=6,
        )
        # Phase 1: only cancel, do NOT submit replacement yet
        strat._sync_orders([new_intent], t0)
        assert canceled == ["O-BUY-OLD"]
        assert submitted == []

        # While PENDING_CANCEL, next heartbeat must NOT cancel again or submit overlapping order
        old_buy.is_pending_cancel = True
        canceled.clear()
        strat._sync_orders([new_intent], t0 + timedelta(seconds=2))
        assert canceled == []
        assert submitted == []

        # Once canceled and removed from orders_open, Phase 2 submits replacement cleanly
        type(strat).cache = property(lambda _self: _CacheWithOrders([]))
        strat._sync_orders([new_intent], t0 + timedelta(seconds=3))
        assert len(submitted) == 1
        assert submitted[0][1] == Decimal("44800.0")

        # ---- #1 Partial-fill SELL protection: leaves_qty == intent.qty -> DO NOT cancel/replace
        canceled.clear()
        submitted.clear()
        strat._order_meta["O-SELL-PARTIAL"] = {"kind": OrderKind.EXIT, "lot_id": "L000001"}
        partial_sell = SimpleNamespace(
            client_order_id=SimpleNamespace(value="O-SELL-PARTIAL"),
            side=OrderSide.SELL,
            is_reduce_only=True,
            is_pending_cancel=False,
            is_pending_update=False,
            price=Decimal("45164.2"),
            quantity=Decimal("0.005"),
            filled_qty=Decimal("0.002"),
            leaves_qty=Decimal("0.003"),
            tags=["APG", "EXIT", "LOTS:L000001"],
        )
        type(strat).cache = property(
            lambda _self: _CacheWithOrders(
                [partial_sell],
                positions=[SimpleNamespace(is_long=True, quantity="0.003", avg_px_open="44992.8")],
            )
        )
        exit_intent = OrderIntent(
            kind=OrderKind.EXIT,
            side=Side.SELL,
            price=Decimal("45164.2"),
            qty=Decimal("0.003"),
            lot_id="L000001",
            lot_ids=("L000001",),
        )
        strat._sync_orders([exit_intent], t0 + timedelta(seconds=4))
        assert canceled == []
        assert submitted == []

        # ---- #7 Reject exponential backoff + extra tick buffer + reset on accept
        strat._order_meta["O-REJ-1"] = {"kind": OrderKind.ENTRY, "level": 8}
        rej_ev = SimpleNamespace(
            client_order_id=SimpleNamespace(value="O-REJ-1"),
            ts_event=int(t0.timestamp() * 1_000_000_000),
            reason="GTX rejected",
            due_post_only=True,
        )
        strat.on_order_rejected(rej_ev)
        assert "E:8" in strat._reject_backoff
        cnt, retry_at = strat._reject_backoff["E:8"]
        assert cnt == 1
        assert retry_at == t0 + timedelta(seconds=2)

        type(strat).cache = property(lambda _self: _CacheWithOrders([]))
        strat._last_ask1 = Decimal("44900.0")
        lvl8_intent = OrderIntent(
            kind=OrderKind.ENTRY, side=Side.BUY, price=Decimal("44900.0"), qty=Decimal("0.005"), level=8
        )
        # Before backoff expires -> skipped
        strat._sync_orders([lvl8_intent], t0 + timedelta(seconds=1))
        assert submitted == []
        # After backoff expires -> submitted with extra 1-tick buffer (ask1 - 2*tick = 44899.8)
        strat._sync_orders([lvl8_intent], t0 + timedelta(seconds=3))
        assert len(submitted) == 1
        assert submitted[0][1] == Decimal("44899.8")

        # Accept clears backoff
        strat._order_meta["O-ACC-1"] = {"kind": OrderKind.ENTRY, "level": 8}
        acc_ev = SimpleNamespace(
            client_order_id=SimpleNamespace(value="O-ACC-1"),
            venue_order_id=SimpleNamespace(value="777"),
            ts_event=int((t0 + timedelta(seconds=4)).timestamp() * 1_000_000_000),
        )
        strat.on_order_accepted(acc_ev)
        assert "E:8" not in strat._reject_backoff

        # ---- #6 Fail-closed control.json & post-stop fill recording without new order submission
        strat._pause_buy = True
        strat.publisher.control_path.write_text("{corrupt json", encoding="utf-8")
        strat._refresh_control()
        assert strat._pause_buy is True  # Fail-closed!

        # Post-stop fill: DB stays open until on_dispose, fill is recorded, NO new orders submitted
        strat._stopping = True
        strat._status = "STOPPED"
        submitted.clear()
        strat._order_meta["O-LATE-BUY"] = {"kind": OrderKind.ENTRY, "level": 7, "entry_spacing": Decimal("100")}
        late_order = SimpleNamespace(filled_qty=Decimal("0.005"), is_closed=True, tags=None)
        type(strat).cache = property(lambda _self: _CacheWithOrders([], order_map={"O-LATE-BUY": late_order}))
        from nautilus_trader.common.component import MessageBus, TestClock
        from nautilus_trader.core.uuid import UUID4
        from nautilus_trader.model.events import OrderFilled
        from nautilus_trader.model.enums import LiquiditySide, OrderType
        from nautilus_trader.model.identifiers import (
            AccountId, ClientOrderId, StrategyId, TradeId, TraderId, VenueOrderId,
        )

        trader = TraderId("TEST-001")
        bus = MessageBus(trader, TestClock())
        bus.subscribe(topic="events.order.*", handler=strat._route_order_event)
        late_fill = OrderFilled(
            trader_id=trader, strategy_id=StrategyId("EXTERNAL"), instrument_id=strat.instrument_id,
            client_order_id=ClientOrderId("O-LATE-BUY"), venue_order_id=VenueOrderId("888"),
            account_id=AccountId("BINANCE-001"), trade_id=TradeId("T-100"), position_id=None,
            order_side=OrderSide.BUY, order_type=OrderType.LIMIT,
            last_px=Price.from_str("44700.0"), last_qty=Quantity.from_str("0.005"),
            currency=USDC, commission=Money(Decimal("0.0001"), BNB), liquidity_side=LiquiditySide.MAKER,
            event_id=UUID4(), ts_event=int((t0 + timedelta(seconds=10)).timestamp() * 1_000_000_000),
            ts_init=0,
        )
        bus.publish("events.order.EXTERNAL", late_fill)
        assert len(strat.core.ledger.open_lots()) == 1
        assert submitted == []  # Never submits orders while stopping
        assert strat.store.fill_count() == 1
        # Duplicate trade_id replay is ignored idempotently
        bus.publish("events.order.EXTERNAL", late_fill)
        assert strat.store.fill_count() == 1
        acts = StateReader(data_dir).read_actions(limit=50)
        assert any(a["type"] == "non_quote_commission" for a in acts)
        assert any(a["type"] == "control_read_error" for a in acts)

        # ---- #5 Offline partial-then-complete SELL reconciliation (delta qty, not boolean skip)
        lot_id = strat.core.ledger.open_lots()[0].lot_id
        # Record a prior partial sell fill of 0.002 in DB + ledger
        strat.core.on_fill(
            Fill(
                ts=t0,
                client_order_id="O-SELL-PART",
                side=Side.SELL,
                price=Decimal("45000.0"),
                qty=Decimal("0.002"),
                fee=Decimal("0"),
                kind=OrderKind.EXIT,
                lot_id=lot_id,
                order_id="O-SELL-PART",
            )
        )
        strat.store.insert_fill(
            ts=t0,
            side="SELL",
            price=Decimal("45000.0"),
            qty=Decimal("0.002"),
            client_order_id="O-SELL-PART",
            kind="EXIT",
            lot_id=lot_id,
            trade_id="T-PART-1",
        )
        strat.store.commit()
        # Exchange now shows 0 position and O-SELL-PART closed with total filled_qty=0.005
        strat._order_meta["O-SELL-PART"] = {"kind": OrderKind.EXIT, "lot_id": lot_id}
        closed_part = SimpleNamespace(
            client_order_id=SimpleNamespace(value="O-SELL-PART"),
            venue_order_id=SimpleNamespace(value="889"),
            side=OrderSide.SELL,
            price=Decimal("45000.0"),
            avg_px=Decimal("45000.0"),
            filled_qty=Decimal("0.005"),
            ts_last=int((t0 + timedelta(seconds=20)).timestamp() * 1_000_000_000),
            tags=["APG", "EXIT", f"LOTS:{lot_id}"],
        )
        type(strat).cache = property(lambda _self: _CacheWithOrders([], closed=[closed_part], positions=[]))
        # The cumulative fill cannot be posted as a fresh execution after a partial exit.
        # Validate the entire allocation before applying the actual outstanding delta.
        _, _, missing = strat._plan_exit(
            strat._order_meta["O-SELL-PART"], closed_part.price, closed_part.filled_qty,
            t0 + timedelta(seconds=20),
        )
        assert missing == Decimal("0.002")
        assert strat.core.ledger.open_lots_qty == Decimal("0.003")
        strat._reconcile_offline_fills()
        assert len(strat.core.ledger.open_lots()) == 0
        assert strat.store.sum_filled_qty_for_client_order("O-SELL-PART") == Decimal("0.005")
    finally:
        type(strat).cache = orig_cache
        strat.on_dispose()


def test_rest_offline_reconcile_and_reduce_only_zero_pos_guard(tmp_path: Path):
    """Reproduces an exchange -2022 scenario:
    1) TP SELL filled while stopped -> Nautilus returns 0 closed orders & 0 position.
    2) REST /fapi/v1/userTrades fallback skips pre-migration BUY and closes L000001 cleanly.
    3) Even if mismatch remains (ex_qty=0), _sync_orders NEVER submits ReduceOnly SELL (-2022 guard).
    """
    from types import SimpleNamespace

    from apg.core.strategy import OrderIntent
    from apg.core.types import Fill, OrderKind, Side

    cfg_path = Path(__file__).resolve().parent / "fixtures" / "test_config.json"
    data_dir = tmp_path / "rest_recon_rt"
    strat = APGNautilusStrategy(
        config=APGNautilusConfig(
            config_path=str(cfg_path),
            data_dir=str(data_dir),
            env_name="testnet",
            dry_run=False,
        )
    )
    inst = _btcusdc_perp()
    strat._instrument = inst
    strat.core.delta = Decimal("70")
    t0 = datetime(2026, 12, 22, 2, 22, 11, tzinfo=timezone.utc)
    orig_cache = type(strat).cache

    class _EmptyCache:
        def orders_open(self, **_kw):
            return []

        def orders_closed(self, **_kw):
            return []

        def positions_open(self, **_kw):
            return []

    try:
        # Seed pre-migration BUY fill (trade_id=None) + open L000001
        lot = strat.core.on_fill(
            Fill(
                ts=t0,
                client_order_id="O-BUY-11",
                side=Side.BUY,
                price=Decimal("44992.8"),
                qty=Decimal("0.005"),
                fee=Decimal("0.04"),
                kind=OrderKind.ENTRY,
                level=5,
                entry_spacing=Decimal("116.6"),
                order_id="O-BUY-11",
            )
        )
        assert lot is not None
        strat.store.upsert_lot(lot)
        strat.store.insert_fill(
            ts=t0,
            side="BUY",
            price=Decimal("44992.8"),
            qty=Decimal("0.005"),
            fee=Decimal("0.04"),
            client_order_id="O-BUY-11",
            order_id="9000000001",
            kind="ENTRY",
            level=5,
            lot_id=lot.lot_id,
            trade_id=None,
        )
        strat.store.commit()
        type(strat).cache = property(lambda _self: _EmptyCache())

        # Part A: With ex_qty=0 and lot still open, _sync_orders must NEVER submit ReduceOnly SELL (-2022)
        submitted: list[OrderIntent] = []
        strat._submit_limit = lambda intent, px, now: submitted.append(intent)
        exit_intent = OrderIntent(
            kind=OrderKind.EXIT,
            side=Side.SELL,
            price=Decimal("45164.2"),
            qty=Decimal("0.005"),
            lot_id=lot.lot_id,
            lot_ids=(lot.lot_id,),
        )
        strat._sync_orders([exit_intent], t0 + timedelta(minutes=10))
        assert submitted == []

        strat._order_meta["O-BUY-11"] = {"kind": OrderKind.ENTRY, "venue_id": "9000000001"}
        strat._order_meta["O-SELL-11"] = {"kind": OrderKind.EXIT, "venue_id": "9000000002", "lot_id": lot.lot_id}
        # Part B: REST userTrades returns both old BUY (9000000001) and offline TP SELL (9000000002)
        strat._fetch_offline_rest_trades = lambda _start: [
            {
                "trade_id": "80001",
                "order_id": "9000000001",
                "side": "BUY",
                "price": Decimal("44992.8"),
                "qty": Decimal("0.005"),
                "commission": Decimal("0.04"),
                "commission_asset": "USDC",
                "ts": t0,
                "time_ms": int(t0.timestamp() * 1000),
            },
            {
                "trade_id": "80002",
                "order_id": "9000000002",
                "side": "SELL",
                "price": Decimal("45164.2"),
                "qty": Decimal("0.005"),
                "commission": Decimal("0.04"),
                "commission_asset": "USDC",
                "ts": t0 + timedelta(minutes=15),
                "time_ms": int((t0 + timedelta(minutes=15)).timestamp() * 1000),
            },
        ]
        strat._reconcile_offline_fills_via_rest(Decimal("0"))
        assert len(strat.core.ledger.open_lots()) == 0
        assert strat.core.ledger.realized_pnl > Decimal("0.7")
        assert strat.store.has_fill_trade_id("80002")
        assert strat.store.fill_count() == 2  # Old BUY not duplicated + offline SELL recorded
        # Re-reading the same response at flat inventory must be idempotent.
        strat._reconcile_offline_fills_via_rest(Decimal("0"))
        assert strat.store.fill_count() == 2
        assert strat.core.ledger.open_lots_qty == 0

        # The same two executions can both occur while offline, with zero net change.
        flat = APGNautilusStrategy(APGNautilusConfig(
            config_path=str(cfg_path), data_dir=str(tmp_path / "flat"),
        ))
        try:
            flat._order_meta = strat._order_meta.copy()
            flat._fetch_offline_rest_trades = strat._fetch_offline_rest_trades
            for _ in range(2):
                flat._reconcile_offline_fills_via_rest(Decimal("0"))
                assert flat.core.ledger.open_lots_qty == 0
                assert flat.store.fill_count() == 2
                assert flat.core.ledger.realized_pnl == strat.core.ledger.realized_pnl
        finally:
            flat.on_dispose()
        acts = StateReader(data_dir).read_actions(limit=20)
        assert any(
            a["type"] == "offline_fill_reconciled" and a["data"].get("source") == "binance_rest_userTrades"
            for a in acts
        )
    finally:
        type(strat).cache = orig_cache
        strat.on_dispose()
