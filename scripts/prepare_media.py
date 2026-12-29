"""Stage audited encoder binaries, the lesson compiler and WebView2 capture host."""
from pathlib import Path
import hashlib
import io
import json
import os
import shutil
import subprocess
import urllib.request
import zipfile


def prepare(runtime: Path, vendor: Path):
    scripts = Path(__file__).resolve().parent
    media = scripts / "redistribution"
    build = Path(os.environ.get("LINKEY_FFMPEG_BUILD", ".build-cache/media/ff6"))
    if not all((build / n).is_file() for n in ("ffmpeg.exe", "ffprobe.exe")):
        raise SystemExit("Build LinKey-Media-Source.zip first. See scripts/redistribution/MEDIA.md")
    for folder in ("ffmpeg", "framehost", "remotion"):
        target = runtime / folder
        if target.exists() and any(target.iterdir()):
            raise SystemExit(f"Use a clean staging directory for {target}")
        target.mkdir(exist_ok=True)
    for name in ("ffmpeg.exe", "ffprobe.exe"):
        shutil.copyfile(build / name, runtime / "ffmpeg" / name)
    compiler = runtime / "remotion"
    for name in ("package.json", "package-lock.json"):
        shutil.copyfile(vendor / "deeptutor/agents/video_lesson/remotion" / name, compiler / name)
    subprocess.run(["npm.cmd", "ci", "--omit=dev", "--ignore-scripts", "--no-audit",
                    "--no-fund"], cwd=compiler, check=True)
    (compiler / "node_modules/.package-lock.json").unlink(missing_ok=True)
    host = runtime / "framehost"
    package = json.loads((media / "nuget.json").read_bytes())
    with urllib.request.urlopen(package["url"], timeout=90) as response:
        payload = response.read()
    if hashlib.sha256(payload).hexdigest() != package["sha256"]:
        raise SystemExit("Unexpected WebView2 SDK digest")
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        for name in archive.namelist():
            if name in ("LICENSE.txt", "NOTICE.txt", "build/native/x64/WebView2Loader.dll") or (
                name.startswith("lib/net4") and name.endswith((".Core.dll", ".WinForms.dll"))
            ):
                (host / Path(name).name).write_bytes(archive.read(name))
    csc = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    subprocess.run([csc, "/nologo", "/target:exe", "/platform:x64", "/optimize+",
                    "/out:LinKeyFrameHost.exe", "/reference:Microsoft.Web.WebView2.Core.dll",
                    "/reference:Microsoft.Web.WebView2.WinForms.dll", "/reference:System.Drawing.dll",
                    "/reference:System.Windows.Forms.dll", scripts / "FrameHost.cs"], cwd=host, check=True)
