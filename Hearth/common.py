"""Shared paths and helpers for Hearth."""
import hashlib, http.client as http_client, json, os, re, shutil, ssl, sys, threading, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path

APP = "Hearth"
VERSION = "3.1.1"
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
SECRET_HEADERS = ("x-api-key", "authorization")


def _host(url):
    return (urllib.parse.urlsplit(url).hostname or "").lower()


def require_https(url):
    """Hearth only talks to the internet over HTTPS: no plain http://, file:// or ftp:// URLs,
    even when a modpack file lists one."""
    if urllib.parse.urlsplit(str(url)).scheme.lower() != "https":
        raise ValueError("Refused a non-HTTPS download: " + str(url)[:120])
    return url


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Follow redirects only to https, and drop API keys / bearer tokens when the host changes,
    so a redirect can never hand the CurseForge key or a Minecraft token to another site."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        newurl = quote_url(newurl)
        if urllib.parse.urlsplit(newurl).scheme.lower() != "https":
            raise urllib.error.HTTPError(newurl, code, "redirect to a non-HTTPS address was refused", headers, fp)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and _host(newurl) != _host(req.full_url):
            for k in list(new.headers):
                if k.lower() in SECRET_HEADERS:
                    del new.headers[k]
            for k in list(new.unredirected_hdrs):
                if k.lower() in SECRET_HEADERS:
                    del new.unredirected_hdrs[k]
        return new


_opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=SSL_CTX), _SafeRedirect)


def quote_url(url):
    """Percent-encode what isn't allowed in a URL (spaces, [ ], non-ASCII letters), leaving existing %xx alone.
    CurseForge lists raw file names such as '[NEOFORGE] Wilder Wilds V2.0.3.jar' in its download links."""
    p = urllib.parse.urlsplit(str(url).strip().replace("#", "%23"))
    fix = lambda s, safe: urllib.parse.quote(re.sub(r"%(?![0-9A-Fa-f]{2})", "%25", s), safe=safe + "%:@!$&'()*+,;=~")
    host = p.netloc
    if not host.isascii():
        host = host.encode("idna").decode()
    return urllib.parse.urlunsplit((p.scheme, host, fix(p.path, "/"), fix(p.query, "/?"), ""))


def _open(req, timeout):
    require_https(req.full_url)
    return _opener.open(req, timeout=timeout)


class HttpError(Exception):
    def __init__(self, code, body):
        super().__init__(f"HTTP {code}: {body[:300]}")
        self.code, self.body = code, body


class AntivirusBlocked(OSError):
    """Windows Security (or another antivirus) stopped a file while it was being written.
    Windows reports that as ERROR_VIRUS_INFECTED/DELETED (225/226), which Python's file
    writes surface as a bare "[Errno 22] Invalid argument"."""
    def __init__(self, name):
        super().__init__(22, f"Your antivirus blocked {name}")
        self.name = name


def _is_av_block(e):
    if not isinstance(e, OSError) or isinstance(e, (urllib.error.URLError, ConnectionError, TimeoutError)):
        return False
    return getattr(e, "winerror", None) in (225, 226) or e.errno == 22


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


CF_KEY_RE = re.compile(r"\$2[aby]\$\d\d\$[./A-Za-z0-9]{53}")    # a CurseForge key is a bcrypt-style string


def clean_cf_key(k):
    """What people paste is often more than the key: spaces, line breaks, quotes, "API key:", or invisible
    characters copied from the web page (zero-width space, non-breaking space). CurseForge refuses all of
    those, and characters outside Latin-1 even crashed the request. Keep only the key itself."""
    s = re.sub(r"[^\x21-\x7e]", "", str(k or ""))         # drops whitespace and anything invisible or non-ASCII
    m = CF_KEY_RE.search(s)
    return m.group(0) if m else s.strip("\"'`<>")


def own_cf_key():
    """The user's own CurseForge key (Settings > Accounts & keys). Cleaned on every read, so keys saved by
    older versions with stray characters work without pasting them again."""
    return clean_cf_key(os.environ.get("CF_API_KEY") or cfg().get("cf_key", ""))


def app_cf_key():
    """The key CurseForge issued to Hearth. Release builds add assets/cf_app.key from a CI secret;
    it is git-ignored and source checkouts run without it."""
    try:
        k = (Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / "assets" / "cf_app.key").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""
    return k if k.startswith("$2") and 30 <= len(k) <= 100 and not re.search(r"\s", k) else ""


def any_cf_key():
    return own_cf_key() or app_cf_key()


def cdn_headers(url):
    """CurseForge's CDN now wants the API key on downloads."""
    h = _host(url)
    if urllib.parse.urlsplit(url).scheme == "https" and (h == "forgecdn.net" or h.endswith(".forgecdn.net")):
        k = any_cf_key()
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
    req = urllib.request.Request(quote_url(url), body, h, method=method)
    try:
        with _open(req, timeout) as r:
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


class Truncated(IOError):
    """The connection closed (or the data was damaged) before the whole file arrived."""


def _transient(e):
    """Is it worth trying this download again?"""
    if isinstance(e, urllib.error.HTTPError):
        return e.code in (408, 425, 429) or e.code >= 500
    if isinstance(e, urllib.error.URLError):
        return not isinstance(e.reason, ssl.SSLError)
    return isinstance(e, (Truncated, ConnectionError, TimeoutError, http_client.HTTPException))


