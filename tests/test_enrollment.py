"""VTM service enrollment without any personal or administrative credential."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import client_runtime
import tailnet
import udp_video
import video_window
import vtm_network as net
import wolf_control
import wolf_stream
from test_tunnel import app

IP = "100.72.6.10"
LOCAL = "127.50.10.11"
KEY = "tskey-auth-" + "x" * 24
REPLY = f"VTM:enrolled {IP} {KEY}\n".encode()


class Network(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.settings = app.Settings(self.root / "settings.json")
        for patch in (mock.patch.object(net.system, "DATA_DIR", self.root),
                      mock.patch.multiple(app.SERVER, host="studio.example", ssh_port=2255, tailscale_host=IP,
                                          tailscale_enroll=True, rustdesk_id="example")):
            patch.start()
            self.addCleanup(patch.stop)
        self.settings.data.update(user="tester", host_keys={app.host_id(): "verified"})
        self.route = app.Route(mock.Mock())
        self.route.settings = self.settings
        self.route.use_rustdesk = True
        self.session = app.Session(103, "plink", lambda: "verified", lambda: False, mock.Mock(), mock.Mock(),
                                   route=self.route, login=lambda: ("tester", "dummy-example"))
        self.log = mock.Mock()
        self.call = (self.session, lambda: False, mock.Mock(), self.log)

    def test_import_only_explicitly_opts_in_and_passwords_can_stay_local(self):
        profile = dict(host="test.example", ssh_port=2255, users=["tester"], password="example")
        self.assertFalse(app.Server.checked(profile).tailscale_enroll)
        for bad in (1, "true", [], None):
            with self.assertRaises(ValueError):
                app.Server.checked(dict(profile, tailscale_enroll=bad))
        del profile["password"]
        path = self.root / "connection.json"
        path.write_text(json.dumps(dict(profile, ask_passwords=True, tailscale_enroll=True, rustdesk_id="test")))
        ask = mock.Mock(side_effect=["ssh-test", "rd-test"])
        server = app.Server.read(path, ask)
        self.assertTrue(server.tailscale_enroll)
        self.assertEqual((server.password, server.rustdesk_password), ("ssh-test", "rd-test"))
        self.assertNotIn("ssh-test", path.read_text())
        self.assertNotIn("rd-test", path.read_text())
        with self.assertRaisesRegex(ValueError, "cancelled"):
            app.Server.read(path, lambda *args: None)

    def test_network_identity_changes_with_login_server_or_pin(self):
        items = [("one", "pin", "anna"), ("one", "pin", "bob"), ("two", "pin", "anna"), ("one", "new", "anna")]
        self.assertEqual(len({net.identity(*item) for item in items}), 4)
        with self.assertRaises(net.NetworkError):
            net.identity("one", "", "anna")

    def test_only_exact_private_reply_and_loopback_link(self):
        self.assertEqual(net.parse_reply(REPLY), (IP, KEY))
        for bad in (b"", b"warning\n"+REPLY, REPLY+REPLY, REPLY.replace(IP.encode(), b"10.0.0.1"),
                    REPLY.replace(b"auth-", b"client-"), b"VTM:error denied\n"):
            with self.assertRaises(net.NetworkError) as err:
                net.parse_reply(bad)
            self.assertNotIn(KEY, str(err.exception))
        with self.assertRaises(net.NetworkError):
            net.parse_link(b"VTM:network 10.1.1.1 22\n", IP)

    def test_pinned_registration_does_not_log_credentials(self):
        with (mock.patch.object(app.system, "file_version", return_value=(0, 85)),
              mock.patch.object(app.system, "prepare_putty_session", return_value=False),
              mock.patch.object(app.subprocess, "Popen") as start):
            proc = start.return_value.__enter__.return_value
            proc.returncode = 0
            proc.communicate.return_value = (REPLY, b"")
            self.assertEqual(self.session.register_service(("127.0.0.1", 2222), self.session._login(), "verified"),
                             (IP, KEY))
            command = start.call_args.args[0]
            self.assertIn("-batch", command)
            self.assertIn("verified", command)
            self.assertNotIn("dummy-example", command)
            self.assertFalse(Path(command[command.index("-pwfile")+1]).exists())
            self.assertEqual(command[-1], net.COMMAND)
            self.assertNotIn(KEY, str(self.session._post_raw.call_args_list))
            proc.returncode = 1
            proc.communicate.return_value = (b"", b"Access denied\n")
            with self.assertRaises(app.RouteError) as err:
                self.session.register_service(("127.0.0.1", 2222), self.session._login(), "verified")
            self.assertEqual(err.exception.failure.code, "auth")

    def test_bootstrap_once_reuses_private_node_and_does_not_change_personal_vpn(self):
        network = self.route.network
        remote = ("127.0.0.1", 2222)
        self.route._backup = mock.Mock(return_value=remote)
        self.session.register_service = mock.Mock(return_value=(IP, KEY))
        self.route.rustdesk.ours = mock.Mock(return_value=True)
        self.route.rustdesk.stop = mock.Mock()

        def start(*args, **kwargs):
            proc = mock.Mock(stdin=io.BytesIO(), stdout=io.BytesIO(f"VTM:network {LOCAL} 35000\n".encode()))
            proc.poll.return_value = None
            return proc

        with (mock.patch.object(net, "executable", return_value="network"),
              mock.patch.object(app, "ssh_answer", return_value="ssh"),
              mock.patch.object(tailnet, "status", return_value=tailnet.Status("Missing")),
              mock.patch.object(net.subprocess, "Popen", side_effect=start) as popen):
            for _ in range(4):
                endpoint = self.route.address(*self.call)
                self.assertEqual(endpoint, (LOCAL, 35000))
                self.assertTrue(self.session.tailscale)
                self.assertEqual(self.session.service_ip, IP)
            self.assertEqual(json.loads(network.proc.stdin.getvalue())["Key"], KEY)
            self.assertEqual(popen.call_count, 1)
            self.assertNotIn(KEY, str(popen.call_args))
            self.assertNotIn(KEY, str(self.log.call_args_list))
            self.route.rustdesk.stop.assert_called_once()
            original = network.service_name
            network.close()
            self.assertEqual(self.route.address(*self.call), (LOCAL, 35000))
            self.assertEqual(original, network.service_name)
            self.assertEqual(json.loads(network.proc.stdin.getvalue())["Key"], "")
            self.session.register_service.assert_called_once()
            self.route._backup.assert_called_once()
            network.close()
            for item in self.root.rglob("*"):
                if item.is_file():
                    self.assertNotIn(KEY.encode(), item.read_bytes())

    def test_no_enrollment_without_verified_key_or_when_disabled(self):
        self.route._find = mock.Mock(return_value=("127.0.0.1", 2222))
        with mock.patch.object(self.route.network, "open") as join:
            with mock.patch.object(self.session, "_host_key", return_value=""):
                self.route.address(*self.call)
            with mock.patch.object(app.SERVER, "tailscale_enroll", False):
                self.route.address(*self.call)
            join.assert_not_called()

    def test_registered_device_failure_preserves_rustdesk_and_never_issues_again(self):
        self.route._find = mock.Mock(return_value=("127.0.0.1", 2222))
        self.session.register_service = mock.Mock()
        with mock.patch.object(self.route.network, "open", side_effect=net.NetworkError("private service offline")):
            self.assertEqual(self.route.address(*self.call), ("127.0.0.1", 2222))
            self.assertFalse(self.session.tailscale)
            self.session.register_service.assert_not_called()

    def test_loopback_media_still_binds_the_remote_tailscale_peer(self):
        spec = video_window.VideoOptions(103, 6003, "", user="tester", tailscale=True, backend="wolf",
                                         media_host=LOCAL, service_ip=IP)
        self.assertTrue(wolf_control.bootstrap(spec, "0"*12)[0].endswith(IP))
        with (mock.patch.object(wolf_stream, "WolfControl") as ctrl,
              mock.patch.object(wolf_stream, "GameStream") as game,
              mock.patch.object(wolf_stream, "receiver", return_value="binary"),
              mock.patch.object(wolf_stream, "WolfStream") as stream):
            profile = {"tailscale_ip": IP, "ssh_video": False}
            ctrl.return_value.connect.return_value = profile
            game.return_value.width, game.return_value.height = 800, 600
            stream.return_value.read_frame.return_value = mock.Mock(width=800, height=600)
            wolf_stream.open_wolf(spec, LOCAL, None, None)
            game.assert_called_once_with(profile, LOCAL, 103)
        with (mock.patch.object(udp_video, "_launch", side_effect=OSError("test stop")) as launch,
              mock.patch.object(video_window, "video_script", return_value="capture")):
            with self.assertRaises(OSError):
                udp_video.open_stream(spec, 6003, LOCAL, 800, 600, mock.Mock())
            launch.assert_called_once_with(False, "capture", IP)

    def test_viewer_launch_and_actual_route(self):
        appwin = app.TunnelManagerApp.__new__(app.TunnelManagerApp)
        appwin.job = appwin.log = appwin.render = mock.Mock()
        appwin.settings = self.settings
        appwin.screens = {}
        appwin.foreign = {}
        self.session.endpoint = LOCAL, 35000
        self.session.tailscale = True
        self.session.service_ip = IP
        appwin.sessions = {103: self.session}
        with mock.patch.object(app, "builtin_viewer", return_value=True), mock.patch.object(app.subprocess, "Popen") as start:
            start.return_value.poll.return_value = None
            appwin._later = mock.Mock()
            appwin._start_screen(103)
            data = json.loads(start.call_args.args[0][-1])
            self.assertEqual((data["service_ip"], data["host"], data["rustdesk"]), (IP, LOCAL, False))
        with (mock.patch.object(app.system, "prepare_process"), mock.patch.object(client_runtime, "prepare"),
              mock.patch.object(video_window, "VideoWindow") as window):
            window.side_effect = lambda *a, connected: mock.Mock(run=connected)
            self.assertEqual(app.run_video(data), 0)
            spec = window.call_args.args[0]
            self.assertTrue(spec.tailscale)
            self.assertEqual((spec.service_ip, spec.media_host), (IP, LOCAL))
