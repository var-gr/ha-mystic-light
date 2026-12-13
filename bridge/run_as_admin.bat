@echo off
:: Launches the MSI Mystic Light Bridge with Administrator privileges so it can
:: communicate with MSI Center's Mystic_Light_Service via MysticLight_SDK_x64.dll.
setlocal
net session >nul 2>&1
if %errorlevel% neq 0 (
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -ArgumentList '%*' -Verb RunAs"
    exit /b
)
cd /d "%~dp0"
python msi_bridge.py %*
pause
