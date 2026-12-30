"""SQLite persistence for strategy and execution state."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable

from apg.core.lots import Lot

SCHEMA = """
CREATE TABLE IF NOT EXISTS strategy_config (
    strategy_id TEXT PRIMARY KEY,
    updated_at TEXT NOT NULL,
    config_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS market_data (
    ts TEXT NOT NULL,
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    open TEXT, high TEXT, low TEXT, close TEXT, volume TEXT,
    atr TEXT, ewma_sigma TEXT, vol_pct TEXT, regime TEXT, reference_price TEXT,
    PRIMARY KEY (ts, symbol, timeframe)
);
CREATE TABLE IF NOT EXISTS orders (
    client_order_id TEXT PRIMARY KEY,
    strategy_id TEXT,
    symbol TEXT,
    order_id TEXT,
    lot_id TEXT,
    grid_level INTEGER,
    side TEXT NOT NULL,
    kind TEXT,
    order_type TEXT,
    price TEXT,
    quantity TEXT,
    filled_quantity TEXT,
    status TEXT,
    created_at TEXT,
    updated_at TEXT,
    entry_spacing TEXT
);
CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    client_order_id TEXT,
    order_id TEXT,
    side TEXT NOT NULL,
    price TEXT NOT NULL,
    qty TEXT NOT NULL,
    fee TEXT NOT NULL,
    kind TEXT,
    level INTEGER,
    lot_id TEXT,
    entry_spacing TEXT,
    trade_id TEXT
);
CREATE TABLE IF NOT EXISTS cash_adjustments (
    ref TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    asset TEXT NOT NULL,
    cost TEXT NOT NULL,
    quote_cost TEXT
);
CREATE TABLE IF NOT EXISTS lots (
    lot_id TEXT PRIMARY KEY,
    entry_order_id TEXT,
    entry_time TEXT,
    entry_price TEXT,
    entry_spacing TEXT,
    original_qty TEXT,
    remaining_qty TEXT,
    entry_fee TEXT,
    target_profit_rate TEXT,
    target_profit_amount TEXT,
    target_price TEXT,
    exit_qty TEXT,
    realized_pnl TEXT,
    status TEXT,
    level INTEGER,
    tp_state TEXT,
    sell_price TEXT,
    high_water TEXT,
    wait_started_ts TEXT,
    entry_notional TEXT,
    is_runner INTEGER DEFAULT 0,
    anchor_epoch INTEGER DEFAULT 0,
    is_detached INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS core_position (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    qty TEXT NOT NULL,
    avg_entry_price TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS account_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    equity TEXT,
    available_margin TEXT,
    position_qty TEXT,
    avg_entry_price TEXT,
    mark_price TEXT,
    liquidation_price TEXT,
    open_buy_qty TEXT,
    open_buy_notional TEXT,
    unrealized_pnl TEXT,
    realized_pnl TEXT,
    risk_state TEXT
);
CREATE TABLE IF NOT EXISTS strategy_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT
);
CREATE TABLE IF NOT EXISTS fill_rate_state (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    f_target TEXT,
    f_actual TEXT,
    eta TEXT,
    c_min TEXT,
    c_max TEXT,
    factor_before TEXT,
    factor_after TEXT,
    spacing_before TEXT,
    spacing_after TEXT,
    window_fills INTEGER,
    reason TEXT
);
CREATE TABLE IF NOT EXISTS vip_volume (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    notional TEXT,
    fee TEXT,
    tier TEXT,
    volume_30d TEXT,
    note TEXT
);
"""

TABLES = [
    "strategy_config",
    "market_data",
    "orders",
    "fills",
    "lots",
    "cash_adjustments",
    "core_position",
    "account_snapshots",
    "strategy_events",
    "fill_rate_state",
    "vip_volume",
]


def _iso(ts: datetime | None) -> str | None:
    return ts.isoformat() if ts is not None else None


def _dec_str(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


class SQLiteStore:
    def __init__(self, path: str | Path, *, readonly: bool = False) -> None:
        self.path = str(path)
        self.readonly = readonly
        if readonly:
            uri = f"file:{Path(self.path).resolve()}?mode=ro"
            self.conn = sqlite3.connect(uri, uri=True, timeout=5.0)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA busy_timeout=5000;")
        else:
            if self.path != ":memory:":
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(self.path, timeout=5.0)
            self.conn.row_factory = sqlite3.Row
            if self.path != ":memory:":
                self.conn.execute("PRAGMA journal_mode=WAL;")
                self.conn.execute("PRAGMA synchronous=NORMAL;")
            self.conn.execute("PRAGMA busy_timeout=5000;")
            self.conn.executescript(SCHEMA)
            self._migrate()
            self.conn.commit()

    def _migrate(self) -> None:
        fill_cols = {
            r["name"] for r in self.conn.execute("PRAGMA table_info(fills)").fetchall()
        }
        if "trade_id" not in fill_cols:
            self.conn.execute("ALTER TABLE fills ADD COLUMN trade_id TEXT")
        self.conn.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_fills_idempotent
            ON fills(client_order_id, trade_id, lot_id)
            WHERE trade_id IS NOT NULL"""
        )
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_fills_trade ON fills(trade_id)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_fills_order ON fills(order_id)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_fills_ts ON fills(ts)")
        lot_cols = {
            r["name"] for r in self.conn.execute("PRAGMA table_info(lots)").fetchall()
        }
        if "is_runner" not in lot_cols:
            self.conn.execute("ALTER TABLE lots ADD COLUMN is_runner INTEGER DEFAULT 0")
        if "anchor_epoch" not in lot_cols:
            self.conn.execute("ALTER TABLE lots ADD COLUMN anchor_epoch INTEGER DEFAULT 0")
        if "is_detached" not in lot_cols:
            self.conn.execute("ALTER TABLE lots ADD COLUMN is_detached INTEGER DEFAULT 0")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "SQLiteStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def table_names(self) -> list[str]:
        rows = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return sorted(r["name"] for r in rows)

    # ------------------------------------------------------------------ config & runtime KV
    def check_owner(self, env: str, symbol: str, strategy_id: str, *, dry_run: bool = False) -> str:
        """Validate the directory before connecting, including orders from older databases."""
        mode = f"{env}:dry_run" if dry_run else env
        identity = f"{mode}|{symbol}|{strategy_id}"
        saved = self.load_config("__kv__:owner")
        mismatch = self.conn.execute(
            "SELECT 1 FROM orders WHERE symbol IS NOT ? OR strategy_id IS NOT ? LIMIT 1",
            (symbol, strategy_id),
        ).fetchone()
        legacy_populated = (
            saved is None
            and dry_run
            and (
                self.conn.execute("SELECT 1 FROM orders LIMIT 1").fetchone() is not None
                or self.conn.execute("SELECT 1 FROM lots LIMIT 1").fetchone() is not None
            )
        )
        if mismatch or legacy_populated or (saved is not None and saved != {"value": identity}):
            raise RuntimeError("APG data directory belongs to a different strategy, environment, mode or symbol")
        return identity

    def save_config(self, strategy_id: str, config: dict, updated_at: datetime | None = None) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO strategy_config(strategy_id, updated_at, config_json) VALUES (?,?,?)",
            (strategy_id, _iso(updated_at or datetime.now(timezone.utc)), json.dumps(config, default=str, ensure_ascii=False)),
        )
        self.conn.commit()

    def set_kv(self, key: str, value: str, updated_at: datetime | None = None) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO strategy_config(strategy_id, updated_at, config_json) VALUES (?,?,?)",
            (f"__kv__:{key}", _iso(updated_at or datetime.now(timezone.utc)), json.dumps({"value": value}, ensure_ascii=False)),
        )

    def get_kv(self, key: str) -> str | None:
        row = self.conn.execute(
            "SELECT config_json FROM strategy_config WHERE strategy_id=?",
            (f"__kv__:{key}",),
        ).fetchone()
        if not row:
            return None
        try:
            data = json.loads(row["config_json"])
            return str(data["value"]) if isinstance(data, dict) and "value" in data else None
        except (json.JSONDecodeError, TypeError):
            return None

    def load_config(self, strategy_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT config_json FROM strategy_config WHERE strategy_id=?", (strategy_id,)
        ).fetchone()
        return json.loads(row["config_json"]) if row else None

    # ------------------------------------------------------------------ market data
    def insert_market_data(
        self,
        ts: datetime,
        symbol: str,
        timeframe: str,
        open: float,
        high: float,
        low: float,
        close: float,
        volume: float = 0.0,
        atr: float | None = None,
        ewma_sigma: float | None = None,
        vol_pct: float | None = None,
        regime: str | None = None,
        reference_price: float | None = None,
    ) -> None:
        self.conn.execute(
            """INSERT OR REPLACE INTO market_data
            (ts, symbol, timeframe, open, high, low, close, volume, atr, ewma_sigma, vol_pct, regime, reference_price)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                _iso(ts), symbol, timeframe, str(open), str(high), str(low), str(close), str(volume),
                _dec_str(atr), _dec_str(ewma_sigma), _dec_str(vol_pct), regime, _dec_str(reference_price),
            ),
        )

    # ------------------------------------------------------------------ orders
    def upsert_order(self, order: dict) -> None:
        cols = [
            "client_order_id", "strategy_id", "symbol", "order_id", "lot_id", "grid_level",
            "side", "kind", "order_type", "price", "quantity", "filled_quantity", "status",
            "created_at", "updated_at", "entry_spacing",
        ]
        values = []
        for c in cols:
            v = order.get(c)
            if isinstance(v, datetime):
                v = _iso(v)
            elif isinstance(v, Decimal):
                v = str(v)
            values.append(v)
        placeholders = ",".join("?" for _ in cols)
        self.conn.execute(
            f"INSERT OR REPLACE INTO orders({','.join(cols)}) VALUES ({placeholders})",
            values,
        )

    def commit(self) -> None:
        self.conn.commit()

    def load_orders(self, statuses: Iterable[str] | None = None) -> list[dict]:
        if statuses is None:
            rows = self.conn.execute("SELECT * FROM orders ORDER BY created_at").fetchall()
        else:
            statuses = list(statuses)
            q = ",".join("?" for _ in statuses)
            rows = self.conn.execute(f"SELECT * FROM orders WHERE status IN ({q})", statuses).fetchall()
        return [dict(r) for r in rows]

    def update_order_status(
        self,
        client_order_id: str,
        status: str,
        *,
        order_id: str | None = None,
        filled_quantity: Decimal | None = None,
        updated_at: datetime | None = None,
    ) -> None:
        sets = ["status = ?", "updated_at = ?"]
        params: list[Any] = [status, _iso(updated_at or datetime.now(timezone.utc))]
        if order_id is not None:
            sets.append("order_id = ?")
            params.append(order_id)
        if filled_quantity is not None:
            sets.append("filled_quantity = ?")
            params.append(str(filled_quantity))
        params.append(client_order_id)
        self.conn.execute(
            f"UPDATE orders SET {', '.join(sets)} WHERE client_order_id = ?",
            params,
        )

    # ------------------------------------------------------------------ fills
    def insert_fill(
        self,
        ts: datetime,
        side: str,
        price: Decimal,
        qty: Decimal,
        fee: Decimal = Decimal("0"),
        client_order_id: str | None = None,
        order_id: str | None = None,
        kind: str | None = None,
        level: int | None = None,
        lot_id: str | None = None,
        entry_spacing: Decimal | None = None,
        trade_id: str | None = None,
    ) -> None:
        verb = "INSERT OR IGNORE" if trade_id is not None else "INSERT"
        self.conn.execute(
            f"""{verb} INTO fills(ts, client_order_id, order_id, side, price, qty, fee, kind, level, lot_id, entry_spacing, trade_id)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                _iso(ts), client_order_id, order_id, side, str(price), str(qty), str(fee),
                kind, level, lot_id, _dec_str(entry_spacing), trade_id,
            ),
        )

    def fill_count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) AS c FROM fills").fetchone()["c"])

    def has_fill_for_client_order(self, client_order_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM fills WHERE client_order_id = ? LIMIT 1",
            (client_order_id,),
        ).fetchone()
        return row is not None

    def has_fill_trade(self, client_order_id: str, trade_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM fills WHERE client_order_id = ? AND trade_id = ? LIMIT 1",
            (client_order_id, trade_id),
        ).fetchone()
        return row is not None

    def has_fill_trade_id(self, trade_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM fills WHERE trade_id = ? LIMIT 1",
            (trade_id,),
        ).fetchone()
        return row is not None

    def sum_filled_qty_for_client_order(self, client_order_id: str) -> Decimal:
        rows = self.conn.execute(
            "SELECT qty FROM fills WHERE client_order_id = ?",
            (client_order_id,),
        ).fetchall()
        return sum((Decimal(str(r["qty"])) for r in rows), Decimal("0"))

    def sum_filled_qty_for_order_id(self, order_id: str) -> Decimal:
        rows = self.conn.execute(
            "SELECT qty FROM fills WHERE order_id = ?",
            (order_id,),
        ).fetchall()
        return sum((Decimal(str(r["qty"])) for r in rows), Decimal("0"))

    def legacy_filled_qty(self, order_id: str, start: datetime | None = None) -> Decimal:
        rows = self.conn.execute(
            """SELECT qty FROM fills WHERE order_id=? AND ts>=? AND
               (trade_id IS NULL OR trade_id LIKE 'offline:%')""", (order_id, _iso(start) or ""),
        )
        return sum((Decimal(r["qty"]) for r in rows), Decimal("0"))

    def fill_window(self, start: datetime) -> list[tuple[datetime, str]]:
        rows = self.conn.execute(
            "SELECT ts,side FROM fills WHERE ts>=? ORDER BY ts,id", (_iso(start),)
        )
        return [(datetime.fromisoformat(r["ts"]), r["side"]) for r in rows]

    def lot_balances_at(self, ts: datetime) -> dict[str, Decimal]:
        balances: dict[str, Decimal] = {}
        for row in self.conn.execute("SELECT lot_id, side, qty FROM fills WHERE ts<=?", (_iso(ts),)):
            lid = row["lot_id"]
            qty = Decimal(row["qty"])
            balances[lid] = balances.get(lid, Decimal("0")) + (qty if row["side"] == "BUY" else -qty)
        return {lid: qty for lid, qty in balances.items() if qty > 0}

    def add_cost(self, ref: str, ts: datetime, asset: str, cost: Decimal, quote_cost: Decimal | None) -> bool:
        return self.conn.execute(
            "INSERT OR IGNORE INTO cash_adjustments VALUES(?,?,?,?,?)",
            (ref, _iso(ts), asset, str(cost), _dec_str(quote_cost)),
        ).rowcount == 1

    def pending_costs(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM cash_adjustments WHERE quote_cost IS NULL")]

    def price_cost(self, ref: str, quote_cost: Decimal) -> bool:
        return self.conn.execute(
            "UPDATE cash_adjustments SET quote_cost=? WHERE ref=? AND quote_cost IS NULL",
            (str(quote_cost), ref),
        ).rowcount == 1

    def total_costs(self) -> Decimal:
        rows = self.conn.execute("SELECT quote_cost FROM cash_adjustments WHERE quote_cost IS NOT NULL")
        return sum((Decimal(r[0]) for r in rows), Decimal("0"))

    def latest_fill_ts(self) -> datetime | None:
        row = self.conn.execute("SELECT MAX(ts) AS max_ts FROM fills").fetchone()
        if not row or not row["max_ts"]:
            return None
        try:
            return datetime.fromisoformat(str(row["max_ts"]).replace("Z", "+00:00"))
        except ValueError:
            return None

    # ------------------------------------------------------------------ lots
    def upsert_lot(self, lot: Lot) -> None:
        row = lot.to_row()
        cols = [
            "lot_id", "entry_order_id", "entry_time", "entry_price", "entry_spacing",
            "original_qty", "remaining_qty", "entry_fee", "target_profit_rate",
            "target_profit_amount", "target_price", "exit_qty", "realized_pnl", "status",
            "level", "tp_state", "sell_price", "high_water", "wait_started_ts", "entry_notional",
            "is_runner", "anchor_epoch", "is_detached",
        ]
        values = []
        for c in cols:
            v = row.get(c)
            if isinstance(v, bool):
                v = 1 if v else 0
            elif isinstance(v, datetime):
                v = _iso(v)
            elif isinstance(v, Decimal):
                v = str(v)
            values.append(v)
        placeholders = ",".join("?" for _ in cols)
        self.conn.execute(
            f"INSERT OR REPLACE INTO lots({','.join(cols)}) VALUES ({placeholders})",
            values,
        )

    def upsert_lots(self, lots: Iterable[Lot]) -> None:
        for lot in lots:
            self.upsert_lot(lot)
        self.conn.commit()

    def load_lots(self) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM lots ORDER BY lot_id").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            for k in (
                "entry_price", "entry_spacing", "original_qty", "remaining_qty", "entry_fee",
                "target_profit_rate", "target_profit_amount", "target_price", "exit_qty",
                "realized_pnl", "sell_price", "high_water", "entry_notional",
            ):
                d[k] = Decimal(d[k]) if d[k] is not None else None
            for k in ("entry_time", "wait_started_ts"):
                d[k] = datetime.fromisoformat(d[k]) if d[k] else None
            d["is_runner"] = bool(d.get("is_runner", 0))
            d["anchor_epoch"] = int(d.get("anchor_epoch", 0) or 0)
            d["is_detached"] = bool(d.get("is_detached", 0))
            out.append(d)
        return out

    # ------------------------------------------------------------------ other tables
    def save_core_position(self, qty: Decimal, avg_entry_price: Decimal, ts: datetime) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO core_position(id, qty, avg_entry_price, updated_at) VALUES (1,?,?,?)",
            (str(qty), str(avg_entry_price), _iso(ts)),
        )
        self.conn.commit()

    def insert_account_snapshot(
        self,
        ts: datetime,
        equity: Decimal,
        available_margin: Decimal,
        position_qty: Decimal,
        avg_entry_price: Decimal,
        mark_price: Decimal,
        liquidation_price: Decimal | None = None,
        open_buy_qty: Decimal = Decimal("0"),
        open_buy_notional: Decimal = Decimal("0"),
        unrealized_pnl: Decimal = Decimal("0"),
        realized_pnl: Decimal = Decimal("0"),
        risk_state: str | None = None,
    ) -> None:
        self.conn.execute(
            """INSERT INTO account_snapshots
            (ts, equity, available_margin, position_qty, avg_entry_price, mark_price, liquidation_price,
             open_buy_qty, open_buy_notional, unrealized_pnl, realized_pnl, risk_state)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                _iso(ts), str(equity), str(available_margin), str(position_qty), str(avg_entry_price),
                str(mark_price), _dec_str(liquidation_price), str(open_buy_qty), str(open_buy_notional),
                str(unrealized_pnl), str(realized_pnl), risk_state,
            ),
        )

    def insert_event(self, ts: datetime, event_type: str, payload: dict | None = None) -> None:
        self.conn.execute(
            "INSERT INTO strategy_events(ts, event_type, payload_json) VALUES (?,?,?)",
            (_iso(ts), event_type, json.dumps(payload or {}, default=str, ensure_ascii=False)),
        )

    def insert_fill_rate_state(
        self,
        ts: datetime,
        f_target: float,
        f_actual: float,
        eta: float,
        c_min: float,
        c_max: float,
        factor_before: float,
        factor_after: float,
        spacing_before: float,
        spacing_after: float,
        window_fills: int,
        reason: str,
    ) -> None:
        self.conn.execute(
            """INSERT INTO fill_rate_state
            (ts, f_target, f_actual, eta, c_min, c_max, factor_before, factor_after,
             spacing_before, spacing_after, window_fills, reason)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                _iso(ts), str(f_target), str(f_actual), str(eta), str(c_min), str(c_max),
                str(factor_before), str(factor_after), str(spacing_before), str(spacing_after),
                window_fills, reason,
            ),
        )

    def insert_vip_volume(
        self, ts: datetime, notional: Decimal, fee: Decimal = Decimal("0"),
        tier: str | None = None, volume_30d: Decimal | None = None, note: str | None = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO vip_volume(ts, notional, fee, tier, volume_30d, note) VALUES (?,?,?,?,?,?)",
            (_iso(ts), str(notional), str(fee), tier, _dec_str(volume_30d), note),
        )
