"""Legacy media cleanup tests. No third-party runtime is shipped as a fixture."""
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import make_installer as installer

HERE = Path(__file__).parent / "installer"


class InstallerTests(unittest.TestCase):
    def test_post_commit_and_manifest(self):
        template = (HERE / "linkey-installer.nsi").read_text(encoding="utf-8")
        self.assertEqual(template.count('nsExec::ExecToLog \'"$PLUGINSDIR\\LinKeyLegacyMedia.exe"'), 1)
        self.assertLess(template.index("app_ok:"), template.index('"$PLUGINSDIR\\LinKeyLegacyMedia.exe"'))
        rows = (HERE / "legacy-media.sha256").read_text().splitlines()
        paths = {row[66:] for row in rows}
        self.assertEqual(len(paths), 575)
        for path in paths:
            self.assertTrue(path.startswith(("remotion/", "@remotion/player/")))
            self.assertFalse(any(c in path for c in ("..", ":", "\\")))


@unittest.skipUnless(os.name == "nt", "Windows installer")
class CleanupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        build = Path(tmp.name)
        installer.build_legacy_cleanup(build)
        # Reuse actual paths with synthetic content, compiled only into this test binary.
        manifest = build / "test.sha256"
        digest = hashlib.sha256(b"factory").hexdigest()
        manifest.write_text("".join(digest + row[64:] + "\n" for row in
                            (HERE / "legacy-media.sha256").read_text().splitlines()))
        cls.exe = build / "TestOnly.exe"
        compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
        subprocess.run([compiler, "/nologo", f"/resource:{manifest},legacy", f"/out:{cls.exe}",
                        HERE / "LegacyMedia.cs"], check=True)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="LinKey 升级 ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.mods = self.root / "runtime/remotion/node_modules"
        self.package = self.mods / "remotion"
        self.marker = self.package / "package.json"
        self.note = self.root / "student-note.txt"
        self.license = self.package / "LICENSE.md"
        self.compiler = self.mods / "esbuild/package.json"
        for path in (self.root / "LinKey.exe", self.root / "runtime/framehost/LinKeyFrameHost.exe",
                     self.compiler, self.marker, self.license, self.note,
                     self.mods / "@remotion/player/package.json"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"factory")

    def invoke(self, expected):
        p = subprocess.run([self.exe, self.root], capture_output=True)
        self.assertEqual(p.returncode, expected, p.stdout + p.stderr)
        self.assertEqual(self.compiler.read_bytes(), b"factory")
        self.assertEqual(self.note.read_bytes(), b"factory")

    def test_retry_and_idempotence(self):
        with self.license.open("rb"):
            self.invoke(1)
            self.assertTrue(self.marker.exists())
        self.invoke(0)
        self.invoke(0)
        self.assertFalse(self.package.exists())
        self.assertFalse((self.mods / "@remotion/player").exists())

    def test_unknown_version(self):
        self.marker.write_bytes(b"new-version")
        self.invoke(1)
        self.assertTrue(self.license.exists())

    def test_local_changes_and_extra_files(self):
        self.license.write_bytes(b"custom")
        extra = self.package / "notes"
        extra.write_bytes(b"user")
        self.invoke(1)
        self.assertEqual(extra.read_bytes(), b"user")
        self.assertEqual(self.license.read_bytes(), b"custom")

    def test_missing_installation(self):
        (self.root / "LinKey.exe").unlink()
        self.invoke(2)
        self.assertTrue(self.license.exists())

    def test_junction(self):
        import _winapi
        outside = self.root / "outside"
        self.package.rename(outside)
        _winapi.CreateJunction(str(outside), str(self.package))
        self.invoke(1)
        self.assertEqual((outside / "LICENSE.md").read_bytes(), b"factory")


if __name__ == "__main__":
    unittest.main()
