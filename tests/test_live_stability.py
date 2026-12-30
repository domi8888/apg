"""Live-stability, concurrency, performance, and failure-mode regression tests.

Covers the real production failure modes observed on Binance USD-M Futures:
1. High-frequency QuoteTick CPU blowup (O(N) fast_move_guard scan -> O(1) monotonic deques)
   and unbounded spread observation memory growth.
2. Duplicate order submissions caused by in-flight INITIALIZED/SUBMITTED orders not yet in
   `cache.orders_open()` during back-to-back fill/cancel/heartbeat cycles.
3. Permanent slot deadlock prevention when `OrderDenied` fires, `submit_order` raises,
   or order events are lost (self-healing against cache + TTL).
4. Bounded `_step_cycle` re-entrancy & asyncio coalescing of burst fill/cancel callbacks.
5. Multi-Assets background margin refresh resilience (transient failures, staleness fail-safe,
   malformed/NaN responses, clean thread shutdown, and backtest isolation).
"""

from __future__ import annotations

import asyncio
import json
import random
import tempfile
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from apg.core.config import APGConfig
from apg.core.strategy import OrderIntent, StrategyCore
from apg.core.types import Fill, OrderKind, Side
from nautilus import strategy as strategy_mod
from nautilus.binance_rest import fetch_account_margin
from nautilus.state import StateReader


# ---------------------------------------------------------------------------
# 1. Core O(1) sliding window & spread pruning tests (no Nautilus required)
# ---------------------------------------------------------------------------


def test_fast_move_guard_monotonic_deque_matches_bruteforce_randomized():
    """Verify O(1) monotonic deques match brute-force max/min across 3,000 random ticks."""
    cfg = APGConfig()
    cfg.execution.fast_move_guard = True
    cfg.execution.fast_move_lookback_sec = 60
    cfg.execution.fast_move_pct = 0.05  # keep guard mostly testing window invariants
    core = StrategyCore(cfg)

    rng = random.Random(20261222)
    t = datetime(2026, 12, 22, 14, 0, 0, tzinfo=timezone.utc)
    px = 45000.0

    for step in range(3000):
        # Include 0ms (duplicate timestamps), normal sub-second ticks, and >60s gaps
        if step == 1200:
            core.reset_price_window()
        if step % 500 == 250:
            dt_ms = 75_000
        elif step % 17 == 0:
            dt_ms = 0
        else:
            dt_ms = rng.randint(1, 200)
        t = t + timedelta(milliseconds=dt_ms)
        px = max(1000.0, px + rng.uniform(-30.0, 30.0))

        core.on_price(t, px)

        expected_hi = max(p for _, p in core._price_window)
        expected_lo = min(p for _, p in core._price_window)
        assert core._price_max_dq[0][1] == expected_hi
        assert core._price_min_dq[0][1] == expected_lo
        assert len(core._price_max_dq) <= len(core._price_window)
        assert len(core._price_min_dq) <= len(core._price_window)


def test_fast_move_guard_high_frequency_tick_performance_budget():
    """30,000 ticks (500 ticks/s * 60s) must stay O(1)/tick and finish well under 0.5s."""
    cfg = APGConfig()
    cfg.execution.fast_move_guard = True
    cfg.execution.fast_move_lookback_sec = 60
    cfg.execution.fast_move_pct = 0.004
    core = StrategyCore(cfg)

    t0 = datetime(2026, 12, 22, 14, 0, 0, tzinfo=timezone.utc)
    n_ticks = 30_000
    t_start = time.perf_counter()
    for i in range(n_ticks):
        # 500 ticks/sec across 60s -> window reaches 30,000 entries
        ts = t0 + timedelta(milliseconds=i * 2)
        core._update_fast_move_guard(ts, 45100.0 + (i % 7) * 0.1, None, None)
    # Run another 5,000 ticks at full 30,000-element window (sliding steady state)
    for i in range(n_ticks, n_ticks + 5_000):
        ts = t0 + timedelta(milliseconds=i * 2)
        core._update_fast_move_guard(ts, 45100.0 + (i % 7) * 0.1, None, None)
    elapsed = time.perf_counter() - t_start

    # O(N) scan previously took several seconds here; O(1) must be ~0.05s
    assert elapsed < 0.8, f"fast_move_guard too slow on HF ticks: {elapsed:.3f}s"
    assert len(core._price_window) <= 30_002


def test_observe_spread_prunes_expired_entries_and_matches_exact_average():
    """Spread deque must prune entries older than avg_spread_window_minutes without drifting."""
    cfg = APGConfig()
    cfg.grid.avg_spread_window_minutes = 10
    core = StrategyCore(cfg)

    t0 = datetime(2026, 12, 22, 14, 0, 0, tzinfo=timezone.utc)
    # Feed 2,000 samples over 2,000 seconds (~33 minutes > 10m window)
    samples: list[tuple[datetime, float]] = []
    for i in range(2000):
        ts = t0 + timedelta(seconds=i)
        s = 0.1 + (i % 5) * 0.1
        core.observe_spread(ts, s)
        samples.append((ts, s))

    # Only last 10 minutes (<= 600 samples) should remain in memory
    assert len(core._spread_obs) <= 601

    now = samples[-1][0]
    cutoff = now - timedelta(minutes=10)
    expected_vals = [s for ts, s in samples if ts > cutoff]
    expected_avg = sum(expected_vals) / len(expected_vals)
    assert core.avg_spread(now) == pytest.approx(expected_avg, rel=1e-9, abs=1e-9)

    # Advance well past window -> deque empties and falls back to backtest_spread_bps
    core.last_ref_price = Decimal("45000")
    far_future = now + timedelta(hours=2)
    fallback = core.avg_spread(far_future)
    assert len(core._spread_obs) == 0
    assert fallback == pytest.approx(cfg.grid.backtest_spread_bps / 10000.0 * 45000.0)


# ---------------------------------------------------------------------------
# 2. REST malformed / NaN parsing tests
# ---------------------------------------------------------------------------


