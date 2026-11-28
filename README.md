# CryptoPilot AI

Sistema personal de análisis y trading **SPOT** de criptomonedas, **solo en simulación**, con un enjambre de 5 agentes visible en un centro de mando.

> Sin dinero real. Sin apalancamiento. Sin futuros. No se garantiza ningún beneficio.

## Cómo usarla (sin conocimientos técnicos)

1. **Instala Python 3** (gratis) desde <https://www.python.org/downloads/>. En Windows marca la casilla **«Add Python to PATH»**.
2. **Descarga la app**: en GitHub, botón verde **Code → Download ZIP**, y descomprímela en una carpeta.
3. **Ábrela con doble clic**:
   - Windows: `Iniciar-CryptoPilot-Windows.bat`
   - Mac: `Iniciar-CryptoPilot-Mac.command` (la primera vez: clic derecho → Abrir)
   - Linux: `./iniciar.sh`
4. Se abre el panel en el navegador (`http://127.0.0.1:8000`). La primera vez tarda 1–2 minutos: descarga precios reales y **Vega** prueba las estrategias.
5. **Deja la ventana negra abierta**: mientras esté abierta la app vigila el mercado y hace operaciones **simuladas**. Si apagas el ordenador se pausa, y al volver a abrirla sigue donde estaba (los datos se guardan en la carpeta `data/`).

Qué mirar: los robots (pulsa uno para ver qué hace), «Señales detectadas», «Operaciones abiertas», «Historial» y «Fases del proyecto». El botón rojo **Emergencia** cierra todo y bloquea nuevas entradas.

Para acumular las 8 semanas de simulación sin depender de tu ordenador hará falta un servidor (≈ 4,5 €/mes). **No se contrata nada sin tu autorización.**

## Qué dice el estudio con datos reales (Binance, nov. 2026)

Validación en 4 tramos de tiempo consecutivos, nunca vistos al ajustar, con comisiones del 0,10 % y deslizamiento:

| Estrategia | 4 h · 6 pares | 1 h · 6 pares |
|---|---|---|
| Tendencia EMA | −0,06 € (61 op) | −8,87 € (65 op) |
| Reversión RSI | −0,86 € (15 op) | +3,80 € (29 op) |
| Ruptura simple | −8,24 € (127 op) | −12,38 € (256 op) |
| **Ruptura en tendencia + stop dinámico** | **+8,21 € (92 op)** | **+5,35 € (144 op)** |

En el mismo periodo, comprar y mantener perdió entre −9 % y −55 % en 5 de 6 pares. La estrategia «ruptura en tendencia» es la **candidata por defecto** del paper trading. Es prometedora pero **no está demostrada**: ningún par por separado supera aún el listón (3 de 4 tramos positivos). El paper trading sirve justo para confirmarlo o descartarla.

## Capital y riesgo (ajustables en el panel)

En «Riesgo y protecciones → Ajustes de simulación» eliges el capital y el riesgo por operación (0,10–5 €, nunca más del 5 % del capital). La pérdida diaria máxima pasa a ser 4 veces el riesgo. Cambiar el capital reinicia la simulación; lo anterior se archiva.

Cartera simulada con datos reales (6 pares, una sola cuenta, velas de 1 h, 104 días, estrategia candidata):

| Capital | Riesgo/op | Resultado | Por día | Peor día | Caída máx. |
|---|---|---|---|---|---|
| 100 € | 0,50 € | +9,34 € | +0,09 € | −1,50 € | 9,1 % |
| 100 € | 2 € | +9,33 € | +0,09 € | −7,53 € | 10,1 % (salta el freno) |
| 500 € | 2 € | +36,45 € | +0,35 € | −8,00 € | 7,7 % |
| 1.000 € | 2 € | +36,87 € | +0,35 € | −8,00 € | 4,2 % |

Con velas de 4 h la misma estrategia **pierde** (−0,06 €/día con 1.000 €/2 €). Y esos 104 días son los mismos con los que se eligió la estrategia, así que el resultado es optimista. Conclusión: con 100 € subir el riesgo no aporta (lo limita el tamaño máximo de posición); para que 2 € de riesgo tengan efecto hacen falta unos 500 €.

## Arquitectura (mínima, un solo proceso)

```
Navegador (HTML+JS, sin compilación)  ⇄  FastAPI (REST + eventos SSE)
                                            │
   ┌──────────── Enjambre (asyncio, máx. 2 agentes activos) ─────────────┐
   │ Nexo·Coordinador → Atlas·Analista → Orion·Estratega → Égida·Auditor │
   │ Vega·Ingeniero (backtest + optimización con validación fuera de muestra)
   └─────────────────────────────────┬───────────────────────────────────┘
                                     ▼
   Motor de trading ── submit() ──► Motor de RIESGO (puro, sin IA) ──► Bróker simulado
        │  protect(): stop-loss / objetivo / drawdown, aunque el enjambre esté parado
        ▼
   SQLite (velas, operaciones, señales, auditoría encadenada por hash, eventos, costes)
        ▲
   Datos: API pública del exchange vía CCXT (sin claves) · o serie sintética para demo
```

