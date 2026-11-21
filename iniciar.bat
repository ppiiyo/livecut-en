@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
title Clipador GTA 6
:loop
.venv\Scripts\python.exe -m clipper.main %*
echo.
echo Clipador parou. Reiniciando em 10 segundos (feche a janela para sair)...
timeout /t 10 >nul
goto loop
