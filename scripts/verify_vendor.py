"""Check local wheel identity before installing anything. Python 3.11+, stdlib only."""

import hashlib
import json
import tomllib
from email.parser import BytesParser
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]


def verify(root: Path) -> None:
    vendor = root / "vendor"
    records = json.loads((vendor / "compatibility.json").read_bytes())["packages"]
    sums = [line.split() for line in (vendor / "SHA256SUMS").read_text().splitlines()]
    project = tomllib.loads((root / "pyproject.toml").read_text())
    sources = project["tool"]["uv"]["sources"]
    lock = tomllib.loads((root / "uv.lock").read_text())["package"]
    local = [p for p in lock if p["source"].get("path", "").endswith(".whl")]
    wheels = {p["distribution"]: p for p in records}
    paths = {p.relative_to(root).as_posix() for p in vendor.glob("*.whl")}
    if (
        not records
        or len(wheels) != len(records)
        or len(local) != len(records)
        or len(paths) != len(records)
        or paths != {p["wheel"] for p in records}
        or set(wheels) != {p["name"] for p in local}
        or set(wheels) != {k for k, v in sources.items() if v.get("path", "").endswith(".whl")}
    ):
        raise ValueError("Local wheel inventory differs across vendor, manifest, project or lock")
    if sorted(sums) != sorted([p["sha256"], p["wheel"]] for p in records):
        raise ValueError("SHA256SUMS disagrees with compatibility.json")

    for package in local:
        name = package["name"]
        record = wheels[name]
        path = root / record["wheel"]
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if path.is_symlink() or digest != record["sha256"]:
            raise ValueError(f"{name}: expected a regular wheel matching the manifest")
        if sources[name]["path"] != record["wheel"] or package["source"] != sources[name]:
            raise ValueError(f"{name}: wheel path differs between project, lock and manifest")
        if package["wheels"] != [{"filename": path.name, "hash": f"sha256:{digest}"}]:
            raise ValueError(f"{name}: locked wheel filename or hash mismatch")
        with ZipFile(path) as archive:
            (metadata,) = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
            info = BytesParser().parsebytes(archive.read(metadata), headersonly=True)
        if (
            info["Name"] != name
            or info["Version"] != package["version"]
            or (package["version"] != record["version"])
        ):
            raise ValueError(f"{name}: distribution name or version mismatch")


if __name__ == "__main__":
    verify(ROOT)
    print("Verified vendored wheels against metadata, project, manifests and lock.")
