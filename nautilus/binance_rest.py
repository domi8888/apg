"""Minimal stdlib Binance USD-M Futures REST helper for authoritative offline fill reconciliation.

Used only on startup when local SQLite open lots disagree with Binance live position
and NautilusTrader's reconciliation skipped the symbol (e.g. because position & open
orders are now both 0 after an offline TP fill).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any


TESTNET_BASE_URL = "https://demo-fapi.binance.com"
LIVE_BASE_URL = "https://fapi.binance.com"


def fetch_user_trades(
    *,
    symbol: str,
    env_name: str,
    start_time: datetime | None = None,
    limit: int = 1000,
    timeout_sec: float = 10.0,
) -> list[dict[str, Any]]:
    """Query Binance USD-M Futures `GET /fapi/v1/userTrades` using env credentials.

    Returns normalized trade dicts sorted ascending by `(time_ms, trade_id)`:
    `{trade_id, order_id, side, price, qty, commission, commission_asset, ts}`.
    Returns `[]` if credentials are not set (e.g. offline unit tests/backtests).
    """
    is_testnet = env_name == "testnet"
    api_key = os.getenv("BINANCE_TESTNET_API_KEY" if is_testnet else "BINANCE_API_KEY")
    api_secret = os.getenv("BINANCE_TESTNET_API_SECRET" if is_testnet else "BINANCE_API_SECRET")
    if not api_key or not api_secret:
        return []

    base_url = TESTNET_BASE_URL if is_testnet else LIVE_BASE_URL
    now = datetime.now(timezone.utc)
    # Binance /fapi/v1/userTrades allows at most 7-day startTime window
    max_lookback = now - timedelta(days=6, hours=23)
    if start_time is not None:
        eff_start = max(start_time, max_lookback)
    else:
        eff_start = now - timedelta(hours=24)

    params: dict[str, Any] = {
        "symbol": symbol,
        "startTime": int(eff_start.timestamp() * 1000),
        "limit": max(1, min(1000, int(limit))),
        "recvWindow": 10000,
        "timestamp": int(time.time() * 1000),
    }
    query = urllib.parse.urlencode(params)
    sig = hmac.new(api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()
    url = f"{base_url}/fapi/v1/userTrades?{query}&signature={sig}"

    req = urllib.request.Request(
        url,
        headers={
            "X-MBX-APIKEY": api_key,
            "User-Agent": "apg-reconcile/1.0",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        raw = json.loads(resp.read().decode("utf-8"))

    if not isinstance(raw, list):
        return []

    out: list[dict[str, Any]] = []
    for item in raw:
        try:
            ts_ms = int(item["time"])
            out.append(
                {
                    "trade_id": str(item["id"]),
                    "order_id": str(item["orderId"]),
                    "side": str(item["side"]).upper(),
                    "price": Decimal(str(item["price"])),
                    "qty": Decimal(str(item["qty"])),
                    "commission": Decimal(str(item.get("commission", "0"))),
                    "commission_asset": str(item.get("commissionAsset", "")).upper(),
                    "ts": datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc),
                    "time_ms": ts_ms,
                }
            )
        except (KeyError, ValueError, TypeError):
            continue
    out.sort(key=lambda t: (t["time_ms"], int(t["trade_id"]) if t["trade_id"].isdigit() else 0))
    return out

def fetch_account_margin(
    *,
    env_name: str,
    timeout_sec: float = 10.0,
    poster: Any = None,
) -> dict[str, Decimal] | None:
    """Query Binance USD-M Futures `GET /fapi/v3/account` for total margin / available margin.

    Multi-Assets Mode 下单一资产（如 USDC）余额可能为负，但账户整体仍有 BTC/BNB 等抵押品；
    top-level `availableBalance` / `totalMarginBalance` 才是账户级可用保证金与总保证金。
    失败或无凭证时返回 None，由调用方回退到原有 Nautilus 余额。
    """
    is_testnet = env_name == "testnet"
    api_key = os.getenv("BINANCE_TESTNET_API_KEY" if is_testnet else "BINANCE_API_KEY")
    api_secret = os.getenv("BINANCE_TESTNET_API_SECRET" if is_testnet else "BINANCE_API_SECRET")
    if not api_key or not api_secret:
        return None
    base_url = TESTNET_BASE_URL if is_testnet else LIVE_BASE_URL
    opener = poster or urllib.request.urlopen
    for path in ("/fapi/v3/account", "/fapi/v2/account"):
        params: dict[str, Any] = {
            "recvWindow": 10000,
            "timestamp": int(time.time() * 1000),
        }
        query = urllib.parse.urlencode(params)
        sig = hmac.new(api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()
        url = f"{base_url}{path}?{query}&signature={sig}"
        req = urllib.request.Request(
            url,
            headers={"X-MBX-APIKEY": api_key, "User-Agent": "apg-account/1.0"},
            method="GET",
        )
        try:
            with opener(req, timeout=timeout_sec) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(raw, dict):
            continue
        try:
            total_raw = raw.get("totalMarginBalance", raw.get("totalWalletBalance"))
            avail_raw = raw.get("availableBalance")
            if avail_raw is None and total_raw is not None:
                initial_raw = raw.get("totalInitialMargin", "0")
                avail_raw = Decimal(str(total_raw)) - Decimal(str(initial_raw))
            if avail_raw is None:
                continue
            total = Decimal(str(total_raw)) if total_raw is not None else Decimal(str(avail_raw))
            avail = Decimal(str(avail_raw))
            if not (total.is_finite() and avail.is_finite()):
                continue
            return {"available_balance": avail, "total_margin_balance": total}
        except (ValueError, TypeError, InvalidOperation):
            continue
    return None

