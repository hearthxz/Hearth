"""Minecraft installer + launcher: versions, libraries, assets, mod loaders, Java runtimes."""
import hashlib, json, os, platform, re, shlex, shutil, subprocess, sys, tarfile, time, zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from common import SHARED, JAVAS, VERSION, http, download, safe_path, bind_job, write_json

OS = {"win32": "windows", "darwin": "osx"}.get(sys.platform, "linux")
ARM = platform.machine().lower() in ("arm64", "aarch64")
IS64 = sys.maxsize > 2**32
NOWIN = 0x08000000 if sys.platform == "win32" else 0
MANIFEST = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
LIBS = SHARED / "libraries"


# ------------------------------------------------------------------- Java
_jv = {}


def java_major(path="java"):
    """Major version of the given Java (0 = not found). Cached per path."""
    if path not in _jv:
        try:
            out = subprocess.run([str(path), "-version"], capture_output=True, text=True,
                                 timeout=20, creationflags=NOWIN).stderr
            m = re.search(r'version "(\d+)(?:\.(\d+))?', out)
            v = int(m.group(1))
            _jv[path] = int(m.group(2)) if v == 1 else v
        except Exception:
            _jv[path] = 0
    return _jv[path]


def java_exe(root):
    name = "java.exe" if OS == "windows" else "java"
    hits = sorted(Path(root).rglob("bin/" + name), key=lambda p: len(p.parts))
    return str(hits[0]) if hits else None


def managed_java(major):
    d = JAVAS / str(major)
    return java_exe(d) if d.exists() else None


def install_java(major, report):
    """Download a Temurin JRE from Adoptium into ~/.hearth/java/<major>."""
    osn = {"windows": "windows", "osx": "mac", "linux": "linux"}[OS]
    arch = "aarch64" if ARM else "x64"
    url = f"https://api.adoptium.net/v3/binary/latest/{major}/ga/{osn}/{arch}/jre/hotspot/normal/eclipse"
    JAVAS.mkdir(parents=True, exist_ok=True)
    arc = JAVAS / f"{major}.archive"
    report(f"Downloading Java {major}…", 0)
    download(url, arc, progress=lambda d, t: report(f"Downloading Java {major}…", d / t if t else None))
    dest = JAVAS / str(major)
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir()
    report(f"Unpacking Java {major}…")
    try:
        if zipfile.is_zipfile(arc):
            with zipfile.ZipFile(arc) as z:
                for n in z.namelist():
                    safe_path(dest, n)
                z.extractall(dest)
        else:
            with tarfile.open(arc) as t:
                for m in t.getmembers():
                    safe_path(dest, m.name)
                try:
                    t.extractall(dest, filter="data")     # no links or device files outside dest
                except TypeError:                         # Python without extraction filters
                    t.extractall(dest)
    finally:
        arc.unlink(missing_ok=True)
    exe = java_exe(dest)
    if not exe:
        raise RuntimeError("Downloaded Java looks incomplete")
    if OS != "windows":
        os.chmod(exe, 0o755)
    _jv.pop(exe, None)
    return exe


def offline_uuid(name):
    """Same UUID the game itself derives for offline players (so worlds keep their owner)."""
    h = bytearray(hashlib.md5(("OfflinePlayer:" + name).encode()).digest())
    h[6] = (h[6] & 0x0F) | 0x30
    h[8] = (h[8] & 0x3F) | 0x80
    return bytes(h).hex()


def java_ok(path, need):
    m = java_major(path)
    return bool(m) and (m == 8 if need <= 8 else m >= need)


def ensure_java(need, preferred=None, report=lambda m, f=None: None, auto=True):
    """A Java that fits `need`: your chosen one > system Java of that version > managed download."""
    if preferred and java_ok(preferred, need):
        return preferred
    if java_major("java") == need:                     # exact: older Forge and many mods crash on a newer Java
        return "java"
    mj = managed_java(need)
    if mj and java_ok(mj, need):
        return mj
    if not auto:
        if java_ok("java", need):
            return "java"
        raise RuntimeError(f"Java {need} is required. Install it or turn on automatic Java download in Settings.")
    return install_java(need, report)


# --------------------------------------------------------------- versions
_man = [None, 0]


def manifest():
    if not _man[0] or time.time() - _man[1] > 600:
        _man[0], _man[1] = http(MANIFEST), time.time()
    return _man[0]


def list_versions(snapshots=False):
    vs = manifest()["versions"]
    return [{"id": v["id"], "type": v["type"]} for v in vs if snapshots or v["type"] == "release"]


