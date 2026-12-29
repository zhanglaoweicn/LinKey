import hashlib
import json
import subprocess
from unittest.mock import patch
import pytest
from scripts.publish_release import verify_release_dir, verify_windows_signatures


def test_candidate_integrity(tmp_path):
    import zipfile
    from scripts.make_installer import build_runtime_zip
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "lib.dll").write_bytes(b"synthetic")
    layer = build_runtime_zip(runtime, tmp_path / "LinKey-runtime.zip")
    with zipfile.ZipFile(tmp_path / "LinKey-app.zip", "w") as archive:
        archive.writestr("base.json", json.dumps({"layer":layer}))
    meta = {"version": "1", "layer": layer, "sha256": {}}
    for name, field in [("Setup.exe","full"), ("Update.exe","update"),
                        ("runtime.zip","base"), ("app.zip","app")]:
        path = tmp_path / ("LinKey-" + name)
        if not path.exists():
            path.write_bytes(b"a" * (4096 if field == "full" else 1))
        data = path.read_bytes()
        meta[field + "_size"] = len(data)
        meta["sha256"][path.name] = hashlib.sha256(data).hexdigest()
    (tmp_path / "layers.json").write_text(json.dumps(meta))
    verify_release_dir(tmp_path, "1")
    with pytest.raises(SystemExit):
        verify_release_dir(tmp_path, "2")
    (tmp_path / "layers.json").write_text(json.dumps(dict(meta, layer="stale")))
    with pytest.raises(SystemExit, match="层号"):
        verify_release_dir(tmp_path, "1")
    (tmp_path / "layers.json").write_text(json.dumps(meta))
    path.write_bytes(b"b" * path.stat().st_size)
    with pytest.raises(SystemExit, match="SHA256"):
        verify_release_dir(tmp_path, "1")


def test_signature_failure_stops_publish(tmp_path):
    with patch("subprocess.run", side_effect=subprocess.CalledProcessError(1, "powershell")) as run:
        with pytest.raises(subprocess.CalledProcessError):
            verify_windows_signatures(tmp_path)
        assert run.call_args.kwargs["check"]


def test_safe_recovery(tmp_path):
    import zipfile
    from scripts.restore_learning import restore
    dst = tmp_path / "restored"
    for rel in ["../bad.json", "mistakes/CON.png", "mistakes/mistakes.json"]:
        src = tmp_path / "backup.zip"
        with zipfile.ZipFile(src, "w") as z:
            z.writestr("LinKey-backup/manifest.json", json.dumps(dict(app="LinKey", format=2, files=1)))
            z.writestr("LinKey-backup/"+rel, b'{"mistakes":[]}')
        if rel.startswith("mistakes/mistakes"):
            assert restore(src, dst) == 1
            assert (dst / rel).read_bytes() == b'{"mistakes":[]}'
            with pytest.raises(FileExistsError):
                restore(src, dst)
        else:
            with pytest.raises(ValueError):
                restore(src, dst)
            assert not dst.exists()
