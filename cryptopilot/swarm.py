"""Enjambre de agentes especialistas con estados REALES.

Cada cambio de estado se emite en el punto exacto del código donde ocurre el trabajo; no hay animaciones
de relleno. Como máximo `max_concurrent_agents` agentes activos a la vez (semáforo). El trabajo es cálculo
local (0 tokens); solo `ask()` usa IA externa, si está activada y dentro del presupuesto.
"""
from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager

from .backtest import walk_forward
from .engine import Engine
from .llm import BudgetExceeded, LLMClient
from .risk import OrderRequest
from .strategy import STRATEGIES
from . import indicators as ta

AGENTS = [
    dict(id="coordinador", name="Nexo", role="Coordinador principal", color="#a78bfa"),
    dict(id="analista", name="Atlas", role="Analista de mercado", color="#22d3ee"),
    dict(id="estratega", name="Orion", role="Estratega IA", color="#60a5fa"),
    dict(id="ingeniero", name="Vega", role="Ingeniero de trading", color="#c084fc"),
    dict(id="auditor", name="Égida", role="Auditor de riesgo", color="#2dd4bf"),
]
STATES = ("trabajando", "pensando", "comunicando", "esperando", "completado", "error")
ACTIVE = ("trabajando", "pensando", "comunicando")


class EventBus:
    def __init__(self, db):
        self.db = db
        self.subs: set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self.subs.add(q)
        return q

    def unsubscribe(self, q) -> None:
        self.subs.discard(q)

    def publish(self, ev: dict) -> None:
        ev.setdefault("ts", time.time())
        cur = self.db.execute(
            "INSERT INTO agent_events(ts,kind,agent,target,state,task,progress,message,tokens_in,tokens_out,cost_eur)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (ev["ts"], ev["kind"], ev.get("agent"), ev.get("target"), ev.get("state"), ev.get("task"),
             ev.get("progress"), ev.get("message"), ev.get("tokens_in", 0), ev.get("tokens_out", 0),
             ev.get("cost_eur", 0.0)))
        ev["id"] = cur.lastrowid
        for q in list(self.subs):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                pass  # cliente lento: se resincroniza con /api/state


