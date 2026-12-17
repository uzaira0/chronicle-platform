"""Check a built page against independently resolved CLI reports in a headless browser."""

import argparse
import contextlib
import functools
import http.server
import json
import re
import struct
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
FREE = {"disk.data_disk_free", "disk.data_disk_free_after_reserve", "backup.disk_free"}
LAYOUTS = {
    "slim": ("S1", "pcodec", "none"),
    "arr": ("S2a", "pcodec", "none"),
    "raw": ("S3a", "pcodec", "none"),
    "zstd": ("S4", "zstd19_plain", "none"),
    "pco": ("S5", "pcodec", "week"),
    "day": ("S6b", "pcodec", "none"),
}
CASES = [
    ("pco", 200, 0, 30, 0, 8, "decided", "pgdump_restic"),
    ("arr", 50, 0, 7, 182, None, "today", "pgdump_full"),
    ("raw", 1000, 200, 182, 365, 8, "accel30", "pgdump_partitioned"),
    ("zstd", 200, 200, 91, 182, None, "today", "pgdump_restic"),
    ("day", 50, 200, 30, 365, 8, "decided", "pgbackrest"),
    ("slim", 1000, 200, 365, 0, None, "none", "pgdump_full"),
    ("pco", 0, 200, 30, 0, 8, "decided", "pgdump_restic"),
    ("pco", 1000, 0, 91, 365, None, "accel30", "pgbackrest"),
]
DISKS = [500, 1000, 2000, 4000]
BACKUP_DISKS = [2000, 4000, 8000, 16000]


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass


@contextlib.contextmanager
def serve(directory):
    handler = functools.partial(QuietHandler, directory=directory)
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/index.html"
        finally:
            server.shutdown()
            worker.join()


def invoke(cli, *args):
    return json.loads(subprocess.check_output([cli, *args], text=True))


def cli_report(cli, scratch, case, disk, backup):
    layout, android, ios, days, span, hours, bundle, engine = case
    cfg = invoke(cli, "resolve", HERE.parent / "studies/default.toml")
    cfg["study"].update(
        android_devices=android,
        ios_devices=ios,
        collection_days=days,
        enrollment="rolling" if span else "together",
        study_days=span,
        partition_phase_days=0,
        screen_on_only=hours is not None,
    )
    if hours:
        cfg["study"]["screen_on_hours"] = hours
    if bundle == "accel30":
        cfg["sensors"] = invoke(
            cli, "resolve", HERE.parent / "studies/accel30-allday.toml"
        )["sensors"]
    else:
        for sensor in cfg["sensors"]:
            if bundle == "today" and sensor["mode"] == "schedule":
                sensor.update(hz=5, burst_s=30, every_s=300)
            if bundle == "none":
                sensor["on"] = False
    sensor_layout, codec, partition = LAYOUTS[layout]
    cfg["schema"].update(sensor_layout=sensor_layout, codec=codec, partition=partition)
    cfg["backup"]["engine"] = engine
    cfg["host"].update(
        data_disk_gb=disk, backup_disk_gb=backup, second_backup_disk_gb=backup
    )
    config = scratch / "case.json"
    config.write_text(json.dumps(cfg))
    return invoke(cli, "report", config, "--json")


def ready(page, layout):
    page.wait_for_function(
        """id => {
          const message = document.querySelector('#loadState').textContent;
          if (/unavailable|Could not load/.test(message)) throw new Error(message);
          return message === '' && !document.querySelector('#cap').hidden
            && document.querySelector('#bars button.sel')?.dataset.id === id;
        }""",
        arg=layout,
    )


