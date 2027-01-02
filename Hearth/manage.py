"""Hearth 3: instance & mod management.

- Reads every mod jar (Fabric, Quilt, Forge, NeoForge metadata, including mods bundled inside other jars)
  and runs a health check before launching: missing / disabled dependencies, wrong loader, wrong
  Minecraft or loader version, mods that declare each other incompatible, duplicates.
- Turns crash logs into plain-language explanations.
- Config file editor, worlds list, instance snapshots (restore as a copy), recoverable deletes (trash),
  .mrpack export, storage overview and safe cache cleanup.
Nothing here deletes user data outright: deletes go to Hearth's trash first.
"""
import gzip, hashlib, io, json, os, re, shutil, struct, sys, threading, time, urllib.parse, zipfile
from pathlib import Path

from common import HOME, PACKS, CACHE, SHARED, JAVAS, http, HttpError, safe_path, write_json, friendly, cfg
import packs as P

try:
    import tomllib
except ImportError:                      # Python < 3.11: regex fallback below
    tomllib = None

TRASH = HOME / "trash"
TRASH_DAYS = 7


# ================================================================== version ranges
def vparse(v):
    """'1.20.1' / '0.92.2+1.20.1' / '21.1.77-beta' -> comparable tuple, or None if it isn't a version."""
    v = str(v or "").strip().lstrip("vV")
    v = v.split("+", 1)[0]
    # "1.20.1-2.1.0" and "1.20.1:4.8.2" are a Minecraft version followed by the mod's own version: one number
    # sequence, not a pre-release (Iron's Spells, GeckoLib). "21.1.77-beta" stays a pre-release.
    v = re.sub(r"^(\d+(?:\.\d+)*)[-:](?=\d+(?:\.\d+)*(?:$|[-+]))", r"\1.", v)
    m = re.match(r"^(\d+(?:\.\d+)*)(.*)$", v)
    if not m:
        return None
    nums = [int(x) for x in m.group(1).split(".")][:6]
    pre = m.group(2).strip()
    if pre and not pre.startswith("-") and re.match(r"^\d*w\d", v):     # a snapshot like 23w13a: can't compare
        return None
    return tuple(nums + [0] * (6 - len(nums))) + (0 if pre else 1,)


def _cmp(a, b):
    return (a > b) - (a < b)


def _fabric_one(part, ver):
    part = part.strip()
    if part in ("", "*"):
        return True
    m = re.match(r"^(>=|<=|>|<|=|~|\^)?\s*(.+)$", part)
    op, v = m.group(1) or "=", m.group(2).rstrip("-")
    if re.search(r"(^|\.)[xX*]($|\.)", v):                   # 1.20.x
        pre = [x for x in v.split(".") if x not in ("x", "X", "*")]
        if not all(x.isdigit() for x in pre):
            return None
        mv = vparse(ver)
        return None if mv is None else list(mv[:len(pre)]) == [int(x) for x in pre]
    pv, mv = vparse(v), vparse(ver)
    if pv is None or mv is None:
        return None
    base, mvb = pv[:6], mv[:6]
    c = _cmp(mv, pv)
    if op == "=":
        return _cmp(mvb, base) == 0
    if op == ">=":
        return c >= 0 or _cmp(mvb, base) == 0
    if op == ">":
        return c > 0 and _cmp(mvb, base) != 0
    if op == "<=":
        return c <= 0 or _cmp(mvb, base) == 0
    if op == "<":
        return c < 0 and _cmp(mvb, base) != 0
    if op == "~":                                          # same major.minor
        return _cmp(mvb, base) >= 0 and mvb[:2] == base[:2]
    if op == "^":                                          # same major
        return _cmp(mvb, base) >= 0 and mvb[0] == base[0]
    return None


def fabric_match(pred, ver):
    """Fabric/Quilt version predicate (string = AND of parts, list = OR). True / False / None (can't tell)."""
    if isinstance(pred, list):
        if not pred:
            return True
        rs = [fabric_match(p, ver) for p in pred]
        return True if any(r is True for r in rs) else (False if all(r is False for r in rs) else None)
    if isinstance(pred, dict):                             # quilt {"versions": ...}
        return fabric_match(pred.get("versions", "*"), ver)
    rs = [_fabric_one(p, ver) for p in str(pred).split()] or [True]
    if any(r is False for r in rs):
        return False
    return None if any(r is None for r in rs) else True


def maven_match(rng, ver):
    """Forge/NeoForge Maven version range like '[1.20.1,1.21)'. True / False / None."""
    rng = str(rng or "").strip()
    if rng in ("", "*") or not re.search(r"[\[\(]", rng):
        return True                                        # a soft requirement: any version is fine
    mv = vparse(ver)
    if mv is None:
        return None
    parts = re.findall(r"[\[\(][^\]\)]*[\]\)]", rng)
    if not parts:
        return None
    unknown = False
    for p in parts:
        lo_inc, hi_inc = p[0] == "[", p[-1] == "]"
        body = p[1:-1]
        if "," not in body:
            pv = vparse(body)
            if pv is None:
                unknown = True
            elif mv[:6] == pv[:6]:
                return True
            continue
        lo, hi = [x.strip() for x in body.split(",", 1)]
        ok = True
        if lo:
            lv = vparse(lo)
            if lv is None:
                unknown = True
                continue
            ok = ok and (mv[:6] >= lv[:6] if lo_inc else mv[:6] > lv[:6])
        if hi:
            hv = vparse(hi)
            if hv is None:
                unknown = True
                continue
            ok = ok and (mv[:6] <= hv[:6] if hi_inc else mv[:6] < hv[:6])
        if ok:
            return True
    return None if unknown else False


def pretty_range(r):
    """'>=1.20.1 <1.21' / '[47.2,)' -> short human text."""
    if isinstance(r, list):
        return " or ".join(pretty_range(x) for x in r[:3])
    if isinstance(r, dict):
        return pretty_range(r.get("versions", "*"))
    r = str(r or "").strip()
    m = re.fullmatch(r"\[([^,\]]+),\s*\)", r)
    if m:
        return m.group(1) + " or newer"
    m = re.fullmatch(r">=\s*([^\s]+)", r)
    if m:
        return m.group(1).rstrip("-") + " or newer"
    m = re.fullmatch(r"\[([^,\]]+)\]", r)
    if m:
        return m.group(1)
    return r if r not in ("", "*") else "any version"


# ================================================================== jar scanning
_scan_cache = {}
_scan_lock = threading.Lock()
BUILTIN = {"minecraft", "java", "fabricloader", "fabric-loader", "quilt_loader", "quilt-loader", "forge", "neoforge",
           "fml", "javafml", "lowcodefml", "mixinextras_forge_impl"}


def _toml(text):
    if tomllib:
        try:
            return tomllib.loads(text)
        except Exception:
            pass
    out = {"mods": [], "dependencies": {}}             # tolerant fallback for slightly broken files
    cur = None
    for line in text.splitlines():
        s = line.split("#", 1)[0].strip()
        if not s:
            continue
        m = re.match(r"^\[\[\s*mods\s*\]\]$", s)
        if m:
            cur = {}
            out["mods"].append(cur)
            continue
        m = re.match(r"^\[\[\s*dependencies\.([\w.-]+)\s*\]\]$", s)
        if m:
            cur = {}
            out["dependencies"].setdefault(m.group(1), []).append(cur)
            continue
        if s.startswith("["):
            cur = None
            continue
        m = re.match(r'^([\w.-]+)\s*=\s*(.+)$', s)
        if m and cur is not None:
            v = m.group(2).strip()
            if v[:1] in "\"'":
                v = v[1:-1] if len(v) > 1 else ""
            elif v in ("true", "false"):
                v = v == "true"
            cur[m.group(1)] = v
        elif m and cur is None:
            v = m.group(2).strip().strip("\"'")
            out[m.group(1)] = v
    return out


def _manifest_version(z):
    try:
        mf = z.read("META-INF/MANIFEST.MF").decode("utf-8", "replace")
        m = re.search(r"^Implementation-Version:\s*(.+)$", mf, re.M)
        return m.group(1).strip() if m else None
    except KeyError:
        return None


