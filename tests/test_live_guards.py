"""Offline checks for order ownership, shutdown, and account recovery."""

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytest.importorskip("nautilus_trader")

from nautilus_trader.common.component import MessageBus, TestClock as NTClock
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import OrderAccepted
from nautilus_trader.model.identifiers import AccountId, ClientOrderId, StrategyId, TraderId, VenueOrderId

from apg.core.checkpoint import TradingCheckpoint
from apg.core.risk import RiskInputs
from apg.core.strategy import OrderIntent, StrategyCore
from apg.core.types import OrderKind, Side
from nautilus import binance_rest
from nautilus import strategy as adapter
from nautilus.strategy import APGNautilusConfig, APGNautilusStrategy

D = Decimal
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.fixture
def strategy(tmp_path, monkeypatch):
    cfg = APGNautilusConfig(config_path=str(Path(__file__).parent / "fixtures/test_config.json"),
                            data_dir=str(tmp_path), live_account=True)
    strat = APGNautilusStrategy(cfg)
    cache = Mock()
    cache.orders_open.return_value = []
    cache.orders_inflight.return_value = []
    cache.positions_open.return_value = []
    cache.order.return_value = None
    cache.account_for_venue.return_value = None
    monkeypatch.setattr(APGNautilusStrategy, "cache", property(lambda _: cache))
    monkeypatch.setattr(APGNautilusStrategy, "clock", property(lambda _: SimpleNamespace(utc_now=lambda: NOW)))
    strat.cancel_order = Mock()
    strat.submit_order = Mock()
    yield strat
    strat.on_dispose()


def _buy(cid):
    return SimpleNamespace(client_order_id=ClientOrderId(cid), side=OrderSide.BUY, is_reduce_only=False,
                           is_pending_cancel=False, leaves_qty=D("0.002"), price=D("45000"))


@pytest.mark.parametrize("dry", [False, True])
def test_shutdown_owned_only_including_inflight(strategy, dry):
    strategy._dry_run = dry
    mine, other, submitted = _buy("own"), _buy("other"), _buy("submitted")
    other.tags = ["APG", "ENTRY", "LVL:1"]
    strategy.cache.orders_open.return_value = [mine, other]
    strategy.cache.orders_inflight.return_value = [submitted]
    for cid in ("own", "submitted"):
        strategy._order_meta[cid] = {"kind": OrderKind.ENTRY}
    strategy.on_stop()
    assert [call.args[0] for call in strategy.cancel_order.call_args_list] == ([] if dry else [mine, submitted])
    strategy.submit_order.assert_not_called()


def test_message_bus_routes_owned_external_and_post_stop_events_only(strategy):
    trader = TraderId("TEST-001")
    bus = MessageBus(trader, NTClock())
    bus.subscribe(topic="events.order.*", handler=strategy._route_order_event)
    strategy.on_order_accepted = Mock()
    strategy._order_meta["own"] = {"kind": OrderKind.ENTRY, "venue_id": "123"}

    def publish(sid, cid, oid="123"):
        event = OrderAccepted(trader, StrategyId(sid), strategy.instrument_id, ClientOrderId(cid),
                              VenueOrderId(oid), AccountId("BINANCE-001"), UUID4(), 1, 1)
        bus.publish(f"events.order.{sid}", event)

    publish("EXTERNAL", "other")
    publish("EXTERNAL", "own", "456")
    publish("TEST-001", "own")
    strategy.on_order_accepted.assert_not_called()
    publish("EXTERNAL", "own")
    strategy.on_order_accepted.assert_called_once()
    strategy._stopping = True
    publish("TEST-001", "own")
    assert strategy.on_order_accepted.call_count == 2


