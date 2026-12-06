"""One-click release: commits everything, tags the current VERSION, pushes. GitHub then builds and publishes."""
import glob, os, re, subprocess, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)

def find_git():
    for p in [os.environ.get("HEARTH_GIT"), "git"]:
        if p:
            try:
                subprocess.run([p, "--version"], capture_output=True, check=True); return p
            except Exception:
                pass
    pats = [os.path.expandvars(r"%LOCALAPPDATA%\GitHubDesktop\app-*\resources\app\git\cmd\git.exe"),
            r"C:\Program Files\Git\cmd\git.exe", r"C:\Program Files (x86)\Git\cmd\git.exe"]
    for pat in pats:
        hits = sorted(glob.glob(pat))
        if hits: return hits[-1]
    sys.exit("Couldn't find Git. Install GitHub Desktop (it includes Git) or Git for Windows, then run this again.")

GIT = find_git()
def git(*a, check=True):
    r = subprocess.run([GIT, *a], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and r.returncode:
        sys.exit("\nGit said:\n" + (r.stderr or r.stdout).strip())
    return (r.stdout or "").strip()

ver = re.search(r'^VERSION\s*=\s*"(.+)"', open("common.py", encoding="utf-8").read(), re.M).group(1)
tag = "v" + ver
log = open("CHANGELOG.md", encoding="utf-8").read()
if not re.search(r"^## \[?%s\]?" % re.escape(ver), log, re.M):
    sys.exit(f"CHANGELOG.md has no section for {ver}. Add '## {ver}' with a few bullet points first.")
if git("tag", "-l", tag):
    sys.exit(f"Version {ver} was already released (tag {tag} exists). Raise VERSION in common.py first.")
if not re.search(r"\w+/\w+", open("assets/release.json").read().replace("OWNER/REPO", "")):
    sys.exit("Run: py set-repo.py YourName/hearth   first.")

print(f"Publishing Hearth {ver} ...")
git("add", "-A")
if git("status", "--porcelain"):
    git("commit", "-m", f"Hearth {ver}")
git("tag", tag)
print("Uploading (a GitHub sign-in window may open the first time) ...")
branch = git("rev-parse", "--abbrev-ref", "HEAD")
git("push", "origin", branch)
git("push", "origin", tag)
print(f"\nDone! GitHub is now building {tag}. In about 5 minutes the website and everyone's Hearth see version {ver}.")
