"""Discord Rich Presence for Hearth - a tiny stdlib-only Discord IPC client (no extra dependency).

Talks to the local Discord desktop app over its IPC channel (Windows named pipe
\\\\?\\pipe\\discord-ipc-0..9, or a unix socket elsewhere). Everything runs on one daemon thread, so
it never blocks the UI or a game launch, and it fails quietly: Discord closed / no Application ID /
Discord rejecting the ID just means "no presence", and it keeps retrying in the background.

OFF by default. What is shown is controlled by the `rpc` settings (see DEFAULTS).
"""
import json, os, socket, struct, sys, threading, time, uuid

import common

# ---------------------------------------------------------------------------------------------
# Hearth's Discord Application ID (public, not a secret; https://discord.com/developers/applications).
# Players can also paste a different ID in Settings -> Discord
# (stored as `discord_app_id` in config.json, which takes priority over this constant).
DISCORD_APP_ID = "1579184228506017802"
# Name of the art asset (Application -> Rich Presence -> Art Assets) shown as the big image. If no
# asset with this name exists, Discord simply shows no image.
LARGE_IMAGE = "hearth"
# ---------------------------------------------------------------------------------------------

DEFAULTS = {"on": False,        # master switch - OFF unless the user turns it on
            "pack": True,       # show modpack / instance names
            "time": True,       # show the elapsed-time counter
            "server": False,    # show "Hosting a server" (and which pack) while a home server runs
            "browse": True}     # show what you are looking at in Hearth (Discover, Library ...)

TICK = 3.0                      # how often the desired activity is re-evaluated
MIN_GAP = 5.0                   # Discord allows ~5 updates / 20 s; stay well below that
HANDSHAKE_TIMEOUT = 5.0


def settings():
    """Effective presence settings (defaults + config), always plain bools."""
    raw = common.cfg().get("rpc")
    raw = raw if isinstance(raw, dict) else {}
    return {k: bool(raw.get(k, v)) for k, v in DEFAULTS.items()}


def app_id():
    cid = str(common.cfg().get("discord_app_id") or DISCORD_APP_ID or "").strip()
    return cid if cid.isdigit() and 15 <= len(cid) <= 25 else ""


# ------------------------------------------------------------------------------- transport
class _Conn:
    """One open Discord IPC connection. read() takes a timeout so nothing can hang forever."""

    def __init__(self):
        self.f = self.s = None
        self.h = None

    def open(self):
        last = None
        for n in range(10):
            try:
                if sys.platform == "win32":
                    self.f = open(rf"\\?\pipe\discord-ipc-{n}", "r+b", buffering=0)
                    import msvcrt
                    self.h = msvcrt.get_osfhandle(self.f.fileno())
                else:
                    for base in self._bases():
                        for sub in ("", "app/com.discordapp.Discord/", "snap.discord/"):
                            p = os.path.join(base, sub, f"discord-ipc-{n}")
                            if os.path.exists(p):
                                s = socket.socket(socket.AF_UNIX)
                                s.settimeout(3)
                                try:
                                    s.connect(p)
                                except OSError:
                                    s.close()
                                    continue
                                self.s = s
                                return
                    continue
                return
            except OSError as e:
                last = e
        raise ConnectionError(f"Discord is not running ({last})")

    @staticmethod
    def _bases():
        out = [os.environ.get(k) for k in ("XDG_RUNTIME_DIR", "TMPDIR", "TMP", "TEMP")] + ["/tmp"]
        return [b for b in dict.fromkeys(out) if b]

    def write(self, data):
        if self.f:
            self.f.write(data)
        else:
            self.s.settimeout(5)
            self.s.sendall(data)

    def _avail(self):
        import ctypes
        from ctypes import wintypes
        n = wintypes.DWORD()
        k = ctypes.windll.kernel32
        k.PeekNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                                    ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        if not k.PeekNamedPipe(self.h, None, 0, None, ctypes.byref(n), None):
            raise ConnectionError("Discord closed the connection")
        return n.value

    def read(self, n, timeout):
        end, buf = time.time() + timeout, b""
        while len(buf) < n:
            left = end - time.time()
            if left <= 0:
                raise TimeoutError("Discord did not answer")
            if self.f:                                  # Windows: poll the pipe, never block in ReadFile
                a = self._avail()
                if not a:
                    time.sleep(0.03)
                    continue
                chunk = self.f.read(min(a, n - len(buf)))
            else:
                self.s.settimeout(left)
                try:
                    chunk = self.s.recv(n - len(buf))
                except socket.timeout:
                    raise TimeoutError("Discord did not answer") from None
            if not chunk:
                raise ConnectionError("Discord closed the connection")
            buf += chunk
        return buf

    def close(self):
        for o in (self.f, self.s):
            try:
                o and o.close()
            except Exception:
                pass
        self.f = self.s = self.h = None


def _frame(op, payload):
    b = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return struct.pack("<II", op, len(b)) + b


def _read_frame(c, timeout):
    op, ln = struct.unpack("<II", c.read(8, timeout))
    if ln > 1 << 20:
        raise ConnectionError("bad frame from Discord")
    body = c.read(ln, timeout) if ln else b""
    try:
        return op, json.loads(body.decode("utf-8", "replace")) if body else {}
    except ValueError:
        return op, {}


