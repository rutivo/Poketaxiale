"""Fases del proyecto. Nunca se avanza automáticamente; la operativa real no está implementada."""
from __future__ import annotations

import time

from .config import Settings
from .db import DB

PHASES = {
    1: "Arquitectura y simulación",
    2: "Backtesting con comisiones",
    3: "Paper trading",
    4: "Pruebas en testnet",
    5: "Auditoría de seguridad",
    6: "Operativa real (requiere tu autorización)",
}
CONFIRM_TEXT = "AVANZAR"


def criteria(db: DB, s: Settings) -> list[dict]:
    started = db.kv_get("paper_started")
    weeks = (time.time() - started) / 604800 if started else 0.0
    closed = db.one("SELECT COUNT(*) n, COALESCE(SUM(pnl),0) p FROM trades WHERE mode='paper' AND status='CLOSED'")
    eq = [r["equity"] for r in db.query("SELECT equity FROM equity WHERE ts>=? ORDER BY ts", (started or 0,))]
    peak, dd = 0.0, 0.0
    for e in eq:
        peak = max(peak, e)
        dd = max(dd, 1 - e / peak if peak else 0)
    crit = db.one("SELECT COUNT(*) n FROM audit WHERE level='critical'")["n"]
    oos = db.one("SELECT COUNT(*) n FROM backtests WHERE passed=1")["n"]
    return [
        dict(key="weeks", label="Mínimo 8 semanas de simulación", value=f"{weeks:.1f} semanas", ok=weeks >= 8),
        dict(key="trades", label="Mínimo 100 operaciones registradas", value=str(closed["n"]), ok=closed["n"] >= 100),
        dict(key="pnl", label="Rentabilidad neta positiva", value=f"{closed['p']:.2f} €", ok=closed["p"] > 0),
        dict(key="dd", label=f"Drawdown controlado (≤ {s.max_drawdown_pct:.0%})", value=f"{dd:.1%}",
             ok=bool(eq) and dd <= s.max_drawdown_pct),
        dict(key="errors", label="Cero errores críticos", value=str(crit), ok=crit == 0),
        dict(key="oos", label="Validación fuera de muestra", value=f"{oos} validadas", ok=oos > 0),
    ]


def advance(db: DB, s: Settings, confirm: str) -> int:
    if confirm != CONFIRM_TEXT:
        raise PermissionError(f"Escribe {CONFIRM_TEXT} para confirmar")
    cur = int(db.kv_get("phase", 1))
    if cur >= 5:
        raise PermissionError("La fase 6 (dinero real) no está disponible: requiere tu autorización expresa, "
                              "auditoría y un desarrollo específico. Esta versión no puede operar con dinero real.")
    nxt = cur + 1
    db.kv_set("phase", nxt)
    db.audit("usuario", "PHASE_ADVANCE", dict(from_=cur, to=nxt))
    return nxt
