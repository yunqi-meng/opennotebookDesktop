@echo off
rem Locate the .ps1 by wildcard so this batch works on any code page
rem (a literal Chinese filename in the batch body gets mangled by cmd
rem unless the file is saved in the system's ANSI code page).
set "PS1="
for %%f in ("%~dp0*.ps1") do set "PS1=%%f"
if not defined PS1 (
    echo ERROR: shortcut script .ps1 not found next to this batch file.
    pause
    exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%PS1%"
pause