def choose(page, case):
    layout, android, ios, days, span, hours, bundle, engine = case
    pairs = [("#dev", android), ("#ios", ios)]
    if not android:
        pairs.reverse()
    for selector, value in pairs + [
        ("#dur", days),
        ("#enr", "rolling" if span else "together"),
        ("#screen", hours if hours is not None else ""),
        ("#sensors", bundle),
        ("#beng", engine),
    ]:
        page.select_option(selector, str(value))
    assert page.locator("#spanField").is_visible() == bool(span)
    if span:
        page.select_option("#span", str(span))
    page.locator(f'#bars button[data-id="{layout}"]').press("Enter")
    ready(page, layout)


def f32(value):
    return struct.unpack("<f", struct.pack("<f", value))[0]


def check_report(page, report, case, disks):
    expected = [o for o in report["outputs"] if not o["key"].startswith("internal.")]
    actual = page.locator("#capAll tr").evaluate_all("""rows => rows.map(r => ({
      ...r.dataset, label: r.querySelector('.output-label').textContent,
      numbers: [...r.querySelectorAll('data')].map(d => d.value),
      prov: [...r.querySelectorAll('li')].map(d => d.textContent),
      validation: r.querySelector('td:last-child > span').textContent
    }))""")
    assert len(expected) == len(actual), (case, disks, len(expected), len(actual))
    for a, e in zip(actual, expected, strict=True):
        for key in ("key", "label", "unit", "section", "prov", "validation"):
            assert a[key] == e[key], (case, disks, e["key"], key, a[key], e[key])
        for got, name in zip(a["numbers"], ("value", "lo", "hi"), strict=True):
            want = e[name]
            if want is None:
                assert got in {"NaN", "Infinity", "-Infinity"}, (
                    case,
                    disks,
                    e["key"],
                    got,
                )
            elif e["key"] in FREE:
                assert abs(float(got) - want) <= max(0.02, abs(want) * 1e-12), (
                    case,
                    disks,
                    e["key"],
                    name,
                    got,
                    want,
                )
            else:
                assert float(got) == f32(want), (
                    case,
                    disks,
                    e["key"],
                    name,
                    got,
                    f32(want),
                )
    checks = page.locator("#capChecks li").evaluate_all("""lines => lines.map(li => ({
      level: li.className, text: li.querySelector('span').textContent
    }))""")
    assert checks == report["checks"], (case, disks, checks, report["checks"])
    peak = page.locator('#capOut [data-key="backup.per_location"]')
    after = page.locator('#capOut [data-key="backup.per_location_after_expire"]')
    assert peak.is_visible() and after.is_visible()
    assert page.locator("#resticSpaceNote").count() == int(case[-1] == "pgdump_restic")
    if case[-1] == "pgdump_restic":
        assert "before nightly retention" in peak.inner_text()
        assert "after final nightly retention" in after.inner_text()
        assert "additional workspace" in page.locator("#resticSpaceNote").inner_text()
        assert (
            "January 3, 2027, 00:00 UTC"
            in page.locator("#resticSpaceNote").inner_text()
        )
        reference = page.locator("#backupStartSweep")
        assert reference.count() == int(case == CASES[0])
        if case == CASES[0]:
            assert "365 daily starts" in reference.inner_text()
            assert "With zero erasures" in reference.inner_text()
            assert (
                "1 participant erasure per month"
                in page.locator("#resticSpaceNote").inner_text()
            )
    if case[-1] == "pgbackrest" and case[0] == "pco" and case[1] > 0:
        assert page.locator(
            '#capOut [data-key="maint.repack_guard_backup"]'
        ).is_visible()
        assert (
            "pgBackRest holds one more full"
            in page.locator('#capOut [data-key="backup.per_location"]').inner_text()
        )
    return len(actual), len(checks)


def lag(page):
    return page.evaluate("""() => {
      const control = document.querySelector('#sensors');
      const samples = [];
      for (let i = 0; i < 40; i++) {
        const start = performance.now();
        control.selectedIndex = i % control.options.length;
        control.dispatchEvent(new Event('change', {bubbles: true}));
        document.querySelector('#capOut').getBoundingClientRect();
        samples.push(performance.now() - start);
      }
      samples.sort((a, b) => a - b);
      return {p50_ms: samples[19], p95_ms: samples[37], max_ms: samples[39]};
    }""")


