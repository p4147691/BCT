import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from modules.proxy import helper


def response(code=204, rc=0):
    return subprocess.CompletedProcess([], rc, stdout=f"{code}|1.234")


class ProxyHealthTests(unittest.TestCase):
    def test_first_success_uses_socks_and_stops(self):
        with patch.object(helper.subprocess, "run", return_value=response()) as run:
            self.assertEqual(helper.probe(), {"ok": True, "http": 204, "seconds": 1.234})
        run.assert_called_once()
        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index("--proxy") + 1], "socks5h://127.0.0.1:25344")
        self.assertEqual(argv[argv.index("--noproxy") + 1], "")
        self.assertNotIn("-L", argv)
        self.assertEqual(argv[-1], "https://www.gstatic.com/generate_204")

    def test_denied_or_unavailable_first_endpoint_uses_independent_check(self):
        for first in (response(403), response(503), subprocess.TimeoutExpired("curl", 11),
                      subprocess.CompletedProcess([], 0, stdout="bad"), OSError()):
            with self.subTest(first=first), patch.object(
                helper.subprocess, "run", side_effect=[first, response()]
            ) as run:
                self.assertTrue(helper.probe()["ok"])
                self.assertEqual(run.call_args.args[0][-1], "https://cp.cloudflare.com/generate_204")

    def test_no_false_success(self):
        for failure in (response(200), response(302), response(403), response(204, 28),
                        response(0, 7), subprocess.TimeoutExpired("curl", 11)):
            with self.subTest(failure=failure), patch.object(
                helper.subprocess, "run", side_effect=[failure, failure]
            ) as run:
                self.assertFalse(helper.probe()["ok"])
                self.assertEqual(run.call_count, 2)

    def test_import_and_rollback_with_dummy_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            active = root / "current.conf"
            new = root / "new.conf"
            active.write_bytes(b"previous")
            new.write_bytes(b"dummy" * 30)
            with (patch.multiple(helper, PRIVATE=root, ACTIVE=active, INCOMING=root / "in.conf"),
                  patch.object(helper, "public_config_summary", return_value={}),
                  patch.object(helper, "start_proxy"), patch.object(helper, "stop_proxy"),
                  patch.object(helper, "_last", {}), patch.object(helper.subprocess, "run",
                  side_effect=[response(0, 7), response(503), response(403), response()])):
                with self.assertRaisesRegex(RuntimeError, "PROXY_PROBE_FAILED"):
                    helper.import_config(new)
                self.assertEqual(active.read_bytes(), b"previous")
                self.assertTrue(new.exists())
                self.assertTrue(helper.import_config(new)["ok"])
                self.assertEqual(active.read_bytes(), b"dummy" * 30)
                self.assertFalse(new.exists())
