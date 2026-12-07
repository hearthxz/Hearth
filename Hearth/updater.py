"""Update checking for Hearth. Always asks the user; never installs by itself."""
import hashlib, json, os, re, subprocess, sys, time, urllib.parse, webbrowser

import packs as P
from common import APP, VERSION, HOME, ASSETS, http, download, AntivirusBlocked, _is_av_block

ALLOWED_HOSTS = ("github.com",)
_cache = {}


def repo():
    """'owner/name' of the GitHub repository that publishes releases (assets/release.json)."""
    try:
        r = json.loads((ASSETS / "release.json").read_text()).get("repo", "")
    except Exception:
        return ""
    return r if re.fullmatch(r"[\w.-]+/[\w.-]+", r) and not r.upper().startswith("OWNER/") else ""


def vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or "")[:4])


def check(force=False):
    r = repo()
    if not r:
        return {"enabled": False, "current": VERSION}
    if not force and "info" in _cache and time.time() - _cache["ts"] < 600:
        return _cache["info"]
    j = http(f"https://api.github.com/repos/{r}/releases/latest",
             headers={"Accept": "application/vnd.github+json"}, timeout=15)
    latest = (j.get("tag_name") or "").lstrip("vV")
    assets = {a["name"]: a["browser_download_url"] for a in j.get("assets", [])}
    exe = assets.get("HearthSetup.exe") or next((u for n, u in assets.items() if n.lower().endswith(".exe")), "")
    info = {"enabled": True, "current": VERSION, "latest": latest, "available": vtuple(latest) > vtuple(VERSION),
            "notes": (j.get("body") or "")[:6000], "url": exe, "sha_url": assets.get("HearthSetup.exe.sha256", ""),
            "page": j.get("html_url") or f"https://github.com/{r}/releases/latest", "name": j.get("name") or latest}
    _cache.update(ts=time.time(), info=info)
    return info


def _host_ok(url):
    u = urllib.parse.urlparse(url)
    return u.scheme == "https" and (u.hostname or "").lower() in ALLOWED_HOSTS


def do_update():
    """Downloads the newest installer (with progress, pausable) and starts it. Windows installs only."""
    job = "update:app"
    try:
        P.setjob(job, "Checking for the latest version…")
        info = check(True)
        if not info.get("available"):
            P.setjob(job, "You're already on the latest version", done=True)
            return
        if not (sys.platform == "win32" and getattr(sys, "frozen", False) and info.get("url")):
            webbrowser.open(info["page"])
            P.setjob(job, "Opened the download page in your browser", done=True)
            return
        if not _host_ok(info["url"]):
            raise RuntimeError("The update isn't hosted where Hearth expects it.")
        if not info.get("sha_url") or not _host_ok(info["sha_url"]):
            raise RuntimeError("This release has no checksum file, so Hearth won't install it. "
                               "Download it from the website instead.")
        ver = re.sub(r"[^0-9A-Za-z.+-]", "", info["latest"])[:32] or "new"
        dest = HOME / "tmp" / f"HearthSetup-{ver}.exe"
        label = f"Hearth {info['latest']}"
        P.setjob(job, f"Downloading {label}", progress=0.0)
        download(info["url"], dest, progress=lambda d, t: P.setjob(
            job, f"Downloading {label} – {d / 1048576:.1f} MB" + (f" of {t / 1048576:.1f} MB" if t else ""),
            progress=(d / t) if t else None))
        try:
            data = dest.read_bytes()
        except OSError as e:          # quarantined right after the download finished
            if isinstance(e, FileNotFoundError) or _is_av_block(e):
                raise AntivirusBlocked(dest.name) from e
            raise
        if len(data) < 1_000_000 or data[:2] != b"MZ":
            raise RuntimeError("The downloaded file doesn't look like the Hearth installer.")
        want = (http(info["sha_url"], raw=True).decode(errors="replace").split() or [""])[0].lower()
        if not re.fullmatch(r"[0-9a-f]{64}", want) or want != hashlib.sha256(data).hexdigest():
            dest.unlink(missing_ok=True)
            raise RuntimeError("The download is corrupted (checksum mismatch). Nothing was installed.")
        P.setjob(job, "Starting the installer – Hearth will restart", done=True)
        try:
            subprocess.Popen([str(dest), "/SILENT", "/SUPPRESSMSGBOXES", "/CLOSEAPPLICATIONS", "/RESTARTAPPLICATIONS"],
                             creationflags=0x00000008 | 0x00000200, close_fds=True)
        except OSError as e:
            if isinstance(e, FileNotFoundError) or _is_av_block(e):
                raise AntivirusBlocked(dest.name) from e
            raise
        P.stop_all_servers()
        time.sleep(1.2)
        os._exit(0)
    except AntivirusBlocked:
        # Usually a false alarm on a brand-new unsigned build (Defender's machine-learning check).
        P.setjob(job, "Update failed: Windows Security blocked the new installer and removed it. "
                      "Hearth is still on your current version. New releases are sometimes flagged by mistake "
                      "for a few hours – try again later, or see Windows Security > Protection history.",
                 done=True, err=True)
    except Exception as e:
        P.fail(job, "Update failed", e)