def vanilla_json(mc):
    f = SHARED / "versions" / mc / f"{mc}.json"
    if f.exists():
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except ValueError:                      # a damaged cache file: fetch it again
            pass
    entry = next((v for v in manifest()["versions"] if v["id"] == mc), None)
    if not entry:
        raise RuntimeError(f"Minecraft {mc} isn't in Mojang's version list")
    j = http(entry["url"])
    f.parent.mkdir(parents=True, exist_ok=True)
    write_json(f, j, None)
    return j


def required_java(mc):
    try:
        return int(vanilla_json(mc)["javaVersion"]["majorVersion"])
    except Exception:
        pass
    m = re.match(r"1\.(\d+)(?:\.(\d+))?", mc)
    if not m:
        n = re.match(r"(\d+)", mc)
        return 25 if n and int(n.group(1)) >= 26 else 17
    minor, patch = int(m.group(1)), int(m.group(2) or 0)
    return 21 if minor > 20 or (minor == 20 and patch >= 5) else 17 if minor >= 17 else 8


def loader_versions(loader, mc):
    """Available loader versions for a Minecraft version, newest first: [{version, stable}]."""
    if loader == "fabric":
        return [{"version": x["loader"]["version"], "stable": x["loader"].get("stable", True)}
                for x in http(f"https://meta.fabricmc.net/v2/versions/loader/{mc}")]
    if loader == "quilt":
        return [{"version": x["loader"]["version"], "stable": "-" not in x["loader"]["version"]}
                for x in http(f"https://meta.quiltmc.org/v3/versions/loader/{mc}")]
    if loader == "forge":
        xml = http("https://maven.minecraftforge.net/net/minecraftforge/forge/maven-metadata.xml", raw=True).decode()
        vs = re.findall(r"<version>([^<]+)</version>", xml)
        return [{"version": v[len(mc) + 1:], "stable": True} for v in reversed(vs) if v.startswith(mc + "-")]
    if loader == "neoforge":
        xml = http("https://maven.neoforged.net/releases/net/neoforged/neoforge/maven-metadata.xml", raw=True).decode()
        vs = re.findall(r"<version>([^<]+)</version>", xml)
        p = mc.split(".")
        prefix = f"{p[1]}.{p[2] if len(p) > 2 else 0}." if p[0] == "1" and len(p) > 1 else mc + "."
        return [{"version": v, "stable": "beta" not in v and "alpha" not in v}
                for v in reversed(vs) if v.startswith(prefix)]
    return []


# ----------------------------------------------------------- version json
def rule_match(r):
    if "features" in r:                 # demo / custom resolution / quick play: never enabled
        return False
    o = r.get("os")
    if o:
        if o.get("name") and o["name"] != OS:
            return False
        a = o.get("arch")
        if (a == "x86" and IS64) or (a == "arm64" and not ARM):
            return False
    return True


def rules_ok(rules):
    if not rules:
        return True
    ok = False
    for r in rules:
        if rule_match(r):
            ok = r["action"] == "allow"
    return ok


def lib_key(name):
    p = name.split(":")
    return ":".join(p[:2] + p[3:4])


def merge(base, child):
    """Merge a loader's profile json on top of the vanilla json."""
    m = dict(base)
    m["id"] = child.get("id", base["id"])
    for k in ("mainClass", "minecraftArguments"):
        if k in child:
            m[k] = child[k]
    for k in ("assetIndex", "assets", "javaVersion"):
        if child.get(k):
            m[k] = child[k]
    libs, seen = [], set()
    for l in child.get("libraries", []) + base.get("libraries", []):
        k = lib_key(l["name"])
        if k not in seen:
            seen.add(k)
            libs.append(l)
    m["libraries"] = libs
    ab, ac = base.get("arguments"), child.get("arguments")
    if ab or ac:
        m["arguments"] = {k: (ab or {}).get(k, []) + (ac or {}).get(k, []) for k in ("jvm", "game")}
    return m


def is_loader_dir(d, lver):
    """Is this versions/ folder exactly that Forge / NeoForge version? (21.1.1 must not match 21.1.117)"""
    return bool("forge" in d.name.lower() and re.search(rf"(?<![\d.]){re.escape(lver)}(?![\d.])", d.name)
                and (d / f"{d.name}.json").exists())


