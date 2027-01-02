"""Regression tests. Offline, and in a throw-away home folder: they never touch your real ~/.hearth.
Run from the app folder:  python -m unittest discover -s tests"""
import io, json, os, sys, tempfile, threading, time, unittest, zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

_home = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ["USERPROFILE"] = os.environ["HOME"] = _home.name
os.environ.pop("CF_API_KEY", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import common, manage, mclaunch, updater          # noqa: E402
import packs as P                                 # noqa: E402
import hearth                                     # noqa: E402

assert str(common.HOME).startswith(_home.name), "refusing to run on a real Hearth folder"


def jar(path, files):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for n, t in files.items():
            z.writestr(n, t)
    return path


def jar_bytes(files):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for n, t in files.items():
            z.writestr(n, t)
    return b.getvalue()


def neo_toml(mid, deps=()):
    return (f'modLoader="javafml"\nloaderVersion="[1,)"\nlicense="x"\n[[mods]]\nmodId="{mid}"\nversion="1.0"\n'
            + "".join(f'[[dependencies.{mid}]]\nmodId="{d}"\ntype="required"\nversionRange="*"\nordering="NONE"\nside="BOTH"\n' for d in deps))


class Base(unittest.TestCase):
    n = 0

    def pack(self, **kw):
        Base.n += 1
        slug = f"t{Base.n}"
        d = P.PACKS / slug
        (d / "minecraft" / "mods").mkdir(parents=True)
        meta = {"name": slug, "mc": "1.21.1", "loader": "neoforge", "loader_ver": "21.1.1", "files": [], "failed": [], "added": [], **kw}
        common.write_json(d / "pack.json", meta)
        return slug, d

    def server(self, slug, d):
        (d / "server" / "mods").mkdir(parents=True, exist_ok=True)
        P.update_meta(slug, lambda m: m.update(server_ready=True, cmd=["x"]))
        return d / "server" / "mods"


class Web(BaseHTTPRequestHandler):
    hits, fail = [], {}

    def do_GET(self):
        Web.hits.append(self.path)
        left = Web.fail.get(self.path, [])
        if left:
            code = left.pop(0)
            if code == "cut":
                self.send_response(200)
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b"half")
                return
            self.send_response(code)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", "4")
        self.end_headers()
        self.wfile.write(b"data")

    def log_message(self, *a):
        pass


class Downloads(Base):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Web)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_port}"
        cls.p = [mock.patch.object(common, "require_https", lambda u: None), mock.patch.object(common.time, "sleep", lambda s: None)]
        for p in cls.p:
            p.start()

    @classmethod
    def tearDownClass(cls):
        for p in cls.p:
            p.stop()
        cls.srv.shutdown()
        cls.srv.server_close()

    def get(self, path, **kw):
        dest = Path(_home.name) / "dl" / "f.jar"
        dest.unlink(missing_ok=True)
        common.download(self.url + path, dest, **kw)
        return dest.read_bytes()

    def test_spaces_and_brackets(self):
        self.assertEqual(self.get("/[NEOFORGE] Wilder Wilds.jar"), b"data")
        self.assertEqual(Web.hits[-1], "/%5BNEOFORGE%5D%20Wilder%20Wilds.jar")

    def test_quote_is_stable(self):
        for u in ("https://a.b/x%20y+z.jar?q=%5B%22a%22%5D", "https://a.b/§ 100%.zip"):
            q = common.quote_url(u)
            self.assertTrue(q.isascii())
            self.assertEqual(common.quote_url(q), q)

    def test_retries_hiccups(self):
        Web.fail["/a"] = [503, "cut"]
        self.assertEqual(self.get("/a"), b"data")

    def test_gives_up(self):
        Web.fail["/b"] = [500] * 9
        with self.assertRaises(common.HttpError):
            self.get("/b")
        Web.fail["/c"] = [404, 404]
        with self.assertRaises(common.HttpError):
            self.get("/c")
        self.assertEqual(len(Web.fail["/c"]), 1)       # a missing file isn't asked for again

    def test_wrong_checksum_is_refused(self):
        with self.assertRaises(IOError):
            self.get("/d", sha1="0" * 40)