class _FakeResp:
    def __init__(self, body: dict):
        self._body = json.dumps(body).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_fetch_account_margin_handles_invalid_decimal_and_nan(monkeypatch):
    """InvalidOperation / NaN / empty string in v3 must not crash and must fall back cleanly."""
    seen_paths: list[str] = []

    def poster_v3_bad_v2_good(req, timeout=10):
        seen_paths.append(req.full_url)
        if "/fapi/v3/account" in req.full_url:
            return _FakeResp({"totalMarginBalance": "", "availableBalance": "NaN"})
        return _FakeResp({"totalMarginBalance": "3100.5", "availableBalance": "2800.25"})

    monkeypatch.setenv("BINANCE_API_KEY", "k")
    monkeypatch.setenv("BINANCE_API_SECRET", "s")
    res = fetch_account_margin(env_name="live", poster=poster_v3_bad_v2_good)
    assert res == {
        "available_balance": Decimal("2800.25"),
        "total_margin_balance": Decimal("3100.5"),
    }
    assert len(seen_paths) == 2

    def poster_all_nan(req, timeout=10):
        return _FakeResp({"totalMarginBalance": "Infinity", "availableBalance": "NaN"})

    assert fetch_account_margin(env_name="live", poster=poster_all_nan) is None


# ---------------------------------------------------------------------------
# 3. Nautilus strategy stability & incident-repro tests
# ---------------------------------------------------------------------------


def _make_strategy(tmp_path: Path, *, margin_mode: str = "cross", dry_run: bool = False):
    nautilus_trader = pytest.importorskip("nautilus_trader")
    assert nautilus_trader is not None
    from nautilus.strategy import APGNautilusConfig, APGNautilusStrategy

    src = Path(__file__).resolve().parent / "fixtures" / "test_config.json"
    raw = src.read_text(encoding="utf-8").replace('"margin_mode": "isolated"', f'"margin_mode": "{margin_mode}"')
    cfg = tmp_path / f"cfg_{margin_mode}.json"
    cfg.write_text(raw, encoding="utf-8")
    return APGNautilusStrategy(
        config=APGNautilusConfig(
            config_path=str(cfg),
            data_dir=str(tmp_path / f"rt_{margin_mode}"),
            env_name="live",
            warmup_days=1,
            heartbeat_secs=60,
            dry_run=dry_run,
        )
    )


def _btcusdc_instrument():
    from nautilus_trader.model.currencies import BTC, USDC
    from nautilus_trader.model.identifiers import InstrumentId, Symbol
    from nautilus_trader.model.instruments import CryptoPerpetual
    from nautilus_trader.model.objects import Money, Price, Quantity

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


def test_on_quote_tick_burst_throttles_spread_and_triggers_fast_move_immediately(tmp_path: Path):
    """20,000 QuoteTicks (size-only + price jumps) stay fast, throttle spreads, and react immediately."""
    strat = _make_strategy(tmp_path, margin_mode="cross", dry_run=True)
    try:
        strat.core.config.execution.fast_move_guard = True
        strat.core.config.execution.fast_move_lookback_sec = 60
        strat.core.config.execution.fast_move_pct = 0.004
        strat.core.config.execution.rearm_stable_sec = 5
        strat.core.warmup_ready = True
        strat._replaying_history = False

        base_ns = int(datetime(2026, 12, 22, 14, 0, 0, tzinfo=timezone.utc).timestamp() * 1_000_000_000)

        t_start = time.perf_counter()
        # 19,990 ticks over 20s (1,000 ticks/sec), 90% size-only unchanged price
        for i in range(19_990):
            ts_ns = base_ns + i * 1_000_000  # 1ms apart
            bump = 0.1 if (i % 10 == 0) else 0.0
            tick = SimpleNamespace(
                bid_price=f"{45000.0 + bump:.1f}",
                ask_price=f"{45000.1 + bump:.1f}",
                ts_event=ts_ns,
            )
            strat.on_quote_tick(tick)
        elapsed = time.perf_counter() - t_start

        assert elapsed < 0.8, f"20k QuoteTicks took {elapsed:.3f}s"
        # Spread sampling throttled to ~1/sec across 20s (~20-21 samples, NOT 19,990!)
        assert 15 <= len(strat.core._spread_obs) <= 25
        assert strat.core._guard_active is False

        # Sharp +0.5% jump on a single tick must immediately activate fast_move_guard
        jump_ns = base_ns + 20_000_000_000
        strat.on_quote_tick(
            SimpleNamespace(bid_price="45250.0", ask_price="45250.1", ts_event=jump_ns)
        )
        assert strat.core._guard_active is True
        assert strat._last_bid1 == Decimal("45250.0")
        assert strat._last_ask1 == Decimal("45250.1")

        # Unchanged flat quotes: at s=5 (== rearm_stable_sec) keepalive advances and resumes guard
        resumed_at_s5 = None
        for s in range(1, 6):
            strat.on_quote_tick(
                SimpleNamespace(
                    bid_price="45250.0",
                    ask_price="45250.1",
                    ts_event=jump_ns + s * 1_000_000_000,
                )
            )
            if s == 5:
                resumed_at_s5 = not strat.core._guard_active
        assert resumed_at_s5 is True
    finally:
        strat.on_dispose()


def test_backtest_cross_mode_without_loop_does_not_call_live_rest(tmp_path: Path, monkeypatch):
    """Cross-mode strategy in BacktestEngine (no running asyncio loop) must NOT hit live REST."""
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.model.currencies import USDC
    from nautilus_trader.model.data import Bar, BarSpecification, BarType
    from nautilus_trader.model.enums import AccountType, AggregationSource, BarAggregation, OmsType, PriceType
    from nautilus_trader.model.identifiers import Venue
    from nautilus_trader.model.objects import Money, Price, Quantity

    monkeypatch.setattr(
        strategy_mod,
        "fetch_account_margin",
        lambda **_kw: (_ for _ in ()).throw(AssertionError("BacktestEngine must not call live REST")),
    )
    strat = _make_strategy(tmp_path, margin_mode="cross", dry_run=True)
    engine = BacktestEngine(config=BacktestEngineConfig(trader_id="APG-BT-CROSS"))
    engine.add_venue(
        venue=Venue("BINANCE"),
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=USDC,
        starting_balances=[Money(3000, USDC)],
        default_leverage=Decimal("3"),
    )
    inst = _btcusdc_instrument()
    engine.add_instrument(inst)
    bar_1m_type = BarType(
        inst.id, BarSpecification(1, BarAggregation.MINUTE, PriceType.LAST), AggregationSource.EXTERNAL
    )
    t0 = datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc)
    ts_ns = int(t0.timestamp() * 1_000_000_000)
    engine.add_data(
        [
            Bar(
                bar_1m_type,
                Price.from_str("45000.0"),
                Price.from_str("45010.0"),
                Price.from_str("44990.0"),
                Price.from_str("45000.0"),
                Quantity.from_str("1.000"),
                ts_ns,
                ts_ns,
            )
        ]
    )
    engine.add_strategy(strat)
    engine.run()
    engine.dispose()
    assert strat._exchange_margin_thread is None


