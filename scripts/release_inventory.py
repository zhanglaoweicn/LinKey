"""Inventory of package metadata present in verified LinKey layers and Rust build lock."""
import argparse
import hashlib
import json
from email.parser import BytesParser
from email.policy import default
from pathlib import Path
import tomllib
import zipfile


def inventory(folder: Path, rust_lock: Path):
    meta = json.loads((folder / "layers.json").read_bytes())
    rows = []
    for layer in ("LinKey-runtime.zip", "LinKey-app.zip"):
        path = folder / layer
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != meta["sha256"][layer]:
                raise ValueError(f"{layer} hash mismatch")
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                if name.endswith(".dist-info/METADATA"):
                    header = BytesParser(policy=default).parsebytes(archive.read(name), headersonly=True)
                    licenses = [x.split(" :: ")[-1] for x in header.get_all("Classifier", [])
                                if x.startswith("License ::")]
                    declared = header.get("License-Expression") or header.get("License") or ", ".join(licenses)
                    rows.append(dict(layer=layer, type="python", name=header.get("Name"),
                                     version=header.get("Version"), license=(str(declared).splitlines() or [""])[0][:180],
                                     metadata=name))
                elif name.endswith("/package.json") and "/node_modules/" in name:
                    suffix = name.rsplit("/node_modules/", 1)[-1].split("/")
                    if len(suffix) != (3 if suffix[0].startswith("@") else 2):
                        continue
                    data = json.loads(archive.read(name).decode("utf-8-sig"))
                    license_id = data.get("license") or ""
                    if isinstance(license_id, dict):
                        license_id = license_id.get("type", "")
                    rows.append(dict(layer=layer, type="npm", name=data.get("name"),
                                     version=data.get("version"), license=license_id, metadata=name))
    for package in tomllib.loads(rust_lock.read_text(encoding="utf-8"))["package"]:
        rows.append(dict(layer="Cargo.lock", type="rust-lock", name=package["name"],
                         version=package["version"], checksum=package.get("checksum")))
    return dict(version=meta["version"], sha256=meta["sha256"], packages=rows)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("folder", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    data = inventory(args.folder, Path(__file__).resolve().parents[1] / "src-tauri/Cargo.lock")
    args.output.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Inventory entries", len(data["packages"]))
