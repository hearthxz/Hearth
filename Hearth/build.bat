@echo off
REM Builds Hearth.exe (folder build = fast startup) into dist\Hearth\
py -m pip install -r requirements.txt || goto :eof
py tools\version_info.py || goto :eof
py -m PyInstaller --noconsole --noconfirm --name Hearth --icon assets\icon.ico ^
  --version-file build\version_info.txt --add-data "assets;assets" hearth.py
echo.
echo Done: dist\Hearth\Hearth.exe