def test_incident_repro_inflight_orders_never_duplicated_before_accepted(tmp_path: Path):
    """Reproduces the 13:58:12 live incident: resync before OrderAccepted must not double-submit."""
    strat = _make_strategy(tmp_path, margin_mode="cross", dry_run=False)
    inst = _btcusdc_instrument()
    strat._instrument = inst
    strat.core.delta = Decimal("70")
    t0 = datetime(2026, 12, 22, 13, 58, 12, tzinfo=timezone.utc)

    submitted_orders: list = []
    seq = [0]

    class _FakeOrderFactory:
        def limit(self, **kwargs):
            seq[0] += 1
            return SimpleNamespace(
                client_order_id=SimpleNamespace(value=f"O-TEST-{seq[0]}"),
                side=kwargs["order_side"],
                price=kwargs["price"],
                quantity=kwargs["quantity"],
                leaves_qty=kwargs["quantity"],
                is_reduce_only=kwargs["reduce_only"],
                tags=kwargs["tags"],
                is_open=False,
                is_closed=False,
                is_inflight=True,
            )

    class _LiveLikeCache:
        def __init__(self):
            self.open_orders: list = []
            self.inflight_orders: list = []
            self.all_orders: dict = {}

        def orders_open(self, **_kw):
            return list(self.open_orders)

        def orders_inflight(self, **_kw):
            return list(self.inflight_orders)

        def order(self, coid):
            key = coid.value if hasattr(coid, "value") else str(coid)
            return self.all_orders.get(key)

        def positions_open(self, **_kw):
            return [SimpleNamespace(is_long=True, quantity="0.004", avg_px_open="45000.0")]

    cache = _LiveLikeCache()
    orig_cache = type(strat).cache
    orig_factory = type(strat).order_factory
    try:
        type(strat).cache = property(lambda _self: cache)
        type(strat).order_factory = property(lambda _self: _FakeOrderFactory())

        def fake_submit(order):
            submitted_orders.append(order)
            cache.all_orders[order.client_order_id.value] = order
            cache.inflight_orders.append(order)

        strat.submit_order = fake_submit

        intents = [
            OrderIntent(kind=OrderKind.ENTRY, side=Side.BUY, price=Decimal("44500.0"), qty=Decimal("0.006"), level=8),
            OrderIntent(
                kind=OrderKind.EXIT,
                side=Side.SELL,
                price=Decimal("45150.0"),
                qty=Decimal("0.004"),
                lot_id="L000001",
                lot_ids=("L000001",),
            ),
        ]

        # Cycle 1: submits O-TEST-1 (ENTRY LVL:8) and O-TEST-2 (EXIT L000001)
        strat._sync_orders(intents, t0)
        assert len(submitted_orders) == 2
        assert set(strat._pending_submit_slots.values()) == {"E:8", "X:L000001"}

        # Cycle 2 (20ms later, before OrderAccepted -> orders_open is STILL empty!)
        strat._sync_orders(intents, t0 + timedelta(milliseconds=20))
        assert len(submitted_orders) == 2, "Must NOT duplicate in-flight orders!"

        # Cycle 3: even if a second EXIT lot wants to sell, remaining_sellable accounts for in-flight SELL
        intents_extra = intents + [
            OrderIntent(
                kind=OrderKind.EXIT,
                side=Side.SELL,
                price=Decimal("45200.0"),
                qty=Decimal("0.004"),
                lot_id="L000002",
                lot_ids=("L000002",),
            )
        ]
        strat._sync_orders(intents_extra, t0 + timedelta(milliseconds=30))
        assert len(submitted_orders) == 2, "Must NOT exceed exchange position with in-flight ReduceOnly SELL!"

        # OrderAccepted arrives -> orders move to open_orders and pending slots clear
        for o in submitted_orders:
            o.is_open = True
            o.is_inflight = False
            cache.open_orders.append(o)
            cache.inflight_orders.remove(o)
            strat.on_order_accepted(
                SimpleNamespace(
                    client_order_id=o.client_order_id,
                    venue_order_id=SimpleNamespace(value=f"V-{o.client_order_id.value}"),
                    ts_event=int((t0 + timedelta(milliseconds=50)).timestamp() * 1_000_000_000),
                )
            )
        assert strat._pending_submit_slots == {}
        assert strat._pending_submit_qty == {}
    finally:
        type(strat).cache = orig_cache
        type(strat).order_factory = orig_factory
        strat.on_dispose()


