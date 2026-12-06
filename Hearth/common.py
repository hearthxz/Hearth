"""Shared paths and helpers for Hearth."""
import hashlib, json, os, re, shutil, ssl, sys, threading, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path

APP = "Hearth"
VERSION = "2.3.0"
HOME = Path.home() / ".hearth"
PACKS, CACHE, SHARED = HOME / "packs", HOME / "cache", HOME / "shared"
JAVAS, SKINS = HOME / "java", HOME / "skins"
CFG, ACCTS = HOME / "config.json", HOME / "accounts.json"
UA = {"User-Agent": f"{APP}/{VERSION} (open-source launcher)"}


ASSETS = Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / "assets"


def make_ssl_context():
    """System certificates PLUS a bundled Mozilla CA list. Windows often lacks some root
    certificates (or an antivirus re-signs traffic), which breaks plain Python downloads."""
    ctx = ssl.create_default_context()
    try:
        ctx.load_verify_locations(cafile=str(ASSETS / "cacert.pem"))
    except Exception:
        pass
    return ctx


SSL_CTX = make_ssl_context()


class HttpError(Exception):
    def __init__(self, code, body):
        super().__init__(f"HTTP {code}: {body[:300]}")
        self.code, self.body = code, body


class Cancelled(BaseException):
    """Raised inside a job when the user cancels it (BaseException so 'except Exception' won't swallow it)."""


_tl = threading.local()
CTL = {}                       # job key -> {"paused": bool, "cancel": bool, "cleanup": [paths]}
_ctl_lock = threading.Lock()


def ctl_start(key):
    with _ctl_lock:
        CTL.setdefault(key, {"paused": False, "cancel": False, "cleanup": []})
    if getattr(_tl, "key", None) is None:
        _tl.key = key


def ctl_end(key):
    with _ctl_lock:
        CTL.pop(key, None)
    if getattr(_tl, "key", None) == key:
        _tl.key = None


def bound_key():
    return getattr(_tl, "key", None)


def checkpoint(key=None):
    """Blocks while the job is paused; raises Cancelled if it was cancelled."""
    key = key or getattr(_tl, "key", None)
    c = CTL.get(key) if key else None
    if not c:
        return
    while c["paused"] and not c["cancel"]:
        time.sleep(0.2)
    if c["cancel"]:
        raise Cancelled()


def bind_job(fn):
    """Wrap fn so that, inside a worker thread, it belongs to the calling thread's job."""
    key = getattr(_tl, "key", None)

    def w(*a, **k):
        _tl.key = key
        try:
            return fn(*a, **k)
        finally:
            _tl.key = None
    return w


def register_cleanup(path):
    c = CTL.get(getattr(_tl, "key", None))
    if c is not None:
        c["cleanup"].append(Path(path))


def cdn_headers(url):
    """CurseForge's CDN now wants the API key on downloads."""
    if "forgecdn.net" in url:
        k = re.sub(r"\s+", "", os.environ.get("CF_API_KEY") or cfg().get("cf_key", ""))
        if k:
            return {"x-api-key": k}
    return {}


def http(url, data=None, headers=None, raw=False, form=None, method=None, timeout=60):
    """JSON in/out by default. form= sends urlencoded; bytes data is sent as-is."""
    h = dict(UA)
    h.update(cdn_headers(url))
    h.update(headers or {})
    body = None
    if form is not None:
        body = urllib.parse.urlencode(form).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded"
    elif isinstance(data, (bytes, bytearray)):
        body = bytes(data)
    elif data is not None:
        body = json.dumps(data).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, body, h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
            b = r.read()
    except urllib.error.HTTPError as e:
        raise HttpError(e.code, e.read().decode("utf-8", "replace")) from None
    if raw:
        return b
    return json.loads(b) if b else {}


def sha1_of(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def download(url, dest, sha1=None, progress=None):
    """Streamed download to dest (via .part), optional sha1 check.
    progress(done_bytes, total_bytes_or_0) is called while downloading."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={**UA, **cdn_headers(url)}), timeout=120, context=SSL_CTX) as r, \
                open(tmp, "wb") as f:
            total, done = int(r.headers.get("Content-Length") or 0), 0
            while True:
                checkpoint()
                chunk = r.read(1 << 17)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
        if sha1 and sha1_of(tmp) != sha1:
            raise IOError(f"checksum mismatch for {dest.name}")
        tmp.replace(dest)
    finally:
        if tmp.exists():
            tmp.unlink()


def safe_path(root, rel):
    out = (Path(root) / rel).resolve()
    if Path(root).resolve() not in out.parents:
        raise ValueError("unsafe path: " + str(rel))
    return out


def cfg():
    try:
        return json.loads(CFG.read_text())
    except Exception:
        return {}


def save_cfg(c):
    HOME.mkdir(parents=True, exist_ok=True)
    CFG.write_text(json.dumps(c, indent=1))
