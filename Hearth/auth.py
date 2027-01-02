"""Microsoft -> Xbox -> Minecraft sign-in (device code flow), profile, skins and capes.

Mojang only lets *approved* Azure app IDs call the Minecraft services, so Hearth needs its own
Client ID (Settings > Account). See README for the 5-minute setup and the approval form.
"""
import base64, json, os, re, threading, time, urllib.parse
from pathlib import Path

from common import ACCTS, SKINS, HOME, HttpError, http, cfg, write_json

MS = "https://login.microsoftonline.com/consumers/oauth2/v2.0"
SCOPE = "XboxLive.signin offline_access"
MC_API = "https://api.minecraftservices.com"
TEX_HOST = "textures.minecraft.net"

XSTS_ERRORS = {
    2148916233: "This Microsoft account has no Xbox profile yet. Sign in once at xbox.com to create one, then try again.",
    2148916235: "Xbox Live isn't available in your country/region.",
    2148916236: "This account needs adult verification on the Xbox site before it can sign in.",
    2148916237: "This account needs adult verification on the Xbox site before it can sign in.",
    2148916238: "This is a child account. A parent must add it to a Microsoft family before it can play.",
}
_lock = threading.Lock()
login = {"status": "idle"}          # live state of the sign-in in progress (polled by the UI)


# ---------------------------------------------------------------- storage
def _load():
    try:
        return json.loads(ACCTS.read_text())
    except Exception:
        return {"active": None, "accounts": {}}


def _save(d):
    HOME.mkdir(parents=True, exist_ok=True)
    write_json(ACCTS, d, 1)
    try:
        os.chmod(ACCTS, 0o600)                 # refresh tokens: owner-only where supported
    except OSError:
        pass


def client_id():
    return (cfg().get("ms_client_id") or os.environ.get("HEARTH_CLIENT_ID") or "").strip()


def public_accounts():
    d = _load()
    return {"active": d["active"], "client_id_set": bool(client_id()),
            "accounts": [{"uuid": u, "name": a["name"], "skin": a.get("skin"), "variant": a.get("variant"),
                          "capes": a.get("capes", [])} for u, a in d["accounts"].items()]}


def remove_account(uuid):
    d = _load()
    d["accounts"].pop(uuid, None)
    if d["active"] == uuid:
        d["active"] = next(iter(d["accounts"]), None)
    _save(d)


def set_active(uuid):
    d = _load()
    if uuid in d["accounts"]:
        d["active"] = uuid
        _save(d)


# -------------------------------------------------------------- the chain
def _xbox_chain(ms_token):
    x = http("https://user.auth.xboxlive.com/user/authenticate",
             {"Properties": {"AuthMethod": "RPS", "SiteName": "user.auth.xboxlive.com",
                             "RpsTicket": "d=" + ms_token},
              "RelyingParty": "http://auth.xboxlive.com", "TokenType": "JWT"},
             {"Accept": "application/json"})
    try:
        s = http("https://xsts.auth.xboxlive.com/xsts/authorize",
                 {"Properties": {"SandboxId": "RETAIL", "UserTokens": [x["Token"]]},
                  "RelyingParty": "rp://api.minecraftservices.com/", "TokenType": "JWT"},
                 {"Accept": "application/json"})
    except HttpError as e:
        try:
            code = json.loads(e.body).get("XErr")
        except Exception:
            code = None
        raise RuntimeError(XSTS_ERRORS.get(code, f"Xbox sign-in failed ({e})")) from None
    uhs = s["DisplayClaims"]["xui"][0]["uhs"]
    try:
        m = http(MC_API + "/authentication/login_with_xbox",
                 {"identityToken": f"XBL3.0 x={uhs};{s['Token']}"})
    except HttpError as e:
        if e.code == 403:
            raise RuntimeError("Mojang hasn't approved this Client ID yet (\"Invalid app registration\"). "
                               "Submit it at aka.ms/mce-reviewappid and try again after approval.") from None
        raise
    return m["access_token"], time.time() + int(m.get("expires_in", 86400))


def _profile(mc_token):
    try:
        return http(MC_API + "/minecraft/profile", headers={"Authorization": "Bearer " + mc_token})
    except HttpError as e:
        if e.code == 404:
            raise RuntimeError("This Microsoft account doesn't own Minecraft: Java Edition "
                               "(or has no profile yet). Create one at minecraft.net first.") from None
        raise