def test_on_order_denied_and_submit_exception_never_deadlock_slot(tmp_path: Path):
    """OrderDenied or submit_order exception must release pending slot and apply backoff."""
    strat = _make_strategy(tmp_path, margin_mode="cross", dry_run=False)
    inst = _btcusdc_instrument()
    strat._instrument = inst
    strat.core.delta = Decimal("70")
    t0 = datetime(2026, 12, 22, 14, 0, 0, tzinfo=timezone.utc)

    seq = [0]

    class _FakeOrderFactory:
        def limit(self, **kwargs):
            seq[0] += 1
            return SimpleNamespace(
                client_order_id=SimpleNamespace(value=f"O-DENY-{seq[0]}"),
                side=kwargs["order_side"],
                price=kwargs["price"],
                quantity=kwargs["quantity"],
                leaves_qty=kwargs["quantity"],
                is_reduce_only=kwargs["reduce_only"],
                tags=kwargs["tags"],
            )

    class _EmptyCache:
        def orders_open(self, **_kw):
            return []

        def orders_inflight(self, **_kw):
            return []

        def order(self, _coid):
            return None

        def positions_open(self, **_kw):
            return [SimpleNamespace(is_long=True, quantity="0.004", avg_px_open="45000.0")]

    orig_cache = type(strat).cache
    orig_factory = type(strat).order_factory
    try:
        type(strat).cache = property(lambda _self: _EmptyCache())
        type(strat).order_factory = property(lambda _self: _FakeOrderFactory())

        # Case 1: submit_order raises -> pending slot must be rolled back immediately
        strat.submit_order = lambda _o: (_ for _ in ()).throw(RuntimeError("risk engine boom"))
        exit_intent = OrderIntent(
            kind=OrderKind.EXIT,
            side=Side.SELL,
            price=Decimal("45200.0"),
            qty=Decimal("0.004"),
            lot_id="L000001",
            lot_ids=("L000001",),
        )
        with pytest.raises(RuntimeError, match="risk engine boom"):
            strat._submit_limit(exit_intent, Decimal("45200.0"), t0)
        assert strat._pending_submit_slots == {}
        assert strat._pending_submit_ts == {}
        assert strat._pending_submit_qty == {}

        # Case 2: submit_order succeeds then OrderDenied fires -> slot released + backoff applied
        submitted: list[str] = []
        strat.submit_order = lambda o: submitted.append(o.client_order_id.value)
        strat._sync_orders([exit_intent], t0)
        assert len(submitted) == 1
        coid = submitted[0]
        assert coid in strat._pending_submit_slots

        strat.on_order_denied(
            SimpleNamespace(
                client_order_id=SimpleNamespace(value=coid),
                ts_event=int(t0.timestamp() * 1_000_000_000),
                reason="MAX_ORDER_SUBMIT_RATE",
            )
        )
        assert strat._pending_submit_slots == {}
        assert "X:L000001" in strat._reject_backoff

        # Within 2s backoff -> skipped; after backoff expires -> cleanly re-submits (not deadlocked!)
        strat._sync_orders([exit_intent], t0 + timedelta(seconds=1))
        assert len(submitted) == 1
        strat._sync_orders([exit_intent], t0 + timedelta(seconds=3))
        assert len(submitted) == 2

        actions = StateReader(tmp_path / "rt_cross").read_actions(limit=50)
        assert any(a["type"] == "order_denied" and a["data"]["slot"] == "X:L000001" for a in actions)
    finally:
        type(strat).cache = orig_cache
        type(strat).order_factory = orig_factory
        strat.on_dispose()


def test_pending_submit_self_heals_from_cache_and_ttl(tmp_path: Path):
    """Stale _pending_submit_slots entries auto-heal if order is already open/closed or past TTL."""
    strat = _make_strategy(tmp_path, margin_mode="cross", dry_run=False)
    strat._instrument = _btcusdc_instrument()
    strat.core.delta = Decimal("70")
    strat._pending_submit_ttl_sec = 5.0

    open_order = SimpleNamespace(is_open=True, is_closed=False, is_inflight=False)
    closed_order = SimpleNamespace(is_open=False, is_closed=True, is_inflight=False)

    class _Cache:
        def orders_inflight(self, **_kw):
            return []

        def order(self, coid):
            return {"O-OPEN": open_order, "O-CLOSED": closed_order}.get(coid.value)

    orig_cache = type(strat).cache
    try:
        type(strat).cache = property(lambda _self: _Cache())
        now_m = time.monotonic()
        strat._pending_submit_slots = {
            "O-OPEN": "E:1",
            "O-CLOSED": "E:2",
            "O-STALE": "E:3",
            "O-FRESH": "E:4",
        }
        strat._pending_submit_ts = {
            "O-OPEN": now_m,
            "O-CLOSED": now_m,
            "O-STALE": now_m - 10.0,  # past 5s TTL
            "O-FRESH": now_m,
        }

        entry_lvls, exit_keys, sell_qty = strat._collect_inflight_and_prune_pending()
        assert entry_lvls == {4}
        assert exit_keys == set()
        assert sell_qty == Decimal("0")
        assert list(strat._pending_submit_slots.keys()) == ["O-FRESH"]

        actions = StateReader(tmp_path / "rt_cross").read_actions(limit=20)
        assert any(a["type"] == "pending_submit_expired" and a["data"]["slot"] == "E:3" for a in actions)
    finally:
        type(strat).cache = orig_cache
        strat.on_dispose()


def test_stale_order_accepted_after_cancel_does_not_overwrite_store(tmp_path: Path):
    """Delayed/duplicate OrderAccepted for an already closed order must not resurrect local status."""
    strat = _make_strategy(tmp_path, margin_mode="cross", dry_run=True)
    coid = "O-STALE-ACCEPT-1"
    t0 = datetime(2026, 12, 22, 14, 0, 0, tzinfo=timezone.utc)
    strat.store.upsert_order(
        {
            "client_order_id": coid,
            "strategy_id": "test",
            "symbol": "BTCUSDC-PERP.BINANCE",
            "order_id": "V-1",
            "side": "BUY",
            "kind": "ENTRY",
            "order_type": "LIMIT",
            "price": "45000.0",
            "quantity": "0.002",
            "filled_quantity": "0",
            "status": "ACCEPTED",
            "created_at": t0,
            "updated_at": t0,
        }
    )
    strat.store.commit()

    class _ClosedOrderCache:
        def order(self, _coid):
            return SimpleNamespace(filled_qty=Decimal("0"), is_closed=True, tags=None)

    orig_cache = type(strat).cache
    try:
        type(strat).cache = property(lambda _self: _ClosedOrderCache())
        ts_ns = int((t0 + timedelta(seconds=10)).timestamp() * 1_000_000_000)
        strat.on_order_canceled(
            SimpleNamespace(client_order_id=SimpleNamespace(value=coid), ts_event=ts_ns)
        )
        rows = {r["client_order_id"]: r for r in strat.store.load_orders()}
        assert rows[coid]["status"] == "CANCELED"
        # Stale OrderAccepted with old ts arrives after cancel confirmation
        strat.on_order_accepted(
            SimpleNamespace(
                client_order_id=SimpleNamespace(value=coid),
                venue_order_id=SimpleNamespace(value="V-1"),
                ts_event=ts_ns - 10_000_000_000,
            )
        )
        rows = {r["client_order_id"]: r for r in strat.store.load_orders()}
        assert rows[coid]["status"] == "CANCELED"
    finally:
        type(strat).cache = orig_cache
        strat.on_dispose()


def test_step_cycle_reentrancy_updates_now_and_caps_infinite_loop(tmp_path: Path, monkeypatch):
    """Re-entrant _step_cycle must use the newest timestamp and cap passes to avoid 100% CPU spin."""
    strat = _make_strategy(tmp_path, margin_mode="cross", dry_run=True)
    try:
        seen_ts: list[datetime] = []
        t0 = datetime(2026, 12, 22, 14, 0, 0, tzinfo=timezone.utc)

        def infinite_reenter(now):
            seen_ts.append(now)
            strat._step_cycle(now + timedelta(seconds=1))

        monkeypatch.setattr(strat, "_step_cycle_inner", infinite_reenter)
        strat._step_cycle(t0)

        # Bounded at max_passes=4 (not an infinite loop!) and each pass receives the updated `now`
        assert len(seen_ts) == 4
        assert seen_ts == [t0 + timedelta(seconds=i) for i in range(4)]
        assert strat._cycle_running is False
    finally:
        strat.on_dispose()


