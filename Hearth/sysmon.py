"""Live numbers for a running server: memory, CPU, and a real Minecraft status ping (latency, players)."""
import json, os, socket, struct, subprocess, sys, time

NCPU = os.cpu_count() or 1


def proc_stats(pid):
    """(memory in MB, total CPU seconds) for a process, or None if it is gone / unreadable."""
    try:
        if sys.platform == "win32":
            return _win(pid)
        if sys.platform == "darwin":
            out = subprocess.run(["ps", "-o", "rss=,time=", "-p", str(pid)], capture_output=True, text=True, timeout=3).stdout.split()
            if len(out) < 2:
                return None
            t = out[1].replace("-", ":").split(":")
            secs = 0.0
            for part in t:
                secs = secs * 60 + float(part)
            return int(out[0]) / 1024, secs
        with open(f"/proc/{pid}/status") as f:
            rss = next(int(l.split()[1]) for l in f if l.startswith("VmRSS:"))
        with open(f"/proc/{pid}/stat") as f:
            parts = f.read().rsplit(")", 1)[1].split()
        return rss / 1024, (int(parts[11]) + int(parts[12])) / os.sysconf("SC_CLK_TCK")
    except Exception:
        return None


def _win(pid):
    import ctypes
    from ctypes import wintypes
    k, ps = ctypes.windll.kernel32, ctypes.windll.psapi
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.c_void_p] * 4
    ps.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    h = k.OpenProcess(0x1000 | 0x0010, False, pid)        # QUERY_LIMITED_INFORMATION | VM_READ
    if not h:
        return None
    try:
        class PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t)]
        m = PMC()
        m.cb = ctypes.sizeof(m)
        if not ps.GetProcessMemoryInfo(h, ctypes.byref(m), m.cb):
            return None
        c, e, kt, ut = (wintypes.FILETIME() for _ in range(4))
        cpu = 0.0
        if k.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(kt), ctypes.byref(ut)):
            f = lambda t: ((t.dwHighDateTime << 32) | t.dwLowDateTime) / 1e7
            cpu = f(kt) + f(ut)
        return m.WorkingSetSize / 1048576, cpu
    finally:
        k.CloseHandle(h)


def _varint(n):
    out = b""
    while True:
        b = n & 0x7F
        n >>= 7
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


def _read_varint(s):
    n = shift = 0
    while True:
        b = s.recv(1)
        if not b:
            raise OSError("closed")
        n |= (b[0] & 0x7F) << shift
        if not b[0] & 0x80:
            return n
        shift += 7
        if shift > 35:
            raise OSError("bad varint")


def _recv(s, n):
    buf = b""
    while len(buf) < n:
        c = s.recv(n - len(buf))
        if not c:
            raise OSError("closed")
        buf += c
    return buf


def _packet(pid, payload=b""):
    body = _varint(pid) + payload
    return _varint(len(body)) + body


def _motd(d):
    if isinstance(d, str):
        return d
    if isinstance(d, dict):
        return (d.get("text") or "") + "".join(_motd(x) for x in d.get("extra", []))
    if isinstance(d, list):
        return "".join(_motd(x) for x in d)
    return ""


def mc_ping(host="127.0.0.1", port=25565, timeout=2.0):
    """Minecraft 'server list ping'. Returns {latency_ms, online, max, version, motd} or None if not answering."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            s.settimeout(timeout)
            h = host.encode()
            s.sendall(_packet(0, _varint(-1 & 0xFFFFFFFF) + _varint(len(h)) + h + struct.pack(">H", port) + _varint(1)))
            s.sendall(_packet(0))
            _read_varint(s)
            if _read_varint(s) != 0:
                return None
            n = _read_varint(s)
            info = json.loads(_recv(s, n).decode("utf-8", "replace"))
            t0 = time.perf_counter()
            s.sendall(_packet(1, struct.pack(">q", int(t0 * 1000) & 0x7FFFFFFF)))
            try:
                _read_varint(s), _read_varint(s)
                _recv(s, 8)
                lat = (time.perf_counter() - t0) * 1000
            except OSError:
                lat = None
        p = info.get("players") or {}
        return {"latency_ms": round(lat, 1) if lat is not None else None, "online": p.get("online", 0), "max": p.get("max", 0),
                "names": [x.get("name", "") for x in (p.get("sample") or [])][:12],
                "version": (info.get("version") or {}).get("name", ""), "motd": _motd(info.get("description"))[:120]}
    except Exception:
        return None
