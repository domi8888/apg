"""CLI runner: replay local 1m CSV data for one or more strategy variants."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from apg.backtest.metrics import buy_and_hold_return, compute_metrics, fifty_fifty_return
from apg.backtest.replay import BacktestConfig, load_1m_csv, run_backtest
from apg.backtest.variants import VARIANT_ORDER, make_variant
from apg.core.config import APGConfig


def _parse_date(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)


def _iter_files(data_dir: Path, start: datetime, end: datetime):
    files = sorted(data_dir.glob("BTCUSDC-1m-*.csv"))
    for f in files:
        name = f.stem  # BTCUSDC-1m-YYYY-MM-DD
        try:
            day = _parse_date(name.split("-1m-")[1])
        except (IndexError, ValueError):
            continue
        if start <= day < end:
            yield f


def _load_bars(data_dir: Path, start: datetime, end: datetime):
    bars = []
    for f in _iter_files(data_dir, start, end):
        bars.extend(load_1m_csv(f, start=start, end=end))
    bars.sort(key=lambda b: b.ts)
    return bars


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
    args = parser.parse_args(argv)

    start = _parse_date(args.start)
    end = _parse_date(args.end)
    data_dir = Path(args.data)
    bars = _load_bars(data_dir, start, end)
    if not bars:
        print("no bars found", file=sys.stderr)
        return 1
    print(f"loaded {len(bars)} 1m bars {bars[0].ts.date()} .. {bars[-1].ts.date()}")

    base = APGConfig()
    if args.config:
        data = json.loads(Path(args.config).read_text())
        base = APGConfig.model_validate(data)
    if args.timeframe:
        base.indicators.indicator_timeframe = args.timeframe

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
        "timeframe": base.indicators.indicator_timeframe,
        "variants": {},
    }

    for name in [v.strip() for v in args.variants.split(",") if v.strip()]:
        cfg = make_variant(name, base)
        for override in args.set:
            key, _, raw = override.partition("=")
            section, _, field = key.partition(".")
            if not section or not field:
                raise SystemExit(f"bad --set {override!r}; expected section.field=value")
            target = getattr(cfg, section)
            current = getattr(target, field)
            if isinstance(current, bool):
                value = raw.lower() in ("1", "true", "yes", "on")
            elif isinstance(current, int):
                value = int(raw)
            elif isinstance(current, float):
                value = float(raw)
            else:
                value = json.loads(raw)
            setattr(target, field, value)
        bt = BacktestConfig(
            fill_mode=args.fill_mode,
            partial_fill_fraction=args.partial_fill,
            snapshot_interval_bars=args.snapshot_interval,
        )
        res = run_backtest(bars, cfg, bt)
        m = compute_metrics(res).as_dict()
        m["buy_and_hold"] = bh
        m["fifty_fifty"] = ff
        summary["variants"][name] = m
        print(
            f"{name:16s} pnl={m['net_pnl']:+9.2f} ({m['net_pnl_pct']:+.2%}) "
            f"mdd={m['max_drawdown']:.2%} fills={m['fills']:5d} "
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
                w.writerow(["ts", "side", "kind", "price", "qty", "fee", "level", "lot_id", "order_id", "entry_spacing"])
                for f in res.fills:
                    w.writerow(
                        [
                            f.ts.isoformat(), f.side.value, f.kind.value, f.price, f.qty, f.fee,
                            f.level, f.lot_id, f.order_id or f.client_order_id, f.entry_spacing,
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
