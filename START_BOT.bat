@echo off
chcp 65001 > nul
title Futsal Scout Hub — Telegram Bot
echo ===================================================
echo     Запуск Telegram-бота Futsal Scout Hub 5x5
echo ===================================================
cd /d "C:\Users\ersov\.gemini\antigravity\scratch\futsal-scout"

echo [*] Проверяю, не запущена ли прошлая копия бота...
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='python.exe' AND CommandLine LIKE '%%bot.py%%'\" | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }" 2>nul

"C:\Users\ersov\AppData\Local\Programs\Python\Python314\python.exe" -c "import aiogram, PIL" 2>nul
if errorlevel 1 (
    echo [*] Устанавливаю недостающие библиотеки ^(aiogram, pillow^)...
    "C:\Users\ersov\AppData\Local\Programs\Python\Python314\python.exe" -m pip install -r requirements.txt
)

"C:\Users\ersov\AppData\Local\Programs\Python\Python314\python.exe" -u bot.py
pause