def forge_profile(mc, loader, lver, java, report):
    vdir = SHARED / "versions"

    def find():
        for d in vdir.glob("*"):
            if is_loader_dir(d, lver):
                return d
    d = find()
    if not d:
        report(f"Installing {loader} {lver} (first time only, can take a few minutes)…")
        if loader == "forge":
            ver = f"{mc}-{lver}"
            url = f"https://maven.minecraftforge.net/net/minecraftforge/forge/{ver}/forge-{ver}-installer.jar"
        else:
            url = f"https://maven.neoforged.net/releases/net/neoforged/neoforge/{lver}/neoforge-{lver}-installer.jar"
        inst = SHARED / "installers" / f"{loader}-{mc}-{lver}.jar"
        download(url, inst)
        lp = SHARED / "launcher_profiles.json"
        if not lp.exists():
            lp.write_text('{"profiles":{},"version":3}')
        r = subprocess.run([java, "-jar", str(inst), "--installClient", str(SHARED)], cwd=SHARED, capture_output=True,
                           encoding="utf-8", errors="replace", creationflags=NOWIN)
        if r.returncode != 0:
            raise RuntimeError("Loader installer failed:\n" + (r.stdout + r.stderr)[-700:])
        d = find()
        if not d:
            raise RuntimeError("Loader installed but its version file wasn't found")
    return json.loads((d / f"{d.name}.json").read_text())


def fabric_profile(loader, mc, lver):
    """Fabric / Quilt version json (cached)."""
    cache = SHARED / "profiles" / f"{loader}-{lver}-{mc}.json"
    if cache.exists():
        try:
            return json.loads(cache.read_text(encoding="utf-8"))
        except ValueError:
            pass
    url = (f"https://meta.fabricmc.net/v2/versions/loader/{mc}/{lver}/profile/json" if loader == "fabric"
           else f"https://meta.quiltmc.org/v3/versions/loader/{mc}/{lver}/profile/json")
    child = http(url)
    cache.parent.mkdir(parents=True, exist_ok=True)
    write_json(cache, child, None)
    return child


def resolve(mc, loader, lver, java, report):
    """(vanilla json, merged json that includes the loader)."""
    base = vanilla_json(mc)
    if loader in (None, "", "vanilla"):
        return base, base
    if loader in ("fabric", "quilt"):
        child = fabric_profile(loader, mc, lver)
    elif loader in ("forge", "neoforge"):
        child = forge_profile(mc, loader, lver, java, report)
    else:
        raise RuntimeError(f"Unsupported loader: {loader}")
    return base, merge(base, child)


# ---------------------------------------------------------------- files
def maven_path(name):
    p = name.split(":")
    g, a, v = p[0], p[1], p[2]
    ext = "jar"
    if "@" in v:
        v, ext = v.split("@")
    c = f"-{p[3]}" if len(p) > 3 else ""
    return f"{g.replace('.', '/')}/{a}/{v}/{a}-{v}{c}.{ext}"


def collect(libs):
    """-> (downloads [(url, dest, sha1)], classpath [Path], natives [(jar, excludes)])"""
    dl, cp, nat = [], [], []
    for l in libs:
        if not rules_ok(l.get("rules")):
            continue
        d = l.get("downloads") or {}
        art = d.get("artifact")
        if art is None and "natives" not in l and "downloads" not in l:   # maven-style (Fabric / Quilt)
            path = maven_path(l["name"])
            art = {"path": path, "sha1": l.get("sha1"),
                   "url": l.get("url", "https://libraries.minecraft.net/").rstrip("/") + "/" + path}
        if art:
            p = LIBS / art["path"]
            dl.append((art.get("url"), p, art.get("sha1")))
            cp.append(p)
        cls = (l.get("natives") or {}).get(OS)
        if cls:
            c = (d.get("classifiers") or {}).get(cls.replace("${arch}", "64" if IS64 else "32"))
            if c:
                p = LIBS / c["path"]
                dl.append((c["url"], p, c.get("sha1")))
                nat.append((p, (l.get("extract") or {}).get("exclude", [])))
    return dl, cp, nat


def fetch_files(items, report, label, workers=16):
    uniq = {}
    for u, d, h in items:
        if u and not Path(d).exists():          # empty url = produced by the loader installer
            uniq[str(d)] = (u, Path(d), h)
    todo, n, errs = list(uniq.values()), [0], []

    def one(it):
        try:
            download(*it)
        except Exception as e:
            errs.append(f"{it[1].name}: {e}")
        n[0] += 1
        if n[0] % 10 == 0 or n[0] == len(todo):
            report(f"{label} {n[0]}/{len(todo)}", n[0] / len(todo))
    if todo:
        with ThreadPoolExecutor(workers) as ex:
            list(ex.map(bind_job(one), todo))
    if errs:
        raise RuntimeError(f"{len(errs)} {label.lower()} failed to download, e.g. {errs[0]}")