def sweep_embedded(page):
    return page.evaluate("""async () => {
      const file = async name => {
        const data = document.getElementById(name).textContent;
        const bytes = Uint8Array.from(atob(data), c => c.charCodeAt(0));
        return new Response(new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip')));
      };
      const {choices: c, keys} = await (await file('grid-meta.json')).json();
      const diskKey = keys.findIndex(k => k.key === 'disk.database');
      const forms = Object.fromEntries(['dev', 'ios', 'dur', 'enr', 'span', 'screen', 'sensors', 'beng']
        .map(id => [id, document.getElementById(id)]));
      const change = input => input.dispatchEvent(new Event('change', {bubbles: true}));
      let total = 0;
      for (const layout of c.layouts) {
        const bytes = await (await file(`grid-${layout}.bin`)).arrayBuffer();
        const data = new DataView(bytes);
        document.querySelector(`#bars button[data-id="${layout}"]`).click();
        let row = 0;
        for (const [android, ios] of c.devices) {
          forms.dev.value = android;
          forms.ios.value = ios;
          for (const [days, span] of c.calendar) {
            forms.dur.value = days;
            forms.enr.value = span === null ? 'together' : 'rolling';
            change(forms.dur);
            if (span !== null) forms.span.value = span;
            for (const hours of c.screen_on_hours) {
              forms.screen.value = hours ?? '';
              for (const bundle of c.sensor_sets) {
                forms.sensors.value = bundle;
                for (const engine of c.engines) {
                  forms.beng.value = engine;
                  change(forms.beng);
                  const point = document.querySelector('#capOut [data-key="disk.database"] data');
                  const expected = data.getFloat32(12 * (row * keys.length + diskKey), true);
                  if (document.querySelector('#cap').hidden || !point || +point.value !== expected) {
                    throw new Error(`Missing or incorrect database size for ${layout} row ${row}`);
                  }
                  row++;
                }
              }
            }
            await new Promise(resolve => setTimeout(resolve, 0));
          }
        }
        if (row !== c.per_layout) throw new Error(`Wrong row count for ${layout}: ${row}`);
        total += row;
      }
      return total;
    }""")


def snapshot(page, scratch, name):
    assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
    page.screenshot(path=scratch / f"{name}.png", animations="disabled")