| Módulo | Función |
|---|---|
| `cryptopilot/risk.py` | Única puerta hacia el bróker. Riesgo ≤ min(0,50 €, 0,5 % del capital) **incluyendo comisiones**; stop y objetivo obligatorios; máx. 2 posiciones, 30 % por posición, 60 % de exposición; pérdida diaria 2 €; bloqueo por drawdown 10 %; anti‑duplicados (id único + índice SQL); rechaza si las comisiones se comen el objetivo. Las ventas siempre se permiten. |
| `cryptopilot/engine.py` | Ejecución simulada, protecciones, botón de emergencia (cierra todo y bloquea). |
| `cryptopilot/strategy.py` | 3 estrategias solo‑largo: tendencia EMA, reversión RSI/Bollinger, ruptura Donchian. Mismo código en backtest y en vivo. |
| `cryptopilot/backtest.py` | Comisiones + deslizamiento, ejecución en la apertura siguiente (sin mirar al futuro), stop prioritario. Optimiza en el 70 % y **valida en el 30 % no visto**; solo se activa una estrategia si supera esa validación. |
| `cryptopilot/swarm.py` | Agentes con estados reales (trabajando, pensando, comunicando, esperando, completado, error). Cada estado se emite donde ocurre el trabajo. No repite análisis si no hay vela nueva. |
| `cryptopilot/llm.py` | IA externa **opcional y desactivada** (Claude Haiku 5.5). Solo texto, nunca órdenes. Tope mensual comprobado *antes* de cada llamada. |
| `cryptopilot/phases.py` | Fases 1‑6. Nunca avanza sola; la 6 (dinero real) está bloqueada en código. |

## Presupuesto mensual (tope 15 €)

| Concepto | Coste | Nota |
|---|---|---|
| Servidor | 0–5 € | VPS pequeño (~4,5 €/mes) o gratis en tu PC / capa gratuita. Configurable con `CP_INFRA_EUR`. |
| Datos de mercado | 0 € | API pública, sin claves. |
| IA externa | 0 € por defecto | Tope `CP_LLM_BUDGET_EUR` (2 €). Haiku 5.5: 0,10 $/0,50 $ por millón de tokens → una consulta ≈ 0,0003 €. |
| **Total previsto** | **≈ 4,5 €** | La app se niega a arrancar si infraestructura + IA > 15 €. |

## Binance vs Kraken (spot)

| | Binance | Kraken |
|---|---|---|
| Comisión base | 0,10 % por lado | 0,25 % maker / 0,40 % taker |
| Coste ida+vuelta en 25 € | ≈ 0,05 € | ≈ 0,16 € (taker) |
| Testnet spot | Sí | No pública (solo futuros) |
| Pares en EUR | Sí | Sí |

Notas: Kraken solo entrega las últimas 720 velas por intervalo (poco para backtesting). Para leer datos de Binance la app usa su servidor oficial de solo datos públicos `data-api.binance.vision`, que evita bloqueos por país (`CP_BINANCE_MIRROR=0` para desactivarlo).

**Recomendación:** Binance para simulación y testnet (comisiones ~3 veces menores, decisivo con 100 €). Antes de la fase 6 hay que verificar comisiones vigentes y situación regulatoria en tu país (MiCA). Para cambiar: `CP_EXCHANGE=kraken CP_FEE=0.004`.

## Arrancar

```bash
pip install -r requirements.txt
# Demo sin internet (datos sintéticos, claramente marcados en el panel):
CP_DATA=synthetic uvicorn cryptopilot.api:app --host 127.0.0.1 --port 8000
# Datos reales de Binance (sin claves, solo lectura pública):
uvicorn cryptopilot.api:app --host 127.0.0.1 --port 8000
```
Abrir `http://127.0.0.1:8000`. En un servidor, usar `CP_API_TOKEN=<clave larga>` y entrar con `?token=…`, o acceder por túnel SSH.

Pruebas: `python -m pytest -q`

## Variables útiles

`CP_SYMBOLS` (BTC/EUR,ETH/EUR) · `CP_TIMEFRAME` (1h) · `CP_TICK_SECONDS` (120) · `CP_DB` · `CP_LLM=1` para activar IA externa (requiere `ANTHROPIC_API_KEY` en el entorno, nunca en el código).

## Fases y requisitos antes de dinero real

1 Arquitectura y simulación · 2 Backtesting · 3 Paper trading · 4 Testnet · 5 Auditoría · 6 Real (solo con tu autorización).
Requisitos que el panel comprueba: ≥ 8 semanas, ≥ 100 operaciones, beneficio neto > 0, drawdown ≤ 10 %, 0 errores críticos, validación fuera de muestra. Esta versión **no tiene bróker real**: no puede operar con dinero aunque se cumplan.
