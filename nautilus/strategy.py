"""NautilusTrader v1.231.0 Strategy adapter for APG (`apg/core/StrategyCore`).

Thin translation layer only:
- All grid, profit, Runner, regime, fill-rate, and risk math stays in `apg/core/`.
- Publishes atomic `state.latest.json` + SQLite WAL (`apg.db`) + `actions.jsonl`
  so external read-only CLI / dashboard tools observe live state with zero lock contention.
- Graceful stop cancels ONLY entry buy orders and keeps all resting TP/Runner sell orders.
"""

from __future__ import annotations

import asyncio
import collections
import hashlib
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from nautilus_trader.common.component import LiveClock
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar as NTBar
from nautilus_trader.model.data import BarSpecification, BarType, QuoteTick
from nautilus_trader.model.enums import (
    AggregationSource,
    BarAggregation,
    OrderSide,
    PriceType,
    TimeInForce,
)
from nautilus_trader.model.events import (
    OrderAccepted,
    OrderCanceled,
    OrderDenied,
    OrderExpired,
    OrderFilled,
    OrderRejected,
)
from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId
from nautilus_trader.model.objects import Currency
from nautilus_trader.trading.strategy import Strategy

from apg.core.checkpoint import TradingCheckpoint
from apg.core.config import APGConfig
from apg.core.risk import AccountState, cross_long_liquidation_price, isolated_long_liquidation_price
from apg.core.strategy import OrderIntent, StrategyCore
from apg.core.types import Bar as APGBar
from apg.core.types import Fill, OrderKind, Side, quantize_down, quantize_up, to_decimal
from apg.store.sqlite import SQLiteStore
from nautilus.binance_rest import (
    cancel_order_rest,
    fee_conversion_price,
    fetch_account_margin,
    fetch_funding,
    fetch_position_risk,
    fetch_user_trades,
    query_order,
)
from nautilus.state import StatePublisher, utc_now_iso


def _ns_to_dt(ts_ns: int) -> datetime:
    return datetime.fromtimestamp(ts_ns / 1_000_000_000, tz=timezone.utc)


def _parse_tags(tags: list[str] | None) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    if not tags:
        return meta
    for tag in tags:
        if tag == "ENTRY":
            meta["kind"] = OrderKind.ENTRY
        elif tag == "EXIT":
            meta["kind"] = OrderKind.EXIT
        elif tag.startswith("LVL:"):
            try:
                meta["level"] = int(tag[4:])
            except ValueError:
                pass
        elif tag.startswith("SP:"):
            try:
                meta["entry_spacing"] = Decimal(tag[3:])
            except Exception:
                pass
        elif tag.startswith("LOTS:"):
            lids = tuple(x for x in tag[5:].split(",") if x)
            if lids:
                meta["lot_ids"] = lids
                meta["lot_id"] = lids[0]
    return meta


class APGNautilusConfig(StrategyConfig, frozen=True):
    config_path: str
    data_dir: str
    env_name: str = "testnet"
    warmup_days: int = 10
    heartbeat_secs: int = 2
    snapshot_db_interval_secs: int = 600
    health_log_interval_secs: int = 1800
    error_budget_max: int = 10
    dry_run: bool = False
    live_account: bool = False