def test_stale_quotes_and_stale_bars_are_independent(strategy):
    strategy._last_quote_at = strategy._last_minute_at = strategy._last_indicator_at = NOW
    assert strategy._fresh_market(NOW)
    for key, secs in (("_last_quote_at", 16), ("_last_minute_at", 76), ("_last_indicator_at", 316)):
        setattr(strategy, key, NOW - timedelta(seconds=secs))
        assert not strategy._fresh_market(NOW)
        setattr(strategy, key, NOW)


def test_inflight_and_cancel_pending_count_once(strategy):
    canceling, inflight = _buy("c"), _buy("i")
    canceling.is_pending_cancel = True
    strategy.cache.orders_open.return_value = [canceling]
    strategy.cache.orders_inflight.return_value = [canceling, inflight]
    strategy._pending_buy_notional = {"i": D("90"), "local": D("90")}
    strategy._pending_submit_qty = {"i": D("0.002"), "local": D("0.002")}
    account = strategy._build_account_state(D("45000"))
    assert account.open_buy_notional == D("270")
    assert account.open_buy_qty == D("0.006")
    assert strategy._external_orders


@pytest.mark.parametrize("contents", [b"{", b"{}", b'{"pause_buy":"false"}', b"\xff"])
def test_corrupt_control_blocks_from_start_until_valid(strategy, contents):
    strategy.publisher.control_path.write_bytes(contents)
    strategy._refresh_control(initial=True)
    assert strategy._pause_buy
    strategy.publisher.control_path.write_text('{"pause_buy":false}')
    strategy._refresh_control()
    assert not strategy._pause_buy


def test_recovery_checks_history_even_if_flat(strategy):
    strategy._order_meta["old"] = {"kind": OrderKind.EXIT, "venue_id": "123"}
    strategy._fetch_offline_rest_trades = Mock(return_value=[])
    strategy.cache.orders_closed.return_value = []
    strategy._reconcile_offline_fills()
    strategy._fetch_offline_rest_trades.assert_called_once()
    assert not strategy._recovery_error
    strategy._fetch_offline_rest_trades.side_effect = TimeoutError()
    strategy._reconcile_offline_fills()
    assert strategy._recovery_error


def test_checkpoint_survives_independent_indicator_warmup(strategy):
    core = strategy.core
    core._guard_active = True
    core._guard_started = NOW
    core._anchor_epoch = 19
    core._shave_pool = D("7.123456")
    core._derisk_active = True
    core._last_derisk_fill_ts = NOW
    core.fill_rate.factor = 1.2
    strategy._checkpoint()
    strategy.store.commit()
    loaded = TradingCheckpoint.model_validate_json(strategy.store.get_kv("trading_state"))
    strategy.core = StrategyCore(strategy.apg_config)
    loaded.restore(strategy.core, same_config=True)
    strategy._history_core = StrategyCore(strategy.apg_config)
    strategy._finalize_warmup()
    assert TradingCheckpoint.capture(strategy.core) == loaded


def test_unpriced_cost_blocks_until_conversion_and_never_double_debits(strategy, monkeypatch, request):
    loop = asyncio.new_event_loop()
    request.addfinalizer(loop.close)
    monkeypatch.setattr(adapter, "fetch_funding", lambda *args: [])
    monkeypatch.setattr(adapter, "fee_conversion_price", Mock(side_effect=TimeoutError))
    strategy._queue_fee("oid", "tid", NOW, "BNB", D("0.01"))
    loop.run_until_complete(strategy._sync_costs())
    assert not strategy._cost_ready
    monkeypatch.setattr(adapter, "fee_conversion_price", lambda *args: D("500"))
    loop.run_until_complete(strategy._sync_costs())
    strategy._queue_fee("oid", "tid", NOW, "BNB", D("0.01"))
    loop.run_until_complete(strategy._sync_costs())
    assert strategy._cost_ready
    assert strategy.store.total_costs() == D("5")
    assert strategy._build_account_state(D("45000")).equity == strategy.apg_config.initial_equity - D("5")


