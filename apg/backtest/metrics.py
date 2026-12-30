"""Account / grid / fill-efficiency metrics (design doc section 15)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from statistics import median

from apg.backtest.replay import ReplayResult
from apg.core.types import OrderKind


@dataclass
class MetricsReport:
    values: dict[str, float | int | None]

    def __getitem__(self, key: str) -> float | int | None:
        return self.values[key]

    def as_dict(self) -> dict[str, float | int | None]:
        return dict(self.values)


def compute_metrics(
    result: ReplayResult,
    stuck_hours: float = 24.0,
    days_per_year: float = 365.0,
) -> MetricsReport:
    initial = float(result.initial_equity)
    final = float(result.final_equity)
    net_pnl = float(result.final_equity - result.initial_equity)
    span_days = (
        (result.ended_at - result.started_at).total_seconds() / 86400.0
        if result.started_at and result.ended_at else 0.0
    )

    # ---------------- account level
    cagr: float | None = None
    if span_days > 0 and initial > 0 and final >= 0:
        try:
            cagr = (final / initial) ** (days_per_year / span_days) - 1.0
        except OverflowError:
            cagr = None

    max_dd = result.max_drawdown_1m
    calmar = (cagr / max_dd) if (cagr is not None and max_dd > 0) else None
    if calmar is not None and not math.isfinite(calmar):
        calmar = None
    daily = [result.initial_equity, *result.daily_closes.values()]
    daily_returns = [
        float((current - prev) / prev)
        for prev, current in zip(daily, daily[1:]) if prev > 0
    ]
    sharpe: float | None = None
    sortino: float | None = None
    if len(daily_returns) >= 2:
        mean_r = sum(daily_returns) / len(daily_returns)
        var = sum((r - mean_r) ** 2 for r in daily_returns) / (len(daily_returns) - 1)
        std = math.sqrt(var)
        if std > 0:
            sharpe = mean_r / std * math.sqrt(days_per_year)
        downside = [r for r in daily_returns if r < 0]
        if downside:
            dvar = sum(r * r for r in downside) / len(downside)
            dstd = math.sqrt(dvar)
            if dstd > 0:
                sortino = mean_r / dstd * math.sqrt(days_per_year)

    avg_exposure = result.avg_exposure_1m
    max_exposure = result.max_exposure_1m
    btc_return = None
    if result.first_close and result.last_close and initial > 0:
        btc_return = btc_denominated_benchmark(initial, final, float(result.first_close), float(result.last_close))

    # The ledger already includes trading fees. Funding and liquidation are
    # account-level adjustments and are reported separately from grid P&L.
    lots = result.lots
    realized_d = sum((Decimal(lot["realized_pnl"]) for lot in lots), Decimal("0"))
    unrealized_d = sum((
        lot["remaining_qty"] * (result.last_close - lot["entry_price"]) - lot["entry_fee"]
        for lot in lots if lot["remaining_qty"] > 0 and result.last_close is not None
    ), Decimal("0"))
    realized, unrealized = float(realized_d), float(unrealized_d)
    net_grid_pnl = float(realized_d + unrealized_d)
    realization: float | None = None
    if realized + abs(min(unrealized, 0.0)) > 0:
        realization = realized / (realized + abs(min(unrealized, 0.0)))

    end_ts = result.ended_at
    holding_hours: list[float] = []
    exit_ts_by_lot: dict[str, datetime] = {}
    for f in result.fills:
        if f.kind is OrderKind.EXIT and f.lot_id is not None:
            exit_ts_by_lot[f.lot_id] = max(f.ts, exit_ts_by_lot.get(f.lot_id, f.ts))
    closed_lots = 0
    stuck_lots = 0
    for l in lots:
        entry_time = l.get("entry_time")
        if isinstance(entry_time, str):
            entry_time = datetime.fromisoformat(entry_time)
        status = str(l.get("status", ""))
        if status == "CLOSED" and l["lot_id"] in exit_ts_by_lot and entry_time is not None:
            holding_hours.append((exit_ts_by_lot[l["lot_id"]] - entry_time).total_seconds() / 3600.0)
        if status == "CLOSED":
            closed_lots += 1
        elif status != "LIQUIDATED" and end_ts is not None and entry_time is not None:
            age_h = (end_ts - entry_time).total_seconds() / 3600.0
            if age_h > stuck_hours:
                stuck_lots += 1
                holding_hours.append(age_h)
    avg_holding = sum(holding_hours) / len(holding_hours) if holding_hours else None
    median_holding = median(holding_hours) if holding_hours else None

    sell_fill_rate = (closed_lots / len(lots)) if lots else None
    grid_stuck_rate = (stuck_lots / len(lots)) if lots else None

    weight = result.config.grid.w_grid_max
    avg_util = avg_exposure / weight if weight > 0 else 0.0
    max_util = max_exposure / weight if weight > 0 else 0.0
    total_notional = float(sum((f.price * f.qty for f in result.fills), Decimal("0")))
    sell_notional = float(sum((f.price * f.qty for f in result.fills if f.kind is OrderKind.EXIT), Decimal("0")))
    avg_inv_notional = float(result.avg_inventory_notional)
    inventory_turnover = (sell_notional / avg_inv_notional) if avg_inv_notional > 0 else None

    # ---------------- fill efficiency
    # Each order can match only once per minute. Aggregated exits produce
    # several allocation rows but count as one execution.
    fill_count = len({(f.order_id or f.client_order_id, f.ts) for f in result.fills})
    fills_per_day = fill_count / span_days if span_days > 0 else None
    notional_per_day = total_notional / span_days if span_days > 0 else None
    profit_per_fill = (net_grid_pnl / fill_count) if fill_count > 0 else None
    profit_per_notional = (net_grid_pnl / total_notional) if total_notional > 0 else None
    filled_orders = {f.client_order_id for f in result.fills if f.client_order_id}
    maker_fill_rate = (
        len(filled_orders) / result.orders_placed if result.orders_placed > 0 else None
    )
    volume_efficiency = profit_per_notional

    values: dict[str, float | int | None] = {
        # account
        "initial_equity": initial,
        "final_equity": final,
        "net_pnl": net_pnl,
        "net_pnl_pct": (net_pnl / initial) if initial > 0 else None,
        "span_days": span_days,
        "cagr": cagr,
        "max_drawdown": max_dd,
        "max_drawdown_1m": max_dd,
        "max_drawdown_intrabar_low_1m": result.max_drawdown_intrabar_low_1m,
        "end_btc_exposure": result.end_exposure_1m,
        "funding_included": result.bt_config.funding is not None,
        "funding_paid": float(result.funding_paid),
        "funding_settlements": result.funding_settlements,
        "simulate_liquidation": result.bt_config.simulate_liquidation,
        "liquidated": result.liquidated,
        "liquidation_loss": float(result.liquidation_loss),
        "liquidation_price_at_event": result.liquidation_price_at_event,
        "isolated_liq_breached": result.isolated_liq_breached,
        "min_isolated_liq_buffer_pct": result.min_isolated_liq_buffer_pct,
        "min_cross_liq_buffer_pct": result.min_cross_liq_buffer_pct,
        "sharpe": sharpe,
        "sortino": sortino,
        "calmar": calmar,
        "avg_btc_exposure": avg_exposure,
        "max_btc_exposure": max_exposure,
        "btc_denominated_return": btc_return,
        # grid
        "realized_grid_pnl": realized,
        "unrealized_grid_pnl": unrealized,
        "net_grid_pnl": net_grid_pnl,
        "avg_lot_holding_hours": avg_holding,
        "median_lot_holding_hours": median_holding,
        "sell_fill_rate": sell_fill_rate,
        "avg_inventory_utilization": avg_util,
        "max_inventory_utilization": max_util,
        "inventory_turnover": inventory_turnover,
        "stuck_lots": stuck_lots,
        "grid_stuck_rate": grid_stuck_rate,
        "realization": realization,
        "total_lots": len(lots),
        "closed_lots": closed_lots,
        # efficiency
        "fills": fill_count,
        "fill_rows": len(result.fills),
        "fills_per_day": fills_per_day,
        "notional_volume": total_notional,
        "notional_volume_per_day": notional_per_day,
        "profit_per_fill": profit_per_fill,
        "profit_per_notional": profit_per_notional,
        "volume_efficiency": volume_efficiency,
        "maker_fill_rate": maker_fill_rate,
        "orders_placed": result.orders_placed,
        "orders_canceled": result.orders_canceled,
        "orders_rejected": result.orders_rejected,
        "trading_bars": result.trading_bars,
        # diagnostics
        "bars_processed": result.bars_processed,
    }
    return MetricsReport(values=values)


# --------------------------------------------------------------------------- benchmarks


def buy_and_hold_return(first_close: float, last_close: float) -> float:
    if first_close <= 0:
        return 0.0
    return last_close / first_close - 1.0


def fifty_fifty_return(first_close: float, last_close: float) -> float:
    """Half USDC + half BTC held from start; no rebalancing."""
    if first_close <= 0:
        return 0.0
    return 0.5 * (last_close / first_close - 1.0)


def btc_denominated_benchmark(
    initial_equity: float, final_equity: float, first_close: float, last_close: float
) -> float:
    """Return of the same strategy measured in BTC terms."""
    if first_close <= 0 or last_close <= 0:
        return 0.0
    btc_initial = initial_equity / first_close
    btc_final = final_equity / last_close
    return (btc_final - btc_initial) / btc_initial if btc_initial > 0 else 0.0
