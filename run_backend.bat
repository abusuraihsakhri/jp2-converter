@echo off
cd /d "%~dp0backend"
if not exist venv (
    python -m venv venv
    if errorlevel 1 goto fail
)
call venv\Scripts\activate
if errorlevel 1 goto fail
echo Installing Python dependencies...
python -m pip uninstall -y pyvips-binary
python -m pip install -r requirements.txt
if errorlevel 1 goto fail
powershell -NoProfile -ExecutionPolicy RemoteSigned -File "%~dp0backend\install_vips.ps1"
if errorlevel 1 goto fail
python -c "from converter import _load_vips; _load_vips()"
if errorlevel 1 goto fail
echo Starting backend server...
python main.py
pause
exit /b 0
:fail
echo Backend setup failed. See the error above and README.
pause
exit /b 1