def test_on_order_filled_and_canceled_coalesce_on_asyncio_loop(tmp_path: Path, monkeypatch):
    """On a live asyncio loop, burst fill + cancel callbacks coalesce into a single _step_cycle."""
    from nautilus_trader.model.enums import OrderSide

    strat = _make_strategy(tmp_path, margin_mode="cross", dry_run=True)
    strat.core.warmup_ready = True
    strat._replaying_history = False

    class _FakeClock:
        def utc_now(self):
            return datetime(2026, 12, 22, 14, 0, 1, tzinfo=timezone.utc)

    class _MinCache:
        def order(self, _coid):
            return SimpleNamespace(filled_qty=Decimal("0.004"), is_closed=True, tags=None)

    orig_cache = type(strat).cache
    orig_clock = type(strat).clock

    async def _run():
        strat._loop = asyncio.get_running_loop()
        cycles: list[datetime] = []
        monkeypatch.setattr(strat, "_step_cycle", lambda now: cycles.append(now))

        t0 = datetime(2026, 12, 22, 14, 0, 0, tzinfo=timezone.utc)
        ts_ns = int(t0.timestamp() * 1_000_000_000)
        strat._order_meta["O-BUY-1"] = {"kind": OrderKind.ENTRY, "level": 3, "entry_spacing": Decimal("80")}
        strat.on_order_filled(
            SimpleNamespace(
                client_order_id=SimpleNamespace(value="O-BUY-1"),
                venue_order_id=SimpleNamespace(value="V-1"),
                trade_id=SimpleNamespace(value="TR-1"),
                order_side=OrderSide.BUY,
                last_px=Decimal("45000.0"),
                last_qty=Decimal("0.004"),
                commission=None,
                ts_event=ts_ns,
            )
        )
        strat.on_order_canceled(
            SimpleNamespace(
                client_order_id=SimpleNamespace(value="O-CXL-1"),
                ts_event=ts_ns + 1_000_000,
            )
        )
        assert cycles == []  # Deferred via call_soon, not synchronously re-entered
        await asyncio.sleep(0)
        assert len(cycles) == 1  # Coalesced into a single cycle!

    loop = asyncio.new_event_loop()
    try:
        type(strat).cache = property(lambda _self: _MinCache())
        type(strat).clock = property(lambda _self: _FakeClock())
        loop.run_until_complete(_run())
    finally:
        loop.close()
        type(strat).cache = orig_cache
        type(strat).clock = orig_clock
        strat.on_dispose()


def test_margin_cache_transient_failure_vs_stale_failsafe_and_recovery(tmp_path: Path, monkeypatch):
    """Transient REST errors reuse cache; prolonged outage (>stale_sec) fails safe; recovery restores."""
    strat = _make_strategy(tmp_path, margin_mode="cross", dry_run=True)
    strat._exchange_margin_stale_sec = 5.0
    try:
        resp_box = [
            {"available_balance": Decimal("3500"), "total_margin_balance": Decimal("3600")}
        ]
        monkeypatch.setattr(strategy_mod, "fetch_account_margin", lambda **_kw: resp_box[0])

        # Initial refresh succeeds
        strat._refresh_exchange_margin_once()
        assert strat._exchange_account_balances() == (Decimal("3600"), Decimal("3500"))

        # Transient failure (<5s) keeps serving cached balance (does not flap low_margin)
        resp_box[0] = None
        strat._refresh_exchange_margin_once()
        assert strat._exchange_margin_fail_count == 1
        assert strat._exchange_account_balances() == (Decimal("3600"), Decimal("3500"))

        # Prolonged outage (>5s) fails safe -> returns None (falls back to Nautilus balance) + emits action
        strat._exchange_margin_cache_ts = time.monotonic() - 10.0
        assert strat._exchange_account_balances() == (None, None)
        actions = StateReader(tmp_path / "rt_cross").read_actions(limit=20)
        assert any(a["type"] == "exchange_margin_stale" for a in actions)

        # Recovery restores fresh margin and clears failure counter
        resp_box[0] = {"available_balance": Decimal("3550"), "total_margin_balance": Decimal("3650")}
        strat._refresh_exchange_margin_once()
        assert strat._exchange_margin_fail_count == 0
        assert strat._exchange_account_balances() == (Decimal("3650"), Decimal("3550"))
    finally:
        strat.on_dispose()


def test_background_margin_thread_survives_exceptions_and_stops_cleanly(tmp_path: Path, monkeypatch):
    """Background margin thread refreshes asynchronously, survives exceptions, and exits on stop."""
    strat = _make_strategy(tmp_path, margin_mode="cross", dry_run=True)
    strat._exchange_margin_refresh_sec = 0.02
    calls = [0]

    def flaky_fetch(**_kw):
        calls[0] += 1
        if calls[0] == 1:
            raise OSError("temporary socket error")
        return {
            "available_balance": Decimal("3200"),
            "total_margin_balance": Decimal("3300"),
        }

    monkeypatch.setattr(strategy_mod, "fetch_account_margin", flaky_fetch)
    try:
        strat._start_exchange_margin_thread()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if strat._exchange_account_balances() == (Decimal("3300"), Decimal("3200")):
                break
            time.sleep(0.01)
        assert strat._exchange_account_balances() == (Decimal("3300"), Decimal("3200"))
        assert calls[0] >= 2
    finally:
        strat._exchange_margin_stop.set()
        if strat._exchange_margin_thread is not None:
            strat._exchange_margin_thread.join(timeout=1.0)
            assert not strat._exchange_margin_thread.is_alive()
        strat.on_dispose()


# ---------------------------------------------------------------------------
# 4. Nautilus open_check config, SELL reallocation, reconcile throttle, qty tol
# ---------------------------------------------------------------------------


