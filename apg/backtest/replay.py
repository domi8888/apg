"""K-line level replay backtest (design doc section 14.1).

Bar path convention: 1m bars are walked O -> L -> H -> C when close >= open,
otherwise O -> H -> L -> C. Orders only fill from the bar after they are
created (latency modelled via ``active_ts``). Buy entries fill on the downward
leg, sells fill on the upward leg. Each level fills at most once per bar, and
a lot opened in a bar can never be sold in the same bar.
"""

from __future__ import annotations

import bisect
import copy
import csv
import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Iterable, Iterator, Literal, Sequence

from apg.core.config import APGConfig
from apg.core.lots import LotLedger
from apg.core.risk import AccountState, RiskEngine, isolated_long_liquidation_price
from apg.core.strategy import OrderIntent, StrategyCore
from apg.core.vip import VipModel
from apg.core.types import (
    Bar,
    Fill,
    OrderKind,
    RiskState,
    Side,
    TPState,
    quantize_down,
    to_decimal,
)

BARS_PER_DAY_1M = 1440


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
    funding: list[tuple[datetime, float]] | None = None
    # V4 微结构压测项（0.0 = 标准口径不限制；>0 时单根 1m K 线被动成交总量不超过 bar.volume * max_bar_volume_share）
    max_bar_volume_share: float = 0.0
    # True 时在 _sync_orders 中执行 min_modify_interval_sec 改单冷却校验，对齐实盘限频行为
    enforce_modify_cooldown: bool = True
    # True 时在每根 1m 向下腿按 bar.low 执行真实全仓强平（权益 <= 维持保证金时强制清零并中止回放）
    simulate_liquidation: bool = False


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


# --------------------------------------------------------------------------- data


