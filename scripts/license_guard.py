"""Offline license integrity checks for both NSIS packages."""
import hashlib
import json
import zipfile
from pathlib import Path
import shutil
import subprocess
import tempfile

NODE = "v22.23.5"
DIGESTS = {
    "LICENSE-AGPL-3.0.txt": "0d96a4ff68ad6d4b6f1f30f713b18d5184912ba8dd389f86aa7710db079abcb0",
    "LICENSE-Node.js-MIT.txt": "c738ae413cf561f174e34f6961f8ca458aae2369a73640dda6234c629b98bcc4"
}


def verify(directory: Path, version: str) -> None:
    for name, digest in DIGESTS.items():
        path = directory / name
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise SystemExit(f"许可原文缺失或不匹配 {name}")
    for name in ("NOTICE-upstream.md", "LICENSE-CPython-PSF.txt", "LICENSE-Apache-2.0.txt",
                 "THIRD-PARTY-NOTICES.md", "redistribution/MEDIA.md"):
        path = directory / name
        if not path.is_file() or path.stat().st_size < 100:
            raise SystemExit(f"许可声明不完整 {name}")
    text = (directory / "THIRD-PARTY-NOTICES.md").read_text(encoding="utf-8")
    if (f"LinKey {version} " not in text or NODE not in text or "抓取失败" in text
            or "Remotion" not in text or "内置媒体工具" not in text):
        raise SystemExit("第三方声明与当前发行版本不匹配")


def verify_installers(folder: Path, version: str) -> None:
    verify_media_boundary(folder)
    verify_labels(folder / "LinKey-app.zip")
    tool = shutil.which("7z") or next((p for p in (Path("D:/7-Zip/7z.exe"),
        Path("C:/Program Files/7-Zip/7z.exe")) if p.is_file()), None)
    if not tool:
        raise SystemExit("需要 7-Zip 核对安装包许可")
    for exe in ("LinKey-Setup.exe", "LinKey-Update.exe"):
        with tempfile.TemporaryDirectory() as temp:
            subprocess.run([tool, "x", folder / exe, "runtime/.lk-new/licenses/*",
                            "-o" + temp, "-y", "-bd"], check=True, stdout=subprocess.DEVNULL)
            directory = Path(temp) / "runtime/.lk-new/licenses"
            verify(directory, version)
            for name, expected in redistribution_files(version).items():
                if (directory / "redistribution" / name).read_bytes() != expected:
                    raise SystemExit(f"内嵌补充许可不匹配 {name}")
            for base in ("runtime/.lk-new", "$PLUGINSDIR"):
                loader = subprocess.check_output(
                    [tool, "e", "-so", folder / exe, base + "/WebView2Loader.dll"]
                )
                verify_loader(loader)


def redistribution_files(version: str) -> dict[str, bytes]:
    """Validated offline notices shared by portable, source and release builds."""
    directory = Path(__file__).with_name("redistribution")
    manifest = (directory / "SHA256.json").read_bytes()
    if version != "0.3.106" or hashlib.sha256(manifest).hexdigest() != (
        "81ebf1e216bc8f8a612f9d416fafaf9b6940dbf5a1457a73c6e8b5ec7480795b"
    ):
        raise SystemExit("发行版本或版权材料已变化，需要复核")
    result = {"SHA256.json": manifest}
    for name, digest in json.loads(manifest).items():
        content = (directory / name).read_bytes()
        if hashlib.sha256(content).hexdigest() != digest:
            raise SystemExit(f"版权材料校验失败 {name}")
        result[name] = content
    return result


def build_notices(folder: Path, version: str) -> Path:
    files = redistribution_files(version)
    destination = folder / "LinKey-Third-Party-Notices.zip"
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        output = Path(temp) / destination.name
        with zipfile.ZipFile(output, "w") as archive:
            for name, data in sorted(files.items()):
                archive.writestr(zipfile.ZipInfo(name), data)
        with zipfile.ZipFile(output) as archive:
            if len(archive.namelist()) != len(files) or any(
                archive.read(n) != b for n, b in files.items()
            ):
                raise SystemExit("版权声明归档校验失败")
        output.replace(destination)
    return destination

def verify_loader(data: bytes) -> None:
    """Match the SDK archive identified in redistribution/nuget.json."""
    if hashlib.sha256(data).hexdigest() != (
        "86545b66cdb0603bc26b626fb9ad610cb6e71f28d468f5ea66df23b03dda96d5"
    ):
        raise SystemExit("WebView2Loader.dll 已变化，请重新核对 SDK 分发条款")

def verify_media_boundary(folder: Path) -> None:
    expected = json.loads(redistribution_files("0.3.106")["MEDIA-SHA256.json"])
    for layer in ("LinKey-runtime.zip", "LinKey-app.zip"):
        required = expected[layer].copy()
        with zipfile.ZipFile(folder / layer) as archive:
            for info in archive.infolist():
                name = info.filename.replace(chr(92), "/")
                path = "/" + name.lower()
                if name in required:
                    if hashlib.sha256(archive.read(info)).hexdigest() != required.pop(name):
                        raise SystemExit(f"媒体组件内容发生变化 {name}")
                elif (path.startswith(("/remotion/", "/ffmpeg/", "/framehost/"))
                      or "/node_modules/remotion/" in path or "/node_modules/@remotion/" in path
                      or path.endswith(("/ffmpeg.exe", "/ffprobe.exe"))
                      or "opencv_videoio_ffmpeg" in path):
                    raise SystemExit(f"未审核媒体组件 {name}")
        if required:
            raise SystemExit(f"缺少媒体组件 {next(iter(required))}")


LABELS = {
    "brave.svg": "659a67223f64392e4e40a2b575fd89254880ff54a8a81665dac98d82fbeb8036",
    "cheaperinference.svg": "d6368b62398b55f48db1d1d166edd43ea258f4fa8f878d6cffe7cecac91aa54d",
    "codebuddy-official.svg": "d6b9ab95e08c920d5cf5b462855b976c60684f194270bb4426ec5f1a69a8c584",
    "duckduckgo.svg": "62a0c1224c65f8e3e35f260a80ca9cb57076ac8eac8dad6c08291e95a9490029",
    "futureinfra.svg": "b036dc89a6e7a8b3d72cf9b15a5070c99ec6684343ac5a8cdf8801a0e1e52185",
    "llama-cpp-dark.svg": "c185b7701759a60f136046847022691212f845fdb6691d2020a8a3130b530271",
    "llama-cpp.svg": "3f3f9b99381d4d984d8f85ed69ff691f6c34b9d2f9cd6fa488776bab1d4c0af1",
    "novita-official.svg": "74993b520396fdf62902e9924d5fcdbba53f09c010f9f0ff4fe985838df25792",
    "openrouter.svg": "001473b53e63ea5f2e5a9475113900f226dc29315e6ecd0393613d789b522555",
    "searxng.svg": "61d65995543813a1493031a2dfc1df9da289275a853c92a059316e45a07382e3"
}

def verify_labels(path: Path) -> None:
    prefix = "web/public/provider-icons/"
    with zipfile.ZipFile(path) as archive:
        sources = json.loads(archive.read(prefix + "sources.json"))["assets"]
        for name, digest in LABELS.items():
            data = archive.read(prefix + name).replace(b"\r\n", b"\n")
            if (hashlib.sha256(data).hexdigest() != digest
                    or sources.get(name, {}).get("sha256") != digest
                    or archive.namelist().count(prefix + name) != 1):
                raise SystemExit(f"服务标签未通过复核 {name}")