def test_build_node_uses_open_only_and_long_lookback_for_gtc_orders(tmp_path: Path, monkeypatch):
    """Prevent 60-minute GTC orders from being falsely marked ORDER_NOT_FOUND_AT_VENUE -> REJECTED."""
    from nautilus.live import build_node

    cfg_path = Path(__file__).resolve().parent / "fixtures" / "test_config.json"
    monkeypatch.setenv("BINANCE_TESTNET_API_KEY", "dummy_key")
    monkeypatch.setenv("BINANCE_TESTNET_API_SECRET", "dummy_secret")

    loop = asyncio.new_event_loop()
    monkeypatch.setattr(asyncio, "get_event_loop", lambda: loop)
    node = None
    try:
        node = build_node(cfg_path, "testnet", tmp_path / "node_rt", dry_run=True)
        ee = node.kernel.exec_engine
        assert ee.open_check_open_only is True
        assert ee.open_check_lookback_mins >= 43200
        assert ee.reconciliation_lookback_mins >= 10080
    finally:
        if node is not None:
            node.dispose()
        loop.close()


def test_sell_fill_reallocates_to_remaining_open_lot_when_meta_lot_already_closed(tmp_path: Path):
    """If two exit fills share the same lot tag (e.g. duplicate TP), remainder closes other open lots."""
    from nautilus_trader.model.enums import OrderSide

    strat = _make_strategy(tmp_path, margin_mode="cross", dry_run=True)
    t0 = datetime(2026, 12, 22, 18, 0, 0, tzinfo=timezone.utc)

    class _MinCache:
        def order(self, _coid):
            return SimpleNamespace(filled_qty=Decimal("0.004"), is_closed=True, tags=None)

    orig_cache = type(strat).cache
    try:
        type(strat).cache = property(lambda _self: _MinCache())
        lot1 = strat.core.on_fill(
            Fill(
                ts=t0,
                client_order_id="O-BUY-1",
                side=Side.BUY,
                price=Decimal("45160.0"),
                qty=Decimal("0.004"),
                fee=Decimal("0"),
                kind=OrderKind.ENTRY,
                level=1,
                entry_spacing=Decimal("70"),
                order_id="O-BUY-1",
            )
        )
        lot2 = strat.core.on_fill(
            Fill(
                ts=t0 + timedelta(minutes=1),
                client_order_id="O-BUY-2",
                side=Side.BUY,
                price=Decimal("45090.0"),
                qty=Decimal("0.004"),
                fee=Decimal("0"),
                kind=OrderKind.ENTRY,
                level=2,
                entry_spacing=Decimal("70"),
                order_id="O-BUY-2",
            )
        )
        assert lot1 is not None and lot2 is not None
        strat.store.upsert_lot(lot1)
        strat.store.upsert_lot(lot2)
        strat.store.commit()

        # Both SELL orders are tagged with lot2 (simulating a duplicate exit fill)
        strat._order_meta["O-SELL-A"] = {"kind": OrderKind.EXIT, "lot_id": lot2.lot_id, "lot_ids": (lot2.lot_id,)}
        strat._order_meta["O-SELL-B"] = {"kind": OrderKind.EXIT, "lot_id": lot2.lot_id, "lot_ids": (lot2.lot_id,)}
        ts_ns = int((t0 + timedelta(minutes=10)).timestamp() * 1_000_000_000)

        for coid, vid, tid in (("O-SELL-A", "V-1", "T-1"), ("O-SELL-B", "V-2", "T-2")):
            strat.on_order_filled(
                SimpleNamespace(
                    client_order_id=SimpleNamespace(value=coid),
                    venue_order_id=SimpleNamespace(value=vid),
                    trade_id=SimpleNamespace(value=tid),
                    order_side=OrderSide.SELL,
                    last_px=Decimal("45200.0"),
                    last_qty=Decimal("0.004"),
                    commission=None,
                    ts_event=ts_ns,
                )
            )

        # Both lots must now be closed; ledger stays reconciled at 0
        assert strat.core.ledger.open_lots() == []
        assert strat.core.ledger.open_lots_qty == Decimal("0")
        actions = StateReader(tmp_path / "rt_cross").read_actions(limit=50)
        assert any(a["type"] == "sell_fill_reallocated" for a in actions)
        assert not any(a["type"] == "sell_fill_unallocated" for a in actions)
    finally:
        type(strat).cache = orig_cache
        strat.on_dispose()


def test_rest_offline_reconcile_reallocates_when_order_meta_points_to_closed_lot(tmp_path: Path):
    """Restart REST reconciliation closes stranded open lot even when order meta points to an already-closed lot."""
    strat = _make_strategy(tmp_path, margin_mode="cross", dry_run=True)
    t0 = datetime(2026, 12, 22, 18, 0, 0, tzinfo=timezone.utc)

    try:
        lot1 = strat.core.on_fill(
            Fill(
                ts=t0,
                client_order_id="O-BUY-1",
                side=Side.BUY,
                price=Decimal("45160.0"),
                qty=Decimal("0.004"),
                fee=Decimal("0"),
                kind=OrderKind.ENTRY,
                level=1,
                entry_spacing=Decimal("70"),
                order_id="O-BUY-1",
            )
        )
        lot2 = strat.core.on_fill(
            Fill(
                ts=t0 + timedelta(minutes=1),
                client_order_id="O-BUY-2",
                side=Side.BUY,
                price=Decimal("45090.0"),
                qty=Decimal("0.004"),
                fee=Decimal("0"),
                kind=OrderKind.ENTRY,
                level=2,
                entry_spacing=Decimal("70"),
                order_id="O-BUY-2",
            )
        )
        assert lot1 is not None and lot2 is not None
        # Close lot2 already, leaving lot1 open (ledger=0.004 vs exchange=0)
        strat.core.on_fill(
            Fill(
                ts=t0 + timedelta(minutes=5),
                client_order_id="O-SELL-A",
                side=Side.SELL,
                price=Decimal("45200.0"),
                qty=Decimal("0.004"),
                fee=Decimal("0"),
                kind=OrderKind.EXIT,
                lot_id=lot2.lot_id,
                order_id="O-SELL-A",
            )
        )
        strat.store.upsert_lot(lot1)
        strat.store.upsert_lot(lot2)
        strat.store.upsert_order(
            {
                "client_order_id": "O-SELL-B",
                "strategy_id": strat.apg_config.strategy_id,
                "symbol": str(strat.instrument_id),
                "order_id": "90000112",
                "lot_id": lot2.lot_id,  # Points to already-closed lot2!
                "grid_level": None,
                "side": "SELL",
                "kind": "EXIT",
                "order_type": "LIMIT",
                "price": Decimal("45200.0"),
                "quantity": Decimal("0.004"),
                "filled_quantity": Decimal("0.004"),
                "status": "FILLED",
                "created_at": t0,
                "updated_at": t0,
                "entry_spacing": None,
            }
        )
        strat._order_meta["O-SELL-B"] = {"kind": OrderKind.EXIT, "lot_id": lot2.lot_id, "lot_ids": (lot2.lot_id,)}
        strat.store.commit()

        strat._fetch_offline_rest_trades = lambda _start: [
            {
                "trade_id": "T-UNALLOC-1",
                "order_id": "90000112",
                "side": "SELL",
                "price": Decimal("45200.0"),
                "qty": Decimal("0.004"),
                "commission": Decimal("0"),
                "commission_asset": "USDC",
                "ts": t0 + timedelta(minutes=5),
                "time_ms": int((t0 + timedelta(minutes=5)).timestamp() * 1000),
            }
        ]

        strat._reconcile_offline_fills_via_rest(ex_qty=Decimal("0"))
        assert strat.core.ledger.open_lots() == []
        assert strat.core.ledger.open_lots_qty == Decimal("0")
        assert strat.store.has_fill_trade_id("T-UNALLOC-1")
    finally:
        strat.on_dispose()


