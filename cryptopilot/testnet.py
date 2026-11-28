"""Espejo en el Testnet de Binance (fase 4): cada orden simulada se repite en el Testnet con dinero de prueba.

- La simulación sigue siendo la referencia contable; el Testnet solo verifica la conexión real de órdenes:
  claves, tamaños mínimos, precisión, comisiones, errores, latencia y diferencia de precio.
- SOLO Testnet: se activa el modo sandbox de CCXT y se comprueba que la URL es testnet.binance.vision;
  si no lo es, se niega a operar. No existe ningún camino hacia la Binance real en este módulo.
- Las claves se guardan solo en el PC del usuario (data/secretos-testnet.json, fuera de Git) y nunca se muestran.
"""
from __future__ import annotations

import json
import os
import stat
import threading
import time
from pathlib import Path

from .config import Settings
from .db import DB

TESTNET_HOST = "testnet.binance.vision"
SCHEMA = """
CREATE TABLE IF NOT EXISTS testnet_orders(id INTEGER PRIMARY KEY, ts INTEGER, trade_id INTEGER, symbol TEXT,
  testnet_symbol TEXT, side TEXT, qty REAL, status TEXT, order_id TEXT, fill_price REAL, cost REAL, fee REAL,
  fee_asset TEXT, paper_price REAL, error TEXT, latency_ms INTEGER);
"""


class TestnetError(RuntimeError):
    __test__ = False  # no es una prueba de pytest