class Security(unittest.TestCase):
    def test_https_only(self):
        for u in ("http://example.com/x", "file:///c:/windows/win.ini", "ftp://example.com/x"):
            with self.assertRaises(Exception):
                common.http(u)

    def test_safe_path(self):
        for bad in ("../x", "a/../../x", "/etc/x", "C:/x"):
            with self.assertRaises(Exception, msg=bad):
                common.safe_path(Path(_home.name), bad)

    def test_api_needs_token(self):
        import http.client
        srv = ThreadingHTTPServer(("127.0.0.1", 0), hearth.H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            def post(h):
                c = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
                c.request("POST", "/api/jobs/clear", "{}", h)
                return c.getresponse().status
            host = {"Content-Type": "application/json"}
            self.assertEqual(post(host), 403)
            self.assertEqual(post({**host, "X-Hearth-Token": "wrong"}), 403)
            self.assertEqual(post({**host, "X-Hearth-Token": hearth.API_TOKEN, "Origin": "https://evil.example"}), 403)
            self.assertEqual(post({**host, "X-Hearth-Token": hearth.API_TOKEN}), 200)
        finally:
            srv.shutdown()
            srv.server_close()


class CurseForgeKey(Base):
    """Own key first, then the key a release build ships, and neither ever goes anywhere but CurseForge."""
    OWN, APP = "$2a$10$" + "o" * 53, "$2a$10$" + "a" * 53

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / "assets").mkdir()
        sys._MEIPASS = str(self.root)
        self.file = self.root / "assets" / "cf_app.key"

    def tearDown(self):
        del sys._MEIPASS
        with common.cfg_edit:
            c = common.cfg()
            c.pop("cf_key", None)
            common.save_cfg(c)

    def test_no_key(self):
        self.assertEqual(common.any_cf_key(), "")
        with self.assertRaisesRegex(RuntimeError, "needs a free"):
            P.cf("/v1/games/432")

    def test_built_in_key(self):
        self.file.write_text(self.APP + "\n", encoding="utf-8")
        s = P.get_settings()
        self.assertEqual((s["cf_key_set"], s["cf_ready"]), (False, True))
        self.assertNotIn(self.APP, json.dumps(s))
        self.assertEqual(common.cdn_headers("https://edge.forgecdn.net/x.jar"), {"x-api-key": self.APP})
        self.assertEqual(common.cdn_headers("https://forgecdn.net.evil.example/x.jar"), {})

    def test_own_key_wins(self):
        self.file.write_text(self.APP, encoding="utf-8")
        P.save_settings({"cf_key": self.OWN})
        self.assertEqual(common.any_cf_key(), self.OWN)

    def test_pasted_key_is_cleaned(self):
        for messy in (" " + self.OWN + "\n", "\u200b" + self.OWN + "\ufeff", '"' + self.OWN + '"',
                      "API key: " + self.OWN, self.OWN[:7] + "\u00a0" + self.OWN[7:], "\t" + self.OWN + "\r\n"):
            self.assertEqual(common.clean_cf_key(messy), self.OWN, repr(messy))
        with common.cfg_edit:                               # saved by an older version: cleaned when read
            c = common.cfg()
            c["cf_key"] = "\u200b" + self.OWN
            common.save_cfg(c)
        self.assertEqual(common.own_cf_key(), self.OWN)
        with self.assertRaisesRegex(ValueError, "doesn't look like"):
            P.cf_test("123456")

    def test_error_messages(self):
        H = common.HttpError
        self.assertIn("rejected this key", P.cf_problem(H(403, "")))
        self.assertIn("rejected this key", P.cf_problem(H(400, "")))
        self.assertIn("too many", P.cf_problem(H(429, "")))
        self.assertIn("VPN", P.cf_problem(H(403, "<!DOCTYPE html><html>Cloudflare</html>")))
        self.assertIn("built-in", P.cf_problem(H(403, ""), own=False))
        self.assertIsNone(P.cf_problem(H(500, "")))

    def test_bad_key_file(self):
        self.file.write_text("<html>not a key</html>", encoding="utf-8")
        self.assertEqual(common.app_cf_key(), "")


