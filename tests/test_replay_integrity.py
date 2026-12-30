"""Replay checks on a verified slice of the Binance public USD-M archives.

Source under https://data.binance.vision/data/futures/um/
daily/klines/BTCUSDC/1m/BTCUSDC-1m-2025-01-07.zip (first six fields, 14:45–16:14 UTC)
monthly/fundingRate/BTCUSDC/BTCUSDC-fundingRate-2025-01.zip (January 7)
"""

import csv
import json
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from apg.backtest import run as cli
from apg.backtest.metrics import compute_metrics
from apg.backtest.replay import (
    BacktestConfig, BarAggregator, ReplayResult, _make_account, _OrderBook, _sync_orders,
    build_warmup_snapshot, load_1m_csv, precompute_indicator_bars, run_backtest,
)
from apg.backtest.run import _load_bars, _load_funding, _overrides
from apg.core.config import APGConfig
from apg.core.strategy import OrderIntent, StrategyCore
from apg.core.types import OrderKind, Side

D = Decimal
DAY = datetime(2025, 1, 7, tzinfo=timezone.utc)
CSV = Path(__file__).parent / "fixtures/btcusdc_20250107_1445_1614.csv"
FUNDING = """calc_time,funding_interval_hours,last_funding_rate
1736208000000,8,0.00010000
1736236800000,8,0.00007795
1736265600008,8,0.00010000
"""


@pytest.fixture
def bars():
    return list(load_1m_csv(CSV))


@pytest.fixture
def config():
    example = Path(__file__).parents[1] / "configs/example.json"
    return _overrides(APGConfig.model_validate_json(example.read_bytes()), [
        "indicators.indicator_timeframe=1m", "execution.tp_aggregate_enabled=true",
        "execution.tp_aggregate_tol_pct=0.02", "instrument.maker_fee_rate=0.0001",
        "grid.fixed_qty=0.012", "grid.fixed_delta_pct=0.001", "grid.anchor_policy=fixed",
        "grid.fixed_anchor_price=98100", "execution.latency_sec=0", "execution.fast_move_guard=false",
        "risk.high_risk_vol_percentile=1.01", "risk.warning_vol_percentile=1.01",
    ])


@pytest.mark.parametrize("minutes", [5, 15])
def test_indicator_closes_on_last_minute_including_final_bucket(bars, minutes):
    agg = BarAggregator(minutes)
    for n, minute in enumerate(bars, 1):
        completed, close_ts = agg.update(minute)
        if n % minutes:
            assert completed is close_ts is None
        else:
            assert completed.ts == bars[n - minutes].ts
            assert close_ts == minute.ts + timedelta(minutes=1)
            assert completed.close == minute.close
    assert len(precompute_indicator_bars(bars[1:], minutes).bars) == len(bars) // minutes - 1


@pytest.mark.parametrize("split", [60, 62])
def test_warmup_carries_exact_clock_boundary(bars, config, split):
    config.indicators.indicator_timeframe = "5m"
    start = bars[split].ts
    pre = precompute_indicator_bars(bars, 5)
    snap = build_warmup_snapshot(bars[:split], config, start, pre_agg=pre)
    assert snap.strategy.last_close == D(str(bars[split - split % 5 - 1].close))
    bt = BacktestConfig(trade_start_ts=start)
    full = run_backtest(bars, config, bt)
    cached = run_backtest(bars[split:], config, bt, warmup_snapshot=snap)
    assert full.snapshots == cached.snapshots
    assert full.fills == cached.fills


def test_minute_statistics_independent_of_export_and_reconcile_costs(bars, config, tmp_path):
    path = tmp_path / "funding.csv"
    path.write_text(FUNDING)
    funding = _load_funding([path], DAY, DAY + timedelta(days=1))
    bt = BacktestConfig(funding=funding, partial_fill_fraction=0.5, max_bar_volume_share=0.0002)
    result = run_backtest(bars, config, bt)
    metrics = compute_metrics(result).as_dict()
    assert metrics["max_drawdown"] > 0
    assert metrics["span_days"] == len(bars) / 1440
    assert metrics["avg_btc_exposure"] > 0
    for sparse in (replace(bt, snapshot_interval_bars=17), replace(bt, record_snapshots=False)):
        assert compute_metrics(run_backtest(bars, config, sparse)).as_dict() == metrics

    assert result.funding_settlements == 1
    boundary, rate = funding[-1]
    carried = next(s.position_qty for s in result.snapshots if s.ts == boundary)
    opening = next(b.open for b in bars if b.ts == boundary)
    assert result.funding_paid == carried * D(str(opening)) * rate > 0
    assert metrics["net_pnl"] == pytest.approx(metrics["net_grid_pnl"] - metrics["funding_paid"])
    assert result.final_equity == result.snapshots[-1].equity

    executions = set()
    exits = defaultdict(list)
    for fill in result.fills:
        assert fill.client_order_id and fill.order_id and fill.lot_id
        executions.add((fill.order_id, fill.ts))
        if fill.side == Side.SELL:
            exits[fill.lot_id].append(fill.ts)
    assert metrics["fills"] == len(executions) < metrics["fill_rows"]
    assert metrics["maker_fill_rate"] == len({x[0] for x in executions}) / result.orders_placed
    closed = [lot for lot in result.lots if lot["status"] == "CLOSED"]
    assert any(len(exits[lot["lot_id"]]) > 1 for lot in closed)
    duration = sum((max(exits[lot["lot_id"]]) - lot["entry_time"]).total_seconds() for lot in closed)
    assert metrics["avg_lot_holding_hours"] == pytest.approx(duration / 3600 / len(closed))


