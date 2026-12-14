@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "venv=%~dp0.venv"
set "interpreter=%venv%\Scripts\python.exe"

if exist "%venv%\" goto launch
set "bootstrap=py -3"
%bootstrap% -I -c "import sys, venv; sys.exit(sys.version_info < (3, 10))" >nul 2>&1
if not errorlevel 1 goto create
set "bootstrap=python"
%bootstrap% -I -c "import sys, venv; sys.exit(sys.version_info < (3, 10))" >nul 2>&1
if not errorlevel 1 goto create
set "bootstrap=python3"
%bootstrap% -I -c "import sys, venv; sys.exit(sys.version_info < (3, 10))" >nul 2>&1
if not errorlevel 1 goto create
echo ffmatch: install Python 3.10 or newer with venv support 1>&2
exit /b 1

:create
%bootstrap% -I -m venv "%venv%"
if errorlevel 1 exit /b 1

:launch
if not exist "%venv%\pyvenv.cfg" goto incomplete
if not exist "%interpreter%" goto incomplete
"%interpreter%" -I "%~dp0ffmatch\__main__.py" %*
exit /b %errorlevel%

:incomplete
echo ffmatch: incomplete virtual environment at "%venv%". Repair it or move it aside and retry. 1>&2
exit /b 1
