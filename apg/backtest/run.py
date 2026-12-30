"""CLI runner: replay local 1m CSV data for one or more strategy variants."""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from apg.backtest.metrics import buy_and_hold_return, compute_metrics, fifty_fifty_return
from apg.backtest.replay import BARS_PER_DAY_1M, BacktestConfig, load_1m_csv, run_backtest
from apg.backtest.variants import VARIANT_ORDER, make_variant
from apg.core.config import APGConfig


def _parse_date(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)


def _load_bars(data_dir: Path, start: datetime, end: datetime):
    if end <= start:
        raise ValueError("--end must be after --start")
    bars = []
    day = start
    while day < end:
        path = data_dir / f"BTCUSDC-1m-{day:%Y-%m-%d}.csv"
        if not path.is_file():
            raise ValueError(f"Missing daily file: {path.name}")
        daily = list(load_1m_csv(path))
        if len(daily) != BARS_PER_DAY_1M or daily[0].ts != day:
            raise ValueError(f"{path.name}: expected 1440 consecutive UTC minutes starting at {day}")
        bars.extend(daily)
        day += timedelta(days=1)
    return bars


def _load_funding(files: list[Path], start: datetime, end: datetime) -> list[tuple[datetime, Decimal]]:
    rates = {}
    for path in files:
        with path.open(newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                try:
                    ms = int(row.get("calc_time") or row.get("fundingTime") or row["funding_time"])
                    ts = datetime.fromtimestamp(ms // 1000, timezone.utc).replace(second=0)
                    if not start <= ts < end:
                        continue
                    if row.get("symbol") and row["symbol"] != "BTCUSDC":
                        raise ValueError("Expected BTCUSDC")
                    rate = Decimal(row.get("last_funding_rate") or row.get("fundingRate") or row["funding_rate"])
                    hours = int(row.get("funding_interval_hours") or 8)
                    if not rate.is_finite() or not 1 <= hours <= 24 or ts in rates:
                        raise ValueError("Invalid or duplicate funding settlement")
                    rates[ts] = (rate, timedelta(hours=hours))
                except (InvalidOperation, KeyError, ValueError, TypeError, OverflowError, OSError) as exc:
                    raise ValueError(f"{path.name} line {reader.line_num}: {exc}") from exc
    expected = start
    out = []
    for ts, (rate, interval) in sorted(rates.items()):
        if ts != expected:
            raise ValueError(f"Expected funding settlement at {expected}, got {ts}")
        out.append((ts, rate))
        expected = ts + interval
    if expected < end:
        raise ValueError(f"Missing funding settlement at {expected}")
    return out


def _overrides(config: APGConfig, overrides: list[str]) -> APGConfig:
    data = config.model_dump()
    for override in overrides:
        key, sep, raw = override.partition("=")
        section, _, field = key.partition(".")
        if not sep or not raw.strip() or not isinstance(data.get(section), dict) or field not in data[section]:
            raise ValueError(f"Invalid --set {override!r}, expected section.field=value")
        try:
            value = json.loads(raw, parse_float=Decimal)
        except json.JSONDecodeError:
            value = raw  # Unquoted enums and Pydantic boolean spellings.
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"Non-finite --set value for {key}")
        data[section][field] = value
    return APGConfig.model_validate(data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="APG k-line replay backtest")
    parser.add_argument("--data", required=True, help="directory with BTCUSDC-1m-YYYY-MM-DD.csv")
    parser.add_argument("--start", required=True, help="YYYY-MM-DD (inclusive)")
    parser.add_argument("--end", required=True, help="YYYY-MM-DD (exclusive)")
    parser.add_argument("--variants", default=",".join(VARIANT_ORDER))
    parser.add_argument("--fill-mode", default="trade_through", choices=["touch", "trade_through"])
    parser.add_argument("--partial-fill", type=float, default=1.0)
    parser.add_argument("--timeframe", default=None, choices=["1m", "5m", "15m"])
    parser.add_argument("--config", default=None, help="optional JSON config override")
    parser.add_argument(
        "--set",
        action="append",
        default=[],
        metavar="SECTION.FIELD=VALUE",
        help="override a config field after variant construction, e.g. --set sell_delay.max_wait_minutes=30",
    )
    parser.add_argument("--out", required=True, help="output directory")
    parser.add_argument("--snapshot-interval", type=int, default=15)
    parser.add_argument("--no-write", action="store_true")
    parser.add_argument("--max-bar-volume-share", type=float, default=0.0)
    parser.add_argument("--simulate-liquidation", action=argparse.BooleanOptionalAction, default=True)
    funding_options = parser.add_mutually_exclusive_group()
    funding_options.add_argument("--funding", "--funding-csv", type=Path, action="append",
                                 help="Binance funding rate CSV, repeat for multiple months")
    funding_options.add_argument("--no-funding", action="store_true", help="Explicitly exclude funding")
    args = parser.parse_args(argv)

    try:
        start, end = _parse_date(args.start), _parse_date(args.end)
        data_dir = Path(args.data)
        base = APGConfig.model_validate_json(Path(args.config).read_bytes()) if args.config else APGConfig()
        if args.timeframe:
            base.indicators.indicator_timeframe = args.timeframe
        variants = {
            name: _overrides(make_variant(name, base), args.set)
            for name in map(str.strip, args.variants.split(",")) if name
        }
        if not variants:
            raise ValueError("Expected at least one variant")
        if any(cfg.instrument.symbol.split(".")[0].removesuffix("-PERP") != "BTCUSDC" for cfg in variants.values()):
            raise ValueError("The BTCUSDC replay CLI requires a BTCUSDC instrument")
        bars = _load_bars(data_dir, start, end)
        funding = None
        if not args.no_funding:
            months = sorted({bar.ts.strftime("%Y-%m") for bar in bars[::BARS_PER_DAY_1M]})
            paths = args.funding or [data_dir / f"BTCUSDC-fundingRate-{month}.csv" for month in months]
            if args.funding or any(path.exists() for path in paths):
                funding = _load_funding(paths, start, end)
            else:
                print("WARNING: No funding CSV found, results exclude funding.", file=sys.stderr)
        bt = BacktestConfig(
            fill_mode=args.fill_mode, partial_fill_fraction=args.partial_fill,
            snapshot_interval_bars=args.snapshot_interval, max_bar_volume_share=args.max_bar_volume_share,
            simulate_liquidation=args.simulate_liquidation, funding=funding,
        )
    except (ValueError, OSError, csv.Error) as exc:
        parser.error(str(exc))
    print(f"loaded {len(bars)} 1m bars {bars[0].ts.date()} .. {bars[-1].ts.date()}")

    first_close = bars[0].close
    last_close = bars[-1].close
    bh = buy_and_hold_return(first_close, last_close)
    ff = fifty_fifty_return(first_close, last_close)
    print(f"benchmarks: buy&hold {bh:+.2%}  50/50 {ff:+.2%}")

    out_dir = Path(args.out)
    if not args.no_write:
        out_dir.mkdir(parents=True, exist_ok=True)

    summary = {
        "start": start.date().isoformat(),
        "end": end.date().isoformat(),
        "bars_1m": len(bars),
        "first_close": first_close,
        "last_close": last_close,
        "buy_and_hold": bh,
        "fifty_fifty": ff,
        "fill_mode": args.fill_mode,
        "partial_fill": args.partial_fill,
        "timeframe": next(iter(variants.values())).indicators.indicator_timeframe,
        "funding_included": funding is not None,
        "simulate_liquidation": bt.simulate_liquidation,
        "max_bar_volume_share": bt.max_bar_volume_share,
        "variants": {},
    }

    for name, cfg in variants.items():
        res = run_backtest(bars, cfg, bt)
        m = compute_metrics(res).as_dict()
        last = float(res.last_close)
        m["buy_and_hold"] = buy_and_hold_return(first_close, last)
        m["fifty_fifty"] = fifty_fifty_return(first_close, last)
        m["margin_mode"] = cfg.instrument.margin_mode
        m["liquidated_ts"] = res.liquidated_ts.isoformat() if res.liquidated_ts else None
        summary["variants"][name] = m
        print(
            f"{name:16s} pnl={m['net_pnl']:+9.2f} ({m['net_pnl_pct']:+.2%}) "
            f"mdd={m['max_drawdown']:.6%} funding={m['funding_paid']:.6f} liquidated={res.liquidated} fills={m['fills']:5d} "
            f"closed={m['closed_lots']:4d}/{m['total_lots']:4d} "
            f"vol_eff={m['volume_efficiency'] if m['volume_efficiency'] is not None else 0:.6f}"
        )
        if not args.no_write:
            vdir = out_dir / name
            vdir.mkdir(parents=True, exist_ok=True)
            (vdir / "metrics.json").write_text(json.dumps(m, indent=2, default=str))
            (vdir / "config.json").write_text(cfg.model_dump_json(indent=2))
            with (vdir / "equity.csv").open("w", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["ts", "close", "equity", "position_qty", "regime", "risk_state", "delta", "anchor"])
                for s in res.snapshots:
                    w.writerow(
                        [s.ts.isoformat(), s.close, s.equity, s.position_qty, s.regime, s.risk_state, s.delta, s.anchor]
                    )
            with (vdir / "fills.csv").open("w", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["ts", "side", "kind", "price", "qty", "fee", "level", "lot_id",
                            "order_id", "entry_spacing", "client_order_id", "execution_id"])
                for f in res.fills:
                    w.writerow(
                        [
                            f.ts.isoformat(), f.side.value, f.kind.value, f.price, f.qty, f.fee,
                            f.level, f.lot_id, f.order_id or f.client_order_id, f.entry_spacing,
                            f.client_order_id, f"{f.order_id or f.client_order_id}@{f.ts.isoformat()}",
                        ]
                    )
            with (vdir / "lots.csv").open("w", newline="") as fh:
                rows = res.lots
                if rows:
                    w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
                    w.writeheader()
                    for r in rows:
                        w.writerow(r)
            events = {}
            for ts, etype, payload in res.events:
                events[etype] = events.get(etype, 0) + 1
            (vdir / "event_counts.json").write_text(json.dumps(events, indent=2, sort_keys=True))

    if not args.no_write:
        (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