class Swarm:
    def __init__(self, engine: Engine, bus: EventBus, llm: LLMClient | None = None):
        self.e, self.bus = engine, bus
        self.llm = llm or LLMClient(engine.db, engine.s)
        self.sem = asyncio.Semaphore(engine.s.max_concurrent_agents)
        self.status = engine.db.kv_get("swarm_status", "activo")
        self._cycle_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self._agent_locks = {a["id"]: asyncio.Lock() for a in AGENTS}  # un agente = una tarea a la vez
        self.agents = {a["id"]: dict(a, state="esperando", task="En reposo", progress=0.0, message="",
                                     tokens_in=0, tokens_out=0, cost_eur=0.0, tasks_done=0, errors=0)
                       for a in AGENTS}
        for r in engine.db.query("SELECT agent, COALESCE(SUM(tokens_in),0) ti, COALESCE(SUM(tokens_out),0) tou, "
                                 "COALESCE(SUM(cost_eur),0) c FROM llm_usage GROUP BY agent"):
            if r["agent"] in self.agents:
                self.agents[r["agent"]].update(tokens_in=r["ti"], tokens_out=r["tou"], cost_eur=r["c"])

    # ---------- Estado y eventos ----------
    def active_count(self) -> int:
        return sum(1 for a in self.agents.values() if a["state"] in ACTIVE)

    def set_state(self, aid: str, state: str, task: str | None = None, progress: float | None = None,
                  message: str | None = None, **extra) -> None:
        assert state in STATES
        a = self.agents[aid]
        a["state"] = state
        if task is not None:
            a["task"] = task
        if progress is not None:
            a["progress"] = max(0.0, min(1.0, progress))
        if message:
            a["message"] = message
        if state == "completado":
            a["tasks_done"] += 1
        if state == "error":
            a["errors"] += 1
        self.bus.publish(dict(kind="state", agent=aid, state=state, task=a["task"], progress=a["progress"],
                              message=message, active=self.active_count(), **extra))

    def send(self, src: str, dst: str, message: str) -> None:
        self.agents[src]["message"] = f"→ {self.agents[dst]['name']}: {message}"
        self.set_state(src, "comunicando")
        self.bus.publish(dict(kind="message", agent=src, target=dst, message=message))

    @asynccontextmanager
    async def slot(self, aid: str, task: str):
        """Reserva un hueco de ejecución (máx. N agentes activos) y la exclusividad del propio agente."""
        if self.sem.locked() or self._agent_locks[aid].locked():
            self.set_state(aid, "esperando", task=task, progress=0, message="Esperando turno")
        async with self._agent_locks[aid], self.sem:
            try:
                self.set_state(aid, "trabajando", task=task, progress=0)
                yield
            except asyncio.CancelledError:
                self.set_state(aid, "esperando", message="Tarea detenida por el usuario")
                raise
            except Exception as ex:
                self.e.db.audit(aid, "AGENT_ERROR", str(ex), level="error")
                self.set_state(aid, "error", message=f"Error: {ex}")
                raise

    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    # ---------- Control ----------
    def pause(self):
        self._set_status("pausado")

    def resume(self):
        self._set_status("activo")

    def stop(self):
        for t in list(self._tasks):
            t.cancel()
        self._set_status("detenido")

    def _set_status(self, st: str):
        self.status = st
        self.e.db.kv_set("swarm_status", st)
        self.e.db.audit("usuario", "SWARM_STATUS", st)
        self.bus.publish(dict(kind="swarm", state=st, message=f"Enjambre {st}"))

    # ---------- Ciclo de análisis ----------
    def new_candles(self) -> dict[str, int]:
        out = {}
        for sym in self.e.s.symbols:
            last = self.e.market.last_ts(sym)
            if last and last != self.e.db.kv_get(f"analysed:{sym}"):
                out[sym] = last
        return out

    def trigger_cycle(self, reason: str = "manual"):
        return self._spawn(self.run_cycle(reason))

    async def run_cycle(self, reason: str = "auto") -> dict:
        if self.status != "activo":
            return dict(skipped=f"enjambre {self.status}")
        if self._cycle_lock.locked():
            return dict(skipped="ya hay un ciclo en curso")
        async with self._cycle_lock:
            return await self._cycle(reason)

    async def _cycle(self, reason: str) -> dict:
        e = self.e
        async with self.slot("coordinador", "Planificar ciclo"):
            todo = self.new_candles()
            if not todo:
                self.set_state("coordinador", "completado", progress=1,
                               message="Sin velas nuevas: no hay trabajo que repartir")
                return dict(skipped="sin velas nuevas")
            self.send("coordinador", "analista", f"Analiza {', '.join(todo)} ({reason})")
            self.set_state("coordinador", "esperando", message="Esperando análisis")

        # 1) Analista: régimen de mercado (tendencia, volatilidad, volumen)
        regimes = {}
        async with self.slot("analista", "Analizar tendencia, volatilidad y volumen"):
            for k, sym in enumerate(todo, 1):
                regimes[sym] = await asyncio.to_thread(self._regime, sym)
                self.set_state("analista", "trabajando", progress=k / len(todo),
                               message=f"{sym}: {regimes[sym]['summary']}")
            self.send("analista", "estratega", "; ".join(f"{s}: {r['summary']}" for s, r in regimes.items()))
            self.set_state("analista", "completado", progress=1)

        # 2) Estratega: evaluar reglas en la última vela cerrada
        cands = []
        async with self.slot("estratega", "Buscar oportunidades"):
            for k, sym in enumerate(todo, 1):
                self.set_state("estratega", "pensando", progress=(k - 1) / len(todo), message=f"Evaluando {sym}")
                cands += await asyncio.to_thread(self._signals, sym, todo[sym])
            msg = f"{len(cands)} señal(es)" if cands else "Sin oportunidades que cumplan las reglas"
            if cands:
                self.send("estratega", "auditor", msg + ": " + ", ".join(f"{c['action']} {c['symbol']}" for c in cands))
            else:
                self.send("estratega", "coordinador", msg)
            self.set_state("estratega", "completado", progress=1, message=msg)

        # 3) Auditor de riesgo: validar cada señal con el motor de riesgo independiente
        approved = []
        if cands:
            async with self.slot("auditor", "Validar riesgo"):
                for k, c in enumerate(cands, 1):
                    self.set_state("auditor", "pensando", progress=(k - 1) / len(cands),
                                   message=f"Revisando {c['action']} {c['symbol']}")
                    req = OrderRequest(c["client_id"], c["symbol"], c["action"], c["price"], c["stop"], c["tp"],
                                       ts=int(time.time()))
                    dec = e.risk.evaluate(req, e.account(c["client_id"]))
                    e.db.execute("UPDATE signals SET decision=?, decision_reason=? WHERE id=?",
                                 ("aprobada" if dec.approved else "rechazada", dec.reason, c["signal_id"]))
                    if dec.approved:
                        approved.append((c, req))
                self.send("auditor", "coordinador", f"{len(approved)}/{len(cands)} aprobadas")
                self.set_state("auditor", "completado", progress=1)

        # 4) Coordinador: ejecutar en simulación (el motor vuelve a validar el riesgo)
        executed = 0
        async with self.slot("coordinador", "Integrar resultados y ejecutar en simulación"):
            for c, req in approved:
                dec = e.submit(req, strategy=c["strategy"], actor="coordinador", reason=c["reason"])
                executed += int(dec.approved)
            for sym, ts in todo.items():
                e.db.kv_set(f"analysed:{sym}", ts)
            self.set_state("coordinador", "completado", progress=1,
                           message=f"Ciclo terminado: {executed} orden(es) simulada(s)")
        self.bus.publish(dict(kind="cycle", message=f"{len(cands)} señales, {executed} ejecutadas"))
        return dict(signals=len(cands), executed=executed)

    def _regime(self, sym: str) -> dict:
        c = self.e.market.candles(sym, 300)
        cl = c["close"]
        if len(cl) < 210:
            return dict(summary="historial insuficiente")
        e50, e200 = ta.ema(cl, 50)[-1], ta.ema(cl, 200)[-1]
        atrp = ta.atr(c["high"], c["low"], cl, 14)[-1] / cl[-1] * 100
        vol_ratio = c["volume"][-1] / ta.sma(c["volume"], 20)[-1]
        trend = "alcista" if cl[-1] > e50 > e200 else "bajista" if cl[-1] < e50 < e200 else "lateral"
        return dict(trend=trend, atr_pct=round(atrp, 2), vol_ratio=round(vol_ratio, 2),
                    summary=f"tendencia {trend}, volatilidad {atrp:.2f} %, volumen x{vol_ratio:.1f}")

    def _signals(self, sym: str, candle_ts: int) -> list[dict]:
        e = self.e
        st, p, _ = e.active_strategy(sym)
        c = e.market.candles(sym, max(600, st.warmup(p) + 50))
        i = len(c["close"]) - 1
        if i < st.warmup(p):
            return []
        ind = st.prepare(c, p)
        price = float(c["close"][i])
        out = []
        has_open = e.db.one("SELECT 1 FROM trades WHERE symbol=? AND status='OPEN'", (sym,))
        if has_open:
            why = st.exit(ind, i, p)
            if why:
                out.append(dict(action="SELL", symbol=sym, price=price, stop=0.0, tp=0.0, reason=why))
        else:
            en = st.entry(ind, i, p)
            if en:
                out.append(dict(action="BUY", symbol=sym, price=price, stop=float(en[0]), tp=float(en[1]),
                                reason=en[2]))
        for o in out:
            o.update(strategy=st.name, client_id=f"{sym}:{st.name}:{candle_ts}:{o['action']}")
            cur = e.db.execute("INSERT INTO signals(ts,symbol,action,strategy,price,stop,take_profit,reason,decision)"
                               " VALUES(?,?,?,?,?,?,?,?, 'pendiente')",
                               (candle_ts, sym, o["action"], st.name, price, o["stop"], o["tp"], o["reason"]))
            o["signal_id"] = cur.lastrowid
        return out

    # ---------- Ingeniero: backtesting y optimización ----------
    def trigger_backtest(self, symbol: str, strategy: str | None = None):
        return self._spawn(self.run_backtest(symbol, strategy))

    async def run_backtest(self, symbol: str, strategy: str | None = None) -> list[dict]:
        e = self.e
        names = [strategy] if strategy else list(STRATEGIES)
        loop = asyncio.get_running_loop()
        results = []
        async with self.slot("ingeniero", f"Backtest {symbol}"):
            c = e.market.candles(symbol)
            if len(c["close"]) < 500:
                raise ValueError(f"Historial insuficiente para {symbol} ({len(c['close'])} velas)")
            for si, name in enumerate(names):
                st = STRATEGIES[name]
                last = [0.0]

                def prog(k, n, si=si, name=name):
                    frac = (si + k / n) / len(names)
                    if frac - last[0] >= 0.05 or k == n:
                        last[0] = frac
                        loop.call_soon_threadsafe(self.set_state, "ingeniero", "trabajando", None, frac,
                                                  f"{name}: prueba {k}/{n}")
                r = await asyncio.to_thread(walk_forward, c, st, e.s, progress=prog, symbol=symbol)
                last_train = next((f["train"] for f in reversed(r["folds"]) if f["train"]), None)
                e.db.execute("INSERT INTO backtests(ts,symbol,timeframe,strategy,params,in_sample,out_sample,passed,"
                             "data_source) VALUES(?,?,?,?,?,?,?,?,?)",
                             (int(time.time()), symbol, e.s.timeframe, name, json.dumps(r["params"]),
                              json.dumps(last_train), json.dumps(r["out_sample"]), int(r["passed"]),
                              e.market.source_label))
                results.append(dict(strategy=name, **{k: v for k, v in r.items() if k != "folds"}))
            valid = [r for r in results if r["passed"]]
            if valid:
                best = max(valid, key=lambda r: r["out_sample"]["net_pnl"])
                e.db.kv_set(f"active:{symbol}", dict(strategy=best["strategy"], params=best["params"]))
                e.db.audit("ingeniero", "STRATEGY_ACTIVATED", dict(symbol=symbol, strategy=best["strategy"],
                                                                    params=best["params"]))
                self.send("ingeniero", "estratega", f"{symbol}: usar {best['strategy']} (validada en {best['out_sample']['positive_folds']}/"
                                                    f"{best['out_sample']['folds']} tramos, {best['out_sample']['net_pnl']:+.2f} €)")
                msg = f"{symbol}: {best['strategy']} validada"
            else:
                self.send("ingeniero", "coordinador", f"{symbol}: ninguna estrategia supera la validación; "
                                                      "se mantiene la estrategia candidata en simulación")
                msg = f"{symbol}: sin estrategia validada"
            self.set_state("ingeniero", "completado", progress=1, message=msg)
        return results

    # ---------- Consulta opcional a IA externa (con tope) ----------
    async def ask(self, question: str) -> dict:
        ok, why = self.llm.status()
        if not ok:
            return dict(text=why, tokens_in=0, tokens_out=0, cost_eur=0.0, used_llm=False)
        snap = self.e.snapshot()
        ctx = dict(equity=round(snap["equity"], 2), pnl=round(snap["realized"], 2), open=[t["symbol"] for t in snap["open"]],
                   drawdown=round(snap["drawdown_pct"], 2), strategies={k: v["strategy"] for k, v in snap["strategies"].items()},
                   last_signals=[(s["symbol"], s["action"], s["decision"]) for s in snap["signals"][:5]])
        system = ("Eres el coordinador de un sistema de trading SPOT en SIMULACIÓN. Responde en español, breve y "
                  "claro, sin prometer beneficios. No puedes ejecutar órdenes ni cambiar protecciones.")
        async with self.slot("coordinador", "Consulta a IA externa"):
            self.set_state("coordinador", "pensando", message=f"Consultando {self.e.s.llm_model}")
            try:
                r = await asyncio.to_thread(self.llm.ask, "coordinador", system,
                                            f"Estado: {json.dumps(ctx, ensure_ascii=False)}\nPregunta: {question[:1000]}")
            except BudgetExceeded as ex:
                self.set_state("coordinador", "completado", message=str(ex))
                return dict(text=str(ex), tokens_in=0, tokens_out=0, cost_eur=0.0, used_llm=False)
            a = self.agents["coordinador"]
            a["tokens_in"] += r["tokens_in"]
            a["tokens_out"] += r["tokens_out"]
            a["cost_eur"] += r["cost_eur"]
            self.set_state("coordinador", "completado", progress=1, message="Respuesta recibida",
                           tokens_in=r["tokens_in"], tokens_out=r["tokens_out"], cost_eur=r["cost_eur"])
        return dict(r, used_llm=True)