class Args(unittest.TestCase):
    def test_backslashes(self):
        self.assertEqual(mclaunch.split_args(r'-Xmx4G "-Dp=C:\My Files\x" -Da=C:\b'), ["-Xmx4G", r"-Dp=C:\My Files\x", r"-Da=C:\b"])
        self.assertEqual(mclaunch.split_args(None), [])
        with self.assertRaises(ValueError):
            mclaunch.split_args('"-Dx')

    def test_one_garbage_collector(self):
        base = ["-Xms1G", "-Xmx4G", "-XX:+UseG1GC", "-XX:G1NewSizePercent=30", "-Dx=1"]
        self.assertEqual(mclaunch.join_jvm(base, ["-XX:+UseZGC"]), ["-Xms1G", "-Xmx4G", "-Dx=1", "-XX:+UseZGC"])
        self.assertEqual(mclaunch.join_jvm(base, ["-Xmx512M"])[0], "-Xmx4G")

    def test_loader_version_is_exact(self):
        root = Path(_home.name) / "v"
        for n in ("neoforge-21.1.117", "1.20.1-forge-47.4.0"):
            (root / n).mkdir(parents=True, exist_ok=True)
            (root / n / f"{n}.json").write_text("{}")
        self.assertFalse(mclaunch.is_loader_dir(root / "neoforge-21.1.117", "21.1.1"))
        self.assertTrue(mclaunch.is_loader_dir(root / "neoforge-21.1.117", "21.1.117"))
        self.assertTrue(mclaunch.is_loader_dir(root / "1.20.1-forge-47.4.0", "47.4.0"))


