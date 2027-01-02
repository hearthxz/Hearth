"""Hearth core: modpacks / instances, mods, servers, settings."""
import glob, hashlib, io, json, os, re, shlex, shutil, subprocess, sys, threading, time, zipfile
import urllib.parse, urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from common import (APP, HOME, PACKS, CACHE, CFG, SHARED, UA, SSL_CTX, http, HttpError, download, sha1_of,
                    safe_path, cfg, save_cfg, CTL, Cancelled, ctl_start, ctl_end, bound_key, checkpoint, bind_job,
                    register_cleanup, friendly, write_json, TTLCache)
import common, mclaunch, sysmon, presence
from mclaunch import java_major, ensure_java, _jv

SKIP_ON_SERVER = {"resourcepacks", "shaderpacks", "options.txt", "optionsof.txt",
                  "servers.dat", "screenshots", "saves"}
SLUG_RE = re.compile(r"^[a-z0-9._-]+$")


FONTS = ("modern", "rounded", "techy", "classic", "clean", "mono")
BG_PRESETS = ("aurora", "sunset", "ocean", "forest", "nebula", "ember", "grid", "mesh")
BG_DIR = HOME / "bg"


def save_bg(data):
    kinds = ((b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpg"), (b"GIF8", "gif"))
    ext = next((e for m, e in kinds if data.startswith(m)), "webp" if data[:4] == b"RIFF" and data[8:12] == b"WEBP" else None)
    if not ext:
        raise ValueError("Pick a PNG, JPG, WebP or GIF image.")
    BG_DIR.mkdir(parents=True, exist_ok=True)
    for old in BG_DIR.glob("custom.*"):
        old.unlink()
    (BG_DIR / f"custom.{ext}").write_bytes(data)
    return int(time.time())


def get_bg():
    for p in BG_DIR.glob("custom.*"):
        return p.read_bytes(), {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}[p.suffix[1:]]
    return None, None


def clear_bg():
    for p in BG_DIR.glob("custom.*"):
        p.unlink()


clean_key = common.clean_cf_key


def cf_key():
    return common.any_cf_key()


KEY_COPY = ("Copy the whole key from console.curseforge.com > API keys (it starts with $2a$10$ and is "
            "60 characters), not the project ID or the key's name.")
KEY_HELP = "CurseForge rejected this key. " + KEY_COPY
KEY_SHAPE = "That doesn't look like a CurseForge API key. " + KEY_COPY


def cf_problem(e, own=True):
    """Turns a CurseForge HTTP error into a message that says what the person can do."""
    body = (e.body or "").lower()
    if e.code == 429 or "rate limit" in body:
        return "CurseForge says there were too many requests. Wait a few minutes, then try again."
    if "<html" in body or "cloudflare" in body or "access denied" in body:
        return ("CurseForge blocked the connection from this network before it looked at the key. "
                "If you use a VPN or proxy, turn it off and try again.")
    if e.code in (400, 401, 403):
        return KEY_HELP if own else ("CurseForge rejected Hearth's built-in key. Update Hearth, or add your own "
                                     "free key in Settings > Accounts & keys.")
    return None


def cf_test(key=None):
    k = clean_key(key) if key else cf_key()
    if not k:
        raise ValueError("Paste your CurseForge key first.")
    if not common.CF_KEY_RE.fullmatch(k):
        raise ValueError(KEY_SHAPE)
    try:
        http("https://api.curseforge.com/v1/games/432", None, {"x-api-key": k, "Accept": "application/json"}, timeout=20)
    except HttpError as e:
        msg = cf_problem(e)
        if msg == KEY_HELP:
            msg += (" If the key is brand new or was just regenerated, copy it again with the copy button "
                    f"on the console and try again. (CurseForge answered HTTP {e.code}.)")
        if msg:
            raise ValueError(msg) from None
        raise


def cf(path, data=None):
    if not cf_key():
        raise RuntimeError("CurseForge needs a free API key - add it in Settings > Accounts & keys (console.curseforge.com)")
    try:
        return http("https://api.curseforge.com" + path, data,
                    {"x-api-key": cf_key(), "Accept": "application/json"})
    except HttpError as e:
        msg = cf_problem(e, bool(common.own_cf_key()))
        if msg:
            raise RuntimeError(msg) from None
        raise


_ram = []


def total_ram_gb():
    if not _ram:
        _ram.append(_total_ram_gb())
    return _ram[0]


def _total_ram_gb():
    try:
        if sys.platform == "win32":
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("len", ctypes.c_ulong), ("load", ctypes.c_ulong),
                            ("total", ctypes.c_ulonglong), ("avail", ctypes.c_ulonglong),
                            ("tpf", ctypes.c_ulonglong), ("apf", ctypes.c_ulonglong),
                            ("tv", ctypes.c_ulonglong), ("av", ctypes.c_ulonglong),
                            ("aev", ctypes.c_ulonglong)]
            m = MS()
            m.len = ctypes.sizeof(m)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
            return m.total / 2**30
        if sys.platform == "darwin":
            return int(subprocess.check_output(["sysctl", "-n", "hw.memsize"])) / 2**30
        for line in open("/proc/meminfo"):
            if line.startswith("MemTotal"):
                return int(line.split()[1]) / 2**20
    except Exception:
        pass
    return 8.0


def recommended_server_ram():
    # leave room for the game client + OS: ~40% of RAM, between 2 and 12 GB
    return max(2, min(12, int(total_ram_gb() * 0.4)))


def java_bin(meta=None):
    """Java to use: pack override > global setting > system 'java'."""
    return (meta or {}).get("java_path") or cfg().get("java_path") or "java"


def find_javas():
    pats = []
    if sys.platform == "win32":
        for base in {os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")} - {None}:
            for vendor in ("Java", "Eclipse Adoptium", "Microsoft", "Zulu", "BellSoft",
                           "Amazon Corretto", "Semeru", "AdoptOpenJDK"):
                pats.append(f"{base}\\{vendor}\\*\\bin\\java.exe")
    elif sys.platform == "darwin":
        pats.append("/Library/Java/JavaVirtualMachines/*/Contents/Home/bin/java")
    else:
        pats.append("/usr/lib/jvm/*/bin/java")
    paths = ["java"] + sorted({p for pat in pats for p in glob.glob(pat)})
    return [{"path": p, "major": java_major(p)} for p in paths if java_major(p)]


def needed_java(mc):
    """Java major a Minecraft version needs - read from Mojang's own version file (the old hard-coded
    table thought Minecraft 26.x needed Java 8)."""
    return mclaunch.required_java(mc)


# -------------------------------------------------------------------- jobs
jobs = {}
jobs_lock = threading.Lock()
JOB_KEEP = 40                       # finished jobs kept for the Downloads page


def setjob(key, msg, done=False, err=False, progress=None, nbytes=None, **meta):
    """Create / update a job. meta (title, icon, slug, kind, retry) sticks to the job for the Downloads page.
    Progress samples give a smoothed speed and time-left estimate."""
    if not done:
        ctl_start(key)
        checkpoint(key)
    now = time.time()
    with jobs_lock:
        old = jobs.get(key)
        fresh = not old or (old["done"] and not done)
        j = {"meta": dict(old["meta"]) if old and not fresh else {}, "started": now if fresh else old["started"],
             "rate": None if fresh else old.get("rate"), "s": None if fresh else old.get("s"),
             "bytes": None if fresh else old.get("bytes")}
        if old and fresh:                                       # a re-run keeps its title / icon
            j["meta"] = {k: v for k, v in old["meta"].items() if k in ("title", "icon", "slug", "kind")}
        j["meta"].update({k: v for k, v in meta.items() if v is not None})
        if nbytes is not None:
            j["bytes"] = nbytes
        eta = speed = None
        if progress is not None and not done:
            s = j["s"]
            if s and progress > s[0] and now - s[1] >= 0.5:
                r = (progress - s[0]) / (now - s[1])
                j["rate"] = r if j["rate"] is None else j["rate"] * 0.7 + r * 0.3
                if nbytes is not None and s[2] is not None and nbytes >= s[2]:
                    j["bps"] = (nbytes - s[2]) / (now - s[1]) if j.get("bps") is None else \
                        j["bps"] * 0.7 + (nbytes - s[2]) / (now - s[1]) * 0.3
                j["s"] = (progress, now, nbytes)
            elif not s or progress < s[0]:
                j["s"] = (progress, now, nbytes)
            if j["rate"]:
                eta = max(0, (1 - progress) / j["rate"])
            speed = j.get("bps")
        if old and not fresh and "bps" in old and "bps" not in j:
            j["bps"] = old["bps"]
        j.update(msg=msg, done=done, err=err, ts=now, progress=progress, eta=eta, speed=speed)
        jobs[key] = j
        if done:
            fin = sorted((v["ts"], k) for k, v in jobs.items() if v["done"])
            for _, k in fin[:-JOB_KEEP]:
                jobs.pop(k, None)
    if done:
        ctl_end(key)


def job_list():
    now = time.time()
    with jobs_lock:
        items = list(jobs.items())
    out = []
    for k, v in items:
        out.append({"key": k, "msg": v["msg"], "done": v["done"], "err": v["err"], "progress": v["progress"],
                    "eta": v.get("eta"), "speed": v.get("speed"), "bytes": v.get("bytes"),
                    "age": round(now - v["ts"], 1), "took": round(v["ts"] - v["started"], 1),
                    "active": k in CTL, "paused": bool(CTL.get(k, {}).get("paused")), **v["meta"]})
    return out


def clear_jobs():
    with jobs_lock:
        for k in [k for k, v in jobs.items() if v["done"]]:
            del jobs[k]


def fail(job, prefix, e):
    setjob(job, f"{prefix}: {friendly(e)}", done=True, err=True)


_locks, _locks_guard = {}, threading.Lock()


def _lock_for(key):
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def get_file(urls, dest, sha1=None):
    """Download one file. Files with a known hash go through a shared cache, so a mod
    used by several packs is downloaded once and hard-linked (no duplicate disk use)."""
    if dest.exists():
        return
    dest.parent.mkdir(parents=True, exist_ok=True)

    def fetch(to):
        last = None
        for u in urls:
            try:
                download(u, to)
                return
            except Exception as e:
                last = e
        raise last

    if sha1:
        c = CACHE / sha1[:2] / sha1
        with _lock_for(sha1):                       # one download per unique file
            if not c.exists():
                c.parent.mkdir(parents=True, exist_ok=True)
                tmp = c.with_suffix(".part")
                fetch(tmp)
                if sha1_of(tmp) != sha1:
                    tmp.unlink()
                    raise IOError("checksum mismatch")
                tmp.replace(c)
        try:
            os.link(c, dest)
        except OSError:
            shutil.copy2(c, dest)
    else:
        tmp = dest.with_suffix(dest.suffix + ".part")
        fetch(tmp)
        tmp.replace(dest)


def link_or_copy(src, dst):
    """Put src at dst as a hard link (or a copy on another drive), replacing whatever is there.
    Never writes into an existing file: it may be shared with the cache or another instance."""
    src, dst = Path(src), Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        if os.path.samefile(src, dst):
            return
        dst.unlink()
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def fetch_all(job, items):
    """items: (urls, dest, sha1|None). 8 parallel downloads. Returns [(item, reason)] for the ones that failed."""
    count, fails = [0], []
    setjob(job, f"Downloading mods 0/{len(items)}", progress=0.0)

    def one(it):
        try:
            get_file(*it)
        except Cancelled:
            raise
        except Exception as e:
            fails.append((it, friendly(e)))
        count[0] += 1
        setjob(job, f"Downloading mods {count[0]}/{len(items)}", progress=count[0] / max(1, len(items)))

    with ThreadPoolExecutor(int(cfg().get("parallel", 8))) as ex:
        list(ex.map(bind_job(one), items))
    return fails


def extract(z, prefix, dest):
    for n in z.namelist():
        if n.startswith(prefix) and not n.endswith("/"):
            out = safe_path(dest, n[len(prefix):])
            out.parent.mkdir(parents=True, exist_ok=True)
            with z.open(n) as src, open(out, "wb") as f:
                shutil.copyfileobj(src, f)


def record_fails(meta, fails, d):
    """Remember what couldn't be downloaded (and from where), so 'Retry' can fetch exactly those files."""
    mc = d / "minecraft"
    server = {f["path"]: f.get("server", True) for f in meta["files"]}
    meta["failed"] = [f"{it[1].name}: {why}" for it, why in fails]
    meta["failed_files"] = [{"name": it[1].name, "path": (rel := it[1].relative_to(mc.resolve() if it[1].is_absolute() and
                             mc.resolve() in it[1].parents else mc).as_posix()), "urls": list(it[0]), "sha1": it[2],
                             "server": server.get(rel, True)} for it, why in fails]


def zip_kind(path):
    """'resourcepacks' / 'shaderpacks' for a zip that is a resource or shader pack, else None."""
    try:
        with zipfile.ZipFile(path) as z:
            tops = {"/".join(n.split("/")[:2]) for n in z.namelist()} | {n.split("/")[0] for n in z.namelist() if "/" in n}
    except (zipfile.BadZipFile, OSError):
        return None
    if "shaders" in tops or any(t.endswith("/shaders") for t in tops):
        return "shaderpacks"
    if "pack.mcmeta" in tops and "assets" in tops:
        return "resourcepacks"
    return None


def stray_packs(slug):
    """Resource / shader packs sitting in the mods folder, where Minecraft never looks: [(path, right folder)].
    CurseForge modpacks list them together with the mods."""
    d = PACKS / slug / "minecraft" / "mods"
    out = []
    for f in sorted(d.glob("*.zip")) if d.is_dir() else []:
        k = zip_kind(f)
        if k:
            out.append((f, k))
    return out


def sort_packs(slug, files=None):
    """Move those packs where Minecraft finds them. files: the pack's file list to correct too. Returns how many moved."""
    moved = {}
    for f, kind in stray_packs(slug):
        dest = PACKS / slug / "minecraft" / kind / f.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            f.unlink()
        else:
            os.replace(f, dest)
        moved[f"mods/{f.name}"] = f"{kind}/{f.name}"
    for x in files or []:
        if x["path"] in moved:
            x["path"], x["server"] = moved[x["path"]], False
    return moved


# ----------------------------------------------------------------- search
_cache = TTLCache(90, 120)


SORTS = {"popular": ("downloads", 2), "relevance": ("relevance", 1), "updated": ("updated", 3), "newest": ("newest", 11),
         "follows": ("follows", 2)}
PAGE = 30
CATS_RE = re.compile(r"^[a-z0-9-]{0,30}$")
CF_LOADER = {"forge": 1, "fabric": 4, "quilt": 5, "neoforge": 6}


def _mr_hit(h):
    return {"id": h["project_id"], "slug": h.get("slug"), "name": h["title"], "desc": h["description"],
            "icon": h.get("icon_url"), "downloads": h["downloads"], "follows": h.get("follows", 0),
            "author": h.get("author", ""), "updated": (h.get("date_modified") or "")[:10],
            "cats": [c for c in (h.get("display_categories") or h.get("categories") or [])][:6],
            "banner": h.get("featured_gallery") or ((h.get("gallery") or [None])[0]),
            "server": h.get("server_side"), "client": h.get("client_side"), "color": h.get("color")}


def _cf_hit(m, prefix=""):
    cats = [c.get("name", "") for c in (m.get("categories") or [])][:5]
    shots = m.get("screenshots") or []
    return {"id": prefix + str(m["id"]), "slug": m.get("slug"), "name": m["name"], "desc": m.get("summary", ""),
            "icon": (m.get("logo") or {}).get("thumbnailUrl"), "downloads": int(m.get("downloadCount", 0)),
            "follows": int(m.get("thumbsUpCount", 0)), "author": ", ".join(a["name"] for a in (m.get("authors") or [])[:2]),
            "updated": (m.get("dateModified") or "")[:10], "cats": cats,
            "banner": shots[0].get("thumbnailUrl") if shots else None, "server": None, "client": None,
            "blocked": m.get("allowModDistribution") is False}


def search(src, q, offset=0, sort="popular", mc="", cat="", loader=""):
    offset = max(0, min(int(offset or 0), 9000))
    sort = sort if sort in SORTS else "popular"
    mc = mc if re.fullmatch(r"[\w.\-]{0,20}", mc or "") else ""
    cat = cat if CATS_RE.match(cat or "") else ""
    loader = loader if loader in CF_LOADER else ""
    key = ("packs", src, q, offset, sort, mc, cat, loader)
    hit = _cache.get_fresh(key)
    if hit is not None:
        return hit
    if src == "modrinth":
        facets = [["project_type:modpack"]] + ([[f"versions:{mc}"]] if mc else []) + \
                 ([[f"categories:{cat}"]] if cat else []) + ([[f"categories:{loader}"]] if loader else [])
        index = "relevance" if (q and sort == "popular") else SORTS[sort][0]
        r = http("https://api.modrinth.com/v2/search?" + urllib.parse.urlencode(
            {"query": q, "facets": json.dumps(facets), "limit": PAGE, "offset": offset, "index": index}))
        res = {"total": r["total_hits"], "hits": [_mr_hit(h) for h in r["hits"]]}
    else:
        params = {"gameId": 432, "classId": 4471, "searchFilter": q, "sortField": 1 if (q and sort == "popular") else SORTS[sort][1],
                  "sortOrder": "desc", "pageSize": PAGE, "index": offset}
        if mc:
            params["gameVersion"] = mc
        if loader:
            params["modLoaderType"] = CF_LOADER[loader]
        r = cf("/v1/mods/search?" + urllib.parse.urlencode(params))
        res = {"total": r.get("pagination", {}).get("totalCount", len(r["data"])), "hits": [_cf_hit(m) for m in r["data"]]}
    return _cache.put(key, res)


# ---------------------------------------------------------------- install
def finish_pack(d, meta):
    (d / "minecraft" / "mods").mkdir(parents=True, exist_ok=True)
    if (d / "overrides").exists():
        shutil.copytree(d / "overrides", d / "minecraft", dirs_exist_ok=True)
    meta.setdefault("installed", int(time.time()))
    write_json(d / "pack.json", meta)
    (d / ".installing").unlink(missing_ok=True)


def mark_installing(d):
    """Marks a folder as a half-finished install; Hearth removes such folders on its next start."""
    d.mkdir(parents=True, exist_ok=True)
    (d / ".installing").touch()


def install_mrpack(z, slug, title, version, job):
    """Install a Modrinth .mrpack (already opened as a zip) into packs/<slug>."""
    d = PACKS / slug
    register_cleanup(d)
    mark_installing(d)
    idx = json.loads(z.read("modrinth.index.json"))
    deps = idx["dependencies"]
    loader, lver = next(((k.replace("-loader", ""), deps[k])
                         for k in ("fabric-loader", "quilt-loader", "neoforge", "forge")
                         if k in deps), ("vanilla", ""))
    mc = d / "minecraft"
    items, files = [], []
    for fi in idx["files"]:
        env = fi.get("env") or {}
        if env.get("client") != "unsupported":
            items.append((fi["downloads"], safe_path(mc, fi["path"]), (fi.get("hashes") or {}).get("sha1")))
        files.append({"path": fi["path"], "server": env.get("server") != "unsupported"})
    for sub in ("overrides", "server-overrides", "client-overrides"):
        extract(z, sub + "/", d / sub)
    fails = fetch_all(job, items)
    meta = {"name": title, "src": "modrinth", "version": version,
            "mc": deps["minecraft"], "loader": loader, "loader_ver": lver,
            "files": files}
    record_fails(meta, fails, d)
    finish_pack(d, meta)
    if (d / "client-overrides").exists():
        shutil.copytree(d / "client-overrides", mc, dirs_exist_ok=True)
    return slug


class _TmpZip(zipfile.ZipFile):
    """A downloaded archive opened straight from disk (not loaded into RAM); the file is deleted on close."""

    def __init__(self, path):
        super().__init__(path)
        self._tmp = Path(path)

    def close(self):
        try:
            super().close()
        finally:
            try:
                self._tmp.unlink(missing_ok=True)
            except OSError:
                pass


def fetch_zip(url, label, job):
    """Download a modpack archive with live progress (pausable / cancellable) and open it from disk."""
    tmp = HOME / "tmp" / f"dl-{hashlib.sha1(url.encode()).hexdigest()[:12]}.zip"
    setjob(job, f"Downloading {label}", progress=0.0)
    download(url, tmp, progress=lambda d, t: setjob(job, f"Downloading {label} – {d / 1048576:.1f} MB" + (f" of {t / 1048576:.1f} MB" if t else ""),
                                                    progress=(d / t) if t else None, nbytes=d))
    try:
        return _TmpZip(tmp)
    except zipfile.BadZipFile:
        tmp.unlink(missing_ok=True)
        raise ValueError("The downloaded modpack file is damaged. Try again.") from None


def pick_pack_version(pid, version_id=None):
    vs = http(f"https://api.modrinth.com/v2/project/{pid}/version")
    if not vs:
        raise RuntimeError("This modpack has no downloadable versions.")
    if version_id:
        v = next((x for x in vs if x["id"] == version_id), None)
        if not v:
            raise RuntimeError("That version of the modpack wasn't found.")
        return v
    return next((x for x in vs if x.get("version_type") == "release"), vs[0])


def install_modrinth(pid, job, version_id=None):
    proj = http(f"https://api.modrinth.com/v2/project/{pid}")
    v = pick_pack_version(pid, version_id)
    f = next((x for x in v["files"] if x.get("primary")), v["files"][0])
    setjob(job, "Starting…", title=proj["title"], icon=proj.get("icon_url"))
    with fetch_zip(f["url"], f"{proj['title']} {v['version_number']}", job) as z:
        slug = unique_slug(proj["slug"])               # never install over an instance you already have
        install_mrpack(z, slug, proj["title"], v["version_number"], job)
    update_meta(slug, lambda m: m.update(project_id=proj["id"], version_id=v["id"]))
    return slug


# ---- CurseForge without an API key: the website's own download endpoint
def cf_nokey_fetch(project_id, file_id, mods_dir):
    """Download a CurseForge mod file by id without an API key. Returns the file name."""
    url = f"https://www.curseforge.com/api/v1/mods/{int(project_id)}/files/{int(file_id)}/download"
    with common._open(urllib.request.Request(url, headers=UA), 120) as r:
        name = urllib.parse.unquote(Path(urllib.parse.urlparse(r.geturl()).path).name)
        cd = r.headers.get("Content-Disposition") or ""
        m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)', cd)
        if not name.endswith((".jar", ".zip")) and m:
            name = urllib.parse.unquote(m.group(1))
        if not name.endswith((".jar", ".zip")):
            raise IOError("didn't receive a mod file")
        dest = safe_path(mods_dir, os.path.basename(name))
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        with open(tmp, "wb") as f:
            shutil.copyfileobj(r, f, 1 << 16)
        tmp.replace(dest)
    return dest.name


def install_cf_zip(z, slug, name, version, job):
    """Install a CurseForge modpack .zip. Uses the API when you have a key, else key-free downloads."""
    d = PACKS / slug
    register_cleanup(d)
    mark_installing(d)
    man = json.loads(z.read("manifest.json"))
    mls = man["minecraft"]["modLoaders"]
    ml = next((x for x in mls if x.get("primary")), mls[0] if mls else None)
    loader, lver = ml["id"].split("-", 1) if ml else ("vanilla", "")
    mc = d / "minecraft"
    extract(z, man.get("overrides", "overrides") + "/", d / "overrides")
    if cf_key():
        infos, items, files = cf_pack_items(man, mc)
        fails = fetch_all(job, items)
        nofile = [f for f in man["files"] if f["fileID"] not in {i["id"] for i in infos}]   # removed from CurseForge
    else:
        files, fails, nofile, count = [], [], [], [0]
        total = max(1, len(man["files"]))

        def one(f):
            try:
                checkpoint()
                n = cf_nokey_fetch(f["projectID"], f["fileID"], mc / "mods")
                files.append({"path": f"mods/{n}", "server": True})
            except Cancelled:
                raise
            except Exception as e:
                nofile.append({**f, "why": friendly(e)})
            count[0] += 1
            setjob(job, f"Downloading mods {count[0]}/{total}", progress=count[0] / total)
        with ThreadPoolExecutor(min(6, int(cfg().get("parallel", 8)))) as ex:
            list(ex.map(bind_job(one), man["files"]))
    meta = {"name": name, "src": "curseforge", "version": version,
            "mc": man["minecraft"]["version"], "loader": loader, "loader_ver": lver,
            "files": files}
    record_fails(meta, fails, d)
    for f in nofile:
        nm = f"project {f['projectID']} file {f['fileID']}"
        meta["failed"].append(f"{nm}: {f.get('why') or 'It is no longer on CurseForge.'}")
        meta["failed_files"].append({"name": nm, "project": f["projectID"], "file": f["fileID"], "server": True})
    sort_packs(slug, files)
    finish_pack(d, meta)
    return slug


def cf_pack_items(man, mc):
    """(file infos, download items, file list) for the files a CurseForge modpack manifest asks for."""
    infos = cf("/v1/mods/files", {"fileIds": [f["fileID"] for f in man["files"]]})["data"]
    items, files = [], []
    for i in infos:
        name = os.path.basename(i["fileName"])
        url = i.get("downloadUrl") or \
            f"https://edge.forgecdn.net/files/{i['id'] // 1000}/{i['id'] % 1000}/{urllib.parse.quote(name)}"
        sha1 = next((h["value"].lower() for h in i.get("hashes") or [] if h.get("algo") == 1 and h.get("value")), None)
        gv = i.get("gameVersions") or []
        items.append(([url], mc / "mods" / name, sha1))
        files.append({"path": f"mods/{name}", "server": not ("Client" in gv and "Server" not in gv)})
    return infos, items, files


def _missing_from_source(meta, d, job):
    """For instances installed by older versions: look the failed files up again in the modpack they came from."""
    pid, ver = meta.get("project_id"), meta.get("version_id")
    want = [f.rsplit(": ", 1)[0] if f.startswith("project ") else f for f in meta.get("failed", [])]
    if not pid or not ver:
        raise RuntimeError("Hearth doesn't know where this modpack came from, so it can't fetch the files again. "
                           "Install the modpack again, or add the files yourself.")
    mc, out = d / "minecraft", []
    if meta.get("src") == "curseforge":
        fl = cf(f"/v1/mods/{int(pid)}/files/{int(ver)}")["data"]
        url = fl.get("downloadUrl") or f"https://edge.forgecdn.net/files/{fl['id'] // 1000}/{fl['id'] % 1000}/{urllib.parse.quote(fl['fileName'])}"
        with fetch_zip(url, "the modpack's file list", job) as z:
            man = json.loads(z.read("manifest.json"))
        _, items, files = cf_pack_items(man, mc)
    else:
        v = pick_pack_version(pid, ver)
        f = next((x for x in v["files"] if x.get("primary")), v["files"][0])
        with fetch_zip(f["url"], "the modpack's file list", job) as z:
            idx = json.loads(z.read("modrinth.index.json"))
        items = [(x["downloads"], safe_path(mc, x["path"]), (x.get("hashes") or {}).get("sha1")) for x in idx["files"]]
        files = [{"path": x["path"], "server": (x.get("env") or {}).get("server") != "unsupported"} for x in idx["files"]]
    for it, f in zip(items, files):
        if any(w.startswith(it[1].name + ": ") for w in want):
            out.append({"name": it[1].name, "path": f["path"], "urls": it[0], "sha1": it[2], "server": f["server"]})
    return out


def do_retry_failed(slug):
    """Download the files a modpack install couldn't get the first time, for the game and for its server."""
    job = "retry:" + slug
    try:
        meta = read_meta(slug)
        setjob(job, "Looking up the missing files…", kind="mod", slug=slug, title=meta.get("name"), icon=meta.get("icon"),
               retry={"url": "/api/pack/retry", "body": {"slug": slug}})
        d = PACKS / slug
        mc = d / "minecraft"
        todo = meta.get("failed_files") or _missing_from_source(meta, d, job)
        left, got = [], []
        for n, f in enumerate(todo):
            setjob(job, f"Downloading {f['name']}", progress=n / max(1, len(todo)))
            try:
                if f.get("project"):
                    name = cf_nokey_fetch(f["project"], f["file"], mc / "mods")
                    got.append({**f, "path": f"mods/{name}"})
                else:
                    get_file(f["urls"], safe_path(mc, f["path"]), f.get("sha1"))
                    got.append(f)
            except Exception as e:
                left.append((f, friendly(e)))
        done = [{"path": f["path"], "server": f.get("server", True)} for f in got]
        sort_packs(slug, done)

        def fn(m):
            known = {os.path.basename(f["path"]) for f in done}
            m["files"] = [f for f in m.get("files", []) if os.path.basename(f["path"]) not in known] + done
            m["failed"] = [f"{f['name']}: {why}" for f, why in left]
            m["failed_files"] = [f for f, _ in left]
        update_meta(slug, fn)
        if meta.get("server_ready"):
            for f in done:
                if f["server"] and f["path"].startswith("mods/"):
                    link_or_copy(mc / f["path"], safe_path(d / "server", f["path"]))
        if left:
            setjob(job, f"{len(left)} file{'s' if len(left) != 1 else ''} still couldn't be downloaded: "
                        f"{left[0][0]['name']} – {left[0][1]}", done=True, err=True)
        else:
            setjob(job, f"Downloaded {len(got)} missing file{'s' if len(got) != 1 else ''}" if got else "Nothing is missing", done=True)
    except Exception as e:
        fail(job, "Couldn't get the missing files", e)


def import_pack_file(path, job):
    """Install a Modrinth .mrpack or a CurseForge modpack .zip from disk."""
    try:
        z = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        raise ValueError("That file isn't a modpack (.mrpack or CurseForge .zip).") from None
    try:
        return _import_zip(z, job)
    finally:
        z.close()


def _import_zip(z, job):
    names = set(z.namelist())
    if "modrinth.index.json" in names:
        idx = json.loads(z.read("modrinth.index.json"))
        title, kind = (idx.get("name") or "Imported pack")[:40], "mr"
        ver = idx.get("versionId", "")
    elif "manifest.json" in names:
        man = json.loads(z.read("manifest.json"))
        if "minecraft" not in man:
            raise ValueError("That zip isn't a modpack.")
        title, kind, ver = (man.get("name") or "Imported pack")[:40], "cf", man.get("version", "")
    else:
        raise ValueError("That doesn't look like a Modrinth (.mrpack) or CurseForge modpack .zip.")
    slug = unique_slug(title)
    setjob(job, f"Importing {title}…", title=title)
    with z:
        (install_mrpack if kind == "mr" else install_cf_zip)(z, slug, title, ver, job)
    return slug


def do_import(path):
    job = "import:" + os.path.basename(path)
    try:
        setjob(job, "Reading modpack file…", kind="import", title=os.path.basename(path).split("-", 1)[-1])
        slug = import_pack_file(path, job)
        n = len(read_meta(slug).get("failed", []))
        setjob(job, f"Imported {read_meta(slug)['name']}" + (f" ({n} downloads failed)" if n else ""), done=True,
               err=False, slug=slug)
    except Exception as e:
        fail(job, "Import failed", e)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def install_curseforge(pid, job, file_id=None):
    mod = cf(f"/v1/mods/{pid}")["data"]
    setjob(job, "Starting…", title=mod["name"], icon=(mod.get("logo") or {}).get("thumbnailUrl"))
    if file_id:
        fl = cf(f"/v1/mods/{pid}/files/{int(file_id)}")["data"]
    else:                                           # the pack's main file, else its newest file
        fl = None
        if mod.get("mainFileId"):
            try:
                fl = cf(f"/v1/mods/{pid}/files/{int(mod['mainFileId'])}")["data"]
            except Exception:
                fl = None
        if not fl:
            files = sorted(mod.get("latestFiles") or [], key=lambda f: f.get("fileDate", ""), reverse=True)
            fl = files[0] if files else cf(f"/v1/mods/{pid}/files?pageSize=1")["data"][0]
    url = fl.get("downloadUrl") or f"https://edge.forgecdn.net/files/{fl['id'] // 1000}/{fl['id'] % 1000}/{urllib.parse.quote(fl['fileName'])}"
    with fetch_zip(url, mod["name"], job) as z:
        slug = unique_slug(re.sub(r"[^a-z0-9._-]+", "-", mod["slug"].lower()))
        install_cf_zip(z, slug, mod["name"], fl["displayName"], job)
    update_meta(slug, lambda m: m.update(project_id=str(mod["id"]), version_id=str(fl["id"])))
    return slug


def do_install(src, pid, icon=None, version=None):
    job = f"{src}:{pid}"
    try:
        setjob(job, "Starting…", kind="pack", icon=icon,
               retry={"url": "/api/install", "body": {"src": src, "id": pid, "icon": icon, "version": version}})
        slug = install_modrinth(pid, job, version) if src == "modrinth" else install_curseforge(pid, job, version)
        meta = read_meta(slug)
        if icon:
            update_meta(slug, lambda m: m.update(icon=icon))
        n = len(meta.get("failed", []))
        setjob(job, f"Installed {meta['name']}" + (f" ({n} downloads failed)" if n else ""), done=True, slug=slug)
    except Exception as e:
        fail(job, "Install failed", e)


# ----------------------------------------------------------------- server
def install_loader(meta, srv, java="java"):
    mc, loader, v = meta["mc"], meta["loader"], meta["loader_ver"]
    if loader == "vanilla":
        download(mclaunch.vanilla_json(mc)["downloads"]["server"]["url"], srv / "server.jar")
        return ["-jar", "server.jar"]
    if loader == "fabric":
        inst = http("https://meta.fabricmc.net/v2/versions/installer")[0]["version"]
        download(f"https://meta.fabricmc.net/v2/versions/loader/{mc}/{v}/{inst}/server/jar",
                 srv / "server.jar")
        return ["-jar", "server.jar"]
    if loader == "quilt":
        inst = srv / "quilt-installer.jar"
        download(http("https://meta.quiltmc.org/v3/versions/installer")[0]["url"], inst)
        r = subprocess.run([java, "-jar", inst.name, "install", "server", mc, v, "--download-server", "--install-dir=."],
                           cwd=srv, capture_output=True, encoding="utf-8", errors="replace", creationflags=mclaunch.NOWIN)
        inst.unlink(missing_ok=True)
        if r.returncode != 0 or not (srv / "quilt-server-launch.jar").exists():
            raise RuntimeError("Loader installer failed:\n" + (r.stdout + r.stderr)[-600:])
        return ["-jar", "quilt-server-launch.jar"]
    if loader in ("forge", "neoforge"):
        if loader == "forge":
            ver = f"{mc}-{v}"
            url = f"https://maven.minecraftforge.net/net/minecraftforge/forge/{ver}/forge-{ver}-installer.jar"
        else:
            url = f"https://maven.neoforged.net/releases/net/neoforged/neoforge/{v}/neoforge-{v}-installer.jar"
        inst = srv / "installer.jar"
        download(url, inst)
        r = subprocess.run([java, "-jar", "installer.jar", "--installServer"], cwd=srv, capture_output=True,
                           encoding="utf-8", errors="replace", creationflags=mclaunch.NOWIN)
        if r.returncode != 0:
            raise RuntimeError("Loader installer failed:\n" + (r.stdout[-600:] + r.stderr[-600:]))
        os.remove(inst)
        name = "win_args.txt" if sys.platform == "win32" else "unix_args.txt"
        found = glob.glob(str(srv / "libraries" / "**" / name), recursive=True)
        if found:
            return ["@user_jvm_args.txt", "@" + os.path.relpath(found[0], srv)]
        jar = next(iter(glob.glob(str(srv / "forge-*.jar"))), None)   # old Forge
        if not jar:
            raise RuntimeError("Could not find the installed server launcher")
        return ["-jar", os.path.basename(jar)]
    raise RuntimeError(f"Hearth can't build {loader.capitalize()} servers yet.")


def server_java(meta, report=lambda m, f=None: None):
    """Java for a pack's server: your choice > system > automatic download."""
    return ensure_java(needed_java(meta["mc"]), meta.get("java_path") or cfg().get("java_path"),
                       report, cfg().get("auto_java", True))


def pack_ram_mb(meta):
    return int(meta.get("ram_mb") or int(meta.get("ram", 2)) * 1024)


def do_create_server(slug, ram_mb, eula=False):
    job = "server:" + slug
    try:
        d = PACKS / slug
        meta = read_meta(slug)
        setjob(job, "Preparing the server…", kind="server", slug=slug, title=meta.get("name"), icon=meta.get("icon"))
        if procs.get(slug) and procs[slug].poll() is None:
            raise RuntimeError("Stop the server first.")
        java = server_java(meta, lambda m, f=None: setjob(job, m, progress=f))
        srv, mc = d / "server", d / "minecraft"
        srv.mkdir(exist_ok=True)
        setjob(job, "Copying server-side mods")
        rebuild = bool(meta.get("server_ready"))     # already had a server: keep its configs and switched-off mods
        for f in meta["files"]:
            if f["server"] and f["path"].split("/")[0] not in SKIP_ON_SERVER and (mc / f["path"]).exists():
                dst = srv / f["path"]
                if not dst.with_name(dst.name + ".disabled").exists():
                    link_or_copy(mc / f["path"], dst)
        ov = d / "overrides"
        if ov.exists() and not rebuild:
            for item in ov.iterdir():
                if item.name in SKIP_ON_SERVER:
                    continue
                if item.is_dir():
                    shutil.copytree(item, srv / item.name, dirs_exist_ok=True)
                else:
                    shutil.copy2(item, srv / item.name)
        if (d / "server-overrides").exists() and not rebuild:
            shutil.copytree(d / "server-overrides", srv, dirs_exist_ok=True)
        setjob(job, f"Installing {meta['loader']} {meta['loader_ver']} for Minecraft {meta['mc']}")
        meta["cmd"] = install_loader(meta, srv, java)
        off = []
        if meta["loader"] != "vanilla":
            setjob(job, "Looking for mods that only work in the game…")
            try:
                off = disable_client_only(slug)
            except Cancelled:
                raise
            except Exception as e:                  # offline: the server may still work, and can be checked later
                print(f"client-only check: {e}", file=sys.stderr)
        if eula:
            (srv / "eula.txt").write_text("eula=true\n")
        cmd = meta["cmd"]

        def fn(m):                                  # merge: the user may have changed the pack meanwhile
            m["cmd"], m["ram_mb"], m["server_ready"] = cmd, int(ram_mb), True
            m.pop("ram", None)
            m.pop("server_stale", None)
        update_meta(slug, fn)
        setjob(job, "Server ready" + (f" – {len(off)} game-only mods were left out" if off else ""), done=True)
    except Exception as e:
        fail(job, "Server setup failed", e)


def disable_client_only(slug):
    """Turn off mods on the server that only work in the game (Sodium, minimaps…): they crash servers.
    They stay in the folder as .jar.disabled. Returns the names."""
    import manage
    off = manage.client_only(slug)
    for f in off:
        toggle_mod(slug, "server", f)
    return off


def do_fix_server_mods(slug):
    job = "server:" + slug
    try:
        meta = read_meta(slug)
        setjob(job, "Looking for mods that only work in the game…", kind="server", slug=slug, title=meta.get("name"), icon=meta.get("icon"))
        if procs.get(slug) and procs[slug].poll() is None:
            raise RuntimeError("Stop the server first.")
        off = disable_client_only(slug)
        SERVER_CRASH.pop(slug, None)
        setjob(job, f"Turned off {len(off)} game-only mod{'s' if len(off) != 1 else ''} on the server" if off else
               "No game-only mods found on the server", done=True)
    except Exception as e:
        fail(job, "Couldn't check the server's mods", e)


procs, logs, logn, sstats = {}, {}, {}, {}
SERVER_CRASH = {}                   # slug -> {"ts", "code", "reasons"} when a server stopped by itself
_start_lock = threading.Lock()
RUNNING = []                        # hearth.py adds its "is the game running?" check


def jvm_flags(meta, java=None):
    """Memory-lean flags: small initial heap that grows on demand, G1 that returns
    unused memory to the OS. Modern-only flags are skipped on old Java."""
    ram = pack_ram_mb(meta)
    f = [f"-Xms{min(2048, ram)}M", f"-Xmx{ram}M", "-XX:+UseG1GC", "-XX:+ParallelRefProcEnabled",
         "-XX:MaxGCPauseMillis=200", "-XX:+DisableExplicitGC", "-XX:MinHeapFreeRatio=10",
         "-XX:MaxHeapFreeRatio=30"]
    if java_major(java or server_java(meta)) >= 17:
        f += ["-XX:G1PeriodicGCInterval=60000", "-XX:+UseStringDeduplication"]
    extra = mclaunch.split_args(cfg().get("jvm_args")) + mclaunch.split_args(meta.get("jvm_args"))
    return mclaunch.join_jvm(f, extra)


def eula_ok(slug):
    f = PACKS / slug / "server" / "eula.txt"
    try:
        return bool(re.search(r"^\s*eula\s*=\s*true\s*$", f.read_text(), re.M | re.I))
    except OSError:
        return False


def accept_eula(slug):
    srv = PACKS / slug / "server"
    srv.mkdir(parents=True, exist_ok=True)
    (srv / "eula.txt").write_text("eula=true\n")


def server_port(slug):
    try:
        return int(read_props(slug)["values"].get("server-port") or 25565)
    except ValueError:
        return 25565


def start_server(slug):
    with _start_lock:                               # two quick clicks must not start it twice
        _start_server(slug)


def _start_server(slug):
    if slug in procs and procs[slug].poll() is None:
        return
    if not eula_ok(slug):
        raise ValueError("Accept the Minecraft EULA first (button on the server page).")
    d = PACKS / slug
    meta = read_meta(slug)
    if (SERVER_CRASH.get(slug) or {}).get("fixing"):
        raise ValueError("Hearth is still repairing this server. Try again in a moment.")
    if not meta.get("cmd"):
        raise ValueError("This instance has no server yet. Create it on the Server tab.")
    port = server_port(slug)
    for other, pr in procs.items():
        if other != slug and pr.poll() is None and server_port(other) == port:
            raise ValueError(f"The server of “{read_meta(other).get('name', other)}” already uses port {port}. "
                             "Stop it, or give this one another port in Server → Properties.")
    SERVER_CRASH.pop(slug, None)
    java = server_java(meta)
    cmd = [java] + jvm_flags(meta, java) + meta["cmd"] + ["nogui"]
    p = subprocess.Popen(cmd, cwd=d / "server", stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", bufsize=1,
                         creationflags=0x08000000 if sys.platform == "win32" else 0)
    procs[slug], logs[slug], logn[slug] = p, deque(maxlen=800), 0
    sstats[slug] = {"t0": time.time(), "hist": deque(maxlen=90), "state": "starting", "ping": None}
    st = sstats[slug]
    threading.Thread(target=_sampler, args=(slug, p, port), daemon=True).start()

    def pump():
        try:
            for line in p.stdout:
                logs[slug].append(line.rstrip()[:400])
                logn[slug] += 1
        except Exception:                           # never stop draining: a full pipe would freeze the server
            try:
                p.stdout.buffer.read() if hasattr(p.stdout, "buffer") else None
            except Exception:
                pass
        code = p.wait()
        logs[slug].append(f"[server exited with code {code}]")
        logn[slug] += 1
        if not st.get("stopping") and (code != 0 or not st.get("was_online")):   # it stopped by itself: say why
            import manage
            try:
                why = manage.diagnose_server(list(logs[slug]))
            except Exception:
                why = []
            SERVER_CRASH[slug] = {"ts": int(time.time()), "code": code, "reasons": why}
            try:
                if why and not CLOSING and read_meta(slug).get("srv_autofix", True):
                    manage.do_repair_server(slug, mods=not st.get("was_online"))    # it got online, so its mods do load
                auto_restart(slug, st)
            except Cancelled:
                pass
            except Exception as e:
                print(f"automatic restart: {e}", file=sys.stderr)
    threading.Thread(target=pump, daemon=True).start()


def _sampler(slug, proc, port):
    """Every 2 s: memory, CPU and a real status ping. Keeps the last 3 minutes for the graphs."""
    st, last, looked = sstats[slug], None, 0
    while proc.poll() is None and sstats.get(slug) is st:
        now = time.time()
        if now - looked > 30:
            looked = now
            auto_backup(slug, st, now)
        r = sysmon.proc_stats(proc.pid)
        mem = cpu = None
        if r:
            mem = r[0]
            if last and now > last[0]:
                cpu = max(0.0, min(100.0, (r[1] - last[1]) / (now - last[0]) / sysmon.NCPU * 100))
            last = (now, r[1])
        ping = sysmon.mc_ping("127.0.0.1", port)
        st["ping"] = ping
        st["was_online"] = st.get("was_online") or bool(ping)
        st["state"] = "online" if ping else "unresponsive" if st["was_online"] else "starting"
        st["hist"].append({"t": int(now), "mem": mem, "cpu": cpu, "ping": ping["latency_ms"] if ping else None,
                           "players": ping["online"] if ping else None})
        time.sleep(2)
    if sstats.get(slug) is st:
        st["state"] = "stopped"


def auto_backup(slug, st, now):
    """Server tab > Resources: a world backup every N hours while the server is online."""
    try:
        m = read_meta(slug)
        h = int(m.get("srv_backup_h") or 0)
        if h and st.get("state") == "online" and now - st.setdefault("backup_t", st["t0"]) >= h * 3600:
            st["backup_t"] = now
            threading.Thread(target=do_backup, args=(slug, int(m.get("srv_backup_keep") or 5)), daemon=True).start()
    except Exception as e:
        print(f"automatic backup: {e}", file=sys.stderr)


_revived = {}                       # slug -> times Hearth restarted a crashed server


def auto_restart(slug, st):
    """Start a server again after it crashed, at most 3 times in 15 minutes so a broken one doesn't loop."""
    if not st.get("was_online") or not read_meta(slug).get("srv_autorestart"):
        return
    now = time.time()
    _revived[slug] = [t for t in _revived.get(slug, []) if now - t < 900]
    if len(_revived[slug]) >= 3:
        return
    time.sleep(5)
    if sstats.get(slug) is not st or CLOSING:           # started or removed by hand meanwhile, or Hearth is closing
        return
    _revived[slug].append(now)
    start_server(slug)
    logs[slug].append("[Hearth restarted the server after a crash]")


def server_stats(slug):
    p, st = procs.get(slug), sstats.get(slug)
    if not p or p.poll() is not None or not st:
        return {"running": False}
    h = list(st["hist"])
    cur = h[-1] if h else {}
    ping = st.get("ping") or {}
    return {"running": True, "state": st["state"], "uptime": int(time.time() - st["t0"]), "mem_mb": cur.get("mem"), "cpu": cur.get("cpu"),
            "latency_ms": ping.get("latency_ms"), "players": ping.get("online"), "max_players": ping.get("max"),
            "names": ping.get("names") or [], "version": ping.get("version", ""), "motd": ping.get("motd", ""),
            "hist": h}


def restart_server(slug):
    job = "restart:" + slug
    try:
        meta = read_meta(slug)
        setjob(job, "Saving the world and stopping…", kind="server", slug=slug, title=meta.get("name"), icon=meta.get("icon"))
        send(slug, "stop")
        p = procs.get(slug)
        if p:
            try:
                p.wait(90)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(10)
        setjob(job, "Starting the server…")
        start_server(slug)
        setjob(job, "Server restarted", done=True)
    except Exception as e:                              # without this the server just stayed off, with no reason shown
        fail(job, "Couldn't restart the server", e)


def send(slug, text):
    p = procs.get(slug)
    if p and p.poll() is None:
        if text.strip().lstrip("/").lower() == "stop" and sstats.get(slug):
            sstats[slug]["stopping"] = True
        try:
            p.stdin.write(text + "\n")
            p.stdin.flush()
        except OSError:
            pass


CLOSING = []


def stop_all_servers(timeout=60):
    CLOSING.append(1)
    live = [(s, p) for s, p in procs.items() if p.poll() is None]
    for s, _ in live:
        send(s, "stop")
    for _, p in live:
        try:
            p.wait(timeout)
        except subprocess.TimeoutExpired:
            p.kill()


def count_mods(d):
    try:
        return sum(1 for f in os.scandir(d) if f.name.endswith((".jar", ".jar.disabled")))
    except OSError:
        return 0


_pack_cache = {}      # slug -> (stat key, parsed entry): the UI polls every 1-5 s, so only re-read what changed


def _mt(p):
    try:
        return os.stat(p).st_mtime_ns
    except OSError:
        return 0


def list_packs():
    out, seen = [], set()
    dflt = default_play_ram_mb()
    try:
        dirs = sorted(e.name for e in os.scandir(PACKS) if e.is_dir())
    except OSError:
        dirs = []
    for slug in dirs:
        d = PACKS / slug
        key = (_mt(d / "pack.json"), _mt(d / "minecraft" / "mods"), _mt(d / "server" / "mods"),
               _mt(d / "server" / "eula.txt"), dflt)
        if not key[0] or os.path.exists(d / ".installing"):
            continue
        seen.add(slug)
        hit = _pack_cache.get(slug)
        if not hit or hit[0] != key:
            try:
                m = json.loads((d / "pack.json").read_text(encoding="utf-8"))
            except Exception:
                continue
            m.pop("files", None)
            m.pop("failed_files", None)
            m["failed"] = m.get("failed") or []
            if m.get("loader") == "vanilla":
                m["loader_ver"] = ""
            m["slug"] = slug
            m["ram_mb"] = pack_ram_mb(m)
            m["mods"] = count_mods(d / "minecraft" / "mods")
            m["smods"] = count_mods(d / "server" / "mods")
            m["play_ram_mb"] = play_ram_mb(m)
            m["added_ids"] = [a["project_id"] for a in m.get("added", [])]
            m.pop("added", None)
            m["eula"] = eula_ok(slug)
            hit = _pack_cache[slug] = (key, m)
        m = dict(hit[1])
        m["running"] = slug in procs and procs[slug].poll() is None
        if slug in SERVER_CRASH and not m["running"]:
            m["server_crash"] = SERVER_CRASH[slug]
        out.append(m)
    for s in [s for s in _pack_cache if s not in seen]:
        _pack_cache.pop(s, None)
    return out


def open_folder(path):
    Path(path).mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(path)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


# --------------------------------------------------------------------- web
# ------------------------------------------------- mods / properties / settings
_modmeta = {}


def mod_info(path):
    """(display name, version) read from the jar's metadata. Cached by mtime."""
    key = (str(path), path.stat().st_mtime)
    if key in _modmeta:
        return _modmeta[key]
    name = ver = None
    try:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            if "fabric.mod.json" in names:
                j = json.loads(z.read("fabric.mod.json"))
                name, ver = j.get("name"), j.get("version")
            else:
                for n in ("META-INF/neoforge.mods.toml", "META-INF/mods.toml"):
                    if n in names:
                        t = z.read(n).decode("utf-8", "ignore")
                        m = re.search(r'displayName\s*=\s*"([^"]+)"', t)
                        name = m and m.group(1)
                        m = re.search(r'^\s*version\s*=\s*"([^"]+)"', t, re.M)
                        ver = m and m.group(1)
                        break
    except Exception:
        pass
    if ver and ver.startswith("${"):
        ver = None
    _modmeta[key] = (name, ver)
    return name, ver


def mods_dir(slug, side):
    if side not in ("client", "server"):
        raise ValueError("bad side")
    return PACKS / slug / ("minecraft" if side == "client" else "server") / "mods"


def mod_file(slug, side, name):
    if "/" in name or "\\" in name or not name.endswith((".jar", ".jar.disabled")):
        raise ValueError("bad mod name")
    return mods_dir(slug, side) / name


def list_mods(slug, side):
    d, out = mods_dir(slug, side), []
    if d.exists():
        for e in os.scandir(d):
            if e.is_file() and e.name.endswith((".jar", ".jar.disabled")):
                name, ver = mod_info(Path(e.path))
                out.append({"file": e.name, "name": name or re.sub(r"\.jar(\.disabled)?$", "", e.name),
                            "version": ver, "size": e.stat().st_size,
                            "enabled": not e.name.endswith(".disabled"),
                            "on_server": side == "client" and (PACKS / slug / "server" / "mods" / e.name).exists()})
    return sorted(out, key=lambda m: m["name"].lower())


def toggle_mod(slug, side, name):
    f = mod_file(slug, side, name)
    to = f.with_name(name[:-9] if name.endswith(".disabled") else name + ".disabled")
    if to.exists():                                  # both an enabled and a disabled copy: keep the one just switched
        import manage
        manage.delete_mod(slug, side, to.name)
    os.rename(f, to)


PROP_KEYS = {"motd", "server-port", "max-players", "difficulty", "gamemode", "online-mode", "white-list",
             "enforce-whitelist", "pvp", "allow-flight", "view-distance", "simulation-distance",
             "spawn-protection", "level-seed", "hardcore", "force-gamemode", "spawn-monsters", "spawn-animals",
             "spawn-npcs", "generate-structures", "allow-nether", "enable-command-block", "player-idle-timeout",
             "enable-status", "hide-online-players", "op-permission-level"}


def read_props(slug):
    f = PACKS / slug / "server" / "server.properties"
    vals = {}
    if f.exists():
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip() and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                vals[k.strip()] = v
    return {"exists": f.exists(), "values": vals}


def write_props(slug, values):
    f = PACKS / slug / "server" / "server.properties"
    lines = f.read_text(encoding="utf-8", errors="replace").splitlines() if f.exists() else []
    values = {k: str(v).replace("\n", " ").replace("\r", " ") for k, v in values.items() if k in PROP_KEYS}
    for k, v in values.items():
        if k in ("server-port", "max-players", "view-distance", "simulation-distance", "spawn-protection",
                 "player-idle-timeout", "op-permission-level") and not re.fullmatch(r"\d{1,6}", v.strip() or "x"):
            raise ValueError(f"'{k}' needs a whole number.")
        if k in ("pvp", "online-mode", "white-list", "enforce-whitelist", "allow-flight", "hardcore", "force-gamemode",
                 "spawn-monsters", "spawn-animals", "spawn-npcs", "generate-structures", "allow-nether",
                 "enable-command-block", "enable-status", "hide-online-players") and v not in ("true", "false"):
            raise ValueError(f"'{k}' must be true or false.")
    done = set()
    for i, line in enumerate(lines):
        k = line.split("=", 1)[0].strip()
        if "=" in line and not line.startswith("#") and k in values:
            lines[i] = f"{k}={values[k]}"
            done.add(k)
    lines += [f"{k}={v}" for k, v in values.items() if k not in done]
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")


def get_settings():
    c = cfg()
    return {"java_path": c.get("java_path", ""), "default_ram_mb": c.get("default_ram_mb"),
            "jvm_args": c.get("jvm_args", ""), "parallel": int(c.get("parallel", 8)),
            "cf_key_set": bool(common.own_cf_key()), "cf_ready": bool(cf_key()), "ms_client_id": c.get("ms_client_id", ""),
            "auto_java": bool(c.get("auto_java", True)),
            "launch_mode": c.get("launch_mode", "official"), "launch_chosen": bool(c.get("launch_chosen")),
            "offline_name": c.get("offline_name", ""),
            "theme": c.get("theme") or {"accent": "#ff7a1a", "mode": "dark"},
            "lite": bool(c.get("lite")),
            "update_check": c.get("update_check", True),
            "after_launch": c.get("after_launch", "keep"),
            "lib_sort": c.get("lib_sort", "recent"), "lib_view": c.get("lib_view", "grid"),
            "rpc": presence.settings(), "discord_app_id": c.get("discord_app_id", ""),
            "default_play_ram_mb": default_play_ram_mb(),
            **{k: c.get(k, v) for k, v in EXTRA_SETTINGS.items()}}


# Hearth 3 settings: key -> default (validated in save_settings)
EXTRA_SETTINGS = {"health_check": True, "backup_before_update": True, "snapshots_keep": 10, "rail_collapsed": False,
                  "mod_update_check": True, "start_page": "home", "game_win_w": 0, "game_win_h": 0,
                  "game_fullscreen": False, "game_jvm_preset": "default", "confirm_close": True,
                  "show_beta": False, "density": "comfortable", "ui_style": "glass"}
EXTRA_CHECK = {"health_check": bool, "backup_before_update": bool, "rail_collapsed": bool, "mod_update_check": bool,
               "game_fullscreen": bool, "confirm_close": bool, "show_beta": bool,
               "snapshots_keep": lambda v: max(1, min(50, int(v))),
               "start_page": lambda v: v if v in ("home", "library", "discover") else "home",
               "game_win_w": lambda v: max(0, min(7680, int(v or 0))), "game_win_h": lambda v: max(0, min(4320, int(v or 0))),
               "game_jvm_preset": lambda v: v if v in ("default", "performance", "lowmem") else "default",
               "ui_style": lambda v: v if v in ("glass", "solid") else "glass",
               "density": lambda v: v if v in ("comfortable", "compact") else "comfortable"}


def check_java(path):
    if path:
        _jv.pop(path, None)
        if java_major(path) == 0:
            raise RuntimeError("That Java path didn't run. Pick one from the list or leave it empty.")


def save_settings(b):
    with common.cfg_edit:
        _save_settings(b)


def _save_settings(b):
    c = cfg()
    if "java_path" in b:
        check_java(b["java_path"].strip())
        c["java_path"] = b["java_path"].strip()
    if b.get("default_ram_mb"):
        c["default_ram_mb"] = max(512, int(b["default_ram_mb"]))
    if "jvm_args" in b:
        mclaunch.split_args(b["jvm_args"])
        c["jvm_args"] = b["jvm_args"].strip()
    if "parallel" in b:
        c["parallel"] = max(1, min(16, int(b["parallel"])))
    if b.get("lib_sort") in ("recent", "name", "played"):
        c["lib_sort"] = b["lib_sort"]
    if b.get("lib_view") in ("grid", "list"):
        c["lib_view"] = b["lib_view"]
    if b.get("after_launch") in ("keep", "minimize", "close"):
        c["after_launch"] = b["after_launch"]
    if "update_check" in b:
        c["update_check"] = bool(b["update_check"])
    if isinstance(b.get("rpc"), dict):                      # Discord activity: only known bool keys
        cur = presence.settings()
        cur.update({k: bool(v) for k, v in b["rpc"].items() if k in presence.DEFAULTS})
        c["rpc"] = cur
    if "discord_app_id" in b:
        did = str(b["discord_app_id"] or "").strip()
        if did and not (did.isdigit() and 15 <= len(did) <= 25):
            raise ValueError("A Discord Application ID is a long number, like 1234567890123456789")
        c["discord_app_id"] = did
    if "lite" in b:
        c["lite"] = bool(b["lite"])
    if b.get("cf_key_clear"):
        c.pop("cf_key", None)
    if b.get("cf_key"):
        k = clean_key(b["cf_key"])
        if not common.CF_KEY_RE.fullmatch(k):
            raise ValueError(KEY_SHAPE)
        c["cf_key"] = k
    if "ms_client_id" in b:
        cid = b["ms_client_id"].strip()
        if cid and not re.fullmatch(r"[0-9a-fA-F-]{36}", cid):
            raise ValueError("A Client ID looks like 12345678-aaaa-bbbb-cccc-1234567890ab")
        c["ms_client_id"] = cid
    if "auto_java" in b:
        c["auto_java"] = bool(b["auto_java"])
    if b.get("launch_mode") in ("official", "hearth", "offline"):
        c["launch_mode"] = b["launch_mode"]
    if b.get("launch_chosen"):
        c["launch_chosen"] = True
    if "offline_name" in b:
        n = b["offline_name"].strip()
        if n and not re.fullmatch(r"\w{3,16}", n):
            raise ValueError("A username is 3 to 16 letters, numbers or underscores.")
        c["offline_name"] = n
    if isinstance(b.get("theme"), dict):
        t = b["theme"]
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", t.get("accent", "")) or t.get("mode") not in ("dark", "black", "light"):
            raise ValueError("Invalid theme.")
        th = {"accent": t["accent"], "mode": t["mode"]}
        if t.get("font", "modern") not in FONTS:
            raise ValueError("Invalid font.")
        th["font"] = t.get("font", "modern")
        th["scale"] = max(0.85, min(1.25, float(t.get("scale", 1))))
        bg = t.get("bg") or {}
        if bg.get("kind", "none") not in ("none", "preset", "image") or (bg.get("kind") == "preset" and bg.get("preset") not in BG_PRESETS):
            raise ValueError("Invalid background.")
        th["bg"] = {"kind": bg.get("kind", "none"), "preset": bg.get("preset", "aurora"),
                    "dim": max(0, min(85, int(bg.get("dim", 45)))), "blur": max(0, min(30, int(bg.get("blur", 0)))),
                    "ver": int(bg.get("ver", 0))}
        c["theme"] = th
    if b.get("default_play_ram_mb"):
        c["default_play_ram_mb"] = max(1024, int(b["default_play_ram_mb"]))
    for k, conv in EXTRA_CHECK.items():
        if k in b:
            try:
                c[k] = conv(b[k])
            except (TypeError, ValueError):
                raise ValueError(f"Invalid value for {k}.") from None
    save_cfg(c)
    if any(k in b for k in ("cf_key", "cf_key_clear")):
        _cache.clear()


PACK_OPTS = {"fav": bool, "group": lambda v: str(v).strip()[:24], "notes": lambda v: str(v)[:2000],
             "color": lambda v: v if re.fullmatch(r"#[0-9a-fA-F]{6}|", str(v)) else "",
             "win_w": lambda v: max(0, min(7680, int(v or 0))), "win_h": lambda v: max(0, min(4320, int(v or 0))),
             "fullscreen": lambda v: None if v in ("", None, "default") else bool(v), "join": lambda v: re.sub(r"[^\w.:-]", "", str(v))[:80],
             "launch_mode": lambda v: v if v in ("", "official", "offline", "hearth") else "",
             "jvm_preset": lambda v: v if v in ("", "default", "performance", "lowmem") else "",
             "health_check": bool, "srv_autorestart": bool, "srv_autofix": bool,
             "srv_backup_h": lambda v: max(0, min(48, int(v or 0))), "srv_backup_keep": lambda v: max(0, min(50, int(v or 0)))}


def save_pack_settings(slug, b):
    with _meta_lock:
        _save_pack_settings(slug, b)


def _save_pack_settings(slug, b):
    pj = PACKS / slug / "pack.json"
    m = read_meta(slug)
    was = (m.get("mc"), m.get("loader_ver"))
    for k in ("jvm_args", "play_jvm_args"):
        mclaunch.split_args(b.get(k))                  # an unclosed quote would stop the game from starting
    for k, conv in PACK_OPTS.items():
        if k in b:
            v = conv(b[k])
            if v is None or (v in ("", 0) and k not in ("fav", "fullscreen", "health_check", "srv_autorestart", "srv_autofix")):
                m.pop(k, None)
            else:
                m[k] = v
    if b.get("loader_ver") is not None and m.get("loader") != "vanilla":
        lv = str(b["loader_ver"]).strip()
        if not re.fullmatch(r"[\w.+-]{1,60}", lv):
            raise ValueError("Pick a loader version.")
        m["loader_ver"] = lv
    if b.get("mc"):
        mc = str(b["mc"]).strip()
        if not re.fullmatch(r"[\w.+ -]{1,40}", mc):
            raise ValueError("That isn't a Minecraft version.")
        if mc != m.get("mc") and m.get("loader") != "vanilla" and not b.get("loader_ver"):
            raise ValueError("Changing the Minecraft version needs a matching loader version too.")
        m["mc"] = mc
    if b.get("ram_mb"):
        m["ram_mb"] = max(512, int(b["ram_mb"]))
        m.pop("ram", None)
    if "java_path" in b:
        check_java(b["java_path"].strip())
        m["java_path"] = b["java_path"].strip()
    if "jvm_args" in b:
        m["jvm_args"] = b["jvm_args"].strip()
    if b.get("play_ram_mb"):
        m["play_ram_mb"] = max(1024, int(b["play_ram_mb"]))
    if "play_jvm_args" in b:
        m["play_jvm_args"] = b["play_jvm_args"].strip()
    if str(b.get("name", "")).strip():
        m["name"] = str(b["name"]).strip()[:40]
    if m.get("server_ready") and (m.get("mc"), m.get("loader_ver")) != was:
        m["server_stale"] = True                       # the server still has the old version installed
    write_json(pj, m)


def lan_ip():
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


OPEN_OK = {"minecraft", "server", "backups", "snapshots", "minecraft/mods", "server/mods", "minecraft/resourcepacks",
           "minecraft/shaderpacks", "minecraft/saves", "minecraft/config", "minecraft/logs", "minecraft/crash-reports",
           "minecraft/screenshots"}




# --------------------------------------------------------------- instances
LOADERS = ("vanilla", "fabric", "quilt", "forge", "neoforge")
_meta_lock = threading.RLock()


def read_meta(slug):
    try:
        return json.loads((PACKS / slug / "pack.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError("That instance doesn't exist any more.") from None


def update_meta(slug, fn):
    with _meta_lock:
        m = read_meta(slug)
        fn(m)
        write_json(PACKS / slug / "pack.json", m)


def default_play_ram_mb():
    c = cfg().get("default_play_ram_mb")
    return int(c) if c else max(2048, min(8192, int(total_ram_gb() * 0.4 * 2) * 512))


def play_ram_mb(meta):
    return int(meta.get("play_ram_mb") or default_play_ram_mb())


def unique_slug(name):
    base = re.sub(r"[^a-z0-9._-]+", "-", name.lower()).strip("-.") or "instance"
    s, i = base, 2
    while (PACKS / s).exists():
        s, i = f"{base}-{i}", i + 1
    return s


def create_instance(name, mc, loader, lver):
    name = (name or "").strip()[:40]
    if not name:
        raise ValueError("Give your instance a name.")
    if loader not in LOADERS:
        raise ValueError("Unknown mod loader.")
    if loader != "vanilla" and not lver:
        raise ValueError("Pick a loader version.")
    if not re.fullmatch(r"[\w.+ -]{1,40}", mc or ""):
        raise ValueError("Pick a Minecraft version.")
    slug = unique_slug(name)
    d = PACKS / slug
    (d / "minecraft" / "mods").mkdir(parents=True)
    meta = {"name": name, "src": "custom", "version": "", "mc": mc, "loader": loader,
            "loader_ver": (lver or "") if loader != "vanilla" else "", "files": [], "failed": [], "added": [], "installed": int(time.time())}
    write_json(d / "pack.json", meta)
    return slug


def forget_file(slug, filename):
    """After a client mod is deleted, drop it from the pack's records."""
    def fn(m):
        m["files"] = [f for f in m.get("files", []) if os.path.basename(f["path"]) != filename]
        m["added"] = [a for a in m.get("added", []) if a["file"] != filename]
    update_meta(slug, fn)


def copy_mod_to_server(slug, name):
    if not read_meta(slug).get("server_ready"):
        raise RuntimeError("Create the server first.")
    src, base = mod_file(slug, "client", name), name.removesuffix(".disabled")
    if src.exists():
        (mods_dir(slug, "server") / (base + ".disabled")).unlink(missing_ok=True)
    link_or_copy(src, mods_dir(slug, "server") / base)


# -------------------------------------------------------- mod browser (Modrinth)
def mr_loaders(loader):
    return ["quilt", "fabric"] if loader == "quilt" else [loader]


MOD_TYPES = ("mod", "resourcepack", "shader")


def search_mods(q, slug, offset=0, sort="", cat="", env="", ptype="mod"):
    m = read_meta(slug)
    ptype = ptype if ptype in MOD_TYPES else "mod"
    if m["loader"] == "vanilla" and ptype == "mod":
        raise ValueError("Vanilla instances can't run mods. Make an instance with Fabric, Quilt, Forge or NeoForge.")
    cat = cat if CATS_RE.match(cat or "") else ""
    facets = [[f"project_type:{ptype}"], [f"versions:{m['mc']}"]]
    if ptype == "mod":
        facets.append([f"categories:{l}" for l in mr_loaders(m["loader"])])
    if cat:
        facets.append([f"categories:{cat}"])
    if env == "client":
        facets.append(["client_side:required", "client_side:optional"])
    elif env == "server":
        facets.append(["server_side:required", "server_side:optional"])
    index = SORTS[sort][0] if sort in SORTS and sort != "popular" else ("relevance" if q else "downloads")
    key = ("mods", q, slug, m["mc"], m["loader"], int(offset), index, cat, env, ptype)
    hit = _cache.get_fresh(key)
    if hit is not None:
        return hit
    r = http("https://api.modrinth.com/v2/search?" + urllib.parse.urlencode(
        {"query": q, "facets": json.dumps(facets), "limit": 30, "offset": int(offset), "index": index}))
    return _cache.put(key, {"total": r["total_hits"], "hits": [_mr_hit(h) for h in r["hits"]]})


def pick_version(pid, mc, loader, ptype="mod"):
    q = {"game_versions": json.dumps([mc])}
    if ptype == "mod":
        q["loaders"] = json.dumps(mr_loaders(loader))
    vs = http(f"https://api.modrinth.com/v2/project/{pid}/version?" + urllib.parse.urlencode(q))
    return next((v for v in vs if v["version_type"] == "release"), vs[0] if vs else None)


PTYPE_DIR = {"mod": "mods", "resourcepack": "resourcepacks", "shader": "shaderpacks"}


def install_mod(slug, pid, seen=None, job=None, version_id=None):
    """Install a Modrinth mod (or resource pack / shader) plus its required dependencies. Returns the titles installed."""
    seen = set() if seen is None else seen
    if pid in seen:
        return []
    as_dep = bool(seen)                                   # called for a mod that another one requires
    seen.add(pid)
    meta = read_meta(slug)
    if not version_id and any(a["project_id"] == pid and (mods_dir(slug, "client") / a["file"]).exists()
                              for a in meta.get("added", [])):
        return []                                      # installed and still there (a deleted file is fetched again)
    mc, loader = meta["mc"], meta["loader"]
    proj = http(f"https://api.modrinth.com/v2/project/{pid}")
    ptype = proj.get("project_type", "mod") if proj.get("project_type") in PTYPE_DIR else "mod"
    if ptype == "mod" and loader == "vanilla":
        raise RuntimeError("Vanilla instances can't run mods.")
    v = http(f"https://api.modrinth.com/v2/version/{version_id}") if version_id else pick_version(pid, mc, loader, ptype)
    if not v:
        raise RuntimeError(f"{proj['title']} has no version for Minecraft {mc}" + (f" on {LOADER_NAMES.get(loader, loader)}." if ptype == "mod" else "."))
    done = []
    for dep in v.get("dependencies", []):
        if dep.get("dependency_type") == "required" and dep.get("project_id"):
            try:
                done += install_mod(slug, dep["project_id"], seen, job)
            except Cancelled:
                raise
            except Exception as e:                     # the mod itself may still work; the mod check shows what's missing
                done.append(f"(a required mod couldn't be added: {friendly(e)})")
    if job:
        setjob(job, f"Installing {proj['title']}…")
    f = next((x for x in v["files"] if x.get("primary")), v["files"][0])
    name = os.path.basename(f["filename"])
    if ptype != "mod":                                 # resource packs / shaders: just the file
        dest = safe_path(PACKS / slug / "minecraft" / PTYPE_DIR[ptype], name)
        get_file([f["url"]], dest, (f.get("hashes") or {}).get("sha1"))
        return done + [proj["title"]]
    server_ok = proj.get("server_side") != "unsupported"
    had = (mods_dir(slug, "client") / name).exists()
    fetch_mod(slug, [f["url"]], name, (f.get("hashes") or {}).get("sha1"))
    if not one_copy(slug, name, as_dep and not version_id, had):
        return done
    if version_id:                                     # replacing a version: remove the old file of this project
        drop_old_files(slug, [a["file"] for a in meta.get("added", []) if a["project_id"] in (pid, proj.get("id")) and a["file"] != name])
    if meta.get("server_ready") and server_ok:
        try:
            copy_mod_to_server(slug, name)
        except Exception:
            pass

    def fn(m):
        m["files"] = [x for x in m.get("files", []) if x["path"] != f"mods/{name}"] + [{"path": f"mods/{name}", "server": server_ok}]
        m["added"] = [a for a in m.get("added", []) if a["project_id"] != pid]
        m["added"].append({"project_id": pid, "name": proj["title"], "file": name, "icon": proj.get("icon_url"),
                           "version": v.get("version_number")})
    update_meta(slug, fn)
    return done + [proj["title"]]


def fetch_mod(slug, urls, name, sha1=None):
    """Download a mod into the instance, replacing an older file that has the same name. The old file stays
    until the new one is complete, so a failed download never loses a mod."""
    dest = safe_path(mods_dir(slug, "client"), name)
    if dest.exists() and sha1 and sha1_of(dest) == sha1:
        return dest
    new = dest.with_name(dest.name + ".new")
    new.unlink(missing_ok=True)
    try:
        get_file(urls, new, sha1)
        os.replace(new, dest)
    finally:
        new.unlink(missing_ok=True)
    dest.with_name(dest.name + ".disabled").unlink(missing_ok=True)
    return dest


def drop_old_files(slug, names):
    """Remove replaced mod files from the game and the server, so two versions are never loaded together."""
    for n in names:
        for side in ("client", "server"):
            for f in (mods_dir(slug, side) / n, mods_dir(slug, side) / (n + ".disabled")):
                f.unlink(missing_ok=True)
        forget_file(slug, n)


def other_copies(slug, name):
    """Switched-on files in the game's mods folder that are the same mod as `name` (same mod id, other file)."""
    import manage
    me = manage.scan_jar(mods_dir(slug, "client") / name)
    if not me or not me["id"]:
        return []
    return [f for f, on, i in manage.scan_instance(slug) if on and f != name and i and i["id"] == me["id"]]


def one_copy(slug, name, dep, had):
    """A modpack often ships the mod already, under another file name. Two copies stop Minecraft from starting, so:
    a required mod that is already there stays as it is (returns False: the download isn't needed), and a mod the
    player picked replaces the old copy, which goes to the trash."""
    copies = other_copies(slug, name)
    if not copies:
        return True
    if dep:
        if not had:
            (mods_dir(slug, "client") / name).unlink(missing_ok=True)
        return False
    import manage
    for f in copies:
        manage.delete_mod(slug, "client", f)
        for s in (f, f + ".disabled"):
            (mods_dir(slug, "server") / s).unlink(missing_ok=True)
    return True


LOADER_NAMES = {"vanilla": "Vanilla", "fabric": "Fabric", "quilt": "Quilt", "forge": "Forge", "neoforge": "NeoForge"}


def cf_search_mods(q, slug, offset=0, sort=""):
    m = read_meta(slug)
    if m["loader"] == "vanilla":
        raise ValueError("Vanilla instances can't run mods. Make an instance with Fabric, Quilt, Forge or NeoForge.")
    params = {"gameId": 432, "classId": 6, "gameVersion": m["mc"], "modLoaderType": CF_LOADER[m["loader"]],
              "pageSize": 30, "index": int(offset), "sortOrder": "desc",
              "sortField": SORTS[sort][1] if sort in SORTS and sort != "popular" else (1 if q else 2)}
    if q:
        params["searchFilter"] = q
    key = ("cfmods", tuple(sorted(params.items())))
    hit = _cache.get_fresh(key)
    if hit is not None:
        return hit
    r = cf("/v1/mods/search?" + urllib.parse.urlencode(params))
    return _cache.put(key, {"total": r.get("pagination", {}).get("totalCount", len(r["data"])),
                            "hits": [_cf_hit(h, "cf:") for h in r["data"]]})


def install_cf_mod(slug, mid, seen=None, job=None, file_id=None):
    """Install a CurseForge mod plus required dependencies. Returns the names installed.
    file_id picks one exact file (Versions tab); it replaces the copy that is already installed."""
    seen = set() if seen is None else seen
    key = f"cf:{int(mid)}"
    if key in seen:
        return []
    as_dep = bool(seen)
    seen.add(key)
    meta = read_meta(slug)
    old = next((a for a in meta.get("added", []) if a["project_id"] == key), None)
    if old and not file_id and (mods_dir(slug, "client") / old["file"]).exists():
        return []
    mc, loader = meta["mc"], meta["loader"]
    mod = cf(f"/v1/mods/{int(mid)}")["data"]
    if file_id:
        fl = cf(f"/v1/mods/{int(mid)}/files/{int(file_id)}")["data"]
    else:
        files = cf(f"/v1/mods/{int(mid)}/files?" + urllib.parse.urlencode(
            {"gameVersion": mc, "modLoaderType": CF_LOADER.get(loader, 0), "pageSize": 20}))["data"]
        files.sort(key=lambda f: (f.get("releaseType") != 1, -(len(f.get("fileDate", "")) and
                                                               int(re.sub(r"\D", "", f["fileDate"])[:14] or 0))))
        if not files:
            raise RuntimeError(f"{mod['name']} has no file for Minecraft {mc} on {loader}.")
        fl = files[0]
    done = []
    for dep in fl.get("dependencies", []):
        if dep.get("relationType") == 3:
            try:
                done += install_cf_mod(slug, dep["modId"], seen, job)
            except Cancelled:
                raise
            except Exception as e:
                done.append(f"(a required mod couldn't be added: {friendly(e)})")
    if not fl.get("downloadUrl"):
        raise RuntimeError(f"{mod['name']}: its author only allows downloads on curseforge.com. Download the .jar "
                           "there and add it with 'Add .jar files'.")
    if job:
        setjob(job, f"Installing {mod['name']}…")
    name = os.path.basename(fl["fileName"])
    sha1 = next((h["value"] for h in fl.get("hashes", []) if h.get("algo") == 1), None)
    gv = fl.get("gameVersions", [])
    server_ok = not ("Client" in gv and "Server" not in gv)
    had = (mods_dir(slug, "client") / name).exists()
    fetch_mod(slug, [fl["downloadUrl"]], name, sha1)
    if not one_copy(slug, name, as_dep and not file_id, had):
        return done
    if old and old.get("file") and old["file"] != name:
        drop_old_files(slug, [old["file"]])
    if meta.get("server_ready") and server_ok:
        try:
            copy_mod_to_server(slug, name)
        except Exception:
            pass

    def fn(m):
        m["files"] = [x for x in m.get("files", []) if x["path"] != f"mods/{name}"] + [{"path": f"mods/{name}", "server": server_ok}]
        m["added"] = [a for a in m.get("added", []) if a["project_id"] != key]
        m["added"].append({"project_id": key, "name": mod["name"], "file": name,
                                          "icon": (mod.get("logo") or {}).get("thumbnailUrl")})
    update_meta(slug, fn)
    return done + [mod["name"]]


def add_jar(slug, filename, data):
    """Add a mod .jar the user downloaded themselves (from CurseForge or anywhere)."""
    name = re.sub(r"[^\w.+-]", "_", os.path.basename(filename))
    if not name.lower().endswith(".jar"):
        raise ValueError("Only .jar mod files can be added.")
    if not data.startswith(b"PK"):
        raise ValueError(f"{name} doesn't look like a valid mod file.")
    meta = read_meta(slug)
    if meta["loader"] == "vanilla":
        raise ValueError("Vanilla instances can't run mods.")
    dest = safe_path(mods_dir(slug, "client"), name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".new")          # a new file: the old one may be shared with other instances
    tmp.write_bytes(data)
    os.replace(tmp, dest)
    if meta.get("server_ready"):
        try:
            copy_mod_to_server(slug, name)
        except Exception:
            pass

    def fn(m):
        if not any(f["path"] == f"mods/{name}" for f in m.setdefault("files", [])):
            m["files"].append({"path": f"mods/{name}", "server": True})
        if not any(a["file"] == name for a in m.setdefault("added", [])):
            m["added"].append({"project_id": "file:" + name, "name": name[:-4], "file": name, "icon": None})
    update_meta(slug, fn)
    return name


def do_install_mod(slug, pid, version=None, title=None, icon=None):
    job = f"mod:{slug}:{pid}"
    try:
        setjob(job, "Installing…", kind="mod", slug=slug, title=title, icon=icon,
               retry={"url": "/api/mod/install", "body": {"slug": slug, "id": pid, "version": version, "title": title,
                                                         "icon": icon}})
        if str(pid).startswith("cf:"):
            names = install_cf_mod(slug, int(str(pid)[3:]), job=job, file_id=int(version) if version else None)
        else:
            names = install_mod(slug, pid, job=job, version_id=version)
        setjob(job, ("Installed " + ", ".join(names)) if names else "Already installed", done=True)
    except Exception as e:
        fail(job, "Couldn't install", e)


# ------------------------------------------------------------------ extras
def duplicate_instance(slug):
    src = PACKS / slug
    m = read_meta(slug)
    new = unique_slug(m["name"] + " copy")

    def cp(a, b):                     # mod jars are shared on disk; everything else is copied
        if a.endswith((".jar", ".jar.disabled")):
            try:
                return os.link(a, b)
            except OSError:
                pass
        return shutil.copy2(a, b)
    top = {str(src): {"server", "backups", "snapshots"}, str(src / "minecraft"): {"logs", "crash-reports"}}

    def ignore(d, names):                          # only skip these at the top levels, not inside configs
        return [n for n in names if n in top.get(str(Path(d)), ())]
    mark_installing(PACKS / new)                   # a copy that is cut off is cleaned up on the next start
    try:
        shutil.copytree(src, PACKS / new, copy_function=cp, ignore=ignore, dirs_exist_ok=True)
    except BaseException:
        shutil.rmtree(PACKS / new, ignore_errors=True)
        raise
    nm = read_meta(new)
    for k in ("server_ready", "cmd", "playtime_s", "last_played", "launches", "ram_mb", "fav", "server_stale", "client_only"):
        nm.pop(k, None)
    nm["name"] = (m["name"] + " copy")[:40]
    nm["installed"] = int(time.time())
    write_json(PACKS / new / "pack.json", nm)
    (PACKS / new / ".installing").unlink(missing_ok=True)
    return new


def do_duplicate(slug):
    job = "duplicate:" + slug
    try:
        m = read_meta(slug)
        setjob(job, "Copying mods, settings and worlds…", kind="pack", slug=slug, title=m.get("name"), icon=m.get("icon"))
        new = duplicate_instance(slug)
        setjob(job, f"Made “{read_meta(new)['name']}”", done=True, slug=new)
    except Exception as e:
        fail(job, "Couldn't duplicate", e)


_sha_cache = {}


def jar_sha1(path):
    """sha1 of a mod file, cached by path + size + mtime (hashing 200 mods on every check was slow)."""
    st = os.stat(path)
    k = (str(path), st.st_size, st.st_mtime_ns)
    h = _sha_cache.get(k)
    if not h:
        if len(_sha_cache) > 5000:
            _sha_cache.clear()
        h = _sha_cache[k] = sha1_of(path)
    return h


_upd_cache = {}


def check_updates(slug, cached=False):
    """Mods in this instance that have a newer version on Modrinth (matched by file hash)."""
    meta = read_meta(slug)
    if meta["loader"] == "vanilla":
        return []
    d = mods_dir(slug, "client")
    hashes = {}
    if d.exists():
        for e in os.scandir(d):
            if e.is_file() and e.name.endswith(".jar"):
                hashes[jar_sha1(e.path)] = e.name
    if not hashes:
        _upd_cache[slug] = (time.time(), [])
        return []
    sig = (tuple(sorted(hashes)), meta["mc"], meta["loader"], bool(cfg().get("show_beta", False)))
    hit = _upd_cache.get(slug)
    if cached and hit and len(hit) > 2 and hit[2] == sig and time.time() - hit[0] < 1800:
        return hit[1]
    r = http("https://api.modrinth.com/v2/version_files/update",
             {"hashes": list(hashes), "algorithm": "sha1", "loaders": mr_loaders(meta["loader"]),
              "game_versions": [meta["mc"]]})
    out = []
    betas = cfg().get("show_beta", False)
    for h, v in r.items():
        if v.get("version_type", "release") != "release" and not betas:
            continue                     # a beta/alpha is never offered as an "update" unless the user wants betas
        f = next((x for x in v["files"] if x.get("primary")), v["files"][0])
        if (f.get("hashes") or {}).get("sha1") != h and h in hashes:
            out.append({"file": hashes[h], "name": mod_info(d / hashes[h])[0] or hashes[h],
                        "version": v["version_number"], "new_file": os.path.basename(f["filename"]),
                        "url": f["url"], "sha1": (f.get("hashes") or {}).get("sha1"),
                        "project_id": v["project_id"], "type": v.get("version_type", "release")})
    _upd_cache[slug] = (time.time(), out, sig)
    try:
        update_meta(slug, lambda m: m.update(updates_n=len(out), updates_ts=int(time.time())))
    except Exception:
        pass
    return out


def apply_updates(slug, job=None, only=None):
    ups = check_updates(slug)
    if only:
        ups = [u for u in ups if u["file"] in set(only)]
    srv, fails = mods_dir(slug, "server"), []
    for n, u in enumerate(ups, 1):
        if job:
            setjob(job, f"Updating {u['name']} ({n}/{len(ups)})", progress=(n - 1) / len(ups))
        old = mods_dir(slug, "client") / u["file"]
        try:                                       # one mod that can't be updated must not stop the others
            if old.exists():                       # in use (Minecraft is running)? find out before adding the new one
                os.replace(old, old.with_name(old.name + ".old"))
            try:
                new = fetch_mod(slug, [u["url"]], u["new_file"], u["sha1"])
            except BaseException:
                if old.with_name(old.name + ".old").exists():
                    os.replace(old.with_name(old.name + ".old"), old)
                raise
            old.with_name(old.name + ".old").unlink(missing_ok=True)
            if (srv / u["file"]).exists():
                (srv / u["file"]).unlink()
                link_or_copy(new, srv / u["new_file"])
            elif (srv / (u["file"] + ".disabled")).exists():     # switched off on the server: stays off
                (srv / (u["file"] + ".disabled")).unlink()
                link_or_copy(new, srv / (u["new_file"] + ".disabled"))
        except Exception as e:
            fails.append((u["name"], friendly(e)))
            continue

        def fn(m, u=u):
            for f in m.get("files", []):
                if os.path.basename(f["path"]) == u["file"]:
                    f["path"] = "mods/" + u["new_file"]
            for a in m.get("added", []):
                if a["file"] == u["file"]:
                    a["file"] = u["new_file"]
        update_meta(slug, fn)
    _upd_cache.pop(slug, None)
    left = len(check_updates(slug)) if ups else 0
    update_meta(slug, lambda m: m.update(updates_n=left))
    return len(ups) - len(fails), fails


def do_update_mods(slug, only=None, backup=None):
    job = "update:" + slug
    try:
        meta = read_meta(slug)
        setjob(job, "Checking for updates…", kind="update", slug=slug, title=meta.get("name"), icon=meta.get("icon"))
        if backup if backup is not None else cfg().get("backup_before_update", True):
            import manage
            setjob(job, "Saving a snapshot first (Backups tab)…")
            manage.snapshot(slug, "Before mod update", mods_only=True)
        if any(f(slug) for f in RUNNING):
            raise RuntimeError("Close Minecraft first, then update the mods.")
        n, fails = apply_updates(slug, job, only)
        msg = f"Updated {n} mod{'s' if n != 1 else ''}" if n or fails else "Everything is up to date"
        if fails:
            msg += f" – {len(fails)} failed: {fails[0][0]} ({fails[0][1]})"
        setjob(job, msg, done=True, err=bool(fails))
    except Exception as e:
        fail(job, "Update failed", e)


def backups_dir(slug):
    return PACKS / slug / "backups"


def backup_world(slug, job=None, auto=False):
    srv = PACKS / slug / "server"
    level = read_props(slug)["values"].get("level-name") or "world"
    wd = srv / level
    if not wd.is_dir():
        raise RuntimeError("There's no world yet – start the server once first.")
    running = bool(procs.get(slug) and procs[slug].poll() is None)
    if running:                                   # ask the server to flush and pause saving
        send(slug, "save-off")
        send(slug, "save-all flush")
        time.sleep(4)
    try:
        out = backups_dir(slug) / f"{'auto-' if auto else ''}{re.sub(r'[^A-Za-z0-9_.-]', '_', level)}-{time.strftime('%Y%m%d-%H%M%S')}.zip"
        out.parent.mkdir(parents=True, exist_ok=True)
        part = out.with_suffix(".part")               # a backup that fails halfway must not look like a good one
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as z:
            for root, _, fs in os.walk(wd):
                for f in fs:
                    if f != "session.lock":
                        p = Path(root) / f
                        z.write(p, p.relative_to(srv))
        os.replace(part, out)
    finally:
        for f in backups_dir(slug).glob("*.part"):
            f.unlink(missing_ok=True)
        if running:
            send(slug, "save-on")
    return out.name


def do_backup(slug, keep=0):
    """keep > 0: an automatic backup; only the newest `keep` automatic ones stay."""
    job = "backup:" + slug
    try:
        setjob(job, "Backing up the server world…", kind="backup", slug=slug, title=read_meta(slug).get("name"))
        n = backup_world(slug, job, auto=keep > 0)
        for old in sorted(backups_dir(slug).glob("auto-*.zip"), key=lambda f: f.stat().st_mtime)[:-keep] if keep > 0 else []:
            old.unlink(missing_ok=True)
        setjob(job, f"Backup saved: {n}", done=True)
    except Exception as e:
        fail(job, "Backup failed", e)


_kinds = {}


def backup_kind(path):
    """'world' = a singleplayer world, 'server' = the server's world (both live in the backups folder)."""
    k = (str(path), os.stat(path).st_mtime_ns)
    if k not in _kinds:
        try:
            with zipfile.ZipFile(path) as z:
                _kinds[k] = "world" if any(n.startswith("saves/") for n in z.namelist()[:1]) else "server"
        except (zipfile.BadZipFile, OSError):
            return "broken"
    return _kinds[k]


def restore_backup(slug, name):
    """Server world: replaces the current one (which goes to the trash). Singleplayer world: comes back as a copy."""
    import manage
    if "/" in name or "\\" in name or not name.endswith(".zip"):
        raise ValueError("bad backup name")
    f = backups_dir(slug) / name
    kind = backup_kind(f)
    if kind == "broken":
        raise ValueError("That backup file is damaged.")
    root = PACKS / slug / ("server" if kind == "server" else "minecraft/saves")
    with zipfile.ZipFile(f) as z:
        names = [n for n in z.namelist() if not n.endswith("/")]
        skip = 0 if kind == "server" else 1                    # "world/level.dat" or "saves/<folder>/level.dat"
        world = names[0].split("/")[skip] if names else ""
        if not world or any(n.split("/")[skip] != world for n in names):
            raise ValueError("That backup doesn't contain a world.")
        if kind == "server":
            if procs.get(slug) and procs[slug].poll() is None:
                raise ValueError("Stop the server first.")
            dest = root / world
        else:
            i, dest = 2, root / f"{world} (restored)"
            while dest.exists():
                dest, i = root / f"{world} (restored {i})", i + 1
        tmp = root / (dest.name + ".hearth-restore")
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            for n in names:                                    # unpack next to it first: a failure changes nothing
                out = safe_path(tmp, "/".join(n.split("/")[skip + 1:]))
                out.parent.mkdir(parents=True, exist_ok=True)
                with z.open(n) as src, open(out, "wb") as o:
                    shutil.copyfileobj(src, o, 1 << 20)
            if dest.exists():
                manage.trash(dest, f"Server world before restore ({read_meta(slug).get('name', slug)})", "world", slug)
            os.replace(tmp, dest)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return dest.name


def do_restore_backup(slug, name):
    job = f"backup:{slug}:restore"
    try:
        setjob(job, "Restoring the world…", kind="backup", slug=slug, title=read_meta(slug).get("name"))
        setjob(job, f"Restored the world “{restore_backup(slug, name)}”", done=True)
    except Exception as e:
        fail(job, "Restore failed", e)


def list_backups(slug):
    d = backups_dir(slug)
    if not d.exists():
        return []
    out = [{"name": e.name, "size": e.stat().st_size, "mtime": int(e.stat().st_mtime), "kind": backup_kind(e.path)}
           for e in os.scandir(d) if e.name.endswith(".zip")]
    return sorted(out, key=lambda b: -b["mtime"])


def delete_backup(slug, name):
    if "/" in name or "\\" in name or not name.endswith(".zip"):
        raise ValueError("bad backup name")
    (backups_dir(slug) / name).unlink()


# ------------------------------------------------------ import from other launchers
def _launcher_roots():
    h = Path.home()
    ap = os.environ.get("APPDATA")
    cf_roots = [h / "curseforge" / "minecraft" / "Instances", h / "Documents" / "curseforge" / "minecraft" / "Instances"]
    prism = [h / ".local" / "share" / "PrismLauncher" / "instances", h / "Library" / "Application Support" / "PrismLauncher" / "instances"]
    if ap:
        prism += [Path(ap) / "PrismLauncher" / "instances", Path(ap) / "MultiMC" / "instances"]
    return cf_roots, prism


def _split_loader(spec, mc):
    """'forge-47.3.0' / 'fabric-0.15.7-1.20.1' -> ('forge', '47.3.0')."""
    if not spec or "-" not in spec:
        return "vanilla", ""
    name, ver = spec.split("-", 1)
    name = name.lower()
    if ver.endswith("-" + mc):
        ver = ver[: -len(mc) - 1]
    return (name, ver) if name in LOADERS else ("vanilla", "")


def find_launcher_instances():
    cf_roots, prism_roots = _launcher_roots()
    out = []
    for root in cf_roots:
        for d in sorted(root.glob("*/minecraftinstance.json")) if root.exists() else []:
            try:
                j = json.loads(d.read_text(encoding="utf-8", errors="replace"))
                mc = j.get("gameVersion") or (j.get("baseModLoader") or {}).get("minecraftVersion") or ""
                loader, lv = _split_loader((j.get("baseModLoader") or {}).get("name", ""), mc)
                out.append({"kind": "CurseForge app", "name": j.get("name") or d.parent.name, "path": str(d.parent),
                            "game": str(d.parent), "mc": mc, "loader": loader, "loader_ver": lv,
                            "mods": count_mods(d.parent / "mods")})
            except Exception:
                continue
    for root in prism_roots:
        for d in sorted(root.glob("*/mmc-pack.json")) if root.exists() else []:
            try:
                comps = {c["uid"]: c.get("version", "") for c in json.loads(d.read_text()).get("components", [])}
                mc = comps.get("net.minecraft", "")
                loader, lv = "vanilla", ""
                for uid, nm in (("net.fabricmc.fabric-loader", "fabric"), ("org.quiltmc.quilt-loader", "quilt"),
                                ("net.neoforged", "neoforge"), ("net.minecraftforge", "forge")):
                    if uid in comps:
                        loader, lv = nm, comps[uid]
                        break
                name = d.parent.name
                cfgf = d.parent / "instance.cfg"
                if cfgf.exists():
                    m = re.search(r"^name=(.+)$", cfgf.read_text(errors="replace"), re.M)
                    name = m.group(1).strip() if m else name
                game = next((d.parent / g for g in ("minecraft", ".minecraft") if (d.parent / g).exists()), d.parent / "minecraft")
                out.append({"kind": "Prism / MultiMC", "name": name, "path": str(d.parent), "game": str(game),
                            "mc": mc, "loader": loader, "loader_ver": lv, "mods": count_mods(game / "mods")})
            except Exception:
                continue
    return out


SKIP_IMPORT = {"logs", "crash-reports", "saves", "screenshots", ".mixin.out", "webcache", "webcache2", "natives",
               "versions", "libraries", "assets", ".fabric", "minecraftinstance.json", "profile.json"}


def import_launcher_instance(path, report=lambda m, f=None: None, worlds=False):
    found = {x["path"]: x for x in find_launcher_instances()}
    inst = found.get(str(path))
    if not inst:
        raise ValueError("That instance wasn't found.")
    if not inst["mc"]:
        raise ValueError("Couldn't tell which Minecraft version this instance uses.")
    slug = unique_slug(inst["name"])
    d = PACKS / slug
    mc_dir = d / "minecraft"
    src = Path(inst["game"])
    report("Copying files…", None)

    def cp(a, b):
        if a.endswith(".jar"):
            try:
                os.link(a, b)
                return b
            except OSError:
                pass
        return shutil.copy2(a, b)

    try:
        mc_dir.mkdir(parents=True)
        for item in src.iterdir():
            if item.name in SKIP_IMPORT and not (worlds and item.name == "saves"):
                continue
            if item.is_dir():
                shutil.copytree(item, mc_dir / item.name, copy_function=cp, dirs_exist_ok=True)
            else:
                shutil.copy2(item, mc_dir / item.name)
        (mc_dir / "mods").mkdir(exist_ok=True)
        files = [{"path": f"mods/{f.name}", "server": True} for f in sorted((mc_dir / "mods").glob("*.jar"))]
        meta = {"name": inst["name"], "src": "imported", "version": "", "mc": inst["mc"], "loader": inst["loader"],
                "loader_ver": inst["loader_ver"], "files": files, "failed": [], "added": []}
        write_json(d / "pack.json", meta)
    except Exception:
        shutil.rmtree(d, ignore_errors=True)
        raise
    return slug


def do_import_launcher(path, worlds=False):
    job = "import:launcher:" + hashlib.sha1(str(path).encode()).hexdigest()[:8]
    try:
        setjob(job, "Importing instance…", kind="import", title=Path(path).name)
        slug = import_launcher_instance(path, lambda m, f=None: setjob(job, m, progress=f), worlds)
        setjob(job, f"Imported {read_meta(slug)['name']}", done=True, slug=slug, title=read_meta(slug)["name"])
    except Exception as e:
        fail(job, "Import failed", e)


def finish_cancelled():
    """Called by a job thread that was cancelled: remove half-installed packs and mark the job."""
    key = bound_key()
    for d in (CTL.get(key) or {}).get("cleanup", []):
        if d.exists() and (not (d / "pack.json").exists() or (d / ".installing").exists()):
            shutil.rmtree(d, ignore_errors=True)
    if key:
        setjob(key, "Cancelled", done=True)


def job_control(key, action):
    c = CTL.get(key)
    if not c:
        return
    if action == "pause":
        c["paused"] = True
    elif action == "resume":
        c["paused"] = False
    elif action == "cancel":
        c["cancel"], c["paused"] = True, False
        if key in jobs:
            jobs[key]["msg"] = "Cancelling…"


# ---------------------------------------------------------------- project pages
_detail_cache = TTLCache(300, 60)
_ver_cache = TTLCache(300, 60)
RELEASE = {1: "release", 2: "beta", 3: "alpha"}


def project_versions(src, pid):
    """Versions of a project for the 'Versions' tab: newest first."""
    pid = str(pid)
    if pid.startswith("cf:"):
        src, pid = "curseforge", pid[3:]
    if not re.fullmatch(r"[\w-]{1,40}", pid):
        raise ValueError("bad id")
    hit = _ver_cache.get_fresh((src, pid))
    if hit is not None:
        return hit
    out = []
    if src == "modrinth":
        for v in http(f"https://api.modrinth.com/v2/project/{pid}/version")[:150]:
            out.append({"id": v["id"], "name": v.get("name") or v["version_number"], "number": v["version_number"],
                        "type": v.get("version_type", "release"), "date": (v.get("date_published") or "")[:10],
                        "mc": v.get("game_versions", [])[-6:], "loaders": v.get("loaders", []),
                        "downloads": v.get("downloads", 0)})
    else:
        names = {1: "forge", 4: "fabric", 5: "quilt", 6: "neoforge"}
        for f in cf(f"/v1/mods/{int(pid)}/files?pageSize=50")["data"]:
            gv = f.get("gameVersions", [])
            out.append({"id": str(f["id"]), "name": f.get("displayName") or f.get("fileName"), "number": f.get("fileName"),
                        "type": RELEASE.get(f.get("releaseType"), "release"), "date": (f.get("fileDate") or "")[:10],
                        "mc": [x for x in gv if re.match(r"\d", x)][-6:],
                        "loaders": [x.lower() for x in gv if x.lower() in names.values()],
                        "downloads": f.get("downloadCount", 0)})
        out.sort(key=lambda x: x["date"], reverse=True)
    return _ver_cache.put((src, pid), out)


def pack_versions(slug):
    """Versions of the modpack this instance came from, the one installed, and the one Hearth would update to:
    the newest release for the same Minecraft version, or else the newest release."""
    m = read_meta(slug)
    if m.get("src") not in ("modrinth", "curseforge") or not m.get("project_id") or not m.get("version_id"):
        return {"ok": False}
    vs = project_versions(m["src"], m["project_id"])
    cur = next((i for i, v in enumerate(vs) if v["id"] == str(m["version_id"])), None)
    newer = vs[:cur] if cur is not None else []            # newest first
    was = vs[cur]["type"] if cur is not None else "release"
    newer = [v for v in newer if v["type"] == "release" or was != "release" or cfg().get("show_beta")]
    same = [v for v in newer if m["mc"] in v["mc"]]
    best = (same or newer or [None])[0]
    upd = {"id": best["id"], "number": best["number"] if m["src"] == "modrinth" else best["name"], "mc": best["mc"]} if best else None
    if m.get("pack_update") != upd:
        update_meta(slug, lambda x: x.update(pack_update=upd) if upd else x.pop("pack_update", None))
    return {"ok": True, "current": str(m["version_id"]), "update": upd, "versions": vs}


KEEP_ON_UPDATE = ("options.txt", "optionsof.txt", "servers.dat")       # the player's own, never overwritten


def update_pack(slug, version_id, job):
    """Move an instance to another version of its modpack. The new version is downloaded completely before anything
    here changes. Worlds, screenshots, options and mods the player added stay; mods and configs are backed up first."""
    import manage
    meta, d = read_meta(slug), PACKS / slug
    if any(f(slug) for f in RUNNING):
        raise RuntimeError("Close Minecraft first, then update the modpack.")
    if procs.get(slug) and procs[slug].poll() is None:
        raise RuntimeError("Stop the server first, then update the modpack.")
    pid, tmp = meta["project_id"], unique_slug(slug + "-new")
    if meta["src"] == "modrinth":
        v = pick_pack_version(pid, version_id)
        f = next((x for x in v["files"] if x.get("primary")), v["files"][0])
        url, ver, install = f["url"], v["version_number"], install_mrpack
    else:
        fl = cf(f"/v1/mods/{int(pid)}/files/{int(version_id)}")["data"]
        url = fl.get("downloadUrl") or f"https://edge.forgecdn.net/files/{fl['id'] // 1000}/{fl['id'] % 1000}/{urllib.parse.quote(fl['fileName'])}"
        ver, install = fl["displayName"], install_cf_zip
    nd = PACKS / tmp
    try:
        mark_installing(nd)
        with fetch_zip(url, f"{meta['name']} {ver}", job) as z:
            install(z, tmp, meta["name"], ver, job)
        mark_installing(nd)                               # only a staging folder: never show it in the Library
        new = read_meta(tmp)
        setjob(job, "Backing up first…")                 # converts worlds for good: save those too
        manage.snapshot(slug, f"Before updating to {ver}"[:80], mods_only=new["mc"] == meta["mc"])   # another Minecraft
        setjob(job, "Putting the new version in place…")
        if any(f(slug) for f in RUNNING):                 # started while the download ran
            raise RuntimeError("Close Minecraft first, then update the modpack.")
        _swap_pack(slug, meta, d, nd, new)

        def fn(m):
            mine = [f for f in m.get("files", []) if os.path.basename(f["path"]) in {a["file"] for a in m.get("added", [])}]
            paths = {f["path"] for f in new["files"]}
            m["files"] = new["files"] + [f for f in mine if f["path"] not in paths]
            for k in ("mc", "loader", "loader_ver", "failed", "failed_files"):
                m[k] = new.get(k, [])
            m.update(version=ver, version_id=str(version_id), updates_n=0)
            for k in ("pack_update", "client_only"):
                m.pop(k, None)
            if m.get("server_ready"):
                m["server_stale"] = True
        update_meta(slug, fn)
    finally:
        shutil.rmtree(nd, ignore_errors=True)
    _upd_cache.pop(slug, None)
    return ver, len(new.get("failed", []))


def _swap_pack(slug, meta, d, nd, new):
    import manage
    mc = d / "minecraft"
    mine = {a["file"] for a in meta.get("added", [])}
    off = {i["id"] for _, on, i in manage.scan_instance(slug) if not on and i and i["id"]}      # switched off by the player
    old = [f["path"] for f in meta.get("files", [])]      # what the old version brought: its list, and jars in its zip
    for o in ("overrides", "client-overrides", "server-overrides"):
        old += ["mods/" + j.name for j in (d / o / "mods").glob("*.jar")]
    for path in old:
        if os.path.basename(path) in mine:
            continue
        for side in ("minecraft", "server"):
            p = safe_path(d / side, path)
            p.unlink(missing_ok=True)
            p.with_name(p.name + ".disabled").unlink(missing_ok=True)
    fresh, worlds = set(), {w.name for w in (mc / "saves").glob("*")}
    for dp, _, fn in os.walk(nd / "minecraft"):
        for n in fn:
            rel = (Path(dp) / n).relative_to(nd / "minecraft")
            dst = mc / rel
            if (rel.as_posix() in KEEP_ON_UPDATE and dst.exists()) or (rel.parts[0] == "saves" and rel.parts[1] in worlds):
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.replace(Path(dp) / n, dst)
            if rel.parts[0] == "mods":
                fresh.add(n)
    ids = {}
    for f, on, i in manage.scan_instance(slug):
        if f in fresh and i and i["id"]:
            ids[i["id"]] = f
    for f, on, i in manage.scan_instance(slug):           # a mod you added that the modpack now has itself
        if on and f not in fresh and i and i["id"] in ids:
            manage.delete_mod(slug, "client", f)
            (d / "server" / "mods" / f).unlink(missing_ok=True)
    for i, f in ids.items():
        if i in off and f.endswith(".jar"):
            toggle_mod(slug, "client", f)
    for o in ("overrides", "server-overrides", "client-overrides"):
        shutil.rmtree(d / o, ignore_errors=True)
        if (nd / o).exists():
            os.replace(nd / o, d / o)


def do_update_pack(slug, version_id):
    job = "packupdate:" + slug
    try:
        m = read_meta(slug)
        setjob(job, "Starting…", kind="pack", slug=slug, title=m.get("name"), icon=m.get("icon"))
        ver, n = update_pack(slug, str(version_id), job)
        setjob(job, f"Updated to {ver}" + (f" ({n} downloads failed)" if n else ""), done=True)
    except Exception as e:
        fail(job, "Modpack update failed", e)


def project_detail(src, pid, kind="pack"):
    """Everything needed for a Modrinth/CurseForge-style page. Returns a normalised dict."""
    pid = str(pid)
    if pid.startswith("cf:"):
        src, pid = "curseforge", pid[3:]
    if not re.fullmatch(r"[\w-]{1,40}", pid):
        raise ValueError("bad id")
    key = (src, pid)
    hit = _detail_cache.get_fresh(key)
    if hit is not None:
        return hit
    if src == "modrinth":
        j = http(f"https://api.modrinth.com/v2/project/{pid}")
        try:
            team = http(f"https://api.modrinth.com/v2/project/{pid}/members")
            authors = [t["user"]["username"] for t in team][:6]
        except Exception:
            authors = []
        links = [(lab, j.get(k)) for lab, k in (("Source", "source_url"), ("Issues", "issues_url"), ("Wiki", "wiki_url"),
                                               ("Discord", "discord_url")) if j.get(k)]
        links.append(("Modrinth page", f"https://modrinth.com/{j.get('project_type', 'mod')}/{j.get('slug', pid)}"))
        d = {"src": "modrinth", "id": j["id"], "name": j["title"], "summary": j.get("description", ""),
             "icon": j.get("icon_url"), "downloads": j.get("downloads", 0), "followers": j.get("followers", 0),
             "updated": (j.get("updated") or "")[:10], "created": (j.get("published") or "")[:10],
             "categories": [c for c in j.get("categories", [])][:12],
             "versions": list(reversed(j.get("game_versions", [])))[:40], "loaders": j.get("loaders", []),
             "license": (j.get("license") or {}).get("name") or (j.get("license") or {}).get("id") or "",
             "authors": authors, "links": links,
             "gallery": [{"url": g["url"], "title": g.get("title") or ""} for g in j.get("gallery", [])],
             "body": j.get("body") or "", "body_type": "md"}
    else:
        j = cf(f"/v1/mods/{int(pid)}")["data"]
        try:
            body = cf(f"/v1/mods/{int(pid)}/description")["data"]
        except Exception:
            body = ""
        lk = j.get("links") or {}
        links = [(lab, lk.get(k)) for lab, k in (("Source", "sourceUrl"), ("Issues", "issuesUrl"), ("Wiki", "wikiUrl"))
                 if lk.get(k)]
        if lk.get("websiteUrl"):
            links.append(("CurseForge page", lk["websiteUrl"]))
        idx = j.get("latestFilesIndexes") or []
        vers = []
        for x in idx:
            if x.get("gameVersion") and x["gameVersion"] not in vers:
                vers.append(x["gameVersion"])
        names = {1: "forge", 4: "fabric", 5: "quilt", 6: "neoforge"}
        d = {"src": "curseforge", "id": str(j["id"]), "name": j["name"], "summary": j.get("summary", ""),
             "icon": (j.get("logo") or {}).get("thumbnailUrl"), "downloads": int(j.get("downloadCount", 0)),
             "followers": int(j.get("thumbsUpCount", 0)), "updated": (j.get("dateModified") or "")[:10],
             "created": (j.get("dateCreated") or "")[:10], "categories": [c["name"] for c in j.get("categories", [])][:12],
             "versions": vers[:40], "loaders": sorted({names[x["modLoader"]] for x in idx if x.get("modLoader") in names}),
             "license": "", "authors": [a["name"] for a in j.get("authors", [])][:6], "links": links,
             "gallery": [{"url": s["url"], "title": s.get("title") or ""} for s in j.get("screenshots", [])],
             "body": body, "body_type": "html"}
    return _detail_cache.put(key, d)