def test_volume_budget_shared_by_both_legs(bars, config):
    result = run_backtest(bars, config, BacktestConfig(partial_fill_fraction=0.5, max_bar_volume_share=0.0001))
    by_minute = defaultdict(list)
    for fill in result.fills:
        by_minute[fill.ts].append(fill)
    assert any(len({f.side for f in group}) == 2 for group in by_minute.values())
    for bar in bars:
        assert sum(f.qty for f in by_minute[bar.ts]) <= D(str(bar.volume)) * D("0.0001")


def test_pending_margin_partial_remainders_and_cancellation(config):
    strategy = StrategyCore(config)
    book = _OrderBook(1)
    result = ReplayResult(config, BacktestConfig(), config.initial_equity, config.initial_equity)
    buy = OrderIntent(OrderKind.ENTRY, Side.BUY, D("98000"), D("0.010"), level=1)
    sell = OrderIntent(OrderKind.EXIT, Side.SELL, D("98500"), D("0.010"), lot_id="L1")
    entry, exit_order = book.place(buy, DAY), book.place(sell, DAY)
    entry.filled_qty = exit_order.filled_qty = D("0.004")
    account = _make_account(strategy.ledger, config, buy.price, book)
    assert account.available_margin == config.initial_equity - D("588") / config.instrument.leverage
    changed = [replace(buy, price=D("97700")), replace(sell, price=D("98700"), qty=D("0.006"))]
    _sync_orders(book, changed, DAY, config, strategy, result)
    assert book.entry_orders() == [entry] and book.exit_orders() == [exit_order]
    assert not result.orders_canceled and not result.orders_placed
    _sync_orders(book, [], DAY, config, strategy, result)
    assert not book.orders
    assert _make_account(strategy.ledger, config, buy.price, book).available_margin == config.initial_equity


def test_input_rejects_missing_duplicate_and_damaged_data(tmp_path, bars):
    path = tmp_path / "BTCUSDC-1m-2025-01-07.csv"
    with pytest.raises(ValueError, match="Missing daily"):
        _load_bars(tmp_path, DAY, DAY + timedelta(days=1))
    path.write_text(CSV.read_text())
    with pytest.raises(ValueError, match="1440"):
        _load_bars(tmp_path, DAY, DAY + timedelta(days=1))
    lines = CSV.read_text().splitlines()
    for rows in ([lines[1], lines[1]], [lines[1], lines[3]], [lines[2], lines[1]], [lines[1].split(",")[0]]):
        path.write_text("\n".join([lines[0], *rows]))
        with pytest.raises(ValueError, match="line"):
            list(load_1m_csv(path))
    with pytest.raises(ValueError, match="Expected 1m"):
        run_backtest(bars[:5] + bars[6:])
    for data in [FUNDING + FUNDING.splitlines()[-1], FUNDING.rsplit("\n", 2)[0]]:
        path.write_text(data)
        with pytest.raises(ValueError, match="funding"):
            _load_funding([path], DAY, DAY + timedelta(days=1))


def test_cli_overrides_revalidate_nested_and_cross_field_constraints(config):
    assert config.instrument.maker_fee_rate == D("0.0001")
    assert config.grid.fixed_qty == D("0.012")
    assert config.execution.fast_move_guard is False
    for opt in ("grid.typo=1", "instrument.leverage=0", "execution.fast_move_guard=oops",
                "risk.warning_inventory_utilization=2", "instrument.step_size=0", "grid.k_atr"):
        with pytest.raises(ValueError):
            _overrides(config, [opt])


def test_cli_exports_identifiable_executions_and_flags_funding(bars, config, tmp_path, monkeypatch, capsys):
    # The separate input checks above cover the full-day file requirement.
    monkeypatch.setattr(cli, "_load_bars", lambda *_: bars)
    config_path = tmp_path / "base.json"
    config_path.write_text(config.model_dump_json())
    out = tmp_path / "out"
    args = [
        "--data", str(tmp_path), "--start", "2025-01-07", "--end", "2025-01-08",
        "--variants", "apg_full", "--config", str(config_path), "--out", str(out),
        "--set", "instrument.maker_fee_rate=0.00015", "--partial-fill", "0.5",
    ]
    assert cli.main(args) == 0
    assert "exclude funding" in capsys.readouterr().err
    variant = out / "apg_full"
    assert not json.loads((variant / "metrics.json").read_text())["funding_included"]
    (tmp_path / "BTCUSDC-fundingRate-2025-01.csv").write_text(FUNDING)
    assert cli.main(args) == 0
    metrics = json.loads((variant / "metrics.json").read_text())
    assert metrics["funding_included"] and metrics["funding_settlements"] == 1
    assert metrics["simulate_liquidation"]
    with (variant / "fills.csv").open() as fh:
        rows = list(csv.DictReader(fh))
    assert rows and all(row["order_id"] and row["client_order_id"] and row["lot_id"] for row in rows)
    assert len({row["execution_id"] for row in rows}) == metrics["fills"]
    for row in rows:
        assert D(row["fee"]) == D(row["price"]) * D(row["qty"]) * D("0.00015")


def test_btc_denominated_benchmark_uses_final_equity():
    from apg.backtest.metrics import btc_denominated_benchmark

    # Initial 1000 @ BTC 100 (10 BTC), final 1100 @ BTC 120 (9.1667 BTC) -> -8.3333%
    assert btc_denominated_benchmark(1000.0, 1100.0, 100.0, 120.0) == pytest.approx((1100.0 / 120.0) / 10.0 - 1.0)
    # Changing final equity must change BTC-denominated return
    assert btc_denominated_benchmark(1000.0, 900.0, 100.0, 120.0) == pytest.approx((900.0 / 120.0) / 10.0 - 1.0)