def _parse(z, depth=0):
    """Metadata of one jar (already open). Returns dict or None for non-mod jars."""
    names = set(z.namelist())
    info = {"ids": [], "id": None, "name": None, "version": None, "loaders": [], "deps": [], "env": "*",
            "icon": None, "nested": []}
    if "fabric.mod.json" in names:
        try:
            j = json.loads(z.read("fabric.mod.json").decode("utf-8", "replace"), strict=False)
        except ValueError:
            j = {}
        if j.get("id"):
            info.update(id=j["id"], name=j.get("name") or j["id"], version=str(j.get("version") or "") or None)
            info["ids"] = [j["id"]] + [p for p in j.get("provides", []) if isinstance(p, str)]
            info["loaders"].append("fabric")
            env = j.get("environment", "*")
            info["env"] = env if env in ("client", "server") else "*"
            ic = j.get("icon")
            if isinstance(ic, dict) and ic:
                ic = ic[max(ic, key=lambda k: int(k) if str(k).isdigit() else 0)]
            info["icon"] = ic if isinstance(ic, str) else None
            for kind in ("depends", "recommends", "breaks", "conflicts"):
                for did, pred in (j.get(kind) or {}).items():
                    info["deps"].append({"id": did, "range": pred, "kind": {"depends": "required"}.get(kind, kind),
                                         "style": "fabric", "loader": "fabric"})
            for n in j.get("jars", []) or []:
                if isinstance(n, dict) and n.get("file"):
                    info["nested"].append(n["file"])
    if "quilt.mod.json" in names:
        try:
            q = json.loads(z.read("quilt.mod.json").decode("utf-8", "replace"), strict=False).get("quilt_loader", {})
        except ValueError:
            q = {}
        if q.get("id"):
            md = q.get("metadata") or {}
            info["id"] = info["id"] or q["id"]
            info["name"] = info["name"] or md.get("name") or q["id"]
            info["version"] = info["version"] or q.get("version")
            info["ids"] += [q["id"]] + [p if isinstance(p, str) else p.get("id", "") for p in q.get("provides", [])]
            info["loaders"].append("quilt")
            ic = md.get("icon")
            if isinstance(ic, dict) and ic:
                ic = list(ic.values())[-1]
            info["icon"] = info["icon"] or (ic if isinstance(ic, str) else None)
            for kind, key in (("required", "depends"), ("breaks", "breaks")):
                for d in q.get(key, []) or []:
                    if isinstance(d, str):
                        info["deps"].append({"id": d, "range": "*", "kind": kind, "style": "fabric", "loader": "quilt"})
                    elif isinstance(d, dict) and d.get("id") and not d.get("optional"):
                        info["deps"].append({"id": d["id"], "range": d.get("versions", "*"), "kind": kind, "style": "fabric",
                                             "loader": "quilt"})
            for n in q.get("jars", []) or []:
                if isinstance(n, str):
                    info["nested"].append(n)
    # A jar can carry both files and then runs on Forge and NeoForge alike (Sodium Extras, YACL, Ksyxis…).
    # Both are read; the health check uses the requirements of the loader that will load it.
    for fname, loader in (("META-INF/neoforge.mods.toml", "neoforge"), ("META-INF/mods.toml", "forge")):
        if fname not in names:
            continue
        t = _toml(z.read(fname).decode("utf-8", "replace"))
        info["loaders"].append(loader)
        mods = [m for m in (t.get("mods") or []) if isinstance(m, dict) and m.get("modId")]
        for m in mods:
            info["ids"].append(m["modId"])
        if mods and not info["id"]:
            m0 = mods[0]
            ver = str(m0.get("version") or "")
            if "${" in ver:
                ver = _manifest_version(z) or ""
            info.update(id=m0["modId"], name=m0.get("displayName") or m0["modId"], version=ver or None)
            logo = m0.get("logoFile") or t.get("logoFile")
            info["icon"] = info["icon"] or (logo if isinstance(logo, str) else None)
        deps = t.get("dependencies") or {}
        for owner, lst in deps.items():
            if not isinstance(lst, list):
                continue
            for d in lst:
                if not isinstance(d, dict) or not d.get("modId"):
                    continue
                typ = str(d.get("type", "")).lower()
                if typ in ("incompatible",):
                    kind = "breaks"
                elif typ in ("discouraged",):
                    kind = "conflicts"
                elif typ == "required" or (not typ and d.get("mandatory") in (True, "true")):
                    kind = "required"
                else:
                    continue
                side = str(d.get("side", "BOTH")).upper()
                info["deps"].append({"id": d["modId"], "range": d.get("versionRange", ""), "kind": kind,
                                     "style": "maven", "side": side, "loader": loader})
    info["nested"] += [n for n in names if n.startswith("META-INF/jarjar/") and n.endswith(".jar")]   # Forge / NeoForge
    if "META-INF/jarjar/metadata.json" in names:        # bundled jars can live anywhere, e.g. META-INF/jars/ (Artifacts)
        try:
            jj = json.loads(z.read("META-INF/jarjar/metadata.json").decode("utf-8", "replace"), strict=False)
            info["nested"] += [j["path"] for j in jj.get("jars", []) if isinstance(j, dict) and j.get("path") in names]
        except (ValueError, AttributeError, TypeError):
            pass
    info["nested"] = list(dict.fromkeys(info["nested"]))
    if not info["id"] and not info["nested"]:
        return None
    info["ids"] = list(dict.fromkeys(i for i in info["ids"] if i))
    if depth < 2:                                       # mods bundled inside this jar provide their ids too
        provided = []
        for n in info["nested"][:80]:
            try:
                if z.getinfo(n).file_size > 25_000_000:
                    continue
                with zipfile.ZipFile(io.BytesIO(z.read(n))) as inner:
                    sub = _parse(inner, depth + 1)
                if sub:
                    provided += sub["ids"] + sub.get("provided", [])
            except Exception:
                continue
        info["provided"] = list(dict.fromkeys(provided))
    info.pop("nested", None)
    if not info["id"] and not info.get("provided"):
        return None
    return info                                     # id None = only a wrapper around other mods (Kotlin for Forge)


def scan_jar(path):
    """Cached metadata of a mod file (by path, size and mtime)."""
    path = Path(path)
    st = path.stat()
    key = (str(path), st.st_size, st.st_mtime_ns)
    with _scan_lock:
        if key in _scan_cache:
            return _scan_cache[key]
    try:
        with zipfile.ZipFile(path) as z:
            info = _parse(z)
    except Exception:
        info = None
    with _scan_lock:
        if len(_scan_cache) > 4000:
            _scan_cache.clear()
        _scan_cache[key] = info
    return info


def mod_icon(slug, side, name):
    f = P.mod_file(slug, side, name)
    info = scan_jar(f)
    if not info or not info.get("icon"):
        return None
    try:
        with zipfile.ZipFile(f) as z:
            data = z.read(info["icon"].lstrip("/"))
        return data if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) < 2_000_000 else None
    except Exception:
        return None


# ================================================================== health check
LOADER_NAME = P.LOADER_NAMES
ALIASES = {"fabric": "fabric-api", "fabric-api-base": "fabric-api", "architectury": "architectury-api",
           "cloth_config": "cloth-config", "cloth-config2": "cloth-config", "modmenu": "modmenu",
           "geckolib3": "geckolib", "kotlinforforge": "kotlin-for-forge", "fabric-language-kotlin": "fabric-language-kotlin",
           "puzzleslib": "puzzles-lib", "balm-fabric": "balm", "balm-forge": "balm", "balm-neoforge": "balm",
           "forgeconfigapiport": "forge-config-api-port", "resourcefulconfig": "resourceful-config",
           "resourcefullib": "resourceful-lib", "framework": "framework", "terrablender": "terrablender",
           "playeranimator": "playeranimator", "bookshelf": "bookshelf-lib", "yet_another_config_lib_v3": "yacl",
           "yet-another-config-lib": "yacl", "creativecore": "creativecore", "cristellib": "cristel-lib",
           "lithostitched": "lithostitched", "collective": "collective", "owo": "owo-lib", "midnightlib": "midnightlib",
           "trinkets": "trinkets", "curios": "curios", "patchouli": "patchouli", "jei": "jei", "rei": "rei",
           "sodium": "sodium", "iris": "iris", "indium": "indium", "citresewn": "cit-resewn"}
KNOWN_CONFLICTS = [("sodium", "optifabric", "Sodium and OptiFabric (OptiFine) don't work together. Keep one."),
                   ("iris", "optifabric", "Iris and OptiFabric (OptiFine) don't work together. Keep one."),
                   ("embeddium", "rubidium", "Embeddium and Rubidium are the same kind of mod. Keep only one."),
                   ("sodium", "rubidium", "Sodium and Rubidium are the same kind of mod. Keep only one.")]


