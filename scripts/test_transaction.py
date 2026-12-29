"""Content identity and crash recovery without touching an installed application."""
from pathlib import Path
import json
import os
import subprocess
import tempfile
import unittest
import zipfile

import make_installer as mi


class LayerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "runtime"
        self.src.mkdir()
        self.file = self.src / "lib.dll"
        self.file.write_bytes(b"abc")
        self.zip = self.root / "runtime.zip"

    def test_equal_size_edit(self):
        before = mi.base_fingerprint(self.src)
        self.file.write_bytes(b"xyz")
        self.assertNotEqual(before, mi.base_fingerprint(self.src))

    def test_stable_rebuild_and_business_only(self):
        layer = mi.build_runtime_zip(self.src, self.zip)
        original = self.zip.read_bytes()
        (self.src / "web").mkdir()
        (self.src / "web/server.js").write_bytes(b"updated")
        (self.src / "base.json").write_text('{"layer":"stale"}')
        self.assertEqual(layer, mi._resolve_layer(self.src, self.zip))
        self.assertEqual(layer, mi.build_runtime_zip(self.src, self.zip))
        self.assertEqual(original, self.zip.read_bytes())

    def test_reject_tamper_and_layer_alias(self):
        layer = mi.base_fingerprint(self.src)
        for claim in (layer, mi.LEGACY_LAYER):
            with zipfile.ZipFile(self.zip, "w") as archive:
                archive.writestr("lib.dll", b"xyz")
                archive.writestr("base.json", json.dumps({"layer":claim}))
            with self.assertRaises(ValueError):
                mi.verify_base_archive(self.zip)

    def test_windows_aliases_and_links(self):
        for name in ("NUL.txt", "a./file", "dir /test", "foo:bar", "link"):
            with self.subTest(name=name):
                info = zipfile.ZipInfo(name)
                if name == "link":
                    info.external_attr = 0o120777 << 16
                with zipfile.ZipFile(self.zip, "w") as archive:
                    archive.writestr(info, "abc")
                with self.assertRaisesRegex(ValueError, "Invalid base entry"):
                    mi.verify_base_archive(self.zip)

    def test_zip_collisions(self):
        with zipfile.ZipFile(self.zip, "w") as archive:
            archive.writestr("a", "1")
            archive.writestr("A", "2")
        with self.assertRaises(ValueError):
            mi.verify_base_archive(self.zip)


@unittest.skipUnless(os.name == "nt", "Windows installer")
class RecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.exe = Path(tmp.name) / "txn.exe"
        compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
        source = Path(__file__).parent / "installer/InstallTransaction.cs"
        subprocess.run([compiler, "/nologo", f"/out:{cls.exe}", source], check=True)

    def invoke(self, mode, *args, fail=False):
        result = subprocess.run([self.exe, mode, self.root, *args], capture_output=True)
        self.assertEqual(result.returncode != 0, fail, result.stderr)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="升级 测试 ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.tx = self.root / ".lk-txn"
        self.stage = self.tx / "new"
        self.old = self.tx / "old"
        self.layer = "abcdef012345"
        self.invoke("begin")
        for home,value in [(self.root,"before"), (self.stage,"after")]:
            for n in ["runtime/python/python.exe", "runtime/web/server.js",
                      "runtime/python/Lib/site-packages/deeptutor/__init__.py",
                      "runtime/ffmpeg/ffmpeg.exe", "runtime/ffmpeg/ffprobe.exe",
                      "runtime/framehost/LinKeyFrameHost.exe", "runtime/node/node.exe",
                      "runtime/remotion/node_modules/esbuild/package.json",
                      "licenses/THIRD-PARTY-NOTICES.md", "knowledge/index.json",
                      "README.txt", "WebView2Loader.dll", "LinKey.exe", "Uninstall LinKey.exe"]:
                p = home / n
                p.parent.mkdir(exist_ok=True,parents=True)
                p.write_text(value)
            (home/"runtime/base.json").write_text(json.dumps({"layer":self.layer}))
        self.note = self.root / "student.txt"
        self.note.write_text("keep")

    def restored(self):
        self.invoke("recover")
        self.assertEqual((self.root/"runtime/python/python.exe").read_text(),"before")
        self.assertEqual((self.root/"runtime/web/server.js").read_text(),"before")
        self.assertEqual(self.note.read_text(),"keep")
        self.assertFalse(self.tx.exists())

    def test_interrupted_extraction(self):
        (self.stage/"linkey-runtime.tmp.zip").write_bytes(b"partial")
        self.invoke("verify","0"*64,fail=True)
        self.restored()

    def test_power_loss_after_backup(self):
        self.old.mkdir()
        (self.tx/"switch-base").touch()
        (self.root/"runtime").rename(self.old/"runtime")
        self.restored()

    def test_power_loss_after_switch(self):
        self.old.mkdir()
        (self.tx/"switch-base").touch()
        (self.root/"runtime").rename(self.old/"runtime")
        (self.stage/"runtime").rename(self.root/"runtime")
        self.restored()

    def test_interrupted_recovery(self):
        self.old.mkdir()
        (self.tx/"switch-base").touch()
        (self.root/"runtime").rename(self.old/"runtime")
        (self.stage/"runtime").rename(self.root/"runtime")
        (self.root/"runtime").rename(self.stage/"runtime")
        self.restored()

    def test_committed_cleanup(self):
        self.old.mkdir()
        (self.tx/"switch-base").touch()
        (self.root/"runtime").rename(self.old/"runtime")
        (self.stage/"runtime").rename(self.root/"runtime")
        (self.tx/"done").touch()
        self.invoke("recover")
        self.assertEqual((self.root/"runtime/python/python.exe").read_text(),"after")

    def test_locked_file_rollback(self):
        with (self.root/"README.txt").open("rb"):
            self.invoke("base",self.layer,fail=True)
        self.restored()

    def test_missing_component(self):
        (self.stage/"runtime/ffmpeg/ffprobe.exe").unlink()
        self.invoke("base",self.layer,fail=True)
        self.restored()

    def test_same_layer(self):
        self.invoke("app",self.layer)
        self.assertEqual((self.root/"runtime/python/python.exe").read_text(),"before")
        self.assertEqual((self.root/"runtime/web/server.js").read_text(),"after")
        self.assertFalse(self.tx.exists())

    def test_empty_module_marker(self):
        (self.stage/"runtime/python/Lib/site-packages/deeptutor/__init__.py").write_bytes(b"")
        self.invoke("app",self.layer)

    def test_empty_executable(self):
        (self.stage/"runtime/python/python.exe").write_bytes(b"")
        self.invoke("base",self.layer,fail=True)
        self.restored()

    def test_incomplete_journal_does_not_remove_live_tree(self):
        (self.tx/"switch-base").touch()
        (self.stage/"runtime").rename(self.stage/"something-else")
        self.invoke("recover",fail=True)
        self.assertEqual((self.root/"runtime/python/python.exe").read_text(),"before")

    def test_wrong_layer(self):
        self.invoke("app","012345abcdef",fail=True)
        self.restored()

    def test_foreign_directory(self):
        (self.tx/"LinKey-install-v1").unlink()
        self.invoke("recover",fail=True)
        self.assertTrue(self.stage.exists())


if __name__ == "__main__":
    unittest.main()
