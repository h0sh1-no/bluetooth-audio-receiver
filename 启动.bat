@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动 蓝牙音频接收器 ...
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw run.pyw
) else (
    python -m bt_audio_receiver
)
