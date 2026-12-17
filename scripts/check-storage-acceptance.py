#!/usr/bin/env python3
"""Check the December storage inventory. --archive DIR compares original review inputs.

--emit with --archive prints a fresh open inventory for comparison only. Retain
reviewed evidence when updating it. Passing this check never certifies a release.
"""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import textwrap

ROOT = Path(__file__).resolve().parents[1]
LEDGER = ROOT / "docs/handoff/storage-acceptance.tsv"
HEADER = "group\tid\tsubject\tmethod\tstatus\tevidence"
COUNTS = {"parity": 102, "measurement": 115, "hazard": 659, "reference": 6, "model": 14,
          "disk": 18, "key": 9, "rank": 40, "android": 13, "ios": 12}
# Lock IDs with their subjects and proof methods even without the private archive.
# IOS-63 omits the private deployment label. Match only the original archived wording.
IOS_63_ARCHIVE = "c4792373561f5037c0502c34c6c2b09ced62d265e63f910cb0d35f5e21b26fdb"
BASELINE = "edfbc7605bb47edfda6e45d39615763c35402daa46b034f5b709c5b96cea2f6d"


def archive_rows(directory):
    parity = directory / "inventory/parity-verdicts/CONSOLIDATED.jsonl"
    for line in parity.read_text().splitlines():
        row = json.loads(line)
        yield "parity", str(row["id"]), row["area"], "contract test"

    queue = (directory / "MEASURE-QUEUE.md").read_text()
    for number, subject in re.findall(r"^\| (\d+) \| .*? \| (.*?) \| ", queue, re.M):
        yield "measurement", f"MQ{number}", subject, "measurement"

    work = directory / "proposal-work"
    hazards = (work / "hazards-20261209.md").read_text()
    for line in hazards.split("## All rows\n", 1)[1].splitlines():
        if not line.startswith("| ") or line.startswith("| id |"):
            continue
        cells = line[2:-2].split(" | ")
        identifier = cells[0].split()[0]
        if cells[1].startswith(("split into", "superseded:")):
            yield "reference", identifier, cells[1], "historical"
        else:
            method = " ".join(cells[-4:-2]).strip()
            yield "hazard", identifier, cells[3], method
    for model, subject in re.findall(r"^### (MOD-\d+)\. (.+)$", hazards, re.M):
        yield "model", model, subject, "model check + failing control"

    proposal = (directory / "PROPOSAL.md").read_text()
    for disk, subject in re.findall(r"^\| (S\d+b?) \| (.*?) \| ", proposal, re.M):
        yield "disk", disk, subject, "storage drill"
    guards = proposal.split("**Key guards**", 1)[1].split("\n\n", 1)[0]
    for number, subject in re.findall(r"^(\d+)\. (.+(?:\n   .+)*)", guards, re.M):
        yield "key", f"guard-{number}", subject, "fault injection"

    ranks = (work / "release-order-draft-20261209.md").read_text()
    android, ios = ranks.split("## iOS ", 1)
    for platform, section in (("android", android), ("ios", ios)):
        for rank, subject in re.findall(r"^\| (\d+|—) \| (.*?) \| ", section, re.M):
            if rank == "—":
                yield "rank", f"{platform}-unranked", subject, "verify no queued payload"
            else:
                yield "rank", f"{platform}-{rank}", subject, "pressure release order"

    android, ios = proposal.split("### 16.1 ", 1)[1].split("### 16.2 ", 1)
    checks = re.findall(r"^\| (.*?) \| ", android.split("| Check | How | Pass |")[1], re.M)
    for index, name in enumerate(checks, 1):
        yield "android", f"16.1-{index}", name, "physical SM-X210"
    # Include the shared fixture group and its nine children, then zone and battery.
    checks = ios.split("### 16.3 ", 1)[0].split("Checks:\n", 1)[1]
    items = re.split(r"^ *- ", checks, flags=re.M)[1:]
    for index, name in enumerate(items, 1):
        yield "ios", f"16.2-{index}", name, "iOS simulator"


