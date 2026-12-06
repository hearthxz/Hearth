#!/usr/bin/env bash
# Builds Hearth for macOS / Linux into dist/Hearth
set -e
python3 -m pip install -r requirements.txt
python3 -m PyInstaller --noconsole --noconfirm --name Hearth --icon assets/icon.png \
  --add-data "assets:assets" hearth.py
echo "Done: dist/Hearth"
