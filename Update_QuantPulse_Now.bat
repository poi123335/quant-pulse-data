@echo off
chcp 65001 >nul
echo ============================================================================
echo   QuantPulse v5 - US Barbell Convexity Desk One-Click Live Update + GitHub Sync
echo ============================================================================
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\run_premarket_pipeline.ps1"
echo.
echo Done! Open QuantPulse Android App and tap [Sync] to view the latest data.
pause
