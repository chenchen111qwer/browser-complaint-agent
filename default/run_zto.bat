@echo off
chcp 65001 >nul
cd /d "%~dp0"
start "" pythonw "%~dp0zto_auto_sender.py"
exit
