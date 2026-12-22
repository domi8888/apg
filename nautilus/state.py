"""Atomic state snapshot, structured action log, and live control file I/O.

Zero dependency on NautilusTrader so external read-only tools (CLI / web
dashboard) can read live bot state without locking or touching the running
trading process.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    data = json.dumps(payload, indent=2, default=str, ensure_ascii=False) + "\n"
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


class StatePublisher:
    """Owned exclusively by the running APG bot process."""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.snapshot_path = self.data_dir / "state.latest.json"
        self.actions_path = self.data_dir / "actions.jsonl"
        self.control_path = self.data_dir / "control.json"
        self.db_path = self.data_dir / "apg.db"

    def write_snapshot(self, snapshot: dict[str, Any]) -> None:
        snapshot = dict(snapshot)
        snapshot.setdefault("updated_at", utc_now_iso())
        atomic_write_json(self.snapshot_path, snapshot)

    def append_action(self, action_type: str, payload: dict[str, Any] | None = None, ts: str | None = None) -> None:
        entry = {
            "ts": ts or utc_now_iso(),
            "type": action_type,
            "data": payload or {},
        }
        line = json.dumps(entry, default=str, ensure_ascii=False) + "\n"
        with self.actions_path.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()

    def read_control_strict(self) -> dict[str, Any] | None:
        """Fail-closed control reader: returns None if control.json exists but cannot be parsed."""
        if not self.control_path.exists():
            return {"pause_buy": False}
        try:
            data = json.loads(self.control_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
            return None
        except (OSError, json.JSONDecodeError):
            return None

    def read_control(self) -> dict[str, Any]:
        data = self.read_control_strict()
        return data if data is not None else {"pause_buy": False}


class StateReader:
    """Read-only observer used by external CLI / dashboard tools."""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)
        self.snapshot_path = self.data_dir / "state.latest.json"
        self.actions_path = self.data_dir / "actions.jsonl"
        self.control_path = self.data_dir / "control.json"
        self.db_path = self.data_dir / "apg.db"

    def read_snapshot(self) -> dict[str, Any] | None:
        if not self.snapshot_path.exists():
            return None
        try:
            return json.loads(self.snapshot_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def read_actions(self, limit: int = 30) -> list[dict[str, Any]]:
        if not self.actions_path.exists():
            return []
        try:
            lines = self.actions_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out: list[dict[str, Any]] = []
        for line in lines[-max(1, limit):]:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    def read_control(self) -> dict[str, Any]:
        if not self.control_path.exists():
            return {"pause_buy": False}
        try:
            return json.loads(self.control_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"pause_buy": False}

    def update_control(self, **patch: Any) -> dict[str, Any]:
        cur = self.read_control()
        cur.update(patch)
        cur["updated_at"] = utc_now_iso()
        atomic_write_json(self.control_path, cur)
        return cur
