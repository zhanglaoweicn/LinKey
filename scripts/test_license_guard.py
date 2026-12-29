from pathlib import Path
import shutil

import pytest

if __package__:
    from . import license_guard as guard
else:
    import license_guard as guard


@pytest.fixture
def notices(tmp_path):
    (tmp_path / "redistribution").mkdir()
    for name in guard.DIGESTS:
        shutil.copyfile(Path(__file__).parent / "license_texts" / name, tmp_path / name)
    for name in ("NOTICE-upstream.md", "LICENSE-CPython-PSF.txt", "LICENSE-Apache-2.0.txt",
                 "redistribution/MEDIA.md"):
        (tmp_path / name).write_text("fixture " * 20)
    (tmp_path / "THIRD-PARTY-NOTICES.md").write_text(
        f"LinKey 1.0.0 {guard.NODE} Remotion 内置媒体工具 " + "fixture " * 20, encoding="utf-8")
    return tmp_path


def test_current_and_stale(notices):
    guard.verify(notices, "1.0.0")
    with pytest.raises(SystemExit):
        guard.verify(notices, "0.3.26")


@pytest.mark.parametrize("name", list(guard.DIGESTS) + ["redistribution/MEDIA.md"])
def test_missing_or_corrupt(notices, name):
    (notices / name).write_bytes(b"download failed")
    with pytest.raises(SystemExit):
        guard.verify(notices, "1.0.0")


def test_redistribution_archive(tmp_path):
    import zipfile
    output = guard.build_notices(tmp_path, "0.3.105")
    original = output.read_bytes()
    with zipfile.ZipFile(output) as archive:
        assert archive.read("WebView2-LICENSE.txt").startswith(b"Copyright")
        assert "WebView2-NOTICE.txt" in archive.namelist()
        assert "BSD-2-Clause-terms.txt" in archive.namelist()
    assert guard.build_notices(tmp_path, "0.3.105").read_bytes() == original
    with pytest.raises(SystemExit):
        guard.build_notices(tmp_path, "0.3.106")
    assert output.read_bytes() == original


def test_reject_modified_notice(tmp_path, monkeypatch):
    folder = tmp_path / "redistribution"
    shutil.copytree(Path(guard.__file__).with_name("redistribution"), folder)
    (folder / "WebView2-LICENSE.txt").write_bytes(b"modified")
    monkeypatch.setattr(guard, "__file__", str(tmp_path / "license_guard.py"))
    with pytest.raises(SystemExit):
        guard.build_notices(tmp_path, "0.3.105")


def test_sdk_identity():
    guard.verify_loader((Path(__file__).parents[1] / "src-tauri/WebView2Loader.dll").read_bytes())
    with pytest.raises(SystemExit):
        guard.verify_loader(b"wrong sdk")

@pytest.mark.parametrize("bad", ["ffmpeg/ffprobe.exe", "remotion/node_modules/react/index.js",
                                 "web/node_modules/@remotion/player/index.js",
                                 "cv2/opencv_videoio_ffmpeg510_64.dll"])
def test_media_allowlist(tmp_path, bad, monkeypatch):
    import json
    monkeypatch.setattr(guard, "redistribution_files", lambda version: {
        "MEDIA-SHA256.json": json.dumps({"LinKey-app.zip": {}, "LinKey-runtime.zip": {}})
    })
    import zipfile
    for layer in ("LinKey-app.zip", "LinKey-runtime.zip"):
        with zipfile.ZipFile(tmp_path / layer, "w") as archive:
            archive.writestr("deeptutor/video_lesson/remotion/build.mjs", "")
    guard.verify_media_boundary(tmp_path)
    with zipfile.ZipFile(tmp_path / "LinKey-runtime.zip", "a") as archive:
        archive.writestr(bad, b"")
    with pytest.raises(SystemExit):
        guard.verify_media_boundary(tmp_path)


def test_unapproved_provider_icon(tmp_path):
    import json
    import zipfile
    prefix = "web/public/provider-icons/"
    path = tmp_path / "LinKey-app.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(prefix + "sources.json", json.dumps({"assets": {}}))
        archive.writestr(prefix + next(iter(guard.LABELS)), b"unreviewed")
    with pytest.raises(SystemExit):
        guard.verify_labels(path)