class Mods(Base):
    def test_bundled_neoforge_mods_count(self):
        slug, d = self.pack()
        inner = jar_bytes({"META-INF/neoforge.mods.toml": neo_toml("innerlib")})
        jar(d / "minecraft/mods/outer.jar", {"META-INF/neoforge.mods.toml": neo_toml("outer", ["innerlib"]), "META-INF/jarjar/inner.jar": inner})
        jar(d / "minecraft/mods/wrapper.jar", {"META-INF/jarjar/w.jar": jar_bytes({"META-INF/neoforge.mods.toml": neo_toml("wrapped")})})
        jar(d / "minecraft/mods/user.jar", {"META-INF/neoforge.mods.toml": neo_toml("user", ["wrapped"])})
        self.assertEqual([i["text"] for i in manage.health(slug)["issues"]], [])
        jar(d / "minecraft/mods/bad.jar", {"META-INF/neoforge.mods.toml": neo_toml("bad", ["notthere"])})
        self.assertIn("notthere", " ".join(i["text"] for i in manage.health(slug)["issues"]))

    def test_forge_modpack_has_no_false_errors(self):
        """Seen in Minecraft Legendary Edition (Forge 1.20.1): 12 errors, none of them real."""
        slug, d = self.pack(mc="1.20.1", loader="forge", loader_ver="47.4.0")
        mods = d / "minecraft/mods"
        both = 'modLoader="javafml"\nloaderVersion="[1,)"\nlicense="x"\n[[mods]]\nmodId="sodiumextras"\nversion="1.0.7"\n'
        jar(mods / "sodiumextras.jar", {"META-INF/mods.toml": both, "META-INF/neoforge.mods.toml": both})
        exp = jar_bytes({"META-INF/mods.toml": neo_toml("expandability")})
        jar(mods / "artifacts.jar", {"META-INF/mods.toml": neo_toml("artifacts", ["expandability"]),
                                     "META-INF/jars/expandability-forge-9.0.4.jar": exp,
                                     "META-INF/jarjar/metadata.json": json.dumps({"jars": [{"path": "META-INF/jars/expandability-forge-9.0.4.jar"}]})})
        lib = neo_toml("irons_lib").replace('version="1.0"', 'version="1.20.1-2.1.0"')
        spells = neo_toml("irons_spellbooks", ["irons_lib"]).replace('versionRange="*"', 'versionRange="[1.20.1-2,1.20.1-3)"')
        jar(mods / "irons_lib.jar", {"META-INF/mods.toml": lib})
        jar(mods / "irons_spellbooks.jar", {"META-INF/mods.toml": spells})
        emb = neo_toml("embeddium") + '[[mods]]\nmodId="rubidium"\nversion="1.0"\n'
        jar(mods / "embeddium.jar", {"META-INF/mods.toml": emb})
        h = manage.health(slug)
        self.assertEqual([i["text"] for i in h["issues"]], [])
        jar(mods / "rubidium.jar", {"META-INF/mods.toml": neo_toml("rubidium")})      # a real second copy still warns
        self.assertTrue(any(i["kind"] == "conflict" for i in manage.health(slug)["issues"]))

    def test_breaks_needs_a_known_version(self):
        """Seen in a Fabric 26.3 pack: 'Sound Physics is incompatible with voicechat' because voicechat bundles
        an API without a version, while Sound Physics only breaks voicechat_api older than 2.6.0."""
        slug, d = self.pack(mc="26.3", loader="fabric", loader_ver="0.18.0")
        mods = d / "minecraft/mods"
        fmj = lambda **k: json.dumps({"schemaVersion": 1, "version": "1.0", **k})
        api = jar_bytes({"fabric.mod.json": json.dumps({"schemaVersion": 1, "id": "voicechat_api"})})
        jar(mods / "voicechat.jar", {"fabric.mod.json": fmj(id="voicechat", jars=[{"file": "META-INF/jars/api.jar"}]),
                                     "META-INF/jars/api.jar": api})
        jar(mods / "physics.jar", {"fabric.mod.json": fmj(id="physics", breaks={"voicechat_api": "<2.6.0", "voicechat": "*"})})
        self.assertEqual([i["kind"] for i in manage.health(slug)["issues"]], ["conflict"])   # the "*" one is real

    def test_server_missing_mod_comes_from_the_game(self):
        """'Install X' on the server said 'already installed' and the server kept failing: X was in the game's mods
        but not in the server's. The fix now copies the game's copy over."""
        slug, d = self.pack(mc="1.20.1", loader="forge", loader_ver="47.4.0")
        P.update_meta(slug, lambda m: m.update(server_ready=True, client_only=["lib.jar"]))
        jar(d / "minecraft/mods/lib.jar", {"META-INF/mods.toml": neo_toml("lib")})
        jar(d / "minecraft/mods/main.jar", {"META-INF/mods.toml": neo_toml("main", ["lib"])})
        (d / "server/mods").mkdir(parents=True)
        P.copy_mod_to_server(slug, "main.jar")
        self.assertEqual([i["kind"] for i in manage.health(slug, "server")["issues"]], ["missing"])
        manage.do_fix_missing(slug, "lib", "server")
        self.assertEqual(manage.health(slug, "server")["issues"], [])
        self.assertNotIn("lib.jar", P.read_meta(slug)["client_only"])

    def test_packs_move_out_of_mods(self):
        slug, d = self.pack(files=[{"path": "mods/r.zip", "server": True}])
        mods = d / "minecraft/mods"
        jar(mods / "r.zip", {"pack.mcmeta": "{}", "assets/x/y.png": "1"})
        jar(mods / "s.zip", {"shaders/a.fsh": "1"})
        jar(mods / "other.zip", {"readme.txt": "1"})
        self.assertIn("packs", [i["kind"] for i in manage.health(slug)["issues"]])
        P.update_meta(slug, lambda m: P.sort_packs(slug, m["files"]))
        self.assertTrue((d / "minecraft/resourcepacks/r.zip").exists() and (d / "minecraft/shaderpacks/s.zip").exists())
        self.assertTrue((mods / "other.zip").exists())
        self.assertEqual(P.read_meta(slug)["files"], [{"path": "resourcepacks/r.zip", "server": False}])

    def test_link_never_writes_into_shared_file(self):
        slug, d = self.pack()
        shared, a = d / "cache.jar", d / "minecraft/mods/a.jar"
        shared.write_bytes(b"cached")
        P.link_or_copy(shared, a)
        P.link_or_copy(shared, a)                       # a second time must not fail
        P.add_jar(slug, "a.jar", jar_bytes({"x": "1"}))
        self.assertEqual(shared.read_bytes(), b"cached")

    def test_restored_mod_is_known_again(self):
        rec = {"project_id": "p", "file": "a.jar", "title": "A"}
        slug, d = self.pack(files=[{"path": "mods/a.jar", "server": True}], added=[rec])
        jar(d / "minecraft/mods/a.jar", {"x": "1"})
        tid = manage.delete_mod(slug, "client", "a.jar")
        self.assertEqual(P.read_meta(slug)["added"], [])
        manage.trash_restore(tid)
        self.assertEqual(P.read_meta(slug)["added"], [rec])
        self.assertTrue((d / "minecraft/mods/a.jar").exists())

    def test_updates(self):
        slug, d = self.pack(files=[{"path": f"mods/{n}.jar", "server": True} for n in "abc"])
        mods, srv = d / "minecraft/mods", self.server(slug, d)
        for n in "abc":
            (mods / f"{n}.jar").write_bytes(b"old")
            (srv / f"{n}.jar").write_bytes(b"old")

        def get(urls, dest, sha1=None):
            if "boom" in urls[0]:
                raise IOError("offline")
            dest.write_bytes(b"new")
        ups = [{"file": "a.jar", "new_file": "a.jar", "url": "x", "sha1": "1", "name": "A"},      # same file name
               {"file": "b.jar", "new_file": "b2.jar", "url": "boom", "sha1": "1", "name": "B"},  # fails
               {"file": "c.jar", "new_file": "c2.jar", "url": "x", "sha1": "1", "name": "C"}]
        with mock.patch.object(P, "get_file", get), mock.patch.object(P, "check_updates", lambda *a, **k: ups), \
                mock.patch.object(P, "bind_job", lambda *a: None, create=True):
            n, fails = P.apply_updates(slug, "j", None)
        self.assertEqual((n, [f[0] for f in fails]), (2, ["B"]))
        for side in (mods, srv):
            self.assertEqual(sorted(p.name for p in side.iterdir()), ["a.jar", "b.jar", "c2.jar"])
            self.assertEqual([(side / x).read_bytes() for x in ("a.jar", "b.jar", "c2.jar")], [b"new", b"old", b"new"])

    def test_failed_downloads_can_be_retried(self):
        slug, d = self.pack(failed=["x.jar: HTTP 400"], failed_files=[{"name": "x.jar", "path": "mods/x.jar", "urls": ["u"], "sha1": None, "server": True}])
        srv = self.server(slug, d)
        with mock.patch.object(P, "get_file", lambda u, dest, s=None: dest.write_bytes(b"ok")):
            P.do_retry_failed(slug)
        m = P.read_meta(slug)
        self.assertEqual((m["failed"], m["failed_files"], m["files"]), ([], [], [{"path": "mods/x.jar", "server": True}]))
        self.assertTrue((srv / "x.jar").exists())


