#!/usr/bin/env python3
"""
Hearth - modded Minecraft launcher with built-in home servers.
Install Modrinth / CurseForge packs or build your own instance, sign in with Microsoft, play,
change your skin, and host a server for the same pack on your own PC.

Run:   python hearth.py
Needs: Python 3.9+. Optional: `pip install pywebview` for a native window.
"""
import base64, hmac, json, os, re, secrets, shutil, subprocess, sys, threading, time, urllib.parse, webbrowser
from collections import deque
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

import auth, mclaunch, packs as P
import common
import updater
import presence
import manage
from common import APP, HOME, PACKS, SKINS, cfg

SLUG_RE = P.SLUG_RE
# Per-run secret for the local API. Only the page Hearth itself serves at "/" knows it, so another
# website open in a browser can't drive the API (CSRF), even though it can reach 127.0.0.1.
API_TOKEN = secrets.token_urlsafe(32)
PLAY_ONCE = []                     # slug from a --play desktop shortcut; the UI may auto-launch it once
UI_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
          "img-src 'self' https: data: blob:; media-src 'self' blob: data:; font-src 'self' data:; "
          "connect-src 'self'; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'; "
          "frame-ancestors 'none'")


def asset(name):
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
    return base / "assets" / name


# --------------------------------------------------------------- the game
games = {}          # key -> {"proc", "log", "n", "t0"}


def gkey(slug, vanilla):
    return slug + (":vanilla" if vanilla else "")


WINDOW = {"w": None}
READY_MARKS = ("Sound engine started", "OpenAL initialized")


def _hwnd_for(pid=None, title=None):
    """Windows only: visible top-level window of a process (or with an exact title)."""
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _):
        if not u.IsWindowVisible(hwnd):
            return True
        n = u.GetWindowTextLengthW(hwnd)
        if not n:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        u.GetWindowTextW(hwnd, buf, n + 1)
        if title is not None and buf.value == title:
            found.append(hwnd)
        if pid is not None:
            p = wintypes.DWORD()
            u.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
            if p.value == pid:
                found.append(hwnd)
        return True
    u.EnumWindows(cb, 0)
    return found[0] if found else None


def minimize_window():
    try:
        WINDOW["w"].minimize()
        return
    except Exception:
        pass
    if sys.platform == "win32":
        try:
            import ctypes
            h = _hwnd_for(title=APP)
            if h:
                ctypes.windll.user32.ShowWindow(h, 6)       # SW_MINIMIZE
        except Exception:
            pass


def close_window():
    try:
        WINDOW["w"].destroy()
        return True
    except Exception:
        pass
    if sys.platform == "win32":
        try:
            import ctypes
            h = _hwnd_for(title=APP)
            if h:
                ctypes.windll.user32.PostMessageW(h, 0x0010, 0, 0)   # WM_CLOSE
                return True
        except Exception:
            pass
    return False


def game_ready(g):
    """The game has reached its main menu: do what the user chose in Settings."""
    if g.get("ready"):
        return
    g["ready"] = True
    mode = cfg().get("after_launch", "keep")
    if mode == "minimize":
        minimize_window()
    elif mode == "close":
        busy = any(pr.poll() is None for pr in P.procs.values())
        if busy or presence_wanted() or not close_window():  # a server runs / Discord activity is on: keep Hearth alive
            minimize_window()


def watch_game_window(proc, g):
    """Fallback for logs without the usual markers: a visible game window for 45 s counts as started."""
    if sys.platform != "win32":
        return
    seen = None
    while proc.poll() is None and not g.get("ready") and time.time() - g["t0"] < 900:
        try:
            if _hwnd_for(pid=proc.pid):
                seen = seen or time.time()
                if time.time() - seen > 45:
                    return game_ready(g)
        except Exception:
            return
        time.sleep(1.5)


def game_running(key):
    g = games.get(key)
    return bool(g and g["proc"].poll() is None)


P.RUNNING.append(lambda slug: game_running(slug))


def reporter(job):
    return lambda m, f=None: P.setjob(job, m, progress=f)


CRASHES = {}        # game key -> {"ts", "code", "reasons"} of the last unexpected exit


