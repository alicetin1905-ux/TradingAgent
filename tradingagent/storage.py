"""SQLite opslag voor signalen, trades, reviews en parameterwijzigingen."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    direction TEXT NOT NULL,
    confluence REAL, confidence REAL, agreement REAL,
    entry REAL, stop_loss REAL, take_profit REAL,
    forced INTEGER DEFAULT 0,
    action TEXT,          -- executed / rejected / skipped
    reason TEXT,
    snapshot TEXT         -- JSON met per-timeframe scores en indicatoren
);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id INTEGER,
    mode TEXT,
    side TEXT NOT NULL,                 -- long / short
    status TEXT NOT NULL,               -- open / closed
    entry_time INTEGER, entry_price REAL, amount REAL,
    stop_loss REAL, initial_stop_loss REAL, take_profit REAL,
    breakeven_at_r REAL, breakeven_done INTEGER DEFAULT 0,
    risk_amount REAL,
    exit_time INTEGER, exit_price REAL, exit_reason TEXT,
    pnl REAL, pnl_r REAL, fees REAL,
    order_ids TEXT,
    review_due INTEGER, reviewed INTEGER DEFAULT 0
    -- extra kolommen staan in MIGRATIONS (ook voor bestaande databases)
);
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id INTEGER, ts INTEGER,
    outcome TEXT, mfe_r REAL, mae_r REAL,
    diagnoses TEXT, adjustments TEXT, llm_analysis TEXT
);
CREATE TABLE IF NOT EXISTS param_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER, trade_id INTEGER, param TEXT, old REAL, new REAL, reason TEXT
);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS news (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uid TEXT UNIQUE, ts INTEGER, source TEXT, title TEXT, url TEXT,
    label TEXT, score REAL, method TEXT
);
CREATE INDEX IF NOT EXISTS news_ts ON news(ts);
"""

# status: pending (limit-order staat) / open / closed / cancelled (limit niet gevuld)
MIGRATIONS = {
    "trades": {
        "order_type": "TEXT", "entry_limit": "REAL", "entry_deadline": "INTEGER",
        "remaining_amount": "REAL", "partial_done": "INTEGER DEFAULT 0", "partial_price": "REAL",
        "partial_pnl": "REAL DEFAULT 0", "best_price": "REAL", "created_time": "INTEGER",
        "entry_mode": "TEXT", "setup": "TEXT", "max_hold_hours": "REAL", "funding": "REAL DEFAULT 0", "partial_fraction": "REAL", "trail_r": "REAL",
    },
    "reviews": {"news": "TEXT"},
}