def ensure_assets(spec, report):
    ai = spec["assetIndex"]
    idx = SHARED / "assets" / "indexes" / f"{ai['id']}.json"
    if not idx.exists():
        download(ai["url"], idx, ai.get("sha1"))
    objs = json.loads(idx.read_text())["objects"].values()
    fetch_files([(f"https://resources.download.minecraft.net/{o['hash'][:2]}/{o['hash']}",
                  SHARED / "assets" / "objects" / o["hash"][:2] / o["hash"], o["hash"]) for o in objs],
                report, "Assets")


def extract_natives(nat, ndir):
    ndir.mkdir(parents=True, exist_ok=True)
    for p, excl in nat:
        with zipfile.ZipFile(p) as z:
            for n in z.namelist():
                if n.endswith("/") or n.startswith("META-INF/") or any(n.startswith(e) for e in excl):
                    continue
                out = safe_path(ndir, n)
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(z.read(n))


def expand(args, vars_):
    sub = lambda s: re.sub(r"\$\{(\w+)\}", lambda m: str(vars_.get(m.group(1), m.group(0))), s)
    out = []
    for a in args:
        if isinstance(a, str):
            vals = [a]
        else:
            if not rules_ok(a.get("rules")):
                continue
            v = a["value"]
            vals = [v] if isinstance(v, str) else v
        out += [sub(x) for x in vals]
    return out


# ----------------------------------------------------------------- launch
def split_args(text):
    """'-Xmx4G "-Dpath=C:\\My Files"' -> list. Quotes group words; backslashes stay, so Windows paths survive."""
    lex = shlex.shlex(text or "", posix=True)
    lex.whitespace_split, lex.escape, lex.commenters = True, "", ""
    try:
        return list(lex)
    except ValueError:
        raise ValueError("The extra JVM arguments have a quote (\" or ') that is never closed.") from None


def join_jvm(base, extra):
    """Hearth's own JVM flags + the player's. Theirs win: Java refuses to start with two garbage collectors,
    or with a starting heap bigger than the maximum."""
    gc = [a for a in extra if re.fullmatch(r"-XX:\+Use\w+GC", a)]
    if gc and "-XX:+UseG1GC" not in gc:
        base = [a for a in base if "G1" not in a]
    if any(a.startswith("-Xmx") for a in extra) and not any(a.startswith("-Xms") for a in extra):
        base = [a for a in base if not a.startswith("-Xms")]
    return base + extra


JVM_PRESETS = {
    # tuned G1 settings (well-known community flags), safe on Java 8-25
    "performance": ["-XX:+UnlockExperimentalVMOptions", "-XX:+ParallelRefProcEnabled", "-XX:MaxGCPauseMillis=50",
                    "-XX:G1NewSizePercent=30", "-XX:G1MaxNewSizePercent=40", "-XX:G1HeapRegionSize=8M",
                    "-XX:G1ReservePercent=20", "-XX:InitiatingHeapOccupancyPercent=15", "-XX:+DisableExplicitGC",
                    "-XX:+AlwaysPreTouch"],
    # gives unused memory back to Windows: good on 8 GB PCs running other things
    "lowmem": ["-XX:+DisableExplicitGC", "-XX:MinHeapFreeRatio=10", "-XX:MaxHeapFreeRatio=30",
               "-XX:G1PeriodicGCInterval=30000"],
    "default": [],
}


def game_opts_args(opts, mc):
    """Window size, fullscreen and 'join this server on start' for the game command line."""
    a = []
    if opts.get("fullscreen"):
        a.append("--fullscreen")
    elif opts.get("win_w") and opts.get("win_h"):
        a += ["--width", str(int(opts["win_w"])), "--height", str(int(opts["win_h"]))]
    join = (opts.get("join") or "").strip()
    if opts.get("world"):
        a += ["--quickPlaySingleplayer", str(opts["world"])]
    elif join:
        host, _, port = join.rpartition(":") if join.count(":") == 1 else (join, "", "")
        host = host or join
        try:
            modern = not re.match(r"1\.(\d+)", mc) or int(re.match(r"1\.(\d+)", mc).group(1)) >= 20
        except Exception:
            modern = True
        if modern:
            a += ["--quickPlayMultiplayer", join]
        else:
            a += ["--server", host] + (["--port", port] if port else [])
    return a


