"""Post-reset release handoff with a quiesced dump and automatic guarded rollback."""
import json
import os
from functools import partial
import sys
from pathlib import Path
import re
import shutil
import subprocess
import time
import uuid

from .common import (FORCED_RECREATION, Interrupted, PREPARATION_TIMEOUT_SECONDS, UPDATE_PEAK_BYTES, acquire_operation_lock,
                     application_services, compose_project, release_operation_lock, require, require_storage, run, warn)
from .envfile import backup_directory, quote_env, read_env, state_directory, value
from .ingress import close_ingress, fence_path, open_ingress
from .env_migration import compose_names, compose_selection, merge_env, migrate_settings, running_selection
from .receipts import (OPERATOR_RECEIPTS_DIR, durable_replace, finish_operation, json_text, protect_dump,
                       publish_journal, remove_dump_hold, write_bytes, write_json, write_text)
from .reconcile import ENABLED_ENV, RECOVERY_FILE, RECOVERY_PHASE, STOP_MARKER, UPGRADE_LOCK, check_mutations, preflight
from .migrations import require_published_migrations
from .release import (MIGRATIONS_KEY, ROLLBACK_DUMP, certificate_digest, compose_release, free_disk_floor, front_door_target,
                      postgres_major, postgres_sql, LOCAL_EDITS_DIR, preserve_local_edits, read_manifest, record_applied_certificates,
                      release_command, require_current_owner, require_rollback_layout, require_upgrade, rollback_dump,
                      transfer_deployment)
from .host_versions import warn_architecture, warn_outdated
from .services import awaited_by_update, release_roles, report_unawaited, start_split
from .startup import DEFAULT_STARTUP_TIMEOUT_SECONDS, StartupBudget, startup_timeout
from .verify import BASELINE_ENV, FIRST_BACKUP_ENV, failed_checks, first_backup_context, regressions
from .restore import RESTORED_STOP, Restore
from . import key_readiness, ui
from .ui import OperatorError

PREPARED = 'prepared'
COMMITTED = 'committed'
# Application log records below WARN; every other line (errors, stack traces, plain script output) is shown.
ROUTINE_LOG_LINE = re.compile(r'\S+ (TRACE|DEBUG|INFO) ')


def start_release(directory, project, names, timeout, before_migration=None, *, budget=None):
    """Wait on the release's core services; db-backup (services.UNAWAITED_BY_UPDATE) and optional
    monitoring are started after them and only warn."""
    from .database_identity import before_start, start_pinned
    from .storage import startup_files
    names = startup_files(names, directory)
    timeout = startup_timeout(timeout, 'START_WAIT_TIMEOUT_SECONDS')

    def dc(*args, **kwargs):
        return compose_release(directory, project, names, *args, **kwargs)

    budget = budget or StartupBudget(timeout)
    with budget.stage('PostgreSQL'):
        core, monitoring = release_roles(
            lambda selection, *args, **kwargs: compose_release(directory, project, selection, *args, **kwargs), names)
        startup, unawaited = awaited_by_update([service for service in core if service != 'ca-export'])
        require('postgres' in startup, 'missing PostgreSQL service')
        verify_started = before_start(directory, project, names)
        # Explicitly prepare PostgreSQL's dependencies. Starting by container ID bypasses Compose.
        for service in ('secrets-init', 'config-guard', 'cert-init'):
            if service in startup:
                dc('run', '--rm', '--no-deps', service, check=True)
        dc('up', '--no-start', '--remove-orphans', *FORCED_RECREATION, *startup, check=True)
        container = verify_started(prepared=True)
        start_pinned(container, timeout)
        verify_started()
        if before_migration:
            before_migration()
    # Even --no-recreate creates missing dependencies. Never include PostgreSQL in the second up.
    startup.remove('postgres')
    start_split(dc, startup, [], timeout, ('--no-recreate', '--no-deps'), verify_started=verify_started, budget=budget)
    start_split(dc, [], monitoring, timeout, FORCED_RECREATION, unawaited, budget=budget)
    if 'ca-export' in core:
        compose_release(directory, project, names, 'run', '--rm', '--no-deps', 'ca-export', check=True)


def report_release_readiness(directory, project, names):
    """After an update or rollback commits: the state of the services it did not wait on. Never raises."""
    def dc(*args, **kwargs):
        return compose_release(directory, project, names, *args, **kwargs)
    try:
        core, _ = release_roles(lambda selection, *args, **kwargs: compose_release(directory, project, selection, *args, **kwargs),
                                names)
        report_unawaited(dc, awaited_by_update(core)[1])
    except Exception as error:  # noqa: BLE001 - after the commit a report must never turn success into failure
        warn("update.services-unreported", detail=str(error))


def save_failed_service_logs(directory, project, names, state):
    """Recovery recreates the containers, so keep and show each failed service's log before it does."""
    try:
        exited = compose_release(directory, project, names, 'ps', '-a', '--status', 'exited', '--format',
                                 '{{.Service}} {{.ExitCode}}', capture=True, check=True,
                                 timeout=PREPARATION_TIMEOUT_SECONDS).stdout.splitlines()
        failed = [row.split()[0] for row in exited if len(row.split()) == 2 and row.split()[1] != '0']
        folder = Path(state) / OPERATOR_RECEIPTS_DIR / 'failed-services'
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
        for service in failed:
            log = compose_release(directory, project, names, 'logs', '--no-color', '--no-log-prefix', service,
                                  capture=True, timeout=PREPARATION_TIMEOUT_SECONDS).stdout
            path = folder / f'{stamp}-{service}.log'
            write_text(path, log)
            ui.show("update.service-failed", service=service)
            print(*(line for line in log.splitlines() if not ROUTINE_LOG_LINE.match(line)), sep='\n')
            ui.show("update.service-log-saved", service=service, path=path)
        return failed
    except (OSError, subprocess.SubprocessError) as error:
        warn("update.logs-unsaved", detail=str(error))
        return []