def test_full_history_pages_are_split_without_gaps(monkeypatch):
    end = int(NOW.timestamp() * 1000)
    monkeypatch.setattr(binance_rest.time, "time", lambda: end / 1000)
    pages = []

    def get(path, params, env, timeout):
        lo, hi = params["startTime"], params["endTime"]
        if hi - lo > 10:
            return [None] * 1000
        pages.append((lo, hi))
        return []

    monkeypatch.setattr(binance_rest, "_get", get)
    assert binance_rest.fetch_user_trades(symbol="BTCUSDC", env_name="testnet",
                                          start_time=NOW - timedelta(milliseconds=50)) == []
    assert pages[0][0] == end - 50 and pages[-1][1] == end
    assert all(a[1] + 1 == b[0] for a, b in zip(pages, pages[1:]))


def test_live_cross_uses_exchange_liquidation_and_net_collateral(strategy, monkeypatch):
    strategy.apg_config.instrument.margin_mode = "cross"
    monkeypatch.setattr(adapter, "fetch_account_margin", lambda **kwargs: {
        "available_balance": D("3000"), "total_margin_balance": D("5000"), "maintenance": D("110"),
    })
    monkeypatch.setattr(adapter, "fetch_position_risk", lambda *args: {
        "venue_qty": D("0.1"), "venue_liq": D("14000"), "venue_upnl": D("100"),
        "venue_mark": D("46000"), "venue_maintenance": D("10"),
    })
    strategy.cache.positions_open.return_value = [
        SimpleNamespace(is_long=True, quantity=D("0.1"), avg_px_open=D("45000"))
    ]
    strategy._refresh_exchange_margin_once()
    account = strategy._build_account_state(D("46000"))
    assert account.liquidation_price == D("14000")
    assert account.cross_collateral == D("4800")
    assert account.available_margin <= D("3000")
    assert strategy._account_ready
    strategy.cache.positions_open.return_value = []
    strategy._build_account_state(D("46000"))
    assert not strategy._account_ready

    # Immediately after our own fill, brief REST catch-up window must not flip account_ready False
    import time
    strategy._last_fill_mono = time.monotonic()
    strategy._exchange_margin_wake.clear()
    strategy._build_account_state(D("46000"))
    assert strategy._account_ready
    assert strategy._exchange_margin_wake.is_set()
    # Once the grace window expires without REST catching up, fail-safe still engages
    strategy._last_fill_mono = time.monotonic() - (strategy._exchange_margin_refresh_sec + 1.0)
    strategy._build_account_state(D("46000"))
    assert not strategy._account_ready


def test_stale_cycle_cancels_owned_buy_but_never_touches_external_order(strategy):
    mine, other = _buy("mine"), _buy("other")
    strategy._order_meta["mine"] = {"kind": OrderKind.ENTRY}
    strategy.cache.orders_open.return_value = [mine, other]
    strategy._last_price = D("45000")
    strategy.core.warmup_ready = True
    strategy._step_cycle(NOW)
    strategy.cancel_order.assert_called_once_with(mine)
    strategy.submit_order.assert_not_called()
    assert "data_unavailable" in strategy.core.last_risk_eval.reasons


def test_funding_overlap_debits_once_and_uses_settlement_balances(strategy, monkeypatch, request):
    loop = asyncio.new_event_loop()
    request.addfinalizer(loop.close)
    strategy.store.set_kv("funding_from", (NOW - timedelta(hours=1)).isoformat())
    balances = {"L000001": D("0.001")}
    strategy.store.lot_balances_at = Mock(return_value=balances)
    strategy.core.allocate_funding = Mock()
    payment = {"symbol": strategy._symbol, "incomeType": "FUNDING_FEE", "asset": "USDC",
               "time": int(NOW.timestamp() * 1000), "tranId": "payment", "income": "-0.025"}
    monkeypatch.setattr(adapter, "fetch_funding", lambda *args: [payment])
    for _ in range(2):
        loop.run_until_complete(strategy._sync_costs())
        assert strategy._cost_ready
        assert strategy.core.ledger.cash_costs == D("0.025")
    strategy.core.allocate_funding.assert_called_once_with(D("0.025"), balances)
    strategy.store.lot_balances_at.assert_called_with(NOW)