class Servers(Base):
    def test_client_only_mods(self):
        slug, d = self.pack()
        srv = self.server(slug, d)
        for n, deps in (("gfx", []), ("gfxaddon", ["gfx"]), ("lib", []), ("real", ["lib"])):
            jar(srv / f"{n}.jar", {"META-INF/neoforge.mods.toml": neo_toml(n, deps)})
        sides = {"gfx": "unsupported", "lib": "unsupported", "real": "required"}

        def web(url, data=None, *a, **k):
            if "version_files" in url:
                by = {P.jar_sha1(srv / f"{n}.jar"): n for n in sides}
                return {h: {"project_id": by[h]} for h in data["hashes"] if h in by}
            return [{"id": k, "server_side": v} for k, v in sides.items()]
        with mock.patch.object(manage, "http", web):
            self.assertEqual(manage.client_only(slug), ["gfx.jar", "gfxaddon.jar"])   # 'real' needs 'lib', so lib stays

    def test_crash_reasons(self):
        r = manage.diagnose_server(["java.lang.UnsatisfiedLinkError: Failed to locate library: lwjgl.dll",
                                    "\tat FML Early Services//net.caffeinemc.mods.sodium.client.platform.Gdi32"])
        self.assertEqual(r[0]["fix"], "clientmods")
        self.assertEqual(manage.diagnose_server(["**** FAILED TO BIND TO PORT!"])[0]["fix"], "port")

    def test_same_port_is_refused(self):
        (a, da), (b, db) = self.pack(), self.pack()
        for s, d in ((a, da), (b, db)):
            self.server(s, d)
            (d / "server" / "eula.txt").write_text("eula=true")
        with mock.patch.dict(P.procs, {a: mock.Mock(poll=lambda: None)}), self.assertRaisesRegex(ValueError, "25565"):
            P.start_server(b)


    def test_restart_after_crash_stops_looping(self):
        slug, d = self.pack(srv_autorestart=True)
        st, starts = {"was_online": True}, []
        with mock.patch.dict(P.sstats, {slug: st}), mock.patch.dict(P.logs, {slug: []}), mock.patch.object(P.time, "sleep", lambda s: None), \
                mock.patch.object(P, "start_server", starts.append):
            for _ in range(5):
                P.auto_restart(slug, st)
            self.assertEqual(len(starts), 3)
            P.auto_restart(slug, {"was_online": False})          # never came online: a setup problem, not a crash
            self.assertEqual(len(starts), 3)

    def test_automatic_backups_keep_the_newest_and_yours(self):
        slug, d = self.pack()
        self.server(slug, d)
        (d / "server" / "world").mkdir()
        (d / "server" / "world" / "level.dat").write_text("now")
        b = P.backups_dir(slug)
        b.mkdir()
        for i, n in enumerate(("auto-world-1.zip", "auto-world-2.zip", "world-mine.zip")):
            jar(b / n, {"world/level.dat": "x"})
            os.utime(b / n, (1000 + i, 1000 + i))
        P.do_backup(slug, 2)
        names = sorted(x.name for x in b.iterdir())
        self.assertEqual((len(names), "auto-world-1.zip" in names, "world-mine.zip" in names), (3, False, True))
        self.assertEqual({x["kind"] for x in P.list_backups(slug)}, {"server"})

    def test_backup_runs_when_due(self):
        slug, _ = self.pack(srv_backup_h=2, srv_backup_keep=4)
        st, ran = {"t0": 0, "state": "online"}, []
        with mock.patch.object(P, "do_backup", lambda *a: ran.append(a)):
            for now in (3600, 7200, 7230, 14400):
                P.auto_backup(slug, st, now)
            time.sleep(.2)
        self.assertEqual(ran, [(slug, 4)] * 2)

    def test_restore_backups(self):
        slug, d = self.pack()
        self.server(slug, d)
        (d / "server" / "world").mkdir()
        (d / "server" / "world" / "level.dat").write_text("new")
        jar(P.backups_dir(slug) / "world-a.zip", {"world/level.dat": "old", "world/region/r.mca": "r"})
        jar(P.backups_dir(slug) / "single.zip", {"saves/Base/level.dat": "s"})
        jar(P.backups_dir(slug) / "evil.zip", {"world/level.dat": "x", "world/../../../evil.txt": "x"})
        with mock.patch.dict(P.procs, {slug: mock.Mock(poll=lambda: None)}), self.assertRaisesRegex(ValueError, "Stop the server"):
            P.restore_backup(slug, "world-a.zip")
        with self.assertRaises(Exception):
            P.restore_backup(slug, "evil.zip")
        self.assertEqual((d / "server" / "world" / "level.dat").read_text(), "new")       # a bad backup changes nothing
        self.assertFalse(list(P.PACKS.parent.rglob("evil.txt")))
        P.restore_backup(slug, "world-a.zip")
        self.assertEqual((d / "server" / "world" / "level.dat").read_text(), "old")
        self.assertTrue([t for t in manage.trash_list() if "before restore" in t["label"]])
        self.assertEqual([P.restore_backup(slug, "single.zip") for _ in range(2)], ["Base (restored)", "Base (restored 2)"])


