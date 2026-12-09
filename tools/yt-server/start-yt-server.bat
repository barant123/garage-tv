@echo off
rem Garage TV YouTube helper. Change the token below, then double-click this file.
set GTV_TOKEN=change-me-to-a-long-random-word
cd /d "%~dp0"
python yt_server.py
pause