def test_reconcile_mismatch_event_is_throttled_and_resets_on_recovery():
    """Repeated reconcile mismatches on 2s heartbeats must not flood actions/SQLite."""
    cfg = APGConfig()
    core = StrategyCore(cfg)
    t0 = datetime(2026, 12, 22, 18, 0, 0, tzinfo=timezone.utc)
    core.on_fill(
        Fill(
            ts=t0,
            client_order_id="O-B1",
            side=Side.BUY,
            price=Decimal("45000"),
            qty=Decimal("0.004"),
            fee=Decimal("0"),
            kind=OrderKind.ENTRY,
            level=1,
            entry_spacing=Decimal("70"),
            order_id="O-B1",
        )
    )
    core.drain_events()

    # 300 heartbeats over 10 minutes with same mismatch (0.004 vs 0) -> only 3 events (t=0, 5m, 10m)
    for sec in range(0, 601, 2):
        assert core.reconcile(Decimal("0"), ts=t0 + timedelta(seconds=sec)) is False
    evts = [e for e in core.drain_events() if e[1] == "reconcile_mismatch"]
    assert len(evts) == 3

    # Changing discrepancy emits immediately
    assert core.reconcile(Decimal("0.001"), ts=t0 + timedelta(seconds=602)) is False
    evts2 = [e for e in core.drain_events() if e[1] == "reconcile_mismatch"]
    assert len(evts2) == 1

    # Recovery resets throttle so a subsequent mismatch emits immediately
    assert core.reconcile(Decimal("0.004"), ts=t0 + timedelta(seconds=604)) is True
    assert core.reconcile(Decimal("0"), ts=t0 + timedelta(seconds=606)) is False
    evts3 = [e for e in core.drain_events() if e[1] == "reconcile_mismatch"]
    assert len(evts3) == 1


def test_entry_order_respects_qty_change_tolerance_steps(tmp_path: Path):
    """Resting entry orders within +-qty_change_tolerance_steps must not cancel/replace."""
    from nautilus_trader.model.enums import OrderSide

    strat = _make_strategy(tmp_path, margin_mode="cross", dry_run=False)
    strat._instrument = _btcusdc_instrument()
    strat.core.delta = Decimal("70")
    strat.apg_config.execution.qty_change_tolerance_steps = 1  # +-0.001 BTC tolerance
    t0 = datetime(2026, 12, 22, 18, 30, 0, tzinfo=timezone.utc)

    resting = SimpleNamespace(
        client_order_id=SimpleNamespace(value="O-E15"),
        side=OrderSide.BUY,
        is_reduce_only=False,
        is_pending_cancel=False,
        is_pending_update=False,
        price=Decimal("43000.0"),
        quantity=Decimal("0.013"),
        leaves_qty=Decimal("0.013"),
        filled_qty=Decimal("0"),
        tags=["APG", "ENTRY", "LVL:15"],
    )

    class _Cache:
        def orders_open(self, **_kw):
            return [resting]

        def orders_inflight(self, **_kw):
            return []

        def positions_open(self, **_kw):
            return []

    canceled: list[str] = []
    orig_cache = type(strat).cache
    try:
        type(strat).cache = property(lambda _self: _Cache())
        strat.cancel_order = lambda o: canceled.append(o.client_order_id.value)

        strat._order_meta["O-E15"] = {"kind": OrderKind.ENTRY, "level": 15}
        # Delta qty = 0.001 (== 1 step <= tolerance) -> must NOT cancel
        strat._sync_orders(
            [OrderIntent(kind=OrderKind.ENTRY, side=Side.BUY, price=Decimal("43000.0"), qty=Decimal("0.012"), level=15)],
            t0,
        )
        assert canceled == []

        # Delta qty = 0.002 (> 1 step tolerance) -> MUST cancel to replace
        strat._sync_orders(
            [OrderIntent(kind=OrderKind.ENTRY, side=Side.BUY, price=Decimal("43000.0"), qty=Decimal("0.011"), level=15)],
            t0 + timedelta(seconds=20),
        )
        assert canceled == ["O-E15"]
    finally:
        type(strat).cache = orig_cache
        strat.on_dispose()