def _apply_profile(rec, prof):
    rec["uuid"], rec["name"] = prof["id"], prof["name"]
    act = next((s for s in prof.get("skins", []) if s.get("state") == "ACTIVE"), None)
    rec["skin"], rec["variant"] = (act["url"], act.get("variant", "CLASSIC")) if act else (None, "CLASSIC")
    rec["capes"] = [{"id": c["id"], "alias": c.get("alias", "Cape"), "url": c["url"],
                     "active": c.get("state") == "ACTIVE"} for c in prof.get("capes", [])]


def _finish(ms):
    """Given a token response from Microsoft, build and store the account."""
    mc_token, exp = _xbox_chain(ms["access_token"])
    prof = _profile(mc_token)
    rec = {"refresh": ms["refresh_token"], "mc_token": mc_token, "mc_exp": exp, "client": client_id()}
    _apply_profile(rec, prof)
    d = _load()
    d["accounts"][rec["uuid"]] = rec
    d["active"] = rec["uuid"]
    _save(d)
    return rec


# ------------------------------------------------------------ device code
def start_login():
    cid = client_id()
    if not cid:
        raise RuntimeError("Add your Azure Client ID in Settings > Account first.")
    r = http(MS + "/devicecode", form={"client_id": cid, "scope": SCOPE})
    with _lock:
        login.clear()
        login.update(status="waiting", code=r["user_code"], url=r.get("verification_uri", "https://microsoft.com/link"),
                     expires=time.time() + int(r["expires_in"]))
    threading.Thread(target=_poll, args=(cid, r), daemon=True).start()
    return dict(login)


