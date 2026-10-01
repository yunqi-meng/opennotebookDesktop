@echo off
echo Stopping Open Notebook...
rem All Python app processes (desktop/API/worker) run as OpenNotebook.exe,
rem plus the SurrealDB engine and (since the standalone frontend) the bundled
rem node.exe serving port 8502. The launcher exe exits immediately, so killing
rem every OpenNotebook.exe only affects live app processes. Node is killed by
rem port only, so other Node.js apps on this machine are untouched.
taskkill /F /IM OpenNotebook.exe >nul 2>&1
taskkill /F /IM surreal.exe >nul 2>&1
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:":8502 .*LISTENING"') do taskkill /F /PID %%p >nul 2>&1
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:":5055 .*LISTENING"') do taskkill /F /PID %%p >nul 2>&1
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:":8000 .*LISTENING"') do taskkill /F /PID %%p >nul 2>&1
echo Done.
pause
