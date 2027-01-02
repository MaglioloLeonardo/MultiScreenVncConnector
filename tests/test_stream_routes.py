"""Route selection, secure negotiation and updater tests without an external host."""
import hashlib
import json
import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree as XML

import client_runtime as media
import video_window
import wolf_control
import wolf_stream as wolf
from test_tunnel import app, PLINK


class Routes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "settings.json"
        self.options = dict(settings=str(self.path), disp=102, vnc_port=6002, compressed=True,
                            profile="normal", fit=True, user="tester", users=["tester"], name="Shared",
                            independent_pointers=True, view_only=False, fullscreen=True, media_id="test-id")

    def test_preserve_earlier_settings(self):
        saved = dict(profile="fast", compression={"103": False}, names={"102": "CAD"},
                     controls={"opacity": 34}, user="tester", passwords={"tester": "encrypted"})
        self.path.write_text(json.dumps(saved))
        settings = app.Settings(self.path)
        self.assertEqual(settings["transport"], "auto")
        settings["transport"] = "udp"
        after = app.Settings(self.path)
        self.assertEqual(after["transport"], "udp")
        for key in saved:
            self.assertEqual(after[key], saved[key])
        settings["transport"] = "unknown"
        self.assertEqual(app.Settings(self.path)["transport"], "auto")

    def test_old_switch_and_new_video_preferences(self):
        win = app.TunnelManagerApp.__new__(app.TunnelManagerApp)
        self.path.write_text(json.dumps(dict(transport="wolf", compression={"102": False},
                                            screen_modes={"103": "udp", "104": [], "105": "bad"})))
        win.settings = app.Settings(self.path)
        self.assertEqual([win.video_mode(d) for d in app.DISPLAYS], ["raw", "udp", "wolf", "wolf"])
        self.assertEqual(win.settings["screen_modes"], {"103": "udp"})

    def test_config(self):
        data = dict(host="office.example", ssh_port=22, users=["tester"], password="example")
        self.assertEqual(app.Server.checked(data).media_host, "")
        self.assertEqual(app.Server.checked(dict(data, media_host="10.8.0.4")).media_host, "10.8.0.4")
        with self.assertRaises(ValueError):
            app.Server.checked(dict(data, media_host="-wrong arg"))

    def test_active_route_is_tied_to_one_viewer(self):
        media.report(self.options, "wolf")
        self.assertEqual(media.status(self.path, 102, "test-id"), media.LABELS["wolf"])
        self.assertEqual(media.status(self.path, 102, "another"), "")
        media.report(self.options, "udp")
        self.assertEqual(media.status(self.path, 102, "test-id"), media.LABELS["udp"])
        self.assertEqual(media.status_path(self.path, 102).read_text(), "test-id udp")

    def test_auto_and_explicit_routes(self):
        for mode, failed, compressed, expected in (
                ("auto", False, True, ["wolf"]), ("auto", True, True, ["wolf", "udp"]),
                ("wolf", True, True, ["wolf"]), ("udp", False, True, ["udp"]),
                ("legacy", False, True, ["legacy"]), ("wolf", False, False, ["raw"])):
            with self.subTest(mode=mode, failed=failed, compressed=compressed):
                used = []

                def create(spec, *args, connected):
                    used.append(spec.backend)
                    self.assertTrue(spec.fullscreen)
                    self.assertTrue(spec.independent_pointers)
                    self.assertEqual(spec.user, "tester")
                    self.assertEqual(spec.images is None, compressed)
                    if failed and spec.backend == "wolf":
                        raise OSError("Unreachable")
                    return mock.Mock(run=connected)

                with mock.patch.object(app.system, "prepare_process"), mock.patch.object(app.system, "show_error"), \
                        mock.patch.object(app.system, "ask", return_value=False), mock.patch.object(media, "prepare"), mock.patch.object(video_window, "VideoWindow", create):
                    result = app.run_video(dict(self.options, transport=mode, compressed=compressed))
                self.assertEqual(result, int(failed and mode == "wolf"))
                self.assertEqual(used, expected)
                if not result:
                    self.assertEqual(media.status(self.path, 102, "test-id"), media.LABELS[expected[-1]])

    def test_rustdesk_auto_uses_only_the_ssh_route(self):
        self.assertEqual(media.routes("auto", True, True), ("wolf", "legacy"))
        self.assertEqual(media.routes("wolf", True, True), ("wolf",))
        self.assertEqual(media.routes("auto", False, True), ("raw",))
        spec = video_window.VideoOptions(103, 6003, "", user="tester", backend="wolf", rustdesk=True)
        with mock.patch.object(wolf, "WolfControl") as control, mock.patch.object(wolf, "direct_host") as direct:
            control.return_value.connect.return_value = {"app": "VTM 103", "version": 1}
            with self.assertRaisesRegex(OSError, "--rustdesk"):
                wolf.open_wolf(spec, "invalid.example", None, None)
            direct.assert_not_called()
            control.return_value.connect.return_value = {"app": "VTM 103", "version": 1, "ssh_video": True,
                                                         "width": 800, "height": 600}
            with mock.patch.object(wolf, "RelayedWolfStream") as stream:
                stream.return_value.read_frame.return_value = mock.Mock(width=800, height=600)
                _, opened, _ = wolf.open_wolf(spec, "invalid.example", None, None)
                self.assertIs(opened, stream.return_value)
                direct.assert_not_called()

    def test_blocked_udp_and_missing_wolf_keep_hevc_without_changing_preferences(self):
        for mode, rd, expected, prompt in (
                ("auto", False, ["wolf", "udp", "legacy"], False),
                ("auto", True, ["wolf", "legacy"], False),
                ("udp", True, ["udp", "legacy"], False),
                ("udp", False, ["udp", "legacy"], False),
                ("wolf", True, ["wolf", "legacy"], True)):
            with self.subTest(mode=mode, rd=rd):
                used = []

                def create(spec, *args, connected):
                    used.append(spec.backend)
                    self.assertTrue(spec.independent_pointers)
                    self.assertEqual(spec.rustdesk, rd)
                    self.assertIsNone(spec.images)
                    if spec.backend != "legacy":
                        raise OSError("No video")
                    return mock.Mock(run=connected)

                options = dict(self.options, transport=mode, rustdesk=rd)
                with (mock.patch.object(app.system, "prepare_process"),
                      mock.patch.object(app.system, "ask", return_value=True) as ask,
                      mock.patch.object(media, "prepare"), mock.patch.object(video_window, "VideoWindow", create)):
                    self.assertEqual(app.run_video(options), 0)
                self.assertEqual(used, expected)
                self.assertEqual(ask.called, prompt)
                if prompt:
                    self.assertIn("Wolf · RustDesk", ask.call_args.args[1])
                    self.assertNotIn("UDP", ask.call_args.args[1])
                self.assertEqual(options["transport"], mode)
                self.assertFalse(self.path.exists())
                label = media.status(self.path, 102, "test-id")
                self.assertIn("VNC · SSH", label)
                self.assertEqual("UDP unavailable" in label, "udp" in used)

    def test_ssh_is_reported_only_after_a_decoded_frame(self):
        ready = mock.Mock()
        window = video_window.VideoWindow(video_window.VideoOptions(103, 6003, "", backend="legacy"),
                                           6003, None, connected=ready)
        window.video_deadline = 42
        window.on_message("peers", [])
        ready.assert_not_called()
        window.on_message("frame", None)
        window.on_message("frame", None)
        self.assertIsNone(window.video_deadline)
        ready.assert_called_once()

    def test_video_address_keeps_encrypted_server_fields(self):
        win = app.TunnelManagerApp.__new__(app.TunnelManagerApp)
        win.settings = app.Settings(self.path)
        win.master = mock.Mock()
        saved = {"host": "server", "password": "protected", "rustdesk_id": "test"}
        win.settings["server"] = saved
        win.log = win._reopen = mock.Mock()
        with (mock.patch.object(app.SERVER, "media_host", ""),
              mock.patch.object(app.simpledialog, "askstring", side_effect=["10.1.1.10", None, "bad name", ""]),
              mock.patch.object(app.messagebox, "showerror") as error):
            for expected in ["10.1.1.10", "10.1.1.10", "10.1.1.10", ""]:
                win.change_video_address()
                self.assertEqual(app.SERVER.media_host, expected)
                self.assertEqual(app.Settings(self.path)["server"], dict(saved, media_host=expected))
            error.assert_called_once()

    def test_raw_without_tightvnc_uses_internal(self):
        win = app.TunnelManagerApp.__new__(app.TunnelManagerApp)
        win.settings = app.Settings(self.path)
        win.settings.data.update(compression={"102": False}, user="tester", controls={"enabled": False})
        win.job = mock.Mock()
        win.screens = {}
        win._later = win.log = win.render = mock.Mock()
        with mock.patch.object(app, "TIGHTVNC", True), mock.patch.object(app, "find_tool", return_value=""), \
                mock.patch.object(app.subprocess, "Popen") as start:
            win._start_screen(102)
            self.assertEqual(start.call_args.args[0][-2], "--video")

    def test_wolf_uses_no_rfb_and_view_only_blocks_input(self):
        spec = video_window.VideoOptions(102, 6002, "", user="tester", backend="wolf", view_only=True)
        ctrl = mock.Mock(width=1280, height=720)
        with mock.patch.object(wolf, "open_wolf", return_value=(ctrl, mock.Mock(), mock.Mock())), \
                mock.patch.object(video_window, "RfbInput") as rfb:
            window = video_window.VideoWindow(spec, 6002, None, None)
            window.connect()
            self.assertEqual((window.width, window.height), (1280, 720))
            window.send_pointer(1)
            window.send_key(True, 97)
            ctrl.send.assert_not_called()
            ctrl.send_key.assert_not_called()
            rfb.assert_not_called()

    def test_private_media_route(self):
        for good in ("127.0.0.1", "10.9.0.7", "100.70.0.1", "192.168.3.8", "172.20.2.1"):
            self.assertEqual(wolf.direct_host(good), good)
        for public in ("0.0.0.0", "203.0.113.1", "224.1.1.1", "1.1.1.1"):
            with self.assertRaises(OSError):
                wolf.direct_host(public)

    def test_no_secrets_in_remote_command(self):
        opt = video_window.VideoOptions(102, 6002, "private-example", user="tester", view_only=True)
        cmd, code = wolf_control.bootstrap(opt, "f" * 12)
        self.assertIn("102 view", cmd)
        self.assertNotIn(opt.password, cmd)
        self.assertNotIn(opt.password.encode(), code)
        for disp, name in [(101, "tester"), (103, "a; b")]:
            with self.assertRaises(OSError):
                wolf_control.bootstrap(video_window.VideoOptions(disp, 6002, "", user=name), "0" * 12)

    def test_source_download_and_cache(self):
        tag = "v" + wolf.updater.VERSION
        name = wolf.PROGRAM if wolf.system.EXE else wolf.PROGRAM + "-linux-x64"
        data = b"example"
        asset = dict(state="uploaded", name=name, digest="sha256:" + hashlib.sha256(data).hexdigest(),
                     size=len(data))
        release = dict(draft=False, prerelease=False, assets=[asset], tag_name=tag)

        def download(update, dest):
            self.assertEqual(update.path, f"/releases/download/{tag}/{name}")
            self.assertEqual(update.digest, asset["digest"][7:])
            dest.write_bytes(data)

        with mock.patch.object(wolf, "NATIVE", self.root / "missing"), \
                mock.patch.object(wolf.system, "DATA_DIR", self.root), \
                mock.patch.object(wolf.updater, "metadata", return_value=release) as meta, \
                mock.patch.object(wolf.updater, "download", side_effect=download), \
                mock.patch.object(wolf.subprocess, "run") as run:
            path = wolf.receiver()
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(path, wolf.receiver())
            meta.assert_called_once_with("/releases/tags/" + tag)
            run.assert_called_once()
            path.write_bytes(b"damaged")
            asset["digest"] = ""
            with self.assertRaises(OSError):
                wolf.receiver()

    def test_pin_mismatch_precedes_launch(self):
        session = wolf.GameStream.__new__(wolf.GameStream)
        session.host, session.port, session.ctx, session.pin = "10.8.1.1", 47984, None, b"expected"
        with mock.patch.object(wolf.http.client, "HTTPSConnection") as ctor:
            conn = ctor.return_value
            conn.sock.getpeercert.return_value = b"different"
            with self.assertRaisesRegex(OSError, "certificate"):
                session.request("applist")
            conn.request.assert_not_called()

    def test_matching_app_and_hevc_are_required(self):
        session = wolf.GameStream.__new__(wolf.GameStream)
        session.title = "VTM 102"
        session.request = mock.Mock(return_value=XML.fromstring("<root/>"))
        with self.assertRaisesRegex(OSError, "H.265"):
            session.launch(12)
        session.request.side_effect = [
            XML.fromstring("<root><ServerCodecModeSupport>257</ServerCodecModeSupport></root>"),
            XML.fromstring("<root><App><AppTitle>VTM 103</AppTitle><ID>1</ID></App></root>")]
        with self.assertRaisesRegex(OSError, "missing or ambiguous"):
            session.launch(12)

    @unittest.skipUnless(PLINK, "requires plink")
    def test_wolf_binary_bootstrap_and_input_over_pinned_ssh(self):
        from test_tunnel import FakeSSHServer
        with FakeSSHServer() as server:
            data = dict(settings=str(self.path), plink=PLINK, host="127.0.0.1",
                        port=server.port, host_key=server.fingerprint)
            opt = video_window.VideoOptions(102, 6002, "", user="tester", backend="wolf")
            ctrl = wolf_control.WolfControl(opt, lambda s, u: app.RemoteCommand(data, s, u, duplex=True),
                                            lambda *event: None)
            expected, payload = wolf_control.bootstrap(opt, ctrl.key)
            received = queue.Queue()

            def respond(command, pipe, stderr):
                pipe.write(b"VTM:load\n")
                pipe.flush()
                if command != expected or pipe.read(len(payload)) != payload:
                    return 1
                pipe.write(b'VTM:profile {"app":"VTM 102"}\n')
                pipe.flush()
                for _ in range(4):
                    received.put(pipe.readline())
                return 0

            respond.duplex = True
            server.run_command = respond
            try:
                self.assertEqual(ctrl.connect(timeout=12), {"app": "VTM 102"})
                ctrl.send(101, 125, 1)
                ctrl.send(101, 125, 0)
                ctrl.send_key(True, 97)
                ctrl.send_key(False, 97)
                self.assertEqual([received.get(timeout=5) for _ in range(4)],
                                 [b"101 125 1\n", b"101 125 0\n", b"k 1 97\n", b"k 0 97\n"])
            finally:
                ctrl.close()

    def test_old_host_never_receives_wolf_code(self):
        import io

        for reply, reason in ((b"VTM:missing\n", "not configured"), (b"VTM:denied\n", "no access"),
                              (b"VTM:screen\n", "display :103"), (b"", "SSH connection"),
                              (b"unexpected\n", "SSH connection")):
            with self.subTest(reply=reply):
                remote = mock.Mock()
                remote.messages.return_value = []
                remote.stdout = io.BytesIO(reply)
                remote.stdin = io.BytesIO()
                opt = video_window.VideoOptions(103, 6003, "", user="tester", backend="wolf")
                ctrl = wolf_control.WolfControl(opt, lambda *args: remote, lambda *args: None)
                with self.assertRaisesRegex(OSError, reason):
                    ctrl.connect()
                self.assertEqual(remote.stdin.getvalue(), b"")
                remote.close.assert_called_once()
