"""API FastAPI + panel web estático. Arranque: uvicorn cryptopilot.api:app --host 127.0.0.1 --port 8000"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import learning, phases
from .config import Settings
from .engine import Engine
from .strategy import STRATEGIES
from .swarm import AGENTS, EventBus, Swarm
from . import indicators as ta

log = logging.getLogger("cryptopilot")
WEB = Path(__file__).resolve().parent.parent / "web"


class BacktestIn(BaseModel):
    symbol: str
    strategy: str | None = None


class ConfirmIn(BaseModel):
    confirm: str = ""


class SettingsIn(BaseModel):
    capital: float
    profile: str = "prudente"
    confirm: str = ""


class TestnetKeysIn(BaseModel):
    api_key: str = Field(min_length=20, max_length=128)
    secret: str = Field(min_length=20, max_length=128)


class ToggleIn(BaseModel):
    enabled: bool


class AskIn(BaseModel):
    question: str = Field(min_length=1, max_length=1000)


def create_app(s: Settings | None = None) -> FastAPI:
    s = s or Settings()
    engine = Engine(s)
    bus = EventBus(engine.db)
    state: dict = {}

    async def tick_once() -> None:
        new = 0
        for sym in s.symbols:
            try:
                new += await asyncio.to_thread(engine.market.update, sym)
            except Exception as ex:  # red/exchange: no se opera con datos dudosos
                engine.market.last_error = f"{sym}: {ex}"
                bus.publish(dict(kind="system", state="error", message=f"Datos no disponibles ({sym})"))
        closed = await asyncio.to_thread(engine.protect)
        for c in closed:
            bus.publish(dict(kind="trade", message=f"Cierre {c['symbol']} por {c['reason']}: {c['pnl']:+.2f} €"))
        swarm: Swarm = state["swarm"]
        if not engine.market.last_error and swarm.new_candles():
            await swarm.run_cycle("auto")

    async def loop() -> None:
        swarm: Swarm = state["swarm"]
        first = True
        while True:
            try:
                await tick_once()
                if first:  # primera vez: el Ingeniero valida estrategias si nunca se ha hecho
                    first = False
                    if not engine.db.one("SELECT 1 FROM backtests") and not engine.market.last_error:
                        for sym in s.symbols:
                            swarm.trigger_backtest(sym)
            except Exception as ex:
                engine.db.audit("motor", "LOOP_ERROR", str(ex), level="error")
                log.exception("Error en el bucle")
            await asyncio.sleep(s.tick_seconds)

    @asynccontextmanager
    async def lifespan(app):
        state["swarm"] = Swarm(engine, bus)
        task = asyncio.create_task(loop()) if s.autostart else None
        yield
        if task:
            task.cancel()

    app = FastAPI(title="CryptoPilot AI", lifespan=lifespan)
    app.state.engine, app.state.bus, app.state.s, app.state.state = engine, bus, s, state

    @app.middleware("http")
    async def auth(request: Request, call_next):
        if s.api_token and request.url.path.startswith("/api"):
            tok = request.headers.get("x-token") or request.query_params.get("token") or ""
            if not hmac.compare_digest(tok, s.api_token):
                return JSONResponse({"detail": "No autorizado"}, status_code=401)
        return await call_next(request)

    def sw() -> Swarm:
        return state["swarm"]

    @app.get("/")
    def index():
        return FileResponse(WEB / "index.html")

    @app.get("/api/state")
    def get_state():
        snap = engine.snapshot()
        llm = sw().llm
        llm_ok, llm_msg = llm.status()
        spent = llm.month_spent_eur()
        return dict(
            **snap, mode="SIMULACIÓN", live_trading=False,
            swarm=dict(status=sw().status, agents=list(sw().agents.values()), active=sw().active_count(),
                       max_active=s.max_concurrent_agents),
            costs=dict(budget=s.monthly_budget_eur, infra=s.infra_cost_eur, llm_spent=spent,
                       llm_cap=s.llm_budget_eur, total=s.infra_cost_eur + spent, llm_enabled=llm_ok,
                       llm_status=llm_msg, **llm.month_tokens()),
            phase=dict(current=engine.db.kv_get("phase", 1), names=phases.PHASES,
                       criteria=phases.criteria(engine.db, s)),
            symbols=list(s.symbols), timeframe=s.timeframe,
            strategies_available={k: v.label for k, v in STRATEGIES.items()}, server_time=time.time(),
        )

    @app.get("/api/candles")
    def candles(symbol: str, limit: int = 150):
        if symbol not in s.symbols:
            raise HTTPException(404, "Par desconocido")
        c = engine.market.candles(symbol, min(max(limit, 20), 500) + 60)
        st, p, _ = engine.active_strategy(symbol)
        cl = c["close"]
        f = ta.ema(cl, p.get("fast", 12))
        sl = ta.ema(cl, p.get("slow", 26))
        k = min(limit, len(cl))
        rows = [[int(c["ts"][i]), *(round(float(c[x][i]), 6) for x in ("open", "high", "low", "close", "volume"))]
                for i in range(len(cl) - k, len(cl))]
        clean = lambda a: [None if a[i] != a[i] else round(float(a[i]), 6) for i in range(len(cl) - k, len(cl))]
        trades = engine.db.query("SELECT entry_ts, entry_price, exit_ts, exit_price, pnl FROM trades WHERE symbol=? "
                                 "ORDER BY id DESC LIMIT 50", (symbol,))
        return dict(symbol=symbol, candles=rows, ema_fast=clean(f), ema_slow=clean(sl), trades=trades)

    @app.get("/api/events")
    async def events(request: Request):
        q = bus.subscribe()

        async def gen():
            try:
                yield "retry: 3000\n\n"
                while not await request.is_disconnected():
                    try:
                        ev = await asyncio.wait_for(q.get(), 15)
                        yield f"data: {json.dumps(ev, ensure_ascii=False, default=str)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
            finally:
                bus.unsubscribe(q)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/api/history")
    def history(agent: str | None = None, limit: int = 60):
        limit = min(max(limit, 1), 500)
        if agent:
            rows = engine.db.query("SELECT * FROM agent_events WHERE agent=? OR target=? ORDER BY id DESC LIMIT ?",
                                   (agent, agent, limit))
        else:
            rows = engine.db.query("SELECT * FROM agent_events WHERE kind IN ('message','cycle','trade','swarm',"
                                   "'system') ORDER BY id DESC LIMIT ?", (limit,))
        return rows

    @app.post("/api/swarm/{action}")
    async def swarm_action(action: str):
        if action == "pause":
            sw().pause()
        elif action == "resume":
            sw().resume()
        elif action == "stop":
            sw().stop()
        elif action == "run":
            if sw().status != "activo":
                raise HTTPException(409, f"El enjambre está {sw().status}")
            if not sw().new_candles():
                return dict(ok=True, message="Sin velas nuevas: no se repite el análisis (ahorro)")
            sw().trigger_cycle("manual")
        else:
            raise HTTPException(404, "Acción desconocida")
        return dict(ok=True, status=sw().status)

    @app.post("/api/backtest")
    async def backtest(b: BacktestIn):
        if b.symbol not in s.symbols or (b.strategy and b.strategy not in STRATEGIES):
            raise HTTPException(400, "Par o estrategia no válidos")
        sw().trigger_backtest(b.symbol, b.strategy)
        return dict(ok=True, message="El Ingeniero ha empezado el backtest")

    @app.post("/api/emergency")
    def emergency():
        closed = engine.emergency("Botón de emergencia")
        bus.publish(dict(kind="system", state="error", message=f"EMERGENCIA: {len(closed)} posición(es) cerradas"))
        sw().pause()
        return dict(ok=True, closed=closed)

    @app.post("/api/emergency/reset")
    def emergency_reset(c: ConfirmIn):
        if c.confirm != "REARMAR":
            raise HTTPException(400, "Escribe REARMAR para confirmar")
        engine.reset_emergency()
        bus.publish(dict(kind="system", message="Emergencia desactivada manualmente"))
        return dict(ok=True)

    @app.post("/api/settings")
    def settings_(b: SettingsIn):
        if abs(b.capital - s.initial_capital) > 1e-9 and b.confirm != "REINICIAR":
            raise HTTPException(400, "Cambiar el capital reinicia la simulación (lo anterior se archiva). "
                                     "Escribe REINICIAR para confirmar")
        try:
            r = engine.reconfigure(b.capital, b.profile)
        except ValueError as ex:
            raise HTTPException(400, str(ex))
        bus.publish(dict(kind="system", message=f"Ajustes: capital {b.capital:.0f} €, perfil {b.profile} "
                                                f"({r['risk_pct']:.1%} por operación)"
                                                + (" · simulación reiniciada" if r["restarted"] else "")))
        return dict(ok=True, **r)

    @app.post("/api/ask")
    async def ask(a: AskIn):
        return await sw().ask(a.question)

    @app.post("/api/phase/advance")
    def phase_advance(c: ConfirmIn):
        try:
            return dict(ok=True, phase=phases.advance(engine.db, s, c.confirm))
        except PermissionError as ex:
            raise HTTPException(403, str(ex))

    @app.get("/api/audit")
    def audit(limit: int = 50):
        ok, bad = engine.db.verify_audit()
        return dict(chain_ok=ok, first_bad=bad,
                    entries=engine.db.query("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (min(limit, 500),)))

    @app.get("/api/decisions")
    def decisions(limit: int = 30, include_hold: bool = False):
        where = "" if include_hold else "WHERE action != 'MANTENER'"
        rows = engine.db.query(f"SELECT * FROM decisions {where} ORDER BY id DESC LIMIT ?", (min(max(limit, 1), 200),))
        for r in rows:
            for k in ("votes", "alternatives", "stats"):
                r[k] = json.loads(r[k] or "null")
        return rows

    @app.get("/api/learning")
    def learning_summary():
        return learning.summary(engine)

    # ---------- Testnet de Binance (dinero de prueba) ----------
    from .testnet import TestnetError

    @app.get("/api/testnet")
    def testnet_status(check: bool = False):
        return engine.testnet.status(check=check)

    @app.post("/api/testnet/keys")
    def testnet_keys(k: TestnetKeysIn):
        try:
            engine.testnet.save_keys(k.api_key, k.secret)
        except TestnetError as ex:
            raise HTTPException(400, str(ex))
        st = engine.testnet.status(check=True)
        return dict(ok=st["connected"], error=st["error"], balances=st["balances"], symbols=st["symbols"])

    @app.delete("/api/testnet/keys")
    def testnet_keys_delete():
        engine.testnet.delete_keys()
        return dict(ok=True)

    @app.post("/api/testnet/enable")
    def testnet_enable(t: ToggleIn):
        try:
            if t.enabled and not engine.testnet.status(check=True)["connected"]:
                raise TestnetError(engine.testnet.last_error or "No se pudo conectar con el Testnet")
            engine.testnet.set_enabled(t.enabled)
        except TestnetError as ex:
            raise HTTPException(400, str(ex))
        bus.publish(dict(kind="system", message="Espejo en Testnet " + ("activado" if t.enabled else "desactivado")))
        return dict(ok=True, enabled=t.enabled)

    @app.post("/api/testnet/test-order")
    def testnet_test_order():
        try:
            return engine.testnet.test_order()
        except Exception as ex:
            from .testnet import _friendly
            raise HTTPException(400, _friendly(ex))

    @app.get("/api/agents")
    def agents():
        return AGENTS

    if WEB.exists():
        app.mount("/static", StaticFiles(directory=WEB), name="static")
    return app



class _Lazy:
    """`cryptopilot.api:app` se crea al primer uso (evita abrir la BD al importar en pruebas)."""
    _app = None

    async def __call__(self, scope, receive, send):
        if _Lazy._app is None:
            _Lazy._app = create_app()
        await _Lazy._app(scope, receive, send)


app = _Lazy()
