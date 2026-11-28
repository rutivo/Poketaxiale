"""SQLite con bloqueo, transacciones y registro de auditoría encadenado por hash."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS candles(symbol TEXT, timeframe TEXT, ts INTEGER, open REAL, high REAL, low REAL,
  close REAL, volume REAL, PRIMARY KEY(symbol, timeframe, ts));
CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY, client_id TEXT UNIQUE NOT NULL, mode TEXT NOT NULL,
  symbol TEXT NOT NULL, strategy TEXT, qty REAL NOT NULL, entry_price REAL NOT NULL, entry_ts INTEGER NOT NULL,
  stop REAL NOT NULL, take_profit REAL, entry_fee REAL NOT NULL, exit_price REAL, exit_ts INTEGER, exit_fee REAL,
  pnl REAL, status TEXT NOT NULL, exit_reason TEXT, risk_eur REAL);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_per_symbol ON trades(symbol, mode) WHERE status = 'OPEN';
CREATE TABLE IF NOT EXISTS signals(id INTEGER PRIMARY KEY, ts INTEGER, symbol TEXT, action TEXT, strategy TEXT,
  price REAL, stop REAL, take_profit REAL, reason TEXT, decision TEXT, decision_reason TEXT);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, ts INTEGER, level TEXT, actor TEXT, action TEXT,
  detail TEXT, prev_hash TEXT, hash TEXT);
CREATE TABLE IF NOT EXISTS agent_events(id INTEGER PRIMARY KEY, ts REAL, kind TEXT, agent TEXT, target TEXT,
  state TEXT, task TEXT, progress REAL, message TEXT, tokens_in INTEGER, tokens_out INTEGER, cost_eur REAL);
CREATE INDEX IF NOT EXISTS agent_events_agent ON agent_events(agent, id);
CREATE TABLE IF NOT EXISTS llm_usage(id INTEGER PRIMARY KEY, ts INTEGER, month TEXT, agent TEXT, model TEXT,
  tokens_in INTEGER, tokens_out INTEGER, cost_eur REAL);
CREATE TABLE IF NOT EXISTS backtests(id INTEGER PRIMARY KEY, ts INTEGER, symbol TEXT, timeframe TEXT,
  strategy TEXT, params TEXT, in_sample TEXT, out_sample TEXT, passed INTEGER, data_source TEXT);
CREATE TABLE IF NOT EXISTS equity(ts INTEGER PRIMARY KEY, equity REAL);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS decisions(id INTEGER PRIMARY KEY, ts INTEGER, candle_ts INTEGER, symbol TEXT,
  kind TEXT, action TEXT, strategy TEXT, price REAL, probability REAL, max_risk REAL, expected_eur REAL,
  votes TEXT, alternatives TEXT, stats TEXT, trade_id INTEGER, outcome_eur REAL, outcome_r REAL,
  correct INTEGER, evaluated_ts INTEGER, lesson TEXT);
CREATE INDEX IF NOT EXISTS decisions_eval ON decisions(evaluated_ts, kind);
"""

MIGRATIONS = [("trades", "partial", "INTEGER DEFAULT 0"), ("trades", "decision_id", "INTEGER")]


class DB:
    def __init__(self, path: str):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            if path != ":memory:":
                self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.executescript(SCHEMA)
            for table, col, decl in MIGRATIONS:  # añade columnas nuevas sin tocar los datos existentes
                cols = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
                if col not in cols:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")

    def execute(self, sql: str, params: tuple | list = ()) -> sqlite3.Cursor:
        with self.lock:
            return self.conn.execute(sql, params)

    def executemany(self, sql: str, rows: list) -> None:
        with self.lock:
            self.conn.executemany(sql, rows)

    def query(self, sql: str, params: tuple | list = ()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def one(self, sql: str, params: tuple | list = ()) -> dict | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    @contextmanager
    def tx(self):
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise

    def kv_get(self, key: str, default: Any = None) -> Any:
        row = self.one("SELECT value FROM kv WHERE key=?", (key,))
        return json.loads(row["value"]) if row else default

    def kv_set(self, key: str, value: Any) -> None:
        self.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, json.dumps(value)))

    # --- Auditoría encadenada: cada entrada incluye el hash de la anterior ---
    @staticmethod
    def _hash(prev: str, ts: int, level: str, actor: str, action: str, detail: str) -> str:
        return hashlib.sha256(f"{prev}|{ts}|{level}|{actor}|{action}|{detail}".encode()).hexdigest()

    def audit(self, actor: str, action: str, detail: Any = "", level: str = "info") -> None:
        detail_s = detail if isinstance(detail, str) else json.dumps(detail, sort_keys=True, default=str)
        with self.lock:
            last = self.conn.execute("SELECT hash FROM audit ORDER BY id DESC LIMIT 1").fetchone()
            prev = last["hash"] if last else "GENESIS"
            ts = int(time.time())
            h = self._hash(prev, ts, level, actor, action, detail_s)
            self.conn.execute("INSERT INTO audit(ts,level,actor,action,detail,prev_hash,hash) VALUES(?,?,?,?,?,?,?)",
                              (ts, level, actor, action, detail_s, prev, h))

    def verify_audit(self) -> tuple[bool, int | None]:
        prev = "GENESIS"
        for r in self.query("SELECT * FROM audit ORDER BY id"):
            if r["prev_hash"] != prev or r["hash"] != self._hash(prev, r["ts"], r["level"], r["actor"],
                                                                 r["action"], r["detail"]):
                return False, r["id"]
            prev = r["hash"]
        return True, None