def inventory(directory):
    yield HEADER
    for group, identifier, subject, method in archive_rows(directory):
        subject = re.sub(r" \(Sol[^)]*\)", "", subject.replace("`", ""))
        subject = textwrap.shorten(subject, width=110, placeholder="…")
        if identifier == "IOS-63" and hashlib.sha256(subject.encode()).hexdigest() == IOS_63_ARCHIVE:
            subject = "a saved destination on a retired test nip.io host"
        status = "reference" if group == "reference" else "open"
        yield "\t".join((group, identifier, subject, method, status, "-"))


# Only scenarios that need a predecessor. Keep shared restore and retry cases.
PREDECESSOR_HAZARDS = {
    "OPS-28", "OPS-31a", "OPS-31b", "OPS-35", "OPS-36",
    "OPS-38", "OPS-39", "OPS-42", "OPS-43", "OPS-44",
    "OPS-60", "SRV-DEL-25", "SRV-DEL-26", "SRV-DEL-27", "SRV-DB-16",
    "OPS-P25", "OPS-P26", "OPS-P27",
    "SRV-UP-05", "SRV-UP-11", "SRV-UP-15", "SRV-UP-19", "SRV-UP-21", "SRV-UP-22", "SRV-UP-29",
    "SRV-PLAN-65", "SRV-PLAN-66",
    "SRV-DB-01", "SRV-DB-02", "SRV-DB-03", "SRV-DB-04", "SRV-DB-05",
    "SRV-DB-06", "SRV-DB-07", "SRV-DB-08", "SRV-DB-09", "SRV-DB-10",
    "SRV-DB-11", "SRV-DB-12", "SRV-DB-15", "SRV-DB-17",
}


def validate(lines):
    if not lines or lines[0] != HEADER:
        raise ValueError("incorrect inventory header")
    requirements = {}
    statuses = Counter()
    for line in lines[1:]:
        group, identifier, subject, method, status, evidence = line.split("\t")
        key = group, identifier
        if key in requirements:
            raise ValueError(f"duplicate {key}")
        requirements[key] = subject, method
        statuses[status] += 1
        allowed = {"reference"} if group == "reference" else {"open", "passed", "failed"}
        if (group == "hazard" and identifier in PREDECESSOR_HAZARDS) or key == ("disk", "S14"):
            allowed.add("excluded")
        if status not in allowed:
            raise ValueError(f"{key}: invalid status")
        if evidence == "-" and status in {"open", "reference"}:
            continue
        path = (ROOT / evidence).resolve()
        if (Path(evidence).is_absolute() or not path.is_relative_to(ROOT) or path == LEDGER
                or not path.is_file() or not path.stat().st_size):
            raise ValueError(f"{key}: expected a nonempty repository evidence file")
    counts = Counter(group for group, _ in requirements)
    if counts != COUNTS:
        raise ValueError(f"inventory counts changed: {counts}")
    return requirements, statuses


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--emit", action="store_true")
    args = parser.parse_args()
    if args.emit:
        if not args.archive:
            parser.error("--emit requires --archive")
        lines = list(inventory(args.archive))
        validate(lines)
        print(*lines, sep="\n")
        return
    rows, statuses = validate(LEDGER.read_text().splitlines())
    if args.archive:
        expected, _ = validate(list(inventory(args.archive)))
        for key, value in expected.items():
            if rows.get(key) != value:
                raise ValueError(f"missing or changed archive requirement {key}")
    check_baseline(rows)
    print(f"Storage inventory only ({len(rows)} rows): {dict(statuses)}")


def check_baseline(rows):
    digest = hashlib.sha256(json.dumps(sorted(rows.items())).encode()).hexdigest()
    if digest != BASELINE:
        raise ValueError(f"requirement IDs, subjects or methods changed: {digest}")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, IndexError) as error:
        raise SystemExit(str(error))