def _loader_ok(info, loader, mc):
    """Can this instance's loader run the jar? (True / False / 'maybe')"""
    ls = set(info["loaders"])
    if loader in ls:
        return True
    if loader == "quilt" and "fabric" in ls:
        return True
    if loader == "neoforge" and "forge" in ls:
        v = vparse(mc)
        return True if v and v[:3] <= (1, 20, 1) else "maybe"
    return False


# Which loader's metadata a jar is read with, best first. Jars made for several loaders carry
# requirements for each of them (e.g. "needs neoforge" in a Fabric + NeoForge jar); only the
# ones for the loader that will actually load the jar apply.
DEP_SOURCES = {"fabric": ("fabric",), "quilt": ("quilt", "fabric"), "neoforge": ("neoforge", "forge"),
               "forge": ("forge",)}


def _deps_for(info, loader):
    """The jar's requirements that apply when this instance's loader loads it."""
    for src in DEP_SOURCES.get(loader, ()):
        if src in info["loaders"]:
            return [d for d in info["deps"] if d.get("loader", src) == src]
    return info["deps"]


def scan_instance(slug, side="client"):
    """[(file, enabled, info|None)] for every mod file of an instance."""
    d = P.mods_dir(slug, side)
    out = []
    if d.exists():
        for e in sorted(os.scandir(d), key=lambda e: e.name.lower()):
            if e.is_file() and e.name.endswith((".jar", ".jar.disabled")):
                try:
                    info = scan_jar(e.path)
                except OSError:
                    info = None
                out.append((e.name, not e.name.endswith(".disabled"), info))
    return out


def health(slug, side="client"):
    """Problems that would stop the game (errors) or might cause trouble (warnings), with fixes."""
    meta = P.read_meta(slug)
    mc, loader, lver = meta["mc"], meta["loader"], meta.get("loader_ver", "")
    files = scan_instance(slug, side)
    issues = []
    if loader == "vanilla":
        n = sum(1 for _, on, _ in files if on)
        if n:
            issues.append({"level": "warn", "kind": "vanilla", "text": f"{n} mod files are in a vanilla instance. "
                           "Vanilla Minecraft ignores them.", "file": None})
        return {"issues": issues, "mods": len(files), "errors": 0, "warnings": len(issues), "ts": int(time.time())}
    provided, disabled_ids, owners = {}, {}, {}
    for f, on, info in files:
        if not info:
            continue
        target = provided if on else disabled_ids
        for i in info["ids"]:
            target.setdefault(i, (f, info.get("version")))
            if on:
                owners.setdefault(i, []).append(f)
        if on:
            for i in info.get("provided", []):
                provided.setdefault(i, (f, None))
    builtin = {"minecraft": mc, "java": None}
    if loader in ("fabric", "quilt"):
        builtin.update({"fabricloader": lver if loader == "fabric" else None, "fabric-loader": lver if loader == "fabric" else None})
    if loader == "quilt":
        builtin.update({"quilt_loader": lver, "quilt-loader": lver})
    if loader == "forge":
        builtin.update({"forge": lver, "fml": None, "javafml": None, "lowcodefml": None})
    if loader == "neoforge":
        builtin.update({"neoforge": lver, "fml": None, "javafml": None, "lowcodefml": None, "forge": None})
    game_only = set(meta.get("client_only", [])) if side == "server" else set()
    if side == "client":
        stray = P.stray_packs(slug)
        if stray:
            n = len(stray)
            issues.append({"level": "warn", "kind": "packs", "file": None,
                           "text": f"{n} resource or shader pack{'s are' if n > 1 else ' is'} in the mods folder, where "
                                   "Minecraft can't load " + ("them." if n > 1 else "it."),
                           "fix": {"action": "movepacks", "label": "Move them" if n > 1 else "Move it"}})
    bad_loader = set()
    for f, on, info in files:
        if not on:
            continue
        if not info:
            if f.lower().startswith("optifine"):
                issues.append({"level": "warn", "kind": "optifine", "file": f,
                               "text": f"{f} looks like OptiFine. It often clashes with other mods; Sodium / Embeddium + Iris / Oculus are safer choices."})
            continue
        if not info["id"]:
            continue
        name = info["name"] or info["id"]
        lok = _loader_ok(info, loader, mc)
        if lok is False:
            made = " / ".join(LOADER_NAME.get(l, l) for l in info["loaders"]) or "another loader"
            issues.append({"level": "error", "kind": "loader", "file": f, "mod": name,
                           "text": f"{name} is made for {made}, but this instance uses {LOADER_NAME.get(loader, loader)}.",
                           "fix": {"action": "disable", "file": f, "label": "Disable it"}})
            bad_loader.add(f)
            continue
        if lok == "maybe":
            issues.append({"level": "warn", "kind": "loader", "file": f, "mod": name,
                           "text": f"{name} is a Forge mod. NeoForge for Minecraft {mc} may not load it."})
        if side == "server" and (info["env"] == "client" or f in game_only):
            issues.append({"level": "warn", "kind": "side", "file": f, "mod": name,
                           "text": f"{name} only works in the game (client), not on a server. It can crash the server.",
                           "fix": {"action": "disable", "file": f, "label": "Disable on server"}})
        for d in _deps_for(info, loader):
            did, rng, kind = d["id"], d["range"], d["kind"]
            if side == "server" and d.get("side") == "CLIENT":
                continue
            match = (lambda v: maven_match(rng, v)) if d["style"] == "maven" else (lambda v: fabric_match(rng, v))
            if kind == "required":
                if did in builtin:
                    have = builtin[did]
                    if have and match(have) is False:
                        what = "Minecraft" if did == "minecraft" else LOADER_NAME.get(loader, did) + " loader"
                        fix = None if did == "minecraft" else {"action": "loader", "label": "Change loader version"}
                        issues.append({"level": "error", "kind": "version", "file": f, "mod": name,
                                       "text": f"{name} needs {what} {pretty_range(rng)}, but this instance has {have}.",
                                       "fix": fix})
                    continue
                if did in provided:
                    have = provided[did][1]
                    if have and match(have) is False:
                        issues.append({"level": "warn", "kind": "depver", "file": f, "mod": name,
                                       "text": f"{name} wants {did} {pretty_range(rng)}, you have {have}.",
                                       "fix": {"action": "install", "id": did, "label": "Get a matching version"}})
                    continue
                if did in disabled_ids:
                    issues.append({"level": "error", "kind": "disabled", "file": f, "mod": name,
                                   "text": f"{name} needs {did}, which is turned off.",
                                   "fix": {"action": "enable", "file": disabled_ids[did][0], "label": "Turn it on"}})
                    continue
                issues.append({"level": "error", "kind": "missing", "file": f, "mod": name, "dep": did,
                               "text": f"{name} needs {did} ({pretty_range(rng)}), which isn't installed.",
                               "fix": {"action": "install", "id": did, "label": "Install " + did}})
            elif kind in ("breaks", "conflicts") and did in provided and provided[did][0] != f:
                other = provided[did][0]
                if not provided[did][1] and str(rng or "").strip() not in ("", "*"):
                    continue        # only "older than X" is a problem, and a bundled copy's version isn't known
                if match(provided[did][1] or "") is False:
                    continue
                issues.append({"level": "error" if kind == "breaks" else "warn", "kind": "conflict", "file": f, "mod": name,
                               "text": f"{name} {'is incompatible with' if kind == 'breaks' else 'may not work well with'} {other}.",
                               "fix": {"action": "disable", "file": other, "label": "Disable " + other}})
    for i, fs in owners.items():
        fs = [x for x in dict.fromkeys(fs) if x not in bad_loader]
        if len(fs) > 1 and i not in BUILTIN:
            issues.append({"level": "error", "kind": "duplicate", "file": fs[1], "mod": i,
                           "text": f"Two copies of {i}: {', '.join(fs[:3])}. Minecraft won't start with both.",
                           "fix": {"action": "disable", "file": fs[-1], "label": "Disable " + fs[-1]}})
    ids = set(provided)
    for a, b, text in KNOWN_CONFLICTS:
        # one jar naming both ids is a compatibility alias (Embeddium also calls itself rubidium), not two mods
        other = [f for f in owners.get(b, []) if f not in owners.get(a, [])]
        if a in ids and b in ids and owners.get(a) and other:
            issues.append({"level": "warn", "kind": "conflict", "file": other[0], "text": text,
                           "fix": {"action": "disable", "file": other[0], "label": "Disable " + other[0]}})
    seen, uniq = set(), []                             # same problem reported twice (e.g. two mods missing fabric-api)
    for x in issues:
        k = (x["kind"], x.get("dep") or x["text"])
        if x["kind"] == "missing":
            k = ("missing", x["dep"])
            prev = next((u for u in uniq if u["kind"] == "missing" and u.get("dep") == x["dep"]), None)
            if prev:
                prev.setdefault("also", []).append(x["mod"])
                continue
        if k not in seen:
            seen.add(k)
            uniq.append(x)
    for u in uniq:
        if u.get("also"):
            names = [u["mod"]] + u["also"]
            u["text"] = f"{', '.join(names[:3])}{' and others' if len(names) > 3 else ''} need {u['dep']}, which isn't installed."
    errs = sum(1 for x in uniq if x["level"] == "error")
    return {"issues": uniq, "mods": len(files), "errors": errs, "warnings": len(uniq) - errs, "ts": int(time.time())}