def launch(mc, loader, lver, game_dir, acct, java_pref, ram_mb, extra_jvm, report, auto_java=True, opts=None):
    """Install whatever is missing, then start the game. Returns the Popen."""
    opts = opts or {}
    java = ensure_java(required_java(mc), java_pref, report, auto_java)
    report(f"Preparing Minecraft {mc}…")
    base = vanilla_json(mc)
    jar = SHARED / "versions" / mc / f"{mc}.jar"
    if not jar.exists():                       # before the loader step: Forge's installer needs it
        c = base["downloads"]["client"]
        report(f"Downloading Minecraft {mc}…", 0)
        download(c["url"], jar, c.get("sha1"),
                 progress=lambda d, t: report(f"Downloading Minecraft {mc}…", d / t if t else None))
    base, spec = resolve(mc, loader, lver, java, report)
    dl, cp, nat = collect(spec["libraries"])
    fetch_files(dl, report, "Libraries")
    ensure_assets(spec, report)
    ndir = SHARED / "natives" / spec["id"]
    if nat and not (ndir / ".done").exists():
        extract_natives(nat, ndir)
        (ndir / ".done").touch()
    ndir.mkdir(parents=True, exist_ok=True)
    game_dir = Path(game_dir)
    game_dir.mkdir(parents=True, exist_ok=True)
    classpath = os.pathsep.join(str(p) for p in cp + [jar])
    v = {"auth_player_name": acct["name"], "auth_uuid": acct["uuid"], "auth_access_token": acct["mc_token"],
         "auth_xuid": "", "clientid": "", "user_type": acct.get("user_type", "msa"), "user_properties": "{}",
         "version_name": mc,        # vanilla jar name: Forge's -DignoreList expects "<mc>.jar"
         "version_type": base.get("type", "release"), "game_directory": str(game_dir),
         "assets_root": str(SHARED / "assets"), "assets_index_name": spec["assetIndex"]["id"],
         "game_assets": str(SHARED / "assets" / "virtual" / "legacy"),
         "natives_directory": str(ndir), "launcher_name": "Hearth", "launcher_version": VERSION,
         "classpath": classpath, "classpath_separator": os.pathsep, "library_directory": str(LIBS)}
    if "arguments" in spec:
        jvm_raw, game_raw = spec["arguments"].get("jvm", []), spec["arguments"].get("game", [])
    else:
        jvm_raw = ["-Djava.library.path=${natives_directory}", "-cp", "${classpath}"]
        game_raw = spec.get("minecraftArguments", "").split()
    if "${classpath}" not in json.dumps(jvm_raw):
        jvm_raw = jvm_raw + ["-cp", "${classpath}"]
    jvm, game = expand(jvm_raw, v), expand(game_raw, v)
    mem = [f"-Xms{min(1024, ram_mb)}M", f"-Xmx{ram_mb}M", "-XX:+UseG1GC"]
    preset = list(JVM_PRESETS.get(opts.get("jvm_preset") or "default", []))
    if java_major(java) < 12:                         # periodic GC needs Java 12+
        preset = [x for x in preset if "G1PeriodicGCInterval" not in x]
    if OS == "osx" and "-XstartOnFirstThread" not in jvm:
        jvm.insert(0, "-XstartOnFirstThread")
    cmd = [java] + join_jvm(mem + preset, split_args(extra_jvm)) + jvm + [spec["mainClass"]] + game + game_opts_args(opts, mc)
    report("Starting Minecraft…")
    return subprocess.Popen(cmd, cwd=game_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            encoding="utf-8", errors="replace", bufsize=1, creationflags=NOWIN)


# ------------------------------------------------ the official Minecraft Launcher
def official_dir():
    if OS == "windows":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / ".minecraft"
    if OS == "osx":
        return Path.home() / "Library" / "Application Support" / "minecraft"
    return Path.home() / ".minecraft"


