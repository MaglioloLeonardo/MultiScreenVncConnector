"""Generate disposable profiles only. No Docker daemon, systemd or real X server is used."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

try:
    import tomllib
except ImportError:
    tomllib = None

if sys.platform == "linux":
    if __name__ == "__main__":
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import pwd
    try:
        from server import provision as wolf
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization
    except ImportError as exc:
        if exc.name != "cryptography":
            raise
        wolf = None
else:
    wolf = None


@unittest.skipUnless(wolf, "requires Linux and python3-cryptography")
class WolfServer(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.owner = pwd.getpwuid(os.getuid())
        self.login = self.owner.pw_name if os.getuid() else "nobody"

    def test_reject_unsafe_configuration(self):
        for arg in ("0.0.0.0", "224.1.1.1", "8.8.8.8", "::", "host", "127.0.0.1:42",
                    "169.254.1.2", "198.18.2.3", "192.0.2.3", "172.32.0.1", "100.128.0.1"):
            with self.subTest(arg=arg), self.assertRaises(ValueError):
                wolf.local_address(arg)
        for arg in ("10.0.0.5", "192.168.10.1", "100.72.0.1", "127.0.0.1", "172.31.255.9"):
            self.assertEqual(wolf.local_address(arg), arg)
        for flags in ([], ["--user", "root"], ["--user", "../escape"],
                      ["--xvfb", "102=640x480"], ["--xvfb", "101=640x480"],
                      ["--xvfb", "103=641x479"], ["--display", "103=relative"],
                      ["--user", self.login], ["--check"]):
            args = ["--user", self.login, "--xvfb", "102=1280x720"] + flags if flags else []
            with self.subTest(flags=flags), self.assertRaises((ValueError, SystemExit)):
                with contextlib.redirect_stderr(io.StringIO()):
                    wolf.options(args)

    def test_all_desktops_are_explicit_and_plan_checks_every_socket(self):
        path = self.work / "source"
        path.touch()
        flags = ["--user", self.login, "--all-displays", str(path)]
        args = wolf.options(flags)
        self.assertEqual(args.x11, {"102": "2", "103": "3", "104": "4", "105": "5"})
        self.assertEqual(args.screens, dict.fromkeys(args.x11, path))
        for extra in (["--xvfb", "102=640x480"], ["--display", f"103={path}"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                wolf.options(flags + extra)
        with (mock.patch.object(wolf, "read_cookie", return_value=os.urandom(16)) as cookies,
              mock.patch.object(Path, "is_socket", return_value=True) as sockets,
              contextlib.redirect_stdout(io.StringIO())):
            wolf.plan(args)
            self.assertEqual(cookies.call_args_list, [mock.call(str(n), path) for n in range(2, 6)])
            sockets.side_effect = [True, False, True, True]
            with self.assertRaisesRegex(ValueError, "VTM 103"):
                wolf.plan(args)

    def test_rustdesk_relay_stays_on_loopback_after_a_restart(self):
        path = self.work / "source"
        path.touch()
        flags = ["--user", self.login, "--rustdesk", "--autostart", "--all-displays", str(path)]
        args = wolf.options(flags)
        self.assertEqual(args.bind, "127.0.0.1")
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            wolf.options(flags + ["--bind", "192.168.10.11"])
        state = dict(bind=args.bind, logins=args.logins, x11=args.x11, sizes={}, ssh_video=True,
                     boot=dict(owner=self.login, authority=str(path), gpu=None))
        self.assertTrue(wolf.boot_options(state).rustdesk)

    def test_tailscale_native_and_loopback_across_boot(self):
        path = self.work / "source"
        path.touch()
        flags = ["--user", self.login, "--tailscale", "--autostart", "--all-displays", str(path)]
        args = wolf.options(flags)
        self.assertTrue(args.rustdesk and args.tailscale)
        for extra in (["--bind", "192.168.10.11"], ["--rustdesk"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                wolf.options(flags + extra)
        with mock.patch.object(subprocess, "run") as call:
            for iface, ip, expected in (("eth0", "100.72.10.2", ""), ("tailscale0", "192.168.1.1", ""),
                                        ("tailscale0", "100.72.10.2", "100.72.10.2")):
                call.return_value.stdout = f"7: {iface}    inet {ip}/32 scope global {iface}"
                self.assertEqual(wolf.tail_address(), expected)
            call.side_effect = FileNotFoundError()
            self.assertEqual(wolf.tail_address(), "")
        for i, ip in enumerate(("100.72.10.2", "")):
            stage = self.work / str(i)
            stage.mkdir()
            with (mock.patch.object(wolf, "tail_address", return_value=ip), mock.patch.object(subprocess, "run"),
                  contextlib.redirect_stdout(io.StringIO())):
                state = wolf.build(stage, args, {"103": os.urandom(16)}, {"103": (1280, 720)}, None)
            self.assertTrue(wolf.boot_options(state).tailscale)
            profile = json.loads((stage / "users" / self.login / "103.json").read_text())
            self.assertEqual(profile.get("tailscale_ip", ""), ip)
            self.assertTrue(profile["ssh_video"])
            config = (stage / "compose.yaml").read_text()
            self.assertEqual(config.count('"127.0.0.1:'), 5)
            self.assertEqual(config.count('"100.72.10.2:'), 5 if ip else 0)
            self.assertNotIn("0.0.0.0:", config)
        self.assertIn("tailscaled.service", wolf.boot_unit(True, True))
        self.assertNotIn("tailscaled.service", wolf.boot_unit(True))
        self.assertIn("--refresh-tailnet", wolf.tail_units()[0][2])
        for bad in ("0.0.0.0", "192.168.1.1", "2001:db8::1"):
            with self.assertRaises(ValueError):
                wolf.compose("127.0.0.1", None, tail_ip=bad)

    def test_boot_waits_for_two_matching_authenticated_desktop_groups(self):
        old = ({"103": os.urandom(16)}, {"103": (640, 480)})
        new = ({"103": os.urandom(16)}, {"103": (640, 480)})
        probes = [ValueError("Waiting for :3"), old, new, OSError("Session reset"), new, new]
        with (mock.patch.object(wolf, "desktop_snapshot", side_effect=probes) as snapshot,
              mock.patch.object(wolf.time, "sleep"), contextlib.redirect_stdout(io.StringIO())):
            self.assertEqual(wolf.ready_desktops(mock.Mock()), new)
            self.assertEqual(snapshot.call_count, len(probes))

    def test_no_docker_start_while_displays_are_missing(self):
        path = self.work / "source"
        path.touch()
        args = wolf.options(["--user", self.login, "--autostart", "--all-displays", str(path)])
        with (mock.patch.object(wolf, "desktop_snapshot", side_effect=ValueError("Waiting for :3")),
              mock.patch.object(wolf.time, "sleep"), mock.patch.object(shutil, "which", return_value=True),
              mock.patch.object(wolf, "docker") as docker, mock.patch.object(subprocess, "run"),
              contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(RuntimeError, "not ready")):
            wolf.install(args, None)
        docker.assert_not_called()

    def test_boot_loads_only_the_existing_grants(self):
        path = self.work / "source"
        path.touch()
        args = wolf.options(["--user", self.login, "--all-displays", str(path)])
        boot = dict(owner=self.login, authority=str(path), gpu=None)
        state = dict(bind="10.0.0.5", logins=args.logins, x11=args.x11, sizes={}, snap=True, boot=boot)
        saved = wolf.boot_options(state)
        self.assertEqual((saved.bind, saved.logins, saved.x11), (state["bind"], args.logins, args.x11))
        self.assertTrue(saved.docker_snap and saved.autostart)
        state["logins"] = {self.login: 1234567}
        with self.assertRaisesRegex(ValueError, "account or mapping"):
            wolf.boot_options(state)
        service = wolf.boot_unit(True)
        self.assertIn("snap.docker.dockerd.service", service)
        self.assertIn("/etc/vtm-wolf/boot/provision.py --resume", service)
        self.assertIn("Restart=on-failure", service)
        self.assertNotIn(str(path), service)
        self.assertNotIn("unless-stopped", wolf.compose("10.0.0.5", None, True, True))
        self.assertIn("restart: on-failure", wolf.compose("10.0.0.5", None, True, True))
        self.assertIn("restart: unless-stopped", wolf.compose("10.0.0.5", None))
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            wolf.options(["--user", self.login, "--autostart", "--xvfb", "102=640x480"])

    def test_docker_snap_mounts_only_private_server_configuration_and_unix_relays(self):
        template = wolf.compose("127.0.0.1", None, snap=True)
        self.assertIn(f"{wolf.SNAP}/cfg:/run/vtm-config:ro", template)
        self.assertNotIn("no-new-privileges:true", template)
        self.assertIn("entrypoint:\n      - /run/vtm-config/no-new-privs\n      - /bin/bash", template)
        self.assertNotIn("unconfined", template)
        self.assertIn("no-new-privileges:true", wolf.compose("127.0.0.1", None))
        with mock.patch.object(Path, "read_text", return_value="entrypoint: /bin/bash"):
            with self.assertRaisesRegex(ValueError, "Compose security"):
                wolf.compose("127.0.0.1", None, snap=True)
        self.assertIn(f"{wolf.SNAP}/x11:/tmp/.X11-unix:ro", template)
        for text in ("/etc/vtm-wolf/", "/users", "docker.sock", "privileged:", "network_mode:"):
            self.assertNotIn(text, template)
        with mock.patch.object(Path, "is_file", return_value=True):
            units = wolf.relay_units()
        self.assertIn("SocketMode=0600", units["socket"])
        self.assertIn("User=nobody", units["service"])
        self.assertIn("RestrictAddressFamilies=AF_UNIX", units["service"])

    @unittest.skipUnless(Path("/usr/bin/cc").is_file(), "system compiler required")
    def test_snap_launcher_enforces_no_new_privileges_before_exec(self):
        with mock.patch.object(wolf, "ROOT", self.work):
            wolf.snap_guard()
            program = self.work / "no-new-privs"
            result = subprocess.run([program, "cat", "/proc/self/status"], capture_output=True,
                                    text=True, check=True, timeout=5)
            self.assertRegex(result.stdout, r"NoNewPrivs:\s+1\b")
            self.assertEqual(subprocess.run([program], timeout=5).returncode, 2)

    def test_display_mapping_only_accepts_unique_canonical_x11_numbers(self):
        path = self.work / "source"
        path.touch()
        prefix = ["--user", self.login, "--display"]
        args = wolf.options(prefix + [f"102@0={path}", "--display", f"103@65535={path}"])
        self.assertEqual(args.x11, {"102": "0", "103": "65535"})
        for value in ("", "02", "-1", "+2", "65536", "2.0", "2@0", "２", "2 ", ":2", "host:2"):
            with self.subTest(value=value), self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                wolf.options(prefix + [f"102@{value}={path}"])
        for flags in (["--display", f"103@2={path}"], ["--display", f"102@3={path}"],
                      ["--xvfb", "104@4=1280x720"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                wolf.options(prefix + [f"102@2={path}"] + flags)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            wolf.options(prefix + [f"102@104={path}", "--xvfb", "104=1280x720"])

    @unittest.skipUnless(shutil.which("xauth"), "requires xauth")
    def test_mapped_screen_uses_actual_cookie_and_logical_profile(self):
        cookie = os.urandom(16)
        source = self.work / "source"
        wolf.write(source, wolf.authority("102", os.urandom(16)) + wolf.authority("2", cookie))
        args = wolf.options(["--user", self.login, "--display", f"102@2={source}"])
        real = subprocess.run
        with (mock.patch.object(wolf, "ROOT", self.work), mock.patch.object(shutil, "which", return_value=True),
              mock.patch.object(wolf, "inspect_display", return_value=(1280, 720)) as probe,
              mock.patch.object(wolf, "docker"), mock.patch.object(wolf, "start"),
              mock.patch.object(subprocess, "run") as run,
              contextlib.redirect_stdout(io.StringIO())):
            run.side_effect = lambda cmd, **kw: real(cmd, **kw) if cmd[0] == "xauth" else None
            wolf.install(args, None)
        probe.assert_called_once_with("2", wolf.authority("2", cookie), args.logins[self.login])
        folder = self.work / "users" / self.login
        self.assertEqual((folder / "Xauthority").read_bytes(), wolf.authority("2", cookie))
        self.assertEqual((self.work / "cfg/Xauthority").read_bytes(), wolf.authority("2", cookie, True))
        data = json.loads((folder / "102.json").read_text())
        self.assertEqual((data["x11"], data["app"]), (2, "VTM 102"))
        self.assertFalse((folder / "2.json").exists())
        toml = (self.work / "cfg/config.toml").read_text()
        self.assertIn('title = "VTM 102"', toml)
        self.assertIn("ximagesrc display-name=:2 ", toml)
        state = json.loads((self.work / "state.json").read_text())
        self.assertEqual(wolf.displays(state), {"102": "2"})
        self.assertEqual(state["sizes"], {"102": [1280, 720]})

    def test_failed_upgrade_restores_previous_service_without_reenabling_revoked_access(self):
        old = dict(bind="127.0.0.1", sizes={"102": [1280, 720]}, logins={"alice": 1001})
        expanded = dict(old, logins={"alice": 1001, "bob": 1002}, x11={"102": "102"})
        for i, (new, rotate, restore) in enumerate(((expanded, False, True), (expanded, True, False),
                                                    (dict(old, logins={"bob": 1002}), False, False),
                                                    (dict(old, x11={"102": "2"}), False, False))):
            root = self.work / str(i)
            stage = root / "new"
            stage.mkdir(parents=True)
            names = ("cfg", "users", "compose.yaml", "state.json")
            for name in names:
                (root / name).write_text("old")
                (stage / name).write_text("new")
            with (mock.patch.object(wolf, "ROOT", root), mock.patch.object(wolf, "docker") as docker,
                  mock.patch.object(wolf, "start", side_effect=[RuntimeError("test failure"), None]) as start,
                  self.assertRaisesRegex(RuntimeError, "test failure"), contextlib.redirect_stdout(io.StringIO())):
                docker.return_value.stdout = b"container-id"
                wolf.activate(stage, new, old, rotate)
            self.assertEqual(start.call_args_list, [mock.call(new)] + ([mock.call(old)] if restore else []))
            for name in names:
                self.assertEqual((root / name).read_text(), "old" if restore else "new")

    def test_minimal_container_exposure(self):
        template = wolf.compose("10.2.3.4", None)
        self.assertIn("wolf@sha256:", template)
        self.assertIn("/etc/vtm-wolf/cfg:/run/vtm-config:ro", template)
        self.assertIn("/etc/wolf/cfg:mode=0700", template)
        self.assertIn("chmod 0600 /etc/wolf/cfg/{config.toml,cert.pem,key.pem}", template)
        self.assertIn('WOLF_ALLOW_UNKNOWN_ISSUER_CERTS: "FALSE"', template)
        for token in ("docker.sock", "privileged:", "/dev/", "network_mode:", "47989", "127.0.0.1"):
            self.assertNotIn(token, template)
        self.assertEqual(template.count('"10.2.3.4:'), 5)
        for port in (47984, 48010, 47999, 48100, 48200):
            self.assertIn(f'"10.2.3.4:{port}:{port}/', template)
        self.assertIn("gpus: all", wolf.compose("127.0.0.1", "nvidia"))
        self.assertIn("/dev/dri/renderD128", wolf.compose("127.0.0.1", "vaapi"))

    @unittest.skipUnless(shutil.which("xauth"), "requires xauth")
    def test_select_one_mit_cookie_from_shared_authority(self):
        source = self.work / "source"
        first, second = os.urandom(16), os.urandom(16)
        wolf.write(source, wolf.authority("102", first) + wolf.authority("103", second))
        self.assertEqual(wolf.read_cookie("103", source), second)
        with self.assertRaises(ValueError):
            wolf.read_cookie("105", source)
        container = self.work / "container"
        wolf.write(container, wolf.authority("103", second, container=True))
        self.assertEqual(container.read_bytes()[:2], b"\xff\xff")
        self.assertEqual(wolf.read_cookie("103", container), second)
        self.assertEqual(source.read_bytes()[:2], b"\x01\x00")
        self.assertNotIn(first, container.read_bytes())

    @unittest.skipUnless(shutil.which("setfacl") and shutil.which("getfacl"), "requires POSIX ACL utilities")
    def test_acl_permits_read_only_to_one_account(self):
        target = self.work / "profile"
        wolf.write(target, "example", self.owner.pw_uid)
        acl = subprocess.check_output(["getfacl", "-cpn", target], text=True)
        self.assertIn(f"user:{self.owner.pw_uid}:r--", acl)
        self.assertIn("group::---", acl)
        self.assertIn("other::---", acl)
        with self.assertRaises(FileExistsError):
            wolf.write(target, "replacement")

    def test_xvfb_session_keeps_identity_and_protects_existing_screens(self):
        sockets = self.work / "sockets"
        sockets.mkdir()
        with (mock.patch.object(wolf, "ROOT", self.work), mock.patch.object(wolf, "UNITS", self.work),
              mock.patch.object(wolf, "X11", sockets), mock.patch.object(subprocess, "run"),
              mock.patch.object(Path, "is_socket", return_value=True)):
            cookie = wolf.xvfb("102", (1280, 720), 1001)
            self.assertEqual(len(cookie), 16)
            service = (self.work / "vtm-xvfb-102.service").read_text()
            self.assertIn("User=1001", service)
            self.assertIn("Xvfb :102 -screen 0 1280x720x24 -nolisten tcp -noreset -auth", service)
            self.assertNotIn(" -ac", service)
            self.assertEqual((self.work / "xvfb/102").read_bytes(), wolf.authority("102", cookie))
            with mock.patch.object(wolf, "read_cookie", return_value=cookie):
                self.assertEqual(wolf.xvfb("102", (1280, 720), 1001), cookie)
            with self.assertRaisesRegex(ValueError, "differs"):
                wolf.xvfb("102", (1920, 1080), 1001)
            (sockets / "X103").touch()
            with self.assertRaisesRegex(ValueError, "in use"):
                wolf.xvfb("103", (1280, 720), 1001)
            self.assertFalse((self.work / "vtm-xvfb-103.service").exists())

    def test_no_root_x11_access_and_no_open_x_servers(self):
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            with self.assertRaisesRegex(ValueError, "unauthenticated"):
                wolf.inspect_display("102", b"", self.owner.pw_uid)
            self.assertNotEqual(run.call_args.kwargs["user"], 0)
            self.assertEqual(run.call_args.kwargs["env"]["XAUTHORITY"], "/dev/null")

    @unittest.skipUnless(tomllib, "TOML assertions need Python 3.11+")
    def test_distinct_sessions_certificates_and_reinstall(self):
        args = wolf.options(["--user", self.login, "--xvfb", "102=1280x720", "--xvfb", "103=1920x1080"])
        args.logins = {"alpha": 1001, "beta": 1002}
        cookies = {"102": os.urandom(16), "103": os.urandom(16)}
        # ACL behaviour is tested separately. The unit test needs no privileges or real accounts.
        with mock.patch.object(subprocess, "run") as run:
            state = wolf.build(self.work, args, cookies, args.screens, None)
        acl_calls = [c.args[0] for c in run.call_args_list]
        self.assertEqual(len(acl_calls), 8)
        cfg = self.work / "cfg"
        toml = (cfg / "config.toml").read_text()
        settings = tomllib.loads(toml)
        self.assertEqual(settings["config_version"], 7)
        profile, = settings["profiles"]
        self.assertEqual(profile["id"], "moonlight-profile-id")
        self.assertEqual([app["title"] for app in profile["apps"]], ["VTM 102", "VTM 103"])
        for n, app in zip(cookies, profile["apps"]):
            self.assertFalse(app["start_audio_server"])
            self.assertFalse(app["start_virtual_compositor"])
            self.assertEqual(app["runner"]["type"], "process")
            self.assertIn(f"ximagesrc display-name=:{n}", app["video"]["source"])
            self.assertIn("show-pointer=false", app["video"]["source"])
        self.assertIn("wave=silence", settings["gstreamer"]["audio"]["default_source"])
        video = settings["gstreamer"]["video"]
        self.assertEqual(video["h264_encoders"][-1]["plugin_name"], "x264")
        self.assertEqual(video["hevc_encoders"][-1]["plugin_name"], "x265")
        self.assertNotIn("PRIVATE KEY", toml)
        server_key = (cfg / "key.pem").read_text()
        self.assertEqual(stat.S_IMODE((cfg / "key.pem").stat().st_mode), 0o400)
        certs = set()
        for login in args.logins:
            folder = self.work / "users" / login
            self.assertEqual((folder / "Xauthority").read_bytes(),
                             b"".join(wolf.authority(n, cookie) for n, cookie in cookies.items()))
            for n, size in args.screens.items():
                target = folder / f"{n}.json"
                self.assertNotIn(server_key, target.read_text())
                data = json.loads(target.read_text())
                self.assertEqual(set(data), {"version", "app", "x11", "width", "height", "port",
                                             "cert", "key", "server_cert"})
                self.assertEqual(data["x11"], int(n))
                self.assertEqual(data["version"], 1)
                self.assertEqual(data["port"], 47984)
                self.assertEqual(data["app"], "VTM " + n)
                self.assertEqual((data["width"], data["height"]), size)
                self.assertEqual((cfg / "cert.pem").read_text(), data["server_cert"])
                cert = x509.load_pem_x509_certificate(data["cert"].encode())
                key = serialization.load_pem_private_key(data["key"].encode(), password=None)
                self.assertEqual(cert.public_key().public_numbers(), key.public_key().public_numbers())
                certs.add(data["cert"])
        self.assertEqual(len(certs), 4)
        self.assertEqual({pair["client_cert"] for pair in settings["paired_clients"]}, certs)
        with mock.patch.object(wolf, "ROOT", self.work), mock.patch.object(subprocess, "run"):
            again = self.work / "new"
            again.mkdir()
            same = wolf.build(again, args, cookies, args.screens, state)
            self.assertEqual(same, state)
            self.assertEqual((again / "cfg/config.toml").read_text(), toml)
            fresh = self.work / "rotated"
            fresh.mkdir()
            del args.logins["beta"]
            replaced = wolf.build(fresh, args, cookies, args.screens, None)
            self.assertNotEqual(replaced["id"], same["id"])
            self.assertNotEqual((fresh / "cfg/key.pem").read_text(), server_key)
            self.assertFalse((fresh / "users/beta").exists())
            pairs = tomllib.loads((fresh / "cfg/config.toml").read_text())["paired_clients"]
            self.assertFalse(certs & {p["client_cert"] for p in pairs})


if __name__ == "__main__":
    unittest.main()
