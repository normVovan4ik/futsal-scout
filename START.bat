@echo off
chcp 65001 > nul
title Futsal Scout Hub 5x5
echo ===================================================
echo     Запуск сервера Futsal Scout Hub (3 лиги)...
echo ===================================================
cd /d "C:\Users\ersov\.gemini\antigravity\scratch\futsal-scout"
start http://localhost:8001
"C:\Users\ersov\AppData\Local\Programs\Python\Python314\python.exe" server.py
pause
