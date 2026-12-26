@echo off
setlocal EnableExtensions DisableDelayedExpansion
title VNC Tunnel Manager
rem Finds a Python with Tkinter and starts the program. If there is none, offers to install it.
set "APP=%~dp0vnc_tunnel_manager.pyw"
set "PROBE=import sys,tkinter;sys.exit(0 if sys.version_info>=(3,9) else 3)"
rem While searching, Python's install manager must not download anything by itself
set "PYTHON_MANAGER_AUTOMATIC_INSTALL=false"
set "PYLAUNCHER_ALLOW_INSTALL="
call :find && exit /b 0

echo.
echo This needs Python 3 with Tkinter, which is not on this PC.
if not exist "%LOCALAPPDATA%\Microsoft\WindowsApps\winget.exe" goto :manual
echo It can be installed now with winget, from python.org, for your user only.
choice /c YN /n /m "Install Python 3.14? [Y/N] "
if errorlevel 2 goto :manual
"%LOCALAPPDATA%\Microsoft\WindowsApps\winget.exe" install --id Python.Python.3.14 --exact --source winget --scope user --silent --disable-interactivity --accept-package-agreements --accept-source-agreements --custom "InstallLauncherAllUsers=0 Include_test=0"
set "RC=%errorlevel%"
call :find && exit /b 0
echo Python is still not available (winget code: %RC%).
:manual
echo Install Python 3 from https://www.python.org/downloads/ and open this file again.
pause
exit /b 1

:find
rem 1) the py launcher: in the PATH and in the two folders where python.org puts it
for %%L in (py.exe) do if not "%%~$PATH:L"=="" call :try_py "%%~$PATH:L" && exit /b 0
call :try_py "%SystemRoot%\py.exe" && exit /b 0
call :try_py "%LOCALAPPDATA%\Programs\Python\Launcher\py.exe" && exit /b 0
rem 2) the usual folders, useful right after installing, when the PATH is still the old one
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*" "%LOCALAPPDATA%\Python\pythoncore-3*" "%ProgramFiles%\Python3*") do call :try_dir "%%~D" && exit /b 0
rem 3) python in the PATH; the Microsoft Store's placeholder answers 9009 and is skipped
for /f "delims=" %%P in ('where python.exe 2^>nul') do call :try_dir "%%~dpP." && exit /b 0
exit /b 1

:try_py
if not exist "%~1" exit /b 1
if not exist "%~dp1pyw.exe" exit /b 1
"%~1" -3 -c "%PROBE%" >nul 2>nul <nul
if not "%errorlevel%"=="0" exit /b 1
start "" "%~dp1pyw.exe" -3 "%APP%"
exit /b 0

:try_dir
if not exist "%~1\pythonw.exe" exit /b 1
"%~1\python.exe" -c "%PROBE%" >nul 2>nul <nul
if not "%errorlevel%"=="0" exit /b 1
start "" "%~1\pythonw.exe" "%APP%"
exit /b 0
