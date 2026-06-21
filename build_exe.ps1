# 打包 Python 版为单文件 exe（带图标、托盘、winrt 原生模块）。
# 用法：在项目根目录运行  ./build_exe.ps1
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

# 确保依赖
python -m pip install -r requirements.txt
python -m pip install pyinstaller pillow

# 生成图标（如已存在可跳过）
if (-not (Test-Path assets\app.ico)) { python assets\make_icon.py }

# 打包
python -m PyInstaller --noconfirm --clean --onefile --windowed `
    --name BluetoothAudioReceiver `
    --icon assets\app.ico `
    --add-data "assets\app.ico;assets" `
    --add-data "assets\logo.png;assets" `
    --add-data "assets\icons;assets\icons" `
    --add-data "bt_audio_receiver\locales\zh-CN.json;bt_audio_receiver\locales" `
    --add-data "bt_audio_receiver\locales\en.json;bt_audio_receiver\locales" `
    --collect-all winrt `
    --collect-all pystray `
    --collect-all pycaw `
    --collect-all comtypes `
    --collect-all psutil `
    run.pyw

Write-Host "完成：dist\BluetoothAudioReceiver.exe"
