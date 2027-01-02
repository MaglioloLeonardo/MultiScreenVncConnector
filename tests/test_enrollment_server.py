"""The broker never uses a live Tailscale account in tests."""
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest import mock
from urllib.parse import parse_qs

if sys.platform == "linux":
    from server import enrollment as service


@unittest.skipUnless(sys.platform == "linux", "The registration broker runs on Linux")
class Broker(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        accounts = Path(self.root.name)
        (accounts / "tester").mkdir()
        for patch in (mock.patch.object(service, "WOLF", accounts),
                      mock.patch.object(service.pwd, "getpwuid", return_value=mock.Mock(pw_name="tester")),
                      mock.patch.object(service, "address", return_value="100.72.6.10")):
            patch.start()
            self.addCleanup(patch.stop)
        self.config = dict(users={"tester": 1250}, id="client-example", secret="test-value")
        self.request = mock.MagicMock()
        self.request.getsockopt.return_value = struct.pack("3i", 2222, 1250, 1000)
        self.read = self.request.makefile.return_value.__enter__.return_value.readline
        self.read.return_value = service.REQUEST
        self.key = "tskey-auth-" + "x" * 20

    def test_uid_check_and_probe_never_mint_or_return_credentials(self):
        with mock.patch.object(service, "post") as api:
            for uid in (0, 1251):
                self.request.getsockopt.return_value = struct.pack("3i", 2222, uid, 1000)
                with self.assertRaisesRegex(service.RegistrationError, "denied"):
                    service.handle(self.request, self.config, {})
            self.request.getsockopt.return_value = struct.pack("3i", 2222, 1250, 1000)
            self.read.return_value = service.PROBE
            self.assertEqual(service.handle(self.request, self.config, {}), b"VTM:ready 100.72.6.10\n")
            self.read.return_value = b"VTM:enroll other-user tag:admin\n"
            with self.assertRaisesRegex(service.RegistrationError, "request"):
                service.handle(self.request, self.config, {})
            (service.WOLF / "tester").rmdir()
            with self.assertRaisesRegex(service.RegistrationError, "denied"):
                service.handle(self.request, self.config, {})
            api.assert_not_called()

    def test_token_scopes_fixed_capabilities_no_credential_leak_and_rate_limit(self):
        last = {}
        with mock.patch.object(service, "post", side_effect=[{"access_token": "temporary-test-token"},
                                                            {"key": self.key}]) as api:
            data = service.handle(self.request, self.config, last)
            self.assertEqual(data, ("VTM:enrolled 100.72.6.10 " + self.key + "\n").encode())
            with self.assertRaisesRegex(service.RegistrationError, "wait"):
                service.handle(self.request, self.config, last)
        oauth, auth = api.call_args_list
        self.assertEqual(oauth.args[0], "oauth/token")
        self.assertEqual(parse_qs(oauth.args[1]), dict(grant_type=["client_credentials"], scope=["auth_keys"],
                                                       tags=["tag:vtm-client"], client_id=[self.config["id"]],
                                                       client_secret=[self.config["secret"]]))
        self.assertEqual(auth.args[0], "tailnet/-/keys")
        self.assertEqual(auth.args[2], "temporary-test-token")
        settings = json.loads(auth.args[1])
        self.assertEqual(settings["expirySeconds"], 600)
        self.assertEqual(settings["capabilities"]["devices"]["create"],
                         dict(reusable=False, ephemeral=False, preauthorized=False, tags=["tag:vtm-client"]))

    def test_redirect_malformed_and_oversized_errors_are_private(self):
        with mock.patch.object(service.http.client, "HTTPSConnection") as start:
            conn = start.return_value
            reply = conn.getresponse.return_value
            for status, body in ((307, b"secret"), (401, b"secret"), (200, b"not-json"), (200, b"x"*65537)):
                reply.status = status
                reply.read.return_value = body
                with self.assertRaises(service.RegistrationError) as error:
                    service.post("oauth/token", "secret")
                self.assertNotIn("secret", str(error.exception))
                self.assertEqual(start.call_args.args[0], "api.tailscale.com")
            self.assertEqual(conn.request.call_count, 4)
            self.assertEqual(conn.close.call_count, 4)
        with mock.patch.object(service, "post", side_effect=[{"access_token": "temporary-test-token"},
                                                            {"key": "other-data"}]):
            with self.assertRaisesRegex(service.RegistrationError, "response"):
                service.issue(self.config)

    def test_units_do_not_publish_a_network_port_or_run_as_root(self):
        self.assertIn("DynamicUser=yes", service.SERVICE)
        self.assertIn("LoadCredential=oauth.json:", service.SERVICE)
        self.assertIn("NoNewPrivileges=yes", service.SERVICE)
        self.assertIn("ListenStream=/run/vtm-enroll.sock", service.LISTENER)
        self.assertNotIn("tcp:", service.LISTENER)
