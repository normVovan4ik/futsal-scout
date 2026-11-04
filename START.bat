@echo off
chcp 65001 > nul
title Futsal Scout Server
echo ===================================================
echo     Запуск сервера Futsal Scout Hub...
echo ===================================================
cd /d "C:\Users\ersov\.gemini\antigravity\scratch\futsal-scout"
start http://localhost:8000
"C:\Users\ersov\AppData\Local\Programs\Python\Python314\python.exe" server.py
pause
