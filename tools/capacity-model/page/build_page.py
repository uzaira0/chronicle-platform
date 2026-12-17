"""Package a capacity-model page-grid directory as a static page."""

import argparse
import base64
import gzip
import json
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("grid", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--embed", action="store_true", help="put every grid file in index.html"
    )
    args = parser.parse_args()

    meta = json.loads((args.grid / "grid-meta.json").read_bytes())
    names = ["grid-meta.json", "grid-bars.bin"]
    for layout in meta["choices"]["layouts"]:
        names.extend([f"grid-{layout}.bin", f"grid-{layout}-checks.json"])
    args.output.mkdir(parents=True, exist_ok=True)

    embedded = []
    for name in names:
        source = args.grid / name
        if args.embed:
            data = base64.b64encode(
                gzip.compress(source.read_bytes(), mtime=0)
            ).decode()
            embedded.append(
                f'<script type="application/octet-stream" id="{name}">{data}</script>'
            )
        else:
            shutil.copyfile(source, args.output / name)

    page = (HERE / "index.html").read_text()
    script = (HERE / "capacity.js").read_text()
    assert page.count("/* capacity script */") == page.count("<!-- grid files -->") == 1
    page = page.replace("/* capacity script */", script).replace(
        "<!-- grid files -->", "\n".join(embedded)
    )
    output = args.output / "index.html"
    partial = output.with_suffix(".html.part")
    partial.write_text(page)
    partial.replace(output)
    print(f"{output}: {output.stat().st_size:,} bytes")


if __name__ == "__main__":
    main()