def download(url, dest, sha1=None, progress=None, tries=3):
    """Streamed download to dest (via .part), optional sha1 check. Short network hiccups are retried.
    progress(done_bytes, total_bytes_or_0) is called while downloading."""
    for n in range(1, tries + 1):
        try:
            return _download(url, dest, sha1, progress)
        except Exception as e:
            if n == tries or not _transient(e):
                if isinstance(e, urllib.error.HTTPError):
                    raise HttpError(e.code, str(e.reason)) from None
                raise
        for _ in range(5 * n):                        # wait 1 s, then 2 s; a cancel still works meanwhile
            checkpoint()
            time.sleep(0.2)


def _download(url, dest, sha1=None, progress=None):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    try:
        with _open(urllib.request.Request(quote_url(url), headers={**UA, **cdn_headers(url)}), 120) as r, \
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
        if total and done < total:
            raise Truncated(f"{dest.name} was only partly downloaded")
        if sha1 and sha1_of(tmp) != sha1:
            raise Truncated(f"checksum mismatch for {dest.name}")
        tmp.replace(dest)
    except OSError as e:
        if _is_av_block(e) and not isinstance(e, AntivirusBlocked):
            raise AntivirusBlocked(dest.name) from e
        raise
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def safe_path(root, rel):
    out = (Path(root) / rel).resolve()
    if Path(root).resolve() not in out.parents:
        raise ValueError("unsafe path: " + str(rel))
    return out


_cfg_cache = [None, None]          # (mtime_ns, dict): config.json is read on every poll, parse it only when it changes
_cfg_lock = threading.RLock()
cfg_edit = _cfg_lock          # hold around cfg() ... save_cfg() so two quick saves can't overwrite each other


def cfg():
    try:
        st = CFG.stat().st_mtime_ns
    except OSError:
        return {}
    if _cfg_cache[0] == st and _cfg_cache[1] is not None:
        return json.loads(json.dumps(_cfg_cache[1]))     # callers may mutate: hand out a copy
    try:
        c = json.loads(CFG.read_text(encoding="utf-8"))
    except Exception:
        return {}
    _cfg_cache[0], _cfg_cache[1] = st, c
    return json.loads(json.dumps(c))


def save_cfg(c):
    """Atomic write (temp file + replace) so a crash can never leave a half-written config.json."""
    HOME.mkdir(parents=True, exist_ok=True)
    with _cfg_lock:
        tmp = CFG.with_name(CFG.name + ".tmp")
        tmp.write_text(json.dumps(c, indent=1), encoding="utf-8")
        os.replace(tmp, CFG)
        _cfg_cache[0] = None


def write_json(path, data, indent=2):
    """Atomic JSON write used for pack.json and other user data."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=indent), encoding="utf-8")
    os.replace(tmp, path)


class TTLCache(dict):
    """dict with a time limit and a size cap, so long sessions don't keep every search result forever."""

    def __init__(self, ttl, cap=200):
        super().__init__()
        self.ttl, self.cap = ttl, cap

    def get_fresh(self, key):
        hit = dict.get(self, key)
        if hit and time.time() - hit[0] < self.ttl:
            return hit[1]
        return None

    def put(self, key, val):
        now = time.time()
        if len(self) >= self.cap:
            for k in [k for k, v in list(self.items()) if now - v[0] >= self.ttl]:
                self.pop(k, None)
            while len(self) >= self.cap:
                self.pop(next(iter(self)), None)
        self[key] = (now, val)
        return val


def friendly(e):
    """Turn an exception into a sentence a player can act on."""
    import socket
    if isinstance(e, HttpError):
        if e.code == 404:
            return "It wasn't found on the server (HTTP 404). It may have been removed."
        if e.code == 429:
            return "The server is busy (too many requests). Wait a minute and try again."
        if e.code >= 500:
            return f"The download server had a problem (HTTP {e.code}). Try again in a few minutes."
        return str(e)
    if isinstance(e, AntivirusBlocked):
        return (f"Windows Security (your antivirus) blocked {e.name} and removed it. "
                "See Windows Security > Protection history for details.")
    if isinstance(e, PermissionError) or getattr(e, "winerror", None) in (5, 32, 33):
        return "A file is in use or locked. Close Minecraft (or the server) and try again."
    if isinstance(e, urllib.error.URLError):
        r = getattr(e, "reason", None)
        if isinstance(r, ssl.SSLError):
            return "A secure connection couldn't be made (SSL). An antivirus or proxy may be blocking it."
        if isinstance(r, (socket.gaierror, ConnectionRefusedError, OSError)):
            return "Can't reach the internet right now. Check your connection and try again."
        return f"Network problem: {r}"
    if isinstance(e, (TimeoutError, socket.timeout)):
        return "The connection timed out. Check your internet and try again."
    if isinstance(e, OSError) and getattr(e, "errno", None) == 28:
        return "Your disk is full. Free some space and try again."
    if isinstance(e, FileNotFoundError):
        return f"A file is missing: {Path(e.filename).name if e.filename else e}"
    if isinstance(e, KeyError):
        return f"Unexpected data from the server (missing '{e.args[0] if e.args else ''}')."
    return str(e) or e.__class__.__name__
