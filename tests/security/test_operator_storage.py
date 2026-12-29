"""Storage paths come from the current Python sources, never operator state."""
import runpy
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
graph = runpy.run_path(str(ROOT / "scripts/generate-chronicle-contracts.py"))
operators = graph["local_storage_dependencies"]._operator
query = graph["explorer"].query


class OperatorGraphTest(unittest.TestCase):
    def test_real_operations(self):
        edges = list(operators(ROOT))
        marker = "file:$state/tls/.chronicle-ingress-closed"
        self.assertTrue({"ingress.close_ingress", "ingress.open_ingress"} <=
                        {e["from"].split(" [file:")[0] for e in query(edges, marker, "upstream", False)})
        journal = "file:$state/.chronicle-database/storage-move.json"
        for direction in ("upstream", "downstream"):
            self.assertTrue(any("storage_move." in (e["from"] + e["to"])
                                for e in query(edges, journal, direction, True)), direction)

    def test_runtime_paths_are_connected_but_unknowns_stay_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "selfhost/chronicle_ops/state.py"
            source.parent.mkdir(parents=True)
            for prefix in ("report", "moved", "report"):
                source.write_text("def write(root, job): (root / f'report-{job}.json').write_text('')\n"
                                  f"def read(root, job): return (root / f'{prefix}-{{job}}.json').read_text()\n"
                                  "def opaque(arg): return arg.read_text()\n"
                                  "def unknown(): return choose().read_text()\n")
                edges = list(operators(root))
                node = "file:$root/report-{job}.json"
                self.assertEqual({e["from"] for e in query(edges, node, "upstream", False) if e.get("runtime")},
                                 {"state.write"})
                self.assertEqual({e["to"] for e in query(edges, node, "downstream", False) if e.get("runtime")},
                                 {"state.read"} if prefix == "report" else set())
                self.assertEqual({e["to"] for e in edges if e["kind"] == "unresolved"}, {"state.opaque", "state.unknown"})

    def test_dispatch_guard_and_journal_selectors(self):
        edges = list(operators(ROOT))
        writes = query(edges, "storage_files.control", "downstream", False)
        self.assertEqual({e["when"] for e in writes if e["when"].startswith("rename destination")},
                         {"rename destination if retire", "rename destination if not retire"})
        for caller, expected in (("storage_move.recover", "not retire"), ("storage_move.copy_and_switch", "retire")):
            effects = query(edges, caller, "downstream", True)
            self.assertEqual({e["when"] for e in effects if e["when"].startswith("rename destination if ")},
                             {"rename destination if " + expected})
        self.assertTrue(any(e["kind"] == "read" and "journal.sources[0].root[0]" in e["from"] and "pg_control" in e["from"]
                            for e in edges))
        self.assertTrue(any(e["when"] == "rsync source" and "journal.sources" in e["from"] for e in
                            query(edges, "storage_move.copy_and_switch", "upstream", True)))

    def test_receipt_pruning_follows_current_membership(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "selfhost/chronicle_ops/jobs.py"
            source.parent.mkdir(parents=True)
            for name in ("run", "other", "run"):
                source.write_text(f"MORE = frozenset(('{name}',))\nALLOWED = frozenset({{'status'}} | MORE)\n"
                                  "def prune(job):\n    if job in ALLOWED:\n        for p in Path('root').glob(f'*-{job}.json'):\n"
                                  "            p.unlink()\n"
                                  "def via(job): prune(job)\n"
                                  "def caller(): via('forbidden'); via('run'); via('other'); via('status')\n")
                self.assertEqual({e["to"] for e in operators(root) if e["kind"] == "write"},
                                 {f"file:root/*-{name}.json", "file:root/*-status.json"})

    def test_forwarded_root_survives_another_concrete_caller(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "selfhost/chronicle_ops/sites.py"
            source.parent.mkdir(parents=True)
            source.write_text("def read(folder): (folder/'.env').read_text()\n"
                              "def via(folder): read(folder)\n"
                              "def captured(folder):\n"
                              "    def callback(): read(folder)\n"
                              "    run_callback(callback)\n"
                              "def run_callback(cb): cb()\n"
                              "def run(): via(Path('alpha')); read(Path('beta')); captured(Path('gamma'))\n")
            self.assertEqual({e["from"] for e in operators(root) if e["kind"] == "read"},
                             {"file:alpha/.env", "file:beta/.env", "file:gamma/.env"})

    def test_config_selection_tracks_allowed_files_and_extra_setting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "selfhost/chronicle_ops/selection.py"
            source.parent.mkdir(parents=True)
            for allowed in ("one.yml", "two.yml", "one.yml"):
                source.write_text(f"ALLOWED = {{'{allowed}'}}\n"
                                  "def selected(values):\n"
                                  "    raw = values.get('FILES', '')\n"
                                  "    items = []\n"
                                  "    for name in raw.split(':'):\n"
                                  "        if (name in ALLOWED or Path(name).is_file()) and name not in items:\n"
                                  "            items.append(name)\n"
                                  "    return items\n"
                                  "def use(names):\n"
                                  "    files = [Path('base') / name for name in names]\n"
                                  "    for path in files:\n        path.read_text()\n"
                                  "def forward(dc, names):\n"
                                  "    def send(values): return listed(lambda: dc(values))\n"
                                  "    return send(names)\n"
                                  "def load(values): forward(lambda selection: use(selection), selected(values))\n")
                files = {e["from"] for e in operators(root) if e["kind"] != "call"}
                self.assertEqual(files, {"file:base/" + allowed, "file:base/{setting:FILES}"})

    def test_ci_inventory_preserves_explicit_source_and_standalone_argument(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            script = root / "scripts/local-ci.sh"
            helper = root / "tests/security/lib/selfhost-python.sh"
            scan = root / "scripts/scan-selfhost-release-images.sh"
            for path in (script, helper, scan, root / "scripts/check-runtime-images.py",
                         root / "selfhost/chronicle_ops/images.py", root / "selfhost/chronicle_ops/envfile.py"):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text((ROOT / path.relative_to(root)).read_text())
            original = script.read_text()
            forward = helper.read_text()

            def check(routes):
                edges = list(operators(root))
                seen = {e["from"] for e in edges if e["kind"] == "read" and e["to"].startswith("images.bundle_config")}
                self.assertIn("file:{args.inventory}/docker-compose.yml", seen)
                self.assertIn("file:{shell:inventory}/docker-compose.yml", seen)
                paths = {e["from"] for e in edges if e["kind"] == "read" and
                         "CHRONICLE_IMAGE_GATE_SOURCE" in e["from"]}
                self.assertEqual(paths, {"file:{shell:local-ci.sh:CHRONICLE_IMAGE_GATE_SOURCE}/" + base + "/" + file
                                         for base in routes for file in (".env.example", "docker-compose.yml", "overlays/*.yml")})
                for base, origin in routes.items():
                    self.assertIn("file:" + base + "/docker-compose.yml", seen)
                    self.assertTrue(any(e["kind"] == "call" and e["file"] == "scripts/local-ci.sh" and
                                        origin in e["from"] and "/" + base + "/docker-compose.yml" in e["from"] for e in edges))

            scan_route = "scan-selfhost-release-images.sh"
            checker = "check-runtime-images.main"
            split = original.replace('--inventory "$source/selfhost"', '--inventory "$source/alternate"', 1)
            script.write_text(split)
            check({"selfhost": checker, "alternate": scan_route})
            helper.write_text(forward.replace('python3 -s "$@"', 'python3 -s "$2"'))
            check({"alternate": scan_route})
            helper.write_text(forward)
            script.write_text(split.replace('--inventory "$source/alternate"', '--inventory "$(choose)"'))
            check({"selfhost": checker})
            script.write_text(split.replace('  if [[ "${CHRONICLE_IMAGE_GATE_RUNTIME:-0}"',
                                            '  source="$(choose)"\n  if [[ "${CHRONICLE_IMAGE_GATE_RUNTIME:-0}"'))
            check({})
            script.write_text(original)
            check({"selfhost": scan_route})

    def test_source_globs(self):
        work = ROOT / ".work"
        work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp:
            root = Path(tmp)
            for path in ("selfhost/chronicle_ops/config_inventory.py", "selfhost/chronicle_ops/migrations.py",
                         "selfhost/chronicle_ops/images.py", "selfhost/chronicle_ops/verify.py", "selfhost/verify-config.sh",
                         "scripts/check-runtime-images.py", "scripts/build-storage-postgres.py"):
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_text((ROOT / path).read_text())
            files = {"selfhost/overlays/new.yml": {"images.bundle_config", "config_inventory.undocumented_runtime_settings",
                                                     "verify.service_contract_violations"},
                     "selfhost/docker-compose.yml": {"verify.service_contract_violations", "images.bundle_config",
                                                     "config_inventory.undocumented_runtime_settings",
                                                     "migrations.require_database_volume_continuity"},
                     "selfhost/chronicle_ops/new.py": {"config_inventory.proxy_violations", "config_inventory.undocumented_runtime_settings"},
                     "chronicle-server/src/main/resources/db/migration/nested/V42__new.sql": {"migrations.migration_hashes"}}
            for path in files:
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).touch()
            edges = list(operators(root))
            for path, owners in files.items():
                self.assertEqual({e["to"] for e in edges if e["from"] == "file:" + path}, owners, path)
            (root / "selfhost/verify-config.sh").write_text("")
            (root / "selfhost/overlays/new.yml").rename(root / "selfhost/overlays/replaced.yml")
            edges = list(operators(root))
            self.assertEqual({e["to"] for e in edges if e["from"] == "file:selfhost/overlays/replaced.yml"},
                             {"images.bundle_config"})
            self.assertFalse(any(e["from"] in {"file:selfhost/overlays/new.yml", "file:selfhost/chronicle_ops/new.py"}
                                 for e in edges))
            self.assertTrue(any("chronicle_ops/*.py" in e["from"] and e.get("runtime") for e in edges))

    def test_concrete_release_caller_and_runtime_files(self):
        edges = list(operators(ROOT))
        fence = "file:$bundle/selfhost/caddy/snippets.caddy"
        for direction in ("upstream", "downstream"):
            self.assertTrue(any("build-selfhost-release.render_bundle" in (e["from"], e["to"])
                                for e in query(edges, fence, direction, True)))
        reads = {e["from"] for e in edges if e["kind"] == "read"}
        self.assertIn("file:/run/chronicle-keyring/candidate", reads)
        self.assertIn("file:/proc/meminfo", reads)
        self.assertTrue(any(e.get("runtime") and "{environment:CHRONICLE_MEMINFO}" in e["from"] for e in edges))
        inventory = [e for e in edges if e["to"] == "config_inventory.undocumented_runtime_settings"]
        self.assertTrue(any("chronicle_ops/*.py" in e["from"] for e in inventory))
        for site in {e["line"] for e in inventory if "chronicle_ops/*.py" in e["from"]}:
            self.assertFalse(any(e["line"] == site and "*.sh" in e["from"] for e in inventory))

    def test_shell_callers_and_runtime_selection(self):
        edges = list(operators(ROOT))
        for owner, expected in [
            ("mobile_canary.load_canary", "{shell:RUN_DIR}/mobile-canary.{temporary}/recipe.json"),
            ("slh_signature.verify", "build/releases/chronicle-selfhost-{shell:release#v}.tar.gz.sha256.slh-dsa"),
            ("slh_signature.verify", "{shell:candidate_dir}/chronicle-selfhost-{shell:release#v}.tar.gz.sha256"),
            ("upgrade.Upgrade.migrate_settings", "{setting:COMPOSE_FILE}"),
            ("migrations.<module>", "{shell:root}/build/releases/chronicle-selfhost-{shell:release#v}.promoted-manifest.json"),
            ("verify.service_contract_violations", "selfhost/overlays/*.yml"),
        ]:
            with self.subTest(owner=owner, expected=expected):
                self.assertTrue(any(e.get("runtime") and e["to"].startswith(owner)
                                    and expected in e["from"] for e in edges))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            module = "selfhost/chronicle_ops/mobile_canary.py"
            shell = "tests/smoke/selfhost-release-smoke.sh"
            for name in (module, shell):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text((ROOT / name).read_text())
            for filename in ("renamed.json", "recipe.json"):
                (root / shell).write_text((ROOT / shell).read_text().replace("recipe.json", filename))
                edges = list(operators(root))
                self.assertEqual({e["from"].split(" in ")[0] for e in edges if e["to"].startswith("mobile_canary.load_canary")},
                                 {"file:" + base + "/mobile-canary.{temporary}/" + filename for base in (
                                     "{shell:RUN_DIR}", "{shell:SELFHOST_SMOKE_ROOT}/run.{temporary}",
                                     "{shell:ROOT_DIR}/build/operator-test-runs/selfhost-release-smoke/run.{temporary}")})
                self.assertTrue(any(e["kind"] == "call" and e["file"] == shell for e in edges))

    def test_smoke_worker_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            shell = root / "tests/smoke/selfhost-release-smoke.sh"
            driver = root / "tests/smoke/selfhost_smoke.py"
            for path in (shell, driver, root / "selfhost/chronicle_ops/mobile_canary.py",
                         root / "selfhost/chronicle_ops/envfile.py"):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text((ROOT / path.relative_to(root)).read_text())
            source, plan = shell.read_text(), driver.read_text()
            canary = {"restore", "disk", "credentials", "certificates"}
            snapshots = canary | {"guard", "container-audit", "k6"}
            roots = ("{shell:SELFHOST_SMOKE_ROOT}", "{shell:ROOT_DIR}/build/operator-test-runs/selfhost-release-smoke")

            def check(verifiers, monitors):
                paths = {e["from"] for e in operators(root) if e["kind"] == "read"}
                for workers, suffix in ((verifiers, "/mobile-canary.{temporary}/recipe.json"),
                                        (monitors, "/install/selfhost/.env")):
                    self.assertEqual({p for p in paths if "/run.{temporary}/" in p and p.endswith(suffix)
                                      and p.split("/run.{temporary}", 1)[1] != suffix},
                                     {f"file:{base}/run.{{temporary}}/{worker}{suffix}"
                                      for base in roots for worker in workers})
                self.assertIn("file:{shell:RUN_DIR}/mobile-canary.{temporary}/recipe.json", paths)
                self.assertIn("file:{shell:BASE_RUN_DIR}/{shell:DRILL}/install/selfhost/.env", paths)

            check(canary, snapshots)
            predicate = "d['name'] in names"
            driver.write_text(plan.replace(predicate, predicate + " and d['name'] != 'restore'"))
            check(canary - {"restore"}, snapshots - {"restore"})
            driver.write_text(plan.replace(predicate, predicate + " if d['name'] not in {'disk', 'guard'}"))
            check(canary - {"disk"}, snapshots - {"disk", "guard"})
            driver.write_text(plan.replace(predicate, predicate + " and enabled(d)"))
            check(set(), set())
            driver.write_text(plan.replace("return names", "return [n for n in names if n != 'restore']"))
            check(canary - {"restore"}, snapshots - {"restore"})
            driver.write_text(plan.replace("return names", "return unknown()"))
            check(set(), set())
            driver.write_text(plan.replace("return names", "names = unknown()\n    return names"))
            check(set(), set())
            driver.write_text(plan.replace("select_drills(os.environ)", "unknown()"))
            check(set(), set())
            driver.write_text(plan.replace("select_drills(os.environ)", "['base', 'disk']"))
            check({"disk"}, {"disk"})
            driver.write_text(plan.replace("d['name'] != 'base'", "d['name'] in ('restore', 'guard')"))
            check({"restore"}, {"restore", "guard"})
            driver.write_text(plan.replace("d['name'] != 'base'", "enabled(d)"))
            check(set(), set())
            driver.write_text(plan)
            check(canary, snapshots)
            driver.write_text(plan.replace("name='restore'", "name='redirect'"))
            check(canary - {"restore"} | {"redirect"}, snapshots - {"restore"} | {"redirect"})
            driver.write_text(plan.replace("function='drill_guard', state=SNAPSHOT", "function='drill_guard', state=unknown"))
            check(canary, snapshots - {"guard"})
            driver.write_text(plan.replace("function='drill_restore'", "function=choose()"))
            check(canary - {"restore"}, snapshots)
            driver.write_text(plan.replace("function='drill_guard'", "function='drill_restore'"))
            check(canary | {"guard"}, snapshots)
            driver.write_text(plan.replace("'--drill', drill['name']", "'--drill', unknown()"))
            check(set(), set())
            driver.write_text(plan)
            shell.write_text(source.replace('  SMOKE_WORKER=true', '  DRILL_FUNCTION="$override"\n  SMOKE_WORKER=true'))
            check(set(), snapshots)
            shell.write_text(source)
            check(canary, snapshots)

    def test_inline_python_follows_function_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            script = root / "scripts/publish-images.sh"
            for name in ("scripts/publish-images.sh", "selfhost/chronicle_ops/receipts.py", "selfhost/chronicle_ops/dump.py"):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text((ROOT / name).read_text())
            source = script.read_text()
            invoke = '\nscan_publication_source "$sca_evidence"'
            dest = "{shell:root}/build/releases/chronicle-frontend-vulnerabilities-{shell:release#v}.json"
            for change, expected in (
                (source, {dest}),
                (source.replace("chronicle-frontend-vulnerabilities-", "report-"), {dest.replace("chronicle-frontend-vulnerabilities-", "report-")}),
                (source.replace(invoke, '\nscan_publication_source "alt.json"'), {"alt.json"}),
                (source.replace(invoke, invoke + '\nscan_publication_source "extra.json"'), {dest, "extra.json"}),
                (source.replace(invoke, '\nscan_publication_source "$(unsupported)"'), {"{shell:evidence}"}),
                (source.replace(invoke, '\nsca_evidence="$(unsupported)"' + invoke), {"{shell:sca_evidence}"}),
                (source.replace('snapshot reports\n', 'snapshot reports\n  evidence="$(unsupported)"\n'), {"{shell:evidence}"}),
                (source.replace(invoke, '\n# scan_publication_source "ignored"'), {"{shell:evidence}"}),
                (source, {dest}),
            ):
                script.write_text(change)
                edges = list(operators(root))
                writers = {e["to"] for e in edges if e["kind"] == "call" and e["file"] == "scripts/publish-images.sh"
                           and e["to"].startswith("receipts.write_json")}
                targets = {e["to"] for e in edges if e["kind"] == "write" and e["from"] in writers}
                self.assertEqual(targets, {"file:" + item for item in expected})
                self.assertIn("file:{shell:root}/build/releases/sca-{shell:release#v}/**/*",
                              {e["from"] for e in edges if e["to"].startswith("dump.file_sha256")})

    def test_selfhost_inline_heredocs_follow_script_and_descriptor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for name in ("restore.sh", "rotate-secret.sh", "chronicle_ops/dump.py", "chronicle_ops/receipts.py", "chronicle_ops/envfile.py"):
                path = root / "selfhost" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text((ROOT / path.relative_to(root)).read_text())
            script = root / "selfhost/rotate-secret.sh"
            source = script.read_text()
            for descriptor in (3, 4, 3):
                script.write_text(source.replace('/dev/fd/3 "$backup_keyring"', f'/dev/fd/{descriptor} "$backup_keyring"'))
                edges = list(operators(root))
                keyrings = {e["from"] for e in edges if e["kind"] == "read" and
                            e["to"].startswith("dump.file_sha256") and "chronicle-keyring.per" in e["from"]}
                self.assertEqual(keyrings, {"file:" + base + "/keyring/chronicle-keyring.per"
                                            for base in ("{shell:rotate-secret.sh:CHRONICLE_BACKUP_DIR}",
                                                         "{shell:rotate-secret.sh:STATE_ROOT}/backups")} if descriptor == 3 else set())
                self.assertEqual({e["to"] for e in edges if e["kind"] == "write" and e["file"] == "selfhost/restore.sh"},
                                 {"file:" + base + "/.chronicle-restore-mutation-started"
                                  for base in ("/backups", "{shell:restore.sh:BACKUPS_DIR}")})
                self.assertIn("file:{shell:rotate-secret.sh:STATE_ROOT}/.chronicle-secret-rotation/old.env",
                              {e["from"] for e in edges if e["to"].startswith("envfile.read_env")})

    def test_rotation_dispatch_keeps_only_reaching_bindings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for name in ("rotate-secret.sh", "rotation-http.sh", "chronicle_ops/envfile.py"):
                path = root / "selfhost" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text((ROOT / path.relative_to(root)).read_text())
            script = root / "selfhost/rotate-secret.sh"
            http = root / "selfhost/rotation-http.sh"
            original, grafana = script.read_text(), http.read_text()
            known = "file:{shell:rotate-secret.sh:STATE_ROOT}/.chronicle-secret-rotation/"
            unknown = "file:{shell:rotate-secret.sh:ROTATION_DIR}/"
            handler = "recover) ROTATION_HANDLER=recover_transaction"
            shadow = '  local ROTATION_DIR="$(choose)"'
            for text, expected in (
                (original, {known}),
                (original.replace(".chronicle-secret-rotation", ".redirect"), {known.replace(".chronicle-secret-rotation", ".redirect")}),
                (original.replace(handler, 'recover) ROTATION_HANDLER="$(choose)"'), {unknown}),
                (original.replace('\n"$ROTATION_HANDLER"', '\nunset ROTATION_HANDLER\n"$ROTATION_HANDLER"'), {unknown}),
                (original.replace('\n"$ROTATION_HANDLER"', '\nROTATION_DIR="$override"\n"$ROTATION_HANDLER"'), {unknown}),
                (original.replace("recover_transaction() {", "recover_transaction() {\n" + shadow), {unknown}),
                (original.replace("env_differs_from_saved() {", "env_differs_from_saved() {\n" + shadow), {known, unknown}),
                (original, {known}),
            ):
                script.write_text(text)
                reads = {e["from"] for e in operators(root) if e["kind"] == "read" and e["to"].startswith("envfile.read_env")}
                self.assertEqual(reads, {"file:.env"} | {folder + "old.env" for folder in expected})
            http.write_text(grafana.replace("/old.env", "/other.env"))
            edges = list(operators(root))
            self.assertIn(known + "other.env", {e["from"] for e in edges if e["to"].startswith("envfile.read_env")})
            self.assertTrue(any(e["file"] == "selfhost/rotate-secret.sh" and e["kind"] == "read"
                                and e["from"] == known + "old.env" and e["to"] == "rotate-secret.restore_old_env"
                                for e in edges))
            self.assertEqual({e["from"] for e in edges if e["kind"] == "write" and e["to"] == "file:.env"},
                             {"rotate-secret.restore_old_env", "rotate-secret.env_update"})
            for leaf in ("old-tde-key", "new-tde-key", "phase"):
                self.assertIn(known + leaf, {e["to"] for e in edges if e["kind"] == "write"})
            opens = {e["to"] for e in edges if e["when"] == "os.open O_WRONLY"}
            for stage in ("rollback", "rotation"):
                self.assertIn("file:..env." + stage + "-{pid}", opens)
            self.assertIn(known + ".phase.{pid}", opens)
            self.assertIn("file:.env", {e["from"] for e in edges if e["when"] == "read_text" and e["file"] == "selfhost/rotate-secret.sh"})

    def test_prune_matches_patterns_to_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            script = root / "selfhost/backup-prune-hook.sh"
            script.parent.mkdir()
            original = (ROOT / script.relative_to(root)).read_text()
            overlay = root / "selfhost/overlays/backups.yml"
            overlay.parent.mkdir()
            config = (ROOT / overlay.relative_to(root)).read_text()
            for folder in ("secret-rotation", "moved", "secret-rotation"):
                overlay.write_text(config.replace("/run/chronicle-database/system-id", f"/run/{folder}/system-id"))
                script.write_text(original.replace("secret-rotation", folder))
                edges = list(operators(root))
                for base in ("/backups/", "{shell:backup-prune-hook.sh:BACKUP_DIR}/"):
                    targets = {e["to"] for e in edges if e["kind"] == "write" and e["to"].startswith("file:" + base)}
                    self.assertEqual(targets, {"file:" + base + leaf for leaf in (
                        "pre-adopt-*.sql.gz", "pre-upgrade-*.sql.gz", "pre-restore-*.sql.gz", ".reviewed-restore.*.sql.gz",
                        "pre-upgrade-*.sql.gz.partial", folder + "/*.sql.gz", folder + "/*.sql.gz.partial")})
                locks = {e["from"].split("/")[-1] for e in edges if e["from"].endswith(".lock.dump")}
                self.assertEqual(locks, {".chronicle-upgrade.lock.dump", ".chronicle-restore.lock.dump"})
                self.assertEqual({e["from"] for e in edges if e["from"].endswith(".lock.dump")},
                                 {prefix + "/" + name for name in locks for prefix in (
                                     "file:/run/" + folder, "file:{environment:CHRONICLE_POSTGRES_ID_FILE}/..")})

    def test_managed_restore_argument_follows_compose_entrypoint_and_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for name in ("restore.sh", "docker-compose.yml", "chronicle_ops/dump.py", "chronicle_ops/restore.py", "chronicle_ops/envfile.py"):
                path = root / "selfhost" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text((ROOT / path.relative_to(root)).read_text())
            compose = root / "selfhost/docker-compose.yml"
            launcher = root / "selfhost/chronicle_ops/restore.py"
            script = root / "selfhost/restore.sh"
            config, source, shell = compose.read_text(), launcher.read_text(), script.read_text()
            for prefix, service, derive in (("reviewed-restore", "restore", True), ("pinned", "restore", True),
                                            ("pinned", "other", True), ("pinned", "restore", False),
                                            ("reviewed-restore", "restore", True)):
                script.write_text(shell if derive else shell.replace('$(dirname "${BASH_SOURCE[0]}")', '$(choose)'))
                launcher.write_text(source.replace(".reviewed-restore.", f".{prefix}."))
                compose.write_text(config.replace('"/selfhost/restore.sh"', f'"/selfhost/{service}.sh"'))
                edges = list(operators(root))
                files = {e["from"] for e in edges if e["kind"] == "read"}
                self.assertEqual("file:/selfhost/.env.example" in files, service == "restore" and derive)
                self.assertEqual("file:/release-manifest.json" in files, service == "restore" and derive)
                self.assertIn("file:{shell:restore.sh:RESTORE_SQL_DIR}/.env.example", files)
                reads = {e["from"] for e in edges if e["kind"] == "read" and
                         e["to"].startswith("dump.validate_dump")}
                self.assertIn("file:{shell:restore.sh:RESTORE_FILE}", reads)
                self.assertIn("file:/backups/last/chronicle-latest.sql.gz", reads)
                self.assertEqual({item for item in reads if item.startswith("file:/backups/.")},
                                 {f"file:/backups/.{prefix}.{{temporary}}.sql.gz"} if service == "restore" else set())

    def test_prior_shell_call_sets_monitoring_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            shell = root / "tests/smoke/selfhost-release-smoke.sh"
            env = root / "selfhost/chronicle_ops/envfile.py"
            for path in (shell, env):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text((ROOT / path.relative_to(root)).read_text())
            source = shell.read_text()
            for text, target in (
                (source, "{shell:BASE_RUN_DIR}/{shell:DRILL}/install/selfhost"),
                (source.replace('$RUN_DIR/install/selfhost', '$RUN_DIR/redirect'), "{shell:BASE_RUN_DIR}/{shell:DRILL}/redirect"),
                (source.replace("$BASE_RUN_DIR/$DRILL", "$BASE_RUN_DIR/new-$DRILL"),
                 "{shell:BASE_RUN_DIR}/new-{shell:DRILL}/install/selfhost"),
                (source.replace("    clone_snapshot\n", "    other_call\n"), "{shell:BUNDLE}"),
                (source, "{shell:BASE_RUN_DIR}/{shell:DRILL}/install/selfhost"),
            ):
                shell.write_text(text)
                self.assertEqual({e["from"] for e in operators(root) if e["to"].startswith("envfile.read_env")
                                  and "shell:" in e["from"]}, {"file:" + target + "/.env"})

    def test_inline_python_tracks_release_archive_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for name in ("scripts/build-selfhost-release.py", "selfhost/chronicle_ops/slh_signature.py"):
                (root / name).parent.mkdir(parents=True)
                (root / name).write_text((ROOT / name).read_text())
            target = root / "scripts/publish-images.sh"
            original = (ROOT / "scripts/publish-images.sh").read_text()
            template = 'name="chronicle-selfhost-${release#v}.tar.gz"'
            self.assertIn(template, original)
            for change, expected in (
                ('name="revised-${release#v}.tgz"', 'revised-{shell:release#v}.tgz'),
                ('name="archive-${release%.rc}.zip"', 'archive-{shell:release%.rc}.zip'),
                ('tag="v1.2.3"\n  name="release-${tag#v}.zip"', 'release-1.2.3.zip'),
                ('tag="1.2.3.rc"\n  name="release-${tag%.rc}.zip"', 'release-1.2.3.zip'),
                ('name="archive-${release%%.*}.zip"', '{shell:name}'),
                ('name="archive-$(choose_name).zip"', '{shell:name}'),
                (template, 'chronicle-selfhost-{shell:release#v}.tar.gz'),
            ):
                with self.subTest(change=change):
                    target.write_text(original.replace(template, change))
                    reads = [e for e in operators(root) if e["kind"] == "read" and
                             e["to"].startswith("slh_signature.verify") and "{shell:candidate_dir}" in e["from"]]
                    self.assertEqual({e["from"] for e in reads}, {
                        "file:{shell:candidate_dir}/" + expected + ".sha256" + suffix for suffix in ("", ".slh-dsa")
                    })
                    self.assertTrue(all(e.get("runtime") for e in reads))

    def test_journal_keys_follow_caller_without_payloads(self):
        edges = list(operators(ROOT))
        targets = {e["to"].split(" in ")[0] for e in edges if e["from"].startswith("receipts.publish_journal")
                   and e["when"] == "write_text" and e.get("runtime")}
        self.assertEqual({t.rsplit("/", 1)[1] for t in targets if "restore.lock-" in t},
                         {"owner-pid", "restore-file", "phase", "recovery-owner", "sha256", "restore-review",
                          "database-intent", "database-id"})
        self.assertEqual({t.rsplit("/", 1)[1] for t in targets if "upgrade.lock-" in t}, {"recovery.json"})
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            folder = root / "selfhost/chronicle_ops"
            folder.mkdir(parents=True)
            module = folder / "journal.py"
            for key in ("first", "changed", "first"):
                module.write_text("def save(files):\n    for name, value in files.items():\n"
                                  "        (Path('dir') / name).write_text(value)\n"
                                  f"def caller():\n    save({{'{key}': 'payload'}})\n")
                self.assertEqual({e["to"] for e in operators(root) if e["kind"] == "write"}, {"file:dir/" + key})

    def test_real_file_transfers_and_removal(self):
        edges = list(operators(ROOT))
        def paths(owner, action):
            return {(src, dst) for e in edges if e["when"] == action and e["kind"] != "call"
                    for src, dst in [(e["from"].split(" [file:")[0], e["to"].split(" [file:")[0])] if owner in (src, dst)}
        control = "storage_files.control"
        current = "file:{journal.sources[0].root[0]}/global/pg_control"
        for guard, old, new in (("retire", current, current + ".old"), ("not retire", current + ".old", current)):
            self.assertEqual(paths(control, f"rename source if {guard}"), {(old, control)})
            self.assertEqual(paths(control, f"rename remove if {guard}"), {(control, old)})
            self.assertEqual(paths(control, f"rename destination if {guard}"), {(control, new)})
        remove = "storage_files.remove"
        self.assertEqual(paths(remove, "rmtree"), {(remove, "file:{journal.sources[*].root[0]}")})
        publish = "key_recovery._files"
        self.assertIn((publish, "file:/var/lib/postgresql/tde-keyring/chronicle-keyring.per"),
                      paths(publish, "link destination"))
        self.assertTrue(any(".restore-{digest}" in src for src, _ in paths(publish, "link source")))
        install = "release.install_front_door"
        self.assertIn(("file:{recovery.front_door}/chronicle", install), paths(install, "copy2 source"))
        self.assertIn((install, "file:{recovery.front_door}/.chronicle.release.partial"), paths(install, "copy2 destination"))

    def test_shell_positions_and_switches_follow_the_caller(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            module = root / "selfhost/chronicle_ops/reader.py"
            script = root / "scripts/publish-images.sh"
            wrapper = root / "selfhost/restore.sh"
            module.parent.mkdir(parents=True)
            script.parent.mkdir()
            module.write_text("def read(path): return Path(path).read_text()\n"
                              "if sys.argv[1] == '--first': read(sys.argv[2])\n"
                              "elif sys.argv[1] == '--second': read(sys.argv[3])\n")
            script.write_text("python3 - \"$skip\" \"$source\" \"$other\" <<'PY'\n"
                              "from chronicle_ops.reader import read\n"
                              "a, b = sys.argv[2:]\nread(a)\nPY\n")
            for flag, arg in (("first", "left"), ("second", "right"), ("first", "left")):
                wrapper.write_text("check() {\n  python3 -m chronicle_ops.reader \"$@\"\n}\n"
                                   f'check --{flag} "$left" "$right"\n')
                edges = list(operators(root))
                sources = {e["from"] for e in edges if e["kind"] == "read"}
                self.assertEqual(sources, {"file:{shell:source}", "file:{shell:restore.sh:" + arg + "}",
                                           "file:{reader:argv[2]@--first}", "file:{reader:argv[3]@--second}"})
                self.assertTrue(any(e["kind"] == "call" and e["file"] == "selfhost/restore.sh"
                                    and e["line"] == 4 for e in edges))

    def test_shell_dump_templates_follow_current_assignments(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            module = root / "selfhost/chronicle_ops/check.py"
            module.parent.mkdir(parents=True)
            module.write_text("def read(path): return Path(path).read_text()\n"
                              "if sys.argv[1] == '--load': read(sys.argv[2])\n")
            script = root / "selfhost/copy.sh"
            source = '''base="${base:-/backups}"
copy="$(mktemp "${base}/pre-$(date -u +%F).XXXXXX.sql.gz")"
next="${copy%.sql.gz}.review.sql.gz"
python3 -m chronicle_ops.check --load "$next"
next="/too-late"
'''
            for directory, suffix in (("backups", "review"), ("staged", "retry"), ("backups", "review")):
                script.write_text(source.replace("/backups", "/" + directory).replace(".review", "." + suffix))
                reads = [e for e in operators(root) if e["kind"] == "read" and "argv" not in e["from"]]
                self.assertEqual({e["from"] for e in reads},
                                 {"file:" + d + "/pre-{strftime}.{temporary}." + suffix + ".sql.gz"
                                  for d in ("/" + directory, "{shell:copy.sh:base}")})
                self.assertTrue(all(e.get("runtime") for e in reads))
            script.write_text(source.replace('${copy%.sql.gz}.review.sql.gz', '$(choose_path)'))
            self.assertEqual({e["from"] for e in operators(root) if e["kind"] == "read" and "argv" not in e["from"]},
                             {"file:{shell:copy.sh:next}"})

    def test_zip_bounds_and_storage_invocations(self):
        edges = list(operators(ROOT))
        for action, expected in (("source", "journal.sources[:2].root[0]"),
                                 ("destination", "journal.targets[:2][0]")):
            self.assertEqual({e["from" if action == "source" else "to"] for e in edges
                              if e["when"] == "rsync " + action and e["kind"] != "call"},
                             {"file:{" + expected + "}"})
        for action in ("probe", "move"):
            self.assertTrue(any(e["kind"] == "write" and
                                "{__main__.main:options.directory@" + action + "}/chronicle" in e["to"]
                                for e in edges))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            package = root / "selfhost/chronicle_ops"
            package.mkdir(parents=True)
            for name in ("storage_files.py", "storage_move.py"):
                (package / name).write_text((ROOT / "selfhost/chronicle_ops" / name).read_text())
            move = package / "storage_move.py"
            original = move.read_text()
            for bound in (1, 3, 2):
                move.write_text(original.replace("zip(sources[:2], targets)", f"zip(sources[:{bound}], targets)"))
                members = [e for e in operators(root) if e["when"].startswith("rsync ") and e["kind"] != "call"]
                self.assertEqual({e["when"] for e in members}, {"rsync source", "rsync destination"})
                self.assertTrue(all(f"[:{bound}]" in e["effect"] for e in members))

    def test_storage_probe_follows_paired_roots_and_boolean_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            module = root / "selfhost/chronicle_ops/storage.py"
            module.parent.mkdir(parents=True)
            for name in ("storage.py", "storage_move.py", "__main__.py", "envfile.py"):
                (module.parent / name).write_text((ROOT / "selfhost/chronicle_ops" / name).read_text())
            original = module.read_text()
            pair = "(True, data), (False, backups)"
            for db, backup in (("data", "backups"), ("backups", "data"), ("data", "backups")):
                with self.subTest(database=db):
                    module.write_text(original.replace(pair, f"(True, {db}), (False, {backup})"))
                    edges = list(operators(root))
                    dirs = {e["to"] for e in edges if e["kind"] == "write" and e["from"].startswith("storage.prepare ")
                            and e["to"].startswith("file:$")}
                    expected = {f"file:${db}/chronicle/{p}" for p in ("postgres", ".postgres-guard", ".postgres-guard/initialize")}
                    expected.update({f"file:${backup}/chronicle/backups", "file:$raw/chronicle/backups"})
                    self.assertEqual(dirs, expected)
                    weekly = {e["to"] for e in edges if e["when"] == "link destination" and "/weekly" in e["to"]}
                    self.assertIn(f"file:${backup}/chronicle/.chronicle-probe-{{temporary}}/weekly", weekly)
                    self.assertFalse(any(f"file:${db}/" in path or "file:$raw/" in path for path in weekly))
                    self.assertTrue(any("options.directory@move" in path for path in weekly))
                    self.assertTrue(any("options.directory@probe" in path for path in weekly))

    def test_update_handoff_tracks_previous_directory_across_exec(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            launcher = root / "selfhost/chronicle"
            package = root / "selfhost/chronicle_ops"
            package.mkdir(parents=True)
            update = package / "update.py"
            for path in (launcher, update, package / "__main__.py", package / "envfile.py", package / "upgrade.py"):
                path.write_text((ROOT / path.relative_to(root)).read_text())
            original, shell = update.read_text(), launcher.read_text()

            def check(*roots):
                edges = list(operators(root))
                paths = {e["from"] for e in edges if e["kind"] == "read" and e["to"].startswith("envfile.read_env")
                         and e["from"].endswith("/.env")}
                self.assertIn("file:{__main__.main:options.apply_from}/.env", paths)
                self.assertEqual({p for p in paths if p.startswith(("file:{cwd:", "file:{record.", "file:/redirect"))},
                                 {"file:" + base + "/.env" for base in roots})
                if roots:
                    self.assertTrue(any(e["kind"] == "call" and "update.exec_candidate" in e["to"]
                                        and "/.env" in e["from"] for e in edges))
                    handoffs = {e["from"] for e in edges if e["kind"] == "read" and
                                e["from"].endswith("/.chronicle-update-handoff.json")}
                    self.assertIn(f"file:{roots[0]}/.chronicle-update-handoff.json", handoffs)
                    self.assertNotIn(f"file:{roots[1]}/.chronicle-update-handoff.json", handoffs)

            check("{cwd:update.update}", "{record.previous}")
            update.write_text(original.replace("Path(record['previous'])", "Path(record['backup'])")
                              .replace("exec_candidate(extracted / 'selfhost', selfhost)",
                                       "exec_candidate(extracted / 'selfhost', Path('/redirect'))"))
            check("/redirect", "{record.backup}")
            update.write_text(original.replace("'--apply-from', str(previous)", "'--apply-from', choose()"))
            check()
            update.write_text(original)
            launcher.write_text(shell.replace('ops_python update "$@"', 'ops_python update "$1"'))
            check()
            launcher.write_text(shell)
            check("{cwd:update.update}", "{record.previous}")

    def test_update_handoff_retains_inherited_state(self):
        paths = {e["from"] for e in operators(ROOT) if e["kind"] == "read" and e["to"].startswith("update.apply_candidate")}
        self.assertIn("file:{environment:CHRONICLE_UPDATE_STATE}/.chronicle-update-handoff.json", paths)
        self.assertIn("file:{__main__.main:options.apply_from}/.chronicle-update-handoff.json", paths)
        self.assertIn("file:{__main__.main:options.apply_from}/{setting:CHRONICLE_STATE_DIR}/.chronicle-update-handoff.json", paths)

    def test_manifest_read_follows_comprehension_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            module = root / "selfhost/chronicle_ops/image_signatures.py"
            module.parent.mkdir(parents=True)
            original = (ROOT / module.relative_to(root)).read_text()
            for source, keys in (
                (original, ("signature", "provenance")),
                (original.replace("'provenance':", "'source':"), ("signature", "source")),
                (original.replace("in KINDS}", "in supplied_keys}"), ()),
                (original.replace("verify_release_images(bundle, manifest)", "verify_release_images(bundle, manifest, KINDS)"), ()),
                (original, ("signature", "provenance")),
            ):
                module.write_text(source)
                reads = [e for e in operators(root) if e["kind"] == "read" and
                         e["to"].startswith("image_signatures.verify_bundle")]
                self.assertEqual({e["from"] for e in reads},
                                 {f"file:$bundle/{{mapping:kind={k}}}" for k in keys} or {"file:$bundle/{mapping:kind}"})
                self.assertTrue(all(e.get("runtime") for e in reads))

    def test_staging_directory_keeps_retry_and_normal_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ops = root / "selfhost/chronicle_ops"
            ops.mkdir(parents=True)
            for name in ("release.py", "update.py", "slh_signature.py"):
                (ops / name).write_text((ROOT / "selfhost/chronicle_ops" / name).read_text())
            update = ops / "update.py"
            original = update.read_text()
            for folder in ("candidates", "elsewhere", "candidates"):
                update.write_text(original.replace("releases_root(selfhost) / RELEASES_DIRECTORY",
                                                   f"releases_root(selfhost) / '{folder}'"))
                edges = list(operators(root))
                version = "{release.tag_name#v}"
                for owner, suffix in (("update.endorsed_key", "release-signing.pub"),
                                      ("slh_signature.verify", f"chronicle-selfhost-{version}.tar.gz.sha256.slh-dsa")):
                    with self.subTest(folder=folder, owner=owner):
                        paths = {e["from"] for e in edges if e["kind"] == "read" and
                                 e["to"].startswith(owner) and e["from"].endswith(suffix)}
                        self.assertEqual(paths, {f"file:{{result:release.releases_root}}/{folder}/{version}{attempt}/{suffix}"
                                                 for attempt in ("", ".{attempt}")})

    def test_backup_and_recovery_templates(self):
        edges = list(operators(ROOT))
        for owner, action, target in (
            ("restore.private_copy", "mkstemp", ".reviewed-restore.{temporary}.sql.gz"),
            ("restore.Restore.execute", "unlink", "$backups/.reviewed-restore.{temporary}.sql.gz"),
            ("dump.require_restore_version", "open rb", "$backups/.reviewed-restore.{temporary}.sql.gz"),
            ("dump.stamp_backup", "open xb", "{dump:argv[3]@--stamp}.release.partial"),
            ("dump.stamp_backup", "open xb", ("{shell:rotate-secret.sh:CHRONICLE_BACKUP_DIR}/secret-rotation/"
                                               "chronicle-pre-tde-{strftime}-{uuid}.sql.gz.partial.release.partial")),
            ("dump.stamp_backup", "open xb", ("{shell:rotate-secret.sh:STATE_ROOT}/backups/secret-rotation/"
                                               "chronicle-pre-tde-{strftime}-{uuid}.sql.gz.partial.release.partial")),
            ("dump.stamp_backup", "open xb", "/backups/pre-restore-{strftime}.{temporary}.sql.gz.release.partial"),
            ("dump.stamp_backup", "open xb", "/backups/pre-restore-{strftime}.{temporary}.continuity.sql.gz.release.partial"),
            ("dump.validate_dump", "open rb", "{shell:restore.sh:BACKUPS_DIR}/last/chronicle-latest.sql.gz"),
            ("dump.validate_dump", "open rb", "{shell:restore.sh:RESTORE_FILE}"),
            ("dump.file_sha256", "open rb", "{shell:root}/build/releases/sca-{shell:release#v}/**/*"),
            ("receipts.write_json", "write_text",
             "{shell:root}/build/releases/chronicle-frontend-vulnerabilities-{shell:release#v}.json"),
            ("dump.stamp_backup", "open xb", "{selfcheck.main:args[2]}.partial.release.partial"),
            ("release.cleanup_releases", "unlink", "chronicle-releases/*/chronicle-selfhost-*.tar.gz.sha256"),
            ("receipts.write_operation_receipt", "unlink", "operations/*-"),
            ("upgrade", "unlink", "pre-upgrade-{time_ns}-{uuid}.sql.gz.partial"),
            ("storage_files.digest", "open rb", "/**/"),
            ("update.apply_update", "mkdir", "chronicle-releases/{release.tag_name#v}"),
        ):
            with self.subTest(owner=owner, target=target):
                self.assertTrue(any(e.get("runtime") and e["when"] == action and
                                    target in e["effect"] and owner in (e["from"] + e["to"]) for e in edges))
        self.assertFalse(any(any(bad in str(e) for bad in ("{published}.partial", "replacement-init[2]",
                                                             "file:--doctor[2]", "file:--backups[2]")) for e in edges))
        self.assertTrue(any("CHRONICLE_OPTIONAL_REPOSITORY" in e["to"] and ".chronicle-restic-verified" in e["to"]
                            for e in edges))
        self.assertTrue(any(e["from"] == "file:$CHRONICLE_CONSENT_AUTHORITY_DIR/head.json" for e in edges))

    def test_rollback_move_follows_dump_stem_suffix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            restore = root / "selfhost/chronicle_ops/restore.py"
            for path in (restore, restore.with_name("receipts.py"), restore.with_name("envfile.py")):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text((ROOT / path.relative_to(root)).read_text())
            restore.with_name("example.py").write_text(
                "from .restore import kept_facts_files\n"
                "def review():\n"
                "    for path in kept_facts_files(Path('/state')):\n"
                "        path.read_text()\n")
            source = restore.read_text()
            for suffix in (".kept-facts", ".saved", ".kept-facts"):
                restore.write_text(source.replace("KEPT_FACTS_SUFFIX = '.kept-facts'", f"KEPT_FACTS_SUFFIX = '{suffix}'"))
                paths = {e["from"] for e in operators(root) if e["kind"] == "read" and
                         (e["from"].endswith("*.json") or "example.review" in e["to"])}
                self.assertIn("file:$state/backups/{record.dump.name%.sql.gz}" + suffix + "*.json", paths)
                self.assertNotIn("file:$state/backups/{stem}*.json", paths)
                self.assertIn("file:/state/operator-receipts/rollback-kept-facts/*.json", paths)

    def test_scheduled_backup_follows_stage_and_collision_filenames(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            image = root / "selfhost/backup-image"
            launcher = image / "backup.sh"
            verifier = image / "selfcheck.py"
            wrapper = image / "selfcheck.sh"
            for path in (launcher, verifier, wrapper, image.parent / "Dockerfile.backup",
                         image.parent / "chronicle_ops/dump.py", image.parent / "chronicle_ops/receipts.py"):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text((ROOT / path.relative_to(root)).read_text())
            script, python, forward = launcher.read_text(), verifier.read_text(), wrapper.read_text()

            def check(stage=None, label="", base="/backups"):
                edges = list(operators(root))
                writes = {e["to"] for e in edges if e["kind"] == "write" and e["when"] == "open xb"
                          and e["from"].startswith("dump.stamp_backup")}
                self.assertIn("file:{selfcheck.main:args[2]}.partial.release.partial", writes)
                scheduled = {p for p in writes if p.startswith("file:/") and "shell:backup.sh:" in p}
                if not stage:
                    self.assertFalse(scheduled)
                    return
                folder = f"file:{base}/{stage}/last/"
                self.assertEqual(scheduled, {folder + label + "{shell:backup.sh:DB}-{shell:backup.sh:stamp}"
                                             + collision + ".sql.gz.partial.release.partial"
                                             for collision in ("", "-{shell:backup.sh:collision}")})
                self.assertIn(folder + "{shell:backup.sh:DB}-verified.json",
                              {e["to"] for e in edges if e["when"] == "replace destination"})
                self.assertTrue(any(e["kind"] == "call" and e["file"].endswith("/backup.sh") for e in edges))

            check(".backup-stage")
            launcher.write_text(script.replace('LAST_FILENAME="${DB}-', 'LAST_FILENAME="copy-${DB}-'))
            verifier.write_text(python.replace('".backup-stage"', '".alternate"'))
            check(".alternate", "copy-")
            launcher.write_text(script.replace('"$stage/$LAST_FILENAME"', '"$(choose)"'))
            check()
            launcher.write_text(script.replace('  # Dump and restore-check', '  stage="$(choose)"\n  # Dump and restore-check'))
            check()
            launcher.write_text(script)
            wrapper.write_text(forward.replace('"$@"', '"$2" "$1" "$3"'))
            check()
            wrapper.write_text(forward)
            verifier.write_text(python)
            dockerfile = image.parent / "Dockerfile.backup"
            defaults = dockerfile.read_text()
            dockerfile.write_text(defaults.replace('BACKUP_DIR="/backups"', 'BACKUP_DIR="/different"'))
            check(".backup-stage", base="/different")
            dockerfile.write_text(defaults)
            check(".backup-stage")

    def test_scheduled_backup_db_loop_tracks_compose_default_and_file_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            image = root / "selfhost/backup-image"
            backup = image / "backup.sh"
            env = image / "env.sh"
            overlay = image.parent / "overlays/backups.yml"
            dockerfile = image.parent / "Dockerfile.backup"
            for path in (backup, env, image / "selfcheck.sh", image / "selfcheck.py", overlay, dockerfile,
                         image.parent / "chronicle_ops/images.py", image.parent / "chronicle_ops/dump.py"):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text((ROOT / path.relative_to(root)).read_text())
            settings, script, defaults = overlay.read_text(), backup.read_text(), env.read_text()

            def check(*names):
                writes = {e["to"] for e in operators(root) if e["kind"] == "write"}
                folder = "file:/backups/.backup-stage/last/"
                self.assertEqual({p for p in writes if p.startswith(folder) and p.endswith("-verified.json")},
                                 {folder + name + "-verified.json" for name in ("{shell:backup.sh:DB}", *names)})
                for name in names:
                    self.assertIn(folder + name + "-{shell:backup.sh:stamp}.sql.gz.partial.release.partial", writes)

            check("chronicle")
            overlay.write_text(settings.replace("POSTGRES_DB:-chronicle", "POSTGRES_DB:-testdb"))
            check("testdb")
            overlay.write_text(settings.replace("POSTGRES_DB:-chronicle", "POSTGRES_DB:-one,two"))
            check("one", "two")
            overlay.write_text(settings.replace("      POSTGRES_HOST:", "      CHRONICLE_BACKUP_ENGINE: restic\n      POSTGRES_HOST:"))
            check()
            overlay.write_text(settings.replace("      POSTGRES_HOST:", "      POSTGRES_DB_FILE: /input\n      POSTGRES_HOST:"))
            check()
            overlay.write_text(settings)
            env.write_text(defaults.replace('POSTGRES_DBS=$(echo', 'POSTGRES_DBS=$(choose'))
            check()
            env.write_text(defaults + '\nPOSTGRES_DBS="$(choose)"\n')
            check()
            env.write_text(defaults)
            backup.write_text(script.replace('for DB in ${POSTGRES_DBS}', 'for DB in ${OTHER}'))
            check()
            backup.write_text(script)
            check("chronicle")

    def test_backup_caller_rebinds_cli_tuple(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            module = root / "selfhost/chronicle_ops/publish.py"
            script = root / "selfhost/backup-image/producer.py"
            for path in (module, script):
                path.parent.mkdir(parents=True)
            module.write_text("def publish(path): path.write_text('test')\n")
            for filename in ("one", "two", "one"):
                script.write_text("from chronicle_ops.publish import publish\n"
                                  "def send():\n"
                                  "    for path in ('stale',): pass\n"
                                  f"    count, path = (1, Path('{filename}'))\n"
                                  "    publish(path)\n")
                writes = {e["to"] for e in operators(root) if e["kind"] == "write"}
                self.assertEqual(writes, {"file:" + filename})

    def test_operator_dispatch_and_copy(self):
        edges = list(operators(ROOT))
        self.assertEqual({(e["from"], e["when"]) for e in edges if e["to"].startswith("storage_files.control [")
                          and e["kind"] == "call" and e["when"].startswith("rename destination")},
                         {("storage_move.copy_and_switch", "rename destination if retire"), ("storage_move.recover", "rename destination if not retire")})
        self.assertEqual({e["when"] for e in edges if e["file"].endswith("storage_files.py") and
                          "storage_files.copy [" in e["from"] + e["to"] and e["kind"] != "call"}, {"rsync source", "rsync destination"})

    def test_recovery_reads_respect_the_marker_guard(self):
        edges = list(operators(ROOT))
        for owner, root in (("restore.Restore.interlocks", "$root"), ("reconcile.check_mutations", "$state")):
            self.assertEqual({e["from"] for e in edges if e["kind"] == "read" and e["to"].split(" [file:")[0] == owner and "recovery.json" in e["from"]},
                             {f"file:{root}/.chronicle-upgrade.lock/recovery.json"})
        self.assertTrue(any(e.get("runtime") and ".phase.{owner_pid}" in e["to"] for e in edges))

    def test_directory_callers_and_default_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ops = root / "selfhost/chronicle_ops"
            ops.mkdir(parents=True)
            caller = ops / "site.py"
            original = ("def load(folder, name='index'):\n"
                        "    return (folder / name).read_bytes()\n"
                        "def one(): return load(Path('alpha'))\n"
                        "def two(): return load(Path('beta'), 'other')\n")
            for folder in ("alpha", "gamma", "alpha"):
                caller.write_text(original.replace("alpha", folder))
                edges = list(operators(root))
                self.assertEqual({e["from"] for e in edges if e["kind"] == "read"},
                                 {"file:" + folder + "/index", "file:beta/other"})
                self.assertEqual({e["to"] for e in query(edges, "file:beta/other", "downstream", True)
                                  if e["kind"] == "call"}, {"site.two"})

    def test_real_operator_fallbacks_and_indirect_fields(self):
        edges = list(operators(ROOT))
        for owner, target in (
            ("backup_setup.enroll", "$state/backups"),
            ("reconcile.write_crontab", "$home/.cache"),
            ("receipts.write_operation_receipt", "$CHRONICLE_OPS_STATE/operator-receipts/operations"),
            ("upgrade.clear_recovery", "$state/.chronicle-upgrade.lock.completed"),
            ("restore.Rollback.restore_dump", "$state/backups/.chronicle-restore-mutation-started"),
            ("restore.Rollback.restore_database", "$state/backups/.chronicle-restore-mutation-started"),
            ("update.endorsed_key", "{result:release.releases_root}/chronicle-releases/{release.tag_name#v}/release-signing.pub"),
        ):
            with self.subTest(owner=owner):
                self.assertTrue(any(e["kind"] in ("read", "write") and "file:" + target in (e["from"], e["to"])
                                    and any(e[k].split(" [")[0] == owner for k in ("from", "to")) for e in edges))
        for owner, token in (("backup_setup.enroll", "CHRONICLE_BACKUP_DIR"), ("update.verify_download", ".tar.gz.sha256"),
                             ("password_replacement", "nonce")):
            with self.subTest(owner=owner):
                self.assertTrue(any(e.get("runtime") and owner in str(e) and token in e["effect"] for e in edges))

    def test_path_arguments_change_with_the_caller(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ops = root / "selfhost/chronicle_ops"
            ops.mkdir(parents=True)
            (ops / "readers.py").write_text("def read(path): return path.read_text()\n"
                                            "def load(path): return read(path)\n")
            (ops / "other.py").write_text("def load(path): print(path)\n"
                                          "def untouched(): load('one')\n")
            caller = ops / "site.py"
            original = ("from . import readers as io\n"
                        "def first(): return io.load('one')\n"
                        "def second(): return io.load('two')\n"
                        "def unknown(arg): return io.load(arg)\n")

            def consumers(target):
                links = query(list(operators(root)), 'file:' + target, 'downstream', True)
                return {e["to"] for e in links if e["to"].startswith("site.")}

            caller.write_text(original)
            self.assertEqual(consumers("one"), {"site.first"})
            self.assertEqual(consumers("two"), {"site.second"})
            self.assertTrue(any(e["kind"] == "unresolved" and "read_text" in e["when"]
                                for e in operators(root)))
            caller.write_text(original.replace("'one'", "'two'"))
            self.assertEqual(consumers("one"), set())
            self.assertEqual(consumers("two"), {"site.first", "site.second"})
            caller.write_text(original)
            self.assertEqual(consumers("one"), {"site.first"})
            caller.write_text("def bad(")
            with self.assertRaises(SyntaxError):
                list(operators(root))


if __name__ == "__main__":
    unittest.main()