class Storage:
    def __init__(self, path: str | Path = ":memory:"):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        for table, cols in MIGRATIONS.items():
            have = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for col, typ in cols.items():
                if col not in have:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        self.conn.commit()

    # ------------------------------------------------------------- generic
    def _insert(self, table: str, row: dict[str, Any]) -> int:
        cols = ", ".join(row)
        qs = ", ".join("?" for _ in row)
        cur = self.conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({qs})", list(row.values()))
        self.conn.commit()
        return int(cur.lastrowid)

    def _update(self, table: str, row_id: int, **values: Any) -> None:
        sets = ", ".join(f"{k} = ?" for k in values)
        self.conn.execute(f"UPDATE {table} SET {sets} WHERE id = ?", [*values.values(), row_id])
        self.conn.commit()

    # ------------------------------------------------------------- signals
    def add_signal(self, sig: dict, action: str, reason: str) -> int:
        return self._insert("signals", {
            "ts": sig["ts"], "direction": sig["direction"],
            "confluence": sig.get("confluence"), "confidence": sig.get("confidence"),
            "agreement": sig.get("agreement"), "entry": sig.get("entry"),
            "stop_loss": sig.get("stop_loss"), "take_profit": sig.get("take_profit"),
            "forced": int(sig.get("forced", False)), "action": action, "reason": reason,
            "snapshot": json.dumps(sig.get("snapshot", {})),
        })

    def get_signal(self, signal_id: int) -> dict | None:
        r = self.conn.execute("SELECT * FROM signals WHERE id = ?", (signal_id,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["snapshot"] = json.loads(d["snapshot"] or "{}")
        return d

    # -------------------------------------------------------------- trades
    def add_trade(self, trade: dict) -> int:
        trade = dict(trade)
        trade["order_ids"] = json.dumps(trade.get("order_ids", {}))
        return self._insert("trades", trade)

    def update_trade(self, trade_id: int, **values: Any) -> None:
        if "order_ids" in values:
            values["order_ids"] = json.dumps(values["order_ids"])
        self._update("trades", trade_id, **values)

    def _trade(self, r: sqlite3.Row | None) -> dict | None:
        if r is None:
            return None
        d = dict(r)
        d["order_ids"] = json.loads(d["order_ids"] or "{}")
        return d

    def get_trade(self, trade_id: int) -> dict | None:
        return self._trade(self.conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone())

    def open_trades(self) -> list[dict]:
        return [self._trade(r) for r in self.conn.execute(
            "SELECT * FROM trades WHERE status IN ('pending', 'open') ORDER BY id").fetchall()]

    def open_trade(self) -> dict | None:
        return self._trade(self.conn.execute(
            "SELECT * FROM trades WHERE status IN ('pending', 'open') ORDER BY id DESC LIMIT 1").fetchone())

    def trades_since(self, ts_ms: int) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM trades WHERE entry_time >= ? AND status != 'cancelled' ORDER BY id",
                                 (ts_ms,)).fetchall()
        return [self._trade(r) for r in rows]

    def closed_trades(self) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM trades WHERE status = 'closed' ORDER BY id").fetchall()
        return [self._trade(r) for r in rows]

    def last_entry_time(self) -> int | None:
        r = self.conn.execute("SELECT MAX(entry_time) AS t FROM trades WHERE status != 'cancelled'").fetchone()
        return r["t"] if r and r["t"] is not None else None

    def realized_pnl_since(self, ts_ms: int) -> float:
        r = self.conn.execute(
            "SELECT COALESCE(SUM(pnl), 0) AS p FROM trades WHERE status = 'closed' AND exit_time >= ?",
            (ts_ms,)).fetchone()
        return float(r["p"])

    def recent_closed_signals(self, n: int) -> list[dict]:
        """Signalen (met snapshot) van de laatste n gesloten trades, plus hun trade-resultaat."""
        rows = self.conn.execute(
            "SELECT t.id AS trade_id, t.pnl_r, t.entry_time, s.* FROM trades t JOIN signals s ON s.id = t.signal_id "
            "WHERE t.status = 'closed' ORDER BY t.id DESC LIMIT ?", (n,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["snapshot"] = json.loads(d["snapshot"] or "{}")
            out.append(d)
        return out

    def due_reviews(self, now_ms: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM trades WHERE status = 'closed' AND reviewed = 0 AND review_due <= ? ORDER BY id",
            (now_ms,)).fetchall()
        return [self._trade(r) for r in rows]

    # ------------------------------------------------------------- reviews
    def add_review(self, review: dict) -> int:
        review = dict(review)
        for k in ("diagnoses", "adjustments", "llm_analysis", "news"):
            if not isinstance(review.get(k), (str, type(None))):
                review[k] = json.dumps(review[k])
        return self._insert("reviews", review)

    def reviews(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM reviews ORDER BY id").fetchall()]

    def add_param_change(self, ts: int, trade_id: int | None, param: str, old: float, new: float, reason: str) -> None:
        self._insert("param_changes", {"ts": ts, "trade_id": trade_id, "param": param,
                                       "old": old, "new": new, "reason": reason})

    def param_changes(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM param_changes ORDER BY id").fetchall()]

    # ---------------------------------------------------------------- news
    def has_news(self, uid: str) -> bool:
        return self.conn.execute("SELECT 1 FROM news WHERE uid = ?", (uid,)).fetchone() is not None

    def add_news(self, item: dict) -> None:
        self.conn.execute("INSERT OR IGNORE INTO news (uid, ts, source, title, url, label, score, method) "
                          "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                          (item["uid"], item["ts"], item["source"], item["title"], item.get("url"),
                           item["label"], item["score"], item.get("method")))
        self.conn.commit()

    def news_by_method(self, method: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM news WHERE method = ?", (method,))]

    def update_news(self, news_id: int, label: str, score: float) -> None:
        self.conn.execute("UPDATE news SET label = ?, score = ? WHERE id = ?", (label, score, news_id))
        self.conn.commit()

    def news_between(self, start_ms: int, end_ms: int) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM news WHERE ts >= ? AND ts <= ? ORDER BY ts", (start_ms, end_ms))
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ kv
    def get_kv(self, key: str, default: Any = None) -> Any:
        r = self.conn.execute("SELECT v FROM kv WHERE k = ?", (key,)).fetchone()
        return json.loads(r["v"]) if r else default

    def set_kv(self, key: str, value: Any) -> None:
        self.conn.execute("INSERT INTO kv (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                          (key, json.dumps(value)))
        self.conn.commit()