def client_only(slug):
    """Files of mods in the server folder that only work in the game. Asks Modrinth (by file hash) which mods
    support servers, and reads the jars' own metadata. A mod that needs a game-only mod is game-only as well,
    unless Modrinth says it runs on servers."""
    loader = P.read_meta(slug)["loader"]
    files = [(f, i) for f, on, i in scan_instance(slug, "server") if on]
    d = P.mods_dir(slug, "server")
    sha = {P.jar_sha1(d / f): f for f, _ in files}
    sides = {}
    if sha:
        vers = http("https://api.modrinth.com/v2/version_files", {"hashes": list(sha), "algorithm": "sha1"})
        pids = sorted({v["project_id"] for v in vers.values()})
        proj = {}
        for i in range(0, len(pids), 150):
            q = urllib.parse.urlencode({"ids": json.dumps(pids[i:i + 150])})
            proj.update({p["id"]: p.get("server_side") for p in http("https://api.modrinth.com/v2/projects?" + q)})
        sides = {sha[h]: proj.get(v["project_id"]) for h, v in vers.items() if h in sha}
    off = {f for f, i in files if sides.get(f) == "unsupported" or (i and i["env"] == "client")}
    changed = True
    while changed:
        changed = False
        have = {x for f, i in files if i and f not in off for x in i["ids"] + i.get("provided", [])}
        gone = {x: f for f, i in files if i and f in off for x in i["ids"] + i.get("provided", []) if x not in have}
        for f, i in files:
            if f in off or not i or not i["id"]:
                continue
            for dep in _deps_for(i, loader):
                owner = gone.get(dep["id"])
                if dep["kind"] != "required" or dep.get("side") == "CLIENT" or not owner:
                    continue
                if sides.get(f) in ("required", "optional"):
                    off.discard(owner)
                    sides[owner] = "required"               # something on the server really needs it
                else:
                    off.add(f)
                changed = True
                break
            if changed:
                break
    P.update_meta(slug, lambda m: m.update(client_only=sorted((set(m.get("client_only", [])) - {f for f, _ in files}) | off)))
    return sorted(off)


def mod_list(slug, side):
    """Installed mods with what Hearth knows about them (id, icon, side, source, update, problems)."""
    meta = P.read_meta(slug)
    added = {a["file"]: a for a in meta.get("added", [])}
    ups = {}
    hit = P._upd_cache.get(slug)
    if hit and side == "client":
        ups = {u["file"]: u for u in hit[1]}
    out = []
    for f, on, info in scan_instance(slug, side):
        base = f[:-9] if f.endswith(".disabled") else f
        a = added.get(base) or {}
        try:
            size = (P.mods_dir(slug, side) / f).stat().st_size
        except OSError:
            size = 0
        out.append({"file": f, "name": (info or {}).get("name") or a.get("name") or re.sub(r"\.jar(\.disabled)?$", "", f),
                    "id": (info or {}).get("id"), "version": (info or {}).get("version") or a.get("version"),
                    "size": size, "enabled": on, "env": (info or {}).get("env", "*"),
                    "loaders": (info or {}).get("loaders", []), "has_icon": bool((info or {}).get("icon")),
                    "icon_url": a.get("icon"), "project_id": a.get("project_id"),
                    "update": ups.get(base, {}).get("version"),
                    "on_server": side == "client" and (PACKS / slug / "server" / "mods" / base).exists()})
    return sorted(out, key=lambda m: m["name"].lower())


def find_project(modid, mc, loader):
    """A Modrinth project that provides this mod id for the instance's version and loader (or None)."""
    cands = [ALIASES.get(modid, modid), modid, modid.replace("_", "-")]
    if modid.startswith("fabric-") and modid != "fabric-language-kotlin":
        cands.insert(0, "fabric-api")
    for c in dict.fromkeys(cands):
        try:
            proj = http(f"https://api.modrinth.com/v2/project/{urllib.parse.quote(c)}")
        except HttpError:
            continue
        if proj.get("project_type") == "mod" and P.pick_version(proj["id"], mc, loader):
            return proj
    facets = [["project_type:mod"], [f"versions:{mc}"], [f"categories:{l}" for l in P.mr_loaders(loader)]]
    r = http("https://api.modrinth.com/v2/search?" + urllib.parse.urlencode(
        {"query": modid.replace("_", " ").replace("-", " "), "facets": json.dumps(facets), "limit": 5}))
    norm = lambda s: re.sub(r"[^a-z0-9]", "", (s or "").lower())
    for h in r.get("hits", []):
        if norm(modid) in (norm(h.get("slug")), norm(h.get("title"))):
            return {"id": h["project_id"], "title": h["title"], "icon_url": h.get("icon_url")}
    return None


def _file_providing(slug, side, modid):
    """The enabled mod file of this side that provides a mod id (itself or bundled inside), or None."""
    for f, on, info in scan_instance(slug, side):
        if on and info and modid in info["ids"] + info.get("provided", []):
            return f
    return None


def _to_server(slug, modid):
    """Put the game's copy of a mod on the server too, and stop the game-only check from turning it off again."""
    f = _file_providing(slug, "client", modid)
    if not f:
        return None
    P.copy_mod_to_server(slug, f)
    P.update_meta(slug, lambda m: m.update(client_only=[x for x in m.get("client_only", []) if x != f]))
    return f


def do_fix_missing(slug, modid, side="client"):
    """Install a missing mod. For the server, the game's own copy is used first: the mod is usually already in the
    instance and was only left out of (or turned off on) the server, so downloading it again changes nothing."""
    job = f"mod:{slug}:dep-{modid}"
    try:
        meta = P.read_meta(slug)
        P.setjob(job, f"Looking for {modid}…", kind="mod", slug=slug, title=modid)
        if side == "server":
            f = _to_server(slug, modid)
            if f:
                P.setjob(job, f"Copied {f} to the server", done=True)
                return
        proj = find_project(modid, meta["mc"], meta["loader"])
        if not proj:
            P.setjob(job, f"Couldn't find {modid} for Minecraft {meta['mc']} on Modrinth. Search for it in Add mods, "
                          "or add its .jar yourself.", done=True, err=True)
            return
        P.setjob(job, f"Installing {proj['title']}…", title=proj["title"], icon=proj.get("icon_url"))
        v = P.pick_version(proj["id"], meta["mc"], meta["loader"])      # exact version: also replaces a copy that is too old
        names = P.install_mod(slug, proj["id"], job=job, version_id=v and v["id"])
        if side == "server":
            _to_server(slug, modid)
        P.setjob(job, ("Installed " + ", ".join(names)) if names else f"{proj['title']} is already installed", done=True)
    except Exception as e:
        P.fail(job, "Couldn't install " + modid, e)


# ================================================================== crash explanations
JAVA_CLASS = {52: 8, 55: 11, 60: 16, 61: 17, 65: 21, 66: 22, 67: 23, 68: 24, 69: 25}


