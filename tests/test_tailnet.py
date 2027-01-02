"""Tailscale device selection, SSH trust, fallback and native media without a VPN account."""
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import client_runtime
import tailnet
import udp_video
import video_window
import wolf_control
import wolf_stream
from test_tunnel import app

IP = "100.72.6.10"
PEER = {"DNSName": "studio.team.ts.net.", "HostName": "STUDIO", "TailscaleIPs": ["fd7a::1", IP]}
INFO = {"BackendState": "Running", "Peer": {"a": PEER}}


class Discovery(unittest.TestCase):
    def test_exact_name_or_member_address_only(self):
        state = tailnet.parse(INFO)
        for key in (IP, "Studio", "studio.team.ts.net", "Studio.TEAM.TS.NET."):
            self.assertEqual(state.resolve(key), IP)
        for key in ("", "stu", "studio.other.com", "100.72.6.11", "fd7a::1"):
            self.assertEqual(state.resolve(key), "")
        other = dict(PEER, DNSName="desk.team.ts.net.", TailscaleIPs=["100.72.6.11"])
        state = tailnet.parse(dict(INFO, Peer={"a": PEER, "b": other}))
        self.assertEqual(state.resolve("studio"), "")
        self.assertEqual(state.resolve("studio.team.ts.net"), IP)
        self.assertEqual(state.resolve("desk"), "100.72.6.11")
        self.assertEqual(tailnet.parse(dict(INFO, Peer={}, Self=PEER)).resolve("studio"), IP)

    def test_missing_stopped_expired_invalid_or_slow_daemon(self):
        with mock.patch.object(tailnet, "executable", return_value=""):
            self.assertEqual(tailnet.status().state, "Missing")
        for value in (None, {}, [], dict(INFO, BackendState="NeedsLogin"),
                      dict(INFO, Peer={"a": dict(PEER, Expired=True)}),
                      dict(INFO, Peer={"a": dict(PEER, TailscaleIPs=["10.0.0.4"])})):
            self.assertFalse(tailnet.parse(value).resolve("studio"))
        with mock.patch.object(tailnet, "executable", return_value="cli"), mock.patch.object(subprocess, "run") as run:
            run.side_effect = [OSError(), subprocess.TimeoutExpired("cli", 2), mock.Mock(stdout=b"bad"),
                               mock.Mock(stdout=json.dumps(INFO))]
            for _ in range(3):
                self.assertEqual(tailnet.status().state, "Unavailable")
            self.assertEqual(tailnet.status().resolve("studio"), IP)
            self.assertEqual(run.call_args.args[0], ["cli", "status", "--json"])
            self.assertLessEqual(run.call_args.kwargs["timeout"], 2)

    def test_only_explicit_connect_opens_an_official_sign_in_url(self):
        with (mock.patch.object(tailnet, "executable", return_value="cli"),
              mock.patch.object(subprocess, "Popen") as start, mock.patch.object(tailnet.webbrowser, "open") as show):
            start.return_value.__enter__.return_value.stdout = io.BytesIO(
                b"https://untrusted.invalid/a/id\nhttps://login.tailscale.com.invalid/a/id\n"
                b"https://login.tailscale.com/a/example\nhttps://login.tailscale.com/a/second\n")
            tailnet.connect()
            self.assertEqual(start.call_args.args[0], ["cli", "up"])
            show.assert_called_once_with("https://login.tailscale.com/a/example")

    def test_path_check_reports_the_last_path_and_does_not_expose_endpoints(self):
        relay = b"pong from studio (100.72.6.10) via DERP(fra) in 125ms\n"
        direct = b"pong from studio (100.72.6.10) via 192.0.2.1:41641 in 14ms\n"
        with mock.patch.object(tailnet, "executable", return_value="cli"), mock.patch.object(subprocess, "run") as run:
            run.return_value.stdout = relay
            self.assertIn("Relayed", tailnet.path_check(IP))
            run.return_value.stdout = relay + direct
            result = tailnet.path_check(IP)
            self.assertIn("Direct", result)
            self.assertNotIn("192.0.2", result)
            run.reset_mock()
            tailnet.path_check("192.0.2.1")
            run.assert_not_called()

    def test_saved_settings_validation(self):
        base = dict(host="office.example", ssh_port=22, users=["anna"], password="example")
        for bad in ("-bad", "one two", "192.168.3.4", "100.128.0.1", "127.0.0.1", "../x"):
            with self.assertRaises(ValueError):
                app.Server.checked(dict(base, tailscale_host=bad))
        self.assertEqual(app.Server.checked(dict(base, tailscale_host=IP)).tailscale_host, IP)
        self.assertEqual(app.Server.checked(base).tailscale_host, "")

    def test_reject_invalid_ambiguous_advertisements(self):
        line = "VTM:tailscale " + IP
        self.assertEqual(tailnet.advertised(line + "\nVTM:done"), IP)
        for invalid in ("VTM:tailscale 127.0.0.1", "prefix" + line, line + "\nVTM:tailscale 100.72.6.11"):
            self.assertFalse(tailnet.advertised(invalid))


