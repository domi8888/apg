"""K-line level replay backtest (design doc section 14.1).

Bar path convention: 1m bars are walked O -> L -> H -> C when close >= open,
otherwise O -> H -> L -> C. Orders only fill from the bar after they are
created and only if active at the bar open. Buy entries fill on the downward
leg, sells fill on the upward leg. Each level fills at most once per bar, and
a lot opened in a bar can never be sold in the same bar.
"""

from __future__ import annotations

import bisect
import copy
import csv
import hashlib
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Iterable, Iterator, Literal, Sequence

from apg.core.config import APGConfig
from apg.core.lots import LotLedger
from apg.core.risk import AccountState, RiskEngine, cross_long_liquidation_price, isolated_long_liquidation_price
from apg.core.strategy import OrderIntent, StrategyCore
from apg.core.vip import VipModel
from apg.core.types import (
    Bar,
    Fill,
    OrderKind,
    Side,
    quantize_down,
    to_decimal,
)

BARS_PER_DAY_1M = 1440
_MINUTE = timedelta(minutes=1)


@dataclass
class BacktestConfig:
    fill_mode: Literal["touch", "trade_through"] = "trade_through"
    partial_fill_fraction: float = 1.0
    snapshot_interval_bars: int = 1
    record_snapshots: bool = True
    # 窗口回测：此时间之前只喂指标预热、不交易；到达后以当时参考价定初始锚点并开始交易
    trade_start_ts: datetime | None = None
    # post-only 真实性：订单生效那根 K 线若开盘价已穿过挂单价（买单价 > open / 卖单价 < open），
    # 交易所会拒单（GTX），不能按 open 吃单成交。关闭则回到旧口径（按 open 成交，偏乐观）。
    post_only: bool = True
    # 已挂着的单遇到跳空穿价时按挂单价成交（被动 maker 不会获得价格改善）。关闭则按 open 成交（旧口径）。
    gap_fill_at_limit: bool = True
    # trade_through 模式要求价格穿过挂单价的 tick 数（1 = 旧口径 l < p）。
    trade_through_ticks: int = 1
    # 资金费：[(结算时间, 费率)]，按结算时刻持仓名义 × 费率从权益中扣除（多头费率为正时付费）。
    funding: list[tuple[datetime, Decimal | float]] | None = None
    # V4 微结构压测项（0.0 = 标准口径不限制；>0 时单根 1m K 线被动成交总量不超过 bar.volume * max_bar_volume_share）
    max_bar_volume_share: float = 0.0
    # True 时在 _sync_orders 中执行 min_modify_interval_sec 改单冷却校验，对齐实盘限频行为
    enforce_modify_cooldown: bool = True
    # 按保证金模式检查最低价，触发模拟强平后中止回放。
    simulate_liquidation: bool = False

    def __post_init__(self) -> None:
        if self.fill_mode not in ("touch", "trade_through"):
            raise ValueError("Unknown fill mode")
        if not 0 < self.partial_fill_fraction <= 1:
            raise ValueError("partial_fill_fraction must be in (0, 1]")
        if not 0 <= self.max_bar_volume_share <= 1:
            raise ValueError("max_bar_volume_share must be in [0, 1]")
        if self.snapshot_interval_bars < 1 or self.trade_through_ticks < 1:
            raise ValueError("snapshot_interval_bars and trade_through_ticks must be positive")


@dataclass(slots=True)
class SimOrder:
    client_order_id: str
    kind: OrderKind
    side: Side
    price: Decimal
    qty: Decimal
    filled_qty: Decimal = Decimal("0")
    level: int | None = None
    lot_id: str | None = None
    lot_ids: tuple[str, ...] | None = None
    entry_spacing: Decimal | None = None
    created_ts: datetime | None = None
    active_ts: datetime | None = None
    live: bool = False

    @property
    def remaining(self) -> Decimal:
        return self.qty - self.filled_qty


@dataclass(slots=True)
class EquitySnapshot:
    ts: datetime
    close: Decimal
    equity: Decimal
    position_qty: Decimal
    regime: str
    risk_state: str
    delta: Decimal | None
    anchor: Decimal | None
    open_buy_notional: Decimal


@dataclass
class ReplayResult:
    config: APGConfig
    bt_config: BacktestConfig
    initial_equity: Decimal
    final_equity: Decimal
    fills: list[Fill] = field(default_factory=list)
    events: list[tuple[datetime, str, dict]] = field(default_factory=list)
    snapshots: list[EquitySnapshot] = field(default_factory=list)
    lots: list[dict] = field(default_factory=list)
    orders_placed: int = 0
    orders_canceled: int = 0
    orders_rejected: int = 0
    funding_paid: Decimal = Decimal("0")
    bars_processed: int = 0
    trading_bars: int = 0
    max_drawdown_1m: float = 0.0
    max_drawdown_intrabar_low_1m: float = 0.0
    avg_exposure_1m: float = 0.0
    max_exposure_1m: float = 0.0
    end_exposure_1m: float = 0.0
    liquidated: bool = False
    liquidated_ts: datetime | None = None
    liquidation_price_at_event: float | None = None
    min_cross_liq_buffer_pct: float | None = None
    isolated_liq_breached: bool = False
    isolated_liq_first_ts: datetime | None = None
    min_isolated_liq_buffer_pct: float | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    first_close: Decimal | None = None
    last_close: Decimal | None = None
    daily_closes: dict[date, Decimal] = field(default_factory=dict)
    avg_inventory_notional: Decimal = Decimal("0")
    funding_settlements: int = 0
    liquidation_loss: Decimal = Decimal("0")


