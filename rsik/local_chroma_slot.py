"""Restore a private QA slot on the filesystem that owns the frozen index."""
import argparse
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory


def sha256_file(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def restore_slot(snapshot, run, slot):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", slot):
        raise ValueError("Invalid private Chroma slot name")
    snapshot = Path(snapshot).resolve(strict=True)
    run = Path(run).resolve(strict=True)
    target = run / "chroma" / slot
    if target.resolve() != target or target.is_relative_to(snapshot) or snapshot.is_relative_to(target):
        raise ValueError("Private Chroma slot must be distinct from the snapshot")
    manifest = json.loads((snapshot / "snapshot-ready.json").read_bytes())
    repaired = checked = 0
    for name, entry in manifest["files"].items():
        if not name.startswith("chroma/"):
            continue
        relative = Path(name.removeprefix("chroma/"))
        source = snapshot / "chroma" / relative
        destination = target / relative
        if (not relative.parts or relative.anchor or ".." in relative.parts
                or source.resolve(strict=True) != source or destination.resolve() != destination):
            raise ValueError("Invalid Chroma manifest path")
        checked += 1
        if destination.is_file() and destination.stat().st_nlink > 1:
            raise ValueError("Private Chroma file shares storage with another path")
        if destination.is_file() and sha256_file(destination) == entry["sha256"]:
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Keep partial copies outside the slot. A failed repair preserves the previous file.
        with TemporaryDirectory(dir=run) as temp:
            staged = Path(temp) / "file"
            shutil.copy2(source, staged)
            if sha256_file(staged) != entry["sha256"]:
                raise ValueError("Frozen Chroma file differs from the manifest")
            os.replace(staged, destination)
        repaired += 1
    if not checked:
        raise ValueError("Frozen snapshot has no Chroma inventory")
    return {"checked": checked, "repaired": repaired}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("run", type=Path)
    parser.add_argument("slot")
    args = parser.parse_args()
    print(json.dumps(restore_slot(args.snapshot, args.run, args.slot)))
