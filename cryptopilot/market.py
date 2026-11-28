"""Datos de mercado: API pública del exchange vía CCXT (sin claves) o serie sintética determinista para demo/pruebas.

Solo se guardan velas CERRADAS. Si el exchange falla, NO se cambia a datos sintéticos en silencio.
"""
from __future__ import annotations

import os
import time
import zlib

import numpy as np

from .config import TF_SECONDS, Settings
from .db import DB

SYNTH_ANCHOR = 1767225600  # 2026-01-01 UTC


def synthetic_ohlcv(symbol: str, tf_s: int, start_ts: int, end_ts: int) -> list[tuple]:
    """Serie determinista con cambios de régimen (tendencia/lateral/volátil). Misma salida para el mismo rango."""
    seed = zlib.crc32(symbol.encode())
    n_total = (end_ts - SYNTH_ANCHOR) // tf_s
    if n_total <= 0:
        return []
    rng = np.random.default_rng(seed)
    base = 60000.0 if "BTC" in symbol else 3000.0 if "ETH" in symbol else 100.0
    regime_len = 300
    n_reg = n_total // regime_len + 1
    drifts = rng.choice([0.0004, -0.0003, 0.0, 0.0001], size=n_reg, p=[0.3, 0.25, 0.3, 0.15])
    vols = rng.choice([0.004, 0.007, 0.012], size=n_reg, p=[0.4, 0.4, 0.2])
    idx = np.arange(n_total) // regime_len
    r = rng.standard_normal(n_total) * vols[idx] + drifts[idx]
    close = base * np.exp(np.cumsum(r))
    open_ = np.concatenate(([base], close[:-1]))
    wick = np.abs(rng.standard_normal((2, n_total))) * vols[idx] * 0.6
    high = np.maximum(open_, close) * (1 + wick[0])
    low = np.minimum(open_, close) * (1 - wick[1])
    vol = np.exp(rng.standard_normal(n_total) * 0.4) * (1 + 40 * np.abs(r)) * (10 if "BTC" in symbol else 100)
    out = []
    for k in range(n_total):
        t = SYNTH_ANCHOR + k * tf_s
        if start_ts <= t and t + tf_s <= end_ts:
            out.append((t, float(open_[k]), float(high[k]), float(low[k]), float(close[k]), float(vol[k])))
    return out


class MarketData:
    def __init__(self, db: DB, s: Settings):
        self.db, self.s = db, s
        self.tf_s = TF_SECONDS[s.timeframe]
        self._ex = None
        self.last_error: str | None = None

    @property
    def source_label(self) -> str:
        return "Datos sintéticos (demo)" if self.s.data_source == "synthetic" else f"{self.s.exchange.capitalize()} (datos reales)"

    def _exchange(self):
        if self._ex is None:
            import ccxt  # import diferido: no se necesita en modo sintético
            # Solo mercados SPOT: no se cargan futuros ni margen
            opts = {"enableRateLimit": True, "options": {"defaultType": "spot", "fetchMarkets": {"types": ["spot"]}}}
            proxy = os.getenv("HTTPS_PROXY") or os.getenv("https_proxy")
            if proxy:  # CCXT ignora las variables de entorno estándar; se respetan explícitamente
                opts["httpsProxy"] = proxy
            ex = getattr(ccxt, self.s.exchange)(opts)
            if self.s.exchange == "binance" and os.getenv("CP_BINANCE_MIRROR", "1") == "1":
                # Servidor oficial de solo datos públicos: evita bloqueos por país de api.binance.com
                pub = ex.urls["api"].get("public", "")
                ex.urls["api"]["public"] = pub.replace("api.binance.com", "data-api.binance.vision")
            ca = os.getenv("REQUESTS_CA_BUNDLE") or os.getenv("SSL_CERT_FILE")
            if ca and hasattr(ex, "session"):
                ex.session.verify = ca
            self._ex = ex
        return self._ex

    def last_ts(self, symbol: str) -> int | None:
        r = self.db.one("SELECT MAX(ts) m FROM candles WHERE symbol=? AND timeframe=?", (symbol, self.s.timeframe))
        return r["m"] if r and r["m"] is not None else None

    def update(self, symbol: str, now: float | None = None) -> int:
        """Descarga velas cerradas nuevas. Devuelve cuántas se añadieron."""
        now = int(now or time.time())
        last = self.last_ts(symbol)
        since = (last + self.tf_s) if last else now - self.s.history_bars * self.tf_s
        if self.s.data_source == "synthetic":
            rows = synthetic_ohlcv(symbol, self.tf_s, since, now)
        else:
            rows = []
            ex = self._exchange()
            cursor = since * 1000
            for _ in range(10):  # paginación acotada
                batch = ex.fetch_ohlcv(symbol, self.s.timeframe, since=cursor, limit=1000)
                if not batch:
                    break
                rows += [(int(b[0] // 1000), *map(float, b[1:6])) for b in batch]
                cursor = int(batch[-1][0]) + self.tf_s * 1000
                if len(batch) < 1000:
                    break
            rows = [r for r in rows if r[0] + self.tf_s <= now]  # solo velas cerradas
        if rows:
            self.db.executemany("INSERT OR IGNORE INTO candles VALUES(?,?,?,?,?,?,?,?)",
                                [(symbol, self.s.timeframe, *r) for r in rows])
        self.last_error = None
        return len(rows)

    def candles(self, symbol: str, limit: int | None = None) -> dict:
        limit = limit or self.s.history_bars
        rows = self.db.query("SELECT ts,open,high,low,close,volume FROM candles WHERE symbol=? AND timeframe=? "
                             "ORDER BY ts DESC LIMIT ?", (symbol, self.s.timeframe, limit))[::-1]
        cols = ("ts", "open", "high", "low", "close", "volume")
        return {k: np.asarray([r[k] for r in rows], dtype=float) for k in cols}

    def last_price(self, symbol: str) -> float | None:
        r = self.db.one("SELECT close FROM candles WHERE symbol=? AND timeframe=? ORDER BY ts DESC LIMIT 1",
                        (symbol, self.s.timeframe))
        return r["close"] if r else None