def do_launch(slug, vanilla=False, offline=False):
    key = gkey(slug, vanilla)
    job = "game:" + key
    try:
        if game_running(key):
            P.setjob(job, "Minecraft is already running", done=True)
            return
        try:
            m0 = P.read_meta(slug)
            P.setjob(job, "Getting ready…", kind="game", slug=slug, title=m0.get("name"), icon=m0.get("icon"))
        except Exception:
            pass
        CRASHES.pop(key, None)
        c = cfg()
        if offline:
            name = (c.get("offline_name") or "").strip()
            if not re.fullmatch(r"\w{3,16}", name):
                raise RuntimeError("Choose an offline username first (3-16 letters, numbers or underscores).")
            acct = {"name": name, "uuid": mclaunch.offline_uuid(name), "mc_token": "0", "user_type": "legacy"}
        else:
            P.setjob(job, "Signing in…")
            acct = auth.get_account()
        meta = P.read_meta(slug)
        mc = meta["mc"]
        loader = None if vanilla else meta["loader"]
        game_dir = HOME / "vanilla" / mc if vanilla else PACKS / slug / "minecraft"
        opts = {k: meta.get(k) or c.get("game_" + k) for k in ("win_w", "win_h", "jvm_preset")}
        fs = meta.get("fullscreen")                 # per instance: True / False, or not set = the global default
        opts["fullscreen"] = fs if isinstance(fs, bool) else bool(c.get("game_fullscreen"))
        opts["join"] = "" if vanilla else meta.get("join", "")
        proc = mclaunch.launch(mc, loader, meta["loader_ver"], game_dir, acct,
                               meta.get("java_path") or c.get("java_path"), P.play_ram_mb(meta),
                               meta.get("play_jvm_args", ""), reporter(job), c.get("auto_java", True), opts)
        g = games[key] = {"proc": proc, "log": deque(maxlen=2000), "n": 0, "t0": time.time()}
        if not vanilla:
            P.update_meta(slug, lambda m: m.update(last_played=int(time.time()), launches=m.get("launches", 0) + 1))

        def pump():
            try:
                for line in proc.stdout:
                    g["log"].append(line.rstrip()[:500])
                    g["n"] += 1
                    if not g.get("ready") and any(m in line for m in READY_MARKS):
                        try:
                            game_ready(g)
                        except Exception:
                            pass
            except Exception:                       # keep draining so the game can never block on a full pipe
                try:
                    while proc.stdout.read(65536):
                        pass
                except Exception:
                    pass
            code = proc.wait()
            elapsed = int(time.time() - g["t0"])
            g["log"].append(f"[Minecraft exited with code {code}]")
            g["n"] += 1
            if not vanilla:
                try:
                    P.update_meta(slug, lambda m: m.update(playtime_s=m.get("playtime_s", 0) + elapsed))
                except Exception:
                    pass
            if code != 0 and not g.get("stopped"):         # a real crash, not the player pressing Stop
                try:
                    why = manage.diagnose(list(g["log"]), game_dir, g["t0"])
                except Exception:
                    why = []
                CRASHES[key] = {"ts": int(time.time()), "code": code, "reasons": why, "slug": slug, "vanilla": vanilla}
                head = why[0]["title"] if why else f"Minecraft closed unexpectedly (code {code})"
                P.setjob(job, head + " – open the instance to see why.", done=True, err=True)
            else:                                          # don't leave "Minecraft is starting…" behind after a normal exit
                mins = elapsed // 60
                P.setjob(job, "Minecraft closed – played " + (f"{mins // 60} h {mins % 60} min" if mins >= 60 else f"{mins} min" if mins else "under a minute"), done=True)
        threading.Thread(target=pump, daemon=True).start()
        threading.Thread(target=watch_game_window, args=(proc, g), daemon=True).start()
        P.setjob(job, "Minecraft is starting…", done=True)
    except Exception as e:
        P.fail(job, "Couldn't launch", e)


def do_official(slug, vanilla=False):
    """Prepare a profile in the official Minecraft Launcher and open it (it handles sign-in)."""
    job = "official:" + slug
    try:
        meta, c = P.read_meta(slug), cfg()
        mc = meta["mc"]
        loader = None if vanilla else meta["loader"]
        P.setjob(job, "Preparing your instance…", kind="game", slug=slug, title=meta.get("name"), icon=meta.get("icon"))
        java = None
        if loader in ("forge", "neoforge"):
            java = mclaunch.ensure_java(mclaunch.required_java(mc), meta.get("java_path") or c.get("java_path"),
                                        reporter(job), c.get("auto_java", True))
        vid = mclaunch.official_version(mc, loader, meta["loader_ver"], java, reporter(job))
        game_dir = HOME / "vanilla" / mc if vanilla else PACKS / slug / "minecraft"
        game_dir.mkdir(parents=True, exist_ok=True)
        name = "Hearth · " + meta["name"] + (" (vanilla)" if vanilla else "")
        mclaunch.write_profile("hearth-" + slug + ("-vanilla" if vanilla else ""), name, vid, game_dir, P.play_ram_mb(meta),
                               meta.get("play_jvm_args", ""),
                               {k: meta.get(k) or c.get("game_" + k) for k in ("win_w", "win_h", "jvm_preset")},
                               meta.get("java_path") or c.get("java_path"))
        mclaunch.open_launcher()
        if not vanilla:                       # Hearth can't see the game itself here, so this counts as playing
            P.update_meta(slug, lambda m: m.update(last_played=int(time.time()), launches=m.get("launches", 0) + 1))
        P.setjob(job, f"Minecraft Launcher opened – press Play on “{name}”. If it was already open, restart it once.", done=True)
    except Exception as e:
        P.fail(job, "Couldn't open the launcher", e)


def stop_game(key):
    g = games.get(key)
    if g and g["proc"].poll() is None:
        g["stopped"] = True
        g["proc"].terminate()


# ------------------------------------------------------- Discord Rich Presence
UI_ACT = {"page": "home", "slug": "", "name": ""}      # what the UI is showing (sent by ui.html)
_NAMES = {}                                            # slug -> (name, mc, loader, fetched_at)
UI_PAGES = ("home", "library", "discover", "downloads", "servers", "account", "settings", "instance", "detail")