def diagnose(lines, game_dir=None, since=0):
    """Plain-language reasons for a crash, from the game log (and the newest crash report)."""
    text = "\n".join(lines[-4000:])
    out = []

    def add(title, detail, fix=None):
        if not any(o["title"] == title for o in out):
            out.append({"title": title, "detail": detail, "fix": fix})
    if "OutOfMemoryError" in text:
        add("Minecraft ran out of memory", "Give the game more memory in the instance's Settings tab (4–6 GB is enough "
            "for most modpacks), or close other programs.", "memory")
    if re.search(r"Could not reserve enough space|Invalid maximum heap size|Initial heap size set to a larger", text):
        add("The memory setting is too high for this PC", "Lower the game memory in the instance's Settings tab.", "memory")
    m = re.search(r"UnsupportedClassVersionError.*?class file version (\d+)", text)
    if m:
        need = JAVA_CLASS.get(int(float(m.group(1))), "a newer")
        add("Wrong Java version", f"Something here needs Java {need}. Clear the custom Java path (Settings → Java) "
            "so Hearth picks the right one automatically.", "java")
    if re.search(r"Incompatible mods? (found|set)|Mod resolution failed|ModResolutionException", text):
        detail = [l.strip(" \t-") for l in lines if re.search(r"requires|is incompatible|Replace mod|Remove mod|which is missing|but only the wrong version", l)][:6]
        add("Some mods don't fit together", ("Fabric reported: " + " · ".join(detail)) if detail else
            "Open the Mods tab: Hearth's check lists what is missing or incompatible.", "health")
    if re.search(r"Missing or unsupported mandatory dependencies|MissingModsException|Mod .* requires", text):
        detail = [l.strip() for l in lines if re.search(r"Mod ID: '|Requested by|requires .* or above|is missing", l)][:6]
        add("A required mod is missing", (" · ".join(detail)) if detail else
            "Open the Mods tab and run the check – Hearth can install missing mods for you.", "health")
    if re.search(r"DuplicateModsFoundException|Duplicate mods found|Found duplicate mods|Duplicate mod ID", text):
        add("The same mod is installed twice", "Open the Mods tab – the check shows which copy to turn off.", "health")
    m = re.search(r"Mixin (?:apply|transformation).*?(?:failed|error).*?([\w.-]+\.mixins?\.json)", text, re.I | re.S)
    if m or "MixinApplyError" in text or "InvalidInjectionException" in text:
        add("A mod failed to load (mixin error)", f"{'It came from ' + m.group(1) + '. ' if m else ''}This usually means a mod "
            "doesn't match this Minecraft / loader version, or two mods clash. Update or remove the most recently added mods.", "health")
    if re.search(r"Pixel format not accelerated|WGL: The driver does not appear to support OpenGL|GLFW error 65542|"
                 r"OpenGL 3\.2|No OpenGL context|Failed to create window", text):
        add("Your graphics driver couldn't start Minecraft", "Update your graphics driver (NVIDIA / AMD / Intel website). "
            "On laptops, make sure Java uses the dedicated graphics card.", None)
    if re.search(r"ClassNotFoundException: net\.(fabricmc|minecraftforge|neoforged)|Could not find or load main class", text):
        add("The loader's files are incomplete", "Clear the download cache in Settings → Storage and launch again – "
            "Hearth re-downloads the missing files.", "storage")
    if re.search(r"UnsatisfiedLinkError|Failed to load library .*lwjgl", text):
        add("A native library didn't load", "An antivirus may have blocked a game file. Allow Hearth's folder and try again.", None)
    if re.search(r"There is not enough space on the disk|No space left on device", text):
        add("Your disk is full", "Free some space and try again.", "storage")
    if game_dir:                                      # the game's own crash report
        try:
            reps = sorted(Path(game_dir, "crash-reports").glob("crash-*.txt"), key=lambda p: p.stat().st_mtime)
            if reps and reps[-1].stat().st_mtime >= since:
                rt = reps[-1].read_text(encoding="utf-8", errors="replace")[:200_000]
                desc = re.search(r"^Description:\s*(.+)$", rt, re.M)
                sus = re.search(r"^Suspected Mods?:\s*(.+)$", rt, re.M)
                d = (desc.group(1).strip() if desc else "Minecraft crashed")
                add("Crash report: " + d[:90], ("Suspected mod: " + sus.group(1).strip()[:160]) if sus and "None" not in sus.group(1)
                    else f"The full report is in the crash-reports folder ({reps[-1].name}).", "crash")
        except OSError:
            pass
    return out


def diagnose_server(lines):
    """Why a server stopped by itself, in plain language."""
    text = "\n".join(lines)
    out = []

    def add(title, detail, fix=None):
        if not any(o["title"] == title for o in out):
            out.append({"title": title, "detail": detail, "fix": fix})
    if re.search(r"Failed to locate library: \S*(lwjgl|glfw)|NoClassDefFoundError: (net/minecraft/client|com/mojang/blaze3d|org/lwjgl)|"
                 r"ClassNotFoundException: (net\.minecraft\.client|com\.mojang\.blaze3d|org\.lwjgl)|"
                 r"invalid dist DEDICATED_SERVER|environment type SERVER", text):
        m = re.search(r"//([\w.]+?)\.(?:client|mixin)", text) or re.search(r"from mod (\w+)", text)
        add("A mod that only works in the game stopped the server",
            (f"It looks like {m.group(1).split('.')[-1]}. " if m else "") + "Hearth can find such mods and turn them off on the server.", "clientmods")
    if re.search(r"FAILED TO BIND TO PORT|Address already in use", text):
        add("The port is already in use", "Another server is running on this port. Stop it, or pick another port under Properties.", "port")
    if re.search(r"session\.lock|already locked", text) and "DirectoryLock" in text:
        add("The world is in use", "Another server (or Minecraft) still has this world open. Close it and start again.")
    if re.search(r"You need to agree to the EULA", text):
        add("The Minecraft EULA isn't accepted", "Accept it on the server's Overview.")
    out += [{**r, "fix": r["fix"] if r["fix"] in ("health", "java") else "memory_server" if r["fix"] == "memory" else None}
            for r in diagnose(lines) if "native library" not in r["title"] and "graphics driver" not in r["title"]]
    return out


# ================================================================== server repair
def _free_port(slug):
    """The next port that no other program and no other Hearth server uses."""
    import socket
    used = {P.server_port(d.name) for d in PACKS.iterdir() if d.name != slug and (d / "server").is_dir()}
    start = P.server_port(slug)
    for port in range(start + 1, min(start + 200, 65535)):
        if port in used:
            continue
        with socket.socket() as s:
            try:
                s.bind(("0.0.0.0", port))
                return port
            except OSError:
                continue
    return None


def _repair_mods(slug):
    """Sort out the server's mods the way the Fix buttons do. Returns what was done."""
    done, tried, saved = [], set(), False
    try:
        off = P.disable_client_only(slug)
        if off:
            done.append(f"Turned off {len(off)} mod{'s' if len(off) > 1 else ''} that only work in the game")
    except (HttpError, OSError) as e:
        print(f"server repair, client-only check: {e}", file=sys.stderr)
    for _ in range(4):                                     # a mod installed now can need others itself
        again = False
        for i in health(slug, "server")["issues"]:
            fix, kind = i.get("fix") or {}, i["kind"]
            what = (fix.get("action"), fix.get("id") or fix.get("file"))
            if what in tried or not (i["level"] == "error" or kind in ("depver", "side")):
                continue
            tried.add(what)
            if fix.get("action") == "install":
                do_fix_missing(slug, fix["id"], "server")
                if _file_providing(slug, "server", fix["id"]):
                    done.append(("Updated " if kind == "depver" else "Added the missing mod ") + fix["id"])
                    again = True
            elif fix.get("action") in ("disable", "enable"):
                if not (P.mods_dir(slug, "server") / fix["file"]).exists():
                    continue                               # an earlier step already changed it
                if kind == "conflict" and not saved and (PACKS / slug / "server" / (P.read_props(slug)["values"].get("level-name") or "world")).is_dir():
                    P.backup_world(slug)                   # blocks of a mod that is off disappear from the world
                    saved = True
                    done.append("Backed up the world")
                P.toggle_mod(slug, "server", fix["file"])
                done.append(("Turned off " if fix["action"] == "disable" else "Turned on ") + fix["file"].removesuffix(".disabled"))
                again = True
        if not again:
            break
    return done


