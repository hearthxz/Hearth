"""Writes build/version_info.txt (Windows version resource for Hearth.exe) from common.VERSION.

Unsigned exes with no version details (company, product, description) look more like
throwaway malware to antivirus heuristics, so every build carries them.
Usage: python tools/version_info.py   ->  pass --version-file build/version_info.txt to PyInstaller.
"""
import pathlib, re

root = pathlib.Path(__file__).resolve().parent.parent
v = re.search(r'^VERSION\s*=\s*"([^"]+)"', (root / "common.py").read_text(encoding="utf-8"), re.M).group(1)
nums = (tuple(int(x) for x in re.findall(r"\d+", v)) + (0, 0, 0, 0))[:4]

text = f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={nums}, prodvers={nums}, mask=0x3f, flags=0x0, OS=0x40004,
                    fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'Hearth'),
      StringStruct('FileDescription', 'Hearth - Minecraft modpack launcher and home server'),
      StringStruct('FileVersion', '{v}'),
      StringStruct('InternalName', 'Hearth'),
      StringStruct('LegalCopyright', 'Hearth contributors'),
      StringStruct('OriginalFilename', 'Hearth.exe'),
      StringStruct('ProductName', 'Hearth'),
      StringStruct('ProductVersion', '{v}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""
out = root / "build" / "version_info.txt"
out.parent.mkdir(exist_ok=True)
out.write_text(text, encoding="utf-8")
print(out)
