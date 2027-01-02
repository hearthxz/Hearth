"""Renders icon.svg -> icon.png (512) + icon.ico with Microsoft Edge or Chrome. Needs Pillow."""
import os, subprocess, tempfile
from pathlib import Path
from PIL import Image

HERE = Path(__file__).resolve().parent
SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def browser():
    for base in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        for app in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe"):
            p = Path(os.environ.get(base, "")) / app
            if p.exists():
                return str(p)
    raise SystemExit("Edge or Chrome is needed to render the SVG.")


def small(svg):
    """Below 48 px the glass block turns to mush: only the flame stays, larger."""
    a, b = svg.index("<!-- back edges"), svg.index("<!-- flame")
    c, d = svg.index("<!-- front faces"), svg.index('<rect x="12"')
    return svg[:a] + '<g transform="translate(-166 -148) scale(1.64)">' + svg[b:c] + "</g>" + svg[d:]


def render(svg, size=1024):
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as t:
        page, out = Path(t) / "i.html", Path(t) / "i.png"
        page.write_text(f"<style>*{{margin:0}}svg{{display:block;width:{size}px;height:{size}px}}</style>{svg}", encoding="utf-8")
        subprocess.run([browser(), "--headless=new", f"--user-data-dir={t}/p", "--hide-scrollbars", "--force-device-scale-factor=1",
                        "--default-background-color=00000000", f"--window-size={size},{size}", f"--screenshot={out}", page.as_uri()],
                       check=True, capture_output=True, timeout=60)
        return Image.open(out).convert("RGBA").copy()


def main():
    svg = (HERE / "icon.svg").read_text(encoding="utf-8")
    big, tiny = render(svg), render(small(svg))
    big.resize((512, 512), Image.LANCZOS).save(HERE / "icon.png", optimize=True)
    pics = [(tiny if s < 48 else big).resize((s, s), Image.LANCZOS) for s in SIZES]
    pics[-1].save(HERE / "icon.ico", sizes=[(s, s) for s in SIZES], append_images=pics[:-1])


if __name__ == "__main__":
    main()