def repair_server(slug, reasons, report=lambda m: None, mods=True):
    """Fix what stopped a server, as far as that is possible without touching its world. Returns what was done."""
    meta, done = P.read_meta(slug), []
    for r in reasons:
        if r["fix"] == "port":
            port = _free_port(slug)
            if port:
                P.write_props(slug, {"server-port": port})
                done.append(f"Moved the server to port {port}, because another program uses the old one. Friends join with :{port} now")
        elif r["fix"] == "memory_server":
            ram, cap = P.pack_ram_mb(meta), int(P.total_ram_gb() * 1024 * 0.6) // 512 * 512
            new = min(ram // 2, cap) if "too high" in r["title"] else min(ram + 2048, cap)
            if new >= 1024 and (new < ram if "too high" in r["title"] else new > ram):
                P.update_meta(slug, lambda m: m.update(ram_mb=new))
                done.append(f"Changed the server's memory from {ram / 1024:g} to {new / 1024:g} GB")
        elif r["fix"] == "java" and meta.get("java_path"):
            P.update_meta(slug, lambda m: m.pop("java_path", None))
            done.append("Went back to the Java that fits this Minecraft version")
        elif "loader's files" in r["title"]:
            report("Downloading the server files again…")
            P.do_create_server(slug, P.pack_ram_mb(meta), P.eula_ok(slug))
            if not (P.jobs.get("server:" + slug) or {}).get("err"):
                done.append("Downloaded the server files again")
    if mods and meta["loader"] != "vanilla" and (not reasons or any(r["fix"] in ("health", "clientmods") for r in reasons)):
        report("Checking the server's mods…")
        done += _repair_mods(slug)
    return done


def do_repair_server(slug, mods=True):
    """Runs by itself after a crash (Server > Resources), or from the button. The result stays on the server page."""
    job, crash = "serverfix:" + slug, P.SERVER_CRASH.get(slug)
    if not crash or crash.get("fixing"):
        return False
    crash["fixing"], done = True, []
    try:
        meta = P.read_meta(slug)
        P.setjob(job, "The server stopped. Looking for the problem…", kind="server", slug=slug, title=meta.get("name"), icon=meta.get("icon"))
        done = repair_server(slug, crash["reasons"], lambda m: P.setjob(job, m), mods)
        P.setjob(job, "Server fixed – you can start it now" if done and crash["reasons"] else
                 "Possible cause removed – try starting the server" if done else
                 "Hearth couldn't fix this by itself. The server page says what happened", done=True, err=not done)
    except Exception as e:
        P.fail(job, "Couldn't repair the server", e)
    finally:
        crash.update(fixing=False, tried=True, fixed=done)
    return bool(done)


# ================================================================== config files
CFG_EXT = {".json", ".json5", ".toml", ".cfg", ".properties", ".txt", ".yml", ".yaml", ".ini", ".conf", ".snbt", ".js"}
CFG_ROOTS = ("config", "defaultconfigs", "kubejs")


def list_configs(slug):
    root = PACKS / slug / "minecraft"
    out = []
    for top in CFG_ROOTS:
        d = root / top
        if not d.is_dir():
            continue
        for dp, dn, fn in os.walk(d):
            dn[:] = [x for x in dn if not x.startswith(".")]
            for f in fn:
                p = Path(dp) / f
                if p.suffix.lower() in CFG_EXT:
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    if st.st_size <= 1_000_000:
                        out.append({"path": p.relative_to(root).as_posix(), "size": st.st_size, "mtime": int(st.st_mtime)})
            if len(out) > 3000:
                break
    for f in ("options.txt", "servers.dat"):
        if f.endswith(".txt") and (root / f).is_file():
            out.append({"path": f, "size": (root / f).stat().st_size, "mtime": int((root / f).stat().st_mtime)})
    return sorted(out, key=lambda x: x["path"].lower())


def _cfg_path(slug, rel):
    rel = str(rel).replace("\\", "/")
    if not (rel == "options.txt" or rel.split("/", 1)[0] in CFG_ROOTS) or Path(rel).suffix.lower() not in CFG_EXT:
        raise ValueError("That file can't be edited here.")
    return safe_path(PACKS / slug / "minecraft", rel)


def read_config(slug, rel):
    p = _cfg_path(slug, rel)
    if p.stat().st_size > 1_000_000:
        raise ValueError("That file is too big to edit here – open the folder instead.")
    return {"path": rel, "text": p.read_text(encoding="utf-8", errors="replace")}


def write_config(slug, rel, text):
    p = _cfg_path(slug, rel)
    if not isinstance(text, str) or len(text) > 1_000_000:
        raise ValueError("That text is too long.")
    if p.suffix.lower() == ".json":
        try:
            json.loads(text)
        except ValueError as e:
            raise ValueError(f"That isn't valid JSON ({e}). Nothing was saved.") from None
    if p.exists():                                   # keep the previous version (last 5 per file)
        bdir = PACKS / slug / ".hearth" / "config-backups"
        bdir.mkdir(parents=True, exist_ok=True)
        stem = re.sub(r"[^\w.-]", "_", rel)
        shutil.copy2(p, bdir / f"{stem}.{time.strftime('%Y%m%d-%H%M%S')}")
        for old in sorted(bdir.glob(stem + ".*"))[:-5]:
            old.unlink(missing_ok=True)
    tmp = p.with_name(p.name + ".hearth-tmp")
    tmp.write_text(text, encoding="utf-8", newline="")
    os.replace(tmp, p)


# ================================================================== worlds
def _nbt(data):
    pos = [0]

    def rd(n):
        b = data[pos[0]:pos[0] + n]
        pos[0] += n
        return b

    def s():
        return rd(struct.unpack(">H", rd(2))[0]).decode("utf-8", "replace")

    def pl(t):
        if t == 1:
            return struct.unpack(">b", rd(1))[0]
        if t == 2:
            return struct.unpack(">h", rd(2))[0]
        if t == 3:
            return struct.unpack(">i", rd(4))[0]
        if t == 4:
            return struct.unpack(">q", rd(8))[0]
        if t == 5:
            return struct.unpack(">f", rd(4))[0]
        if t == 6:
            return struct.unpack(">d", rd(8))[0]
        if t == 7:
            rd(struct.unpack(">i", rd(4))[0])
            return None
        if t == 8:
            return s()
        if t == 9:
            et, n = rd(1)[0], struct.unpack(">i", rd(4))[0]
            return [pl(et) for _ in range(n)]
        if t == 10:
            d = {}
            while True:
                t2 = rd(1)
                if not t2 or t2[0] == 0:
                    return d
                k = s()
                d[k] = pl(t2[0])
        if t == 11:
            rd(4 * struct.unpack(">i", rd(4))[0])
            return None
        if t == 12:
            rd(8 * struct.unpack(">i", rd(4))[0])
            return None
        raise ValueError("bad nbt")
    t = rd(1)[0]
    s()
    return pl(t)


def _dir_size(p, cap=60000):
    total, n = 0, 0
    for dp, _, fn in os.walk(p):
        for f in fn:
            try:
                total += os.stat(os.path.join(dp, f)).st_size
            except OSError:
                pass
            n += 1
            if n > cap:
                return total
    return total


GAMEMODES = {0: "Survival", 1: "Creative", 2: "Adventure", 3: "Spectator"}


def list_worlds(slug):
    saves = PACKS / slug / "minecraft" / "saves"
    out = []
    if not saves.is_dir():
        return out
    for d in saves.iterdir():
        if not d.is_dir() or not (d / "level.dat").exists():
            continue
        w = {"folder": d.name, "name": d.name, "last": int((d / "level.dat").stat().st_mtime), "mode": None,
             "hardcore": False, "version": None, "icon": (d / "icon.png").exists(), "size": _dir_size(d)}
        try:
            data = _nbt(gzip.decompress((d / "level.dat").read_bytes())).get("Data", {})
            w["name"] = data.get("LevelName") or d.name
            if data.get("LastPlayed"):
                w["last"] = int(data["LastPlayed"] / 1000)
            w["mode"] = GAMEMODES.get(data.get("GameType"))
            w["hardcore"] = bool(data.get("hardcore"))
            w["version"] = (data.get("Version") or {}).get("Name")
            w["cheats"] = bool(data.get("allowCommands"))
        except Exception:
            pass
        out.append(w)
    return sorted(out, key=lambda w: -w["last"])


def world_dir(slug, folder):
    if "/" in folder or "\\" in folder or folder in ("", ".", ".."):
        raise ValueError("bad world")
    return safe_path(PACKS / slug / "minecraft" / "saves", folder)


def world_icon(slug, folder):
    f = world_dir(slug, folder) / "icon.png"
    return f.read_bytes() if f.is_file() and f.stat().st_size < 2_000_000 else None


def backup_world(slug, folder):
    d = world_dir(slug, folder)
    out = PACKS / slug / "backups" / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', folder)}-{time.strftime('%Y%m%d-%H%M%S')}.zip"
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=5) as z:
        for root, _, fs in os.walk(d):
            for f in fs:
                if f != "session.lock":
                    p = Path(root) / f
                    z.write(p, Path("saves") / p.relative_to(d.parent))
    return out.name


def do_backup_world(slug, folder):
    job = f"backup:{slug}:{folder}"
    try:
        try:
            ld = PACKS / slug / "minecraft" / "saves" / folder / "level.dat"
            name = _nbt(gzip.decompress(ld.read_bytes())).get("Data", {}).get("LevelName") or folder
        except Exception:
            name = folder
        P.setjob(job, f"Backing up {name}…", kind="backup", slug=slug, title=name)
        n = backup_world(slug, folder)
        P.setjob(job, f"World backed up ({n})", done=True)
    except Exception as e:
        P.fail(job, "Backup failed", e)


