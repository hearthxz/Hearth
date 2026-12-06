"""Print the CHANGELOG.md section for a version:  python tools/release_notes.py 2.1.0"""
import re, sys
sys.stdout.reconfigure(encoding="utf-8")
v = sys.argv[1].lstrip("v")
t = open("CHANGELOG.md", encoding="utf-8").read()
m = re.search(r"^## \[?%s\]?[^\n]*\n(.*?)(?=^## |\Z)" % re.escape(v), t, re.S | re.M)
print((m.group(1).strip() if m else "Maintenance release.") + "\n")
