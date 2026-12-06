@echo off
REM Builds Hearth.exe (folder build = fast startup) into dist\Hearth\
py -m pip install -r requirements.txt || goto :eof
py -m PyInstaller --noconsole --noconfirm --name Hearth --icon assets\icon.ico ^
  --add-data "assets;assets" hearth.py
echo.
echo Done: dist\Hearth\Hearth.exe
