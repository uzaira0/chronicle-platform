#!/usr/bin/env python3
"""Generate the Android max-dogfood DataCollection study setting payload.

The payload enables every active Android collection source the chosen flavour collects
(research by default), read from the generated domain contract, so it follows the ontology
instead of a hand-kept list. A consent-gated source is marked required; a source that is not
consent-gated (operational diagnostics, sensor availability, questionnaires) is enabled but
optional because the Android app does not treat it as a data-sharing consent decision. Each
source gets only the settings its ontology `options` accept: a cadence for interval-gated
sources, a sensor policy for hardware-sensor sources and the interaction grid for
android_accessibility_interaction. The iOS section is left to its defaults.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import OrderedDict
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "generated/domain-contracts/chronicle-domain-contracts.json"
MODEL_CLASS = "com.openlattice.chronicle.collection.CollectionSettings"
CURRENT_VERSION = 3


def source_setting(source: dict, required: bool) -> OrderedDict:
    setting = OrderedDict((("enabled", True), ("required", required)))
    options = set(source["options"])
    if "collectionCadence" in options:
        setting["collectionCadence"] = OrderedDict((("intervalSeconds", 900), ("jitterSeconds", 0)))
    if "sensorPolicy" in options:
        setting["sensorPolicy"] = OrderedDict(
            (
                ("sensors", [source["androidSensorType"]]),
                ("samplingRateHz", 5),
                ("dutyCycleActiveSeconds", 30),
                ("dutyCyclePeriodSeconds", 300),
            )
        )
    if "interactionPolicy" in options:
        setting["interactionPolicy"] = OrderedDict(
            (
                ("gridRows", 6),
                ("gridCols", 4),
                ("captureClicks", True),
                ("captureScrolls", True),
                ("captureElementPosition", True),
            )
        )
    return setting


def build_payload(flavour: str, contract_path: Path = CONTRACT) -> OrderedDict:
    contracts = json.loads(contract_path.read_text(encoding="utf-8"))["contracts"]
    collected = set(contracts["androidFlavoursSources"][flavour])
    sources = OrderedDict(
        (source["id"], source_setting(source, required=source["consentGated"]))
        for source in contracts["androidCollectionSources"]
        if source["active"] and source["id"] in collected
    )
    return OrderedDict(
        (
            ("@class", MODEL_CLASS),
            ("android", OrderedDict((("sources", sources),))),
            ("ios", OrderedDict((("sources", OrderedDict()),))),
            ("version", CURRENT_VERSION),
        )
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate Android max-dogfood DataCollection settings JSON.",
    )
    parser.add_argument(
        "--pretty",
        action="store_true",
        help="print formatted JSON instead of compact JSON",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="print a short summary to stderr",
    )
    parser.add_argument(
        "--flavour",
        choices=("amazon", "open", "research"),
        default="research",
        help="enable the sources this Android flavour collects; default: research",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    payload = build_payload(args.flavour)
    sources = payload["android"]["sources"]

    if args.summary:
        required_count = sum(1 for setting in sources.values() if setting["required"])
        print(
            f"flavour={args.flavour} sources={len(sources)} required={required_count} version={payload['version']}",
            file=sys.stderr,
        )

    if args.pretty:
        print(json.dumps(payload, indent=2))
    else:
        print(json.dumps(payload, separators=(",", ":")))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