def presence_wanted():
    """True while Discord activity is switched on and has a usable Application ID."""
    return presence.settings()["on"] and bool(presence.app_id())


def _meta(slug):
    hit = _NAMES.get(slug)
    if not hit or time.time() - hit[3] > 30:
        try:
            m = P.read_meta(slug)
            hit = (str(m.get("name") or slug), str(m.get("mc") or ""), str(m.get("loader") or ""), time.time())
        except Exception:
            hit = (slug, "", "", time.time())
        _NAMES[slug] = hit
    return hit


def presence_activity():
    """What Discord should show right now (None = nothing). Never includes your account name or IPs."""
    s = presence.settings()
    names = s["pack"]
    live = [(g["t0"], k) for k, g in games.items() if game_running(k)]
    if live:                                            # playing (offline / Hearth sign-in launches only)
        t0, key = max(live)
        slug, vanilla = key.split(":")[0], key.endswith(":vanilla")
        name, mc, loader, _ = _meta(slug)
        if names:
            details = "Playing vanilla Minecraft" if vanilla else f"Playing {name}"
            state = " · ".join(x for x in (f"Minecraft {mc}" if mc else "", "" if vanilla else loader.capitalize()) if x)
        else:
            details, state = "Playing Minecraft", None
        return presence.build(details, state, t0 if s["time"] else None)
    srv = [k for k, pr in P.procs.items() if pr.poll() is None]
    if srv and s["server"]:
        return presence.build("Hosting a modded server", _meta(srv[0])[0] if names else None, None)
    if not s["browse"]:
        return presence.build("Using Hearth", "Modded Minecraft launcher", START if s["time"] else None)
    page, state = UI_ACT["page"], "Modded Minecraft launcher"
    details = {"home": "On the home screen", "library": "Browsing their library", "discover": "Discovering modpacks",
               "downloads": "Checking downloads", "servers": "Managing home servers", "account": "Managing their account",
               "settings": "Tweaking settings"}.get(page, "Using Hearth")
    if page == "detail" and names and UI_ACT["name"]:
        details, state = f"Looking at {UI_ACT['name']}", "Browsing on Hearth"
    elif page == "detail":
        details = "Looking at a project"
    elif page == "instance" and names and SLUG_RE.match(UI_ACT["slug"] or ""):
        details = f"Managing {_meta(UI_ACT['slug'])[0]}"
    elif page == "instance":
        details = "Managing an instance"
    return presence.build(details, state, START if s["time"] else None)


START = int(time.time())


def packs_view():
    out = P.list_packs()
    for p in out:
        p["playing"] = game_running(p["slug"])
        p["playing_vanilla"] = game_running(p["slug"] + ":vanilla")
        cr = CRASHES.get(p["slug"]) or CRASHES.get(p["slug"] + ":vanilla")
        if cr:
            p["crash"] = cr
    return out


def create_shortcut(slug):
    """Desktop shortcut that opens Hearth and launches this instance straight away (Windows)."""
    if sys.platform != "win32":
        raise ValueError("Desktop shortcuts are only available on Windows.")
    name = re.sub(r'[\\/:*?"<>|]', "", P.read_meta(slug)["name"]).strip() or slug
    if getattr(sys, "frozen", False):
        target, args, workdir = sys.executable, f"--play {slug}", str(Path(sys.executable).parent)
        icon = sys.executable
    else:
        script = str(Path(__file__).resolve())
        target = sys.executable.replace("python.exe", "pythonw.exe")
        args, workdir, icon = f'"{script}" --play {slug}', str(Path(script).parent), str(asset("icon.ico"))
    q = lambda s: "'" + str(s).replace("'", "''") + "'"
    ps = ("$d=[Environment]::GetFolderPath('Desktop');"
          f"$s=(New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $d {q('Hearth - ' + name + '.lnk')}));"
          f"$s.TargetPath={q(target)};$s.Arguments={q(args)};$s.WorkingDirectory={q(workdir)};"
          f"$s.IconLocation={q(icon)};$s.Description={q('Play ' + name + ' with Hearth')};$s.Save();$s.FullName")
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True, text=True,
                       timeout=30, creationflags=0x08000000)
    if r.returncode != 0:
        raise RuntimeError("Couldn't create the shortcut: " + (r.stderr.strip()[:200] or "unknown error"))
    return r.stdout.strip()


_scan = {"running": False, "last": 0}


def start_update_scan(force=False):
    """Checks every modded instance for mod updates on Modrinth, one after the other, in the background.
    Results land in pack.json (updates_n) so Library and Home can show a badge."""
    if _scan["running"] or (not force and time.time() - _scan["last"] < 6 * 3600):
        return

    def run():
        _scan["running"] = True
        try:
            for p in P.list_packs():
                if p.get("loader") == "vanilla" or not p.get("mods"):
                    continue
                try:
                    P.check_updates(p["slug"], cached=not force)
                except Exception:
                    pass
                time.sleep(0.5)
        finally:
            _scan.update(running=False, last=time.time())
    threading.Thread(target=run, daemon=True).start()


def all_updates():
    return {"running": _scan["running"], "last": int(_scan["last"]),
            "packs": {p["slug"]: p.get("updates_n", 0) for p in P.list_packs() if p.get("updates_n")}}