def load_1m_csv(
    path: str | Path,
    start: datetime | None = None,
    end: datetime | None = None,
) -> Iterator[Bar]:
    """Yield 1m bars from a Binance-style klines CSV (open_time in ms)."""
    path = Path(path)
    with path.open("r", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            raw_ts = row.get("open_time") or row.get("timestamp")
            if raw_ts is None or raw_ts == "":
                continue
            ts_ms = int(float(raw_ts))
            # Binance sometimes uses microseconds
            if ts_ms > 10**14:
                ts_ms //= 1000
            ts = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
            if start is not None and ts < start:
                continue
            if end is not None and ts >= end:
                break
            try:
                yield Bar(
                    ts=ts,
                    open=float(row["open"]),
                    high=float(row["high"]),
                    low=float(row["low"]),
                    close=float(row["close"]),
                    volume=float(row.get("volume") or 0.0),
                )
            except (KeyError, ValueError):
                continue


class BarAggregator:
    """Resample 1m bars into N-minute OHLCV bars aligned on the clock."""

    def __init__(self, minutes: int) -> None:
        self.minutes = minutes
        self._span = timedelta(minutes=minutes)
        self._bucket: datetime | None = None
        self._next_bucket: datetime | None = None
        self._o = self._h = self._l = self._c = 0.0
        self._v = 0.0
        self._last_close_ts: datetime | None = None

    def _flush(self) -> Bar | None:
        if self._bucket is None:
            return None
        return Bar(
            ts=self._bucket,
            open=self._o,
            high=self._h,
            low=self._l,
            close=self._c,
            volume=self._v,
        )

    def update(self, bar: Bar) -> tuple[Bar | None, datetime | None]:
        """Feed a 1m bar; return (completed_bar, completed_bar_close_ts) or (None, None)."""
        if self.minutes <= 1:
            return bar, bar.ts + timedelta(minutes=1)
        if self._bucket is not None and self._next_bucket is not None and self._bucket <= bar.ts < self._next_bucket:
            if bar.high > self._h:
                self._h = bar.high
            if bar.low < self._l:
                self._l = bar.low
            self._c = bar.close
            self._v += bar.volume
            self._last_close_ts = bar.ts + timedelta(minutes=1)
            return None, None
        epoch_min = int(bar.ts.timestamp() // 60)
        bucket_min = (epoch_min // self.minutes) * self.minutes
        bucket = datetime.fromtimestamp(bucket_min * 60, tz=timezone.utc)
        completed: Bar | None = None
        completed_close: datetime | None = None
        if self._bucket is not None and bucket != self._bucket:
            completed = self._flush()
            completed_close = self._last_close_ts
        if self._bucket is None or bucket != self._bucket:
            self._bucket = bucket
            self._next_bucket = bucket + self._span
            self._o, self._h, self._l, self._c = bar.open, bar.high, bar.low, bar.close
            self._v = bar.volume
        else:
            if bar.high > self._h:
                self._h = bar.high
            if bar.low < self._l:
                self._l = bar.low
            self._c = bar.close
            self._v += bar.volume
        self._last_close_ts = bar.ts + timedelta(minutes=1)
        return completed, completed_close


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
    funding_paid: Decimal = Decimal("0"),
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
    equity = config.initial_equity + ledger._realized + unrealized - funding_paid
    leverage = Decimal(config.instrument.leverage)
    notional = qty * close
    available = max(Decimal("0"), equity - notional / leverage)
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
    )


def _position_from_lots(ledger: LotLedger) -> tuple[Decimal, Decimal]:
    qty = Decimal("0")
    cost = Decimal("0")
    for lot in ledger.open_lots():
        qty += lot.remaining_qty
        cost += lot.remaining_qty * lot.entry_price
    if qty <= 0:
        return Decimal("0"), Decimal("0")
    return qty, cost / qty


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
    """Build exact StrategyCore + BarAggregator state right at ``trade_start_ts``.

    When ``pre_agg`` is provided (and its timeframe matches ``config.indicators.timeframe_minutes``
    and the warmup start is aligned on a clock bucket), completed N-minute bars before the
    final partial bucket are fed directly without walking 1m bars, producing bit-for-bit
    identical state to the 1m warmup loop.
    """
    tf_min = config.indicators.timeframe_minutes
    strategy = StrategyCore(config)
    agg = BarAggregator(tf_min)

    if not warmup_bars_1m:
        return None

    first_ts = warmup_bars_1m[0].ts
    first_epoch_min = int(first_ts.timestamp() // 60)
    use_pre = (
        pre_agg is not None
        and tf_min > 1
        and pre_agg.minutes == tf_min
        and (first_epoch_min % tf_min == 0)
        and int(trade_start_ts.timestamp() // 60) % tf_min == 0
    )

    if use_pre and pre_agg is not None:
        # Final bucket starting at trade_start_ts - tf_min stays inside agg (not flushed until trade_start_ts)
        last_bucket_start = trade_start_ts - timedelta(minutes=tf_min)
        lo_i = bisect.bisect_left(pre_agg.bar_ts_epoch, first_ts.timestamp())
        hi_i = bisect.bisect_left(pre_agg.bar_ts_epoch, last_bucket_start.timestamp())
        # Verify the pre-aggregated bars actually cover the slice cleanly
        if lo_i < hi_i and pre_agg.bars[lo_i].ts == first_ts:
            for k in range(lo_i, hi_i):
                strategy.on_indicator_bar(pre_agg.bars[k], ts_close=pre_agg.close_ts[k])
            # Feed only the final bucket's 1m bars into agg so agg's pending bucket matches identically
            tail_start_ts = last_bucket_start
            # Find start of final bucket in warmup_bars_1m
            tail_idx = len(warmup_bars_1m)
            while tail_idx > 0 and warmup_bars_1m[tail_idx - 1].ts >= tail_start_ts:
                tail_idx -= 1
            bar_index = tail_idx
            started_at: datetime | None = None
            for b in warmup_bars_1m[tail_idx:]:
                bar_index += 1
                bar_close = b.ts + timedelta(minutes=1)
                comp, comp_close = agg.update(b)
                if comp is not None and comp_close is not None:
                    strategy.on_indicator_bar(comp, ts_close=comp_close)
                if bar_close >= trade_start_ts:
                    started_at = bar_close
                    break
            if started_at is not None:
                strategy.drain_events()
                strategy.fill_rate.reset()
                strategy._last_delta_update_ts = None
                if strategy.last_ref_price is not None:
                    strategy.anchor_price = None
                    strategy._last_anchor_down_ts = None
                    strategy._update_anchor(
                        strategy.last_ref_price,
                        strategy.delta if strategy.delta is not None else Decimal("0"),
                        started_at,
                    )
                return WarmupSnapshot(
                    strategy=strategy,
                    agg=agg,
                    bars_processed=bar_index,
                    started_at=started_at,
                )

    # Fallback: exact 1m warmup walk
    strategy = StrategyCore(config)
    agg = BarAggregator(tf_min)
    bar_index = 0
    for b in warmup_bars_1m:
        bar_index += 1
        bar_close = b.ts + timedelta(minutes=1)
        comp, comp_close = agg.update(b)
        if comp is not None and comp_close is not None:
            strategy.on_indicator_bar(comp, ts_close=comp_close)
        if bar_close >= trade_start_ts:
            strategy.drain_events()
            strategy.fill_rate.reset()
            strategy._last_delta_update_ts = None
            if strategy.last_ref_price is not None:
                strategy.anchor_price = None
                strategy._last_anchor_down_ts = None
                strategy._update_anchor(
                    strategy.last_ref_price,
                    strategy.delta if strategy.delta is not None else Decimal("0"),
                    bar_close,
                )
            return WarmupSnapshot(
                strategy=strategy,
                agg=agg,
                bars_processed=bar_index,
                started_at=bar_close,
            )
    return None


def run_backtest(
    bars_1m: Iterable[Bar],
    config: APGConfig | None = None,
    bt: BacktestConfig | None = None,
    strategy: StrategyCore | None = None,
    warmup_snapshot: WarmupSnapshot | None = None,
) -> ReplayResult:
    """Replay 1m bars through the strategy core and simulate maker fills."""
    config = config or APGConfig()
    bt = bt or BacktestConfig()
    if warmup_snapshot is not None:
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
    last_close: Decimal = Decimal("0")
    tt_gap = tick * max(1, int(bt.trade_through_ticks))
    tt_gap_f = float(tt_gap)
    funding_events = sorted(bt.funding or [], key=lambda x: x[0])
    funding_idx = 0
    peak_eq_f = float(config.initial_equity)
    init_eq_f = float(config.initial_equity)
    mmr_f = float(config.instrument.maintenance_margin_rate)
    leverage_i = int(config.instrument.leverage)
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
        fee = price * qty * maker_fee
        if order.kind is OrderKind.ENTRY:
            fill = Fill(
                ts=ts,
                client_order_id=order.client_order_id,
                side=Side.BUY,
                price=price,
                qty=qty,
                fee=fee,
                kind=OrderKind.ENTRY,
                level=order.level,
                entry_spacing=order.entry_spacing,
                order_id=order.client_order_id,
            )
        else:
            if order.lot_ids and len(order.lot_ids) > 1:
                # 合并止盈单：按 Lot 顺序分配成交数量，逐个 Lot 记账
                remaining = qty
                for lid in order.lot_ids:
                    if remaining <= 0:
                        break
                    lot = ledger.lots.get(lid)
                    if lot is None or lot.remaining_qty <= 0:
                        continue
                    take = min(lot.remaining_qty, remaining)
                    fill = Fill(
                        ts=ts,
                        client_order_id=order.client_order_id,
                        side=Side.SELL,
                        price=price,
                        qty=take,
                        fee=price * take * maker_fee,
                        kind=OrderKind.EXIT,
                        lot_id=lid,
                        order_id=order.client_order_id,
                    )
                    strategy.on_fill(fill)
                    remaining -= take
                order.filled_qty += qty
                if order.remaining <= 0:
                    book.cancel(order.client_order_id)
                return
            fill = Fill(
                ts=ts,
                client_order_id=order.client_order_id,
                side=Side.SELL,
                price=price,
                qty=qty,
                fee=fee,
                kind=OrderKind.EXIT,
                lot_id=order.lot_id,
                order_id=order.client_order_id,
            )
        strategy.on_fill(fill)
        order.filled_qty += qty
        if order.kind is OrderKind.ENTRY:
            book._entries_dirty = True
        if order.remaining <= 0:
            book.cancel(order.client_order_id)

    for bar in bars_1m:
        bar_index += 1
        bar_close = bar.ts + timedelta(minutes=1)

        # ---- warmup phase: indicators only, no trading
        if not trading:
            completed_w, completed_close_w = agg.update(bar)
            if completed_w is not None and completed_close_w is not None:
                strategy.on_indicator_bar(completed_w, ts_close=completed_close_w)
            if bt.trade_start_ts is not None and bar_close >= bt.trade_start_ts:
                trading = True
                # deployment anchor = current reference price; drop warmup events and reset fill-rate state
                strategy.drain_events()
                strategy.fill_rate.reset()
                strategy._last_delta_update_ts = None
                if strategy.last_ref_price is not None:
                    strategy.anchor_price = None
                    strategy._last_anchor_down_ts = None
                    strategy._update_anchor(
                        strategy.last_ref_price,
                        strategy.delta if strategy.delta is not None else Decimal("0"),
                        bar_close,
                    )
                result.started_at = bar_close
            continue

        if result.started_at is None:
            result.started_at = bar.ts
        c = to_decimal(bar.close)
        o_dec: Decimal | None = None
        h_dec: Decimal | None = None
        l_dec: Decimal | None = None
        last_close = c

        # ---- 1. simulate fills against orders resting from previous bars
        newly_opened: set[str] = set()
        filled_levels: set[int] = set()
        sold_lots: set[str] = set()
        had_book_event = False

        def eligible(order: SimOrder) -> bool:
            return order.active_ts is not None and order.active_ts < bar_close

        def buy_leg() -> None:
            nonlocal had_book_event, o_dec, l_dec
            entries = book._entries
            if not entries:
                return
            if gap_fill_at_limit:
                buy_thresh_f = bar.low if fill_mode == "touch" else (bar.low + tt_gap_f)
                can_skip = True
                for o_ in entries.values():
                    if not o_.live or float(o_.price) >= buy_thresh_f - 1e-12:
                        can_skip = False
                        break
                if can_skip:
                    return
            if o_dec is None:
                o_dec = to_decimal(bar.open)
            if l_dec is None:
                l_dec = to_decimal(bar.low)
            o = o_dec
            l = l_dec
            if gap_fill_at_limit:
                can_skip = True
                buy_thresh = l if fill_mode == "touch" else (l + tt_gap)
                for o_ in entries.values():
                    if not o_.live or o_.price >= buy_thresh:
                        can_skip = False
                        break
                if can_skip:
                    return
            vol_rem: Decimal | None = None
            if bt.max_bar_volume_share > 0.0:
                vol_rem = quantize_down(to_decimal(max(0.0, bar.volume * bt.max_bar_volume_share)), step)
            candidates = sorted(
                (o_ for o_ in entries.values() if eligible(o_)),
                key=lambda x: x.price,
                reverse=True,
            )
            for order in candidates:
                if order.client_order_id not in book.orders:
                    continue
                if order.level is not None and order.level in filled_levels:
                    continue
                p = order.price
                first_bar = not order.live
                order.live = True
                if bt.post_only and first_bar and p > o:
                    # GTX 拒单：生效时买价已高于市价，会变成 taker，交易所直接拒绝
                    book.cancel(order.client_order_id)
                    result.orders_rejected += 1
                    had_book_event = True
                    continue
                if not gap_fill_at_limit and o <= p:
                    fill_price = o  # 旧口径：按 open 成交
                elif (fill_mode == "touch" and l <= p) or (fill_mode == "trade_through" and l <= p - tt_gap):
                    fill_price = p
                else:
                    continue
                qty = _fill_slice(order, step, frac)
                if vol_rem is not None:
                    if vol_rem <= 0:
                        break
                    pen_ticks = max(1, int((p - l) / tick)) if p > l else 1
                    pen_scale = min(1.0, pen_ticks / 4.0)
                    cap_q = quantize_down(vol_rem * to_decimal(pen_scale), step)
                    if cap_q <= 0:
                        cap_q = min(vol_rem, step)
                    qty = min(qty, cap_q)
                if qty <= 0:
                    continue
                if vol_rem is not None:
                    vol_rem -= qty
                emit_fill(bar.ts, order, fill_price, qty)
                had_book_event = True
                if order.level is not None:
                    filled_levels.add(order.level)
                # record lots created this bar via ledger order map
                lot_id = ledger._order_to_lot.get(order.client_order_id)
                if lot_id is not None:
                    newly_opened.add(lot_id)

        def sell_leg() -> None:
            nonlocal had_book_event, o_dec, h_dec
            exits = book._exits
            if not exits:
                return
            if gap_fill_at_limit:
                sell_thresh_f = bar.high if fill_mode == "touch" else (bar.high - tt_gap_f)
                can_skip = True
                for o_ in exits.values():
                    if not o_.live or float(o_.price) <= sell_thresh_f + 1e-12:
                        can_skip = False
                        break
                if can_skip:
                    return
            if o_dec is None:
                o_dec = to_decimal(bar.open)
            if h_dec is None:
                h_dec = to_decimal(bar.high)
            o = o_dec
            h = h_dec
            if gap_fill_at_limit:
                can_skip = True
                sell_thresh = h if fill_mode == "touch" else (h - tt_gap)
                for o_ in exits.values():
                    if not o_.live or o_.price <= sell_thresh:
                        can_skip = False
                        break
                if can_skip:
                    return
            vol_rem: Decimal | None = None
            if bt.max_bar_volume_share > 0.0:
                vol_rem = quantize_down(to_decimal(max(0.0, bar.volume * bt.max_bar_volume_share)), step)
            candidates = sorted(
                (o_ for o_ in exits.values() if eligible(o_)),
                key=lambda x: x.price,
            )
            for order in candidates:
                if order.client_order_id not in book.orders:
                    continue
                lids = order.lot_ids if order.lot_ids else ((order.lot_id,) if order.lot_id else ())
                if any(lid in sold_lots or lid in newly_opened for lid in lids):
                    continue
                p = order.price
                first_bar = not order.live
                order.live = True
                if bt.post_only and first_bar and p < o:
                    book.cancel(order.client_order_id)
                    result.orders_rejected += 1
                    had_book_event = True
                    continue
                if not gap_fill_at_limit and o >= p:
                    fill_price = o  # 旧口径：按 open 成交
                elif (fill_mode == "touch" and h >= p) or (fill_mode == "trade_through" and h >= p + tt_gap):
                    fill_price = p
                else:
                    continue
                qty = _fill_slice(order, step, frac)
                if vol_rem is not None:
                    if vol_rem <= 0:
                        break
                    pen_ticks = max(1, int((h - p) / tick)) if h > p else 1
                    pen_scale = min(1.0, pen_ticks / 4.0)
                    cap_q = quantize_down(vol_rem * to_decimal(pen_scale), step)
                    if cap_q <= 0:
                        cap_q = min(vol_rem, step)
                    qty = min(qty, cap_q)
                if qty <= 0:
                    continue
                if vol_rem is not None:
                    vol_rem -= qty
                emit_fill(bar.ts, order, fill_price, qty)
                had_book_event = True
                for lid in lids:
                    sold_lots.add(lid)

        def check_intrabar_low() -> bool:
            """Evaluate intrabar bar.low drawdown and cross/isolated liquidation risk.

            Must run right after ``buy_leg`` (the downward leg to ``bar.low``) so a
            flash crash is evaluated before any upward-leg exit can rescue it.
            Returns True iff ``bt.simulate_liquidation`` triggered account wipeout.
            """
            nonlocal mdd_low_1m_f, min_cross_buf, min_iso_buf, mdd_1m_f, end_exp_f
            if not ledger._open_ids:
                return False
            lv = ledger._version
            if acct_cache[0] == lv:
                qty_d, cost_d, fee_d, avg_d, iso_liq_d = acct_cache[1]
            else:
                qty_d = Decimal("0")
                cost_d = Decimal("0")
                fee_d = Decimal("0")
                lots_map = ledger.lots
                for lot_id in ledger._open_ids:
                    lot = lots_map[lot_id]
                    qty_d += lot.remaining_qty
                    cost_d += lot.remaining_qty * lot.entry_price
                    fee_d += lot.entry_fee
                avg_d = (cost_d / qty_d) if qty_d > 0 else Decimal("0")
                iso_liq_d = (
                    isolated_long_liquidation_price(avg_d, leverage_i, config.instrument.maintenance_margin_rate)
                    if qty_d > 0
                    else None
                )
                acct_cache[0] = lv
                acct_cache[1] = (qty_d, cost_d, fee_d, avg_d, iso_liq_d)

            qty_f = float(qty_d)
            if qty_f <= 0.0:
                return False
            low_f = float(bar.low)
            eq_low_f = (
                init_eq_f
                + float(ledger._realized)
                + (qty_f * low_f - float(cost_d) - float(fee_d))
                - float(result.funding_paid)
            )
            if peak_eq_f > 0.0:
                dd_low = (peak_eq_f - eq_low_f) / peak_eq_f
                if dd_low > mdd_low_1m_f:
                    mdd_low_1m_f = dd_low

            mm_low = qty_f * low_f * mmr_f
            if low_f > 0.0 and mmr_f < 1.0:
                cross_liq_px = (qty_f * low_f - eq_low_f) / (qty_f * (1.0 - mmr_f))
                cross_buf = (low_f - max(0.0, cross_liq_px)) / low_f
                if min_cross_buf is None or cross_buf < min_cross_buf:
                    min_cross_buf = cross_buf
            else:
                cross_liq_px = low_f

            if iso_liq_d is not None and low_f > 0.0:
                iso_liq_f = float(iso_liq_d)
                if iso_liq_f > 0.0:
                    iso_buf = (low_f - iso_liq_f) / low_f
                    if min_iso_buf is None or iso_buf < min_iso_buf:
                        min_iso_buf = iso_buf
                    if low_f <= iso_liq_f and not result.isolated_liq_breached:
                        result.isolated_liq_breached = True
                        result.isolated_liq_first_ts = bar_close

            if bt.simulate_liquidation and eq_low_f <= mm_low:
                result.liquidated = True
                result.liquidated_ts = bar_close
                result.liquidation_price_at_event = max(0.0, cross_liq_px)
                for oid in list(book.orders):
                    book.cancel(oid)
                    result.orders_canceled += 1
                result.events.append(
                    (
                        bar_close,
                        "liquidation",
                        {
                            "bar_low": low_f,
                            "equity_at_low": eq_low_f,
                            "maint_margin": mm_low,
                            "cross_liq_price": max(0.0, cross_liq_px),
                            "position_qty": qty_f,
                        },
                    )
                )
                mdd_1m_f = 1.0
                mdd_low_1m_f = max(mdd_low_1m_f, 1.0)
                end_exp_f = 0.0
                result.ended_at = bar_close
                return True
            return False

        if bar.close >= bar.open:
            buy_leg()
            if check_intrabar_low():
                break
            sell_leg()
        else:
            sell_leg()
            buy_leg()
            if check_intrabar_low():
                break

        # ---- 1b. funding settlement (long pays when rate > 0)
        while funding_idx < len(funding_events) and funding_events[funding_idx][0] <= bar_close:
            f_ts, f_rate = funding_events[funding_idx]
            funding_idx += 1
            if f_ts <= bar.ts:
                # settlement before this bar (e.g. during warmup) -> skip
                continue
            pos_qty, _ = _position_from_lots(ledger)
            if pos_qty > 0:
                result.funding_paid += strategy.on_funding(f_ts, f_rate, c)

        # ---- 2. indicator bar close
        completed, completed_close = agg.update(bar)
        if completed is not None and completed_close is not None:
            strategy.on_indicator_bar(completed, ts_close=completed_close)

        # ---- 3. execution price update (sell-delay state machine)
        strategy.on_price(bar_close, bar.close, high=bar.high, low=bar.low, _price_dec=c)

        # ---- 4. account / risk / intents
        account = _make_account(ledger, config, c, book, result.funding_paid, _cache=acct_cache)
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

        if bt.record_snapshots and (bar_index % max(1, bt.snapshot_interval_bars) == 0):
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
                    open_buy_notional=account.open_buy_notional,
                )
            )
        result.ended_at = bar_close

    result.fills = list(ledger.fills)
    result.lots = ledger.snapshot_rows()
    result.bars_processed = bar_index
    result.trading_bars = t_bars
    result.max_drawdown_1m = mdd_1m_f
    result.max_drawdown_intrabar_low_1m = max(mdd_1m_f, mdd_low_1m_f)
    result.avg_exposure_1m = (exp_sum_f / t_bars) if t_bars > 0 else 0.0
    result.max_exposure_1m = max_exp_f
    result.end_exposure_1m = end_exp_f
    result.min_cross_liq_buffer_pct = min_cross_buf
    result.min_isolated_liq_buffer_pct = min_iso_buf
    if result.liquidated:
        result.final_equity = Decimal("0")
    else:
        result.final_equity = (
            ledger.equity(config.initial_equity, last_close) - result.funding_paid
            if bar_index > 0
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

    Returns True if any order modification was deferred by ``min_modify_interval_sec``.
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
            qty_tol = max(step * tol_steps_dec, keep.qty * tol_qty_frac_dec)
            qty_ok = keep.qty == intent.qty or abs(keep.qty - intent.qty) <= qty_tol
            if price_ok and qty_ok:
                continue
            last_m = book.last_entry_mod_ts.get(lv_key)
            if mod_cd and last_m is not None and (now - last_m) < mod_cd:
                deferred = True
                continue
            book.cancel(keep.client_order_id)
            result.orders_canceled += 1
        book.place(intent, now)
        book.last_entry_mod_ts[lv_key] = now
        result.orders_placed += 1

    # ---- exits keyed by lot_id
    existing_exits: dict[tuple[str, ...], SimOrder] = {}
    for order in book._exits.values():
        key = tuple(order.lot_ids) if order.lot_ids else (order.lot_id or "",)
        existing_exits[key] = order
    desired_keys = {tuple(i.lot_ids) if i.lot_ids else (i.lot_id or "",) for i in desired_exits}
    for key, order in existing_exits.items():
        if key not in desired_keys:
            book.cancel(order.client_order_id)
            result.orders_canceled += 1
    for intent in desired_exits:
        key = tuple(intent.lot_ids) if intent.lot_ids else (intent.lot_id or "",)
        order = existing_exits.get(key)
        if order is not None and order.client_order_id in book.orders:
            exit_px_ok = order.price == intent.price or (
                exit_reprice_pct_dec > 0 and abs(order.price - intent.price) < order.price * exit_reprice_pct_dec
            )
            if exit_px_ok and order.qty == intent.qty:
                continue
            last_xm = book.last_exit_mod_ts.get(key)
            if mod_cd and last_xm is not None and (now - last_xm) < mod_cd:
                deferred = True
                continue
            book.cancel(order.client_order_id)
            result.orders_canceled += 1
        book.place(intent, now)
        book.last_exit_mod_ts[key] = now
        result.orders_placed += 1
    return deferred
