#!/usr/bin/env python3
"""NautilusTrader v1.231.0 live & testnet launcher for APG (Binance USD-M Classic Account)."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from apg.core.config import APGConfig
from apg.store.sqlite import SQLiteStore
from nautilus.state import StateReader


def build_node(
    config_path: Path,
    env_mode: str,
    data_dir: Path,
    *,
    warmup_days: int = 10,
    dry_run: bool = False,
):
    from nautilus_trader.adapters.binance import (
        BINANCE,
        BinanceAccountType,
        BinanceDataClientConfig,
        BinanceExecClientConfig,
        BinanceInstrumentProviderConfig,
        BinanceLiveDataClientFactory,
        BinanceLiveExecClientFactory,
    )
    from nautilus_trader.adapters.binance.common.enums import BinanceEnvironment
    from nautilus_trader.adapters.binance.common.symbol import BinanceSymbol
    from nautilus_trader.adapters.binance.futures.enums import BinanceFuturesMarginType
    from nautilus_trader.config import (
        CacheConfig,
        LiveDataEngineConfig,
        LiveExecEngineConfig,
        LoggingConfig,
        TradingNodeConfig,
    )
    from nautilus_trader.live.node import TradingNode
    from nautilus_trader.model.identifiers import ClientId, InstrumentId, TraderId

    from nautilus.strategy import APGNautilusConfig, APGNautilusStrategy

    if env_mode not in ("testnet", "live"):
        raise ValueError("Expected testnet or live")
    apg_cfg = APGConfig.model_validate_json(config_path.read_text(encoding="utf-8"))
    instrument_id = InstrumentId.from_str(apg_cfg.instrument.symbol)
    # The execution adapter can configure leverage before Strategy.on_start.
    reader = StateReader(data_dir)
    if reader.db_path.exists():
        with SQLiteStore(reader.db_path, readonly=True) as store:
            store.check_owner(env_mode, str(instrument_id), apg_cfg.strategy_id, dry_run=dry_run)
            if store.get_kv("owner") is None:
                previous = reader.read_snapshot() or {}
                if previous.get("env", env_mode) != env_mode or (dry_run and previous):
                    raise RuntimeError("APG data directory was last used in a different environment or mode")
    raw_sym = apg_cfg.instrument.symbol.split(".")[0].replace("-PERP", "")
    binance_sym = BinanceSymbol(raw_sym)

    is_testnet = env_mode == "testnet"
    nt_env = BinanceEnvironment.TESTNET if is_testnet else BinanceEnvironment.LIVE
    api_key = os.getenv("BINANCE_TESTNET_API_KEY" if is_testnet else "BINANCE_API_KEY")
    api_secret = os.getenv("BINANCE_TESTNET_API_SECRET" if is_testnet else "BINANCE_API_SECRET")
    if not api_key or not api_secret:
        missing = "BINANCE_TESTNET_API_KEY/SECRET" if is_testnet else "BINANCE_API_KEY/SECRET"
        raise RuntimeError(f"Missing required environment variables: {missing}")

    margin_type = (
        BinanceFuturesMarginType.ISOLATED
        if apg_cfg.instrument.margin_mode == "isolated"
        else BinanceFuturesMarginType.CROSS
    )

    log_dir = data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    trader_tag = f"APG-{'TESTNET' if is_testnet else 'LIVE'}-001"

    node_config = TradingNodeConfig(
        trader_id=TraderId(trader_tag),
        logging=LoggingConfig(
            log_level="INFO",
            log_level_file="INFO",
            log_directory=str(log_dir),
            log_file_name=f"{apg_cfg.strategy_id}.log",
            log_colors=True,
            use_pyo3=True,
        ),
        data_engine=LiveDataEngineConfig(
            external_clients=[ClientId(BINANCE)],
        ),
        exec_engine=LiveExecEngineConfig(
            reconciliation=True,
            reconciliation_lookback_mins=10080,
            open_check_interval_secs=15.0,
            open_check_open_only=True,
            open_check_lookback_mins=43200,
            graceful_shutdown_on_exception=True,
        ),
        cache=CacheConfig(
            timestamps_as_iso8601=True,
            flush_on_start=False,
        ),
        data_clients={
            BINANCE: BinanceDataClientConfig(
                api_key=api_key,
                api_secret=api_secret,
                account_type=BinanceAccountType.USDT_FUTURES,
                environment=nt_env,
                instrument_provider=BinanceInstrumentProviderConfig(
                    load_ids=frozenset([instrument_id]),
                    query_commission_rates=True,
                ),
            ),
        },
        exec_clients={
            BINANCE: BinanceExecClientConfig(
                api_key=api_key,
                api_secret=api_secret,
                account_type=BinanceAccountType.USDT_FUTURES,
                environment=nt_env,
                instrument_provider=BinanceInstrumentProviderConfig(
                    load_ids=frozenset([instrument_id]),
                    query_commission_rates=True,
                ),
                use_reduce_only=True,
                futures_leverages=None if dry_run else {binance_sym: apg_cfg.instrument.leverage},
                futures_margin_types=None if dry_run else {binance_sym: margin_type},
                max_retries=3,
                retry_delay_initial_ms=500,
                retry_delay_max_ms=5000,
                log_rejected_due_post_only_as_warning=True,
            ),
        },
        timeout_connection=30.0,
        timeout_reconciliation=15.0,
        timeout_portfolio=10.0,
        timeout_disconnection=10.0,
        timeout_post_stop=5.0,
    )

    node = TradingNode(config=node_config)
    strat = APGNautilusStrategy(
        config=APGNautilusConfig(
            config_path=str(config_path.resolve()),
            data_dir=str(data_dir.resolve()),
            env_name=env_mode,
            warmup_days=warmup_days,
            dry_run=dry_run,
            live_account=True,
        )
    )
    node.trader.add_strategy(strat)
    node.add_data_client_factory(BINANCE, BinanceLiveDataClientFactory)
    node.add_exec_client_factory(BINANCE, BinanceLiveExecClientFactory)
    node.build()
    return node


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Run APG on Binance USD-M Futures via NautilusTrader")
    p.add_argument("--config", required=True, help="Path to frozen APG JSON config")
    p.add_argument("--env", choices=["testnet", "live"], default="testnet")
    p.add_argument("--data-dir", required=True, help="Directory for apg.db, state.latest.json, actions.jsonl")
    p.add_argument("--warmup-days", type=int, default=10, help="Historical 5m bar warmup days on startup")
    p.add_argument("--dry-run", action="store_true", help="Connect & run strategy without submitting orders")
    args = p.parse_args(argv)

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        print(f"Config not found: {cfg_path}", file=sys.stderr)
        return 1

    node = build_node(
        cfg_path,
        args.env,
        Path(args.data_dir),
        warmup_days=args.warmup_days,
        dry_run=args.dry_run,
    )
    try:
        node.run()
    finally:
        node.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
