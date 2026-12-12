"""Register an explicitly provisioned offline profile, inspect it, or unlink it."""

import argparse
import json
import os
from pathlib import Path
import tempfile
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server.generation.deployment import deployment, MODELS


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("action", choices=["install", "inspect", "remove"])
    cli.add_argument("provider", choices=MODELS)
    cli.add_argument("--entry", type=Path)
    args = cli.parse_args()
    path = Path(os.environ["GERM_GENERATORS_CONFIG"]).resolve()
    data = json.loads(path.read_text()) if path.exists() else {}
    if args.action == "inspect":
        entry = deployment(args.provider, MODELS[args.provider], verify=True)
        print(
            {k: entry[k] for k in ("model", "revision", "license", "runtime_backend", "est_ram_gb")}
        )
        print("bytes", sum(Path(p).stat().st_size for p in entry["files"]))
        return
    if args.action == "install":
        if not args.entry:
            cli.error("Supply --entry with a reviewed local JSON deployment")
        data[args.provider] = json.loads(args.entry.read_text())
    else:
        del data[args.provider]
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        json.dump(data, handle)
    try:
        os.environ["GERM_GENERATORS_CONFIG"] = handle.name
        if args.action == "install":
            deployment(args.provider, MODELS[args.provider], verify=True)
        os.replace(handle.name, path)
    finally:
        Path(handle.name).unlink(missing_ok=True)


if __name__ == "__main__":
    main()
