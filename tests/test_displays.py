"""Display features without a desktop, network access or a GPU."""
import io
import queue
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from test_tunnel import app
from video_window import VideoOptions, VideoWindow, video_script

presence = app.presence


class Viewers(unittest.TestCase):
    def test_multiple_users_sorted_and_deduplicated_by_display(self):
        output = ("VTM:user 104 zed\nVTM:user 101 removed\nVTM:user 104 bob\nVTM:user 104 zed\n"
                  "VTM:user 102 bob\nVTM:user 105 rejected value\nVTM:done\n")
        self.assertEqual(presence.parse(output, app.DISPLAYS),
                         {102: ("bob",), 103: (), 104: ("bob", "zed"), 105: ()})
        with self.assertRaises(ValueError):
            presence.parse(output.split("VTM:done")[0], app.DISPLAYS)

    @unittest.skipUnless(sys.platform == "linux", "The server runs Linux")
    def test_real_remote_script_on_ipv4_and_ipv6_snapshots(self):
        def row(peer, uid, state="01"):
            return f"1: 0100007F:CCDD {peer} {state} 0:0 00:0 0 {uid} 0 123\n"

        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            (folder / "tcp").write_text(row("0100007F:1772", 0) * 2 + row("0100007F:1772", 1)
                + row("0100007F:1771", 1) + row("0100007F:1773", 1, "0A")
                + row("0100007F:1773", 2, "06") + row("0100000A:1773", 1))
            (folder / "tcp6").write_text(row("00000000000000000000000001000000:1774", 1)
                                         + row("0000000000000000FFFF00000100007F:1775", 0))
            script = presence.script({d: app.port_for(d) for d in app.DISPLAYS})
            script = 'id() { echo "user-$2"; }\n' + script.replace("/proc/net/", "./")
            result = subprocess.run(["sh", "-c", script], cwd=folder, capture_output=True, check=True, text=True)
            self.assertEqual(presence.parse(result.stdout, app.DISPLAYS),
                             {102: ("user-0", "user-1"), 103: (), 104: ("user-1",), 105: ("user-0",)})

    def test_five_second_checks_do_not_overlap(self):
        win = app.TunnelManagerApp.__new__(app.TunnelManagerApp)
        win.master = mock.Mock()
        win.timers = {}
        win.closing = win.checking_viewers = False
        win.refused_viewer_key = None
        win._presence_key = mock.Mock(return_value=("host", "tester", "pinned"))
        win.settings = mock.Mock()
        win.status = {102: app.Status(app.OPEN)}
        win.sessions = {102: SimpleNamespace(plink="plink", endpoint=("127.0.0.1", 46001))}
        win.render = mock.Mock()
        with mock.patch.object(app.threading, "Thread") as thread:
            win._repeat("viewers", win.VIEWERS_MS, win._refresh_viewers)
            for tick in range(3):
                delay, callback = win.master.after.call_args.args
                self.assertEqual(delay, 5000)
                callback()
                if tick == 1:  # The first response arrives after the second tick.
                    thread.return_value.start.assert_called_once()
                    win._viewers_ready(win._presence_key(), {102: ("tester",)}, False)
            self.assertEqual(thread.return_value.start.call_count, 2)

    def test_pinned_ssh_probe_uses_active_rustdesk_route(self):
        win = app.TunnelManagerApp.__new__(app.TunnelManagerApp)
        win.settings = app.Settings(Path("unused-test-settings.json"))
        win.settings.data.update(user="tester", host_keys={app.host_id(): "pinned"})
        win.refused_viewer_key = None
        win.closing = win.checking_viewers = win.viewers_failed = False
        win.status = {102: app.Status(app.OPEN)}
        win.sessions = {102: SimpleNamespace(plink="plink", endpoint=("127.0.0.1", 46001))}
        win.events = queue.Queue()
        win.job = mock.Mock()
        win.render = mock.Mock()
        with mock.patch.object(app.system, "file_version", return_value=(0, 85)), \
                mock.patch.object(app.system, "prepare_putty_session", return_value=False), \
                mock.patch.object(app.subprocess, "Popen") as popen:
            proc = popen.return_value.__enter__.return_value
            proc.communicate.return_value = b"VTM:user 102 alex\nVTM:done\n", None
            proc.returncode = 0
            win._refresh_viewers()
            win.viewer_thread.join(2)
            cmd = popen.call_args.args[0]
            self.assertIn("46001", cmd)
            self.assertIn("tester@127.0.0.1", cmd)
            self.assertIn("pinned", cmd)
            self.assertNotIn(app.SERVER.password, " ".join(cmd))
            self.assertFalse(Path(cmd[cmd.index("-pwfile") + 1]).exists())
            _, event, payload = win.events.get_nowait()
            self.assertEqual(event, "viewers")
            win._viewers_ready(*payload)
            self.assertEqual(win.viewers[102], ("alex",))
            win.log = mock.Mock()
            proc.communicate.return_value = b"", b"Access denied"
            proc.returncode = 1
            win._refresh_viewers()
            win.viewer_thread.join(2)
            win._viewers_ready(*win.events.get_nowait()[2])
            self.assertEqual(win.refused_viewer_key, win._presence_key())
            win._refresh_viewers()
            win.refused_viewer_key = None
            win.settings.data["host_keys"] = {}
            win._refresh_viewers()
            self.assertIsNone(win.viewers)
            self.assertEqual(popen.call_count, 2)

    def test_rustdesk_only_sets_aside_the_four_managed_ports(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.object(app, "RUSTDESK_DIR", Path(home)), \
                mock.patch.object(app.SERVER, "rustdesk_id", "123456789"), \
                mock.patch.object(app.system, "listening_ports", return_value={}):
            rd = app.RustDesk(mock.Mock())
            path = rd._peer_file()
            path.parent.mkdir(parents=True)
            original = [(p, "localhost", p) for p in (2222, 6001, 6002, 6003, 6004, 6005)]
            path.write_text(app.write_forwards("", original))
            rd._prepare()
            temporary = app.read_forwards(path.read_text())[0]
            self.assertEqual([f for f in temporary if f[0] not in rd.PORTS], original[:2])
            self.assertEqual([f[1:] for f in temporary if f[0] in rd.PORTS], list(app.SERVER.targets()))
            rd._put_back()
            restored = app.read_forwards(path.read_text())[0]
            self.assertCountEqual([f for f in restored if f[0] not in rd.PORTS], original)

    def test_cursor_switch_applies_to_both_types_of_screen(self):
        win = app.TunnelManagerApp.__new__(app.TunnelManagerApp)
        win.screens = {102: SimpleNamespace(compressed=True), 103: SimpleNamespace(compressed=False)}
        win._screen = win.screens.get
        win._save = mock.Mock()
        win.cursor_var = mock.Mock()
        win.cursor_var.get.return_value = True
        win._reopen = mock.Mock()
        for tightvnc in (True, False):
            with mock.patch.object(app, "TIGHTVNC", tightvnc), \
                    mock.patch.object(app, "video_libraries_missing", return_value=False):
                win._cursor_changed()
                win._save.assert_called_with("show_remote_cursor", True)
                self.assertEqual(list(win._reopen.call_args.args[0]), [102, 103])
                self.assertTrue(app.builtin_viewer({"show_remote_cursor": True}, False))
                self.assertEqual(app.builtin_viewer({"show_remote_cursor": False, "independent_pointers": False}, False), not tightvnc)


class Compression(unittest.TestCase):
    def test_encoders_and_two_cursor_modes(self):
        for on in (True, False):
            opts = VideoOptions(102, 6002, "", show_remote_cursor=on)
            script = video_script(opts, 6002, 1280, 720)
            for value in ("hevc_nvenc", "hevc_vaapi", "libx265", "-f hevc pipe:1",
                          "VTM:nohevc", f"-draw_mouse {int(on)}", "-bf 0"):
                self.assertIn(value, script)
            if sys.platform == "linux":
                subprocess.run(["sh", "-n", "-c", script], check=True)

    @unittest.skipIf(app.video_libraries_missing(), "PyAV and pygame-ce required")
    def test_fragmented_hevc_and_end_of_stream(self):
        import av
        encoder = av.CodecContext.create("libx265", "w")
        encoder.width, encoder.height, encoder.pix_fmt = 320, 180, "yuv420p"
        encoder.options = {"preset": "ultrafast", "tune": "zerolatency",
                           "x265-params": "pools=2:log-level=error"}
        frame = av.VideoFrame(320, 180, "yuv420p")
        for plane in frame.planes:
            plane.update(bytes([128]) * plane.buffer_size)
        data = bytearray()
        for i in range(8):
            frame.pts = i
            for packet in encoder.encode(frame):
                data.extend(packet)
        for packet in encoder.encode(None):
            data.extend(packet)

        class TinyChunks(io.BytesIO):
            def read1(self, size):
                return self.read(17)
        win = VideoWindow(VideoOptions(102, 6002, ""), 6002, None)
        win.stream = SimpleNamespace(stdout=TinyChunks(data))
        win.read_video()
        self.assertFalse(win.notes)
        self.assertEqual((win.frames, win.bytes), (8, len(data)))
        self.assertEqual((win.frame.width, win.frame.height), (320, 180))