class APGNautilusStrategy(Strategy):
    """Bridges NautilusTrader live/backtest events to `apg.core.StrategyCore`."""

    def __init__(self, config: APGNautilusConfig) -> None:
        super().__init__(config)
        self._cfg_path = Path(config.config_path)
        self.apg_config = APGConfig.model_validate_json(self._cfg_path.read_text(encoding="utf-8"))
        self._config_sha = hashlib.sha256(self._cfg_path.read_bytes()).hexdigest()[:12]
        self._env_name = config.env_name
        self._warmup_days = config.warmup_days
        self._heartbeat_secs = max(1, config.heartbeat_secs)
        self._dry_run = config.dry_run
        self._live_account = config.live_account
        self._last_quote_at: datetime | None = None
        self._last_minute_at: datetime | None = None
        self._last_indicator_at: datetime | None = None
        self._history_core: StrategyCore | None = None
        self._recovery_error = False
        self._external_orders = False
        self._preflight_reasons: list[str] = []
        self._short_position = False
        self._account_ready = False
        self._subscribed_orders = False
        self._stop_pending: set[str] = set()
        self._stop_timer: asyncio.TimerHandle | None = None
        self._startup_bars: list[NTBar] = []
        self._pending_buy_notional: dict[str, Decimal] = {}
        self._saved_lot_states: dict[str, tuple] = {}
        self._last_checkpoint: str | None = None
        self._cost_sync_at = 0.0
        self._cost_task: asyncio.Task | None = None
        self._cost_ready = not config.live_account
        self._symbol = self.apg_config.instrument.symbol.split(".")[0].removesuffix("-PERP")

        self.instrument_id = InstrumentId.from_str(self.apg_config.instrument.symbol)
        self.core = StrategyCore(self.apg_config)
        self.publisher = StatePublisher(config.data_dir)
        self.store = SQLiteStore(self.publisher.db_path)

        self._instrument = None
        self._bar_1m_type: BarType | None = None
        self._bar_ind_type: BarType | None = None
        self._order_meta: dict[str, dict[str, Any]] = {}
        self._last_modify_ts: dict[str, datetime] = {}
        self._last_bid1: Decimal | None = None
        self._last_ask1: Decimal | None = None
        self._last_price: Decimal | None = None
        self._last_quote_bid_f: float | None = None
        self._last_quote_ask_f: float | None = None
        self._last_spread_sample_ns: int = 0
        self._last_quote_price_ns: int = 0
        self._reconcile_ok: bool = True
        self._pause_buy: bool = False
        self._status: str = "STARTING"
        self._stopping: bool = False
        self._store_closed: bool = False
        self._replaying_history: bool = False
        self._historical_bars_seen: int = 0
        self._warmup_announced: bool = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._heartbeat_pending: bool = False
        self._resync_pending: bool = False
        self._reject_backoff: dict[str, tuple[int, datetime]] = {}
        self._last_saved_anchor: Decimal | None = None
        self._last_control_err_ts: datetime | None = None
        self._exchange_margin_cache: dict[str, Decimal] | None = None
        self._exchange_margin_cache_ts: float = 0.0
        self._exchange_margin_refresh_sec: float = 10.0
        self._exchange_margin_stale_sec: float = 120.0
        self._exchange_margin_fail_count: int = 0
        self._exchange_margin_last_warn_ts: float = 0.0
        self._exchange_margin_last_stale_ts: float = 0.0
        self._exchange_margin_lock = threading.Lock()
        self._exchange_margin_stop = threading.Event()
        self._exchange_margin_wake = threading.Event()
        self._exchange_margin_thread: threading.Thread | None = None
        self._last_fill_mono: float = 0.0
        self._cycle_running: bool = False
        self._cycle_again: bool = False
        self._pending_cycle_now: datetime | None = None
        self._pending_submit_slots: dict[str, str] = {}
        self._pending_submit_ts: dict[str, float] = {}
        self._pending_submit_qty: dict[str, Decimal] = {}
        self._pending_submit_ttl_sec: float = 30.0
        self._quote_currency = Currency.from_str(self.apg_config.instrument.quote_currency)
        self._pid: int = os.getpid()
        self._started_at_iso: str = utc_now_iso()
        self._snapshot_db_interval_secs: int = max(0, int(config.snapshot_db_interval_secs))
        self._health_log_interval_secs: int = max(0, int(config.health_log_interval_secs))
        self._error_budget_max: int = max(1, int(config.error_budget_max))
        self._last_account_snapshot_ts: datetime | None = None
        self._last_health_log_ts: datetime | None = None
        self._error_ts: collections.deque[float] = collections.deque()
        self._rate_limit_ts: collections.deque[float] = collections.deque()
        self._ws_reconnect_ts: collections.deque[float] = collections.deque()
        self._post_only_reject_ts: collections.deque[float] = collections.deque()

    # ------------------------------------------------------------------ lifecycle
    def on_start(self) -> None:
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None

        if isinstance(self.clock, LiveClock):
            self._live_account = True
            self._cost_ready = False
        self._instrument = self.cache.instrument(self.instrument_id)
        if self._instrument is None:
            self.log.error(f"Instrument {self.instrument_id} not found in cache")
            self._status = "ERROR_NO_INSTRUMENT"
            self._publish_snapshot()
            self.stop()
            return

        # Persist active config and restore prior open lots + anchor if restarting
        identity = self.store.check_owner(
            self._env_name, str(self.instrument_id), self.apg_config.strategy_id, dry_run=self._dry_run
        )
        self.store.set_kv("owner", identity)
        self.store.save_config(self.apg_config.strategy_id, self.apg_config.model_dump(mode="json"))
        self.core.ledger.cash_costs = self.store.total_costs()
        self.msgbus.subscribe(topic="events.order.*", handler=self._route_order_event)
        self._subscribed_orders = True
        self._refresh_control(initial=True)
        if self._live_account and self.apg_config.instrument.margin_mode == "cross" and self._loop is not None:
            self._refresh_exchange_margin_once(timeout_sec=3.0)
            self._start_exchange_margin_thread()

        saved_lots = self.store.load_lots()
        if saved_lots:
            self.core.ledger.restore_lots(saved_lots)
            self.log.info(
                f"Restored {len(saved_lots)} lots from SQLite "
                f"(open={len(self.core.ledger.open_lots())}, qty={self.core.ledger.open_lots_qty})"
            )

        checkpoint = self.store.get_kv("trading_state")
        if checkpoint:
            TradingCheckpoint.model_validate_json(checkpoint).restore(
                self.core, same_config=self.store.get_kv("checkpoint_config") == self._config_sha
            )
        elif saved_lots:
            self.core._anchor_epoch = max(lot.anchor_epoch for lot in self.core.ledger.lots.values())
        self._restore_window(self.clock.utc_now())

        # Fixed anchor from config takes precedence over any persisted anchor
        fixed_anchor: Decimal | None = None
        grid_cfg = self.apg_config.grid
        if grid_cfg.anchor_policy == "fixed" and grid_cfg.fixed_anchor_price is not None:
            fixed_anchor = to_decimal(grid_cfg.fixed_anchor_price).quantize(Decimal("0.1"))
        if fixed_anchor is not None:
            self.core.anchor_price = fixed_anchor
            self._last_saved_anchor = fixed_anchor
            self.store.set_kv("anchor_price", str(fixed_anchor))
            self.store.commit()
            self.log.info(f"Using fixed anchor_price={fixed_anchor} from config")
        else:
            # Restore locked anchor from SQLite KV first (fallback to snapshot JSON for migration)
            saved_anchor_str = self.store.get_kv("anchor_price")
            if saved_anchor_str and (self.core.ledger.open_lots() or (checkpoint and self.store.get_kv("checkpoint_config") == self._config_sha)):
                try:
                    self.core.anchor_price = to_decimal(saved_anchor_str)
                    self._last_saved_anchor = self.core.anchor_price
                    self.log.info(f"Restored locked anchor_price={self.core.anchor_price} from SQLite")
                except Exception:
                    pass
            elif self.publisher.snapshot_path.exists() and self.core.ledger.open_lots():
                try:
                    import json

                    raw = json.loads(self.publisher.snapshot_path.read_text(encoding="utf-8"))
                    prev_anchor = (raw.get("grid") or {}).get("anchor")
                    if prev_anchor is not None:
                        self.core.anchor_price = to_decimal(prev_anchor)
                        self._last_saved_anchor = self.core.anchor_price
                        self.store.set_kv("anchor_price", str(self.core.anchor_price))
                        self.store.commit()
                        self.log.info(f"Migrated locked anchor_price={self.core.anchor_price} from snapshot to SQLite")
                except Exception:
                    pass
        if self.core.anchor_price is None and self.core.ledger.open_lots():
            # Safety net: never let historical 10d-ago bar lock anchor when open lots exist
            ref_entry = max(l.entry_price for l in self.core.ledger.open_lots())
            self.core.anchor_price = ref_entry
            self._last_saved_anchor = ref_entry
            self.store.set_kv("anchor_price", str(ref_entry))
            self.store.commit()
            self.log.warning(
                f"Open lots restored without saved anchor; seeded anchor_price={ref_entry} from open lots"
            )

        if self.core.anchor_price is not None:
            self.core.anchor_price = self.core._cap_anchor(self.core.anchor_price)

        # Restore persisted order metadata from SQLite (exchange does not store Nautilus tags)
        for row in self.store.load_orders():
            coid = row.get("client_order_id")
            if not coid:
                continue
            kind_str = str(row.get("kind") or "")
            kind = OrderKind.EXIT if kind_str == "EXIT" else (OrderKind.ENTRY if kind_str == "ENTRY" else None)
            raw_lids = str(row.get("lot_id") or "")
            lids = tuple(x for x in raw_lids.split(",") if x)
            meta: dict[str, Any] = {}
            if kind is not None:
                meta["kind"] = kind
            if row.get("grid_level") is not None:
                meta["level"] = int(row["grid_level"])
            if lids:
                meta["lot_ids"] = lids
                meta["lot_id"] = lids[0]
            if row.get("entry_spacing") is not None:
                try:
                    meta["entry_spacing"] = Decimal(str(row["entry_spacing"]))
                except Exception:
                    pass
            if kind is not None:
                meta["venue_id"] = row.get("order_id")
                self._order_meta[coid] = meta

        if self._live_account:
            self._cancel_entries()
        self._reconcile_offline_fills()
        self._restore_window(self.clock.utc_now())
        if self._live_account:
            self._history_core = StrategyCore(self.apg_config)
            self._schedule_cost_sync()

        # Subscribe to quotes and 1m + indicator timeframe bars
        tf_min = self.apg_config.indicators.timeframe_minutes
        self._bar_1m_type = BarType(
            self.instrument_id,
            BarSpecification(1, BarAggregation.MINUTE, PriceType.LAST),
            AggregationSource.EXTERNAL,
        )
        self._bar_ind_type = BarType(
            self.instrument_id,
            BarSpecification(tf_min, BarAggregation.MINUTE, PriceType.LAST),
            AggregationSource.EXTERNAL,
        )

        self.subscribe_quote_ticks(self.instrument_id)
        self.subscribe_bars(self._bar_1m_type)
        if tf_min != 1:
            self.subscribe_bars(self._bar_ind_type)

        # Request historical indicator bars for fast startup warmup (ATR, ADX, 72h EMA, VolPct).
        # Hold live trading until the entire historical replay finishes via callback.
        self._replaying_history = True
        self._historical_bars_seen = 0
        start_warm = self.clock.utc_now() - timedelta(days=self._warmup_days)
        self.request_bars(
            self._bar_ind_type,
            start=start_warm,
            callback=self._on_warmup_bars_finished,
        )

        self.clock.set_timer(
            name="apg-heartbeat",
            interval=timedelta(seconds=self._heartbeat_secs),
            callback=self._on_heartbeat,
        )
        self._status = "WARMING_UP"
        self.publisher.append_action(
            "bot_started",
            {
                "strategy_id": self.apg_config.strategy_id,
                "env": self._env_name,
                "config_sha": self._config_sha,
                "symbol": str(self.instrument_id),
                "restored_open_lots": len(self.core.ledger.open_lots()),
                "dry_run": self._dry_run,
            },
        )
        self._publish_snapshot()

    def on_stop(self) -> None:
        self._exchange_margin_stop.set()
        self._exchange_margin_wake.set()
        # Safe stop: mark stopping (allows post-stop fill recording, blocks new order submission),
        # cancel ONLY resting entry buy orders, and KEEP all TP & Runner sell orders!
        # Do NOT close SQLite here so fills arriving during timeout_post_stop are never lost.
        self._stopping = True
        canceled_entries = self._cancel_entries()
        self._stop_pending.update(cid for cid, key in self._pending_submit_slots.items() if key.startswith("E:"))
        if self._stop_pending and self._loop is not None and not self._dry_run:
            self._stop_timer = self._loop.call_later(1, self._check_shutdown, 4)
        self._status = "STOPPED"
        if not self._store_closed:
            self._checkpoint()
            self.store.commit()
        self.publisher.append_action(
            "bot_stopped",
            {
                "canceled_entry_orders": canceled_entries,
                "kept_open_lots": len(self.core.ledger.open_lots()),
            },
        )
        self._publish_snapshot()

    def _check_shutdown(self, attempts: int) -> None:
        # Keep the loop available for acknowledgements within timeout_post_stop.
        if self._store_closed or self._dry_run:
            return
        for cid in list(self._stop_pending):
            order = self.cache.order(ClientOrderId(cid))
            if order is None or not self._owns(order):
                continue
            if order.is_closed:
                self._stop_pending.discard(cid)
            elif order.is_open and not order.is_pending_cancel:
                self._try_cancel_entry(order)
        if not self._stop_pending:
            self.publisher.append_action("shutdown_entries_confirmed")
        elif attempts > 1:
            self._stop_timer = self._loop.call_later(1, self._check_shutdown, attempts - 1)
        self._publish_snapshot()

    def on_dispose(self) -> None:
        if self._stop_timer is not None:
            self._stop_timer.cancel()
        self._exchange_margin_stop.set()
        self._exchange_margin_wake.set()
        if self._cost_task is not None:
            self._cost_task.cancel()
        if self._subscribed_orders:
            self.msgbus.unsubscribe(topic="events.order.*", handler=self._route_order_event)
            self._subscribed_orders = False
        if self._stop_pending:
            self.publisher.append_action("shutdown_unconfirmed", {"orders": sorted(self._stop_pending)})
        if not self._store_closed:
            try:
                self.store.commit()
            finally:
                self.store.close()
                self._store_closed = True

    def _matches_owner(self, row: dict) -> bool:
        return row["symbol"] == str(self.instrument_id) and row["strategy_id"] == self.apg_config.strategy_id

    def _owns(self, obj: Any) -> bool:
        if getattr(obj, "instrument_id", self.instrument_id) != self.instrument_id:
            return False
        meta = self._order_meta.get(obj.client_order_id.value)
        if not meta:
            return False
        venue = getattr(obj, "venue_order_id", None)
        if venue and meta.get("venue_id") and venue.value != meta["venue_id"]:
            return False
        side = getattr(obj, "order_side", getattr(obj, "side", None))
        return side is None or (side == OrderSide.BUY) == (meta.get("kind") is OrderKind.ENTRY)

    def _route_order_event(self, event: Any) -> None:
        # The framework dispatches our RUNNING strategy's events itself. Recovered
        # EXTERNAL orders and events during post-stop draining need a separate route.
        if self._store_closed or not (self._stopping or event.strategy_id.value == "EXTERNAL"):
            return
        if not self._owns(event):
            return
        for klass, handler in (
            (OrderAccepted, self.on_order_accepted), (OrderFilled, self.on_order_filled),
            (OrderCanceled, self.on_order_canceled), (OrderExpired, self.on_order_expired),
            (OrderRejected, self.on_order_rejected), (OrderDenied, self.on_order_denied),
        ):
            if isinstance(event, klass):
                handler(event)
                return

    def _working_orders(self) -> list:
        orders = {o.client_order_id.value: o for o in self.cache.orders_open(instrument_id=self.instrument_id)}
        inflight = getattr(self.cache, "orders_inflight", None)
        if callable(inflight):
            for o in inflight(instrument_id=self.instrument_id):
                orders.setdefault(o.client_order_id.value, o)
        return list(orders.values())

    def _cancel_entries(self) -> int:
        if self._dry_run:
            return 0
        sent = 0
        for order in self._working_orders():
            if not self._owns(order) or order.side != OrderSide.BUY or order.is_reduce_only:
                continue
            if self._stopping:
                self._stop_pending.add(order.client_order_id.value)
            if not getattr(order, "is_pending_cancel", False) and self._try_cancel_entry(order):
                sent += 1
        return sent

    def _try_cancel_entry(self, order: Any) -> bool:
        if self._dry_run or not self._owns(order) or order.side != OrderSide.BUY or order.is_reduce_only:
            return False
        try:
            self.cancel_order(order)
            return True
        except Exception as exc:
            # Continue canceling the other entries even if one cannot be routed.
            self._recovery_error = True
            self._record_rolling(self._error_ts)
            self.publisher.append_action("cancel_unverified", {
                "client_order_id": order.client_order_id.value, "error": type(exc).__name__,
            })
            return False

    def _restore_window(self, now: datetime) -> None:
        start = now - timedelta(minutes=max(60, self.apg_config.fill_rate.window_minutes))
        self.core.restore_fill_window(self.store.fill_window(start), now)

    def _checkpoint(self) -> None:
        self._persist_anchor_if_changed()
        data = TradingCheckpoint.capture(self.core).model_dump_json()
        if data != self._last_checkpoint:
            self.store.set_kv("trading_state", data)
            self.store.set_kv("checkpoint_config", self._config_sha)
            self._last_checkpoint = data
        for lot in self.core.ledger.open_lots():
            state = (lot.tp_state, lot.sell_price, lot.high_water, lot.wait_started_ts, lot.is_detached)
            if self._saved_lot_states.get(lot.lot_id) != state:
                self.store.upsert_lot(lot)
                self._saved_lot_states[lot.lot_id] = state

    def _reconcile_offline_fills(self) -> None:
        ex_qty, _ = self._exchange_position_qty()
        cached = list(self.cache.orders_closed(instrument_id=self.instrument_id)) + self._working_orders()
        owned = [o for o in cached if self._owns(o)]
        for o in owned:
            coid = o.client_order_id.value
            venue = getattr(o, "venue_order_id", None)
            if venue:
                self._order_meta[coid]["venue_id"] = venue.value
        if self._live_account:
            try:
                self._verify_venue_history(owned, ex_qty)
            except Exception as exc:
                self._recovery_error = True
                self.publisher.append_action("history_unverified", {"error": type(exc).__name__})
                self.log.error(f"Cannot verify account history ({type(exc).__name__}), entries disabled")
        else:
            # Offline engines have no venue history service.
            for order in sorted(owned, key=lambda o: getattr(o, "ts_last", 0)):
                coid = order.client_order_id.value
                filled = Decimal(str(order.filled_qty))
                delta = filled - self.store.sum_filled_qty_for_client_order(coid)
                if delta <= 0:
                    continue
                self._apply_offline_trade(
                    coid, self._order_meta[coid].get("venue_id") or coid,
                    f"offline:{coid}:{filled}", _ns_to_dt(order.ts_last),
                    "BUY" if order.side == OrderSide.BUY else "SELL",
                    Decimal(str(order.avg_px or order.price)), delta,
                    self._extract_order_commission(order, delta, filled), "cache",
                )
        if self.core.ledger.open_lots_qty != ex_qty:
            self.publisher.append_action("unknown_position_mismatch", {
                "exchange_qty": str(ex_qty), "ledger_qty": str(self.core.ledger.open_lots_qty),
            })

    def _verify_venue_history(self, owned: list, ex_qty: Decimal) -> None:
        now = self.clock.utc_now()
        expected = {o.client_order_id.value: Decimal(str(o.filled_qty)) for o in owned}
        by_client = {o.client_order_id.value: o for o in owned}
        active = self.store.load_orders(["OPEN", "ACCEPTED", "PARTIALLY_FILLED", "SUBMITTED"])
        confirmed = {}
        for row in active:
            cid = row["client_order_id"]
            if cid in expected:
                order = by_client[cid]
                status = order.status_string()
                if not order.is_closed and status not in ("ACCEPTED", "PARTIALLY_FILLED"):
                    status = "OPEN"
                confirmed[cid] = status
                continue
            # A request may have reached the venue before its acknowledgement reached SQLite,
            # or a resting order may be older than Nautilus's startup lookback window.
            report = query_order(self._symbol, cid, self._env_name)
            if report is None:
                if row["order_id"] is None and self.store.sum_filled_qty_for_client_order(cid) == 0:
                    expected[cid] = Decimal("0")
                    confirmed[cid] = "FAILED"
                    continue
                raise ValueError("Acknowledged order missing from venue")
            oid = str(report["orderId"])
            if (report["clientOrderId"] != cid or report["symbol"] != self._symbol
                    or report["side"] != row["side"] or (row["order_id"] and row["order_id"] != oid)):
                raise ValueError("Unverified order identity")
            status = report["status"]
            if status in ("NEW", "PARTIALLY_FILLED"):
                if not self._dry_run:
                    canceled = cancel_order_rest(self._symbol, cid, self._env_name)
                    if canceled is not None:
                        report = canceled
                    else:
                        report = query_order(self._symbol, cid, self._env_name)
                        if report is None:
                            raise ValueError("Order disappeared after cancel attempt")
                    status = report["status"]
                    if status not in ("FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"):
                        raise ValueError("Unresolved venue order after cancel attempt")
                else:
                    status = "ACCEPTED" if status == "NEW" else "PARTIALLY_FILLED"
            elif status not in ("FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"):
                raise ValueError("Unresolved venue order absent from cache")
            self._order_meta[cid]["venue_id"] = oid
            expected[cid] = Decimal(report["executedQty"])
            confirmed[cid] = status
        if self._order_meta:
            cursor = self.store.get_kv("history_from")
            # Migrate old DBs by covering at least the reconciliation lookback and
            # any older still-active orders with unrecorded fills.
            unreconciled_starts = [
                datetime.fromisoformat(r["created_at"])
                for r in active
                if expected.get(r["client_order_id"], Decimal("0"))
                > self.store.sum_filled_qty_for_client_order(r["client_order_id"])
            ]
            start = datetime.fromisoformat(cursor) if cursor else min(
                [now - timedelta(days=7)] + unreconciled_starts
            )
            self._reconcile_offline_fills_via_rest(ex_qty, start)
        for cid, qty in expected.items():
            if self.store.sum_filled_qty_for_client_order(cid) != qty:
                raise ValueError("Incomplete venue trade history")
        if self._recovery_error or ex_qty != self.core.ledger.open_lots_qty:
            raise ValueError("Unverified position or allocations")
        for cid, status in confirmed.items():
            self.store.update_order_status(
                cid, status, order_id=self._order_meta[cid].get("venue_id"), filled_quantity=expected[cid],
            )
        self.store.set_kv("history_from", (now - timedelta(minutes=2)).isoformat())
        self.store.commit()

    def _fetch_offline_rest_trades(self, start_time: datetime | None) -> list[dict[str, Any]]:
        return fetch_user_trades(symbol=self._symbol, env_name=self._env_name, start_time=start_time)

    def _reconcile_offline_fills_via_rest(self, ex_qty: Decimal, start: datetime | None = None) -> None:
        trades = self._fetch_offline_rest_trades(start)
        for cid, tr, qty in self._missing_trades(trades, start):
            oid, tid = str(tr["order_id"]), str(tr["trade_id"])
            fee = Decimal(tr["commission"]) * qty / Decimal(tr["qty"])
            if not fee.is_finite():
                raise ValueError("Invalid exchange fee")
            if fee and tr["commission_asset"] != self.apg_config.instrument.quote_currency:
                self._queue_fee(oid, tid, tr["ts"], tr["commission_asset"], fee)
                fee = Decimal("0")
            self._apply_offline_trade(cid, oid, tid, tr["ts"], tr["side"], Decimal(tr["price"]),
                                      qty, fee, "binance_rest_userTrades")

    def _missing_trades(self, trades: list[dict], start: datetime | None):
        mapping = {m["venue_id"]: cid for cid, m in self._order_meta.items() if m.get("venue_id")}
        for row in self.store.load_orders():
            if self._matches_owner(row) and row["order_id"] and row["client_order_id"] in self._order_meta:
                mapping[row["order_id"]] = row["client_order_id"]
        legacy: dict[str, Decimal] = {}
        for tr in trades:
            oid, tid = str(tr["order_id"]), str(tr["trade_id"])
            cid = mapping.get(oid)
            if not cid or self.store.has_fill_trade_id(tid):
                continue
            side = tr["side"]
            kind = self._order_meta[cid]["kind"]
            if side != ("BUY" if kind is OrderKind.ENTRY else "SELL"):
                raise ValueError("Trade side conflicts with local order")
            if oid not in legacy:
                legacy[oid] = self.store.legacy_filled_qty(oid, start)
            qty = Decimal(tr["qty"])
            price = Decimal(tr["price"])
            if not qty.is_finite() or qty <= 0 or not price.is_finite() or price <= 0:
                raise ValueError("Invalid exchange execution")
            # Only rows lacking real IDs consume the legacy skip budget.
            covered = min(qty, legacy[oid])
            legacy[oid] -= covered
            if covered == qty:
                continue
            yield cid, tr, qty - covered

    async def _audit_history(self, now: datetime) -> None:
        """Advance the restart cursor only after verifying already-settled executions."""
        cursor = self.store.get_kv("history_from")
        if not cursor or self._recovery_error:
            return
        start = datetime.fromisoformat(cursor)
        if now - start < timedelta(days=1):
            return
        cutoff = now - timedelta(minutes=2)
        if self._order_meta:
            trades = await asyncio.to_thread(self._fetch_offline_rest_trades, start)
            if self._stopping or self._store_closed or self._recovery_error:
                return
            for cid, tr, _ in self._missing_trades(trades, start):
                if tr["ts"] < cutoff:
                    self._recovery_error = True
                    self.publisher.append_action("history_unverified", {"client_order_id": cid})
                    self._cancel_entries()
                    return
            # Resolve stale unacknowledged orders via REST so an orphan row cannot
            # freeze the history cursor indefinitely.
            working_cids = {o.client_order_id.value for o in self._working_orders()}
            for row in self.store.load_orders(["OPEN", "SUBMITTED", "ACCEPTED", "PARTIALLY_FILLED"]):
                if not row["order_id"] and datetime.fromisoformat(row["created_at"]) < cutoff:
                    cid = row["client_order_id"]
                    if cid in working_cids:
                        return
                    report = await asyncio.to_thread(query_order, self._symbol, cid, self._env_name)
                    if self._stopping or self._store_closed or self._recovery_error:
                        return
                    if report is None:
                        if self.store.sum_filled_qty_for_client_order(cid) == 0:
                            self.store.update_order_status(cid, "FAILED", updated_at=now)
                            self.store.commit()
                            continue
                        return
                    oid = str(report["orderId"])
                    if cid in self._order_meta:
                        self._order_meta[cid]["venue_id"] = oid
                    status = report["status"]
                    db_status = "ACCEPTED" if status == "NEW" else status
                    self.store.update_order_status(
                        cid, db_status, order_id=oid, filled_quantity=Decimal(report["executedQty"]), updated_at=now
                    )
                    self.store.commit()
                    if Decimal(report["executedQty"]) > self.store.sum_filled_qty_for_client_order(cid):
                        return
        self.store.set_kv("history_from", cutoff.isoformat())
        self.store.commit()

    def _apply_offline_trade(self, cid: str, oid: str, tid: str, ts: datetime, side: str,
                             px: Decimal, qty: Decimal, fee: Decimal, source: str) -> None:
        meta = self._order_meta[cid]
        buy = side == "BUY"
        if buy:
            allocations = [(None, qty)]
        else:
            _, allocations, remaining = self._plan_exit(meta, px, qty, ts)
            if remaining:
                self._recovery_error = True
                raise ValueError("Offline sell exceeds attributable inventory")
        for lid, take in allocations:
            fill = Fill(ts=ts, client_order_id=cid, order_id=cid, side=Side(side), price=px, qty=take,
                        fee=fee * take / qty, kind=meta["kind"], level=meta.get("level"),
                        entry_spacing=meta.get("entry_spacing"), lot_id=lid)
            lot = self.core.on_fill(fill)
            self.store.upsert_lot(lot)
            self.store.insert_fill(ts=ts, side=side, price=px, qty=take, fee=fill.fee, client_order_id=cid,
                                   order_id=oid, kind=fill.kind.value, level=fill.level, lot_id=lot.lot_id,
                                   entry_spacing=fill.entry_spacing, trade_id=tid)
        self._checkpoint()
        self.store.commit()
        self._last_fill_mono = time.monotonic()
        if self.apg_config.instrument.margin_mode == "cross":
            self._exchange_margin_wake.set()
        self._drain_core_events()
        self.publisher.append_action("offline_fill_reconciled", {
            "source": source, "side": side, "trade_id": tid, "order_id": oid, "qty": str(qty),
        })

    def _plan_exit(
        self, meta: dict[str, Any], px: Decimal, qty: Decimal, ts: datetime,
    ) -> tuple[tuple[str, ...], list[tuple[str, Decimal]], Decimal]:
        """Plan the entire execution before touching any lot or claiming its trade ID."""
        primary, fallback = self._candidate_exit_lot_ids(meta, px, qty)
        allocations = []
        remaining = qty
        for lid in primary + fallback:
            lot = self.core.ledger.lots.get(lid)
            if lot and lot.entry_time <= ts and lot.remaining_qty > 0:
                take = min(remaining, lot.remaining_qty)
                allocations.append((lid, take))
                remaining -= take
                if remaining == 0:
                    break
        return primary, allocations, remaining

    def _candidate_exit_lot_ids(
        self,
        meta: dict[str, Any],
        price: Decimal,
        qty: Decimal,
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Return (primary_lot_ids, fallback_open_lot_ids) for allocating a SELL fill.

        If metadata lot_ids are already closed (e.g. duplicate/reconciled TP exit), fallback
        allocates any remainder to open lots sorted by target_price so ledger stays aligned
        with exchange net position instead of stranding an orphan lot.
        """
        raw_primary = meta.get("lot_ids") or ((meta["lot_id"],) if meta.get("lot_id") else ())
        primary = tuple(dict.fromkeys(str(x) for x in raw_primary if x))
        primary_set = set(primary)
        open_lots = [l for l in self.core.ledger.open_lots() if l.lot_id not in primary_set]
        exact = [
            l
            for l in open_lots
            if (l.sell_price or l.target_price) == price and l.remaining_qty == qty
        ]
        exact_ids = {l.lot_id for l in exact}
        rest = sorted((l for l in open_lots if l.lot_id not in exact_ids), key=lambda l: l.target_price)
        fallback = tuple(l.lot_id for l in exact) + tuple(l.lot_id for l in rest)
        return primary, fallback

    def _extract_order_commission(self, order: Any, delta_qty: Decimal, filled_qty: Decimal) -> Decimal:
        comms_fn = getattr(order, "commissions", None)
        if not callable(comms_fn):
            return Decimal("0")
        try:
            comms = comms_fn() or []
        except Exception:
            return Decimal("0")
        total = Decimal("0")
        for m in comms:
            ccy = getattr(getattr(m, "currency", None), "code", None)
            if ccy == self.apg_config.instrument.quote_currency:
                total += Decimal(str(m.as_decimal()))
        if filled_qty > 0 and delta_qty < filled_qty:
            return total * delta_qty / filled_qty
        return total

    # ------------------------------------------------------------------ market data
    def _on_warmup_bars_finished(self, _request_id: Any) -> None:
        if not self._replaying_history:
            return
        self._replaying_history = False
        self._finalize_warmup()
        for bar in sorted(self._startup_bars, key=lambda b: b.ts_event):
            if bar.bar_type == self._bar_ind_type:
                self._feed_indicator_bar(bar)
        self._startup_bars.clear()

    def _finalize_warmup(self) -> None:
        previous = None
        if self._history_core is not None:
            previous, self.core = self.core, self._history_core
            self._history_core = None
        # Reset stateful rate/guard windows polluted by historical bar replay
        self.core.fill_rate.reset()
        self.core.reset_price_window()
        self.core._last_delta_update_ts = None
        # Discard historical events so they don't pollute strategy_events/actions.jsonl
        self.core.drain_events()
        if previous is not None:
            self.core.ledger = previous.ledger
            self.core.vip = previous.vip
            TradingCheckpoint.capture(previous).restore(self.core, same_config=True)
            if previous.anchor_price is not None:
                self.core.anchor_price = previous.anchor_price
            self._restore_window(self.clock.utc_now())
        self._checkpoint()
        if not self._store_closed:
            self.store.commit()
        if self.core.warmup_ready and not self._warmup_announced:
            self._announce_warmup_ready()
        self._publish_snapshot()

    def _announce_warmup_ready(self) -> None:
        self._warmup_announced = True
        if not self._stopping:
            self._status = "RUNNING"
        self._persist_anchor_if_changed()
        self.log.info(
            f"APG warmup ready: anchor={self.core.anchor_price}, delta={self.core.delta}, "
            f"regime={self.core.current_regime.value}, hist_bars={self._historical_bars_seen}"
        )
        self.publisher.append_action(
            "warmup_ready",
            {
                "anchor": str(self.core.anchor_price),
                "delta": str(self.core.delta),
                "regime": self.core.current_regime.value,
                "hist_bars": self._historical_bars_seen,
            },
        )
        self._last_fill_mono = time.monotonic()
        if self.apg_config.instrument.margin_mode == "cross":
            self._exchange_margin_wake.set()
        self._drain_core_events()

    def on_historical_data(self, data: Any) -> None:
        if self._replaying_history and isinstance(data, NTBar) and data.bar_type == self._bar_ind_type:
            self._historical_bars_seen += 1
            self._feed_indicator_bar(data, is_history=True)

    def on_quote_tick(self, tick: QuoteTick) -> None:
        bid_obj = tick.bid_price
        ask_obj = tick.ask_price
        bid_f = bid_obj.as_double() if hasattr(bid_obj, "as_double") else float(bid_obj)
        ask_f = ask_obj.as_double() if hasattr(ask_obj, "as_double") else float(ask_obj)
        ts_ns = tick.ts_event
        if bid_f <= 0 or ask_f <= bid_f:
            self._last_quote_at = None
            return
        tick_time = _ns_to_dt(ts_ns)
        if self._last_quote_at is not None and tick_time < self._last_quote_at:
            return
        self._last_quote_at = tick_time
        price_changed = (bid_f != self._last_quote_bid_f) or (ask_f != self._last_quote_ask_f)
        ts: datetime | None = None

        if price_changed:
            self._last_quote_bid_f = bid_f
            self._last_quote_ask_f = ask_f
            bid = Decimal(str(bid_obj))
            ask = Decimal(str(ask_obj))
            self._last_bid1 = bid
            self._last_ask1 = ask
            self._last_price = (bid + ask) / Decimal("2")

        spread = ask_f - bid_f
        if spread > 0.0 and (
            self._last_spread_sample_ns == 0 or (ts_ns - self._last_spread_sample_ns) >= 1_000_000_000
        ):
            ts = _ns_to_dt(ts_ns)
            self._last_spread_sample_ns = ts_ns
            self.core.observe_spread(ts, spread)

        if self.core.warmup_ready and not self._replaying_history and not self._stopping:
            if (
                price_changed
                or self._last_quote_price_ns == 0
                or (ts_ns - self._last_quote_price_ns) >= 1_000_000_000
            ):
                if ts is None:
                    ts = _ns_to_dt(ts_ns)
                self._last_quote_price_ns = ts_ns
                self.core.on_price(ts, (bid_f + ask_f) * 0.5)

    def on_bar(self, bar: NTBar) -> None:
        # BacktestEngine does not serve request_bars callbacks; clear replay gate on first live bar
        # when no historical bars were delivered.
        if not self._live_account and self._replaying_history and self._historical_bars_seen == 0:
            self._replaying_history = False

        ts_close = _ns_to_dt(bar.ts_event)
        if bar.bar_type == self._bar_1m_type:
            if self._last_minute_at is not None and ts_close <= self._last_minute_at:
                return
            self._last_minute_at = ts_close
        if self._live_account and self._replaying_history:
            if bar.bar_type == self._bar_ind_type:
                self._startup_bars.append(bar)
            return
        if self._last_quote_at is None or self._last_quote_at < ts_close:
            self._last_price = Decimal(str(bar.close))

        if bar.bar_type == self._bar_ind_type:
            self._feed_indicator_bar(bar, is_history=self._replaying_history)

        if (
            bar.bar_type == self._bar_1m_type
            and self.core.warmup_ready
            and not self._replaying_history
            and not self._stopping
        ):
            self.core.on_price(
                ts_close,
                float(bar.close),
                high=float(bar.high),
                low=float(bar.low),
            )
            self._step_cycle(ts_close)

    def _feed_indicator_bar(self, bar: NTBar, *, is_history: bool = False) -> None:
        tf_min = self.apg_config.indicators.timeframe_minutes
        ts_close = _ns_to_dt(bar.ts_event)
        apg_bar = APGBar(
            ts=ts_close - timedelta(minutes=tf_min),
            open=float(bar.open),
            high=float(bar.high),
            low=float(bar.low),
            close=float(bar.close),
            volume=float(bar.volume),
        )
        if self._last_indicator_at is not None and ts_close <= self._last_indicator_at:
            return
        self._last_indicator_at = ts_close
        core = self._history_core if is_history and self._history_core is not None else self.core
        core.on_indicator_bar(apg_bar, ts_close=ts_close)
        if is_history:
            # Never emit historical indicator events or flip RUNNING during replay
            core.drain_events()
            return
        self._checkpoint()
        self.store.commit()
        if self.core.warmup_ready and not self._warmup_announced:
            self._announce_warmup_ready()

    def _persist_anchor_if_changed(self) -> None:
        if self._store_closed or self.core.anchor_price is None:
            return
        if self._last_saved_anchor != self.core.anchor_price:
            self.store.set_kv("anchor_price", str(self.core.anchor_price))
            self._last_saved_anchor = self.core.anchor_price

    @staticmethod
    def _is_rate_limit_reason(reason: str) -> bool:
        low = reason.lower()
        return ("-1003" in low) or ("429" in low) or ("rate limit" in low) or ("too many requests" in low)

    def _record_rolling(self, dq: collections.deque[float], now_mono: float | None = None) -> None:
        ts = time.monotonic() if now_mono is None else now_mono
        dq.append(ts)
        self._prune_rolling(dq, ts)

    @staticmethod
    def _prune_rolling(dq: collections.deque[float], now_mono: float, window_secs: float = 3600.0) -> int:
        cutoff = now_mono - window_secs
        while dq and dq[0] < cutoff:
            dq.popleft()
        return len(dq)

    def _health_metrics(self, now_mono: float | None = None) -> dict[str, Any]:
        ts = time.monotonic() if now_mono is None else now_mono
        with self._exchange_margin_lock:
            margin_fails = self._exchange_margin_fail_count
        return {
            "pid": self._pid,
            "started_at": self._started_at_iso,
            "errors_last_hour": self._prune_rolling(self._error_ts, ts),
            "error_budget_max": self._error_budget_max,
            "rate_limits": self._prune_rolling(self._rate_limit_ts, ts),
            "ws_reconnects": self._prune_rolling(self._ws_reconnect_ts, ts),
            "post_only_rejects_last_hour": self._prune_rolling(self._post_only_reject_ts, ts),
            "margin_refresh_failures": margin_fails,
        }

    def _refresh_control(self, *, initial: bool = False) -> None:
        ctrl = self.publisher.read_control_strict()
        if ctrl is None:
            self._pause_buy = True
            self._record_rolling(self._error_ts)
            now = datetime.now(timezone.utc)
            if self._last_control_err_ts is None or (now - self._last_control_err_ts) >= timedelta(seconds=60):
                self._last_control_err_ts = now
                self.publisher.append_action(
                    "control_read_error",
                    {"kept_pause_buy": self._pause_buy, "path": str(self.publisher.control_path)},
                )
            return
        new_pause = bool(ctrl.get("pause_buy", False))
        if new_pause != self._pause_buy:
            self._pause_buy = new_pause
            if not initial:
                self.publisher.append_action(
                    "pause_buy_changed",
                    {"pause_buy": new_pause, "reason": ctrl.get("reason", "")},
                )

    def _on_heartbeat(self, _event: Any) -> None:
        # NautilusTrader LiveClock fires timer callbacks on a Rust worker thread.
        # Marshal onto the main asyncio loop so SQLite, StrategyCore, and order ops stay single-threaded.
        if self._loop is not None and not self._loop.is_closed():
            try:
                if asyncio.get_running_loop() is self._loop:
                    self._run_heartbeat()
                    return
            except RuntimeError:
                pass
            if not self._heartbeat_pending:
                self._heartbeat_pending = True
                self._loop.call_soon_threadsafe(self._run_heartbeat)
            return
        self._run_heartbeat()

    def _run_heartbeat(self) -> None:
        self._heartbeat_pending = False
        if self._stopping or self._status == "STOPPED":
            return
        now = self.clock.utc_now()
        self._refresh_control()
        self._schedule_cost_sync()
        if self.core.warmup_ready and not self._replaying_history:
            self._step_cycle(now)
        else:
            if self._live_account:
                self._cancel_entries()
            self._publish_snapshot()

    def _schedule_resync(self, ts: datetime) -> None:
        """Coalesced re-sync after cancel confirmation so replacement lands fast with zero overlap."""
        if self._stopping or self._replaying_history or not self.core.warmup_ready:
            return
        if self._loop is not None and not self._loop.is_closed():
            if not self._resync_pending:
                self._resync_pending = True

                def _do() -> None:
                    self._resync_pending = False
                    if not self._stopping and not self._replaying_history and self.core.warmup_ready:
                        self._step_cycle(self.clock.utc_now())

                self._loop.call_soon(_do)
            return
        self._step_cycle(ts)

    def _slot_key_from_meta(self, meta: dict[str, Any]) -> str | None:
        kind = meta.get("kind")
        if kind is OrderKind.ENTRY and meta.get("level") is not None:
            return f"E:{int(meta['level'])}"
        lids = meta.get("lot_ids") or ((meta["lot_id"],) if meta.get("lot_id") else ())
        if lids:
            return f"X:{','.join(lids)}"
        return None

    # ------------------------------------------------------------------ fills & order events
    def on_order_accepted(self, event: OrderAccepted) -> None:
        if not self._owns(event) or self._store_closed:
            return
        coid = event.client_order_id.value
        self._release_pending_submit(coid)
        order = self.cache.order(event.client_order_id)
        if order is not None and getattr(order, "is_closed", False):
            # Delayed/duplicate OrderAccepted after a terminal state (e.g. cancel) must not resurrect the order.
            try:
                self.log.warning(f"Stale OrderAccepted ignored: coid={coid}")
            except Exception:
                pass
            return
        meta = self._order_meta.get(coid)
        if meta:
            if event.venue_order_id:
                meta["venue_id"] = event.venue_order_id.value
            if self._stopping and order is not None and not getattr(order, 'is_pending_cancel', False):
                self._try_cancel_entry(order)
            key = self._slot_key_from_meta(meta)
            if key:
                self._reject_backoff.pop(key, None)
        if not self._store_closed:
            oid = event.venue_order_id.value if event.venue_order_id else None
            self.store.update_order_status(coid, "ACCEPTED", order_id=oid, updated_at=_ns_to_dt(event.ts_event))
            self.store.commit()

    def on_order_filled(self, event: OrderFilled) -> None:
        coid = event.client_order_id.value
        if not self._owns(event) or self._store_closed:
            return
        self._release_pending_submit(coid)
        trade_id = event.trade_id.value if getattr(event, "trade_id", None) is not None else None
        if trade_id is not None and not self._store_closed and self.store.has_fill_trade(coid, trade_id):
            self.log.warning(f"Duplicate OrderFilled ignored: coid={coid}, trade_id={trade_id}")
            return

        order = self.cache.order(event.client_order_id)
        meta = self._order_meta[coid]
        if event.venue_order_id:
            meta["venue_id"] = event.venue_order_id.value

        ts = _ns_to_dt(event.ts_event)
        px = Decimal(str(event.last_px))
        qty = Decimal(str(event.last_qty))
        fee = Decimal("0")
        if event.commission is not None:
            comm_ccy = event.commission.currency.code
            comm_val = Decimal(str(event.commission.as_decimal()))
            if comm_ccy == self.apg_config.instrument.quote_currency:
                fee = comm_val
            elif comm_val != 0:
                oid = event.venue_order_id.value if event.venue_order_id else coid
                self._queue_fee(oid, trade_id or str(event.ts_event), ts, comm_ccy, comm_val)
                self.publisher.append_action(
                    "non_quote_commission",
                    {
                        "client_order_id": coid,
                        "currency": comm_ccy,
                        "amount": str(comm_val),
                    },
                )
        order_id_str = event.venue_order_id.value if event.venue_order_id else coid
        cum_filled = (
            Decimal(str(order.filled_qty))
            if order is not None
            else (
                (self.store.sum_filled_qty_for_client_order(coid) if not self._store_closed else Decimal("0"))
                + qty
            )
        )
        ord_status = "FILLED" if (order is not None and order.is_closed) else "PARTIALLY_FILLED"

        if ord_status == "FILLED":
            self._stop_pending.discard(coid)
        key = self._slot_key_from_meta(meta)
        if key:
            self._reject_backoff.pop(key, None)

        is_buy = event.order_side == OrderSide.BUY
        if is_buy:
            fill = Fill(
                ts=ts,
                client_order_id=coid,
                side=Side.BUY,
                price=px,
                qty=qty,
                fee=fee,
                kind=OrderKind.ENTRY,
                level=meta.get("level"),
                entry_spacing=meta.get("entry_spacing"),
                order_id=coid,
            )
            lot = self.core.on_fill(fill)
            if not self._store_closed:
                if lot is not None:
                    self.store.upsert_lot(lot)
                self.store.insert_fill(
                    ts=ts,
                    side="BUY",
                    price=px,
                    qty=qty,
                    fee=fee,
                    client_order_id=coid,
                    order_id=order_id_str,
                    kind="ENTRY",
                    level=meta.get("level"),
                    lot_id=lot.lot_id if lot else None,
                    entry_spacing=meta.get("entry_spacing"),
                    trade_id=trade_id,
                )
                self.store.update_order_status(
                    coid, ord_status, order_id=order_id_str, filled_quantity=cum_filled, updated_at=ts
                )
                self._checkpoint()
                self.store.commit()
            self.publisher.append_action(
                "fill_buy",
                {
                    "price": str(px),
                    "qty": str(qty),
                    "cum_filled": str(cum_filled),
                    "order_status": ord_status,
                    "level": meta.get("level"),
                    "lot_id": lot.lot_id if lot else None,
                    "is_runner": bool(lot.is_runner) if lot else False,
                    "target_price": str(lot.target_price) if lot else None,
                },
            )
        else:
            primary_lids, allocations, rem = self._plan_exit(meta, px, qty, ts)
            if rem > 0:
                self._recovery_error = True
                self._record_rolling(self._error_ts)
                payload = {
                    "client_order_id": coid,
                    "unallocated_qty": str(rem),
                    "trade_id": trade_id,
                    "fill_qty": str(qty),
                    "price": str(px),
                    "lot_ids": list(primary_lids),
                }
                if not self._store_closed:
                    self.store.insert_event(ts, "sell_fill_unallocated", payload)
                self.publisher.append_action("sell_fill_unallocated", payload)
                self.log.error(f"Unallocated SELL fill remainder: {payload}")
                self.store.commit()
                self._cancel_entries()
                self._publish_snapshot()
                return
            primary_set = set(primary_lids)
            applied_lids: list[str] = []
            reallocated_lids: list[str] = []
            for lid, take in allocations:
                alloc_fee = fee * take / qty if qty > 0 else Decimal("0")
                fill = Fill(
                    ts=ts,
                    client_order_id=coid,
                    side=Side.SELL,
                    price=px,
                    qty=take,
                    fee=alloc_fee,
                    kind=OrderKind.EXIT,
                    lot_id=lid,
                    order_id=coid,
                )
                updated = self.core.on_fill(fill)
                if not self._store_closed:
                    if updated is not None:
                        self.store.upsert_lot(updated)
                    self.store.insert_fill(
                        ts=ts,
                        side="SELL",
                        price=px,
                        qty=take,
                        fee=alloc_fee,
                        client_order_id=coid,
                        order_id=order_id_str,
                        kind="EXIT",
                        lot_id=lid,
                        trade_id=trade_id,
                    )
                applied_lids.append(lid)
                if primary_set and lid not in primary_set:
                    reallocated_lids.append(lid)
            if reallocated_lids:
                payload = {
                    "client_order_id": coid,
                    "original_lot_ids": list(primary_lids),
                    "reallocated_lot_ids": reallocated_lids,
                    "fill_qty": str(qty),
                    "price": str(px),
                }
                if not self._store_closed:
                    self.store.insert_event(ts, "sell_fill_reallocated", payload)
                self.publisher.append_action("sell_fill_reallocated", payload)
                try:
                    self.log.warning(f"SELL fill reallocated to remaining open lots: {payload}")
                except Exception:
                    pass
            if not self._store_closed:
                self.store.update_order_status(
                    coid, ord_status, order_id=order_id_str, filled_quantity=cum_filled, updated_at=ts
                )
                self._checkpoint()
                self.store.commit()
            self.publisher.append_action(
                "fill_sell",
                {
                    "price": str(px),
                    "qty": str(qty),
                    "cum_filled": str(cum_filled),
                    "order_status": ord_status,
                    "lot_ids": applied_lids or list(primary_lids),
                },
            )

        self._last_fill_mono = time.monotonic()
        if self.apg_config.instrument.margin_mode == "cross":
            self._exchange_margin_wake.set()
        self._drain_core_events()
        # Only re-sync orders when actively running (never submit new orders during stop/replay)
        if not self._stopping and not self._replaying_history and self.core.warmup_ready:
            self._schedule_resync(ts)
        else:
            self._publish_snapshot()

    def on_order_denied(self, event: OrderDenied) -> None:
        coid = event.client_order_id.value
        self._stop_pending.discard(coid)
        self._release_pending_submit(coid)
        reason_str = str(event.reason)
        self._record_rolling(self._error_ts)
        if self._is_rate_limit_reason(reason_str):
            self._record_rolling(self._rate_limit_ts)
        ts = _ns_to_dt(event.ts_event)
        meta = self._order_meta.pop(coid, None) or {}
        key = self._slot_key_from_meta(meta)
        backoff_sec = 0
        fail_count = 0
        if key:
            prev_cnt, _ = self._reject_backoff.get(key, (0, ts))
            fail_count = prev_cnt + 1
            backoff_sec = min(60, 2 ** fail_count)
            self._reject_backoff[key] = (fail_count, ts + timedelta(seconds=backoff_sec))
            self._last_modify_ts[key] = ts
        if not self._store_closed:
            self.store.update_order_status(coid, "DENIED", updated_at=ts)
            self.store.commit()
        self.publisher.append_action(
            "order_denied",
            {
                "client_order_id": coid,
                "slot": key,
                "reason": str(event.reason),
                "fail_count": fail_count,
                "backoff_sec": backoff_sec,
            },
        )
        try:
            self.log.warning(
                f"OrderDenied coid={coid} slot={key} reason={event.reason} backoff={backoff_sec}s"
            )
        except Exception:
            pass

    def on_order_rejected(self, event: OrderRejected) -> None:
        coid = event.client_order_id.value
        self._stop_pending.discard(coid)
        self._release_pending_submit(coid)
        reason_str = str(event.reason)
        due_po = bool(getattr(event, "due_post_only", False))
        if due_po:
            self._record_rolling(self._post_only_reject_ts)
        else:
            self._record_rolling(self._error_ts)
        if self._is_rate_limit_reason(reason_str):
            self._record_rolling(self._rate_limit_ts)
        ts = _ns_to_dt(event.ts_event)
        meta = self._order_meta.pop(coid, None) or {}
        key = self._slot_key_from_meta(meta)
        backoff_sec = 0
        fail_count = 0
        if key:
            prev_cnt, _ = self._reject_backoff.get(key, (0, ts))
            fail_count = prev_cnt + 1
            backoff_sec = min(60, 2 ** fail_count)
            self._reject_backoff[key] = (fail_count, ts + timedelta(seconds=backoff_sec))
            self._last_modify_ts[key] = ts
        if not self._store_closed:
            self.store.update_order_status(coid, "REJECTED", updated_at=ts)
            self.store.commit()
        self.publisher.append_action(
            "order_rejected",
            {
                "client_order_id": coid,
                "slot": key,
                "reason": str(event.reason),
                "due_post_only": bool(getattr(event, "due_post_only", False)),
                "fail_count": fail_count,
                "backoff_sec": backoff_sec,
            },
        )
        if fail_count >= 5:
            self.publisher.append_action(
                "order_reject_throttled",
                {"slot": key, "fail_count": fail_count, "backoff_sec": backoff_sec},
            )

    def on_order_canceled(self, event: OrderCanceled) -> None:
        coid = event.client_order_id.value
        self._stop_pending.discard(coid)
        self._release_pending_submit(coid)
        ts = _ns_to_dt(event.ts_event)
        if not self._store_closed:
            order = self.cache.order(event.client_order_id)
            cum_filled = Decimal(str(order.filled_qty)) if order is not None else None
            self.store.update_order_status(
                coid, "CANCELED", filled_quantity=cum_filled, updated_at=ts
            )
            self.store.commit()
        # After cancel confirmation, re-sync cleanly so any waiting replacement order is submitted now
        if not self._stopping and not self._replaying_history and self.core.warmup_ready:
            self._schedule_resync(ts)

    def on_order_expired(self, event: OrderExpired) -> None:
        coid = event.client_order_id.value
        self._stop_pending.discard(coid)
        self._release_pending_submit(coid)
        ts = _ns_to_dt(event.ts_event)
        if not self._store_closed:
            order = self.cache.order(event.client_order_id)
            cum_filled = Decimal(str(order.filled_qty)) if order is not None else None
            self.store.update_order_status(
                coid, "EXPIRED", filled_quantity=cum_filled, updated_at=ts
            )
            self.store.commit()

    # ------------------------------------------------------------------ core cycle
    def _exchange_position_qty(self) -> tuple[Decimal, Decimal]:
        positions = self.cache.positions_open(instrument_id=self.instrument_id)
        self._short_position = any(not p.is_long for p in positions)
        if not positions:
            return Decimal("0"), Decimal("0")
        qty = Decimal("0")
        cost = Decimal("0")
        for pos in positions:
            q = Decimal(str(pos.quantity))
            if pos.is_long:
                qty += q
                cost += q * Decimal(str(pos.avg_px_open))
        avg = cost / qty if qty > 0 else Decimal("0")
        return qty, avg

    def _queue_fee(self, oid: str, tid: str, ts: datetime, asset: str, cost: Decimal) -> None:
        if self.store.add_cost(f"fee:{oid}:{tid}", ts, asset, cost, None):
            self._cost_ready = False
            self._cost_sync_at = 0.0

    def _schedule_cost_sync(self) -> None:
        if not self._live_account or self._loop is None or self._stopping:
            return
        if self._cost_task is not None and not self._cost_task.done():
            return
        if time.monotonic() >= self._cost_sync_at:
            self._cost_task = self._loop.create_task(self._sync_costs())

    async def _sync_costs(self) -> None:
        # HTTP runs off-loop. Keep all SQLite and ledger writes on the strategy loop.
        try:
            now = self.clock.utc_now()
            await self._audit_history(now)
            if self._store_closed or self._stopping or self._recovery_error:
                return
            quote = self.apg_config.instrument.quote_currency
            cursor = self.store.get_kv("funding_from")
            start = datetime.fromisoformat(cursor) if cursor else min(
                (lot.entry_time for lot in self.core.ledger.open_lots()), default=now
            )
            retention_floor = now - timedelta(days=88, hours=23)
            if start < retention_floor:
                self.log.warning(
                    f"Funding sync start {start.isoformat()} exceeds Binance 89d retention; "
                    f"clamping to {retention_floor.isoformat()}"
                )
                self.publisher.append_action("funding_history_clipped", {
                    "requested": start.isoformat(),
                    "clamped_to": retention_floor.isoformat(),
                })
                start = retention_floor
            if start < now:
                rows = await asyncio.to_thread(fetch_funding, self._symbol, self._env_name, start)
                if self._store_closed or self._stopping or self._recovery_error:
                    return
                for row in rows:
                    if row["symbol"] != self._symbol or row["incomeType"] != "FUNDING_FEE":
                        continue
                    ts = datetime.fromtimestamp(int(row["time"]) / 1000, tz=timezone.utc)
                    balances = self.store.lot_balances_at(ts)
                    if not balances:
                        continue
                    cost = -Decimal(row["income"])
                    if not cost.is_finite():
                        raise ValueError("Invalid funding payment")
                    valued = cost if row["asset"] == quote else None
                    if self.store.add_cost(f"funding:{row['tranId']}", ts, row["asset"], cost, valued):
                        if valued is not None:
                            self.core.allocate_funding(valued, balances)
                self._checkpoint()
                self.store.set_kv("funding_from", (now - timedelta(hours=1)).isoformat())
                self.store.commit()
            for pending in self.store.pending_costs():
                ts = datetime.fromisoformat(pending["ts"])
                price = await asyncio.to_thread(fee_conversion_price, pending["asset"], quote, ts, self._env_name)
                if self._store_closed or self._stopping:
                    return
                cost = Decimal(pending["cost"]) * price
                if self.store.price_cost(pending["ref"], cost) and pending["ref"].startswith("funding:"):
                    self.core.allocate_funding(cost, self.store.lot_balances_at(ts))
                self._checkpoint()
                self.store.commit()
                self.publisher.append_action("cost_converted", {"ref": pending["ref"], "quote_cost": str(cost)})
            self._cost_ready = not self.store.pending_costs()
        except Exception as exc:
            self._cost_ready = False
            self.publisher.append_action("cost_sync_error", {"error": type(exc).__name__})
        finally:
            if not self._store_closed:
                self.core.ledger.cash_costs = self.store.total_costs()
                self._cost_sync_at = time.monotonic() + (300 if self._cost_ready else 30)

    def _refresh_exchange_margin_once(self, *, timeout_sec: float = 5.0) -> dict[str, Decimal] | None:
        """同步拉取一次账户级保证金（只应在 on_start 或后台线程调用，不能在行情/订单回调里阻塞）。"""
        if self.apg_config.instrument.margin_mode != "cross":
            return None
        err_msg: str | None = None
        try:
            data = fetch_account_margin(env_name=self._env_name, timeout_sec=timeout_sec)
            if data is not None and self._live_account:
                data.update(fetch_position_risk(self._symbol, self._env_name, timeout_sec))
        except Exception as exc:  # noqa: BLE001
            data = None
            err_msg = type(exc).__name__
        now_mono = time.monotonic()
        if data is not None:
            with self._exchange_margin_lock:
                self._exchange_margin_cache = data
                self._exchange_margin_cache_ts = now_mono
                self._exchange_margin_fail_count = 0
            return data

        should_warn = False
        fail_cnt = 0
        self._record_rolling(self._error_ts)
        with self._exchange_margin_lock:
            self._exchange_margin_fail_count += 1
            fail_cnt = self._exchange_margin_fail_count
            if fail_cnt == 1 or (now_mono - self._exchange_margin_last_warn_ts) >= 60.0:
                self._exchange_margin_last_warn_ts = now_mono
                should_warn = True
        if should_warn:
            try:
                self.log.warning(
                    f"Exchange account margin REST refresh failed (consecutive={fail_cnt}, err={err_msg or 'none'})"
                )
            except Exception:
                pass
        return None

    def _exchange_margin_loop(self) -> None:
        while not self._exchange_margin_stop.is_set():
            self._exchange_margin_wake.wait(self._exchange_margin_refresh_sec)
            self._exchange_margin_wake.clear()
            if self._exchange_margin_stop.is_set():
                break
            try:
                self._refresh_exchange_margin_once(timeout_sec=5.0)
            except Exception:  # noqa: BLE001
                pass

    def _start_exchange_margin_thread(self) -> None:
        if self.apg_config.instrument.margin_mode != "cross":
            return
        if self._exchange_margin_thread is not None and self._exchange_margin_thread.is_alive():
            return
        self._exchange_margin_stop.clear()
        self._exchange_margin_wake.clear()
        thread = threading.Thread(target=self._exchange_margin_loop, name="apg-margin-refresh", daemon=True)
        self._exchange_margin_thread = thread
        thread.start()

    def _exchange_margin_from_rest(self) -> dict[str, Decimal] | None:
        """只读后台线程缓存的账户级保证金，不阻塞 Nautilus 事件循环；超时未刷新则 fail-safe 退回。"""
        if self.apg_config.instrument.margin_mode != "cross":
            return None
        with self._exchange_margin_lock:
            cache = self._exchange_margin_cache
            cache_ts = self._exchange_margin_cache_ts
            fail_cnt = self._exchange_margin_fail_count
        if cache is None:
            return None
        now_mono = time.monotonic()
        if cache_ts > 0.0 and (now_mono - cache_ts) > self._exchange_margin_stale_sec:
            age = round(now_mono - cache_ts, 1)
            if (now_mono - self._exchange_margin_last_stale_ts) >= 60.0:
                self._exchange_margin_last_stale_ts = now_mono
                self.publisher.append_action(
                    "exchange_margin_stale",
                    {"age_sec": age, "stale_limit_sec": self._exchange_margin_stale_sec, "fail_count": fail_cnt},
                )
                try:
                    self.log.warning(
                        f"Exchange account margin cache stale ({age}s > {self._exchange_margin_stale_sec}s, "
                        f"consecutive_failures={fail_cnt}); falling back to Nautilus balance"
                    )
                except Exception:
                    pass
            return None
        return cache

    def _exchange_account_balances(self) -> tuple[Decimal | None, Decimal | None]:
        """Read live total wallet & free margin (Multi-Assets cross uses account-level REST margin)."""
        margin = self._exchange_margin_from_rest()
        if margin is not None:
            return margin["total_margin_balance"], margin["available_balance"]
        acct_fn = getattr(self.cache, "account_for_venue", None)
        if not callable(acct_fn):
            return None, None
        try:
            acct = acct_fn(self.instrument_id.venue)
        except Exception:
            return None, None
        if acct is None:
            return None, None
        try:
            tot = acct.balance_total(self._quote_currency)
            free = acct.balance_free(self._quote_currency)
            return (
                Decimal(str(tot.as_decimal())) if tot is not None else None,
                Decimal(str(free.as_decimal())) if free is not None else None,
            )
        except Exception:
            return None, None

    def _build_account_state(self, mark: Decimal) -> AccountState:
        ex_qty, ex_avg = self._exchange_position_qty()
        self._reconcile_ok = self.core.reconcile(ex_qty, ts=self.clock.utc_now())
        lot_qty, lot_avg = self.core.position_from_lots()
        pos_qty = ex_qty if ex_qty > 0 else lot_qty
        avg_px = ex_avg if ex_qty > 0 else lot_avg

        open_buy_qty = Decimal("0")
        open_buy_notional = Decimal("0")
        working = self._working_orders()
        external = any(not self._owns(o) for o in working)
        if external != self._external_orders:
            self.publisher.append_action("external_orders_changed", {"present": external})
        self._external_orders = external
        self._reconcile_ok = (self._reconcile_ok and not self._short_position
                              and not self._recovery_error)
        counted = set()
        for o in working:
            if o.side == OrderSide.BUY and not o.is_reduce_only:
                rem = Decimal(str(o.leaves_qty))
                px = Decimal(str(o.price)) if getattr(o, "price", None) is not None else mark
                open_buy_qty += rem
                open_buy_notional += rem * px
                counted.add(o.client_order_id.value)
        for cid, notional in self._pending_buy_notional.items():
            if cid not in counted:
                open_buy_qty += self._pending_submit_qty[cid]
                open_buy_notional += notional

        inst = self.apg_config.instrument
        equity = self.core.ledger.equity(self.apg_config.initial_equity, mark)
        shadow_avail = equity - (pos_qty * mark + open_buy_notional) / Decimal(inst.leverage)
        ex_total, ex_free = self._exchange_account_balances()
        self._account_ready = ex_free is not None and ex_total is not None and ex_total > 0
        avail = min(shadow_avail, ex_free) if ex_free is not None else shadow_avail
        collateral = None
        if inst.margin_mode == "cross":
            margin = self._exchange_margin_from_rest()
            if margin is None or "maintenance" not in margin:
                self._account_ready = False
                collateral = equity - pos_qty * (mark - avg_px)
            else:
                if self._live_account and margin.get("venue_qty") != ex_qty:
                    post_fill_grace = (
                        self._last_fill_mono > 0.0
                        and (time.monotonic() - self._last_fill_mono) <= self._exchange_margin_refresh_sec
                    )
                    if post_fill_grace:
                        self._exchange_margin_wake.set()
                    else:
                        self._account_ready = False
                other_maintenance = max(Decimal("0"), margin["maintenance"] - margin.get("venue_maintenance", Decimal("0")))
                upnl = margin.get("venue_upnl", pos_qty * (mark - avg_px))
                collateral = margin["total_margin_balance"] - other_maintenance - upnl
            liq = cross_long_liquidation_price(pos_qty, pos_qty * avg_px, collateral, inst.maintenance_margin_rate)
            if margin and pos_qty > 0 and margin.get("venue_qty") == pos_qty and "venue_liq" in margin:
                liq = margin["venue_liq"]
        else:
            liq = (isolated_long_liquidation_price(avg_px, inst.leverage, inst.maintenance_margin_rate)
                   if pos_qty > 0 and avg_px > 0 else None)

        return AccountState(
            equity=equity, available_margin=avail, position_qty=pos_qty, avg_entry_price=avg_px,
            mark_price=mark, liquidation_price=liq, open_buy_qty=open_buy_qty,
            open_buy_notional=open_buy_notional, initial_equity=self.apg_config.initial_equity,
            cross_collateral=collateral,
        )

    def _fresh_market(self, now: datetime) -> bool:
        risk = self.apg_config.risk
        for last, seconds in (
            (self._last_quote_at, risk.max_quote_age_sec),
            (self._last_minute_at, 60 + risk.bar_grace_sec),
            (self._last_indicator_at, 60 * self.apg_config.indicators.timeframe_minutes + risk.bar_grace_sec),
        ):
            if last is None or not -2 <= (now - last).total_seconds() <= seconds:
                return False
        return True

    def _step_cycle(self, now: datetime) -> None:
        if self._stopping or self._replaying_history:
            return
        if self._cycle_running:
            self._cycle_again = True
            self._pending_cycle_now = now
            return
        self._cycle_running = True
        max_passes = 4
        deferred_now: datetime | None = None
        try:
            cur_now = now
            for _ in range(max_passes):
                self._cycle_again = False
                self._pending_cycle_now = None
                self._step_cycle_inner(cur_now)
                if not self._cycle_again or self._stopping or self._replaying_history:
                    break
                cur_now = self._pending_cycle_now or cur_now
            else:
                if self._cycle_again and not self._stopping and not self._replaying_history:
                    deferred_now = self._pending_cycle_now or cur_now
                    self._cycle_again = False
                    self._pending_cycle_now = None
        finally:
            self._cycle_running = False
        if deferred_now is not None and self._loop is not None and not self._loop.is_closed():
            self._schedule_resync(deferred_now)

    def _step_cycle_inner(self, now: datetime) -> None:
        if self._stopping or self._replaying_history:
            return
        mark = self._last_price or self.core.last_close
        if mark is None or mark <= 0:
            self._cancel_entries()
            self._publish_snapshot()
            return

        if self._live_account:
            now = self.clock.utc_now()
            self._refresh_control()
        self._preflight_reasons = []
        fresh = not self._live_account or self._fresh_market(now)
        account = self._build_account_state(mark)
        self.core.evaluate_risk(
            account=account,
            reconcile_ok=self._reconcile_ok,
            data_ok=fresh and not self._external_orders and (not self._live_account or (self._account_ready and self._cost_ready)),
            ts=now,
        )
        intents = self.core.desired_intents()
        if self._pause_buy:
            intents = [i for i in intents if i.kind is OrderKind.EXIT]

        self._checkpoint()
        self.store.commit()
        if not self._dry_run:
            if fresh and self._reconcile_ok:
                self._sync_orders(intents, now)
            else:
                self._cancel_entries()

        self._last_fill_mono = time.monotonic()
        if self.apg_config.instrument.margin_mode == "cross":
            self._exchange_margin_wake.set()
        self._drain_core_events()
        self._maybe_record_account_snapshot(now, account)
        self._maybe_log_health(now, account)
        self._publish_snapshot(account=account)

    def _maybe_record_account_snapshot(self, now: datetime, account: AccountState) -> None:
        if self._snapshot_db_interval_secs <= 0 or self._store_closed or self._replaying_history:
            return
        if (
            self._last_account_snapshot_ts is not None
            and (now - self._last_account_snapshot_ts).total_seconds() < self._snapshot_db_interval_secs
        ):
            return
        unreal = self.core.ledger.unrealized_pnl(account.mark_price) if account.mark_price > 0 else Decimal("0")
        self.store.insert_account_snapshot(
            ts=now,
            equity=account.equity,
            available_margin=account.available_margin,
            position_qty=account.position_qty,
            avg_entry_price=account.avg_entry_price,
            mark_price=account.mark_price,
            liquidation_price=account.liquidation_price,
            open_buy_qty=account.open_buy_qty,
            open_buy_notional=account.open_buy_notional,
            unrealized_pnl=unreal,
            realized_pnl=self.core.ledger.realized_pnl,
            risk_state=self.core.risk_state.value,
        )
        self.store.commit()
        self._last_account_snapshot_ts = now

    def _maybe_log_health(self, now: datetime, account: AccountState) -> None:
        if self._health_log_interval_secs <= 0 or self._replaying_history:
            return
        if (
            self._last_health_log_ts is not None
            and (now - self._last_health_log_ts).total_seconds() < self._health_log_interval_secs
        ):
            return
        hm = self._health_metrics()
        open_orders_cnt = 0
        if self.cache is not None:
            try:
                open_orders_cnt = len(self.cache.orders_open(instrument_id=self.instrument_id))
            except Exception:
                open_orders_cnt = 0
        try:
            self.log.info(
                f"[health] status={self._status} risk={self.core.risk_state.value} "
                f"eq={account.equity:.2f} pos={account.position_qty} open_orders={open_orders_cnt} "
                f"errors_1h={hm['errors_last_hour']}/{hm['error_budget_max']} "
                f"po_rej_1h={hm['post_only_rejects_last_hour']} rate_limits={hm['rate_limits']}"
            )
        except Exception:
            pass
        self._last_health_log_ts = now

    def _sync_orders(self, intents: list[OrderIntent], now: datetime) -> None:
        if self._dry_run or self._instrument is None or self._stopping:
            return
        tick = self.apg_config.instrument.tick_size
        step = self.apg_config.instrument.step_size
        qty_tol_steps = step * Decimal(max(0, int(self.apg_config.execution.qty_change_tolerance_steps)))
        qty_tol_frac = to_decimal(max(0.0, float(self.apg_config.execution.qty_change_tolerance_frac)))
        exit_reprice_pct = to_decimal(max(0.0, float(self.apg_config.execution.exit_reprice_threshold_pct)))
        reprice_thresh = to_decimal(self.apg_config.execution.reprice_threshold_delta_frac) * (
            self.core.delta or Decimal("0")
        )
        min_mod_iv = timedelta(seconds=self.apg_config.execution.min_modify_interval_sec)

        open_orders = sorted(
            self.cache.orders_open(instrument_id=self.instrument_id),
            key=lambda o: o.client_order_id.value,
        )
        foreign = [o for o in open_orders if not self._owns(o)]
        open_orders = [o for o in open_orders if self._owns(o)]
        desired_entries = [] if foreign else [i for i in intents if i.kind is OrderKind.ENTRY]
        desired_exits = [i for i in intents if i.kind is OrderKind.EXIT]

        inflight_entry_lvls, inflight_exit_keys, inflight_sell_qty = self._collect_inflight_and_prune_pending()
        if self._recovery_error:
            self._cancel_entries()
            return

        # ---- Entries keyed by level (2-phase cancel-then-wait: never overlap PENDING_CANCEL + new order)
        existing_entries: dict[int, list[Any]] = {}
        pending_entry_lvls: set[int] = set(inflight_entry_lvls)
        for o in open_orders:
            if o.side != OrderSide.BUY or o.is_reduce_only:
                continue
            meta = self._order_meta.get(o.client_order_id.value) or _parse_tags(list(o.tags) if o.tags else None)
            lvl = meta.get("level")
            is_pending = bool(
                getattr(o, "is_pending_cancel", False) or getattr(o, "is_pending_update", False)
            )
            if is_pending:
                if lvl is not None:
                    pending_entry_lvls.add(int(lvl))
                continue
            if lvl is not None:
                existing_entries.setdefault(int(lvl), []).append(o)
            else:
                self._try_cancel_entry(o)

        desired_lvls = {i.level for i in desired_entries if i.level is not None}
        for lvl, orders in existing_entries.items():
            if lvl not in desired_lvls:
                for o in orders:
                    self._try_cancel_entry(o)

        new_entries = []
        for intent in desired_entries:
            lvl = intent.level or 0
            key = f"E:{lvl}"
            if lvl in pending_entry_lvls:
                # Wait for in-flight cancel confirmation before submitting replacement
                continue
            backoff = self._reject_backoff.get(key)
            extra_ticks = 0
            if backoff is not None:
                fail_cnt, next_retry = backoff
                if now < next_retry:
                    continue
                extra_ticks = min(fail_cnt, 3)

            px = intent.price
            if self._last_ask1 is not None:
                safe_cap = quantize_down(self._last_ask1 - tick * (1 + extra_ticks), tick)
                if px > safe_cap:
                    px = safe_cap
            if px <= 0:
                continue

            orders = existing_entries.get(lvl, [])
            keep = orders[0] if orders else None
            for dup in orders[1:]:
                self._try_cancel_entry(dup)
            if keep is not None:
                # Never replace a partially filled order; let it rest and complete
                if Decimal(str(getattr(keep, "filled_qty", 0))) > 0:
                    continue
                cur_px = Decimal(str(keep.price))
                cur_leaves = Decimal(str(keep.leaves_qty))
                eff_qty_tol = max(qty_tol_steps, cur_leaves * qty_tol_frac)
                recently_mod = key in self._last_modify_ts and (now - self._last_modify_ts[key]) < min_mod_iv
                if (abs(cur_px - px) < reprice_thresh or cur_px == px) and abs(cur_leaves - intent.qty) <= eff_qty_tol:
                    continue
                if recently_mod:
                    continue
                # Phase 1 only: cancel old order and wait for OrderCanceled before submitting replacement
                self._try_cancel_entry(keep)
                self._last_modify_ts[key] = now
                continue
            if self._valid_limit(intent, px):
                new_entries.append((intent, px))

        # Preflight the entire selected batch, including all working and pending cancels
        # in the account baseline. Prefer the nearer safe prefix if funds are limited.
        if new_entries and (self._live_account or self.core.risk_engine.last_inputs is not None):
            qty = sum((i.qty for i, _ in new_entries), Decimal("0"))
            value = sum((i.qty * p for i, p in new_entries), Decimal("0"))
            while new_entries:
                reasons = self.core.risk_engine.preflight(qty, value)
                if not reasons:
                    break
                self._preflight_reasons = reasons
                dropped, price = new_entries.pop()
                qty -= dropped.qty
                value -= dropped.qty * price
        for intent, px in new_entries:
            if self._recovery_error:
                break
            self._submit_limit(intent, px, now)

        if self._recovery_error:
            return

        # ---- Exits keyed by lot_ids tuple (2-phase cancel-then-wait + partial-fill protection)
        def _exit_key(i: OrderIntent) -> tuple[str, ...]:
            return tuple(i.lot_ids) if i.lot_ids else (i.lot_id or "",)

        existing_exits: dict[tuple[str, ...], list[Any]] = {}
        pending_exit_keys: set[tuple[str, ...]] = set(inflight_exit_keys)
        for o in open_orders:
            if o.side != OrderSide.SELL:
                continue
            meta = self._order_meta.get(o.client_order_id.value) or _parse_tags(list(o.tags) if o.tags else None)
            lids = meta.get("lot_ids") or ((meta["lot_id"],) if meta.get("lot_id") else ())
            is_pending = bool(
                getattr(o, "is_pending_cancel", False) or getattr(o, "is_pending_update", False)
            )
            if is_pending:
                if lids:
                    pending_exit_keys.add(tuple(lids))
                continue
            if lids:
                existing_exits.setdefault(tuple(lids), []).append(o)
            else:
                self.cancel_order(o)

        desired_keys = {_exit_key(i) for i in desired_exits}
        for key, orders in existing_exits.items():
            if key not in desired_keys:
                for o in orders:
                    self.cancel_order(o)

        # Hard guard against Binance -2022 (ReduceOnly Order is rejected):
        # never submit ReduceOnly SELL orders exceeding actual exchange long position.
        ex_pos_qty, _ = self._exchange_position_qty()
        existing_sell_qty = sum(
            (Decimal(str(o.leaves_qty)) for o in open_orders + foreign if o.side == OrderSide.SELL),
            Decimal("0"),
        ) + inflight_sell_qty
        remaining_sellable = max(Decimal("0"), ex_pos_qty - existing_sell_qty)

        for intent in desired_exits:
            key = _exit_key(intent)
            mkey = f"X:{','.join(key)}"
            if key in pending_exit_keys:
                # Wait for in-flight cancel confirmation before submitting replacement
                continue
            backoff = self._reject_backoff.get(mkey)
            extra_ticks = 0
            if backoff is not None:
                fail_cnt, next_retry = backoff
                if now < next_retry:
                    continue
                extra_ticks = min(fail_cnt, 3)

            px = intent.price
            if self._last_bid1 is not None:
                safe_floor = quantize_up(self._last_bid1 + tick * (1 + extra_ticks), tick)
                if px < safe_floor:
                    px = safe_floor

            orders = existing_exits.get(key, [])
            existing = orders[0] if orders else None
            for dup in orders[1:]:
                self.cancel_order(dup)
            if existing is not None:
                if ex_pos_qty <= 0:
                    self.cancel_order(existing)
                    continue
                cur_px = Decimal(str(existing.price))
                cur_leaves = Decimal(str(existing.leaves_qty))
                # Never cancel/replace a partially filled TP order when remainder already matches lot qty
                if Decimal(str(getattr(existing, "filled_qty", 0))) > 0 and cur_leaves <= intent.qty:
                    continue
                exit_px_ok = cur_px == px or (
                    exit_reprice_pct > 0 and abs(cur_px - px) < cur_px * exit_reprice_pct
                )
                if exit_px_ok and cur_leaves == intent.qty:
                    continue
                if mkey in self._last_modify_ts and (now - self._last_modify_ts[mkey]) < min_mod_iv:
                    continue
                # Phase 1 only: cancel and wait for OrderCanceled before submitting replacement
                self.cancel_order(existing)
                self._last_modify_ts[mkey] = now
                continue
            if remaining_sellable < intent.qty:
                # Exchange position is smaller than ledger (e.g. reconcile_mismatch): do not spam -2022
                continue
            self._submit_limit(intent, px, now)
            remaining_sellable -= intent.qty

    def _collect_inflight_and_prune_pending(
        self,
    ) -> tuple[set[int], set[tuple[str, ...]], Decimal]:
        """Collect in-flight order slots from both Nautilus cache and local pending submits,
        and self-heal stale `_pending_submit_slots` so a missed/denied event never deadlocks a slot.
        """
        entry_lvls: set[int] = set()
        exit_keys: set[tuple[str, ...]] = set()
        inflight_sell_qty = Decimal("0")
        counted_sell_coids: set[str] = set()

        inflight_fn = getattr(self.cache, "orders_inflight", None)
        if callable(inflight_fn):
            for o in inflight_fn(instrument_id=self.instrument_id):
                coid = o.client_order_id.value
                # PENDING_CANCEL / PENDING_UPDATE are already open orders in `orders_open`;
                # we only need to add SUBMITTED (not-yet-open) orders here.
                if getattr(o, "is_open", False):
                    continue
                meta = self._order_meta.get(coid) or _parse_tags(list(o.tags) if o.tags else None)
                if o.side == OrderSide.BUY and not o.is_reduce_only:
                    lvl = meta.get("level")
                    if lvl is not None:
                        entry_lvls.add(int(lvl))
                elif o.side == OrderSide.SELL:
                    lids = meta.get("lot_ids") or ((meta["lot_id"],) if meta.get("lot_id") else ())
                    if lids:
                        exit_keys.add(tuple(lids))
                    inflight_sell_qty += Decimal(str(getattr(o, "leaves_qty", getattr(o, "quantity", 0))))
                    counted_sell_coids.add(coid)

        order_fn = getattr(self.cache, "order", None)
        now_mono = time.monotonic()
        for coid, slot in list(self._pending_submit_slots.items()):
            cached = None
            if callable(order_fn):
                try:
                    cached = order_fn(ClientOrderId(coid))
                except Exception:
                    cached = None
            if cached is not None and (getattr(cached, "is_open", False) or getattr(cached, "is_closed", False)):
                self._release_pending_submit(coid)
                continue
            submit_ts = self._pending_submit_ts.get(coid)
            if (
                submit_ts is not None
                and (now_mono - submit_ts) >= self._pending_submit_ttl_sec
                and not (cached is not None and getattr(cached, "is_inflight", False))
            ):
                if self._live_account:
                    # Lost acknowledgements are not evidence of cancellation.
                    self._recovery_error = True
                    self._pending_submit_ts.pop(coid, None)
                    self.publisher.append_action("submit_unverified", {"client_order_id": coid})
                    continue
                self._release_pending_submit(coid)
                self.publisher.append_action(
                    "pending_submit_expired",
                    {"client_order_id": coid, "slot": slot, "ttl_sec": self._pending_submit_ttl_sec},
                )
                try:
                    self.log.warning(
                        f"Released stale pending submit slot coid={coid} slot={slot} after {self._pending_submit_ttl_sec}s"
                    )
                except Exception:
                    pass
                continue
            if slot.startswith("E:"):
                entry_lvls.add(int(slot[2:]))
            elif slot.startswith("X:"):
                raw = slot[2:]
                exit_keys.add(tuple(raw.split(",")) if raw else ())
                if coid not in counted_sell_coids:
                    inflight_sell_qty += self._pending_submit_qty.get(coid, Decimal("0"))
                    counted_sell_coids.add(coid)

        return entry_lvls, exit_keys, inflight_sell_qty

    def _release_pending_submit(self, coid: str) -> None:
        self._pending_submit_slots.pop(coid, None)
        self._pending_submit_ts.pop(coid, None)
        self._pending_submit_qty.pop(coid, None)
        self._pending_buy_notional.pop(coid, None)

    def _valid_limit(self, intent: OrderIntent, price: Decimal) -> bool:
        inst = self.apg_config.instrument
        if price <= 0 or intent.qty <= 0 or price % inst.tick_size or intent.qty % inst.step_size:
            return False
        for attr, value in (("price_increment", price), ("size_increment", intent.qty)):
            increment = getattr(self._instrument, attr, None)
            if increment is not None and value % Decimal(str(increment)):
                return False
        if intent.kind is OrderKind.ENTRY:
            minimum = getattr(self._instrument, "min_notional", None)
            min_qty = getattr(self._instrument, "min_quantity", None)
            if minimum is not None and price * intent.qty < minimum.as_decimal():
                return False
            if min_qty is not None and intent.qty < Decimal(str(min_qty)):
                return False
            if intent.qty < inst.min_qty or price * intent.qty < inst.min_notional:
                return False
            if price > self.core._cap_anchor(price):
                return False
        return True

    def _submit_limit(self, intent: OrderIntent, price: Decimal, now: datetime) -> None:
        if self._dry_run or self._stopping or self._recovery_error or self._instrument is None:
            return
        if not self._valid_limit(intent, price):
            return
        side = OrderSide.BUY if intent.side is Side.BUY else OrderSide.SELL
        reduce_only = intent.kind is OrderKind.EXIT
        lids = intent.lot_ids if intent.lot_ids else ((intent.lot_id,) if intent.lot_id else ())
        if intent.kind is OrderKind.ENTRY:
            tags = ["APG", "ENTRY", f"LVL:{intent.level}", f"SP:{intent.entry_spacing or self.core.delta or 0}"]
            slot_key = f"E:{int(intent.level or 0)}"
        else:
            tags = ["APG", "EXIT", f"LOTS:{','.join(lids)}"]
            slot_key = f"X:{','.join(lids)}"

        order = self.order_factory.limit(
            instrument_id=self.instrument_id,
            order_side=side,
            quantity=self._instrument.make_qty(intent.qty),
            price=self._instrument.make_price(price),
            time_in_force=TimeInForce.GTC,
            post_only=True,
            reduce_only=reduce_only,
            tags=tags,
        )
        self._order_meta[order.client_order_id.value] = {
            "kind": intent.kind,
            "level": intent.level,
            "lot_id": intent.lot_id,
            "lot_ids": intent.lot_ids,
            "entry_spacing": intent.entry_spacing,
            "created_ts": now,
        }
        lot_id_str = (
            ",".join(intent.lot_ids)
            if intent.lot_ids
            else (intent.lot_id if intent.lot_id else None)
        )
        self.store.upsert_order(
            {
                "client_order_id": order.client_order_id.value,
                "strategy_id": self.apg_config.strategy_id,
                "symbol": str(self.instrument_id),
                "order_id": None,
                "lot_id": lot_id_str,
                "grid_level": intent.level,
                "side": intent.side.value,
                "kind": intent.kind.value,
                "order_type": "LIMIT",
                "price": price,
                "quantity": intent.qty,
                "filled_quantity": Decimal("0"),
                "status": "OPEN",
                "created_at": now,
                "updated_at": now,
                "entry_spacing": intent.entry_spacing,
            }
        )
        self.store.commit()
        coid = order.client_order_id.value
        self._pending_submit_slots[coid] = slot_key
        self._pending_submit_ts[coid] = time.monotonic()
        self._pending_submit_qty[coid] = intent.qty
        if intent.kind is OrderKind.ENTRY:
            self._pending_buy_notional[coid] = intent.qty * price
        try:
            self.submit_order(order)
        except Exception as exc:
            if not self._live_account:
                self._release_pending_submit(coid)
                raise
            # A transport exception cannot prove that the venue rejected the order.
            self._recovery_error = True
            self._record_rolling(self._error_ts)
            self.publisher.append_action("submit_unverified", {
                "client_order_id": coid, "error": type(exc).__name__,
            })
            self._cancel_entries()
            return
        self.publisher.append_action(
            "order_submit",
            {
                "client_order_id": order.client_order_id.value,
                "kind": intent.kind.value,
                "side": intent.side.value,
                "price": str(price),
                "qty": str(intent.qty),
                "level": intent.level,
                "lot_id": intent.lot_id,
            },
        )

    def _drain_core_events(self) -> None:
        events = self.core.drain_events()
        if not events:
            return
        for ts, et, payload in events:
            if not self._store_closed:
                self.store.insert_event(ts, et, payload)
            self.publisher.append_action(et, payload, ts=ts.isoformat())
        if not self._store_closed:
            self.store.commit()

    def _publish_snapshot(self, account: AccountState | None = None) -> None:
        mark = self._last_price or self.core.last_close or Decimal("0")
        open_lots = self.core.ledger.open_lots()
        runners = [l for l in open_lots if l.is_runner]
        grid_lots = [l for l in open_lots if not l.is_runner]
        runner_notional = sum((l.remaining_qty * l.entry_price for l in runners), Decimal("0"))
        lot_qty, lot_avg = self.core.position_from_lots()
        eff_qty = account.position_qty if account is not None else lot_qty
        eff_avg = account.avg_entry_price if account is not None else lot_avg
        eff_equity = (
            account.equity
            if account is not None
            else self.core.ledger.equity(self.apg_config.initial_equity, mark)
            if mark > 0
            else self.apg_config.initial_equity + self.core.ledger.realized_pnl - self.core.ledger.cash_costs
        )
        lev = Decimal(self.apg_config.instrument.leverage)
        ex_wallet, ex_free = self._exchange_account_balances()
        eff_avail = (
            account.available_margin
            if account is not None
            else max(Decimal("0"), eff_equity - (eff_qty * mark / lev if mark > 0 else Decimal("0")))
        )
        eff_liq = (
            account.liquidation_price
            if account is not None
            else (
                isolated_long_liquidation_price(
                    eff_avg,
                    self.apg_config.instrument.leverage,
                    self.apg_config.instrument.maintenance_margin_rate,
                )
                if self.apg_config.instrument.margin_mode == "isolated" and eff_qty > 0 and eff_avg > 0
                else None
            )
        )
        budget = eff_equity * to_decimal(self.apg_config.grid.w_grid_max)
        grid_bottom = Decimal("0")
        if self.core.anchor_price is not None and self.apg_config.grid.grid_bottom_drawdown:
            grid_bottom = self.core.anchor_price * (
                Decimal("1") - to_decimal(self.apg_config.grid.grid_bottom_drawdown)
            )

        open_orders_view = []
        if self._instrument is not None and self.cache is not None:
            for o in sorted(
                self.cache.orders_open(instrument_id=self.instrument_id),
                key=lambda x: x.client_order_id.value,
            ):
                meta = self._order_meta.get(o.client_order_id.value) or _parse_tags(list(o.tags) if o.tags else None)
                status_str = (
                    o.status_string()
                    if callable(getattr(o, "status_string", None))
                    else ("PENDING_CANCEL" if getattr(o, "is_pending_cancel", False) else "OPEN")
                )
                open_orders_view.append(
                    {
                        "client_order_id": o.client_order_id.value,
                        "kind": meta.get("kind").value if meta.get("kind") else ("EXIT" if o.is_reduce_only else "ENTRY"),
                        "side": "BUY" if o.side == OrderSide.BUY else "SELL",
                        "price": str(getattr(o, "price", None)),
                        "qty": str(o.leaves_qty),
                        "status": status_str,
                        "level": meta.get("level"),
                        "lot_id": meta.get("lot_id"),
                    }
                )

        snap = {
            "updated_at": utc_now_iso(),
            "strategy_id": self.apg_config.strategy_id,
            "env": self._env_name,
            "config_sha": self._config_sha,
            "status": self._status,
            "warmup_ready": self.core.warmup_ready and not self._replaying_history,
            "reconcile_ok": self._reconcile_ok,
            "pause_buy": self._pause_buy,
            "risk_state": self.core.risk_state.value,
            "external_orders": self._external_orders,
            "preflight_reasons": self._preflight_reasons,
            "shutdown_pending": sorted(self._stop_pending),
            "history_unverified": self._recovery_error,
            "costs_verified": self._cost_ready,
            "account_ready": self._account_ready,
            "risk_reasons": list(self.core.last_risk_eval.reasons) if self.core.last_risk_eval else [],
            "market": {
                "symbol": str(self.instrument_id),
                "last_price": str(mark),
                "bid1": str(self._last_bid1) if self._last_bid1 is not None else None,
                "ask1": str(self._last_ask1) if self._last_ask1 is not None else None,
                "atr": self.core.last_atr,
                "regime": self.core.current_regime.value,
            },
            "grid": {
                "anchor": str(self.core.anchor_price) if self.core.anchor_price is not None else None,
                "anchor_band_lower": str(self.core.anchor_band_lower) if self.core.anchor_band_lower is not None else None,
                "slow_ema": self.core.trend_ema.value,
                "delta": str(self.core.delta) if self.core.delta is not None else None,
                "delta_pct": float(self.core.delta / mark) if (self.core.delta and mark > 0) else None,
                "grid_bottom": str(grid_bottom) if grid_bottom > 0 else None,
            },
            "account": {
                "initial_equity": str(self.apg_config.initial_equity),
                "equity": str(eff_equity),
                "funding_and_converted_fees": str(self.core.ledger.cash_costs),
                "realized_pnl": str(self.core.ledger.realized_pnl),
                "unrealized_pnl": str(self.core.ledger.unrealized_pnl(mark)) if mark > 0 else "0",
                "position_qty": str(eff_qty),
                "avg_entry_price": str(eff_avg),
                "exposure": float(eff_qty * mark / eff_equity)
                if (eff_equity > 0 and mark > 0)
                else 0.0,
                "available_margin": str(eff_avail),
                "exchange_wallet_balance": str(ex_wallet) if ex_wallet is not None else None,
                "exchange_free_margin": str(ex_free) if ex_free is not None else None,
                "liquidation_price": str(eff_liq) if eff_liq is not None else None,
            },
            "lots_summary": {
                "open_total": len(open_lots),
                "open_grid": len(grid_lots),
                "open_runner": len(runners),
                "closed_total": len(self.core.ledger.lots) - len(open_lots),
                "runner_notional": str(runner_notional),
                "runner_budget_pct": float(runner_notional / budget) if budget > 0 else 0.0,
            },
            "open_orders": open_orders_view,
            "health": self._health_metrics(),
        }
        self.publisher.write_snapshot(snap)
