@echo off
setlocal EnableExtensions

rem Builds dist\Timeplanlegger.zip: unzip anywhere and run Timeplanlegger.exe (no Python/Node needed).

cd /d "%~dp0"
set "ROOT=%cd%"
set "PY=%ROOT%\backend\.venv\Scripts\python.exe"

if not exist "%PY%" (
  echo ERROR: backend\.venv is missing. Run start-local.bat once first.
  exit /b 1
)

echo [1/4] Building website...
pushd "%ROOT%\frontend"
set "STATIC_EXPORT=1"
set "NEXT_PUBLIC_API_SAME_ORIGIN=1"
call npm run build
if errorlevel 1 (
  popd
  echo ERROR: website build failed.
  exit /b 1
)
popd

echo [2/4] Installing PyInstaller...
"%PY%" -m pip install --quiet pyinstaller
if errorlevel 1 (
  echo ERROR: could not install PyInstaller.
  exit /b 1
)

echo [3/4] Packaging program...
pushd "%ROOT%\backend"
"%PY%" -m PyInstaller --noconfirm --clean --name Timeplanlegger --console ^
  --distpath "%ROOT%\dist" --workpath "%ROOT%\build\pyinstaller" --specpath "%ROOT%\build" ^
  --add-data "%ROOT%\frontend\out;frontend" ^
  --collect-all ortools --collect-submodules uvicorn ^
  launcher.py
if errorlevel 1 (
  popd
  echo ERROR: packaging failed.
  exit /b 1
)
popd

echo [4/4] Zipping...
if exist "%ROOT%\dist\Timeplanlegger.zip" del "%ROOT%\dist\Timeplanlegger.zip"
tar -a -c -f "%ROOT%\dist\Timeplanlegger.zip" -C "%ROOT%\dist" Timeplanlegger
if errorlevel 1 (
  echo ERROR: zipping failed.
  exit /b 1
)

echo Done: %ROOT%\dist\Timeplanlegger.zip
