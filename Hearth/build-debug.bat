@echo off
REM Same as build.bat but keeps a console window so you can see errors.
py -m pip install -r requirements.txt || goto :eof
py -m PyInstaller --console --noconfirm --name Hearth-debug --icon assets\icon.ico ^
  --add-data "assets;assets" hearth.py
echo.
echo Done: dist\Hearth-debug\Hearth-debug.exe
