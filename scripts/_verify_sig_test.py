"""Validate a local update against its manifest and the desktop public key."""
import argparse
import json
import tempfile
from pathlib import Path

def main():
    from publish_release import verify_signature
    parser = argparse.ArgumentParser()
    parser.add_argument("file", type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--base", action="store_true")
    args = parser.parse_args()
    manifest = args.manifest or args.file.parent / "latest.json"
    entry = json.loads(manifest.read_text("utf-8"))["platforms"]["windows-x86_64"]
    if args.base:
        entry = entry["base"]
    with tempfile.TemporaryDirectory() as folder:
        sig = Path(folder) / "file.sig"
        sig.write_text(entry["signature"], encoding="ascii")
        verify_signature(args.file, sig)
    print("Signature OK:", args.file.name)

if __name__ == "__main__":
    main()
