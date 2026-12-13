@echo off
cd /d "%~dp0"
tasklist /FI "IMAGENAME eq Soundpad.exe" | find /I "Soundpad.exe" >nul || start "" "steam://rungameid/629520"
start "" pythonw "%~dp0soundpad_recorder.py"
