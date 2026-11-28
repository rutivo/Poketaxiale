#!/bin/bash
# CryptoPilot AI - arranque en Mac/Linux (modo simulación, sin dinero real)
cd "$(dirname "$0")" || exit 1
echo "CryptoPilot AI - modo simulación, sin dinero real"
PY=$(command -v python3 || command -v python)
if [ -z "$PY" ]; then
  echo "No se encuentra Python 3. Instálalo desde https://www.python.org/downloads/ y vuelve a abrir este archivo."
  read -r -p "Pulsa Intro para salir"; exit 1
fi
if [ ! -x .venv/bin/python ]; then
  echo "Preparando por primera vez, tarda 1-2 minutos..."
  "$PY" -m venv .venv || { echo "Error creando el entorno"; read -r; exit 1; }
fi
.venv/bin/python -m pip install -q --disable-pip-version-check -r requirements.txt || { echo "Error instalando componentes"; read -r; exit 1; }
URL="http://127.0.0.1:${CP_PORT:-8000}"
echo "Panel: $URL  (deja esta ventana abierta; para cerrar: Ctrl+C)"
( sleep 3; (command -v open >/dev/null && open "$URL") || (command -v xdg-open >/dev/null && xdg-open "$URL") ) >/dev/null 2>&1 &
exec .venv/bin/python -m uvicorn cryptopilot.api:app --host 127.0.0.1 --port "${CP_PORT:-8000}"
