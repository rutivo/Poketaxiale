@echo off
chcp 65001 >nul
title CryptoPilot AI (simulacion)
cd /d "%~dp0"
echo.
echo  CryptoPilot AI - modo simulacion, sin dinero real
echo  ------------------------------------------------
where py >nul 2>nul && (set PY=py -3) || (set PY=python)
%PY% --version >nul 2>nul
if errorlevel 1 (
  echo  No se encuentra Python. Instalalo desde https://www.python.org/downloads/
  echo  y marca la casilla "Add Python to PATH". Despues vuelve a abrir este archivo.
  pause
  exit /b 1
)
if not exist ".venv\Scripts\python.exe" (
  echo  Preparando por primera vez, tarda 1-2 minutos...
  %PY% -m venv .venv || (echo  Error creando el entorno & pause & exit /b 1)
)
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt || (echo  Error instalando componentes & pause & exit /b 1)
echo  Abriendo el panel en el navegador: http://127.0.0.1:8000
echo  Deja esta ventana abierta mientras uses la app. Para cerrarla: Ctrl+C o cerrar la ventana.
start "" "http://127.0.0.1:8000"
".venv\Scripts\python.exe" -m uvicorn cryptopilot.api:app --host 127.0.0.1 --port 8000
pause