def spawn(fn, *a):
    """Run a job in its own thread; a user cancel unwinds it cleanly."""
    def run():
        try:
            fn(*a)
        except common.Cancelled:
            P.finish_cancelled()
    threading.Thread(target=run, daemon=True).start()


_slow = {"ts": 0}


def _slow_state():
    """Things that barely change (total RAM, LAN address): refreshed once a minute instead of every poll."""
    if time.time() - _slow["ts"] > 60:
        _slow.update(ts=time.time(), ram_total=round(P.total_ram_gb(), 1), ram_rec=P.recommended_server_ram(),
                     lan_ip=P.lan_ip())
    return {k: _slow[k] for k in ("ram_total", "ram_rec", "lan_ip")}


def state():
    c = cfg()
    return {"packs": packs_view(), "jobs": P.job_list(), **_slow_state(),
            "java_warn": not c.get("auto_java", True) and not c.get("java_path") and mclaunch.java_major() == 0,
            "settings": P.get_settings(), "data_dir": str(HOME),
            "accounts": auth.public_accounts(), "login": dict(auth.login), "version": common.VERSION,
            "presence": presence.presence.status(), "platform": sys.platform}


OPEN_HOSTS = ("microsoft.com", "aka.ms", "portal.azure.com", "console.curseforge.com", "adoptium.net",
              "minecraft.net", "xbox.com", "login.live.com", "learn.microsoft.com", "playit.gg",
              "modrinth.com", "curseforge.com", "github.com", "gitlab.com", "discord.gg", "discord.com", "youtube.com",
              "youtu.be", "patreon.com", "ko-fi.com", "buymeacoffee.com", "minecraft.wiki", "wiki.gg", "fandom.com", "twitch.tv")


def skin_png_b64(data):
    return base64.b64decode(data.split(",")[-1], validate=False)