def test_daily_audit_keeps_cursor_on_failure_then_advances_with_overlap(strategy, request):
    loop = asyncio.new_event_loop()
    request.addfinalizer(loop.close)
    start = NOW - timedelta(days=2)
    strategy.store.set_kv("history_from", start.isoformat())
    strategy._order_meta["old"] = {"kind": OrderKind.EXIT, "venue_id": "123"}
    strategy._fetch_offline_rest_trades = Mock(side_effect=TimeoutError)
    with pytest.raises(TimeoutError):
        loop.run_until_complete(strategy._audit_history(NOW))
    assert strategy.store.get_kv("history_from") == start.isoformat()
    strategy._fetch_offline_rest_trades = Mock(return_value=[])
    loop.run_until_complete(strategy._audit_history(NOW))
    assert strategy.store.get_kv("history_from") == (NOW - timedelta(minutes=2)).isoformat()


def test_preflight_reduces_batch_before_any_submit(strategy):
    strategy._instrument = SimpleNamespace()
    strategy._submit_limit = Mock()
    account = strategy._build_account_state(D("45000"))
    account.available_margin = D("1300")
    strategy.core.risk_engine.evaluate(RiskInputs(
        account=account, close_price=D("45000"), grid_bottom=D("35000"), daily_atr=D("1000"),
    ))
    orders = [
        OrderIntent(OrderKind.ENTRY, Side.BUY, D("45000") - i, D("0.002"), level=i)
        for i in (1, 2)
    ]
    strategy._sync_orders(orders, NOW)
    strategy._submit_limit.assert_called_once_with(orders[0], orders[0].price, NOW)
    assert "low_margin" in strategy._preflight_reasons


def test_shutdown_retries_after_cancel_exception_and_keeps_other_orders_moving(strategy):
    orders = [_buy("first"), _buy("second")]
    for order in orders:
        order.is_open = True
        order.is_closed = False
        strategy._order_meta[order.client_order_id.value] = {"kind": OrderKind.ENTRY}
    strategy.cache.orders_open.return_value = orders
    strategy.cancel_order.side_effect = [TimeoutError(), None, None]
    strategy.on_stop()
    assert strategy.cancel_order.call_count == 2
    assert strategy._stop_pending == {"first", "second"}
    orders[1].is_closed = True
    strategy.cache.order.side_effect = lambda cid: orders[0] if cid.value == "first" else orders[1]
    strategy._check_shutdown(1)
    assert strategy.cancel_order.call_args.args == (orders[0],)
    assert strategy._stop_pending == {"first"}
    orders[0].is_closed = True
    strategy._check_shutdown(1)
    assert not strategy._stop_pending


def test_submit_exception_keeps_live_reservation_and_blocks_replacement(strategy, monkeypatch):
    strategy._instrument = SimpleNamespace(make_price=D, make_qty=D)
    factory = Mock()
    factory.limit.return_value = _buy("uncertain")
    monkeypatch.setattr(APGNautilusStrategy, "order_factory", property(lambda _: factory))
    strategy.submit_order.side_effect = TimeoutError
    intent = OrderIntent(OrderKind.ENTRY, Side.BUY, D("45000"), D("0.002"), level=1)
    strategy._submit_limit(intent, intent.price, NOW)
    strategy._submit_limit(intent, intent.price, NOW)
    assert strategy._recovery_error
    strategy.submit_order.assert_called_once()
    assert strategy._pending_buy_notional["uncertain"] == D("90")
    strategy.on_stop()
    assert "uncertain" in strategy._stop_pending


