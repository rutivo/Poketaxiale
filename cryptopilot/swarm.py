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
from . import learning
from .council import entry_council, features, market_view, position_council, signal_outcomes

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
        self._ctx_cache: dict[str, dict] = {}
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
        """Ciclo completo: análisis → oportunidades y posiciones → consejo con votación → decisión → aprendizaje."""
        e = self.e
        async with self.slot("coordinador", "Planificar ciclo"):
            todo = self.new_candles()
            if not todo:
                self.set_state("coordinador", "completado", progress=1,
                               message="Sin velas nuevas: no hay trabajo que repartir")
                return dict(skipped="sin velas nuevas")
            self.send("coordinador", "analista", f"Analiza {', '.join(todo)} ({reason})")
            self.set_state("coordinador", "esperando", message="Esperando análisis")

        # 1) Analista: mercado de cada par (tendencia, volatilidad, volumen, soportes/resistencias, liquidez)
        ctxs = {}
        async with self.slot("analista", "Analizar mercado"):
            for k, sym in enumerate(todo, 1):
                ctxs[sym] = await asyncio.to_thread(self._context, sym)
                mv = market_view(ctxs[sym]["f"], ctxs[sym]["i"])
                ctxs[sym]["mv"] = mv
                self.set_state("analista", "trabajando", progress=k / len(todo),
                               message=f"{sym}: tendencia {mv['trend']}, volatilidad {mv.get('atr_pct', 0):.2%}")
            self.send("analista", "estratega", "; ".join(f"{s}: {c['mv']['trend']}" for s, c in ctxs.items()))
            self.set_state("analista", "completado", progress=1)

        # 2) Estratega: oportunidades de compra y posiciones abiertas que revisar
        cases = []
        async with self.slot("estratega", "Buscar oportunidades y revisar posiciones"):
            for k, (sym, cx) in enumerate(ctxs.items(), 1):
                self.set_state("estratega", "pensando", progress=(k - 1) / len(ctxs), message=f"Evaluando {sym}")
                cases += await asyncio.to_thread(self._cases, sym, cx, todo[sym])
            n_buy = sum(1 for c in cases if c["type"] == "entrada")
            n_pos = len(cases) - n_buy
            msg = f"{n_buy} oportunidad(es) de compra, {n_pos} posición(es) que revisar"
            if cases:
                self.send("estratega", "ingeniero", msg)
            else:
                self.send("estratega", "coordinador", "Ninguna oportunidad cumple las reglas: no operar")
            self.set_state("estratega", "completado", progress=1, message=msg)

        executed = 0
        if cases:
            # 3) Ingeniero: tamaño, comisiones, recorrido y escenarios A/B/C de cada caso
            async with self.slot("ingeniero", "Calcular tamaño, costes y escenarios"):
                for k, cs in enumerate(cases, 1):
                    await asyncio.to_thread(self._verdict, cs, ctxs[cs["symbol"]])
                    self.set_state("ingeniero", "trabajando", progress=k / len(cases))
                self.send("ingeniero", "auditor", "Cálculos listos para revisión de riesgo")
                self.set_state("ingeniero", "completado", progress=1)
            # 4) Auditor: límites de riesgo (puede vetar)
            async with self.slot("auditor", "Revisar riesgo y protección del capital"):
                vetos = sum(1 for cs in cases if cs["verdict"]["votes"]["auditor"].get("veto"))
                for cs in cases:
                    v = cs["verdict"]["votes"]["auditor"]
                    if v.get("veto"):
                        self.send("auditor", "coordinador", f"{cs['symbol']}: {v['text']}")
                self.send("auditor", "coordinador", f"{len(cases) - vetos} caso(s) sin veto, {vetos} vetado(s)")
                self.set_state("auditor", "completado", progress=1)
            # 5) Coordinador: integra los votos, decide, registra y ejecuta en simulación
            async with self.slot("coordinador", "Consejo: decidir y registrar"):
                for cs in cases:
                    executed += await asyncio.to_thread(self._decide, cs, ctxs[cs["symbol"]])
                self.set_state("coordinador", "trabajando", message=f"{executed} acción(es) ejecutada(s)")

        async with self.slot("coordinador", "Aprender de decisiones anteriores"):
            outs = {s: c["out"] for s, c in self._ctx_cache.items()}
            learned = await asyncio.to_thread(learning.evaluate, e, outs)
            for sym, ts in todo.items():
                e.db.kv_set(f"analysed:{sym}", ts)
            self.set_state("coordinador", "completado", progress=1,
                           message=f"Ciclo terminado: {executed} acción(es); {learned} decisión(es) evaluada(s)")
        self.bus.publish(dict(kind="cycle", message=f"{len(cases)} caso(s) en consejo, {executed} acción(es)"))
        return dict(signals=len(cases), executed=executed, cases=len(cases))

    def _context(self, sym: str) -> dict:
        e = self.e
        st, p, validated = e.active_strategy(sym)
        c = e.market.candles(sym)
        key = (int(c["ts"][-1]) if len(c["ts"]) else 0, st.name, json.dumps(p, sort_keys=True))
        cached = self._ctx_cache.get(sym)
        if cached and cached["key"] == key:
            return cached
        ind = st.prepare(c, p)
        out = signal_outcomes(c, st, p, e.s, ind)
        out["ts"] = c["ts"]
        cx = dict(key=key, c=c, st=st, p=p, ind=ind, f=features(c, e.s), out=out, i=len(c["close"]) - 1,
                  validated=validated)
        self._ctx_cache[sym] = cx
        return cx

    def _cases(self, sym: str, cx: dict, candle_ts: int) -> list[dict]:
        e, st, p, ind, i = self.e, cx["st"], cx["p"], cx["ind"], cx["i"]
        if i < st.warmup(p):
            return []
        price = float(cx["c"]["close"][i])
        t = e.db.one("SELECT * FROM trades WHERE symbol=? AND status='OPEN' AND mode='paper'", (sym,))
        if t:
            return [dict(type="gestion", symbol=sym, trade=t, price=price, candle_ts=candle_ts,
                         exit_signal=st.exit(ind, i, p))]
        en = st.entry(ind, i, p)
        if not en:
            return []
        cid = f"{sym}:{st.name}:{candle_ts}:BUY"
        cur = e.db.execute("INSERT INTO signals(ts,symbol,action,strategy,price,stop,take_profit,reason,decision)"
                           " VALUES(?,?,?,?,?,?,?,?, 'pendiente')",
                           (candle_ts, sym, "BUY", st.name, price, float(en[0]), float(en[1]), en[2]))
        return [dict(type="entrada", symbol=sym, price=price, stop=float(en[0]), tp=float(en[1]), reason=en[2],
                     client_id=cid, signal_id=cur.lastrowid, candle_ts=candle_ts)]

    def _verdict(self, cs: dict, cx: dict) -> None:
        e, s = self.e, self.e.s
        if cs["type"] == "entrada":
            req = OrderRequest(cs["client_id"], cs["symbol"], "BUY", cs["price"], cs["stop"], cs["tp"],
                               ts=int(time.time()))
            dec = e.risk.evaluate(req, e.account(cs["client_id"]))
            cs["req"] = req
            cs["verdict"] = entry_council(cx["f"], cx["out"], cx["i"], cs["price"], cs["stop"], cs["tp"], dec, s)
        else:
            trail = cx["ind"].get("trail")
            cs["verdict"] = position_council(cx["f"], cx["i"], cs["trade"], s, cs["exit_signal"],
                                             float(trail[cx["i"]]) if trail is not None else None)

    def _decide(self, cs: dict, cx: dict) -> int:
        e, v, sym = self.e, cs["verdict"], cs["symbol"]
        did = e.record_decision(sym, cs["candle_ts"], cx["st"].name, cs["price"], v)
        coord = v["votes"]["coordinador"]["text"]
        quiet = v["action"] == "MANTENER"
        if not quiet:
            for who in ("analista", "estratega", "ingeniero"):
                self.bus.publish(dict(kind="message", agent=who, target="coordinador",
                                      message=f"{sym}: {v['votes'][who]['text']}"))
        self.bus.publish(dict(kind="decision", agent="coordinador", message=f"{sym} → {coord}", target=sym))
        if cs["type"] == "entrada":
            ok = v["action"] == "COMPRAR"
            done = 0
            if ok:
                d = e.submit(cs["req"], strategy=cx["st"].name, actor="coordinador", reason=cs["reason"],
                             decision_id=did)
                done = int(d.approved)
                why = d.reason
            else:
                why = coord
            e.db.execute("UPDATE signals SET decision=?, decision_reason=? WHERE id=?",
                         ("aprobada" if done else "rechazada", why, cs["signal_id"]))
            return done
        t, act = cs["trade"], v["action"]
        done = 0
        if v.get("new_stop"):
            done += int(e.broker.raise_stop(t["id"], v["new_stop"]))
        if act == "CERRAR":
            done += int(e.submit(OrderRequest(f"{sym}:close:{cs['candle_ts']}", sym, "SELL", cs["price"]),
                                 actor="coordinador", reason=coord[:120]).approved)
        elif act in ("REDUCIR", "VENDER PARCIAL"):
            done += int(e.submit(OrderRequest(f"{sym}:part:{cs['candle_ts']}", sym, "SELL", cs["price"]),
                                 actor="coordinador", reason=coord[:120], fraction=0.5).approved)
        return done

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
