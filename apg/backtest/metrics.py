"""Account / grid / fill-efficiency metrics (design doc section 15)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from apg.backtest.replay import ReplayResult
from apg.core.types import OrderKind


@dataclass
class MetricsReport:
    values: dict[str, float | int | None]

    def __getitem__(self, key: str) -> float | int | None:
        return self.values[key]

    def as_dict(self) -> dict[str, float | int | None]:
        return dict(self.values)


def _daily_equity(result: ReplayResult) -> list[tuple[datetime, float]]:
    by_day: dict[datetime, float] = {}
    for snap in result.snapshots:
        day = snap.ts.replace(hour=0, minute=0, second=0, microsecond=0)
        by_day[day] = float(snap.equity)
    if not by_day:
        return []
    first_ts = result.snapshots[0].ts
    first_day = first_ts.replace(hour=0, minute=0, second=0, microsecond=0)
    series = [(first_day, float(result.initial_equity))]
    for day in sorted(by_day):
        if day == first_day:
            series[0] = (day, by_day[day])
        else:
            series.append((day, by_day[day]))
    return series


def _max_drawdown(equity_curve: list[float]) -> float:
    peak = equity_curve[0] if equity_curve else 0.0
    max_dd = 0.0
    for eq in equity_curve:
        if eq > peak:
            peak = eq
        if peak > 0:
            dd = (peak - eq) / peak
            if dd > max_dd:
                max_dd = dd
    return max_dd


def compute_metrics(
    result: ReplayResult,
    stuck_hours: float = 24.0,
    days_per_year: float = 365.0,
) -> MetricsReport:
    initial = float(result.initial_equity)
    final = float(result.final_equity)
    net_pnl = final - initial
    snaps = result.snapshots

    if snaps:
        start = snaps[0].ts
        end = snaps[-1].ts
        span_days = max((end - start).total_seconds() / 86400.0, 1.0 / 1440.0)
    else:
        span_days = 0.0

    # ---------------- account level
    cagr: float | None = None
    if span_days > 0 and initial > 0 and final > 0:
        cagr = (final / initial) ** (days_per_year / span_days) - 1.0

    equity_curve = [float(s.equity) for s in snaps]
    max_dd = _max_drawdown(equity_curve) if equity_curve else 0.0
    calmar = (cagr / max_dd) if (cagr is not None and max_dd > 0) else None

    daily = _daily_equity(result)
    daily_returns = [
        (daily[i][1] - daily[i - 1][1]) / daily[i - 1][1]
        for i in range(1, len(daily))
        if daily[i - 1][1] > 0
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

    exposure_ratios = [
        float(s.position_qty * s.close / s.equity) if s.equity > 0 else 0.0 for s in snaps
    ]
    avg_exposure = sum(exposure_ratios) / len(exposure_ratios) if exposure_ratios else 0.0
    max_exposure = max(exposure_ratios) if exposure_ratios else 0.0

    btc_return: float | None = None
    if snaps:
        first_close = float(snaps[0].close)
        last_close = float(snaps[-1].close)
        if first_close > 0 and last_close > 0:
            btc_initial = initial / first_close
            btc_final = final / last_close
            if btc_initial > 0:
                btc_return = (btc_final - btc_initial) / btc_initial

    # ---------------- grid level
    lots = result.lots
    realized = sum(float(l.get("realized_pnl", 0)) for l in lots)
    last_close = float(snaps[-1].close) if snaps else 0.0
    unrealized = 0.0
    for l in lots:
        rem = float(l.get("remaining_qty", 0))
        if rem > 0:
            unrealized += rem * last_close - rem * float(l.get("entry_price", 0)) - float(l.get("entry_fee", 0))
    net_grid_pnl = realized + unrealized
    realization: float | None = None
    if realized + abs(min(unrealized, 0.0)) > 0:
        realization = realized / (realized + abs(min(unrealized, 0.0)))

    end_ts = result.ended_at
    holding_hours: list[float] = []
    exit_ts_by_lot: dict[str, datetime] = {}
    for f in result.fills:
        if f.kind is OrderKind.EXIT and f.lot_id is not None:
            exit_ts_by_lot.setdefault(f.lot_id, f.ts)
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
        elif end_ts is not None and entry_time is not None:
            age_h = (end_ts - entry_time).total_seconds() / 3600.0
            if age_h > stuck_hours:
                stuck_lots += 1
                holding_hours.append(age_h)
    avg_holding = sum(holding_hours) / len(holding_hours) if holding_hours else None
    sorted_h = sorted(holding_hours)
    median_holding = (
        sorted_h[len(sorted_h) // 2]
        if sorted_h
        else None
    )

    sell_fill_rate = (closed_lots / len(lots)) if lots else None
    grid_stuck_rate = (stuck_lots / len(lots)) if lots else None

    util_series = []
    for s in snaps:
        if s.equity > 0 and s.close > 0:
            q_max = float(s.equity) * float(result.config.grid.w_grid_max) / float(s.close)
            if q_max > 0:
                util_series.append(float(s.position_qty) / q_max)
    avg_util = sum(util_series) / len(util_series) if util_series else 0.0
    max_util = max(util_series) if util_series else 0.0

    total_notional = sum(float(f.price * f.qty) for f in result.fills)
    sell_notional = sum(float(f.price * f.qty) for f in result.fills if f.kind is OrderKind.EXIT)
    avg_inv_notional = (
        sum(float(s.position_qty * s.close) for s in snaps) / len(snaps) if snaps else 0.0
    )
    inventory_turnover = (sell_notional / avg_inv_notional) if avg_inv_notional > 0 else None

    # ---------------- fill efficiency
    fill_count = len(result.fills)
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
        "fills_per_day": fills_per_day,
        "notional_volume": total_notional,
        "notional_volume_per_day": notional_per_day,
        "profit_per_fill": profit_per_fill,
        "profit_per_notional": profit_per_notional,
        "volume_efficiency": volume_efficiency,
        "maker_fill_rate": maker_fill_rate,
        "orders_placed": result.orders_placed,
        "orders_canceled": result.orders_canceled,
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


def btc_denominated_benchmark(initial_equity: float, first_close: float, last_close: float) -> float:
    """Return of the same strategy measured in BTC terms."""
    if first_close <= 0 or last_close <= 0:
        return 0.0
    btc_initial = initial_equity / first_close
    btc_final = initial_equity / last_close
    return (btc_final - btc_initial) / btc_initial if btc_initial > 0 else 0.0
