"""Signing regression tests. No certificate or network access needed."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import make_installer as build


class SigningTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.exe = Path(folder.name) / "QA installer.exe"
        self.exe.write_bytes(b"sample")
        self.enterContext(patch.dict(os.environ, {"LINKEY_CERT_THUMBPRINT": "QA"}))
        self.enterContext(patch.object(build, "_find_signtool", return_value=Path("signtool")))

    def test_signed_size_and_verification(self):
        def run(args, check):
            self.assertTrue(check)
            self.assertEqual(args[-1], str(self.exe))
            if args[1] == "sign":
                self.assertEqual(args[2:-1], ["/sha1", "QA", "/fd", "sha256",
                                 "/tr", build.TIMESTAMP_URL, "/td", "sha256"])
                self.exe.write_bytes(b"sample+signature")
            else:
                self.assertEqual(args[1:-1], ["verify", "/pa", "/all", "/tw"])

        with patch.object(build.subprocess, "run", side_effect=run) as mock:
            self.assertEqual(build.finalize_installer(self.exe), 16)
            self.assertEqual([c.args[0][1] for c in mock.call_args_list], ["sign", "verify"])

    def test_untrusted_or_timestamp_warning_blocks_build(self):
        for code in (1, 2):
            with patch.object(build.subprocess, "run", side_effect=[
                None, subprocess.CalledProcessError(code, "verify")
            ]), self.assertRaises(subprocess.CalledProcessError):
                build.finalize_installer(self.exe)

    def test_unsigned_development_build(self):
        with patch.dict(os.environ, {"LINKEY_CERT_THUMBPRINT": ""}), patch.object(build.subprocess, "run") as run:
            self.assertEqual(build.finalize_installer(self.exe), 6)
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