# ================================================================== screenshots
def _shots(slug):
    return PACKS / slug / "minecraft" / "screenshots"


def list_screenshots(slug):
    d = _shots(slug)
    out = [{"name": e.name, "size": e.stat().st_size, "mtime": int(e.stat().st_mtime)}
           for e in (os.scandir(d) if d.is_dir() else []) if e.is_file() and e.name.lower().endswith(".png")]
    return sorted(out, key=lambda s: -s["mtime"])


def screenshot(slug, name):
    if "/" in name or "\\" in name or not name.lower().endswith(".png"):
        raise ValueError("bad screenshot name")
    return safe_path(_shots(slug), name)


def delete_screenshot(slug, name):
    return trash(screenshot(slug, name), name, "screenshot", slug)


# ================================================================== trash (recoverable deletes)
_trash_lock = threading.Lock()


def _trash_index():
    try:
        return json.loads((TRASH / "index.json").read_text(encoding="utf-8"))
    except Exception:
        return []


def trash(path, label, kind, slug=None, **extra):
    """Move a file/folder into Hearth's trash (same drive = instant). Returns its trash id."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(path)
    TRASH.mkdir(parents=True, exist_ok=True)
    tid = f"{int(time.time() * 1000)}-{re.sub(r'[^A-Za-z0-9_.-]', '_', path.name)[:60]}"
    try:
        os.replace(path, TRASH / tid)
    except OSError as e:
        if getattr(e, "winerror", None) == 17 or getattr(e, "errno", None) == 18:   # other drive: copy then delete
            shutil.move(str(path), str(TRASH / tid))
        else:
            raise
    with _trash_lock:
        idx = _trash_index()
        idx.append({"id": tid, "label": str(label)[:80], "kind": kind, "orig": str(path), "slug": slug,
                    "ts": int(time.time()), **extra})
        write_json(TRASH / "index.json", idx)
    return tid


def trash_list():
    return sorted(_trash_index(), key=lambda x: -x["ts"])


def trash_restore(tid):
    with _trash_lock:
        idx = _trash_index()
        it = next((x for x in idx if x["id"] == tid), None)
        if not it or not (TRASH / tid).exists():
            raise ValueError("That item isn't in the trash any more.")
        dest = Path(it["orig"])
        if it["kind"] == "instance":
            dest = PACKS / P.unique_slug(dest.name)
        elif dest.exists():
            stem, suf = (dest.name[:-13], ".jar.disabled") if dest.name.endswith(".jar.disabled") else (dest.stem, dest.suffix)
            i = 2
            while dest.exists():
                dest = dest.with_name(f"{stem} ({i}){suf}")
                i += 1
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(TRASH / tid, dest)
        write_json(TRASH / "index.json", [x for x in idx if x["id"] != tid])
    if it["kind"] == "instance":
        P.update_meta(dest.name, lambda m: m.update(name=m.get("name", dest.name)))
    elif it.get("rec") and it.get("slug") and (PACKS / it["slug"] / "pack.json").exists():
        def fn(m):                              # Hearth still knows where the mod came from, so it keeps getting updates
            for k, rows in it["rec"].items():
                m.setdefault(k, []).extend(r for r in rows if r not in m.get(k, []))
        P.update_meta(it["slug"], fn)
    return {"kind": it["kind"], "slug": dest.name if it["kind"] == "instance" else it.get("slug")}


def trash_purge(older_than_days=TRASH_DAYS, tid=None):
    """Delete trash items for good: one item, or everything older than N days (0 = all)."""
    with _trash_lock:
        idx = _trash_index()
        cut = time.time() - older_than_days * 86400
        keep, drop = [], []
        for x in idx:
            (drop if (x["id"] == tid if tid else x["ts"] <= cut) else keep).append(x)
        write_json(TRASH / "index.json", keep) if TRASH.exists() else None
    for x in drop:
        p = TRASH / x["id"]
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
        else:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
    return len(drop)


def delete_instance(slug):
    meta = P.read_meta(slug)
    tid = trash(PACKS / slug, meta.get("name", slug), "instance", slug)
    P._pack_cache.pop(slug, None)
    return tid


def delete_mod(slug, side, name):
    f = P.mod_file(slug, side, name)
    meta, base = P.read_meta(slug), name.removesuffix(".disabled")
    rec = {"files": [x for x in meta.get("files", []) if os.path.basename(x["path"]) == base],
           "added": [x for x in meta.get("added", []) if x["file"] == base]} if side == "client" else None
    tid = trash(f, f"{name} ({meta.get('name', slug)})", "mod", slug, rec=rec)
    if side == "client":
        P.forget_file(slug, base)
    return tid


def delete_world(slug, folder):
    return trash(world_dir(slug, folder), f"World {folder} ({P.read_meta(slug).get('name', slug)})", "world", slug)


# ================================================================== snapshots (instance backups)
SNAP_SKIP = {"logs", "crash-reports", "webcache", "webcache2", ".mixin.out", "natives", "debug", ".cache",
             "screenshots", ".hearth"}
MODS_ONLY = ("mods", "config", "defaultconfigs", "kubejs", "options.txt")


def snapdir(slug):
    return PACKS / slug / "snapshots"


def snapshot(slug, label="", mods_only=False, job=None):
    """Zip the instance (or only its mods + configs) into <instance>/snapshots/."""
    root = PACKS / slug
    mc = root / "minecraft"
    out = snapdir(slug) / f"{time.strftime('%Y%m%d-%H%M%S')}{'-mods' if mods_only else ''}.zip"
    out.parent.mkdir(parents=True, exist_ok=True)
    files = []
    for item in (mc.iterdir() if mc.exists() else []):
        if item.name in SNAP_SKIP or (mods_only and item.name not in MODS_ONLY):
            continue
        if item.is_dir():
            for dp, dn, fn in os.walk(item):
                dn[:] = [x for x in dn if x not in SNAP_SKIP]
                files += [Path(dp) / f for f in fn if f != "session.lock"]
        else:
            files.append(item)
    total = max(1, sum(f.stat().st_size for f in files if f.exists()))
    done = 0
    try:
        with zipfile.ZipFile(out, "w") as z:
            z.comment = json.dumps({"label": str(label)[:80], "mods_only": mods_only,
                                    "name": P.read_meta(slug).get("name")}).encode()[:60000]
            z.write(root / "pack.json", "pack.json")
            for f in files:
                try:
                    st = f.stat()
                except OSError:
                    continue
                comp = zipfile.ZIP_STORED if f.suffix.lower() in (".jar", ".zip", ".png", ".ogg", ".mca") else zipfile.ZIP_DEFLATED
                z.write(f, "minecraft/" + f.relative_to(mc).as_posix(), compress_type=comp)
                done += st.st_size
                if job:
                    P.setjob(job, f"Saving snapshot… {done / 1048576:.0f} of {total / 1048576:.0f} MB", progress=done / total)
    except BaseException:
        out.unlink(missing_ok=True)
        raise
    keep = int(cfg().get("snapshots_keep", 10))       # keep the newest N
    snaps = sorted(snapdir(slug).glob("*.zip"))
    for old in snaps[:-keep] if keep > 0 else []:
        old.unlink(missing_ok=True)
    return out.name


def list_snapshots(slug):
    out = []
    for f in sorted(snapdir(slug).glob("*.zip"), reverse=True) if snapdir(slug).exists() else []:
        info = {"label": "", "mods_only": f.stem.endswith("-mods")}
        try:
            with zipfile.ZipFile(f) as z:
                info.update(json.loads(z.comment.decode() or "{}"))
        except Exception:
            pass
        out.append({"name": f.name, "size": f.stat().st_size, "mtime": int(f.stat().st_mtime),
                    "label": info.get("label", ""), "mods_only": bool(info.get("mods_only"))})
    return out


def _snap_file(slug, name):
    if not re.fullmatch(r"[\w.-]+\.zip", name or ""):
        raise ValueError("bad snapshot name")
    return snapdir(slug) / name


def do_snapshot(slug, label="", mods_only=False):
    job = f"snapshot:{slug}"
    try:
        meta = P.read_meta(slug)
        P.setjob(job, "Saving backup…", kind="backup", slug=slug, title=meta.get("name"), icon=meta.get("icon"))
        snapshot(slug, label, mods_only, job)
        P.setjob(job, f"Backup saved: {label}" if label else "Backup saved", done=True)
    except Exception as e:
        P.fail(job, "Backup failed", e)


def do_restore_snapshot(slug, name):
    """Restore a snapshot as a NEW instance – the original is never touched."""
    job = f"restore:{slug}:{name}"
    try:
        f = _snap_file(slug, name)
        meta = P.read_meta(slug)
        new = P.unique_slug(meta["name"] + " restored")
        d = PACKS / new
        P.setjob(job, "Restoring snapshot as a new instance…", kind="backup", title=meta.get("name"), icon=meta.get("icon"))
        P.register_cleanup(d)
        P.mark_installing(d)
        with zipfile.ZipFile(f) as z:
            names = z.namelist()
            for i, n in enumerate(names):
                if n.endswith("/"):
                    continue
                out = safe_path(d, n)
                out.parent.mkdir(parents=True, exist_ok=True)
                with z.open(n) as src, open(out, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
                if i % 50 == 0:
                    P.setjob(job, f"Restoring… {i}/{len(names)} files", progress=i / max(1, len(names)))
        def fn(m):
            m["name"] = (m.get("name", "Instance") + " (restored)")[:40]
            for k in ("server_ready", "cmd", "fav"):
                m.pop(k, None)
        P.update_meta(new, fn)
        (d / "minecraft" / "mods").mkdir(parents=True, exist_ok=True)
        (d / ".installing").unlink(missing_ok=True)
        P.setjob(job, f"Restored as “{P.read_meta(new)['name']}”", done=True, slug=new)
    except Exception as e:
        P.fail(job, "Restore failed", e)


def delete_snapshot(slug, name):
    _snap_file(slug, name).unlink()


# ================================================================== .mrpack export
LOADER_DEP = {"fabric": "fabric-loader", "quilt": "quilt-loader", "forge": "forge", "neoforge": "neoforge"}
EXPORT_DIRS = ("config", "defaultconfigs", "kubejs", "resourcepacks", "shaderpacks", "scripts", "options.txt")


def export_dir():
    d = Path.home() / "Downloads"
    return d if d.is_dir() else HOME / "exports"


def export_mrpack(slug, include_worlds=False, job=None, version="1.0.0"):
    meta = P.read_meta(slug)
    mc = PACKS / slug / "minecraft"
    mods = sorted(p for p in (mc / "mods").glob("*.jar")) if (mc / "mods").exists() else []
    if job:
        P.setjob(job, "Looking up mods on Modrinth…", progress=0.05)
    hashes = {P.jar_sha1(p): p for p in mods}
    known = {}
    if hashes:
        try:
            known = http("https://api.modrinth.com/v2/version_files", {"hashes": list(hashes), "algorithm": "sha1"})
        except Exception:
            known = {}                                # offline: everything goes into overrides
    files, overrides = [], []
    for h, p in hashes.items():
        v = known.get(h)
        f = next((x for x in (v or {}).get("files", []) if (x.get("hashes") or {}).get("sha1") == h), None) if v else None
        if f:
            info = scan_jar(p) or {}
            env = info.get("env", "*")
            files.append({"path": f"mods/{p.name}", "hashes": {"sha1": h, "sha512": f["hashes"].get("sha512") or
                                                                hashlib.sha512(p.read_bytes()).hexdigest()},
                          "env": {"client": "required", "server": "unsupported" if env == "client" else "required"},
                          "downloads": [f["url"]], "fileSize": p.stat().st_size})
        else:
            overrides.append(p)
    idx = {"formatVersion": 1, "game": "minecraft", "versionId": version, "name": meta["name"],
           "summary": f"Exported from Hearth", "files": files, "dependencies": {"minecraft": meta["mc"]}}
    if meta["loader"] in LOADER_DEP:
        idx["dependencies"][LOADER_DEP[meta["loader"]]] = meta.get("loader_ver", "")
    extra = []
    for name in EXPORT_DIRS + (("saves",) if include_worlds else ()):
        p = mc / name
        if p.is_file():
            extra.append(p)
        elif p.is_dir():
            for dp, _, fn in os.walk(p):
                extra += [Path(dp) / f for f in fn if f != "session.lock"]
    out = export_dir() / f"{re.sub(r'[^A-Za-z0-9 _.-]', '_', meta['name'])}.mrpack"
    i = 2
    while out.exists():
        out = out.with_name(f"{re.sub(r'[^A-Za-z0-9 _.-]', '_', meta['name'])} ({i}).mrpack")
        i += 1
    out.parent.mkdir(parents=True, exist_ok=True)
    allf = overrides + extra
    try:
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("modrinth.index.json", json.dumps(idx, indent=1))
            for n, p in enumerate(allf):
                comp = zipfile.ZIP_STORED if p.suffix.lower() in (".jar", ".zip", ".png", ".mca") else zipfile.ZIP_DEFLATED
                z.write(p, "overrides/" + p.relative_to(mc).as_posix(), compress_type=comp)
                if job and n % 20 == 0:
                    P.setjob(job, f"Packing files {n}/{len(allf)}", progress=0.1 + 0.9 * n / max(1, len(allf)))
    except BaseException:
        out.unlink(missing_ok=True)
        raise
    return out, len(files), len(overrides)


def do_export(slug, include_worlds=False):
    job = f"export:{slug}"
    try:
        meta = P.read_meta(slug)
        P.setjob(job, "Exporting…", kind="export", slug=slug, title=meta.get("name"), icon=meta.get("icon"))
        out, n_dl, n_ov = export_mrpack(slug, include_worlds, job)
        P.setjob(job, f"Saved {out.name} to {out.parent} ({n_dl} mods linked to Modrinth, {n_ov} bundled)",
                 done=True, path=str(out.parent))
    except Exception as e:
        P.fail(job, "Export failed", e)


# ================================================================== storage
_storage = [0, None]


def storage(force=False):
    if not force and _storage[1] and time.time() - _storage[0] < 60:
        return _storage[1]
    packs = []
    for d in sorted(PACKS.iterdir()) if PACKS.exists() else []:
        if (d / "pack.json").exists():
            try:
                name = P.read_meta(d.name).get("name", d.name)
            except Exception:
                name = d.name
            packs.append({"slug": d.name, "name": name, "size": _dir_size(d, 400000)})
    parts = {"Instances": sum(p["size"] for p in packs), "Mod download cache": _dir_size(CACHE, 400000),
             "Minecraft & loaders": _dir_size(SHARED, 400000), "Java runtimes": _dir_size(JAVAS, 400000),
             "Trash": _dir_size(TRASH, 400000), "Temporary files": _dir_size(HOME / "tmp")}
    out = {"parts": parts, "packs": sorted(packs, key=lambda p: -p["size"]), "total": sum(parts.values()),
           "javas": sorted(x.name for x in JAVAS.iterdir() if x.is_dir()) if JAVAS.exists() else [],
           "trash": len(_trash_index())}
    _storage[0], _storage[1] = time.time(), out
    return out


def clean_up():
    """Frees space without touching instances: cached mod files no instance uses any more (cache files are
    hard-linked into instances, so a link count of 1 means nobody else has it), old temp files, expired trash."""
    freed = 0
    if CACHE.exists():
        for dp, _, fn in os.walk(CACHE):
            for f in fn:
                p = os.path.join(dp, f)
                try:
                    st = os.stat(p)
                    if st.st_nlink <= 1 and time.time() - st.st_mtime > 3600:
                        os.remove(p)
                        freed += st.st_size
                except OSError:
                    pass
    tmp = HOME / "tmp"
    if tmp.exists():
        for p in tmp.iterdir():
            try:
                if time.time() - p.stat().st_mtime > 3600:
                    sz = p.stat().st_size if p.is_file() else _dir_size(p)
                    shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink()
                    freed += sz
            except OSError:
                pass
    trash_purge(TRASH_DAYS)
    _storage[1] = None
    return freed


def startup_housekeeping():
    """Runs once in the background when Hearth starts: expired trash and stale temp downloads."""
    try:
        trash_purge(TRASH_DAYS)
        for d in PACKS.iterdir() if PACKS.exists() else []:   # installs cut off when Hearth was closed
            if d.is_dir() and (d / ".installing").exists() and time.time() - (d / ".installing").stat().st_mtime > 60:
                shutil.rmtree(d, ignore_errors=True)
        tmp = HOME / "tmp"
        if tmp.exists():
            for p in tmp.iterdir():
                try:
                    if p.is_file() and time.time() - p.stat().st_mtime > 86400:
                        p.unlink()
                except OSError:
                    pass
    except Exception:
        pass