class Repair(Base):
    def crash(self, slug, lines):
        P.SERVER_CRASH[slug] = {"ts": 1, "code": 1, "reasons": manage.diagnose_server(lines)}
        manage.do_repair_server(slug)
        return P.SERVER_CRASH[slug]

    def test_used_port_moves_the_server(self):
        import socket
        slug, d = self.pack()
        self.server(slug, d)
        with socket.socket() as s:
            s.bind(("0.0.0.0", 0))
            s.listen()
            port = s.getsockname()[1]
            P.write_props(slug, {"server-port": port - 1})
            c = self.crash(slug, ["**** FAILED TO BIND TO PORT!"])
        self.assertGreater(P.server_port(slug), port)
        self.assertTrue(c["fixed"][0].startswith("Moved the server to port"))
        self.assertFalse(c["fixing"])

    def test_memory(self):
        slug, d = self.pack(ram_mb=2048)
        self.server(slug, d)
        oom = ["java.lang.OutOfMemoryError: Java heap space"]
        with mock.patch.object(P, "total_ram_gb", lambda: 8):
            self.assertTrue(self.crash(slug, oom)["fixed"])
            self.assertEqual(P.read_meta(slug)["ram_mb"], 4096)
            self.crash(slug, oom)
            self.assertEqual(self.crash(slug, oom)["fixed"], [])          # at the limit: says so instead of "fixed"

    def test_mods(self):
        slug, d = self.pack()
        srv, toml = self.server(slug, d), lambda i, deps=(): {"META-INF/neoforge.mods.toml": neo_toml(i, deps)}
        jar(srv / "a.jar", toml("a", ["lib", "off"]))
        jar(srv / "off.jar.disabled", toml("off"))
        jar(srv / "twin1.jar", toml("twin"))
        jar(srv / "twin2.jar", toml("twin"))
        jar(d / "minecraft" / "mods" / "lib.jar", toml("lib"))            # the game has it, the server doesn't
        with mock.patch.object(P, "disable_client_only", lambda s: []):
            c = self.crash(slug, ["MissingModsException"])
        self.assertEqual(sorted(f.name for f in srv.iterdir()), ["a.jar", "lib.jar", "off.jar", "twin1.jar", "twin2.jar.disabled"])
        self.assertEqual(len(c["fixed"]), 3)
        self.assertEqual(manage.health(slug, "server")["errors"], 0)

    def test_says_when_it_cannot(self):
        slug, d = self.pack()
        self.server(slug, d)
        c = self.crash(slug, ["There is not enough space on the disk"])
        self.assertEqual((c["fixed"], c["tried"]), ([], True))
        self.assertTrue(P.jobs["serverfix:" + slug]["err"])

    def test_runs_by_itself_when_a_server_dies(self):
        """A real process that stops the way a server with a used port does."""
        slug, d = self.pack()
        self.server(slug, d)
        (d / "server" / "eula.txt").write_text("eula=true")
        code = "print('**** FAILED TO BIND TO PORT!'); raise SystemExit(1)"
        P.update_meta(slug, lambda m: m.update(cmd=["-c", code]))
        with mock.patch.object(P, "server_java", lambda *a: sys.executable), mock.patch.object(P, "jvm_flags", lambda *a: []):
            P.start_server(slug)
            for _ in range(100):
                if (P.SERVER_CRASH.get(slug) or {}).get("tried"):
                    break
                time.sleep(.1)
        self.assertTrue(P.SERVER_CRASH[slug]["fixed"])
        self.assertNotEqual(P.server_port(slug), 25565)

    def test_can_be_switched_off(self):
        slug, _ = self.pack()
        P._save_pack_settings(slug, {"srv_autofix": False})
        self.assertIs(P.read_meta(slug)["srv_autofix"], False)