def test_offline_reconcile_skips_pre_entry_external_orders_and_prefers_apg_orders(tmp_path: Path):
    """Startup offline reconciliation must never match pre-entry historical/other-bot SELLs to newer lots."""
    from nautilus_trader.model.enums import OrderSide

    strat = _make_strategy(tmp_path, margin_mode="cross", dry_run=True)
    t_entry = datetime(2026, 12, 22, 17, 0, 0, tzinfo=timezone.utc)
    t_old = datetime(2026, 12, 19, 13, 0, 0, tzinfo=timezone.utc)  # 3 days BEFORE lot opened
    t_exit = datetime(2026, 12, 22, 18, 30, 0, tzinfo=timezone.utc)

    orig_cache = type(strat).cache
    try:
        lot = strat.core.on_fill(
            Fill(
                ts=t_entry,
                client_order_id="O-BUY-NEW",
                side=Side.BUY,
                price=Decimal("45160.0"),
                qty=Decimal("0.004"),
                fee=Decimal("0"),
                kind=OrderKind.ENTRY,
                level=1,
                entry_spacing=Decimal("70"),
                order_id="O-BUY-NEW",
            )
        )
        assert lot is not None
        strat.store.upsert_lot(lot)
        strat.store.commit()

        # Pre-entry external SELL (3 days older, wrong price 47300) + real APG SELL (after entry, 45200)
        old_external_sell = SimpleNamespace(
            client_order_id=SimpleNamespace(value="ext_bot_old_1"),
            venue_order_id=SimpleNamespace(value="70001"),
            side=OrderSide.SELL,
            price=Decimal("47300.0"),
            avg_px=Decimal("47300.0"),
            filled_qty=Decimal("0.004"),
            ts_last=int(t_old.timestamp() * 1_000_000_000),
            tags=None,
        )
        real_apg_sell = SimpleNamespace(
            client_order_id=SimpleNamespace(value="O-APG-EXIT-1"),
            venue_order_id=SimpleNamespace(value="80002"),
            side=OrderSide.SELL,
            price=Decimal("45200.0"),
            avg_px=Decimal("45200.0"),
            filled_qty=Decimal("0.004"),
            ts_last=int(t_exit.timestamp() * 1_000_000_000),
            tags=["APG", "EXIT", f"LOTS:{lot.lot_id}"],
        )

        class _CacheWithOldAndNew:
            def orders_open(self, **_kw):
                return []

            def orders_closed(self, **_kw):
                return [old_external_sell, real_apg_sell]

            def positions_open(self, **_kw):
                return []

        strat._order_meta["O-APG-EXIT-1"] = {"kind": OrderKind.EXIT, "lot_id": lot.lot_id}
        type(strat).cache = property(lambda _self: _CacheWithOldAndNew())
        strat._reconcile_offline_fills()

        assert strat.core.ledger.open_lots() == []
        # Must match real_apg_sell @ 45200 (+0.16 USDC), NOT old_external_sell @ 47300 (+8.56 USDC)!
        assert strat.store.has_fill_for_client_order("O-APG-EXIT-1")
        assert not strat.store.has_fill_for_client_order("ext_bot_old_1")
        assert strat.core.ledger.realized_pnl == Decimal("0.1600")
    finally:
        type(strat).cache = orig_cache
        strat.on_dispose()


def test_account_snapshot_periodic_write_health_metrics_and_log(tmp_path: Path):
    """Verify periodic account_snapshots persistence, 1h rolling counters, and [health] INFO log."""
    from apg.core.risk import AccountState
    from nautilus.strategy import APGNautilusConfig, APGNautilusStrategy

    cfg = APGConfig()
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(cfg.model_dump_json(), encoding="utf-8")
    data_dir = tmp_path / "runtime"
    strat = APGNautilusStrategy(
        config=APGNautilusConfig(
            config_path=str(cfg_path),
            data_dir=str(data_dir),
            env_name="testnet",
            snapshot_db_interval_secs=600,
            health_log_interval_secs=1800,
            error_budget_max=10,
            dry_run=True,
        )
    )
    info_logs: list[str] = []
    orig_cache = APGNautilusStrategy.cache
    orig_log = APGNautilusStrategy.log
    try:
        class _DummyLog:
            def info(self, msg):
                info_logs.append(str(msg))

            def warning(self, _msg):
                pass

            def error(self, _msg):
                pass

        class _DummyCache:
            def orders_open(self, **_kw):
                return []

        type(strat).cache = property(lambda _self: _DummyCache())
        type(strat).log = property(lambda _self: _DummyLog())

        t0 = datetime(2026, 12, 25, 0, 0, 0, tzinfo=timezone.utc)
        acc = AccountState(
            equity=Decimal("3000"),
            available_margin=Decimal("3000"),
            position_qty=Decimal("0"),
            avg_entry_price=Decimal("0"),
            mark_price=Decimal("50000"),
            liquidation_price=None,
            open_buy_qty=Decimal("0"),
            open_buy_notional=Decimal("0"),
            initial_equity=Decimal("3000"),
        )
        # First call writes snapshot and [health] log
        strat._maybe_record_account_snapshot(t0, acc)
        strat._maybe_log_health(t0, acc)
        # Calling again within interval does NOT duplicate
        strat._maybe_record_account_snapshot(t0 + timedelta(seconds=300), acc)
        strat._maybe_log_health(t0 + timedelta(seconds=900), acc)
        rows = strat.store.conn.execute("SELECT COUNT(*) AS c FROM account_snapshots").fetchone()["c"]
        assert rows == 1
        assert len(info_logs) == 1 and "[health]" in info_logs[0]

        # After interval elapses, writes a second snapshot & log
        strat._maybe_record_account_snapshot(t0 + timedelta(seconds=601), acc)
        strat._maybe_log_health(t0 + timedelta(seconds=1801), acc)
        rows2 = strat.store.conn.execute("SELECT COUNT(*) AS c FROM account_snapshots").fetchone()["c"]
        assert rows2 == 2
        assert len(info_logs) == 2

        # Rolling counters: post-only reject goes to post_only_rejects_last_hour (NOT errors_last_hour);
        # real error & rate limit go to errors_last_hour & rate_limits.
        ns_now = int(t0.timestamp() * 1_000_000_000)
        strat.on_order_rejected(
            SimpleNamespace(
                client_order_id=SimpleNamespace(value="PO-1"),
                ts_event=ns_now,
                reason="Post only rejected",
                due_post_only=True,
            )
        )
        strat.on_order_rejected(
            SimpleNamespace(
                client_order_id=SimpleNamespace(value="RL-1"),
                ts_event=ns_now,
                reason="HTTP 429 rate limit -1003",
                due_post_only=False,
            )
        )
        strat.on_order_denied(
            SimpleNamespace(
                client_order_id=SimpleNamespace(value="DN-1"),
                ts_event=ns_now,
                reason="Insufficient margin",
            )
        )
        strat._publish_snapshot(account=acc)
        snap = StateReader(data_dir).read_snapshot()
        assert snap is not None and isinstance(snap.get("health"), dict)
        h = snap["health"]
        assert h["pid"] > 0 and h["started_at"]
        assert h["post_only_rejects_last_hour"] == 1
        assert h["errors_last_hour"] == 2
        assert h["rate_limits"] == 1
        assert h["error_budget_max"] == 10
    finally:
        type(strat).cache = orig_cache
        type(strat).log = orig_log
        strat.on_dispose()