class Routing(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.settings = app.Settings(Path(tmp.name) / "settings.json")
        patch = mock.patch.multiple(app.SERVER, host="office.example", media_host="10.8.0.1", ssh_port=2201,
                                    tailscale_host="studio", rustdesk_id="example")
        patch.start()
        self.addCleanup(patch.stop)
        self.route = app.Route(mock.Mock())
        self.route.settings = self.settings
        self.route.use_rustdesk = True
        self.route.rustdesk = mock.Mock(ports=[])
        self.route.rustdesk.running.return_value = True
        self.route._through = mock.Mock(return_value=("127.0.0.1", 2222))
        self.call = (lambda: False, mock.Mock(), mock.Mock())
        self.session = app.Session(103, "plink", lambda: "pin", lambda: False, mock.Mock(), mock.Mock(),
                                   route=self.route)
        for name, obj, value in (("status", tailnet, tailnet.parse(INFO)), ("ssh_answer", app, "ssh")):
            patch = mock.patch.object(obj, name, return_value=value)
            setattr(self, name, patch.start())
            self.addCleanup(patch.stop)

    def test_prefer_tailnet_even_with_a_running_rustdesk_session_and_reuse_probe(self):
        for _ in range(4):
            self.assertEqual(self.route.address(self.session, *self.call), (IP, 22))
        self.assertTrue(self.session.tailscale)
        self.status.assert_called_once()
        self.ssh_answer.assert_called_once()
        self.route.rustdesk.running.assert_not_called()
        self.route._through.assert_not_called()
        self.ssh_answer.side_effect = ["closed", "ssh"]
        self.route.forget()
        self.assertEqual(self.route.address(self.session, *self.call), (IP, 2201))

    def test_rustdesk_only_after_failure_and_next_connection_can_recover(self):
        self.ssh_answer.return_value = "silent"
        self.assertEqual(self.route.address(self.session, *self.call), ("127.0.0.1", 2222))
        self.assertFalse(self.session.tailscale)
        self.ssh_answer.return_value = "ssh"
        self.route._tail_until = 0
        self.assertEqual(self.route.address(self.session, *self.call), (IP, 22))
        self.route._through.assert_called_once()
        self.status.return_value = tailnet.Status("NeedsLogin")
        self.route.forget()
        self.route.use_rustdesk = False
        self.assertEqual(self.route.address(self.session, *self.call), ("office.example", 2201))
        self.route._through.assert_called_once()

    def test_lost_ssh_before_login_can_switch_but_key_and_auth_errors_cannot(self):
        with mock.patch.object(app.system, "listening_ports", return_value={}):
            for reason in ("auth", "key_changed", "key_unknown", "crypto"):
                self.session._connect = mock.Mock(return_value=(app.Failure(reason, "error"), None, 0))
                self.assertEqual(self.session._attempt()[0].code, reason)
                self.session._connect.assert_called_once()
                self.route._through.assert_not_called()
            self.session._connect = mock.Mock(side_effect=[(app.Failure("timeout", "lost"), None, 0),
                                                          (app.Failure("dropped", "end"), None, 2)])
            self.assertEqual(self.session._attempt()[2], 2)
            self.route._through.assert_called_once()
            self.assertFalse(self.session.tailscale)

    def test_automatic_learning_is_bound_to_the_verified_server_and_survives_restart(self):
        win = app.TunnelManagerApp.__new__(app.TunnelManagerApp)
        win.settings, win.route = self.settings, self.route
        win.log = win.render = win._refresh_viewers = win._reconnect = mock.Mock()
        win.viewers_failed = False
        self.settings["user"] = "tester"
        self.settings["host_keys"] = {app.host_id(): "pin"}
        self.settings["server"] = {"host": app.SERVER.host, "password": "protected"}
        win._choose_tailnet("")
        key = win._presence_key()
        win._viewers_ready(("different", *key[1:]), {}, False, IP)
        self.assertFalse(self.route.remembered())
        win._viewers_ready(key, {}, False, IP)
        self.route.settings = app.Settings(self.settings.path)
        self.assertEqual(self.route.remembered(), IP)
        self.assertEqual(self.route.peer(tailnet.parse(INFO)), IP)
        self.route.settings["host_keys"] = {app.host_id(): "new"}
        self.assertFalse(self.route.remembered())
        win._choose_tailnet("other")
        self.assertEqual(self.settings["server"]["password"], "protected")
        self.assertEqual(app.Settings(self.settings.path)["server"]["tailscale_host"], "other")
        self.assertFalse(self.route.peer(tailnet.parse(INFO)))

    def test_viewer_uses_ssh_peer_for_media_even_with_legacy_video_override(self):
        captured = []
        def create(spec, *args, connected):
            captured.append(spec)
            return mock.Mock(run=connected)
        data = dict(settings=str(self.settings.path), disp=103, vnc_port=6003, compressed=True,
                    profile="normal", fit=True, user="tester", users=["tester"], name="Shared",
                    view_only=False, fullscreen=True, media_id="test-id", tailscale=True, host=IP)
        with (mock.patch.object(app.system, "prepare_process"), mock.patch.object(client_runtime, "prepare"),
              mock.patch.object(video_window, "VideoWindow", create)):
            for mode in ("wolf", "udp"):
                self.assertEqual(app.run_video(dict(data, transport=mode)), 0)
                self.assertEqual(captured[-1].media_host, IP)
                self.assertTrue(captured[-1].tailscale)
                self.assertIn("Tailscale UDP", client_runtime.status(self.settings.path, 103, "test-id"))
        self.assertEqual(client_runtime.routes("udp", True, True), ("legacy",))
        self.assertIn(repr(IP).encode(), udp_video._launch(False, "test", IP)[1].splitlines()[-1])
        with self.assertRaises(OSError):
            udp_video._launch(False, "test", "192.168.10.11")

    def test_wolf_uses_native_receiver_only_for_the_matching_address(self):
        opt = video_window.VideoOptions(103, 6003, "", user="tester", backend="wolf", media_host=IP, tailscale=True)
        self.assertTrue(wolf_control.bootstrap(opt, "f" * 12)[0].endswith(" " + IP))
        with (mock.patch.object(wolf_stream, "WolfControl") as ctrl,
              mock.patch.object(wolf_stream, "GameStream") as game,
              mock.patch.object(wolf_stream, "receiver", return_value="binary"),
              mock.patch.object(wolf_stream, "WolfStream") as stream,
              mock.patch.object(wolf_stream, "RelayedWolfStream") as relay):
            ctrl.return_value.connect.return_value = {"tailscale_ip": "100.72.6.11"}
            with self.assertRaisesRegex(OSError, "Tailscale"):
                wolf_stream.open_wolf(opt, IP, None, None)
            game.assert_not_called()
            profile = {"tailscale_ip": IP, "ssh_video": False}
            ctrl.return_value.connect.return_value = profile
            game.return_value.width, game.return_value.height = 800, 600
            stream.return_value.read_frame.return_value = mock.Mock(width=800, height=600)
            wolf_stream.open_wolf(opt, IP, None, None)
            game.assert_called_once_with(profile, IP, 103)
            relay.assert_not_called()