def test_unverifiable_history_never_silently_clips(monkeypatch):
    monkeypatch.setattr(binance_rest.time, "time", NOW.timestamp)
    get = Mock()
    monkeypatch.setattr(binance_rest, "_get", get)
    with pytest.raises(ValueError, match="retention"):
        binance_rest.fetch_user_trades(symbol="BTCUSDC", env_name="testnet",
                                       start_time=NOW - timedelta(days=90))
    get.assert_not_called()


def test_wrong_directory_rejected_before_client_assembly(strategy):
    from nautilus.live import build_node

    strategy.store.set_kv("owner", f"live|{strategy.instrument_id}|{strategy.apg_config.strategy_id}")
    strategy.store.commit()
    with pytest.raises(RuntimeError, match="different strategy, environment"):
        build_node(strategy._cfg_path, "testnet", strategy.publisher.data_dir)
    assert not (strategy.publisher.data_dir / "logs").exists()
    with pytest.raises(RuntimeError, match="different strategy, environment"):
        build_node(strategy._cfg_path, "live", strategy.publisher.data_dir, dry_run=True)


def test_query_order_returns_none_on_binance_minus_2013(monkeypatch):
    import io
    import urllib.error

    def fake_get(*args, **kwargs):
        raise urllib.error.HTTPError(
            "https://fapi.binance.com/fapi/v1/order", 400, "Bad Request", {},
            io.BytesIO(b'{"code":-2013,"msg":"Order does not exist."}'),
        )

    monkeypatch.setattr(binance_rest, "_get", fake_get)
    assert binance_rest.query_order("BTCUSDC", "missing-coid", "live") is None


def test_recovery_cancels_resting_order_absent_from_cache(strategy, monkeypatch):
    cid = "resting-old"
    strategy._order_meta[cid] = {"kind": OrderKind.ENTRY, "level": 1}
    strategy.store.upsert_order({
        "client_order_id": cid, "strategy_id": strategy.apg_config.strategy_id,
        "symbol": str(strategy.instrument_id), "order_id": "999", "lot_id": None,
        "grid_level": 1, "side": "BUY", "kind": "ENTRY", "order_type": "LIMIT",
        "price": D("45000"), "quantity": D("0.002"), "filled_quantity": D("0"),
        "status": "ACCEPTED", "created_at": NOW - timedelta(days=100), "updated_at": NOW - timedelta(days=100),
        "entry_spacing": None,
    })
    strategy.store.commit()
    strategy.cache.orders_closed.return_value = []
    monkeypatch.setattr(adapter, "query_order", lambda *args: {
        "orderId": 999, "clientOrderId": cid, "symbol": strategy._symbol,
        "side": "BUY", "status": "NEW", "executedQty": "0",
    })
    cancel_mock = Mock(return_value={
        "orderId": 999, "clientOrderId": cid, "symbol": strategy._symbol,
        "side": "BUY", "status": "CANCELED", "executedQty": "0",
    })
    monkeypatch.setattr(adapter, "cancel_order_rest", cancel_mock)
    strategy._fetch_offline_rest_trades = Mock(return_value=[])
    strategy._reconcile_offline_fills()
    assert not strategy._recovery_error
    cancel_mock.assert_called_once_with(strategy._symbol, cid, strategy._env_name)
    assert strategy.store.load_orders(["OPEN", "ACCEPTED", "PARTIALLY_FILLED", "SUBMITTED"]) == []


