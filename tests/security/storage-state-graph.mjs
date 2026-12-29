// Run with the Chromium installation used for the web tests.
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { once } from "node:events";
import { cpSync, existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, unlinkSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";

const requireWeb = createRequire(new URL("../../chronicle-web/package.json", import.meta.url));
const { chromium } = requireWeb("playwright");
const root = fileURLToPath(new URL("../../", import.meta.url));

// Exercise the same generator and HTTP endpoint as a developer, including scan failures.
async function serve(cwd, check) {
    const server = spawn("python3", ["-B", "scripts/generate-chronicle-contracts.py", "--serve", "--port", "0"],
        {cwd, stdio: ["ignore", "pipe", "inherit"]});
    const closed = once(server, "close");
    try {
        const lines = createInterface({input:server.stdout});
        const {value:url} = await lines[Symbol.asyncIterator]().next();
        assert.match(url || "", /^http:\/\/127\.0\.0\.1:\d+\/$/, "No explorer URL");
        await check(url);
    } finally {
        server.kill();
        await closed;
    }
}

const browser = await chromium.launch();
try {
    const page = await browser.newPage();
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    const query = page.getByRole("searchbox");
    const rows = page.locator("#list button");
    const source = page.locator("#evidence a");
    async function scan(action, expected = "ready") {
        const response = page.waitForResponse("**/graph.json");
        await action();
        const result = await response;
        assert.equal(result.ok(), expected === "ready", result.ok() ? "Expected scan failure" : await result.text());
        await page.locator('#matches[data-state="' + expected + '"]').waitFor();
    }
    await page.goto(new URL("../../scripts/storage-state-graph.html", import.meta.url).href);
    assert.match(await page.locator("body").innerText(), /--serve/);

    mkdirSync(join(root, ".work"), {recursive:true});
    const scratch = mkdtempSync(join(root, ".work/graph-browser-"));
    try {
        const scripts = readdirSync(join(root, "scripts")).filter(name => /\.(py|html)$/.test(name));
        const studies = "chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/studies/StudySnapshotRepository.kt";
        for (const path of [...scripts.map(name => "scripts/" + name), ".gitmodules", "ontology/chronicle.linkml.yaml", "chronicle-api/chronicle.yaml"])
            cpSync(join(root, path), join(scratch, path));
        const schema = join(scratch, "chronicle-server/src/main/resources/db/storage/V1__storage.sql");
        const kotlin = join(scratch, "chronicle-server/src/main/kotlin/example");
        mkdirSync(dirname(schema), {recursive:true});
        mkdirSync(kotlin, {recursive:true});
        const sql = "CREATE TABLE public.studies(id int);\nCREATE TABLE public.study_participants(id int);\n";
        writeFileSync(schema, sql);
        const reader = (name, table) => 'class ' + name + ' { fun read() = "SELECT * FROM public.' + table + '" }\n';
        const probe = join(kotlin, "Probe.kt");
        writeFileSync(join(kotlin, "Existing.kt"), reader("Existing", "studies"));

        await serve(scratch, async url => {
            await scan(() => page.goto(url));
            await scan(() => page.locator("#kind").selectOption("unresolved"));
            assert.match(await page.locator("#status").innerText(), /unresolved/i);
            assert.match(await page.locator("#condition").innerText(), /missing mobile sources/i);
            await scan(() => page.locator("#kind").selectOption("read"));
            const search = term => scan(() => query.fill(term));
            const repeat = () => scan(() => query.press("Enter"));
            const readers = async (...names) => assert.deepEqual(
                (await page.locator("#list .to").allTextContents()).sort(), names.sort());
            await search("studies");
            await readers("Existing.read");
            writeFileSync(probe, reader("Probe", "studies"));
            await repeat();
            await readers("Existing.read", "Probe.read");
            await rows.filter({hasText:"Probe.read"}).press("Enter");
            assert(await page.locator("#list button[aria-pressed=true]:focus").count());
            const link = page.url();
            assert.match(await source.getAttribute("href"), /\/source\/.*Probe\.kt\?v=\w+#L1$/);

            const stale = await browser.newPage();
            await stale.goto(link);
            const oldSource = stale.locator("#evidence a");
            await oldSource.waitFor();
            writeFileSync(probe, "// unrelated edit <img>\n" + reader("Probe", "studies"));
            await oldSource.click();
            assert.match(await stale.locator("body").innerText(), /source changed/i);
            await stale.close();
            await repeat();
            await readers("Existing.read", "Probe.read");
            assert.equal(page.url(), link);
            assert.match(await source.getAttribute("href"), /Probe\.kt\?v=\w+#L2$/);
            const detail = await browser.newPage();
            await detail.goto(link);
            await detail.locator('#evidence a[href*="Probe.kt?"][href$="#L2"]').click();
            assert.match(await detail.locator("#L2").innerText(), /FROM public.studies/);
            assert.equal(await detail.locator("img").count(), 0);
            await detail.close();
            const earlier = await browser.newPage();
            await earlier.goto(link);
            const earlierSource = earlier.locator("#evidence a");
            await earlierSource.waitFor();

            writeFileSync(probe, reader("Probe", "study_participants"));
            await repeat();
            await readers("Existing.read");
            await earlierSource.click();
            assert.match(await earlier.locator("body").innerText(), /source changed/i);
            await earlier.close();
            await search("study_participants");
            await readers("Probe.read");
            await scan(() => page.locator("#from").click());
            assert.equal(await query.inputValue(), "study_participants");
            await readers("Probe.read");
            const removed = await browser.newPage();
            const saved = await source.getAttribute("href");
            unlinkSync(probe);
            await repeat();
            await removed.goto(new URL(saved, url).href);
            assert.match(await removed.locator("body").innerText(), /source changed/i);
            await removed.close();
            await readers();
            assert.equal(await source.count(), 0);

            await search("studies");
            await readers("Existing.read");
            unlinkSync(schema);
            await scan(() => query.press("Enter"), "error");
            await readers();
            assert.equal(await source.count(), 0);
            assert.equal(await page.locator("#stats").textContent(), "");
            writeFileSync(schema, sql);
            await repeat();
            await readers("Existing.read");
            await page.goto(link);
            await page.getByText(/no longer exists/i).waitFor();
            assert.equal(await source.count(), 0);

            const impl = readFileSync(join(root, studies), "utf8");
            const read = "SELECT settings_revision FROM studies WHERE study_id = ?";
            assert(impl.includes(read));
            const copy = join(scratch, studies);
            mkdirSync(dirname(copy), {recursive:true});
            writeFileSync(copy, impl);
            await search("StudySnapshotRepository.settingsRevision");
            assert.equal(await page.locator("#from").textContent(), "studies");
            writeFileSync(copy, impl.replace(read, read.replace("FROM studies", "FROM study_participants")));
            await repeat();
            assert.equal(await page.locator("#from").textContent(), "study_participants");
            await readers("StudySnapshotRepository.settingsRevision");
            writeFileSync(copy, impl);
            await repeat();
            assert.equal(await page.locator("#from").textContent(), "studies");
            await readers("StudySnapshotRepository.settingsRevision");
            await scan(() => page.locator("#section").selectOption({label:"PostgreSQL"}));
            await readers("StudySnapshotRepository.settingsRevision");
            await scan(() => page.getByRole("button", {name:"Clear", exact:true}).click());
            await search("<img> no such operation");
            assert.equal(await rows.count(), 0);
            await scan(() => query.press("Escape"));
            assert(await rows.count());
            const ops = "selfhost/chronicle_ops/";
            for (const file of ["storage_files", "release", "key_recovery", "key_readiness", "database_identity", "update", "slh_signature", "restore"]) {
                cpSync(join(root, ops + file + ".py"), join(scratch, ops + file + ".py"));
            }
            for (const [owner, action, before, after, oldTarget, newTarget] of [
                ["restore.Restore.execute", "unlink", 'prefix=".reviewed-restore."', 'prefix=".reviewed-test."', ".reviewed-restore.", ".reviewed-test."],
                ["update.download_assets", "open xb", 'ROTATED_KEY_ASSET = "release-signing.pub"', 'ROTATED_KEY_ASSET = "new-release.pub"', "/release-signing.pub", "/new-release.pub"],
                ["update.download_assets", "open xb", "releases_root(selfhost) / RELEASES_DIRECTORY", "releases_root(selfhost) / 'staged'",
                    "/chronicle-releases/{release.tag_name#v}.{attempt}/", "/staged/{release.tag_name#v}.{attempt}/"],
                ["storage_files.control", "rename destination if retire", "'pg_control.old'", "'other.old'", "/pg_control.old", "/other.old"],
                ["storage_files.remove", "rmtree", "shutil.rmtree(checked(source))", "shutil.rmtree(checked(live))", "{source}[0]", "{live}[0]"],
                ["key_recovery._files", "link destination", "os.link(staged, live,", "os.link(staged, root / 'other',", "/chronicle-keyring.per", "/other"],
                ["release.install_front_door", "copy2 destination", "copy2(launcher, staged)", "copy2(launcher, front / 'other')", "/.chronicle.release.partial", "/other"],
            ]) {
                const target = join(scratch, ops + owner.split(".")[0] + ".py");
                const original = readFileSync(target, "utf8");
                assert(original.includes(before));
                if (owner === "restore.Restore.execute")
                    await scan(() => page.locator("#kind").selectOption("runtime"));
                else if (await page.locator("#kind").inputValue() === "runtime")
                    await scan(() => page.locator("#kind").selectOption(""));
                await search(action);
                for (const [text, expected, absent] of [
                    [original, oldTarget, newTarget], [original.replace(before, after), newTarget, oldTarget], [original, oldTarget, newTarget],
                ]) {
                    writeFileSync(target, text);
                    await repeat();
                    const cli = JSON.parse(execFileSync("python3", ["-B", "scripts/generate-chronicle-contracts.py",
                        "--graph", owner], {cwd:scratch, encoding:"utf8"}));
                    const destinations = cli.filter(e => e.when === action &&
                        (e.from === owner || e.from === owner + " [" + e.to + "]")).map(e => e.to);
                    const displayed = rows.filter({hasText:owner}).filter({hasText:action});
                    assert(destinations.some(n => n.includes(expected)) && !destinations.some(n => n.includes(absent)), owner);
                    assert(await displayed.filter({hasText:expected}).count(), owner);
                    assert.equal(await displayed.filter({hasText:absent}).count(), 0, owner);
                }
                console.log("CLI and open explorer redirect and revert passed", owner, action);
            }
            // Work on the actual symbolic storage calls, never a device or credential.
            const java = "chronicle/app/src/main/java/com/openlattice/chronicle/";
            const authorization = java + "preferences/StudyModuleAuthorization.kt";
            const enrollment = "chronicle-ios/chronicle/Models/Enrollment.swift";
            const android = "Android.SharedPreferences.applied_operational_modules";
            const ios = "iOS.Keychain.UploadServerCredentialStore.service";
            for (const file of [authorization, java + "collection/state/LocalSourceIdMigration.kt", enrollment]) {
                if (existsSync(join(root, file))) cpSync(join(root, file), join(scratch, file));
            }
            await scan(() => page.locator("#kind").selectOption("read"));
            for (const [file, store, method, owner] of [
                [authorization, android, "getStringSet", "AppliedOperationalModules.load"],
                [enrollment, ios, "SecItemCopyMatching", "UploadServerCredentialStore.apiKey"],
            ]) {
                const target = join(scratch, file);
                if (!existsSync(target)) {
                    console.log("Missing optional source", file);
                    continue;
                }
                const original = readFileSync(target, "utf8");
                const hit = rows.filter({hasText:owner});
                const stores = file === enrollment ? [store, store + ".{baseQuery.account}"] : [store];
                const verifyStores = async () => assert.deepEqual(
                    (await hit.locator("span:first-of-type").allTextContents()).sort(),
                    stores.map(name => name + " → "), owner);
                await search(store);
                await verifyStores();
                writeFileSync(target, original.replace(method + "(", "unrelatedOperation("));
                await repeat();
                assert.equal(await hit.count(), 0);
                writeFileSync(target, original);
                await repeat();
                await verifyStores();
                console.log("Warm mobile read removed and restored", owner);
            }
            // The same query in a still-open tab and a new CLI process must track source edits.
            const gate = java + "collection/state/ResearchPersistenceGate.kt";
            const hardStop = java + "collection/state/CollectionHardStop.kt";
            const storage = "chronicle/collection-base/src/main/java/com/openlattice/chronicle/storage/";
            for (const file of [storage + "UploadQueueTable.kt", storage + "UserQueueEntry.kt"]) {
                if (existsSync(join(root, file))) cpSync(join(root, file), join(scratch, file));
            }
            const iosView = "chronicle-ios/chronicle/ViewModels/EnrollmentViewModel.swift";
            const fence = java + "collection/state/ResearchErasureFence.kt";
            const prefs = java.replace("/app/", "/collection-contracts/") + "preferences/EncryptedPrefsHelper.kt";
            for (const file of [java + "preferences/EnrollmentSettings.kt", "chronicle-ios/chronicle/Models/UserSettingsKeys.swift",
                java.replace("/app/", "/collection-core/") + "collection/state/CollectionStateMachine.kt",
                "chronicle-models/src/main/kotlin/com/openlattice/chronicle/collection/AndroidCollectionSource.kt"])
                if (existsSync(join(root, file))) cpSync(join(root, file), join(scratch, file));
            const jwt = "chronicle-server/src/main/kotlin/com/openlattice/chronicle/authorization/JwtBlocklist.kt";
            const compliance = "chronicle-web/src/modern/components/compliance-count.tsx";
            const ingress = "selfhost/chronicle_ops/ingress.py";
            writeFileSync(schema, sql + "CREATE TABLE jwt_session_states(id int); CREATE TABLE jwt_session_state(id int);\n");
            for (const [file, kind, node, owner, before, after] of [
                [fence, "write", "Android.SharedPreferences.research_erasure_fence.stopped_at:android_battery:frame",
                    "Editor.closeStop", '"stopped_at:"', '"paused:"'],
                [prefs, "read", "Android.SharedPreferences.chronicle_encrypted_prefs.mobileReminderRequestCodes",
                    "getMobileReminderRequestCodes", "chronicle_encrypted_prefs", "other_prefs"],
                [iosView, "call", "iOS/chronicle/UploadServerStore.existingTargetId", "EnrollmentViewModel.complete",
                    "existingTargetId(", "unknown("],
                [jwt, "read", "jwt_session_states", "JwtBlocklist.readState", '"public.jwt_session_states"', '"public.studies"'],
                [compliance, "read", "localStorage:chronicle.compliance-seen.{studyId}", "compliance-count.readSeen",
                    "getItem(SEEN_KEY_PREFIX", "getItem('different.'"],
                [ops + "image_signatures.py", "read", "file:$bundle/{mapping:kind=provenance}",
                    "image_signatures.verify_bundle", "'provenance':", "'source':"],
                [ingress, "write", "file:$state/tls/.chronicle-ingress-closed", "ingress.close_ingress",
                    ".chronicle-ingress-closed", ".changed-marker"],
                [hardStop, "write", "Android.userQueue", "CollectionHardStop.clearQueues",
                    '"backup_payload" -> Unit', '"backup_payload", "userQueue" -> Unit'],
                [gate, "call", "Android/app/AppliedOperationalModules.load", "ResearchPersistenceGate.captureStudyEnabledObservation",
                    "AppliedOperationalModules.load(", "Other.load("],
                [enrollment, "call", "iOS/chronicle/UploadServerCredentialStore.apiKey", "UploadServerTarget.apiKey",
                    "UploadServerCredentialStore.apiKey(", "Other.apiKey("],
            ]) {
                if (!existsSync(join(root, file)) && [gate, enrollment, hardStop, prefs, iosView, fence].includes(file)) continue;
                const target = join(scratch, file);
                const original = readFileSync(join(root, file), "utf8");
                assert(original.includes(before));
                mkdirSync(dirname(target), {recursive:true});
                writeFileSync(target, original);
                if (await page.locator("#kind").inputValue() !== kind)
                    await scan(() => page.locator("#kind").selectOption(kind));
                await search(node);
                const compare = async count => {
                    const cli = JSON.parse(execFileSync("python3", ["-B", "scripts/generate-chronicle-contracts.py",
                        "--graph", node], {cwd:scratch, encoding:"utf8"}));
                    const matchesOwner = n => n.endsWith(owner) || n === owner + " [" + node + "]";
                    assert.equal(cli.filter(e => e.kind === kind && [e.from,e.to].includes(node) && [e.from,e.to].some(matchesOwner)).length,
                        count, "CLI " + owner);
                    assert.equal(await rows.filter({hasText:node}).filter({hasText:owner}).count(), count, "Explorer " + owner);
                };
                await compare(1);
                writeFileSync(target, original.replace(before, after));
                await repeat();
                await compare(0);
                writeFileSync(target, original);
                await repeat();
                await compare(1);
                console.log("CLI and open explorer edit and revert passed", owner);
            }
            // The file is chosen at the shell call, several hundred lines after the Python writer.
            const publish = join(scratch, "scripts/publish-images.sh");
            const script = readFileSync(join(root, "scripts/publish-images.sh"), "utf8");
            cpSync(join(root, ops + "receipts.py"), join(scratch, ops + "receipts.py"));
            const file = "{shell:root}/build/releases/chronicle-frontend-vulnerabilities-{shell:release#v}.json";
            await scan(() => page.locator("#kind").selectOption("call"));
            await search("publish-images.sh@");
            for (const [text, target] of [
                [script, file],
                [script.replace("chronicle-frontend-vulnerabilities-", "report-"), file.replace("chronicle-frontend-vulnerabilities-", "report-")],
                [script.replace('\nscan_publication_source "$sca_evidence"', '\nscan_publication_source "$(choose)"'), "{shell:evidence}"],
                [script.replace('snapshot reports\n', 'snapshot reports\n  evidence="$(choose)"\n'), "{shell:evidence}"],
                [script, file],
            ]) {
                writeFileSync(publish, text);
                await repeat();
                const cli = JSON.parse(execFileSync("python3", ["-B", "scripts/generate-chronicle-contracts.py",
                    "--graph", "receipts.write_json"], {cwd:scratch, encoding:"utf8"}));
                const writer = "receipts.write_json [file:" + target + "]";
                assert.deepEqual(cli.filter(e => e.file === "scripts/publish-images.sh").map(e => e.to), [writer]);
                assert.deepEqual(cli.filter(e => e.from === writer).map(e => e.to), ["file:" + target]);
                assert.deepEqual(await rows.filter({hasText:"receipts.write_json"}).locator(".to").allTextContents(), [writer]);
            }
            console.log("CLI and open explorer followed caller edit, unsupported input, shadow and revert");
            const rotation = "selfhost/rotate-secret.sh";
            const shell = readFileSync(join(root, rotation), "utf8");
            cpSync(join(root, ops + "envfile.py"), join(scratch, ops + "envfile.py"));
            cpSync(join(root, "selfhost/rotation-http.sh"), join(scratch, "selfhost/rotation-http.sh"));
            const savedEnv = "file:{shell:rotate-secret.sh:STATE_ROOT}/.chronicle-secret-rotation/old.env";
            const unknownEnv = "file:{shell:rotate-secret.sh:ROTATION_DIR}/old.env";
            await scan(() => page.locator("#kind").selectOption("read"));
            await search("old.env");
            for (const [text, expected] of [
                [shell, savedEnv],
                [shell.replace(".chronicle-secret-rotation", ".redirect"), savedEnv.replace(".chronicle-secret-rotation", ".redirect")],
                [shell.replace('recover) ROTATION_HANDLER=recover_transaction', 'recover) ROTATION_HANDLER="$(choose)"'), unknownEnv],
                [shell.replace("recover_transaction() {", 'recover_transaction() {\n  local ROTATION_DIR="$(choose)"'), unknownEnv],
                [shell, savedEnv],
            ]) {
                writeFileSync(join(scratch, rotation), text);
                await repeat();
                const cli = JSON.parse(execFileSync("python3", ["-B", "scripts/generate-chronicle-contracts.py",
                    "--graph", "envfile.read_env"], {cwd:scratch, encoding:"utf8"}));
                assert.deepEqual(cli.filter(e => e.kind === "read" && e.from.endsWith("/old.env")).map(e => e.from), [expected]);
                assert.deepEqual(await rows.filter({hasText:"envfile.read_env"}).locator("span:first-of-type").allTextContents(),
                    [expected + " → "]);
            }
            console.log("CLI and open explorer followed rotation dispatch, redirect, unknown handler, shadow and revert");
            const image = "selfhost/backup-image/";
            for (const path of ["backup.sh", "selfcheck.sh", "selfcheck.py", "env.sh"].map(name => image + name)
                .concat(["selfhost/Dockerfile.backup", ops + "dump.py", ops + "images.py", "selfhost/overlays/backups.yml"]))
                cpSync(join(root, path), join(scratch, path));
            const backup = join(scratch, image + "backup.sh");
            const original = readFileSync(backup, "utf8");
            const overlay = join(scratch, "selfhost/overlays/backups.yml");
            const settings = readFileSync(overlay, "utf8");
            await scan(() => page.locator("#kind").selectOption("write"));
            await search("dump.stamp_backup");
            for (const [text, prefix, database = "chronicle"] of [
                [original, ""],
                [original, "", "otherdb"],
                [original.replaceAll('LAST_FILENAME="${DB}-', 'LAST_FILENAME="copy-${DB}-'), "copy-"],
                [original.replace('"$stage/$LAST_FILENAME"', '"$(unknown)"'), null],
                [original, ""],
            ]) {
                writeFileSync(backup, text);
                writeFileSync(overlay, settings.replace("POSTGRES_DB:-chronicle", "POSTGRES_DB:-" + database));
                await repeat();
                const cli = JSON.parse(execFileSync("python3", ["-B", "scripts/generate-chronicle-contracts.py",
                    "--graph", "dump.stamp_backup"], {cwd:scratch, encoding:"utf8"}));
                const paths = prefix === null ? [] : [database, "{shell:backup.sh:DB}"].flatMap(db =>
                    ["", "-{shell:backup.sh:collision}"].map(suffix =>
                        "file:/backups/.backup-stage/last/" + prefix + db + "-{shell:backup.sh:stamp}"
                        + suffix + ".sql.gz.partial.release.partial"));
                const scheduled = p => p.startsWith("file:/backups/") && p.endsWith(".sql.gz.partial.release.partial");
                assert.deepEqual(cli.filter(e => e.kind === "write" && e.when === "open xb" && scheduled(e.to)).map(e => e.to).sort(), paths.sort());
                assert.deepEqual((await rows.filter({hasText:"open xb"}).locator(".to").allTextContents()).filter(scheduled).sort(), paths);
                assert(await rows.filter({hasText:"{selfcheck.main:args[2]}"}).count());
            }
            console.log("CLI and open explorer followed scheduled backup names, unknown input and revert");
            await scan(() => page.locator("#kind").selectOption("read"));
            const driver = "tests/smoke/selfhost_smoke.py";
            for (const path of [driver, "tests/smoke/selfhost-release-smoke.sh", ops + "mobile_canary.py"])
                cpSync(join(root, path), join(scratch, path));
            const plan = readFileSync(join(root, driver), "utf8");
            const roots = ["{shell:SELFHOST_SMOKE_ROOT}/run.{temporary}",
                "{shell:ROOT_DIR}/build/operator-test-runs/selfhost-release-smoke/run.{temporary}"];
            await search("{shell:");
            const predicate = "d['name'] in names";
            const others = ["disk", "credentials", "certificates"];
            const allWorkers = ["restore", ...others];
            const otherSnapshots = [...others, "guard", "container-audit", "k6"];
            const snapshots = ["restore", ...otherSnapshots];
            for (const [text, verifiers, monitors] of [
                [plan, allWorkers, snapshots],
                [plan.replace(predicate, predicate + " and d['name'] != 'restore'"), others, otherSnapshots],
                [plan.replace(predicate, predicate + " and enabled(d)"), [], []],
                [plan, allWorkers, snapshots],
                [plan.replace("return names", "return [n for n in names if n != 'restore']"), others, otherSnapshots],
                [plan.replace("return names", "return unknown()"), [], []],
                [plan.replace("name='restore'", "name='redirect'"), ["redirect", ...others], ["redirect", ...otherSnapshots]],
                [plan.replace("function='drill_restore'", "function='drill_container_audit'"), others, snapshots],
                [plan.replace("function='drill_restore'", "function=choose()"), others, snapshots],
                [plan, allWorkers, snapshots],
            ]) {
                writeFileSync(join(scratch, driver), text);
                await repeat();
                for (const [owner, suffix, fallback, workers] of [
                    ["mobile_canary.load_canary", "/mobile-canary.{temporary}/recipe.json", ["{shell:RUN_DIR}", ...roots], verifiers],
                    ["envfile.read_env", "/install/selfhost/.env", ["{shell:BASE_RUN_DIR}/{shell:DRILL}"], monitors],
                ]) {
                    const cli = JSON.parse(execFileSync("python3", ["-B", "scripts/generate-chronicle-contracts.py",
                        "--graph", owner], {cwd:scratch, encoding:"utf8"}));
                    const expected = [...fallback, ...roots.flatMap(dir => workers.map(name => dir + "/" + name))]
                        .map(dir => "file:" + dir + suffix).sort();
                    assert.deepEqual(cli.filter(e => e.kind === "read" && e.from.endsWith(suffix))
                        .map(e => e.from).sort(), expected);
                    const displayed = rows.filter({hasText:owner}).filter({hasText:suffix}).locator("span:first-of-type");
                    assert.deepEqual((await displayed.allTextContents()).sort(), expected.map(path => path + " → "));
                }
            }
            console.log("CLI and open explorer followed worker plan, exclusion, unsupported filter, rename, redirect, unknown mapping and revert");
            console.log("Warm add, move, redirect, removal, failed scan, recovery and stale link passed");
        });
    } finally {
        rmSync(scratch, {recursive:true, force:true});
    }

    await serve(root, async url => {
        await scan(() => page.goto(url));
        const inventory = await page.locator("#stats").textContent();
        assert.match(inventory, /[1-9]\d* reads/);
        assert.match(inventory, /[1-9]\d* writes/);
        assert.match(inventory, /[1-9]\d* runtime selectors across [1-9]\d* source lines/);
        await scan(() => page.locator("#kind").selectOption("uncertain"));
        const uncertain = await rows.count();
        assert(uncertain > 0);
        assert.equal(await rows.locator("small").filter({hasText:/unresolved|runtime selector/i}).count(), uncertain);
        assert((await page.locator("#stats span").allTextContents()).includes(uncertain + " relationships with uncertain targets"));
        await scan(() => page.locator("#kind").selectOption("runtime"));
        assert.match(await page.locator("#status").textContent(), /Runtime selector/);
        assert(await rows.count());
        await scan(() => page.locator("#kind").selectOption("read"));
        for (const width of [1280, 390, 320]) {
            await page.setViewportSize({width, height:850});
            await page.locator("#next").click();
            await page.locator("#previous").click();
            await rows.last().press("Enter");
            assert.equal(await page.locator("#list [aria-pressed=true]").count(), 1);
            assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
            assert.match(await source.getAttribute("href"), /^\/source\/.+#L\d+$/);
        }
        console.log("Current checkout at 1280, 390 and 320 px", inventory);
    });
    assert.deepEqual(errors, []);
} finally {
    await browser.close();
}