DATABASE_MOUNTS = ('/data/db', '/var/lib/postgresql/tde-keyring')


# verify_release runs right after a start. Some probes measure a warm stack: the edge rate-limit
# probe needs its burst to land inside one rate-limit window, which a backend still warming up
# answers too slowly for (2026.11.12 drill: a rollback's 2026.11.2 verify failed so, and the
# rollback stopped). A release's verifier cannot be changed after it ships, so a verification
# whose failures are new is rerun after a pause until VERIFY_SETTLE_SECONDS have passed; only a
# failure that persists counts.
VERIFY_SETTLE_SECONDS = 180
VERIFY_RETRY_DELAYS = (15, 30, 60)


def verification_timeout(directory):
    from .dump import backup_verify_timeout
    path = Path(directory) / '.env'
    key = 'BACKUP_VERIFY_TIMEOUT_SECONDS'
    limit = value(read_env(path) if path.is_file() else {}, key, os.environ.get(key))
    return backup_verify_timeout(limit) + PREPARATION_TIMEOUT_SECONDS


def verify_release(launcher, baseline, *, first_backup=None, **kwargs):
    """Run a release's ./chronicle verify (an older release's knows no baseline) and fail only on
    checks the update made fail. baseline lists the FAIL messages from before the update; None
    means the pre-update verification could not run, so every failure is reported, not fatal."""
    timeout = verification_timeout(Path(launcher).parent)
    deadline, waited, delays = time.monotonic() + VERIFY_SETTLE_SECONDS, 0, iter(VERIFY_RETRY_DELAYS)
    while True:
        os.environ[BASELINE_ENV] = json.dumps(baseline or [])
        os.environ.pop(FIRST_BACKUP_ENV, None)
        if first_backup:
            os.environ[FIRST_BACKUP_ENV] = first_backup
        try:
            result = run([str(launcher), 'verify'], capture=True, timeout=timeout, **kwargs)
        finally:
            os.environ.pop(BASELINE_ENV, None)
            os.environ.pop(FIRST_BACKUP_ENV, None)
        caused = regressions(result.returncode, result.stdout or '', baseline or [])
        delay = next(delays, VERIFY_RETRY_DELAYS[-1])
        if not caused or waited + delay > VERIFY_SETTLE_SECONDS or time.monotonic() + delay > deadline:
            break
        warn("update.verify-retry", seconds=delay, detail="; ".join(caused))
        time.sleep(delay)
        waited += delay
    print(result.stdout or '', end='', flush=True)
    if caused and baseline is None:
        warn("update.verify-unjudged", count=len(caused), detail='; '.join(caused))
        return
    require(not caused, "update.verify-failed", detail='verification failed: ' + '; '.join(caused))
    if baseline:
        count = len(baseline)
        warn("update.verify-baseline", count=count, detail='; '.join(baseline))


def default_core_prefix(release):
    """The core network's first /24, read from the release's network-subnet.py, which owns the range.
    Loaded, not run: it is the fallback for when running that script failed."""
    from .common import network_subnet
    return network_subnet(release).DEFAULT_CORE_PREFIX


def database_volumes(config):
    """Docker names of the volumes holding PostgreSQL's data directory and TDE keyring."""
    names = config.get('volumes') or {}
    return {(names.get(mount['source']) or {}).get('name', mount['source'])
            for mount in config['services']['postgres'].get('volumes') or []
            if mount.get('type') == 'volume' and mount.get('target') in DATABASE_MOUNTS}


def named_volumes(config):
    """Docker names of the volumes a rendered Compose configuration creates (not external ones)."""
    return {(spec or {}).get('name', key) for key, spec in (config.get('volumes') or {}).items()
            if not (spec or {}).get('external')}