# --------------------------------------------------------------------- web
class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, obj, code=200, ctype="application/json", cache=False):
        body = obj if isinstance(obj, bytes) else obj.encode() if isinstance(obj, str) \
            else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if cache:
            self.send_header("Cache-Control", "max-age=86400")
        else:
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy", UI_CSP)
            self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def host_ok(self):
        p = self.server.server_port
        return self.headers.get("Host", "") in (f"127.0.0.1:{p}", f"localhost:{p}")

    def origin_ok(self):
        """Browsers send Origin on cross-site requests: it must be Hearth's own page (or absent)."""
        o = self.headers.get("Origin")
        p = self.server.server_port
        return o is None or o in (f"http://127.0.0.1:{p}", f"http://localhost:{p}")

    def post_ok(self):
        """Every state-changing request needs the right Host, Origin and the per-run token."""
        return (self.host_ok() and self.origin_ok()
                and hmac.compare_digest(self.headers.get("X-Hearth-Token", ""), API_TOKEN))

    def do_GET(self):
        if not self.host_ok():
            return self.reply({"error": "bad host"}, 403)
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        try:
            if u.path == "/":
                if "play" in q:              # ?play= only works once, for the --play shortcut Hearth was started with
                    if not PLAY_ONCE or q["play"] != PLAY_ONCE[0]:
                        self.send_response(302)
                        self.send_header("Location", "/")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    PLAY_ONCE.clear()
                return self.reply(asset("ui.html").read_bytes().replace(b"@@HEARTH_TOKEN@@", API_TOKEN.encode()),
                                  ctype="text/html; charset=utf-8")
            if u.path == "/icon.png":
                return self.reply(asset("icon.png").read_bytes(), ctype="image/png", cache=True)
            if "slug" in q and not SLUG_RE.match(q["slug"]):
                return self.reply({"error": "bad slug"}, 400)
            if u.path == "/api/state":
                return self.reply(state())
            if u.path == "/api/search":
                return self.reply(P.search(q["src"], q.get("q", ""), q.get("offset", 0), q.get("sort", "popular"), q.get("mc", ""),
                                           q.get("cat", ""), q.get("loader", "")))
            if u.path == "/api/modsearch":
                if q.get("src") == "curseforge":
                    return self.reply(P.cf_search_mods(q.get("q", ""), q["slug"], int(q.get("offset", 0)), q.get("sort", "")))
                return self.reply(P.search_mods(q.get("q", ""), q["slug"], q.get("offset", 0), q.get("sort", ""),
                                                q.get("cat", ""), q.get("env", ""), q.get("type", "mod")))
            if u.path == "/api/versions":
                return self.reply(P.project_versions(q["src"], q["id"]))
            if u.path == "/api/health":
                return self.reply(manage.health(q["slug"], q.get("side", "client")))
            if u.path == "/api/modicon":
                data = manage.mod_icon(q["slug"], q.get("side", "client"), q["file"])
                return self.reply(data, ctype="image/png", cache=True) if data else self.reply({"error": "none"}, 404)
            if u.path == "/api/configs":
                return self.reply(manage.list_configs(q["slug"]))
            if u.path == "/api/config":
                return self.reply(manage.read_config(q["slug"], q["path"]))
            if u.path == "/api/worlds":
                return self.reply(manage.list_worlds(q["slug"]))
            if u.path == "/api/worldicon":
                data = manage.world_icon(q["slug"], q["world"])
                return self.reply(data, ctype="image/png", cache=True) if data else self.reply({"error": "none"}, 404)
            if u.path == "/api/snapshots":
                return self.reply(manage.list_snapshots(q["slug"]))
            if u.path == "/api/trash":
                return self.reply(manage.trash_list())
            if u.path == "/api/storage":
                return self.reply(manage.storage(q.get("force") == "1"))
            if u.path == "/api/updates/all":
                return self.reply(all_updates())
            if u.path == "/api/mcversions":
                return self.reply(mclaunch.list_versions(q.get("snap") == "1"))
            if u.path == "/api/loaders":
                return self.reply(mclaunch.loader_versions(q["loader"], q["mc"]))
            if u.path == "/api/server/stats":
                return self.reply(P.server_stats(q["slug"]))
            if u.path == "/api/log":
                s, n = q["slug"], P.logn.get(q["slug"], 0)
                if str(n) == q.get("n"):
                    return self.reply({"n": n, "same": True})
                return self.reply({"n": n, "lines": list(P.logs.get(s, []))})
            if u.path == "/api/glog":
                g = games.get(gkey(q["slug"], q.get("v") == "1"))
                n = g["n"] if g else 0
                if str(n) == q.get("n"):
                    return self.reply({"n": n, "same": True})
                return self.reply({"n": n, "lines": list(g["log"]) if g else []})
            if u.path == "/api/mods/updates":
                return self.reply(P.check_updates(q["slug"], q.get("cached") == "1"))
            if u.path == "/api/backups":
                return self.reply(P.list_backups(q["slug"]))
            if u.path == "/api/mods":
                return self.reply(manage.mod_list(q["slug"], q["side"]))
            if u.path == "/api/props":
                return self.reply(P.read_props(q["slug"]))
            if u.path == "/api/javas":
                return self.reply(P.find_javas())
            if u.path == "/api/tex":
                return self.reply(auth.texture(q["u"]), ctype="image/png", cache=True)
            if u.path == "/api/skinlib":
                return self.reply(auth.lib_list())
            if u.path == "/api/musicfile":
                f, ct = P.song_path(q["id"])
                size, rng = f.stat().st_size, self.headers.get("Range", "")
                m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
                start, end, code = 0, size - 1, 200
                if m and (m.group(1) or m.group(2)):
                    if m.group(1):
                        start = int(m.group(1))
                        end = int(m.group(2)) if m.group(2) else size - 1
                    else:
                        start = max(0, size - int(m.group(2)))
                    end, code = min(end, size - 1), 206
                    if start > end:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                with open(f, "rb") as fh:
                    fh.seek(start)
                    body = fh.read(end - start + 1)
                self.send_response(code)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("X-Content-Type-Options", "nosniff")
                if code == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.end_headers()
                self.wfile.write(body)
                return
            if u.path == "/api/update/check":
                return self.reply(updater.check(q.get("force") == "1"))
            if u.path == "/api/detail":
                return self.reply(P.project_detail(q["src"], q["id"], q.get("kind", "pack")))
            if u.path == "/api/launchers":
                return self.reply(P.find_launcher_instances())
            if u.path == "/api/bgfile":
                data, ct = P.get_bg()
                return self.reply(data, ctype=ct, cache=True) if data else self.reply({"error": "none"}, 404)
            if u.path == "/api/skinfile":
                return self.reply(auth.lib_get(q["id"]), ctype="image/png")
        except Exception as e:
            return self.reply({"error": common.friendly(e)}, 500)
        self.reply({"error": "not found"}, 404)

    def do_POST(self):
        if not self.post_ok():
            return self.reply({"error": "forbidden"}, 403)
        if self.path == "/api/import":
            if not self.host_ok() or self.headers.get("X-Hearth") != "1":
                return self.reply({"error": "forbidden"}, 403)
            n = int(self.headers.get("Content-Length", 0))
            if n <= 0 or n > 2_000_000_000:
                return self.reply({"error": "That file is empty or too large."}, 400)
            name = re.sub(r"[^\w.-]", "_", urllib.parse.unquote(self.headers.get("X-Filename", "pack.zip")))[-80:]
            tmp = HOME / "tmp" / f"{int(time.time())}-{name}"
            tmp.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "wb") as f:
                left = n
                while left:
                    chunk = self.rfile.read(min(1 << 17, left))
                    if not chunk:
                        break
                    f.write(chunk)
                    left -= len(chunk)
            spawn(P.do_import, str(tmp))
            return self.reply({"ok": True})
        if self.path.startswith("/api/mod/upload"):
            q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).items()}
            if not self.host_ok() or self.headers.get("X-Hearth") != "1" or not SLUG_RE.match(q.get("slug", "")):
                return self.reply({"error": "forbidden"}, 403)
            n = int(self.headers.get("Content-Length", 0))
            if n <= 0 or n > 400_000_000:
                return self.reply({"error": "That file is empty or too large."}, 400)
            try:
                name = P.add_jar(q["slug"], urllib.parse.unquote(self.headers.get("X-Filename", "mod.jar")), self.rfile.read(n))
                return self.reply({"ok": True, "name": name})
            except (ValueError, OSError, KeyError) as e:
                return self.reply({"error": str(e)}, 400)
        if self.path == "/api/music/upload":
            if not self.host_ok() or self.headers.get("X-Hearth") != "1":
                return self.reply({"error": "forbidden"}, 403)
            n = int(self.headers.get("Content-Length", 0))
            if n <= 0 or n > 120_000_000:
                return self.reply({"error": "Pick a song under 120 MB."}, 400)
            try:
                return self.reply({"ok": True, "id": P.add_song(urllib.parse.unquote(self.headers.get("X-Filename", "song.mp3")), self.rfile.read(n))})
            except ValueError as e:
                return self.reply({"error": str(e)}, 400)
        if self.path == "/api/bg/upload":
            if not self.host_ok() or self.headers.get("X-Hearth") != "1":
                return self.reply({"error": "forbidden"}, 403)
            n = int(self.headers.get("Content-Length", 0))
            if n <= 0 or n > 25_000_000:
                return self.reply({"error": "Pick an image under 25 MB."}, 400)
            try:
                return self.reply({"ok": True, "ver": P.save_bg(self.rfile.read(n))})
            except ValueError as e:
                return self.reply({"error": str(e)}, 400)
        if not self.host_ok() or "application/json" not in self.headers.get("Content-Type", ""):
            return self.reply({"error": "forbidden"}, 403)
        n = int(self.headers.get("Content-Length", 0) or 0)
        if n < 0 or n > 20_000_000:
            return self.reply({"error": "That request is too large."}, 413)
        try:
            b = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self.reply({"error": "bad request"}, 400)
        if not isinstance(b, dict):
            return self.reply({"error": "bad request"}, 400)
        slug = b.get("slug", "")
        if slug and not SLUG_RE.match(slug):
            return self.reply({"error": "bad slug"}, 400)
        p, out = self.path, {"ok": True}

        bg = spawn
        try:
            if p == "/api/install":
                bg(P.do_install, b["src"], str(b["id"]), b.get("icon"), b.get("version") or None)
            elif p == "/api/instance/create":
                out = {"ok": True, "slug": P.create_instance(b["name"], b["mc"], b["loader"], b.get("loader_ver"))}
            elif p == "/api/mod/install":
                bg(P.do_install_mod, slug, str(b["id"]), b.get("version") or None, b.get("title"), b.get("icon"))
            elif p == "/api/mod/toserver":
                P.copy_mod_to_server(slug, b["name"])
            elif p == "/api/mod/toggle":
                P.toggle_mod(slug, b["side"], b["name"])
            elif p == "/api/mod/delete":
                out = {"ok": True, "trash": manage.delete_mod(slug, b["side"], b["name"])}
            elif p == "/api/mods/bulk":
                out = {"ok": True, "trash": [], "done": 0}
                for name in b.get("files", [])[:2000]:
                    f = P.mod_file(slug, b["side"], name)
                    if b["action"] == "delete":
                        out["trash"].append(manage.delete_mod(slug, b["side"], name))
                    elif (b["action"] == "disable") == name.endswith(".jar"):
                        P.toggle_mod(slug, b["side"], name)
                    else:
                        continue
                    out["done"] += 1
            elif p == "/api/health/fix":
                act = b.get("action")
                if act == "install":
                    bg(manage.do_fix_missing, slug, re.sub(r"[^\w.-]", "", str(b["id"]))[:64],
                       "server" if b.get("side") == "server" else "client")
                elif act == "disable":
                    if str(b["file"]).endswith(".jar"):
                        P.toggle_mod(slug, b.get("side", "client"), b["file"])
                elif act == "enable":
                    if str(b["file"]).endswith(".disabled"):
                        P.toggle_mod(slug, b.get("side", "client"), b["file"])
                elif act == "movepacks":
                    moved = {}

                    def fn(m):
                        moved.update(P.sort_packs(slug, m.get("files", [])))
                    P.update_meta(slug, fn)
                    out = {"ok": True, "n": len(moved)}
                else:
                    raise ValueError("Unknown fix.")
            elif p == "/api/config/save":
                manage.write_config(slug, b["path"], b["text"])
            elif p == "/api/world/backup":
                bg(manage.do_backup_world, slug, b["world"])
            elif p == "/api/world/delete":
                if game_running(slug):
                    raise ValueError("Close Minecraft before deleting a world.")
                out = {"ok": True, "trash": manage.delete_world(slug, b["world"])}
            elif p == "/api/snapshot/create":
                bg(manage.do_snapshot, slug, str(b.get("label", ""))[:80], bool(b.get("mods_only")))
            elif p == "/api/snapshot/restore":
                bg(manage.do_restore_snapshot, slug, b["name"])
            elif p == "/api/snapshot/delete":
                manage.delete_snapshot(slug, b["name"])
            elif p == "/api/trash/restore":
                out = {"ok": True, **manage.trash_restore(str(b["id"]))}
            elif p == "/api/trash/purge":
                out = {"ok": True, "n": manage.trash_purge(0, str(b["id"]) if b.get("id") else None)}
            elif p == "/api/export":
                bg(manage.do_export, slug, bool(b.get("worlds")))
            elif p == "/api/storage/clean":
                out = {"ok": True, "freed": manage.clean_up()}
            elif p == "/api/crash/clear":
                CRASHES.pop(gkey(slug, bool(b.get("vanilla"))), None)
            elif p == "/api/updates/check":
                start_update_scan(force=True)
            elif p == "/api/game/launch":
                bg(do_launch, slug, bool(b.get("vanilla")), bool(b.get("offline")))
            elif p == "/api/instance/duplicate":
                bg(P.do_duplicate, slug)
            elif p == "/api/mods/update":
                only = [str(x) for x in b.get("only") or []] or None
                bg(P.do_update_mods, slug, only, b.get("backup"))
            elif p == "/api/backup/create":
                bg(P.do_backup, slug)
            elif p == "/api/backup/delete":
                P.delete_backup(slug, b["name"])
            elif p == "/api/game/official":
                bg(do_official, slug, bool(b.get("vanilla")))
            elif p == "/api/game/stop":
                stop_game(gkey(slug, bool(b.get("vanilla"))))
            elif p == "/api/pack/retry":
                bg(P.do_retry_failed, slug)
            elif p == "/api/server/fixmods":
                bg(P.do_fix_server_mods, slug)
            elif p == "/api/server/crash/clear":
                P.SERVER_CRASH.pop(slug, None)
            elif p == "/api/server/create":
                bg(P.do_create_server, slug, int(b["ram_mb"]), bool(b.get("eula")))
            elif p == "/api/update/install":
                bg(updater.do_update)
            elif p == "/api/shortcut":
                out = {"ok": True, "path": create_shortcut(slug)}
            elif p == "/api/job/control":
                if b.get("action") not in ("pause", "resume", "cancel"):
                    raise ValueError("bad action")
                P.job_control(str(b["key"]), b["action"])
            elif p == "/api/jobs/clear":
                P.clear_jobs()
            elif p == "/api/server/eula":
                P.accept_eula(slug)
            elif p == "/api/launchers/import":
                bg(P.do_import_launcher, b["path"])
            elif p == "/api/server/start":
                P.start_server(slug)
            elif p == "/api/server/stop":
                P.send(slug, "stop")
            elif p == "/api/server/restart":
                bg(P.restart_server, slug)
            elif p == "/api/server/cmd":
                P.send(slug, b["text"])
            elif p == "/api/cf/test":
                P.cf_test(b.get("key"))
            elif p == "/api/music/delete":
                P.delete_song(b["id"])
            elif p == "/api/bg/clear":
                P.clear_bg()
            elif p == "/api/settings":
                P.save_settings(b)
                if "rpc" in b or "discord_app_id" in b:
                    presence.presence.refresh()
            elif p == "/api/presence/ui":
                if b.get("page") in UI_PAGES:
                    UI_ACT.update(page=b["page"], slug=slug, name=presence.text(b.get("name"), 80) or "")
                    presence.presence.wake.set()
            elif p == "/api/pack/settings":
                P.save_pack_settings(slug, b)
            elif p == "/api/props":
                P.write_props(slug, b["values"])
            elif p == "/api/auth/start":
                out = {"ok": True, "login": auth.start_login()}
            elif p == "/api/auth/cancel":
                auth.cancel_login()
            elif p == "/api/auth/active":
                auth.set_active(b["uuid"])
            elif p == "/api/auth/remove":
                auth.remove_account(b["uuid"])
            elif p == "/api/auth/refresh":
                auth.refresh_profile()
            elif p == "/api/skin/upload":
                data = skin_png_b64(b["data"])
                sid = auth.lib_add(b.get("name") or "My skin", data, b.get("variant", "classic"))
                if b.get("apply"):
                    auth.upload_skin(data, b.get("variant", "classic"))
                out = {"ok": True, "id": sid}
            elif p == "/api/skin/apply":
                meta = next((s for s in auth.lib_list() if s["id"] == b["id"]), None)
                if not meta:
                    raise ValueError("Skin not found")
                auth.upload_skin(auth.lib_get(b["id"]), meta["variant"])
            elif p == "/api/skin/username":
                data, variant = auth.skin_from_username(b["name"].strip())
                sid = auth.lib_add(b["name"].strip(), data, variant)
                if b.get("apply"):
                    auth.upload_skin(data, variant)
                out = {"ok": True, "id": sid}
            elif p == "/api/skin/reset":
                auth.reset_skin()
            elif p == "/api/skin/delete":
                auth.lib_delete(b["id"])
            elif p == "/api/cape":
                auth.set_cape(b.get("id"))
            elif p == "/api/open":
                what = b.get("what", "minecraft")
                if what == "data":
                    P.open_folder(str(HOME))
                elif what == "skins":
                    P.open_folder(str(SKINS))
                elif what == "exports":
                    P.open_folder(str(manage.export_dir()))
                elif what == "trash":
                    P.open_folder(str(manage.TRASH))
                elif what == "world" and slug:
                    P.open_folder(str(manage.world_dir(slug, b["world"])))
                elif what in P.OPEN_OK and slug:
                    P.open_folder(str(PACKS / slug / what))
                else:
                    return self.reply({"error": "bad folder"}, 400)
            elif p == "/api/url":
                u = urllib.parse.urlparse(b["url"])
                host = (u.hostname or "").lower()
                if u.scheme != "https" or not any(host == h or host.endswith("." + h) for h in OPEN_HOSTS):
                    return self.reply({"error": "That link isn't allowed."}, 400)
                webbrowser.open(b["url"])
            elif p == "/api/delete":
                if P.procs.get(slug) and P.procs[slug].poll() is None:
                    return self.reply({"error": "Stop the server first"}, 400)
                if game_running(slug) or game_running(slug + ":vanilla"):
                    return self.reply({"error": "Close Minecraft first"}, 400)
                out = {"ok": True, "trash": manage.delete_instance(slug)}     # recoverable for 7 days
            elif p == "/api/cache/clear":
                shutil.rmtree(P.CACHE, ignore_errors=True)
            else:
                return self.reply({"error": "not found"}, 404)
            self.reply(out)
        except Exception as e:
            self.reply({"error": common.friendly(e)}, 500)