class PackUpdate(Base):
    def test_swap_keeps_what_is_yours(self):
        slug, d = self.pack(files=[{"path": "mods/a1.jar", "server": True}, {"path": "mods/b1.jar", "server": True}],
                            added=[{"project_id": "file:mine.jar", "file": "mine.jar"}, {"project_id": "c", "file": "c-mine.jar"}])
        mc, ids = d / "minecraft", lambda i: {"META-INF/neoforge.mods.toml": neo_toml(i)}
        jar(mc / "mods" / "a1.jar", ids("a")); jar(mc / "mods" / "b1.jar.disabled", ids("b"))
        jar(mc / "mods" / "zipped.jar", ids("z")); jar(d / "overrides" / "mods" / "zipped.jar", ids("z"))
        jar(mc / "mods" / "mine.jar", ids("mine")); jar(mc / "mods" / "c-mine.jar", ids("c"))
        (mc / "saves" / "W").mkdir(parents=True); (mc / "saves" / "W" / "level.dat").write_text("my world")
        (mc / "options.txt").write_text("my keys")
        nd = P.PACKS / (slug + "-new")
        jar(nd / "minecraft" / "mods" / "a2.jar", ids("a")); jar(nd / "minecraft" / "mods" / "b2.jar", ids("b")); jar(nd / "minecraft" / "mods" / "c2.jar", ids("c"))
        (nd / "minecraft" / "saves" / "W").mkdir(parents=True); (nd / "minecraft" / "saves" / "W" / "extra.dat").write_text("x")
        (nd / "minecraft" / "options.txt").write_text("pack keys"); (nd / "minecraft" / "config").mkdir(); (nd / "minecraft" / "config" / "n.toml").write_text("n")
        P._swap_pack(slug, P.read_meta(slug), d, nd, {})
        self.assertEqual(sorted(f.name for f in (mc / "mods").iterdir()), ["a2.jar", "b2.jar.disabled", "c2.jar", "mine.jar"])
        self.assertEqual([f.name for f in (mc / "saves" / "W").iterdir()], ["level.dat"])
        self.assertEqual((mc / "options.txt").read_text(), "my keys")
        self.assertTrue((mc / "config" / "n.toml").exists())

    def test_which_version_is_an_update(self):
        slug, _ = self.pack(src="modrinth", project_id="p", version_id="v1")
        v = lambda i, mc, t="release": {"id": i, "number": i, "name": i, "type": t, "mc": [mc], "date": ""}
        vs = [v("v4", "1.21.4"), v("v3b", "1.21.1", "beta"), v("v2", "1.21.1"), v("v1", "1.21.1"), v("v0", "1.21.1")]
        with mock.patch.object(P, "project_versions", lambda *a: vs):
            self.assertEqual(P.pack_versions(slug)["update"]["id"], "v2")       # same Minecraft first, no beta, never older
        self.assertEqual(P.read_meta(slug)["pack_update"]["id"], "v2")