def test_recovery_and_audit_resolve_unacknowledged_orphan_order(strategy, monkeypatch, request):
    cid = "orphan-submit"
    strategy._order_meta[cid] = {"kind": OrderKind.ENTRY, "level": 1}
    strategy.store.upsert_order({
        "client_order_id": cid, "strategy_id": strategy.apg_config.strategy_id,
        "symbol": str(strategy.instrument_id), "order_id": None, "lot_id": None,
        "grid_level": 1, "side": "BUY", "kind": "ENTRY", "order_type": "LIMIT",
        "price": D("45000"), "quantity": D("0.002"), "filled_quantity": D("0"),
        "status": "OPEN", "created_at": NOW - timedelta(hours=1), "updated_at": NOW - timedelta(hours=1),
        "entry_spacing": None,
    })
    strategy.store.commit()
    strategy.cache.orders_closed.return_value = []
    monkeypatch.setattr(adapter, "query_order", lambda *args: None)
    strategy._fetch_offline_rest_trades = Mock(return_value=[])
    strategy._reconcile_offline_fills()
    assert not strategy._recovery_error
    assert strategy.store.load_orders(["OPEN", "ACCEPTED", "PARTIALLY_FILLED", "SUBMITTED"]) == []

    # Also verify _audit_history resolves a stale unacknowledged row instead of freezing history_from
    loop = asyncio.new_event_loop()
    request.addfinalizer(loop.close)
    cid2 = "orphan-audit"
    strategy._order_meta[cid2] = {"kind": OrderKind.ENTRY, "level": 2}
    strategy.store.upsert_order({
        "client_order_id": cid2, "strategy_id": strategy.apg_config.strategy_id,
        "symbol": str(strategy.instrument_id), "order_id": None, "lot_id": None,
        "grid_level": 2, "side": "BUY", "kind": "ENTRY", "order_type": "LIMIT",
        "price": D("44000"), "quantity": D("0.002"), "filled_quantity": D("0"),
        "status": "OPEN", "created_at": NOW - timedelta(hours=2), "updated_at": NOW - timedelta(hours=2),
        "entry_spacing": None,
    })
    strategy.store.set_kv("history_from", (NOW - timedelta(days=2)).isoformat())
    strategy.store.commit()
    loop.run_until_complete(strategy._audit_history(NOW))
    assert strategy.store.get_kv("history_from") == (NOW - timedelta(minutes=2)).isoformat()
    assert strategy.store.load_orders(["OPEN", "ACCEPTED", "PARTIALLY_FILLED", "SUBMITTED"]) == []


def test_funding_sync_ignores_old_closed_lots_and_clamps_beyond_retention(strategy, monkeypatch, request):
    from apg.core.types import Fill

    loop = asyncio.new_event_loop()
    request.addfinalizer(loop.close)
    old_ts = NOW - timedelta(days=120)
    lot = strategy.core.on_fill(Fill(
        ts=old_ts, client_order_id="old-buy", order_id="old-buy", side=Side.BUY,
        price=D("45000"), qty=D("0.002"), fee=D("0"), kind=OrderKind.ENTRY, level=1,
    ))
    strategy.core.on_fill(Fill(
        ts=old_ts + timedelta(hours=1), client_order_id="old-sell", order_id="old-sell", side=Side.SELL,
        price=D("45500"), qty=D("0.002"), fee=D("0"), kind=OrderKind.EXIT, lot_id=lot.lot_id,
    ))
    captured_starts = []

    def fake_funding(symbol, env, start):
        captured_starts.append(start)
        return []

    monkeypatch.setattr(adapter, "fetch_funding", fake_funding)
    loop.run_until_complete(strategy._sync_costs())
    assert strategy._cost_ready
    assert captured_starts == []  # No open lots -> start == now -> no fetch needed

    # Now add an open lot older than 89d: must clamp to retention floor instead of failing forever
    strategy.core.on_fill(Fill(
        ts=old_ts, client_order_id="open-old-buy", order_id="open-old-buy", side=Side.BUY,
        price=D("45000"), qty=D("0.002"), fee=D("0"), kind=OrderKind.ENTRY, level=2,
    ))
    loop.run_until_complete(strategy._sync_costs())
    assert strategy._cost_ready
    assert len(captured_starts) == 1
    assert captured_starts[0] == NOW - timedelta(days=88, hours=23)