# ------------------------------------------------------------------ window
def setup_logging():
    """Windowed .exe builds have no console: send output to ~/.hearth/hearth.log."""
    HOME.mkdir(parents=True, exist_ok=True)
    f = open(HOME / "hearth.log", "a", buffering=1, encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = f
    if sys.stderr is None:
        sys.stderr = f
    print(f"--- {APP} started {time.ctime()} ---")


def fatal(msg):
    print("FATAL:", msg)
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(
                0, f"{msg}\n\nDetails: {HOME / 'hearth.log'}", APP, 0x10)
        except Exception:
            pass


def find_chromium():
    cands = []
    if sys.platform == "win32":
        for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"),
                     os.environ.get("LOCALAPPDATA")):
            if base:
                cands += [Path(base) / r"Microsoft\Edge\Application\msedge.exe",
                          Path(base) / r"Google\Chrome\Application\chrome.exe"]
    elif sys.platform == "darwin":
        cands = [Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
                 Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")]
    else:
        cands = [Path(p) for n in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser")
                 if (p := shutil.which(n))]
    return next((str(c) for c in cands if c.exists()), None)


def on_closing():
    """Closing Hearth mid-download would leave a half-installed pack: ask first (Windows dialog)."""
    try:
        busy = [j for j in P.job_list() if not j["done"] and j["active"]]
        if not busy or not cfg().get("confirm_close", True) or sys.platform != "win32":
            return True
        import ctypes
        n = len(busy)
        r = ctypes.windll.user32.MessageBoxW(
            0, f"{n} download{'s are' if n > 1 else ' is'} still running. If you close Hearth now, "
               f"{'they' if n > 1 else 'it'} will stop and unfinished installs are removed.\n\nClose Hearth anyway?",
            APP, 0x00040034)                                  # Yes/No, warning icon, topmost
        return r == 6
    except Exception:
        return True


def run_window(url):
    try:                                   # best: native OS webview (lowest RAM)
        import webview
        os.environ.setdefault("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "--autoplay-policy=no-user-gesture-required")
        WINDOW["w"] = webview.create_window(APP, url, width=1280, height=820, min_size=(960, 620),
                                            background_color="#0b0d12")
        try:
            WINDOW["w"].events.closing += on_closing
        except Exception:
            pass
        webview.start(icon=str(asset("icon.ico" if sys.platform == "win32" else "icon.png")))
        return
    except Exception:
        import traceback
        print("Native window unavailable, falling back:\n" + traceback.format_exc())
    exe = find_chromium()                  # next: Edge/Chrome in app mode, trimmed down
    if exe:
        subprocess.run([exe, f"--app={url}", f"--user-data-dir={HOME / 'window'}",
                        "--window-size=1280,820", "--no-first-run", "--disable-extensions",
                        "--disable-sync", "--disable-background-networking",
                        "--renderer-process-limit=1", "--autoplay-policy=no-user-gesture-required", "--disable-features=Translate,MediaRouter"])
        return
    webbrowser.open(url)                   # last resort: default browser
    print("Opened in your default browser. Close this process to quit.")
    if getattr(sys, "frozen", False):
        fatal("Hearth opened in your browser (no app window available).\n"
              "Click OK to keep it running; end Hearth.exe in Task Manager to quit.")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


def main():
    setup_logging()
    try:
        _main()
    except Exception:
        import traceback
        fatal("Hearth crashed:\n" + traceback.format_exc()[-700:])


def _main():
    PACKS.mkdir(parents=True, exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}"
    if "--play" in sys.argv:
        try:
            s = sys.argv[sys.argv.index("--play") + 1]
            if SLUG_RE.match(s):
                PLAY_ONCE.append(s)
                url += f"/?play={s}"
        except IndexError:
            pass
    print(f"{APP} running at {url}")
    threading.Thread(target=manage.startup_housekeeping, daemon=True).start()
    if cfg().get("mod_update_check", True):
        t = threading.Timer(20, start_update_scan)       # after the UI is up, quietly
        t.daemon = True
        t.start()
    presence.presence.start(presence_activity)        # idle unless "Discord activity" is switched on
    run_window(url)
    presence.presence.stop()
    P.stop_all_servers()                     # closing the window saves worlds and exits cleanly


if __name__ == "__main__":
    main()
