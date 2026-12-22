// Called by storage-preprocessing-browser.py with synthetic files and an isolated output directory.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { createRequire } from "node:module";
import { join } from "node:path";
import { gunzipSync } from "node:zlib";
import { runtimeSha256 } from "./storage-preprocessing-runtime.mjs";

const requireWeb = createRequire(new URL("../../chronicle-web/package.json", import.meta.url));
const { chromium } = requireWeb("playwright");
const [url, pairs, out, ...files] = process.argv.slice(2);
assert(url.startsWith("http://127.0.0.1:") && files.length);
const digest = runtimeSha256(pairs.endsWith("/layouts"));
const sha = bytes => createHash("sha256").update(bytes).digest("hex");
// Node 22 and 26 emit different gzip bytes for the same module.
const manifest = await fetch(new URL("runtime-wasm-transport.json", url), { redirect: "error" });
assert(manifest.ok, "Missing preprocessing transport manifest");
const transport = await manifest.json();
assert.equal(transport.transport, "gzip");
assert.equal(transport.decodedSha256, digest, "Unexpected preprocessing module");
assert.equal(transport.fileName, `assets/chronicle_preprocessing_runtime_wasm_bg-${transport.encodedSha256.slice(0, 16)}.wasm`);
const browser = await chromium.launch();
try {
    for (const side of ["v17", "pg19"]) {
        for (const scenario of [...files, "survey-AndroidUsageEvents.session.csv"]) {
            const survey = scenario.startsWith("survey-");
            const file = scenario.replace(/^survey-/, "");
            const context = await browser.newContext({ serviceWorkers: "block", timezoneId: "UTC" });
            try {
                await context.route("**/*", route =>
                    route.request().url().startsWith(url) ? route.continue() : route.abort());
                const page = await context.newPage();
                const errors = [];
                page.on("pageerror", error => errors.push(error.message));
                page.setDefaultTimeout(60000);
                const runtime = page.waitForResponse(response =>
                    response.url().includes("/chronicle_preprocessing_runtime_wasm_bg-") && response.ok());
                await page.goto(url);
                const response = await runtime;
                assert.equal(response.url(), new URL(transport.fileName, url).href);
                const encoded = await response.body();
                assert.equal(encoded.length, transport.encodedBytes);
                assert.equal(sha(encoded), transport.encodedSha256, "Preprocessing gzip digest mismatch");
                const decoded = gunzipSync(encoded, { maxOutputLength: 16 * 1024 * 1024 });
                assert.equal(decoded.length, transport.decodedBytes);
                assert.equal(sha(decoded), digest, "Chromium loaded a different preprocessing WASM build");
                const card = page.locator('[data-section-id="session-detection"] .section-card__header');
                if (await card.getAttribute("aria-expanded") === "false") await card.click();
                await page.getByTestId("opener-set-select").selectOption("activity_resumed_only");
                const session = file.includes(".session.");
                if (session) await page.getByTestId("toggle-processScreenUsage").check();
                if (survey) {
                    for (const section of ["study-inputs", "study-analysis"]) {
                        const header = page.locator(`[data-section-id="${section}"] .section-card__header`);
                        if (await header.getAttribute("aria-expanded") === "false") await header.click();
                    }
                    await page.getByTestId("device-sharing-file-input").setInputFiles({
                        name: "sharing.csv", mimeType: "text/csv",
                        buffer: Buffer.from("participant_id,sharing_status\nfixture,Shared\n"),
                    });
                    await page.getByTestId("survey-attribution-file-input").setInputFiles(join(pairs, side, "AppUsageSurvey.csv"));
                    await page.getByTestId("toggle-enablePersonAttribution").check();
                }
                await page.getByTestId("raw-file-input").setInputFiles(join(pairs, side, file));
                await page.getByRole("tab", { name: /Process/i }).click();
                await page.getByTestId("process-files-button").click();
                await page.getByTestId("result-file-table").first().waitFor({ timeout: 120000 });
                for (const kind of session ? ["app", "screen"] : ["app"]) {
                    const [download] = await Promise.all([
                        page.waitForEvent("download"),
                        page.getByTestId("download-" + kind + "-csv").first().click(),
                    ]);
                    await download.saveAs(join(out, side + "-" + kind + "-" + scenario + ".zip"));
                }
                assert.deepEqual(errors, []);
            } finally {
                await context.close();
            }
        }
    }
    console.log("Browser preprocessing WASM SHA-256", digest, "gzip SHA-256", transport.encodedSha256);
} finally {
    await browser.close();
}
