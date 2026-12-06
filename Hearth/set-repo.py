"""Point Hearth's updater and website at your GitHub repo:  py set-repo.py YourName/hearth"""
import json, re, sys
if len(sys.argv) != 2 or not re.fullmatch(r"[\w.-]+/[\w.-]+", sys.argv[1]):
    sys.exit("Usage: py set-repo.py OWNER/REPO   (for example: py set-repo.py vidmi/hearth)")
repo = sys.argv[1]
json.dump({"repo": repo}, open("assets/release.json", "w"), indent=1)
open("site/config.js", "w").write('window.HEARTH_REPO = "%s";\n' % repo)
print("Done. Repo set to", repo)