def run(context, url, cli, scratch, mode, browser_name):
    page = context.new_page()
    page.set_viewport_size({"width": 1440, "height": 1100})
    page.set_default_timeout(45000)
    errors = []
    requests = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("request", lambda req: requests.append(req.url))
    start = time.perf_counter()
    page.goto(url, wait_until="domcontentloaded")
    ready(page, "pco")
    startup_ms = round((time.perf_counter() - start) * 1000)
    assert not page.locator("#spanField").is_visible()
    assert page.locator("#bars button").count() == 6

    def grid_requests():
        names = [Path(urlparse(url).path).name for url in requests]
        return [name for name in names if name.startswith("grid-")]

    initial = (
        ["grid-meta.json", "grid-bars.bin", "grid-pco.bin", "grid-pco-checks.json"]
        if mode == "sidecar"
        else []
    )
    assert sorted(grid_requests()) == sorted(initial), requests
    snapshot(page, scratch, f"{browser_name}-{mode}-desktop")
    page.set_viewport_size({"width": 390, "height": 844})
    snapshot(page, scratch, f"{browser_name}-{mode}-phone")
    page.locator("#bars").scroll_into_view_if_needed()
    snapshot(page, scratch, f"{browser_name}-{mode}-phone-results")
    page.set_viewport_size({"width": 1440, "height": 1100})
    assert not page.locator('input[type="number"]').count()
    assert "record families stay enabled" in page.locator("#recordsNote").inner_text()

    page.locator("#allOutputs summary").click()
    reports = outputs = checks = 0
    for case in CASES:
        choose(page, case)
        pairs = (
            [(1000, 4000)]
            if case != CASES[-1]
            else [(d, b) for d in DISKS for b in BACKUP_DISKS]
        )
        for pair in pairs:
            page.select_option("#disk", str(pair[0]))
            page.select_option("#bdisk", str(pair[1]))
            counts = check_report(
                page, cli_report(cli, scratch, case, *pair), case, pair
            )
            reports += 1
            outputs += counts[0]
            checks += counts[1]
        if case[1] == 0:
            assert page.locator("#kD").inner_text() == "–"
            assert page.locator("#kB").inner_text() == "–"
    if mode == "sidecar":
        assert len(grid_requests()) == len(set(grid_requests())) == 14, grid_requests()
    assert not errors, errors
    page.locator("#allOutputs summary").click()
    assert not page.locator("#allOutputs").get_attribute("open")
    choose(page, CASES[0])
    page.select_option("#disk", "1000")
    page.select_option("#bdisk", "4000")
    stat = lag(page)
    choose(page, CASES[0])
    assert page.locator("#capOut tr").count() > 0
    peak = page.locator('#capOut [data-key="backup.per_location"]')
    peak.evaluate("(row) => row.scrollIntoView({block: 'center'})")
    snapshot(page, scratch, f"{browser_name}-{mode}-backup-desktop")
    page.set_viewport_size({"width": 390, "height": 844})
    peak.evaluate("(row) => row.scrollIntoView({block: 'center'})")
    snapshot(page, scratch, f"{browser_name}-{mode}-backup-phone")
    page.locator("#resticSpaceNote").evaluate(
        "(row) => row.scrollIntoView({block: 'center'})"
    )
    snapshot(page, scratch, f"{browser_name}-{mode}-calendar-phone")
    page.set_viewport_size({"width": 1440, "height": 1100})
    page.locator("#kt").select_option("8")
    page.locator("#ks").select_option("150")
    assert page.locator("#kc").inner_text().endswith(" B per reading")
    page.locator("#matrix .cell").first.click()
    assert page.locator("#det .txt").is_visible()
    studies = ""
    if mode == "embedded":
        total = sweep_embedded(page)
        assert total == 16_128, total
        network = [url for url in requests if urlparse(url).scheme in {"http", "https"}]
        assert not network, network
        studies = f"{total:,} study selections and zero HTTP requests; "
    assert not errors, errors
    print(
        f"{browser_name}/{mode}: {studies}{reports} CLI reports, {outputs} outputs, "
        f"{checks} ordered checks; startup {startup_ms} ms; {stat}",
        flush=True,
    )
    page.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("built", type=Path)
    parser.add_argument("scratch", type=Path)
    parser.add_argument("--browser", default="chromium", choices=["chromium", "webkit"])
    parser.add_argument("--mode", default="sidecar", choices=["sidecar", "embedded"])
    parser.add_argument("--executable", type=Path)
    args = parser.parse_args()
    args.scratch.mkdir(parents=True, exist_ok=True)
    html = (args.built.resolve() / "index.html").as_uri()
    source = (
        serve(args.built) if args.mode == "sidecar" else contextlib.nullcontext(html)
    )
    with source as url, sync_playwright() as p:
        opts = {"args": ["--mute-audio"]} if args.browser == "chromium" else {}
        browser = getattr(p, args.browser).launch(
            executable_path=args.executable, **opts
        )
        # WebKit's offline emulation also rejects file:// navigation.
        context = browser.new_context(
            offline=args.mode == "embedded" and args.browser == "chromium"
        )
        if args.mode == "embedded":
            context.route(re.compile(r"^https?://"), lambda route: route.abort())
        run(context, url, args.cli, args.scratch, args.mode, args.browser)
        context.close()
        browser.close()


if __name__ == "__main__":
    main()