def owned_volume(name, project, key):
    """A Docker name alone does not prove that Compose provisioned the volume for this project."""
    require(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*', name), 'invalid auxiliary volume name')
    result = run(['docker', 'volume', 'inspect', '--format', '{{json .Labels}}', name],
                 check=True, capture=True, timeout=15)
    labels = json.loads(result.stdout) or {}
    return (labels.get('com.docker.compose.project') == project and
            labels.get('com.docker.compose.volume') == key)


def caddy_hash(image, password):
    """bcrypt through the release's Caddy image, as setup does; the password travels on stdin."""
    return run(['docker', 'run', '--rm', '-i', '--network', 'none', '--read-only', '--entrypoint', 'caddy',
                image, 'hash-password'], input=password + '\n', capture=True, check=True).stdout.strip()


def check_running_database(previous, project, names):
    """Run both in the installed updater and in the signed candidate before preparation."""
    postgres = compose_release(previous, project, names, 'ps', '-q', 'postgres',
                               capture=True, check=True, timeout=15).stdout.strip()
    require(postgres, "update.database-not-running", detail='previous PostgreSQL container is not running')
    version = postgres_sql(postgres, 'SHOW server_version_num')
    require(version.isdigit(), 'invalid PostgreSQL server_version_num')
    major = int(version) // 10000
    if major >= 19:
        key_readiness.check_keys(postgres)
    return postgres, major


def require_supported_transition(old, new):
    # HistoricalMigration records conversion only. StorageLayout also requires independent approval.
    require(not old < 19 <= new,
            f'PostgreSQL {old} to {new} is unavailable. This release has no independent cutover approval '
            'for historical data. Keep the current installation running.')


class Upgrade:
    def __init__(self, previous, candidate, state, settings):
        self.previous, self.candidate, self.state = previous, candidate, state
        self.settings = settings
        self.project = compose_project(settings)
        # The previous release is stopped, dumped and restarted with the files it runs with,
        # operator overlays included; the candidate gets the supported selection.
        self.previous_names = running_selection(settings, previous)
        self.names = compose_names(settings, previous)
        # `./chronicle update` does not source .env, so read the update wait from the settings file too.
        # Unset or empty means the generic START_WAIT_TIMEOUT_SECONDS.
        override = os.environ.get('UPGRADE_WAIT_TIMEOUT_SECONDS') or value(settings, 'UPGRADE_WAIT_TIMEOUT_SECONDS')
        self.timeout = (startup_timeout(override, 'UPGRADE_WAIT_TIMEOUT_SECONDS') if override else startup_timeout(
            value(settings, 'START_WAIT_TIMEOUT_SECONDS', DEFAULT_STARTUP_TIMEOUT_SECONDS), 'START_WAIT_TIMEOUT_SECONDS'))
        self.marker = state / UPGRADE_LOCK
        self.recovery: dict = {'previous': str(previous), 'owner': str(candidate), 'project': self.project, 'phase': PREPARED}
        self.failed_services = []
        self.baseline = None  # FAIL messages of the pre-update verify; None: it could not run
        self.candidate_version = ''  # read from the candidate's manifest in prepare()

    def dc(self, directory, *args, **kwargs):
        names = self.previous_names if directory == self.previous else self.names
        return compose_release(directory, self.project, names, *args, **kwargs)

    def save(self):
        write_json(self.marker / RECOVERY_FILE, self.recovery)

    def recheck_keys(self):
        if self.recovery.get('check_encryption_keys'):
            postgres = self.dc(self.previous, 'ps', '-q', 'postgres', capture=True, check=True).stdout.strip()
            require(postgres == self.previous_postgres, 'PostgreSQL container changed during the upgrade')
            key_readiness.check_keys(postgres)

    def prepare(self):
        self.previous_postgres, self.previous_major = check_running_database(
            self.previous, self.project, self.previous_names)
        if self.previous_major >= 19:
            self.recovery['check_encryption_keys'] = True
        # The directory the operator runs ./chronicle from; the commit step makes it forward.
        self.recovery['front_door'] = str(front_door_target(self.previous, self.state))
        leftover = self.candidate / '.env'
        if os.path.lexists(leftover):
            # upgrade() runs only without a journal, so the previous release never stopped and the
            # candidate never started: these are the settings an interrupted prepare derived.
            warn("update.prepare-repeated")
            leftover.unlink()
        # Operator edits to the installed bundle never stop an update; they are kept with a diff.
        previous, previous_version = read_manifest(self.previous.parent / 'release-manifest.json', False, discovery=True, installed=True)
        self.recovery_version = previous['release_version']
        candidate, _ = read_manifest(self.candidate.parent / 'release-manifest.json', True)
        self.candidate_version = candidate['release_version']
        require_upgrade(previous['release_version'], candidate)
        # Private installations can have migrations the publication ledger has never seen.
        require_published_migrations(previous[MIGRATIONS_KEY], candidate[MIGRATIONS_KEY])
        preserve_local_edits(self.previous.parent, previous, self.candidate.parent, self.state)
        from .update import show_changelog
        show_changelog(self.candidate.parent, previous['release_version'], candidate['release_version'])
        check_mutations(self.state, self.candidate)
        require_storage(self.state, self.project, free_disk_floor(self.settings), UPDATE_PEAK_BYTES,
                        image=value(self.settings, "POSTGRES_IMAGE"))
        preflight()
        warn_outdated(run)  # Host versions only warn; they never stop an update.
        warn_architecture(run)  # So does a non-amd64 daemon: the deployment already runs.
        self.migrate_settings(previous['release_version'])
        previous_config = json.loads(self.dc(self.previous, 'config', '--format', 'json', capture=True, check=True).stdout)
        # Keep the installed Compose default even if a private build reused the release date.
        if self.previous_major >= 19 and not value(self.settings, 'POSTGRES_USER'):
            owner = previous_config['services']['postgres'].get('environment', {}).get('POSTGRES_USER')
            require(isinstance(owner, str) and owner.strip(), 'Cannot determine the installed PostgreSQL owner')
            self.settings['POSTGRES_USER'] = quote_env(owner)
        merge_env(self.settings, (self.candidate / '.env.example').read_text(),
                  self.candidate / '.env', self.state, self.names)
        self.dc(self.candidate, 'config', '--quiet', check=True)
        self.pull_images()
        config = self.dc(self.candidate, 'config', '--format', 'json', capture=True, check=True).stdout
        image = json.loads(config)['services']['postgres']['image']
        version = run(['docker', 'run', '--rm', '--network', 'none', '--read-only', '--cap-drop', 'ALL',
                       '--entrypoint', 'postgres', image, '--version'], capture=True, check=True).stdout
        old, new = self.previous_major, postgres_major(version, image)
        require_supported_transition(old, new)
        if old < 19 <= new:
            from . import backup_setup
            # Change only the new cluster. PG18 retains its original owner for rollback.
            if value(self.settings, 'POSTGRES_USER', 'chronicle') == 'chronicle':
                merge_env(dict(self.settings, POSTGRES_USER='chronicle_owner'),
                          (self.candidate / '.env.example').read_text(), self.candidate / '.env', self.state, self.names)
            self.names = backup_setup.encrypted_files(self.settings, self.names)
            config = self.dc(self.candidate, 'config', '--format', 'json', capture=True, check=True).stdout
        # Before secrets-init below creates the new release's credential volumes, so a rollback
        # of this update knows to remove them.
        from .restore import require_restore_runtime
        require_restore_runtime(self.candidate)
        self.record_created_volumes(previous_config, json.loads(config))
        postgres = self.dc(self.previous, 'ps', '-q', 'postgres', capture=True, check=True).stdout.strip()
        require(postgres, "update.database-not-running", detail='previous PostgreSQL container is not running')
        health = run(['docker', 'inspect', '--format', '{{.State.Health.Status}}', postgres],
                     capture=True, check=True).stdout.strip()
        require(health == 'healthy', "update.database-not-running", detail=f'previous PostgreSQL is {health or "not healthy"}')
        # Enroll older releases only from their healthy, still-running database.
        from .database_identity import bind_running
        self.recovery['previous_database_id'] = bind_running(
            self.state, postgres, previous_config, directory=self.previous,
            legacy=previous_version[:3] <= (2026, 12, 12) and 'selfhost/record-init.sql' not in previous['files'])
        require(postgres == self.previous_postgres, 'PostgreSQL container changed during upgrade preparation')
        if old == new == 19:
            require_rollback_layout(postgres, self.recovery['previous_database_id'])
        if max(old, new) >= 19:
            key_readiness.check_versions(self.state, self.recovery['previous_database_id'], postgres, image, old, new)
        if old >= 19:
            key_readiness.check_command(previous_config['services']['postgres'])
        if new >= 19:
            key_readiness.check_command(json.loads(config)['services']['postgres'])
        if old != new:
            self.prepare_new_major(postgres, old, new, previous_config, json.loads(config))
        else:
            # An operator overlay the new release leaves out may have moved the database: starting
            # without it would serve another (empty) database, so this is the one refusal.
            kept, fresh = database_volumes(previous_config), database_volumes(json.loads(config))
            dropped = [name for name in self.previous_names if name not in self.names]
            require(kept == fresh, "update.database-moved", selfhost=self.previous,
                    detail=f'the running release keeps PostgreSQL in {", ".join(sorted(kept))}'
                    f'{" (set by " + ", ".join(dropped) + ")" if dropped else ""}, but the new release would start it on '
                    f'{", ".join(sorted(fresh))}')
        if old < 19 <= new:
            backup_setup.enroll_upgrade(self.candidate, self.state, self.names, partial(self.dc, self.candidate))
        elif old == new == 19:
            from . import backup_setup
            from .storage import startup_files
            require(not value(self.settings, 'CHRONICLE_OPTIONAL_BACKUP_DIR') or 'overlays/restic-copy.yml' in self.names,
                    'Check the second backup location configuration before updating.')
            # Keep the saved .env intact, but never start a returning disk that missed this check.
            self.names = startup_files(self.names, self.candidate)
            backup_setup.check_update_repositories(self.state, self.settings, self.names, partial(self.dc, self.candidate))
        # secrets-init first: config-guard checks the credential files it writes from the new .env.
        self.dc(self.candidate, 'run', '--rm', '--no-deps', 'secrets-init', check=True)
        self.dc(self.candidate, 'run', '--rm', '--no-deps', 'config-guard', check=True)
        run(['python3', str(self.candidate / 'network-subnet.py'), 'check'], input=config)  # warns only
        self.baseline = self.verify_previous()
        # Every verification of this update, including a resumed recovery's, judges against it.
        self.recovery['baseline'] = self.baseline

    def pull_images(self):
        """Chronicle's own images must be present; monitoring's are optional like the services, so
        a registry that cannot serve one of them only warns and the update goes on without it."""
        core, monitoring = release_roles(
            lambda selection, *args, **kwargs: compose_release(self.candidate, self.project, selection, *args, **kwargs),
            self.names)
        self.dc(self.candidate, 'pull', '--policy', 'missing', *core, check=True)
        if monitoring:
            try:
                self.dc(self.candidate, 'pull', '--policy', 'missing', *monitoring, check=True)
            except (OSError, subprocess.SubprocessError) as error:
                warn("update.monitoring-images", detail=str(error))

    def record_created_volumes(self, previous_config, candidate_config):
        """Track new auxiliary volumes only. A name cannot authorize database deletion."""
        existing = set(run(['docker', 'volume', 'ls', '--quiet'], capture=True, check=True,
                           timeout=PREPARATION_TIMEOUT_SECONDS).stdout.split())
        auxiliary = named_volumes(candidate_config) - database_volumes(candidate_config)
        previous = named_volumes(previous_config)
        created = {}
        for key, spec in (candidate_config.get('volumes') or {}).items():
            name = (spec or {}).get('name', key)
            if name not in auxiliary:
                continue
            if name in existing:
                require(owned_volume(name, self.project, key),
                        f'Volume {name} does not belong to {self.project}/{key}. Check docker volume inspect.')
            elif name not in previous:
                created[name] = key
        self.recovery['created_volumes'] = sorted(created)
        self.recovery['created_volume_keys'] = created

    def prepare_new_major(self, postgres, old, new, previous_config, candidate_config):
        """A new PostgreSQL major cannot open the old data directory. The new release names new
        database volumes; the update restores its safety dump into them and keeps the old ones,
        which the previous release still names, so a rollback simply starts it on them again."""
        kept, fresh = database_volumes(previous_config), database_volumes(candidate_config)
        require(kept and fresh and not kept & fresh,
                f'PostgreSQL {old} to {new} needs new database volumes, but the new release reuses '
                f'{", ".join(sorted(kept & fresh)) or "unnamed volumes"}; this release cannot update this server')
        from .database_identity import verify_keyring, volume_name
        for config, pair in ((previous_config, kept), (candidate_config, fresh)):
            # Different Docker names can still bind the same data or keyring directory.
            for spec in config['volumes'].values():
                if spec and spec.get('name') in pair:
                    require(not spec.get('driver_opts') and spec.get('driver', 'local') == 'local',
                            'Cannot update PostgreSQL across major versions with custom database storage. '
                            'Preserve both database and keyring directories.')
            volume_name(config)
            verify_keyring(config)
        require(fresh <= named_volumes(candidate_config), 'New PostgreSQL volumes must be managed by this release')
        self.require_unused_volumes(fresh)
        self.recovery['candidate_database_volumes'] = sorted(fresh)
        size = postgres_sql(postgres, 'SELECT pg_database_size(current_database())')
        require(size.isdigit(), 'could not measure the database before the PostgreSQL major update')
        # PG19 keeps the restored V17 archive alongside the converted tables.
        copies = 2 if (old, new) == (18, 19) else 1
        require_storage(self.state, self.project, free_disk_floor(self.settings), UPDATE_PEAK_BYTES + copies * int(size),
                        image=value(self.settings, "POSTGRES_IMAGE"))
        self.recovery['fresh_database'] = True
        self.recovery['major_from'] = self.recovery_version
        self.recovery['candidate_postgres_major'] = new
        self.recovery['previous_database_volumes'] = sorted(kept)
        self.inventory_major()
        warn("update.new-major", old=old, new=new,
             detail=f'new volumes: {", ".join(sorted(fresh))}; kept PostgreSQL {old} volumes: {", ".join(sorted(kept))}')

    def inventory_major(self):
        # The update journal is retired on success and on automatic rollback. Keep the volume pairs.
        attempt = self.recovery.setdefault('volume_attempt', uuid.uuid4().hex)
        path = self.state / '.chronicle-database' / f'volumes-from-{self.recovery_version}-{attempt}.json'
        inventory = {key: self.recovery.get(key) for key in (
            'previous', 'owner', 'previous_database_volumes', 'candidate_database_volumes',
            'previous_database_id', 'candidate_database_id', 'created_volume_keys')}
        write_json(path, dict(inventory, project=self.project))

    @staticmethod
    def require_unused_volumes(names):
        existing = set(run(['docker', 'volume', 'ls', '--quiet'], capture=True, check=True,
                           timeout=PREPARATION_TIMEOUT_SECONDS).stdout.split())
        conflict = existing.intersection(names)
        require(not conflict, f'New PostgreSQL volumes already exist: {", ".join(sorted(conflict))}. '
                'Preserve them and verify the Docker context and volume inventory before retrying.')

    def restore_into_new_major(self):
        """Start only the new PostgreSQL on its empty volumes and load the safety dump before any
        migration or application service runs against it."""
        self.require_unused_volumes(self.recovery['candidate_database_volumes'])
        from .database_identity import restore_target
        self.recovery['candidate_database_id'] = restore_target(fresh=True, timeout=self.timeout)
        require(self.recovery['candidate_database_id'] != self.recovery['previous_database_id'],
                'The new PostgreSQL volume returned the original cluster identity')
        self.save()
        self.inventory_major()
        operation = Restore(self.state, str(backup_directory(self.state, self.settings)), '/backups/' + Path(self.recovery['backup']).name,
                            self.recovery['sha256'], self.timeout, True, True, recovery_owner=str(self.candidate),
                            target_version=self.recovery_version, rollback=False,
                            expected_target=self.recovery['candidate_database_id'])
        require(operation.execute() == 0, 'could not restore the safety dump into the new PostgreSQL major')
        if self.recovery['candidate_postgres_major'] >= 19:
            # start_release recreates PostgreSQL. Verify the restored keys on the pinned server first.
            key_readiness.check_keys(operation.container)
        if self.previous_major == 18 and self.recovery['candidate_postgres_major'] == 19:
            # The owner validates V17 and rejects unresolved rows. Normal migration still gates cutover.
            for mode in ('install-v17', 'convert-v17'):
                operation.verify_live()
                self.dc(self.candidate, 'run', '--rm', '--no-deps', '-T',
                        '-e', 'POSTGRES_MIGRATION_MODE=' + mode,
                        '-e', 'CHRONICLE_RESTORE_SOURCE=' + self.recovery['previous_database_id'],
                        '-e', 'CHRONICLE_RESTORE_TARGET=' + self.recovery['candidate_database_id'],
                        'migrate', check=True)
        stop = self.state / STOP_MARKER
        if stop.is_file() and stop.read_text() == RESTORED_STOP:
            stop.unlink()  # the update itself starts the application next

    def verify_previous(self):
        """The previous release's own verification while it still serves: the FAIL messages, or
        None when it could not run or failed without naming a check ("could not run" is not
        "nothing failed")."""
        try:
            result = run(['./chronicle', 'verify'], cwd=self.previous, capture=True, timeout=verification_timeout(self.previous))
        except (OSError, subprocess.SubprocessError) as error:
            warn("update.verify-before-unavailable", detail=str(error))
            return None
        failed = failed_checks(result.stdout or '')
        if result.returncode and not failed:
            warn("update.verify-before-unavailable",
                 detail=f'the pre-update verification exited {result.returncode} without naming a check')
            return None
        if failed:
            warn("update.verify-before-failed", count=len(failed), detail='; '.join(failed))
        return failed

    def migrate_settings(self, version):
        """Apply every settings migration the update can derive; only an underivable value refuses."""
        image = value(read_env(self.candidate / '.env.example'), 'CADDY_IMAGE')
        self.settings, notes = migrate_settings(self.settings, lambda password: caddy_hash(image, password),
                                                select_core=self.select_core, previous_version=version)
        _, dropped = compose_selection(self.settings, self.previous)
        kept = self.state / LOCAL_EDITS_DIR / version
        for name in dropped:
            path = Path(name)
            source = self.previous / path
            if source.is_file() and not source.is_symlink():
                # Mirror external paths separately so equal basenames cannot overwrite each other or a bundled edit.
                if path.is_absolute() or '..' in path.parts:
                    relative = Path('external-compose') / source.resolve().relative_to('/')
                else:
                    relative = Path('selfhost') / path
                for parent in reversed(relative.parents):
                    (kept / parent).mkdir(parents=True, mode=0o700, exist_ok=True)
                target = kept / relative
                write_bytes(target, source.read_bytes())
                notes.append(f'COMPOSE_FILE entry {name} is not part of the release and was left out; a copy is in {target}')
            else:
                notes.append(f'COMPOSE_FILE entry {name} is not part of the release and was left out')
        for note in notes:
            warn("update.settings-note", detail=note)

    def select_core(self, subnet):
        """A free /24 for the candidate's internal core network, chosen as setup chooses one. The
        host's network table is environment: unreadable, it warns and takes the shipped default."""
        try:
            prefix = run(['python3', str(self.candidate / 'network-subnet.py'), 'select-core', subnet, self.project],
                         capture=True, check=True).stdout.strip()
        except (OSError, subprocess.SubprocessError) as error:
            prefix = f'unavailable ({error})'
        if not re.fullmatch(r'\d{1,3}\.\d{1,3}\.\d{1,3}', prefix):
            fallback = default_core_prefix(self.candidate)
            warn("update.core-network-default", prefix=fallback, detail=prefix)
            prefix = fallback
        return prefix

    def snapshot(self):
        self.recheck_keys()
        backup = backup_directory(self.state, self.settings) / f'pre-upgrade-{time.time_ns()}-{uuid.uuid4().hex}.sql.gz'
        publish_journal(self.marker, {RECOVERY_FILE: json_text(self.recovery)})
        from .update import HANDOFF_FILE
        (self.state / HANDOFF_FILE).unlink(missing_ok=True)
        close_ingress(self.state)
        # The complete record is published atomically before the first stop.
        services = self.dc(self.previous, 'config', '--services', capture=True, check=True).stdout.splitlines()
        writers = application_services(services)
        self.dc(self.previous, 'stop', *writers, check=True)
        running = self.dc(self.previous, 'ps', '--status', 'running', '--services', capture=True,
                          check=True).stdout.splitlines()
        require('postgres' in running and not set(writers).intersection(running),
                'application writers did not stop; database dump was not started')
        backups = backup_directory(self.state, self.settings)
        require(backups.is_dir() and not backups.is_symlink(), 'unsafe or missing backups directory')
        backups.chmod(0o700)
        partial = backup.with_suffix(backup.suffix + '.partial')
        _, environment = release_command(self.previous, self.project, self.previous_names)
        environment['RELEASE_VERSION'] = self.recovery_version

        def check_container():
            current = self.dc(self.previous, 'ps', '-q', 'postgres', capture=True, check=True).stdout.strip()
            require(current == self.previous_postgres, 'PostgreSQL container changed during the upgrade backup')

        check_container()
        try:
            digest = rollback_dump(['docker', 'exec', self.previous_postgres, '/bin/bash', '-ceu', ROLLBACK_DUMP,
                                    'chronicle-dump', self.recovery['previous_database_id']],
                                   partial, cwd=self.previous, env=environment)
            check_container()
            durable_replace(partial, backup)
        finally:
            partial.unlink(missing_ok=True)
        from .storage import upgrade_dump_identity
        protect_dump(self.marker, backup, digest, backups=backups)
        write_json(self.state / '.chronicle-database' / (backup.name + '.json'),
                   upgrade_dump_identity(backup, backup.lstat()))
        self.recovery.update(backup=str(backup), sha256=digest)
        self.save()

    def start(self):
        self.recheck_keys()
        self.dc(self.previous, 'stop', check=True)
        # A refusal before migration must leave the previous data intact.
        def migrating():
            self.recovery['phase'] = RECOVERY_PHASE
            self.save()
        if self.recovery.get('fresh_database'):
            migrating()  # A major update restores into separate volumes and never replays over the old data.
        self.dc(self.previous, 'down', '--remove-orphans', check=True)
        os.chdir(self.candidate)
        os.environ['COMPOSE_FILE'] = ':'.join(self.names)
        first_backup = None
        try:
            if self.recovery.get('fresh_database'):
                self.restore_into_new_major()
                if 'overlays/backups.yml' in self.names:
                    database = value(self.settings, 'POSTGRES_DB', 'chronicle')
                    first_backup = first_backup_context(backup_directory(self.state, self.settings), database, self.recovery)
            start_release(self.candidate, self.project, self.names, self.timeout,
                          None if self.recovery.get('fresh_database') else migrating)
        except subprocess.CalledProcessError:
            self.failed_services = save_failed_service_logs(self.candidate, self.project, self.names, self.state)
            raise
        certificates = certificate_digest(self.state)
        verify_release('./chronicle', self.baseline, first_backup=first_backup)
        record_applied_certificates(self.state, certificates)
        # Ownership and the front door belong to the transaction: written before the durable commit,
        # so a failure here rolls the update back and an interruption after the commit finds them
        # in place (a resumed COMMITTED recovery writes them again).
        transfer_deployment(self.candidate, Path(self.recovery['front_door']), self.state)
        from .reconcile import install_after_transfer
        # Only the schedule is optional: ownership was written and checked above.
        install_after_transfer(self.candidate / 'chronicle', self.state, self.project)
        self.recovery['phase'] = COMMITTED
        self.save()  # After this durable commit, recovery must never restore the old dump.
        record_major_transition(self.state, self.recovery)
        open_ingress(self.state)
        clear_recovery(self.marker)
        ui.show("update.verified", version=self.candidate_version, candidate=self.candidate)
        report_release_readiness(self.candidate, self.project, self.names)


def record_major_transition(state, recovery):
    # Failed attempts retain volume inventories for cleanup, never as rollback policy.
    if not recovery.get('major_from') or recovery['owner'] == recovery['previous']:
        return
    from .release import parse_version
    version = recovery['major_from']
    parse_version(version, 'previous database release')
    path = Path(state) / '.chronicle-database' / f'committed-from-{version}.json'
    write_json(path, {'project': recovery['project'], 'previous': recovery['previous'], 'owner': recovery['owner'],
                      'candidate_postgres_major': recovery['candidate_postgres_major'],
                      'previous_database_id': recovery['previous_database_id'],
                      'candidate_database_id': recovery['candidate_database_id']})


def clear_recovery(marker):
    from .update import HANDOFF_FILE
    (marker.parent / HANDOFF_FILE).unlink(missing_ok=True)
    retired = marker.with_name(marker.name + '.completed')
    if retired.exists():
        shutil.rmtree(retired)
    durable_replace(marker, retired)
    remove_dump_hold(marker)
    shutil.rmtree(retired)


ROLLBACK_STOP = 'rollback in progress\n'
# Journal phases whose resumption restores the safety dump again; anything accepted meanwhile is lost.
RESTORE_PENDING = (RECOVERY_PHASE, 'rollback-restore')


def settle_failed_recovery(state):
    """Leave a failed update recovery or rollback in a state cron and the operator can act on.

    The journal stays, so `./chronicle update` resumes it. Reconciliation resumes: its `up` refuses
    the journal and logs the failure on every run instead of pausing silently. Ingress reopens,
    unless a dump replay or abandoning the candidate cluster could lose new uploads."""
    state = Path(state)
    try:
        record = json.loads((state / UPGRADE_LOCK / RECOVERY_FILE).read_text())
        phase = record.get('phase')
    except (OSError, ValueError, AttributeError):
        phase = None
    if phase in RESTORE_PENDING and not os.path.lexists(fence_path(state)):
        return  # Replay preflight refused before closing ingress or pausing reconciliation.
    stop = state / STOP_MARKER
    try:
        if stop.is_file() and not stop.is_symlink() and stop.read_text() == ROLLBACK_STOP:
            stop.unlink()
    except OSError as error:
        warn("update.reconcile-not-resumed", detail=str(error))
    # rollback-restored precedes stopping the candidate. It may still serve the new cluster.
    if phase is None or phase in RESTORE_PENDING or (phase == 'rollback-restored' and record.get('fresh_database')):
        warn("update.ingress-closed")
        return
    try:
        open_ingress(state)
    except OSError as error:
        warn("update.ingress-reopen-failed", detail=str(error))
        return
    warn("update.recovery-incomplete")


def mark_failed(state):
    """Record on the journal that the update itself failed, before its rollback starts. A rerun that
    finds a journal without this mark is finishing an interrupted update (killed process, host
    restart, a recovery that was itself interrupted): after recovering it updates again. With the
    mark it only finishes the rollback and reports the failure. rollback() keeps the key."""
    path = Path(state) / UPGRADE_LOCK / RECOVERY_FILE
    record = json.loads(path.read_text())
    record['failed'] = True
    write_json(path, record)


def recover_update(state):
    """Called under the operation lock, including after SIGKILL or host restart. Returns False when
    no update was pending, else the release directory that serves afterwards: the candidate when the
    recovered update had committed, the previous release after a rollback."""
    marker = Path(state) / UPGRADE_LOCK
    if not marker.exists():
        return False
    recovery = json.loads((marker / RECOVERY_FILE).read_text())
    require(recovery.get('restore_into') != 'previous' and not recovery.get('previous_major_restored'),
            'Interrupted cross-major rollback. Preserve both clusters and review current withdrawals before recovery.')
    previous, candidate = Path(recovery['previous']), Path(recovery['owner'])
    require(Path.cwd().resolve() in (previous, candidate), "update.incomplete-elsewhere", previous=previous,
            detail=f'incomplete update; run update from {previous} or {candidate}')
    settings = {}
    if recovery['phase'] != COMMITTED:
        from .restore import ROLLBACK_OPERATION
        settings = read_env(previous / '.env')
        require(state_directory(previous, settings) == Path(state).resolve(),
                'previous settings no longer point to the locked recovery state directory')
        if recovery.get('operation') == ROLLBACK_OPERATION:
            verification_timeout(previous)
    names = running_selection(settings, previous) if settings else []
    project = recovery.get('project') or compose_project(settings)
    # A failed final check must not cause automatic recovery to recreate a
    # running PostgreSQL using cached keys. Check again on journal resumption.
    if recovery['phase'] == PREPARED and recovery.get('check_encryption_keys'):
        postgres = compose_release(previous, project, names, 'ps', '-q', 'postgres',
                                   capture=True, check=True).stdout.strip()
        if postgres:
            key_readiness.check_keys(postgres)
    # Rollback closes ingress itself after checking that the dump can be replayed.
    if recovery['phase'] not in RESTORE_PENDING:
        close_ingress(state)
    try:
        return resume_recovery(state, marker, recovery, previous, candidate, settings, names, project)
    except BaseException:
        settle_failed_recovery(state)
        raise


def start_recovered_release(state, recovery, previous, project, names, settings, *, reverting=False):
    """Count the recovery identity check against the same deadline as starting the release."""
    from .database_identity import verify_recovery
    timeout = value(settings, 'START_WAIT_TIMEOUT_SECONDS', DEFAULT_STARTUP_TIMEOUT_SECONDS)
    budget = StartupBudget(startup_timeout(timeout, 'START_WAIT_TIMEOUT_SECONDS'))
    with budget.stage('PostgreSQL'):
        verify_recovery(state, recovery, previous, project, names, reverting=reverting)
    start_release(previous, project, names, timeout, budget=budget)


def resume_recovery(state, marker, recovery, previous, candidate, settings, names, project):
    if recovery['phase'] == PREPARED:
        start_recovered_release(state, recovery, previous, project, names, settings)
        verify_release(previous / 'chronicle', recovery.get('baseline', []))
        recovery['phase'] = COMMITTED
        recovery['owner'] = str(previous)
        write_json(marker / RECOVERY_FILE, recovery)
        open_ingress(state)
        clear_recovery(marker)
        (candidate / '.env').unlink(missing_ok=True)
    elif recovery['phase'] == COMMITTED:
        active = Path(recovery['owner'])
        os.chdir(active)
        verify_release(active / 'chronicle', recovery.get('baseline', []))
        record_major_transition(state, recovery)
        if recovery.get('front_door') and active.resolve() != previous.resolve():
            transfer_deployment(active, Path(recovery['front_door']), state)
        open_ingress(state)
        if recovery.get('settings_archive'):
            (Path(state) / STOP_MARKER).unlink(missing_ok=True)
        clear_recovery(marker)
        ui.show("update.committed-recovered", candidate=active)
        return active
    else:
        from .restore import ROLLBACK_OPERATION, ROLLBACK_PHASES, rollback
        require(recovery['phase'] in (RECOVERY_PHASE, *ROLLBACK_PHASES), 'unrecognized update recovery phase')
        os.chdir(candidate)
        # An update's own rollback needs no operator answer; the operator's rollback asks again
        # before it replays the dump, as the operator's own `./chronicle rollback` without --yes does.
        require(rollback(previous, recovery.get('dump') or '/backups/' + Path(recovery['backup']).name,
                         recovery['sha256'], recovery.get('operation') != ROLLBACK_OPERATION, locked_state=state) == 0,
                'automatic rollback failed; retain recovery state')
    os.chdir(previous)
    os.environ['CHRONICLE_OPS_VERSION'] = value(settings, 'RELEASE_VERSION', 'unknown')
    ui.show("update.previous-restored", previous=previous)
    return previous


def upgrade(previous, candidate):
    previous, candidate = Path(previous).resolve(), Path(candidate).resolve()
    settings = read_env(previous / '.env')
    state = state_directory(previous, settings)
    descriptor = acquire_operation_lock(state)
    began, status, operation = time.monotonic(), 1, None
    origin = Path.cwd()
    try:
        require((previous / '.env').stat().st_mode & 0o777 == 0o600, "update.env-mode", path=previous / '.env')
        settings = read_env(previous / '.env')
        require(state_directory(previous, settings) == state, "update.state-changed")
        os.environ.update(CHRONICLE_OPS_STATE=str(state), CHRONICLE_OPS_BACKUPS=str(backup_directory(state, settings)),
                          CHRONICLE_OPS_PROJECT=compose_project(settings),
                          CHRONICLE_OPS_VERSION=value(settings, 'RELEASE_VERSION', 'unknown'))
        os.environ.setdefault(ENABLED_ENV, value(settings, ENABLED_ENV, 'true'))
        require_current_owner(previous, state, os.environ['CHRONICLE_OPS_PROJECT'])
        operation = Upgrade(previous, candidate, state, settings)
        operation.prepare()
        operation.snapshot()
        operation.start()
        os.environ['CHRONICLE_OPS_VERSION'] = value(read_env(candidate / '.env'), 'RELEASE_VERSION', 'unknown')
        status = 0
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, Interrupted) as error:
        if isinstance(error, OperatorError):
            ui.render(error.message_id, sys.stdout, **error.fields)
        else:
            ui.show("update.upgrade-failed", detail=str(error) or type(error).__name__)
        status = error.status if isinstance(error, Interrupted) else 1
        if (state / UPGRADE_LOCK / RECOVERY_FILE).exists():
            try:
                os.chdir(previous)
                if not isinstance(error, Interrupted):
                    try:
                        mark_failed(state)
                    except (OSError, ValueError, KeyError) as mark_error:  # never in the way of the rollback
                        warn("update.mark-failed-unrecorded", detail=str(mark_error))
                # A failure after the durable commit is finished forward: the candidate serves.
                if Path(recover_update(state) or previous).resolve() == candidate:
                    status = 0
            except (OSError, ValueError, KeyError, subprocess.SubprocessError, Interrupted) as recovery_error:
                ui.show("update.rollback-incomplete", selfhost=previous, detail=str(recovery_error))
        else:
            # No journal: the snapshot never published one, so the previous release was never stopped.
            ui.show("update.nothing-stopped")
    finally:
        try:
            failed = operation.failed_services if operation else []
            finish_operation('upgrade', status, 'migration_failed' if 'migrate' in failed else 'upgrade_failed', began)
        finally:
            os.chdir(origin)
            release_operation_lock(descriptor)
    return status
