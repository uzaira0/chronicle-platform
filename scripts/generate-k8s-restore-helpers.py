#!/usr/bin/env python3
"""Copy the restore privilege helpers into the Kubernetes restore drill's ConfigMap directory.

k8s/backup/local/scripts/restore-drill.sh sources restore-privileges.sh and drill-privileges.sh from
its ConfigMap (k8s/backup/local/kustomization.yaml), which kustomize builds only from files under
k8s/backup/local/. Those copies are docker/restore-privileges.sh and docker/drill-privileges.sh byte
for byte, and stay committed. With no arguments this writes them; with --check it exits 1 naming each
copy that differs from its source. Run it in the commit that changes either source."""

import argparse
import sys
from pathlib import Path

# (source, copy), relative to the repository root.
COPIES = (
    ("docker/restore-privileges.sh", "k8s/backup/local/scripts/restore-privileges.sh"),
    ("docker/drill-privileges.sh", "k8s/backup/local/scripts/drill-privileges.sh"),
)
COMMAND = "python3 scripts/generate-k8s-restore-helpers.py"


def stale(root):
    """The copies under root whose bytes are not their source's."""
    found = []
    for source, copy in COPIES:
        target = root / copy
        if not target.is_file() or target.read_bytes() != (root / source).read_bytes():
            found.append(copy)
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        if args.check:
            differing = stale(args.root)
            if differing:
                for copy in differing:
                    print(f"{copy} is not its source's bytes; run: {COMMAND}", file=sys.stderr)
                return 1
            print(f"Kubernetes restore drill helpers: {len(COPIES)} copies current")
            return 0
        for source, copy in COPIES:
            target = args.root / copy
            data = (args.root / source).read_bytes()
            if not target.is_file() or target.read_bytes() != data:
                part = target.with_name(target.name + ".part")
                part.write_bytes(data)
                part.chmod((args.root / source).stat().st_mode & 0o777)
                part.replace(target)
                print(f"wrote {copy} from {source}")
    except OSError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
