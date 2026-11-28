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
        self.on_fill = None  # callback(side, symbol, qty, trade_id, price) tras confirmar en simulación (p. ej. Testnet)

    def _notify(self, *args) -> None:
        if self.on_fill:
            try:
                self.on_fill(*args)
            except Exception as e:  # el espejo nunca puede romper la simulación
                self.db.audit("broker", "ON_FILL_ERROR", str(e)[:200], level="error")

    def buy(self, *, client_id: str, symbol: str, qty: float, price: float, stop: float, take_profit: float,
            strategy: str, risk_eur: float, ts: int | None = None, decision_id: int | None = None) -> int:
        fill = buy_fill(price, self.s)
        fee = fill * qty * self.s.fee_rate
        cost = fill * qty + fee
        with self.db.tx():
            cash = self.db.kv_get("cash")
            if cost > cash + 1e-9:
                raise ValueError("Saldo insuficiente")
            cur = self.db.execute(
                "INSERT INTO trades(client_id,mode,symbol,strategy,qty,entry_price,entry_ts,stop,take_profit,"
                "entry_fee,status,risk_eur,decision_id) VALUES(?,?,?,?,?,?,?,?,?,?, 'OPEN', ?,?)",
                (client_id, self.mode, symbol, strategy, qty, fill, ts or int(time.time()), stop, take_profit, fee,
                 risk_eur, decision_id))
            self.db.kv_set("cash", cash - cost)
            self.db.audit("broker", "BUY", dict(id=cur.lastrowid, symbol=symbol, qty=qty, fill=fill, fee=fee,
                                                stop=stop, tp=take_profit, risk=risk_eur))
            tid = cur.lastrowid
        self._notify("BUY", symbol, qty, tid, price)
        return tid

    def sell_partial(self, trade_id: int, frac: float, price: float, reason: str, ts: int | None = None) -> float:
        """Vende una fracción: se registra como operación cerrada propia y la abierta se reduce."""
        if not 0 < frac < 1:
            raise ValueError("Fracción no válida")
        with self.db.tx():
            t = self.db.one("SELECT * FROM trades WHERE id=? AND status='OPEN'", (trade_id,))
            if not t:
                raise ValueError("Posición no encontrada o ya cerrada")
            q = t["qty"] * frac
            fill = sell_fill(price, self.s)
            gross = fill * q
            fee = gross * self.s.fee_rate
            efee = t["entry_fee"] * frac
            pnl = gross - fee - (t["entry_price"] * q + efee)
            now = ts or int(time.time())
            self.db.execute(
                "INSERT INTO trades(client_id,mode,symbol,strategy,qty,entry_price,entry_ts,stop,take_profit,entry_fee,"
                "exit_price,exit_ts,exit_fee,pnl,status,exit_reason,risk_eur,partial,decision_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'CLOSED', ?,?,1,?)",
                (f"{t['client_id']}:p{now}", t["mode"], t["symbol"], t["strategy"], q, t["entry_price"], t["entry_ts"],
                 t["stop"], t["take_profit"], efee, fill, now, fee, pnl, reason, (t["risk_eur"] or 0) * frac,
                 t["decision_id"]))
            self.db.execute("UPDATE trades SET qty=?, entry_fee=?, risk_eur=?, partial=1 WHERE id=?",
                            (t["qty"] - q, t["entry_fee"] - efee, (t["risk_eur"] or 0) * (1 - frac), trade_id))
            self.db.kv_set("cash", self.db.kv_get("cash") + gross - fee)
            self.db.audit("broker", "SELL_PARTIAL", dict(id=trade_id, frac=frac, fill=fill, fee=fee, pnl=pnl,
                                                         reason=reason))
        self._notify("SELL", t["symbol"], q, trade_id, price)
        return pnl

    def raise_stop(self, trade_id: int, new_stop: float) -> bool:
        """Solo permite SUBIR el stop (reduce riesgo). Bajarlo es imposible por diseño."""
        with self.db.tx():
            t = self.db.one("SELECT stop FROM trades WHERE id=? AND status='OPEN'", (trade_id,))
            if not t or new_stop <= t["stop"]:
                return False
            self.db.execute("UPDATE trades SET stop=? WHERE id=?", (new_stop, trade_id))
            self.db.audit("broker", "STOP_UP", dict(id=trade_id, old=t["stop"], new=new_stop))
            return True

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
        self._notify("SELL", t["symbol"], t["qty"], trade_id, price)
        return pnl