def _poll(cid, r):
    interval, deadline = int(r.get("interval", 5)), time.time() + int(r["expires_in"])
    try:
        while time.time() < deadline:
            time.sleep(interval)
            if login.get("status") != "waiting":
                return                                      # cancelled
            try:
                t = http(MS + "/token", form={"grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                                              "client_id": cid, "device_code": r["device_code"]})
            except HttpError as e:
                err = json.loads(e.body).get("error", "") if e.body.startswith("{") else ""
                if err == "authorization_pending":
                    continue
                if err == "slow_down":
                    interval += 5
                    continue
                if err in ("expired_token", "authorization_declined", "bad_verification_code"):
                    raise RuntimeError("Sign-in was cancelled or expired.") from None
                body = json.loads(e.body) if e.body.startswith("{") else {}
                raise RuntimeError(body.get("error_description", str(e)).splitlines()[0]) from None
            login["status"] = "working"
            rec = _finish(t)
            login.clear()
            login.update(status="done", name=rec["name"])
            return
        raise RuntimeError("Sign-in timed out.")
    except Exception as e:
        login.clear()
        login.update(status="error", error=str(e))


def cancel_login():
    login.clear()
    login["status"] = "idle"


# ----------------------------------------------------------- use / refresh
def get_account(uuid=None):
    """Active account with a fresh Minecraft token (refreshes silently when needed)."""
    d = _load()
    uuid = uuid or d["active"]
    rec = d["accounts"].get(uuid or "")
    if not rec:
        raise RuntimeError("Sign in with your Microsoft account first (Account tab).")
    if rec.get("mc_exp", 0) - time.time() < 300:
        try:
            t = http(MS + "/token", form={"grant_type": "refresh_token", "client_id": rec.get("client") or client_id(),
                                          "refresh_token": rec["refresh"], "scope": SCOPE})
        except HttpError as e:
            if e.code >= 500 or e.code == 429:          # Microsoft's side: the sign-in itself is still good
                raise
            raise RuntimeError("Your sign-in expired. Please sign in again from the Account tab.") from None
        rec["refresh"] = t.get("refresh_token", rec["refresh"])
        rec["mc_token"], rec["mc_exp"] = _xbox_chain(t["access_token"])
        _apply_profile(rec, _profile(rec["mc_token"]))
        d["accounts"][uuid] = rec
        _save(d)
    return {"name": rec["name"], "uuid": rec["uuid"], "mc_token": rec["mc_token"]}


def refresh_profile(uuid=None):
    a = get_account(uuid)
    d = _load()
    rec = d["accounts"][a["uuid"]]
    _apply_profile(rec, _profile(a["mc_token"]))
    _save(d)


# ---------------------------------------------------------- skins & capes
def _bearer(uuid=None):
    return {"Authorization": "Bearer " + get_account(uuid)["mc_token"]}


def _multipart(fields, fname, fbytes):
    b = "----hearth" + os.urandom(8).hex()
    out = b""
    for k, v in fields.items():
        out += f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    out += (f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{fname}"\r\n'
            f'Content-Type: image/png\r\n\r\n').encode() + fbytes + f"\r\n--{b}--\r\n".encode()
    return out, f"multipart/form-data; boundary={b}"


def check_png(data):
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("That file isn't a PNG image.")
    w, h = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if (w, h) not in ((64, 64), (64, 32)):
        raise ValueError(f"Skins must be 64x64 (or old 64x32). This one is {w}x{h}.")
    if len(data) > 24_000:
        raise ValueError("Skin file is too large (limit about 24 KB).")


def upload_skin(data, variant="classic"):
    check_png(data)
    body, ctype = _multipart({"variant": "slim" if variant == "slim" else "classic"}, "skin.png", data)
    http(MC_API + "/minecraft/profile/skins", body, {**_bearer(), "Content-Type": ctype})
    refresh_profile()


def reset_skin():
    http(MC_API + "/minecraft/profile/skins/active", headers=_bearer(), method="DELETE")
    refresh_profile()


def set_cape(cape_id):
    if cape_id:
        http(MC_API + "/minecraft/profile/capes/active", {"capeId": cape_id}, _bearer(), method="PUT")
    else:
        http(MC_API + "/minecraft/profile/capes/active", headers=_bearer(), method="DELETE")
    refresh_profile()


def texture(url):
    """Proxy for skin/cape textures so the UI can draw them on a canvas (same origin)."""
    u = urllib.parse.urlparse(url)
    if u.hostname != TEX_HOST or u.scheme not in ("http", "https"):
        raise ValueError("only Minecraft textures can be loaded")
    url = urllib.parse.urlunparse(u._replace(scheme="https"))      # Mojang hands out http:// links: fetch over TLS
    SKINS.mkdir(parents=True, exist_ok=True)
    f = SKINS / ("tex-" + re.sub(r"\W", "", u.path) + ".png")
    if not f.exists():
        f.write_bytes(http(url, raw=True))
    return f.read_bytes()


def skin_from_username(name):
    """Public skin of any Minecraft username -> (PNG bytes, variant)."""
    if not re.fullmatch(r"\w{1,16}", name):
        raise ValueError("That isn't a valid Minecraft username.")
    try:
        uid = http("https://api.mojang.com/users/profiles/minecraft/" + name)["id"]
    except HttpError:
        raise ValueError(f"No player named {name}.") from None
    prof = http(f"https://sessionserver.mojang.com/session/minecraft/profile/{uid}")
    tex = json.loads(base64.b64decode(next(p["value"] for p in prof["properties"] if p["name"] == "textures")))
    sk = tex["textures"]["SKIN"]
    variant = (sk.get("metadata") or {}).get("model", "classic")
    return texture(sk["url"]), ("slim" if variant == "slim" else "classic")


# ------------------------------------------------------- local skin library
def _lib_file():
    return SKINS / "library.json"


def lib_list():
    try:
        return json.loads(_lib_file().read_text())
    except Exception:
        return []


def lib_add(name, data, variant):
    check_png(data)
    SKINS.mkdir(parents=True, exist_ok=True)
    sid = re.sub(r"\W+", "-", name.lower()).strip("-")[:30] or "skin"
    lib = [s for s in lib_list() if s["id"] != sid]
    (SKINS / f"lib-{sid}.png").write_bytes(data)
    lib.append({"id": sid, "name": name[:40], "variant": variant})
    _lib_file().write_text(json.dumps(lib))
    return sid


def lib_get(sid):
    if not re.fullmatch(r"[a-z0-9-]+", sid):
        raise ValueError("bad skin id")
    return (SKINS / f"lib-{sid}.png").read_bytes()


def lib_delete(sid):
    lib = [s for s in lib_list() if s["id"] != sid]
    _lib_file().write_text(json.dumps(lib))
    if re.fullmatch(r"[a-z0-9-]+", sid):
        (SKINS / f"lib-{sid}.png").unlink(missing_ok=True)
