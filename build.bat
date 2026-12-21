@echo off
rem Збірка VoiceChanger.exe. Потрібен встановлений Python 3.9+ (з галочкою Add to PATH).
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m PyInstaller --onefile --windowed --name VoiceChanger --collect-all sounddevice voice_changer.py
echo.
echo Готово! Файл: dist\VoiceChanger.exe
pause
