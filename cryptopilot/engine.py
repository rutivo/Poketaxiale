"""Motor de trading. Única puerta hacia el bróker: `submit()`, que SIEMPRE consulta al motor de riesgo.

Las protecciones (stop-loss, objetivo, drawdown, emergencia) funcionan sin IA y aunque el enjambre esté en pausa.
"""
from __future__ import annotations

import json
import time

from .broker import PaperBroker
from .config import PROFILES, Settings
from .db import DB
from .market import MarketData
from .risk import Account, Decision, OrderRequest, RiskEngine
from .strategy import STRATEGIES


class Engine:
    def __init__(self, s: Settings, db: DB | None = None):
        s.validate()
        self.s = s
        self.db = db or DB(s.db_path)
        user = self.db.kv_get("user_settings")
        if user:
            s.apply_user(user["capital"], user.get("profile", "prudente"))
        self.market = MarketData(self.db, s)
        self.risk = RiskEngine(s)
        self.broker = PaperBroker(self.db, s)
        from .testnet import TestnetMirror
        self.testnet = TestnetMirror(self.db, s)
        self.broker.on_fill = self.testnet.mirror
        if self.db.kv_get("cash") is None:
            self.db.kv_set("cash", s.initial_capital)
            self.db.kv_set("peak_equity", s.initial_capital)
            self.db.kv_set("kill_switch", False)
            self.db.kv_set("phase", 1)
            self.db.kv_set("paper_started", int(time.time()))
            self.db.audit("sistema", "INIT", dict(capital=s.initial_capital, mode="paper"))

    # ---------- Estado ----------
    def open_trades(self) -> list[dict]:
        return self.db.query("SELECT * FROM trades WHERE status='OPEN' AND mode='paper' ORDER BY id")

    def prices(self) -> dict[str, float]:
        return {sym: p for sym in self.s.symbols if (p := self.market.last_price(sym)) is not None}

    def equity(self, prices: dict | None = None) -> float:
        prices = prices or self.prices()
        cash = self.db.kv_get("cash")
        return cash + sum(t["qty"] * prices.get(t["symbol"], t["entry_price"]) for t in self.open_trades())

    def realized_today(self) -> float:
        day0 = int(time.time()) // 86400 * 86400
        return self.db.one("SELECT COALESCE(SUM(pnl),0) p FROM trades WHERE mode='paper' AND status='CLOSED' AND exit_ts>=?",
                           (day0,))["p"]

    def account(self, client_id: str = "") -> Account:
        prices = self.prices()
        opens = self.open_trades()
        last = {r["symbol"]: r["t"] for r in self.db.query("SELECT symbol, MAX(entry_ts) t FROM trades WHERE mode='paper' GROUP BY symbol")}
        known = {client_id} if client_id and self.db.one("SELECT 1 FROM trades WHERE client_id=?", (client_id,)) else set()
        return Account(
            equity=self.equity(prices), cash=self.db.kv_get("cash"), peak_equity=self.db.kv_get("peak_equity"),
            open_positions={t["symbol"]: t["qty"] * prices.get(t["symbol"], t["entry_price"]) for t in opens},
            realized_today=self.realized_today(), kill_switch=bool(self.db.kv_get("kill_switch")),
            known_client_ids=known, last_entry_ts=last)

    def active_strategy(self, symbol: str):
        cfg = self.db.kv_get(f"active:{symbol}")
        if cfg and cfg.get("strategy") in STRATEGIES:
            return STRATEGIES[cfg["strategy"]], cfg["params"], True
        st = STRATEGIES["trend_breakout"]
        return st, dict(st.defaults), False

    # ---------- Órdenes ----------
    def submit(self, req: OrderRequest, strategy: str = "", actor: str = "motor", reason: str = "cierre",
               decision_id: int | None = None, fraction: float = 1.0) -> Decision:
        dec = self.risk.evaluate(req, self.account(req.client_id))
        self.db.audit(actor, f"RISK_{'OK' if dec.approved else 'REJECT'}",
                      dict(symbol=req.symbol, side=req.side, reason=dec.reason, qty=dec.qty))
        if not dec.approved:
            return dec
        try:
            if req.side == "BUY":
                self.broker.buy(client_id=req.client_id, symbol=req.symbol, qty=dec.qty, price=req.price,
                                stop=req.stop, take_profit=req.take_profit, strategy=strategy, risk_eur=dec.risk_eur,
                                ts=req.ts or None, decision_id=decision_id)
            else:
                t = self.db.one("SELECT id FROM trades WHERE symbol=? AND status='OPEN' AND mode='paper'", (req.symbol,))
                if fraction < 1.0:
                    self.broker.sell_partial(t["id"], fraction, req.price, reason, req.ts or None)
                else:
                    self.broker.sell(t["id"], req.price, reason, req.ts or None)
        except Exception as e:  # cualquier fallo de ejecución es crítico y queda auditado
            self.db.audit(actor, "EXEC_ERROR", dict(symbol=req.symbol, error=str(e)), level="critical")
            return Decision(False, f"Error de ejecución: {e}")
        return dec

    # ---------- Protecciones independientes de la IA ----------
    def protect(self) -> list[dict]:
        """Comprueba stop/objetivo con las velas cerradas posteriores a la entrada y el drawdown global."""
        closed = []
        tf = self.market.tf_s
        for t in self.open_trades():
            rows = self.db.query("SELECT ts,open,high,low,close FROM candles WHERE symbol=? AND timeframe=? AND ts>=? "
                                 "ORDER BY ts", (t["symbol"], self.s.timeframe, t["entry_ts"]))
            for r in rows:
                price, reason = None, None
                if r["open"] <= t["stop"]:
                    price, reason = r["open"], "stop-loss (hueco)"
                elif r["low"] <= t["stop"]:
                    price, reason = t["stop"], "stop-loss"
                elif t["take_profit"] and r["high"] >= t["take_profit"]:
                    price, reason = max(t["take_profit"], r["open"]), "objetivo"
                if price:
                    pnl = self.broker.sell(t["id"], price, reason, r["ts"] + tf)
                    closed.append(dict(symbol=t["symbol"], reason=reason, pnl=pnl))
                    break
        eq = self.equity()
        peak = max(self.db.kv_get("peak_equity"), eq)
        self.db.kv_set("peak_equity", peak)
        self.db.execute("INSERT OR REPLACE INTO equity(ts,equity) VALUES(?,?)", (int(time.time()) // 60 * 60, eq))
        if 1 - eq / peak >= self.s.max_drawdown_pct and not self.db.kv_get("kill_switch"):
            self.emergency(f"Drawdown {1 - eq / peak:.1%} ≥ {self.s.max_drawdown_pct:.0%}", actor="riesgo")
        return closed

    def emergency(self, reason: str, actor: str = "usuario") -> list[dict]:
        self.db.kv_set("kill_switch", True)
        self.db.audit(actor, "EMERGENCY_ON", reason, level="warning")
        prices, out = self.prices(), []
        for t in self.open_trades():
            pnl = self.broker.sell(t["id"], prices.get(t["symbol"], t["entry_price"]), "emergencia")
            out.append(dict(symbol=t["symbol"], pnl=pnl))
        return out

    def reset_emergency(self, actor: str = "usuario") -> None:
        self.db.kv_set("kill_switch", False)
        self.db.kv_set("peak_equity", self.equity())  # nuevo punto de referencia tras revisión manual
        self.db.audit(actor, "EMERGENCY_OFF", "rearme manual")

    # ---------- Consejo: registro de decisiones ----------
    def record_decision(self, symbol: str, candle_ts: int, strategy: str, price: float, v: dict) -> int:
        cur = self.db.execute(
            "INSERT INTO decisions(ts,candle_ts,symbol,kind,action,strategy,price,probability,max_risk,expected_eur,"
            "votes,alternatives,stats) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (int(time.time()), candle_ts, symbol, v["kind"], v["action"], strategy, price, v.get("probability"),
             v.get("max_risk"), v.get("expected_eur"), json.dumps(v["votes"], ensure_ascii=False),
             json.dumps(v.get("alternatives", []), ensure_ascii=False),
             json.dumps(v.get("stats", {}), ensure_ascii=False, default=float)))
        return cur.lastrowid

    # ---------- Ajustes de simulación ----------
    def reconfigure(self, capital: float, profile: str, actor: str = "usuario") -> dict:
        """Cambia perfil (inmediato) y capital (reinicia la simulación). Nada se borra: se archiva."""
        old_cap = self.s.initial_capital
        probe = Settings(**{k: getattr(self.s, k) for k in self.s.__dataclass_fields__})
        probe.apply_user(capital, profile)  # valida antes de tocar nada
        restarted = abs(capital - old_cap) > 1e-9
        if restarted:
            prices = self.prices()
            for t in self.open_trades():
                self.broker.sell(t["id"], prices.get(t["symbol"], t["entry_price"]), "reinicio de simulación")
            with self.db.tx():
                n = self.db.execute("UPDATE trades SET mode='archivo' WHERE mode='paper'").rowcount
                self.db.kv_set("cash", float(capital))
                self.db.kv_set("peak_equity", float(capital))
                self.db.kv_set("paper_started", int(time.time()))
                self.db.audit(actor, "SIM_RESTART", dict(old_capital=old_cap, capital=capital, archived=n))
        self.s.apply_user(capital, profile)
        self.db.kv_set("user_settings", dict(capital=float(capital), profile=profile))
        self.db.audit(actor, "SETTINGS", dict(capital=capital, profile=profile,
                                              daily_loss=self.s.daily_loss_limit_eur))
        return dict(restarted=restarted, capital=capital, profile=profile, risk_pct=self.s.risk_pct,
                    daily_loss=self.s.daily_loss_limit_eur, max_dd=self.s.max_drawdown_pct)

    # ---------- Vista para el panel ----------
    def snapshot(self) -> dict:
        prices = self.prices()
        opens = self.open_trades()
        eq = self.equity(prices)
        cash = self.db.kv_get("cash")
        realized = self.db.one("SELECT COALESCE(SUM(pnl),0) p, COUNT(*) n FROM trades WHERE mode='paper' AND status='CLOSED'")
        unreal = sum(t["qty"] * (prices.get(t["symbol"], t["entry_price"]) * (1 - self.s.slippage) * (1 - self.s.fee_rate)
                                 - t["entry_price"]) - t["entry_fee"] for t in opens)
        exposure = sum(t["qty"] * prices.get(t["symbol"], t["entry_price"]) for t in opens)
        peak = self.db.kv_get("peak_equity")
        for t in opens:
            t["price"] = prices.get(t["symbol"])
        strategies = {}
        for sym in self.s.symbols:
            st, p, validated = self.active_strategy(sym)
            strategies[sym] = dict(strategy=st.name, label=st.label, params=p, validated=validated)
        return dict(
            capital_initial=self.s.initial_capital, equity=eq, cash=cash, realized=realized["p"], unrealized=unreal,
            closed_trades=realized["n"], open=opens, prices=prices, exposure=exposure,
            open_risk=sum(t["risk_eur"] or 0 for t in opens),
            drawdown_pct=(1 - eq / peak) * 100 if peak else 0, realized_today=self.realized_today(),
            kill_switch=bool(self.db.kv_get("kill_switch")), strategies=strategies,
            history=self.db.query("SELECT * FROM trades WHERE mode='paper' AND status='CLOSED' ORDER BY exit_ts DESC LIMIT 30"),
            signals=self.db.query("SELECT * FROM signals ORDER BY id DESC LIMIT 20"),
            settings=dict(capital=self.s.initial_capital, profile=self.s.profile, risk_pct=self.s.risk_pct,
                          profiles={k: v["label"] for k, v in PROFILES.items()}),
            limits=dict(risk_per_trade=self.risk.risk_budget(eq), daily_loss=self.s.daily_loss_limit_eur,
                        max_dd=self.s.max_drawdown_pct * 100, max_exposure=self.s.max_exposure_pct * eq,
                        max_open=self.s.max_open_positions),
            data_source=self.market.source_label, data_error=self.market.last_error,
            backtests=[{**b, "params": json.loads(b["params"]), "in_sample": json.loads(b["in_sample"] or "null"),
                        "out_sample": json.loads(b["out_sample"] or "null")}
                       for b in self.db.query("SELECT * FROM backtests ORDER BY id DESC LIMIT 24")],
        )
