@echo off
setlocal
cd /d "%~dp0"

where pm2.cmd >nul 2>&1
if errorlevel 1 (
    echo ERROR: pm2.cmd is not found in PATH. Install Node.js LTS and run: npm install -g pm2
    pause
    exit /b 1
)

echo Starting/restarting services via PM2...
call pm2.cmd startOrRestart "%~dp0ecosystem.config.js" --update-env
if errorlevel 1 (
    echo ERROR: failed to start services via PM2.
    pause
    exit /b 1
)

echo Saving PM2 process list for autostart...
call pm2.cmd save
if errorlevel 1 (
    echo WARNING: pm2 save failed - autostart task will not restore services after reboot.
)

echo.
echo ========================================
echo  Services via PM2:
echo ========================================
echo.
echo  API local:  http://127.0.0.1:5000/modems
echo  API public: http://YOUR_PUBLIC_IP:5000/modems?key=API_KEY
echo  Proxies:    m01=8080, m02=8081, ..., m20=8099 (modems.json)
echo.
echo  PM2 commands:
echo    pm2 list              - show processes
echo    pm2 logs              - show logs
echo    pm2 restart all       - restart all
echo    pm2 stop all          - stop all
echo    pm2 save              - save process list
echo    pm2 resurrect         - restore from save
echo.
call pm2.cmd list
endlocal