# --------------------------------------------------------------------------- data


def load_1m_csv(
    path: str | Path,
    start: datetime | None = None,
    end: datetime | None = None,
) -> Iterator[Bar]:
    """Read Binance CSV strictly. A malformed row must not become a silent gap."""
    path = Path(path)
    previous = None
    with path.open("r", newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            try:
                raw = int(row.get("open_time") or row["timestamp"])
                unit = 1_000_000 if raw > 10**14 else 1_000
                if raw % (60 * unit):
                    raise ValueError("timestamp off minute boundary")
                ts = datetime.fromtimestamp(raw // unit, tz=timezone.utc)
                if previous is not None and ts != previous + _MINUTE:
                    raise ValueError(f"expected {previous + _MINUTE}, got {ts}")
                previous = ts
                if (start is not None and ts < start) or (end is not None and ts >= end):
                    continue
                bar = Bar(ts, *(float(row[key]) for key in ("open", "high", "low", "close", "volume")))
                if not (0 < bar.low <= min(bar.open, bar.close)
                        and max(bar.open, bar.close) <= bar.high and bar.volume >= 0
                        and all(map(math.isfinite, (bar.open, bar.high, bar.low, bar.close, bar.volume)))):
                    raise ValueError("invalid OHLCV")
            except (KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
                raise ValueError(f"{path.name} line {reader.line_num}: {exc}") from exc
            yield bar


class BarAggregator:
    """Publish a full UTC bucket as soon as its last constituent minute closes."""

    def __init__(self, minutes: int) -> None:
        if minutes < 1:
            raise ValueError("minutes must be positive")
        self.minutes = minutes
        self._span = timedelta(minutes=minutes)
        self._bucket: datetime | None = None
        self._o = self._h = self._l = self._v = 0.0
        self._last_close_ts: datetime | None = None

    def update(self, bar: Bar) -> tuple[Bar | None, datetime | None]:
        ts = bar.ts
        if ts.utcoffset() != timedelta(0) or ts.second or ts.microsecond:
            raise ValueError(f"Expected UTC minute boundary, got {ts}")
        if self._last_close_ts is not None and ts != self._last_close_ts:
            raise ValueError(f"Expected 1m bar at {self._last_close_ts}, got {ts}")
        self._last_close_ts = ts + _MINUTE
        if self.minutes == 1:
            return bar, self._last_close_ts
        if self._bucket is None:
            if int(ts.timestamp() // 60) % self.minutes:
                return None, None  # Never publish a partial first bucket.
            self._bucket = ts
            self._o, self._h, self._l, self._v = bar.open, bar.high, bar.low, bar.volume
        else:
            self._h = max(self._h, bar.high)
            self._l = min(self._l, bar.low)
            self._v += bar.volume
        if self._last_close_ts != self._bucket + self._span:
            return None, None
        completed = Bar(self._bucket, self._o, self._h, self._l, bar.close, self._v)
        self._bucket = None
        return completed, self._last_close_ts


# --------------------------------------------------------------------------- engine


class _OrderBook:
    def __init__(self, latency_sec: float) -> None:
        self.orders: dict[str, SimOrder] = {}
        self._entries: dict[str, SimOrder] = {}
        self._exits: dict[str, SimOrder] = {}
        self._entries_dirty: bool = True
        self._cached_buy_qty: Decimal = Decimal("0")
        self._cached_buy_notional: Decimal = Decimal("0")
        self.latency = timedelta(seconds=latency_sec)
        self.seq = 0
        self.last_entry_mod_ts: dict[int, datetime] = {}
        self.last_exit_mod_ts: dict[tuple[str, ...], datetime] = {}

    def next_id(self, prefix: str) -> str:
        self.seq += 1
        return f"{prefix}{self.seq:08d}"

    def place(self, intent: OrderIntent, now: datetime) -> SimOrder:
        prefix = "E" if intent.kind is OrderKind.ENTRY else "X"
        order = SimOrder(
            client_order_id=self.next_id(prefix),
            kind=intent.kind,
            side=intent.side,
            price=intent.price,
            qty=intent.qty,
            level=intent.level,
            lot_id=intent.lot_id,
            lot_ids=intent.lot_ids,
            entry_spacing=intent.entry_spacing,
            created_ts=now,
            active_ts=now + self.latency,
        )
        self.orders[order.client_order_id] = order
        if intent.kind is OrderKind.ENTRY:
            self._entries[order.client_order_id] = order
            self._entries_dirty = True
        else:
            self._exits[order.client_order_id] = order
        return order

    def cancel(self, order_id: str) -> None:
        order = self.orders.pop(order_id, None)
        if order is not None:
            if order.kind is OrderKind.ENTRY:
                self._entries.pop(order_id, None)
                self._entries_dirty = True
            else:
                self._exits.pop(order_id, None)

    def _refresh_buy_totals(self) -> None:
        qty = Decimal("0")
        notional = Decimal("0")
        for o in self._entries.values():
            rem = o.qty - o.filled_qty
            qty += rem
            notional += rem * o.price
        self._cached_buy_qty = qty
        self._cached_buy_notional = notional
        self._entries_dirty = False

    def entry_orders(self) -> list[SimOrder]:
        return list(self._entries.values())

    def exit_orders(self) -> list[SimOrder]:
        return list(self._exits.values())

    def open_buy_qty(self) -> Decimal:
        if self._entries_dirty:
            self._refresh_buy_totals()
        return self._cached_buy_qty

    def open_buy_notional(self) -> Decimal:
        if self._entries_dirty:
            self._refresh_buy_totals()
        return self._cached_buy_notional


def _fill_slice(order: SimOrder, step: Decimal, fraction: float) -> Decimal:
    if fraction >= 1.0:
        return order.remaining
    slice_qty = quantize_down(order.qty * to_decimal(fraction), step)
    if slice_qty <= 0:
        slice_qty = step
    return min(order.remaining, slice_qty)


def _make_account(
    ledger: LotLedger,
    config: APGConfig,
    close: Decimal,
    book: _OrderBook,
    funding_paid: Decimal | None = None,
    _cache: list | None = None,
) -> AccountState:
    lv = ledger._version
    if _cache is not None and _cache[0] == lv:
        qty, cost, fee_sum, avg, liq = _cache[1]
    else:
        qty = Decimal("0")
        cost = Decimal("0")
        fee_sum = Decimal("0")
        lots = ledger.lots
        for lot_id in ledger._open_ids:
            lot = lots[lot_id]
            qty += lot.remaining_qty
            cost += lot.remaining_qty * lot.entry_price
            fee_sum += lot.entry_fee
        avg = (cost / qty) if qty > 0 else Decimal("0")
        liq = (
            isolated_long_liquidation_price(avg, config.instrument.leverage, config.instrument.maintenance_margin_rate)
            if qty > 0
            else None
        )
        if _cache is not None:
            _cache[0] = lv
            _cache[1] = (qty, cost, fee_sum, avg, liq)
    unrealized = (qty * close - cost - fee_sum) if qty > 0 else Decimal("0")
    costs = ledger.cash_costs if funding_paid is None else funding_paid
    equity = config.initial_equity + ledger.realized_pnl + unrealized - costs
    leverage = Decimal(config.instrument.leverage)
    notional = qty * close
    available = equity - (notional + book.open_buy_notional()) / leverage
    collateral = None
    if config.instrument.margin_mode == "cross":
        collateral = equity - (notional - cost)
        liq = cross_long_liquidation_price(qty, cost, collateral, config.instrument.maintenance_margin_rate)
    return AccountState(
        equity=equity,
        available_margin=available,
        position_qty=qty,
        avg_entry_price=avg,
        mark_price=close,
        liquidation_price=liq,
        open_buy_qty=book.open_buy_qty(),
        open_buy_notional=book.open_buy_notional(),
        initial_equity=config.initial_equity,
        cross_collateral=collateral,
    )


@dataclass
class WarmupSnapshot:
    """Exact post-warmup StrategyCore + BarAggregator state at ``trade_start_ts``."""

    strategy: StrategyCore
    agg: BarAggregator
    bars_processed: int
    started_at: datetime


@dataclass
class PreAggregatedIndicators:
    """Clock-aligned N-minute indicator bars pre-aggregated once from a 1m bar series."""

    minutes: int
    bars: list[Bar]
    close_ts: list[datetime]
    bar_ts_epoch: list[float]


def precompute_indicator_bars(bars_1m: Sequence[Bar], minutes: int) -> PreAggregatedIndicators:
    """Aggregate 1m bars into completed clock-aligned N-minute bars once for reuse."""
    agg = BarAggregator(minutes)
    out_bars: list[Bar] = []
    out_close: list[datetime] = []
    out_ts: list[float] = []
    for b in bars_1m:
        comp, comp_close = agg.update(b)
        if comp is not None and comp_close is not None:
            out_bars.append(comp)
            out_close.append(comp_close)
            out_ts.append(comp.ts.timestamp())
    return PreAggregatedIndicators(minutes=minutes, bars=out_bars, close_ts=out_close, bar_ts_epoch=out_ts)


def warmup_config_signature(cfg: APGConfig) -> str:
    """Hash of all APGConfig fields that can influence StrategyCore warmup state."""
    payload = (
        cfg.indicators.model_dump_json()
        + "|"
        + cfg.regime.model_dump_json()
        + "|"
        + cfg.grid.model_dump_json()
        + "|"
        + cfg.fill_rate.model_dump_json()
        + f"|derisk_ema={cfg.profit.derisk_ema_bars}"
        + f"|fast_rise={cfg.sell_delay.fast_rise_bars}"
        + f"|tick={cfg.instrument.tick_size}"
        + f"|init_eq={cfg.initial_equity}"
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_warmup_snapshot(
    warmup_bars_1m: Sequence[Bar],
    config: APGConfig,
    trade_start_ts: datetime,
    *,
    pre_agg: PreAggregatedIndicators | None = None,
) -> WarmupSnapshot | None:
    """Warm indicators through the close at trade_start_ts, retaining any partial bucket."""
    if not warmup_bars_1m:
        return None
    tf_min = config.indicators.timeframe_minutes
    strategy = StrategyCore(config)
    agg = BarAggregator(tf_min)
    first = warmup_bars_1m[0].ts
    count = (trade_start_ts - first) // _MINUTE
    if (pre_agg is not None and pre_agg.minutes == tf_min and 0 < count <= len(warmup_bars_1m)
            and count % tf_min == 0 and first + count * _MINUTE == trade_start_ts
            and warmup_bars_1m[count - 1].ts + _MINUTE == trade_start_ts):
        lo = bisect.bisect_left(pre_agg.bar_ts_epoch, first.timestamp())
        hi = lo + count // tf_min
        if (hi <= len(pre_agg.bars) and pre_agg.bars[lo].ts == first
                and pre_agg.close_ts[hi - 1] == trade_start_ts):
            for k in range(lo, hi):
                strategy.on_indicator_bar(pre_agg.bars[k], ts_close=pre_agg.close_ts[k])
            agg._last_close_ts = trade_start_ts
            _finish_warmup(strategy, trade_start_ts)
            return WarmupSnapshot(strategy, agg, count, trade_start_ts)

    for bar_index, b in enumerate(warmup_bars_1m, 1):
        comp, comp_close = agg.update(b)
        if comp is not None:
            strategy.on_indicator_bar(comp, ts_close=comp_close)
        if b.ts + _MINUTE >= trade_start_ts:
            _finish_warmup(strategy, b.ts + _MINUTE)
            return WarmupSnapshot(strategy, agg, bar_index, b.ts + _MINUTE)
    return None


def _finish_warmup(strategy: StrategyCore, at: datetime) -> None:
    strategy.drain_events()
    strategy.fill_rate.reset()
    strategy._last_delta_update_ts = None
    if strategy.last_ref_price is not None:
        strategy.anchor_price = None
        strategy._last_anchor_down_ts = None
        strategy._update_anchor(strategy.last_ref_price, strategy.delta or Decimal("0"), at)


def run_backtest(
    bars_1m: Iterable[Bar],
    config: APGConfig | None = None,
    bt: BacktestConfig | None = None,
    strategy: StrategyCore | None = None,
    warmup_snapshot: WarmupSnapshot | None = None,
) -> ReplayResult:
    """Replay 1m bars through the strategy core and simulate maker fills."""
    if config is None:
        source = warmup_snapshot.strategy if warmup_snapshot else strategy
        config = source.config if source is not None else APGConfig()
    bt = bt or BacktestConfig()
    if warmup_snapshot is not None:
        if warmup_snapshot.agg.minutes != config.indicators.timeframe_minutes:
            raise ValueError("Warmup snapshot has a different indicator timeframe")
        if bt.trade_start_ts is not None and bt.trade_start_ts != warmup_snapshot.started_at:
            raise ValueError("Warmup snapshot does not match trade_start_ts")
        strategy = copy.deepcopy(warmup_snapshot.strategy)
        strategy.config = config
        strategy.risk_engine = RiskEngine(config.risk, config.grid, config.instrument)
        strategy.vip = VipModel(config.vip)
        agg = copy.deepcopy(warmup_snapshot.agg)
        bar_index = warmup_snapshot.bars_processed
        trading = True
        started_at_init: datetime | None = warmup_snapshot.started_at
    else:
        strategy = strategy or StrategyCore(config)
        agg = BarAggregator(config.indicators.timeframe_minutes)
        bar_index = 0
        trading = bt.trade_start_ts is None
        started_at_init = None
    ledger = strategy.ledger
    tick = config.instrument.tick_size
    step = config.instrument.step_size
    maker_fee = config.instrument.maker_fee_rate
    book = _OrderBook(config.execution.latency_sec)

    result = ReplayResult(
        config=config,
        bt_config=bt,
        initial_equity=config.initial_equity,
        final_equity=config.initial_equity,
        started_at=started_at_init,
    )
    fill_mode = bt.fill_mode
    frac = bt.partial_fill_fraction
    tt_gap = tick * max(1, int(bt.trade_through_ticks))
    funding_events = list(bt.funding or [])
    funding_idx = 0
    inventory_sum = Decimal("0")
    volume_share = to_decimal(bt.max_bar_volume_share)
    if any(ts.tzinfo is None or not to_decimal(rate).is_finite() for ts, rate in funding_events):
        raise ValueError("Expected timestamped finite funding rates")
    funding_events.sort(key=lambda x: x[0])
    if any(a[0] == b[0] for a, b in zip(funding_events, funding_events[1:])):
        raise ValueError("Duplicate funding settlement")
    peak_eq_f = float(config.initial_equity)
    mmr = config.instrument.maintenance_margin_rate
    isolated = config.instrument.margin_mode == "isolated"
    mdd_1m_f = 0.0
    mdd_low_1m_f = 0.0
    min_cross_buf: float | None = None
    min_iso_buf: float | None = None
    exp_sum_f = 0.0
    max_exp_f = 0.0
    end_exp_f = 0.0
    t_bars = 0
    sync_reprice_frac = to_decimal(config.execution.reprice_threshold_delta_frac)
    sync_tol_steps = to_decimal(config.execution.qty_change_tolerance_steps)
    sync_tol_qty_frac = to_decimal(max(0.0, config.execution.qty_change_tolerance_frac))
    sync_exit_reprice_pct = to_decimal(max(0.0, config.execution.exit_reprice_threshold_pct))
    sync_mod_cd = timedelta(seconds=max(0, config.execution.min_modify_interval_sec)) if bt.enforce_modify_cooldown else timedelta(0)
    last_synced_intents_version = -1
    last_synced_delta: Decimal | None = None
    last_sync_deferred = False
    gap_fill_at_limit = bt.gap_fill_at_limit
    acct_cache: list = [-1, None]

    def emit_fill(
        ts: datetime,
        order: SimOrder,
        price: Decimal,
        qty: Decimal,
    ) -> None:
        if order.kind is OrderKind.ENTRY:
            allocations = [(None, qty)]
        else:
            # A single sell execution may close several lots. Validate the
            # full allocation before updating the order or any individual lot.
            remaining = qty
            allocations = []
            for lid in dict.fromkeys(order.lot_ids or (order.lot_id,)):
                lot = ledger.lots.get(lid)
                if lot is None or lot.remaining_qty <= 0:
                    continue
                take = min(lot.remaining_qty, remaining)
                allocations.append((lid, take))
                remaining -= take
                if remaining == 0:
                    break
            if remaining:
                raise ValueError(f"Exit {order.client_order_id} exceeds available lot quantity")

        for lid, take in allocations:
            strategy.on_fill(Fill(
                ts=ts, client_order_id=order.client_order_id, order_id=order.client_order_id,
                side=order.side, kind=order.kind, price=price, qty=take, fee=price * take * maker_fee,
                level=order.level, entry_spacing=order.entry_spacing, lot_id=lid,
            ))
        order.filled_qty += qty
        if order.kind is OrderKind.ENTRY:
            book._entries_dirty = True
        if order.remaining <= 0:
            book.cancel(order.client_order_id)

    for bar in bars_1m:
        bar_index += 1
        bar_close = bar.ts + _MINUTE
        # Validate continuity before mutating the ledger. Only deliver the
        # completed indicator after matching orders resting at the minute open.
        completed, completed_close = agg.update(bar)

        # ---- warmup phase: indicators only, no trading
        if not trading and bt.trade_start_ts is not None and bar.ts >= bt.trade_start_ts:
            trading = True  # Data may begin exactly at the requested start.
        if not trading:
            if completed is not None:
                strategy.on_indicator_bar(completed, ts_close=completed_close)
            if bt.trade_start_ts is not None and bar_close >= bt.trade_start_ts:
                trading = True
                _finish_warmup(strategy, bar_close)
                result.started_at = bar_close
            continue

        if result.started_at is None:
            result.started_at = bar.ts
        c = to_decimal(bar.close)
        if result.first_close is None:
            result.first_close = c
        result.last_close = c
        # Funding belongs to positions carried into this minute. Binance timestamps
        # may include milliseconds after the scheduled boundary.
        while funding_idx < len(funding_events) and funding_events[funding_idx][0] < bar_close:
            f_ts, f_rate = funding_events[funding_idx]
            funding_idx += 1
            if f_ts < bar.ts:
                continue
            result.funding_settlements += 1
            result.funding_paid += strategy.on_funding(f_ts, f_rate, to_decimal(bar.open))
            ledger.cash_costs = result.funding_paid

        # ---- 1. simulate fills against orders resting from previous bars
        newly_opened: set[str] = set()
        filled_levels: set[int] = set()
        sold_lots: set[str] = set()
        had_book_event = False

        vol_rem = quantize_down(to_decimal(bar.volume) * volume_share, step) if volume_share else None

        def match_leg(buy: bool) -> None:
            nonlocal had_book_event, vol_rem
            orders = book._entries if buy else book._exits
            if not orders:
                return
            extreme = to_decimal(bar.low if buy else bar.high)
            gap = tt_gap if fill_mode == "trade_through" else Decimal("0")
            threshold = extreme + gap if buy else extreme - gap
            opening = to_decimal(bar.open)
            candidates = []
            for order in orders.values():
                # Sub-minute ordering of the high and low is unknowable.
                if order.active_ts is None or order.active_ts > bar.ts:
                    continue
                crossed = order.price >= threshold if buy else order.price <= threshold
                if not order.live or crossed or not gap_fill_at_limit:
                    candidates.append(order)
            candidates.sort(key=lambda order: order.price, reverse=buy)
            for order in candidates:
                p = order.price
                first_bar = not order.live
                order.live = True
                if bt.post_only and first_bar and (p > opening if buy else p < opening):
                    book.cancel(order.client_order_id)
                    result.orders_rejected += 1
                    had_book_event = True
                    continue
                if buy and order.level in filled_levels:
                    continue
                lids = order.lot_ids or ((order.lot_id,) if order.lot_id else ())
                if not buy and any(lid in sold_lots or lid in newly_opened for lid in lids):
                    continue
                if not gap_fill_at_limit and (opening <= p if buy else opening >= p):
                    fill_price = opening
                elif (p >= threshold if buy else p <= threshold):
                    fill_price = p
                else:
                    continue
                qty = _fill_slice(order, step, frac)
                if vol_rem is not None:
                    if vol_rem <= 0:
                        continue  # Other new orders still need post-only validation.
                    pen_ticks = max(1, int(abs(p - extreme) / tick))
                    cap = quantize_down(vol_rem * min(4, pen_ticks) / 4, step)
                    qty = min(qty, max(step, cap))
                if qty <= 0:
                    continue
                if vol_rem is not None:
                    vol_rem -= qty
                emit_fill(bar.ts, order, fill_price, qty)
                had_book_event = True
                if buy:
                    if order.level is not None:
                        filled_levels.add(order.level)
                    lot_id = ledger._order_to_lot.get(order.client_order_id)
                    if lot_id is not None:
                        newly_opened.add(lot_id)
                else:
                    sold_lots.update(lids)

        # The low occurs after buys but before the rally on a green bar.
        if bar.close < bar.open:
            match_leg(buy=False)
        match_leg(buy=True)
        if ledger.open_lots_qty > 0:
            low = to_decimal(bar.low)
            at_low = _make_account(ledger, config, low, book, _cache=acct_cache)
            qty, cost, fees, _, iso_liq = acct_cache[1]
            collateral = config.initial_equity + ledger.realized_pnl - fees - result.funding_paid
            cross_liq = cross_long_liquidation_price(qty, cost, collateral, mmr)
            assert cross_liq is not None and iso_liq is not None
            cross_buf = float((low - cross_liq) / low)
            iso_buf = float((low - iso_liq) / low)
            min_cross_buf = cross_buf if min_cross_buf is None else min(min_cross_buf, cross_buf)
            min_iso_buf = iso_buf if min_iso_buf is None else min(min_iso_buf, iso_buf)
            if low <= iso_liq and not result.isolated_liq_breached:
                result.isolated_liq_breached = True
                result.isolated_liq_first_ts = bar_close

            boundary = iso_liq if isolated else cross_liq
            if bt.simulate_liquidation and low <= boundary:
                # Conservative settlement: lose reserved isolated margin or the
                # cross wallet. No fictitious maker execution at the candle low.
                reserved = cost / Decimal(config.instrument.leverage)
                result.final_equity = max(Decimal("0"), collateral - reserved) if isolated else Decimal("0")
                result.liquidation_loss = collateral - result.final_equity
                result.liquidated = True
                result.liquidated_ts = bar_close
                result.liquidation_price_at_event = float(boundary)
                result.orders_canceled += len(book.orders)
                for oid in list(book.orders):
                    book.cancel(oid)
                result.events.extend(strategy.drain_events())
                result.events.append((bar_close, "liquidation", {
                    "margin_mode": config.instrument.margin_mode, "bar_low": str(low),
                    "equity_at_low": str(at_low.equity), "maint_margin": str(qty * low * mmr),
                    "liquidation_price": str(boundary), "position_qty": str(qty),
                    "remaining_equity": str(result.final_equity),
                }))
                t_bars += 1
                end_exp_f = 0.0
                result.ended_at = bar_close
                result.daily_closes[bar.ts.date()] = result.final_equity
                if peak_eq_f > 0:
                    mdd_1m_f = max(mdd_1m_f, 1.0 - float(result.final_equity) / peak_eq_f)
                if bt.record_snapshots:
                    result.snapshots.append(EquitySnapshot(
                        bar_close, c, result.final_equity, Decimal("0"), strategy.current_regime.value,
                        "LIQUIDATED", strategy.delta, strategy.anchor_price, Decimal("0"),
                    ))
                break
            if peak_eq_f > 0:
                mdd_low_1m_f = max(mdd_low_1m_f, 1.0 - float(at_low.equity) / peak_eq_f)

        if bar.close >= bar.open:
            match_leg(buy=False)

        # ---- 2. indicator bar close
        if completed is not None and completed_close is not None:
            strategy.on_indicator_bar(completed, ts_close=completed_close)

        # ---- 3. execution price update (sell-delay state machine)
        strategy.on_price(bar_close, bar.close, high=bar.high, low=bar.low, _price_dec=c)

        # ---- 4. account / risk / intents
        account = _make_account(ledger, config, c, book, _cache=acct_cache)
        strategy.evaluate_risk(account, reconcile_ok=True, data_ok=True, ts=bar_close)
        intents = strategy.desired_intents()
        cur_iv = strategy._intents_version
        if (
            had_book_event
            or last_sync_deferred
            or cur_iv != last_synced_intents_version
            or strategy.delta != last_synced_delta
        ):
            last_sync_deferred = _sync_orders(
                book,
                intents,
                bar_close,
                config,
                strategy,
                result,
                bt.enforce_modify_cooldown,
                reprice_frac=sync_reprice_frac,
                tol_steps_dec=sync_tol_steps,
                tol_qty_frac_dec=sync_tol_qty_frac,
                exit_reprice_pct_dec=sync_exit_reprice_pct,
                mod_cd=sync_mod_cd,
            )
            last_synced_intents_version = cur_iv
            last_synced_delta = strategy.delta

        # ---- 5. events & snapshot
        for ev in strategy.drain_events():
            result.events.append(ev)

        t_bars += 1
        result.daily_closes[bar.ts.date()] = account.equity
        inventory_sum += account.position_qty * c
        eq_f = float(account.equity)
        if eq_f > peak_eq_f:
            peak_eq_f = eq_f
        if peak_eq_f > 0.0:
            dd_f = (peak_eq_f - eq_f) / peak_eq_f
            if dd_f > mdd_1m_f:
                mdd_1m_f = dd_f
        exp_f = float(account.position_qty * c / account.equity) if eq_f > 0.0 else 0.0
        exp_sum_f += exp_f
        if exp_f > max_exp_f:
            max_exp_f = exp_f
        end_exp_f = exp_f

        if bt.record_snapshots and t_bars % bt.snapshot_interval_bars == 0:
            result.snapshots.append(
                EquitySnapshot(
                    ts=bar_close,
                    close=c,
                    equity=account.equity,
                    position_qty=account.position_qty,
                    regime=strategy.current_regime.value,
                    risk_state=strategy.risk_state.value,
                    delta=strategy.delta,
                    anchor=strategy.anchor_price,
                    open_buy_notional=book.open_buy_notional(),
                )
            )
        result.ended_at = bar_close

    result.fills = list(ledger.fills)
    result.lots = ledger.snapshot_rows()
    result.bars_processed = bar_index
    result.trading_bars = t_bars
    result.avg_inventory_notional = inventory_sum / t_bars if t_bars else Decimal("0")
    result.max_drawdown_1m = mdd_1m_f
    result.max_drawdown_intrabar_low_1m = max(mdd_1m_f, mdd_low_1m_f)
    result.avg_exposure_1m = (exp_sum_f / t_bars) if t_bars > 0 else 0.0
    result.max_exposure_1m = max_exp_f
    result.end_exposure_1m = end_exp_f
    result.min_cross_liq_buffer_pct = min_cross_buf
    result.min_isolated_liq_buffer_pct = min_iso_buf
    if result.liquidated:
        for row in result.lots:
            if row["remaining_qty"] > 0:
                row["status"] = "LIQUIDATED"
                row["remaining_qty"] = Decimal("0")
                row["realized_pnl"] -= row["entry_fee"]
                row["entry_fee"] = Decimal("0")
    else:
        result.final_equity = (
            ledger.equity(config.initial_equity, result.last_close)
            if result.last_close is not None
            else config.initial_equity
        )
    return result


def _sync_orders(
    book: _OrderBook,
    intents: list[OrderIntent],
    now: datetime,
    config: APGConfig,
    strategy: StrategyCore,
    result: ReplayResult,
    enforce_cooldown: bool = True,
    *,
    reprice_frac: Decimal | None = None,
    tol_steps_dec: Decimal | None = None,
    tol_qty_frac_dec: Decimal | None = None,
    exit_reprice_pct_dec: Decimal | None = None,
    mod_cd: timedelta | None = None,
) -> bool:
    """Reconcile simulated resting orders against desired intents.

    Return True when cancellation, cooldown or risk limits require another sync.
    """
    if reprice_frac is None:
        reprice_frac = to_decimal(config.execution.reprice_threshold_delta_frac)
    delta = strategy.delta or Decimal("0")
    threshold = reprice_frac * delta
    if tol_steps_dec is None:
        tol_steps_dec = to_decimal(config.execution.qty_change_tolerance_steps)
    if tol_qty_frac_dec is None:
        tol_qty_frac_dec = to_decimal(max(0.0, config.execution.qty_change_tolerance_frac))
    if exit_reprice_pct_dec is None:
        exit_reprice_pct_dec = to_decimal(max(0.0, config.execution.exit_reprice_threshold_pct))
    if mod_cd is None:
        mod_cd = timedelta(seconds=max(0, config.execution.min_modify_interval_sec)) if enforce_cooldown else timedelta(0)
    deferred = False

    desired_entries: list[OrderIntent] = []
    desired_exits: list[OrderIntent] = []
    for i in intents:
        if i.kind is OrderKind.ENTRY:
            desired_entries.append(i)
        else:
            desired_exits.append(i)

    # ---- entries keyed by level
    existing_entries: dict[int, list[SimOrder]] = {}
    for order in book._entries.values():
        if order.level is not None:
            existing_entries.setdefault(order.level, []).append(order)
    desired_levels = {i.level for i in desired_entries}
    for level, orders in existing_entries.items():
        if level not in desired_levels:
            for order in orders:
                book.cancel(order.client_order_id)
                result.orders_canceled += 1

    step = config.instrument.step_size
    additions = []
    for intent in desired_entries:
        lv_key = intent.level or 0
        orders = existing_entries.get(lv_key)
        # drop duplicate orders on the same level
        keep: SimOrder | None = None
        if orders:
            for order in orders:
                if order.client_order_id not in book.orders:
                    continue
                if keep is None:
                    keep = order
                else:
                    book.cancel(order.client_order_id)
                    result.orders_canceled += 1
        if keep is not None:
            price_ok = keep.price == intent.price or abs(keep.price - intent.price) < threshold
            qty_tol = max(step * tol_steps_dec, keep.remaining * tol_qty_frac_dec)
            qty_ok = keep.remaining == intent.qty or abs(keep.remaining - intent.qty) <= qty_tol
            if keep.filled_qty > 0 or (price_ok and qty_ok):
                continue
            last_m = book.last_entry_mod_ts.get(lv_key)
            if mod_cd and last_m is not None and (now - last_m) < mod_cd:
                deferred = True
                continue
            book.cancel(keep.client_order_id)
            result.orders_canceled += 1
            book.last_entry_mod_ts[lv_key] = now
            deferred = True
            continue  # Only replace after cancellation acknowledgement at the next sync.
        additions.append(intent)

    if additions and strategy.risk_engine.last_inputs is not None:
        qty = sum((i.qty for i in additions), Decimal("0"))
        value = sum((i.price * i.qty for i in additions), Decimal("0"))
        while additions and strategy.risk_engine.preflight(qty, value):
            dropped = additions.pop()
            qty -= dropped.qty
            value -= dropped.price * dropped.qty
            deferred = True
    for intent in additions:
        book.place(intent, now)
        result.orders_placed += 1

    # ---- exits keyed by lot_id
    existing_exits: dict[tuple[str, ...], SimOrder] = {}
    for order in book._exits.values():
        key = tuple(order.lot_ids) if order.lot_ids else (order.lot_id or "",)
        existing_exits[key] = order
    desired_keys = {tuple(i.lot_ids) if i.lot_ids else (i.lot_id or "",) for i in desired_exits}
    canceled_lots = set()
    for key, order in existing_exits.items():
        if key not in desired_keys:
            book.cancel(order.client_order_id)
            result.orders_canceled += 1
            canceled_lots.update(key)
    for intent in desired_exits:
        key = tuple(intent.lot_ids) if intent.lot_ids else (intent.lot_id or "",)
        if canceled_lots.intersection(key):
            deferred = True  # Wait for the old aggregate before regrouping its lots.
            continue
        order = existing_exits.get(key)
        if order is not None and order.client_order_id in book.orders:
            exit_px_ok = order.price == intent.price or (
                exit_reprice_pct_dec > 0 and abs(order.price - intent.price) < order.price * exit_reprice_pct_dec
            )
            if order.filled_qty > 0 and order.remaining <= intent.qty:
                continue
            if exit_px_ok and order.remaining == intent.qty:
                continue
            last_xm = book.last_exit_mod_ts.get(key)
            if mod_cd and last_xm is not None and (now - last_xm) < mod_cd:
                deferred = True
                continue
            book.cancel(order.client_order_id)
            result.orders_canceled += 1
            book.last_exit_mod_ts[key] = now
            deferred = True
            continue
        book.place(intent, now)
        result.orders_placed += 1
    return deferred
