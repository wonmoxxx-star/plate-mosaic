@echo off
rem plate-mosaic-pro launcher (console hidden)
start "" /min powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0app\PlateMosaic.ps1"
