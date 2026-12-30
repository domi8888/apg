"""Read-only Binance USD-M account and reconciliation endpoints."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any


TESTNET_BASE_URL = "https://demo-fapi.binance.com"
LIVE_BASE_URL = "https://fapi.binance.com"


def _get(
    path: str,
    params: dict,
    env_name: str,
    timeout_sec: float,
    *,
    signed: bool = True,
    method: str = "GET",
) -> Any:
    testnet = env_name == "testnet"
    base = TESTNET_BASE_URL if testnet else LIVE_BASE_URL
    headers = {"User-Agent": "apg-reconcile/1.0"}
    if signed:
        prefix = "BINANCE_TESTNET_" if testnet else "BINANCE_"
        key, secret = os.getenv(prefix + "API_KEY"), os.getenv(prefix + "API_SECRET")
        if not key or not secret:
            raise RuntimeError("Missing Binance account credentials")
        headers["X-MBX-APIKEY"] = key
        params = dict(params, recvWindow=10000, timestamp=int(time.time() * 1000))
    query = urllib.parse.urlencode(params)
    if signed:
        query += "&signature=" + hmac.new(secret.encode(), query.encode(), hashlib.sha256).hexdigest()
    req = urllib.request.Request(f"{base}{path}?{query}", headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        return json.loads(resp.read())


def _binance_error_code(exc: urllib.error.HTTPError) -> int | None:
    try:
        payload = json.loads(exc.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None
    code = payload.get("code") if isinstance(payload, dict) else None
    return int(code) if isinstance(code, int) else None


def _history(path: str, params: dict, start: datetime, env: str, timeout: float, limit: int = 1000):
    """Bound time windows, bisect full pages, never silently truncate at 1000."""
    end_ms = int(time.time() * 1000)
    lo = int(start.timestamp() * 1000)
    if lo > end_ms:
        raise ValueError("History cursor is in the future")
    if lo < end_ms - 89 * 86400000:
        raise ValueError("Unverified history exceeds Binance retention")
    while lo <= end_ms:
        hi = min(end_ms, lo + 7 * 86400000 - 1)
        while True:
            rows = _get(path, dict(params, startTime=lo, endTime=hi, limit=limit), env, timeout)
            if not isinstance(rows, list):
                raise ValueError("Invalid Binance history response")
            if len(rows) < limit:
                yield from rows
                break
            if hi == lo:
                # Time pagination cannot split a millisecond. Continue by trade ID.
                if path != "/fapi/v1/userTrades":
                    raise ValueError("Saturated income timestamp")
                yield from rows
                cursor = int(rows[-1]["id"]) + 1
                while True:
                    page = _get(path, dict(params, fromId=cursor, limit=limit), env, timeout)
                    if not isinstance(page, list):
                        raise ValueError("Invalid trade page")
                    for row in page:
                        if int(row["time"]) == lo:
                            yield row
                    if len(page) < limit or int(page[-1]["time"]) > lo:
                        break
                    if int(page[-1]["id"]) < cursor:
                        raise ValueError("Non-advancing trade cursor")
                    cursor = int(page[-1]["id"]) + 1
                break
            hi = (lo + hi) // 2
        lo = hi + 1


def fetch_user_trades(
    *, symbol: str, env_name: str, start_time: datetime | None = None,
    limit: int = 1000, timeout_sec: float = 10.0,
) -> list[dict[str, Any]]:
    start = start_time or datetime.now(timezone.utc) - timedelta(hours=24)
    out = []
    for item in _history("/fapi/v1/userTrades", {"symbol": symbol}, start, env_name, timeout_sec,
                         max(1, min(1000, int(limit)))):
        ts_ms = int(item["time"])
        out.append({
            "trade_id": str(item["id"]), "order_id": str(item["orderId"]),
            "side": str(item["side"]).upper(), "price": Decimal(str(item["price"])),
            "qty": Decimal(str(item["qty"])), "commission": Decimal(str(item.get("commission", "0"))),
            "commission_asset": str(item.get("commissionAsset", "")).upper(),
            "ts": datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc), "time_ms": ts_ms,
        })
    return sorted(out, key=lambda t: (t["time_ms"], int(t["trade_id"])))


def fetch_funding(symbol: str, env: str, start: datetime) -> list[dict]:
    return list(_history("/fapi/v1/income", {"symbol": symbol, "incomeType": "FUNDING_FEE"}, start, env, 5))


def fee_conversion_price(asset: str, quote: str, ts: datetime, env: str) -> Decimal:
    """Estimate the quote equivalent from the last completed exchange minute before the fee."""
    minute = int(ts.timestamp()) // 60 * 60000 - 60000
    rows = _get("/fapi/v1/klines", {"symbol": asset + quote, "interval": "1m",
                 "startTime": minute, "endTime": minute + 59999, "limit": 1}, env, 5, signed=False)
    if not rows or int(rows[0][0]) != minute:
        raise ValueError("No fee conversion bar")
    price = Decimal(str(rows[0][4]))
    if not price.is_finite() or price <= 0:
        raise ValueError("Invalid fee conversion price")
    return price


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
            margin = {"available_balance": avail, "total_margin_balance": total}
            if "totalMaintMargin" in raw:
                maintenance = Decimal(str(raw["totalMaintMargin"]))
                if not maintenance.is_finite() or maintenance < 0:
                    continue
                margin["maintenance"] = maintenance
            return margin
        except (ValueError, TypeError, InvalidOperation):
            continue
    return None


def query_order(symbol: str, coid: str, env: str) -> dict | None:
    try:
        return _get("/fapi/v1/order", {"symbol": symbol, "origClientOrderId": coid}, env, 5)
    except urllib.error.HTTPError as exc:
        if _binance_error_code(exc) == -2013:
            return None
        raise


def cancel_order_rest(symbol: str, coid: str, env: str) -> dict | None:
    try:
        return _get("/fapi/v1/order", {"symbol": symbol, "origClientOrderId": coid}, env, 5, method="DELETE")
    except urllib.error.HTTPError as exc:
        if _binance_error_code(exc) in (-2011, -2013):
            return None
        raise


def fetch_position_risk(symbol: str, env: str, timeout: float) -> dict[str, Decimal]:
    rows = _get("/fapi/v3/positionRisk", {"symbol": symbol}, env, timeout)
    if not isinstance(rows, list):
        raise ValueError("Invalid position response")
    if not rows:
        return {"venue_qty": Decimal("0")}
    if len(rows) != 1 or rows[0]["symbol"] != symbol or rows[0]["positionSide"] != "BOTH":
        raise ValueError("Expected one-way account")
    row = rows[0]
    values = {
        "venue_qty": Decimal(row["positionAmt"]),
        "venue_liq": Decimal(row["liquidationPrice"]),
        "venue_mark": Decimal(row["markPrice"]),
        "venue_upnl": Decimal(row["unRealizedProfit"]),
        "venue_maintenance": Decimal(row["maintMargin"]),
    }
    if not all(v.is_finite() for v in values.values()) or values["venue_qty"] < 0:
        raise ValueError("Invalid long position")
    return values
