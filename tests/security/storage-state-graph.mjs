// Run with the Chromium installation used for the web tests.
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const requireWeb = createRequire(new URL("../../chronicle-web/package.json", import.meta.url));
const { chromium } = requireWeb("playwright");
const browser = await chromium.launch();
try {
    const page = await browser.newPage();
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.goto(new URL("../../docs/generated/storage-state-graph.html", import.meta.url).href);
    const edges = JSON.parse(await page.locator("#catalog").textContent());
    assert.deepEqual(errors, []);
    for (const width of [1280, 390, 320]) {
        await page.setViewportSize({ width, height: 850 });
        for (const [i, edge] of edges.entries()) {
            await page.evaluate(n => { location.hash = "path-" + n; }, i + 1);
            await page.waitForFunction(effect => document.getElementById("effect").textContent === effect, edge.effect, {polling: 50});
            assert.equal(await page.locator("#list [aria-pressed=true]").count(), 1);
            assert.equal(await page.locator("#map g").count(), edges.filter(e => e.section === edge.section).length);
            assert.equal(await page.locator("#evidence a").count(), edge.gap ? 1 : 2);
            assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), edge.when);
            assert(await page.evaluate(() => {
                const dots = [...document.querySelectorAll("#map circle")];
                const nodes = [...document.querySelectorAll("#map rect")].map(node => node.getBBox());
                return dots.every((a, j) => nodes.every(node =>
                    Math.abs(a.cx.baseVal.value - node.x - node.width / 2) >= node.width / 2 + 13 ||
                    Math.abs(a.cy.baseVal.value - node.y - node.height / 2) >= node.height / 2 + 13
                ) && dots.slice(j + 1).every(b =>
                    Math.hypot(a.cx.baseVal.value - b.cx.baseVal.value, a.cy.baseVal.value - b.cy.baseVal.value) >= 26));
            }), "Overlapping numbers or states in " + edge.section);
            for (const href of await page.evaluate(() => [...document.links].map(a => a.href))) {
                assert(existsSync(fileURLToPath(href)), href);
            }
        }
        const last = edges.at(-1);
        const first = edges.find(e => e.section === last.section);
        await page.locator("#next").click();
        await page.waitForFunction(t => document.getElementById("condition").textContent.endsWith(t), first.when);
        await page.locator("#previous").click();
        await page.waitForFunction(t => document.getElementById("condition").textContent.endsWith(t), last.when);
        if (width <= 760) {
            for (const section of new Set(edges.map(e => e.section))) {
                const group = edges.filter(e => e.section === section);
                await page.getByRole("button", {name: section, exact: true}).click();
                await page.waitForFunction(t => document.getElementById("condition").textContent.endsWith(t), group[0].when);
                await page.locator("#list button").last().click();
                await page.waitForFunction(t => document.getElementById("condition").textContent.endsWith(t), group.at(-1).when);
                // A short list can end before the details reach the top of the screen.
                const details = await page.locator("article").boundingBox();
                assert(details.y >= 0 && details.y + details.height <= page.viewportSize().height,
                    "Tapped transition should bring the evidence into view in " + section);
            }
        }
        const count = edges.filter(e => e.gap).length;
        if (count) {
            await page.locator("#blocked").click();
            await page.locator("#blocked[aria-pressed=true]").waitFor();
            assert.equal(await page.locator("#list button").count(), count);
            await page.locator("#list button").last().press("Enter");
            await page.locator("#list button:last-child[aria-pressed=true]:focus").waitFor();
        } else {
            assert(await page.locator("#blocked").isDisabled());
        }
        const query = page.getByRole("searchbox", { name: "Find a transition" });
        const results = page.locator("#results button");
        const checked = edges.find(edge => edge.check);
        for (const term of [last.from, last.to.replace(/([a-z])([A-Z])/g, "$1 $2"), last.when,
            last.effect, last.file.split("/").pop(), last.anchor, checked.check.file.split("/").pop(),
            checked.check.anchor]) {
            await query.fill(term.toUpperCase());
            assert(await results.count(), term);
            assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), term);
        }
        await query.fill("no matching transition <img>");
        assert.equal(await results.count(), 0);
        assert.match(await page.locator("#matches").textContent(), /No matching transitions/);
        await query.press("Escape");
        assert.equal(await query.inputValue(), "");
        await query.fill(last.when);
        await query.press("Enter");
        await page.locator("#condition:focus").waitFor();
        await page.waitForFunction(n => location.hash === "#path-" + n, edges.length);
        assert.equal(await results.count(), 0);
        const firstStage = edges.filter(edge => edge.section === edges[0].section);
        await query.fill(edges[0].section);
        await query.press("ArrowDown");
        await results.first().press("ArrowUp");
        assert(await query.evaluate(el => el === document.activeElement));
        await query.press("ArrowDown");
        await page.keyboard.press("ArrowDown");
        await results.nth(1).and(page.locator(":focus")).waitFor();
        await page.keyboard.press("Enter");
        await page.waitForFunction(t => document.getElementById("condition").textContent.endsWith(t), firstStage[1].when);
        await query.fill(last.when);
        await page.getByRole("button", { name: "Clear", exact: true }).click();
        assert.equal(await results.count(), 0);
        assert.equal(await query.inputValue(), "");
        const inventory = page.locator("#inventory summary");
        await inventory.click();
        const ledger = JSON.parse(await page.locator("#ledger").textContent());
        const items = page.locator("#checks > div");
        await items.last().waitFor({state:"attached"});
        assert.equal(await items.count(), ledger.length);
        assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
        const state = page.locator("#stateFilter");
        await state.selectOption("excluded");
        assert.equal(await items.count(), ledger.filter(row => row[4] === "excluded").length);
        assert.equal(await items.getByText("Scope", {exact:true}).count(), await items.count());
        await state.selectOption("failed");
        assert.equal(await items.count(), ledger.filter(row => row[4] === "failed").length);
        await state.selectOption("");
        await page.locator("#groupFilter").selectOption("android");
        assert.equal(await items.count(), ledger.filter(row => row[0] === "android").length);
        await page.locator("#findCheck").fill("raw float32");
        assert.equal(await items.count(), 1);
        await page.locator("#findCheck").fill("no matches for this phrase");
        assert.equal(await items.count(), 0);
        await page.locator("#findCheck").clear();
        await page.locator("#groupFilter").selectOption("");
        for (const href of await page.locator("#checks a").evaluateAll(nodes => nodes.map(a => a.href)))
            assert(existsSync(fileURLToPath(href)), href);
        await inventory.click();
        console.log(`Verified ${edges.length} transitions and ${ledger.length} entries at ${width}px`);
    }
    assert.deepEqual(errors, []);
} finally {
    await browser.close();
}
