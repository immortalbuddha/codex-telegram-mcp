@echo off
setlocal
chcp 65001 >nul
set "pycmd=py -3.12"
py -3.12 -V >nul 2>nul && goto run
set "pycmd=py -3"
py -3 -c "import tomllib" >nul 2>nul && goto run
set "pycmd=python"
python -c "import tomllib" >nul 2>nul && goto run
echo Install Python 3.12 from https://www.python.org/downloads/windows/ and run install.cmd again.
pause
exit /b 1
:run
%pycmd% -I -B -X utf8 "%~dp0install.py"
set "result=%errorlevel%"
pause
exit /b %result%