def official_version(mc, loader, lver, java, report):
    """Make the loader's version available to the official launcher; returns its version id."""
    root = official_dir()
    root.mkdir(parents=True, exist_ok=True)
    if loader in (None, "", "vanilla"):
        return mc
    if loader in ("fabric", "quilt"):
        child = fabric_profile(loader, mc, lver)
        vid = child["id"]
        f = root / "versions" / vid / f"{vid}.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(child))
        return vid
    if loader in ("forge", "neoforge"):
        def find():
            for d in (root / "versions").glob("*"):
                if is_loader_dir(d, lver):
                    return d.name
        vid = find()
        if vid:
            return vid
        report(f"Installing {loader} {lver} for the launcher (first time only, a few minutes)…")
        vdir = root / "versions" / mc            # the installer expects vanilla to be present
        vdir.mkdir(parents=True, exist_ok=True)
        (vdir / f"{mc}.json").write_text(json.dumps(vanilla_json(mc)))
        jar = vdir / f"{mc}.jar"
        if not jar.exists():
            c = vanilla_json(mc)["downloads"]["client"]
            download(c["url"], jar, c.get("sha1"))
        if loader == "forge":
            ver = f"{mc}-{lver}"
            url = f"https://maven.minecraftforge.net/net/minecraftforge/forge/{ver}/forge-{ver}-installer.jar"
        else:
            url = f"https://maven.neoforged.net/releases/net/neoforged/neoforge/{lver}/neoforge-{lver}-installer.jar"
        inst = SHARED / "installers" / f"{loader}-{mc}-{lver}.jar"
        download(url, inst)
        lp = root / "launcher_profiles.json"
        if not lp.exists():
            lp.write_text('{"profiles":{},"version":3}')
        r = subprocess.run([java, "-jar", str(inst), "--installClient", str(root)], cwd=root, capture_output=True,
                           encoding="utf-8", errors="replace", creationflags=NOWIN)
        if r.returncode != 0:
            raise RuntimeError("Loader installer failed:\n" + (r.stdout + r.stderr)[-700:])
        vid = find()
        if not vid:
            raise RuntimeError("Loader installed but its version wasn't found")
        return vid
    raise RuntimeError(f"Unsupported loader: {loader}")


def write_profile(pid, name, version_id, game_dir, ram_mb, extra_jvm="", opts=None, java_path=None):
    """Add / update a Hearth profile in the official launcher and make it the last used one."""
    root = official_dir()
    f = root / "launcher_profiles.json"
    data = {}
    if f.exists():
        data = json.loads(f.read_text(encoding="utf-8"))
        bak = root / "launcher_profiles.json.hearth-backup"
        if not bak.exists():
            shutil.copy2(f, bak)              # one-time safety copy
    now = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    profiles = data.setdefault("profiles", {})
    data.setdefault("version", 3)
    opts = opts or {}
    preset = [a for a in JVM_PRESETS.get(opts.get("jvm_preset") or "default", [])]
    args = join_jvm([f"-Xmx{ram_mb}M", "-XX:+UseG1GC"] + preset, split_args(extra_jvm))
    quoted = " ".join(f'"{a}"' if " " in a else a for a in args)
    profiles[pid] = {"created": (profiles.get(pid) or {}).get("created", now), "icon": "Furnace",
                     "lastUsed": now, "lastVersionId": version_id, "name": name, "type": "custom",
                     "gameDir": str(game_dir), "javaArgs": quoted}
    if opts.get("win_w") and opts.get("win_h"):
        profiles[pid]["resolution"] = {"width": int(opts["win_w"]), "height": int(opts["win_h"])}
    if java_path:                             # only a Java the player picked; the launcher brings its own otherwise
        jw = Path(java_path).with_name("javaw.exe")
        profiles[pid]["javaDir"] = str(jw if jw.exists() else java_path)
    root.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(f)


STORE_APP = "Microsoft.4297127D64EC6_8wekyb3d8bbwe"


def open_launcher():
    """Start the official Minecraft Launcher. Raises with a helpful message if it isn't installed."""
    if OS == "windows":
        for env in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
            base = os.environ.get(env)
            if not base:
                continue
            for rel in ("Minecraft Launcher/MinecraftLauncher.exe", "Programs/Minecraft Launcher/MinecraftLauncher.exe"):
                exe = Path(base) / rel
                if exe.exists():
                    subprocess.Popen([str(exe)], creationflags=NOWIN)
                    return
        la = os.environ.get("LOCALAPPDATA")
        if la and (Path(la) / "Packages" / STORE_APP).exists():
            subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{STORE_APP}!Minecraft"])
            return
    elif OS == "osx":
        if Path("/Applications/Minecraft.app").exists():
            subprocess.Popen(["open", "-a", "Minecraft"])
            return
    else:
        exe = shutil.which("minecraft-launcher")
        if exe:
            subprocess.Popen([exe])
            return
    raise RuntimeError("Couldn't find the Minecraft Launcher on this PC. Install it from minecraft.net/download, then try again.")