class TestnetMirror:
    __test__ = False  # no es una prueba de pytest

    def __init__(self, db: DB, s: Settings, factory=None):
        self.db, self.s = db, s
        self._factory = factory  # inyectable en pruebas: () -> exchange
        self._ex = None
        self._map: dict[str, str | None] = {}
        self._lock = threading.Lock()
        self.last_error: str | None = None
        self.db.conn.executescript(SCHEMA)
        base = Path(s.db_path).parent if s.db_path != ":memory:" else Path(".")
        self.secrets_path = base / "secretos-testnet.json"

    # ---------- Claves (solo en local) ----------
    def _keys(self) -> tuple[str, str] | None:
        k, sec = os.getenv("CP_TESTNET_KEY"), os.getenv("CP_TESTNET_SECRET")
        if k and sec:
            return k, sec
        try:
            d = json.loads(self.secrets_path.read_text())
            return d["api_key"], d["secret"]
        except (OSError, ValueError, KeyError):
            return None

    def save_keys(self, api_key: str, secret: str) -> None:
        api_key, secret = api_key.strip(), secret.strip()
        if not (20 <= len(api_key) <= 128 and 20 <= len(secret) <= 128) or not (api_key + secret).isalnum():
            raise TestnetError("Formato de clave no válido (deben ser letras y números)")
        self.secrets_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.secrets_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(api_key=api_key, secret=secret)))
        try:
            os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        tmp.replace(self.secrets_path)
        self._ex = None
        self.db.audit("usuario", "TESTNET_KEYS_SAVED", dict(key_end=api_key[-4:]))

    def delete_keys(self) -> None:
        try:
            self.secrets_path.unlink()
        except FileNotFoundError:
            pass
        self._ex = None
        self.set_enabled(False)
        self.db.audit("usuario", "TESTNET_KEYS_DELETED", "")

    # ---------- Conexión ----------
    @property
    def enabled(self) -> bool:
        return bool(self.db.kv_get("testnet_enabled", False))

    def set_enabled(self, on: bool) -> None:
        if on and not self._keys():
            raise TestnetError("Primero guarda las claves del Testnet")
        self.db.kv_set("testnet_enabled", bool(on))
        self.db.audit("usuario", "TESTNET_ENABLED" if on else "TESTNET_DISABLED", "")

    def _exchange(self):
        if self._ex is not None:
            return self._ex
        keys = self._keys()
        if not keys:
            raise TestnetError("Sin claves del Testnet")
        if self._factory:
            ex = self._factory()
        else:
            import ccxt
            opts = {"apiKey": keys[0], "secret": keys[1], "enableRateLimit": True,
                    "options": {"defaultType": "spot", "fetchMarkets": {"types": ["spot"]}}}
            proxy = os.getenv("HTTPS_PROXY") or os.getenv("https_proxy")
            if proxy:
                opts["httpsProxy"] = proxy
            ex = ccxt.binance(opts)
            ex.set_sandbox_mode(True)
            ca = os.getenv("REQUESTS_CA_BUNDLE") or os.getenv("SSL_CERT_FILE")
            if ca and hasattr(ex, "session"):
                ex.session.verify = ca
        urls = ex.urls.get("api", {})
        if not all(TESTNET_HOST in str(urls.get(k, "")) for k in ("public", "private")):
            raise TestnetError("Seguridad: la conexión no apunta al Testnet. Operación bloqueada.")
        ex.load_markets()
        self._map = {}
        for sym in self.s.symbols:
            base, quote = sym.split("/")
            self._map[sym] = next((c for c in (sym, f"{base}/USDT") if c in ex.markets), None)
        self._ex = ex
        return ex

    def status(self, check: bool = False) -> dict:
        out = dict(configured=bool(self._keys()), enabled=self.enabled, connected=False, error=self.last_error,
                   symbols={}, balances={})
        if check and out["configured"]:
            try:
                with self._lock:
                    ex = self._exchange()
                    bal = ex.fetch_balance()
                out["connected"] = True
                out["symbols"] = dict(self._map)
                assets = {s.split("/")[0] for s in self._map.values() if s} | {"USDT", "EUR"}
                out["balances"] = {a: bal.get("total", {}).get(a) for a in sorted(assets)
                                   if bal.get("total", {}).get(a) is not None}
                self.last_error = out["error"] = None
            except Exception as e:  # mensaje claro, sin datos sensibles
                self._ex = None
                self.last_error = out["error"] = _friendly(e)
        out["orders"] = self.db.query("SELECT * FROM testnet_orders ORDER BY id DESC LIMIT 20")
        r = self.db.one("SELECT COUNT(*) n, SUM(status='OK') ok, AVG(latency_ms) lat, "
                        "AVG(CASE WHEN status='OK' AND paper_price>0 THEN ABS(fill_price/paper_price-1) END) dev "
                        "FROM testnet_orders")
        out["stats"] = dict(n=r["n"], ok=r["ok"] or 0, latency_ms=r["lat"], avg_price_gap=r["dev"])
        return out

    def test_order(self) -> dict:
        """Valida una orden mínima con el endpoint de prueba de Binance (no se ejecuta)."""
        with self._lock:
            ex = self._exchange()
            sym = next((v for v in self._map.values() if v), None)
            if not sym:
                raise TestnetError("Ningún par de la app existe en el Testnet")
            price = ex.fetch_ticker(sym)["last"]
            m = ex.markets[sym]
            min_cost = (m.get("limits", {}).get("cost", {}) or {}).get("min") or 10
            qty = float(ex.amount_to_precision(sym, max(min_cost * 1.5 / price,
                                                        (m["limits"]["amount"]["min"] or 0))))
            ex.create_order(sym, "market", "buy", qty, None, {"test": True})
        return dict(ok=True, symbol=sym, qty=qty, price=price)

    # ---------- Espejo de órdenes ----------
    def mirror(self, side: str, symbol: str, qty: float, trade_id: int, paper_price: float) -> None:
        """Repite en el Testnet una orden ya ejecutada en simulación. Nunca afecta a la simulación."""
        if not self.enabled:
            return
        t0 = time.time()
        row = dict(ts=int(t0), trade_id=trade_id, symbol=symbol, testnet_symbol=None, side=side, qty=qty,
                   status="ERROR", order_id=None, fill_price=None, cost=None, fee=None, fee_asset=None,
                   paper_price=paper_price, error=None, latency_ms=None)
        try:
            with self._lock:
                ex = self._exchange()
                tsym = self._map.get(symbol)
                row["testnet_symbol"] = tsym
                if not tsym:
                    raise TestnetError(f"{symbol} no existe en el Testnet")
                amount = float(ex.amount_to_precision(tsym, qty))
                if amount <= 0:
                    raise TestnetError("Cantidad por debajo de la precisión mínima")
                if side == "SELL":  # no vender más de lo que hay en el Testnet
                    free = ex.fetch_balance().get("free", {}).get(tsym.split("/")[0]) or 0.0
                    amount = float(ex.amount_to_precision(tsym, min(amount, free)))
                    if amount <= 0:
                        raise TestnetError("Sin saldo del activo en el Testnet para vender")
                o = ex.create_order(tsym, "market", side.lower(), amount)
            fee = o.get("fee") or {}
            row.update(status="OK", order_id=str(o.get("id")), qty=amount, fill_price=o.get("average") or o.get("price"),
                       cost=o.get("cost"), fee=fee.get("cost"), fee_asset=fee.get("currency"))
            self.last_error = None
        except Exception as e:
            row["error"] = _friendly(e)
            self.last_error = row["error"]
            self.db.audit("testnet", "TESTNET_ORDER_ERROR", dict(symbol=symbol, side=side, error=row["error"]),
                          level="error")
        row["latency_ms"] = int((time.time() - t0) * 1000)
        self.db.execute("INSERT INTO testnet_orders(ts,trade_id,symbol,testnet_symbol,side,qty,status,order_id,"
                        "fill_price,cost,fee,fee_asset,paper_price,error,latency_ms) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        tuple(row[k] for k in ("ts", "trade_id", "symbol", "testnet_symbol", "side", "qty", "status",
                                               "order_id", "fill_price", "cost", "fee", "fee_asset", "paper_price",
                                               "error", "latency_ms")))


def _friendly(e: Exception) -> str:
    msg = str(e)
    name = type(e).__name__
    if "451" in msg or "restricted location" in msg:
        return "Binance bloquea esta ubicación (país/servidor)"
    if name in ("AuthenticationError", "PermissionDenied") or "Invalid API-key" in msg or "-2015" in msg:
        return "Claves no válidas o sin permiso de trading en el Testnet"
    if name == "InsufficientFunds":
        return "Saldo insuficiente en el Testnet"
    if name in ("NetworkError", "RequestTimeout", "ExchangeNotAvailable"):
        return "Sin conexión con el Testnet"
    if isinstance(e, TestnetError):
        return msg
    return f"{name}: {msg[:160]}"