class Copies(Base):
    def test_one_copy_of_a_mod(self):
        slug, d = self.pack()
        m, toml = d / "minecraft" / "mods", {"META-INF/neoforge.mods.toml": neo_toml("lib")}
        jar(m / "lib-old.jar", toml); jar(m / "lib-new.jar", toml)
        self.assertFalse(P.one_copy(slug, "lib-new.jar", True, False))          # needed by another mod: what is there stays
        self.assertEqual([f.name for f in m.iterdir()], ["lib-old.jar"])
        jar(m / "lib-new.jar", toml)
        self.assertTrue(P.one_copy(slug, "lib-new.jar", False, False))          # picked by the player: replaces it
        self.assertEqual([f.name for f in m.iterdir()], ["lib-new.jar"])

    def test_switching_a_mod_that_exists_twice(self):
        slug, d = self.pack()
        m = d / "minecraft" / "mods"
        jar(m / "x.jar", {"a": "on"}); jar(m / "x.jar.disabled", {"a": "off"})
        P.toggle_mod(slug, "client", "x.jar.disabled")
        self.assertEqual([f.name for f in m.iterdir()], ["x.jar"])


class Screenshots(Base):
    def test_list_read_delete(self):
        slug, d = self.pack()
        s = d / "minecraft" / "screenshots"
        s.mkdir(); (s / "a.png").write_bytes(b"png"); (s / "notes.txt").write_text("x"); (d / "pack2.png").write_bytes(b"secret")
        self.assertEqual([x["name"] for x in manage.list_screenshots(slug)], ["a.png"])
        for bad in ("../../pack2.png", "..\\..\\pack2.png", "notes.txt"):
            with self.assertRaises(Exception):
                manage.screenshot(slug, bad)
        manage.delete_screenshot(slug, "a.png")
        self.assertEqual(manage.list_screenshots(slug), [])


class Updater(unittest.TestCase):
    def test_minecraft_prefixed_versions(self):
        self.assertIs(manage.maven_match("[1.20.1-2,1.20.1-3)", "1.20.1-2.1.0"), True)
        self.assertIs(manage.maven_match("[1.20.1-2,1.20.1-3)", "1.20.1-3.0.1"), False)
        self.assertIs(manage.maven_match("[1.20.1:4.8.2,)", "1.20.1:4.8.3"), True)
        self.assertLess(manage.vparse("21.1.77-beta"), manage.vparse("21.1.77"))

    def test_version_order(self):
        self.assertGreater(updater.vtuple("3.0.10"), updater.vtuple("3.0.9"))


if __name__ == "__main__":
    unittest.main()