# ---------------------------------------------------------------------------------- the worker
class Presence:
    def __init__(self):
        self.provider = lambda: None       # returns the activity to show (dict) or None; set by start()
        self.c = None
        self.cid = ""                      # app id the current connection was opened with
        self.sent = "__none__"             # last activity JSON sent (or None once cleared)
        self.sent_at = 0.0
        self.retry_at = 0.0
        self.backoff = 10.0
        self.state = "off"                 # off | no_id | waiting | connected | error
        self.detail = ""
        self.th = None
        self.stop_ev = threading.Event()
        self.wake = threading.Event()
        self.lock = threading.Lock()

    # public ------------------------------------------------------------------------------
    def start(self, provider):
        self.provider = provider
        if self.th and self.th.is_alive():
            return
        self.stop_ev.clear()
        self.th = threading.Thread(target=self._loop, name="discord-presence", daemon=True)
        self.th.start()

    def refresh(self):
        """Settings changed: re-evaluate now (and try to reconnect straight away)."""
        self.retry_at, self.backoff = 0.0, 10.0
        self.wake.set()

    def stop(self):
        self.stop_ev.set()
        self.wake.set()
        if self.th and self.th.is_alive() and self.th is not threading.current_thread():
            self.th.join(2.5)

    def status(self):
        on = settings()["on"]
        st = self.state if on else "off"
        if on and not app_id():
            st = "no_id"
        return {"state": st, "detail": self.detail if st in ("error", "waiting") else ""}

    # internals ---------------------------------------------------------------------------
    def _drop(self, why=""):
        if self.c:
            self.c.close()
        self.c, self.cid, self.sent = None, "", "__none__"
        if why:
            self.detail = why

    def _connect(self, cid):
        c = _Conn()
        try:
            c.open()
            c.write(_frame(0, {"v": 1, "client_id": cid}))
            while True:                                # wait for READY (op 1 frame, evt READY)
                op, data = _read_frame(c, HANDSHAKE_TIMEOUT)
                if op == 3:
                    c.write(_frame(4, data))
                elif op == 2:
                    raise PermissionError(data.get("message") or "Discord refused the Application ID")
                elif op == 1 and data.get("evt") == "READY":
                    break
                elif op == 1 and data.get("evt") == "ERROR":
                    raise PermissionError((data.get("data") or {}).get("message") or "Discord refused the Application ID")
        except BaseException:
            c.close()
            raise
        self.c, self.cid, self.sent = c, cid, "__none__"
        self.state, self.detail, self.backoff = "connected", "", 10.0

    def _set(self, activity):
        """SET_ACTIVITY (None clears). Reads Discord's answer so errors surface, and answers pings."""
        c = self.c
        c.write(_frame(1, {"cmd": "SET_ACTIVITY", "nonce": str(uuid.uuid4()),
                           "args": {"pid": os.getpid(), "activity": activity}}))
        for _ in range(4):
            op, data = _read_frame(c, 4)
            if op == 3:
                c.write(_frame(4, data))
                continue
            if op == 2:
                raise ConnectionError("Discord closed the connection")
            if data.get("evt") == "ERROR":
                raise ValueError((data.get("data") or {}).get("message") or "Discord rejected the activity")
            return

    def _tick(self):
        cfg_on, cid = settings()["on"], app_id()
        if self.c and (not cfg_on or not cid or cid != self.cid):
            try:                                        # turned off / ID changed: clear, then disconnect
                self._set(None)
            except Exception:
                pass
            self._drop()
        if not cfg_on or not cid:
            self.state = "off" if not cfg_on else "no_id"
            return
        if self.state in ("off", "no_id"):
            self.state, self.detail = "waiting", ""
        if not self.c:
            if time.time() < self.retry_at:
                return
            try:
                self._connect(cid)
            except Exception as e:
                perm = isinstance(e, PermissionError)
                self.state = "error" if perm else "waiting"
                self.detail = str(e)[:160] if perm else "Waiting for the Discord app to be running…"
                self.backoff = min(self.backoff * 2, 60.0)
                self.retry_at = time.time() + (60.0 if perm else self.backoff)
                return
        try:
            act = self.provider()
        except Exception:
            act = None
        key = json.dumps(act, sort_keys=True) if act else None
        if key == self.sent or time.time() - self.sent_at < MIN_GAP:
            return
        try:
            self._set(act)
            self.sent, self.sent_at = key, time.time()
        except ValueError as e:                         # Discord rejected this activity but is fine
            self.sent, self.sent_at = key, time.time()
            self.state, self.detail = "error", str(e)[:160]
        except Exception:                               # pipe broke (Discord restarted/closed)
            self._drop()
            self.state, self.detail = "waiting", "Waiting for the Discord app to be running…"
            self.retry_at = time.time() + 5

    def _loop(self):
        while not self.stop_ev.is_set():
            try:
                self._tick()
            except Exception:
                pass
            self.wake.wait(TICK)
            self.wake.clear()
        if self.c:                                      # leaving: wipe the presence
            try:
                self._set(None)
            except Exception:
                pass
            self._drop()


presence = Presence()


def text(s, limit=128):
    """Discord wants 2-128 characters per line; anything shorter is dropped."""
    s = " ".join(str(s or "").split())[:limit]
    return s if len(s) >= 2 else None


def build(details, state=None, start=None):
    """Activity payload for SET_ACTIVITY."""
    a = {"details": text(details), "assets": {"large_image": LARGE_IMAGE, "large_text": f"Hearth {common.VERSION}"}}
    if text(state):
        a["state"] = text(state)
    if start:
        a["timestamps"] = {"start": int(start)}
    return a
