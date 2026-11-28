"""Bróker de simulación (paper). No existe bróker real en esta versión."""
from __future__ import annotations

import time

from .config import Settings
from .db import DB


def buy_fill(price: float, s: Settings) -> float:
    return price * (1 + s.slippage)


def sell_fill(price: float, s: Settings) -> float:
    return price * (1 - s.slippage)


class PaperBroker:
    mode = "paper"

    def __init__(self, db: DB, s: Settings):
        self.db, self.s = db, s

    def buy(self, *, client_id: str, symbol: str, qty: float, price: float, stop: float, take_profit: float,
            strategy: str, risk_eur: float, ts: int | None = None) -> int:
        fill = buy_fill(price, self.s)
        fee = fill * qty * self.s.fee_rate
        cost = fill * qty + fee
        with self.db.tx():
            cash = self.db.kv_get("cash")
            if cost > cash + 1e-9:
                raise ValueError("Saldo insuficiente")
            cur = self.db.execute(
                "INSERT INTO trades(client_id,mode,symbol,strategy,qty,entry_price,entry_ts,stop,take_profit,"
                "entry_fee,status,risk_eur) VALUES(?,?,?,?,?,?,?,?,?,?, 'OPEN', ?)",
                (client_id, self.mode, symbol, strategy, qty, fill, ts or int(time.time()), stop, take_profit, fee,
                 risk_eur))
            self.db.kv_set("cash", cash - cost)
            self.db.audit("broker", "BUY", dict(id=cur.lastrowid, symbol=symbol, qty=qty, fill=fill, fee=fee,
                                                stop=stop, tp=take_profit, risk=risk_eur))
            return cur.lastrowid

    def sell(self, trade_id: int, price: float, reason: str, ts: int | None = None) -> float:
        with self.db.tx():
            t = self.db.one("SELECT * FROM trades WHERE id=? AND status='OPEN'", (trade_id,))
            if not t:
                raise ValueError("Posición no encontrada o ya cerrada")
            fill = sell_fill(price, self.s)
            gross = fill * t["qty"]
            fee = gross * self.s.fee_rate
            pnl = gross - fee - (t["entry_price"] * t["qty"] + t["entry_fee"])
            self.db.execute("UPDATE trades SET exit_price=?, exit_ts=?, exit_fee=?, pnl=?, status='CLOSED', "
                            "exit_reason=? WHERE id=?", (fill, ts or int(time.time()), fee, pnl, reason, trade_id))
            self.db.kv_set("cash", self.db.kv_get("cash") + gross - fee)
            self.db.audit("broker", "SELL", dict(id=trade_id, symbol=t["symbol"], fill=fill, fee=fee, pnl=pnl,
                                                 reason=reason))
            return pnl
