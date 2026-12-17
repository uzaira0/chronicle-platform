"""Validate the named setup handoff and atomically publish deployment settings."""

import ipaddress
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from .common import compose_project, require, run
from .credentials import GENERATION_DATES_KEY, SETUP_SECRETS, setup_credentials
from .env_migration import merge_env
from .envfile import parse_env_text, read_env, set_env_values, value
from .host_memory import SMALL_HOST_LIMITS, SMALL_HOST_MEMORY_KIB, rendered_services, require_memory, total_memory_kib
from .receipts import write_text

SETUP_FIELDS = (
    *(secret.env_key for secret in SETUP_SECRETS),
    'DOMAIN',
    'COMPOSE_FILE',
    'INTERNAL_BIND',
    'TESTING_LOGIN_ENABLED',
    'DASHBOARD_PASSWORD_HASH',
    'HTTP_BIND',
    'POOL_LISTENER_TLS',
    'REQUIRE_MFA',
    'CHRONICLE_STATE_DIR',
    'GRAFANA_BIND',
    'METRICS_RETENTION',
    'LOGS_RETENTION',
    'BACKUP_KEEP_DAYS',
    'BACKUP_KEEP_WEEKS',
    'BACKUP_KEEP_MONTHS',
    'PRE_OP_BACKUP_KEEP_DAYS',
    'COMPOSE_PROJECT_NAME',
    'HTTP_PORT',
    'INTERNAL_PORT',
    'CHRONICLE_REVIEWER_ACCESS_ENABLED',
    'CHRONICLE_REVIEWER_ACCESS_SECRET',
    'CHRONICLE_REVIEWER_STUDY_ID',
    'CHRONICLE_REVIEWER_PARTICIPANT_ID',
    'CHRONICLE_PUBLIC_BASE_URL',
    'LOCAL_HTTPS_PORT',
    'LOCAL_HTTP_PORT',
    'GRAFANA_PORT',
    'CHRONICLE_SUBNET',
    'CHRONICLE_CORE_PREFIX',
    'CHRONICLE_ALERT_WEBHOOK_URL',
    'CADDY_TRUSTED_PROXIES',
    'POOL_ALLOWED_IPS',
    'DASHBOARD_ALLOWED_IPS',
    'DASHBOARD_BASE_URL',
    'PUBLIC_HTTP_ENABLED',
    'LB_MAX_BODY_BYTES',
    'LB_IDLE_TIMEOUT_SECONDS',
    'LB_MAX_HEADER_BYTES',
)


def setup_inventory(state, project, rerun):
    """Recognize Chronicle evidence without opening another installation's settings or data."""
    from . import database_identity as identity, release

    projects = set()
    local_projects = set()
    here = {Path(state).resolve(), Path.cwd().resolve()}
    for row in release.compose_projects():
        name = row.get('Name')
        if not name:
            continue
        for config in (row.get('ConfigFiles') or '').split(','):
            if not Path(config).is_absolute():
                continue
            directory = Path(config).parent
            if directory.resolve() in here:
                local_projects.add(name)
            if os.path.lexists(directory / identity.MARKER) or os.path.lexists(directory / 'chronicle/cluster-id'):
                projects.add(name)

    reservation = identity.read_identity(Path(state) / identity.KEYRING_RESERVATION) if rerun else None
    roles: dict[str, set[str]] = {}
    for volume in identity.docker_volumes():
        match = re.fullmatch(r'([a-z0-9][a-z0-9_-]*)_(postgres_data|postgres_tde_keyring|guard_secrets)'
                             r'(?:_19)?(?:_[0-9a-f]{32})?', volume)
        if not match:
            continue
        name, role = match.groups()
        # A volume at the exact destination would be reused even without Compose labels.
        require(rerun or name != project or role == 'guard_secrets',
                f'Volume {volume} already exists. Resume {name} with ./chronicle up in its original directory.')
        result = run(['docker', 'volume', 'inspect', '--format', '{{json .Labels}}', volume],
                     check=True, capture=True, timeout=15)
        labels = json.loads(result.stdout) or {}
        require(isinstance(labels, dict), 'Invalid Docker volume labels.')
        if reservation and labels.get(identity.KEYRING_LABEL) == reservation:
            require(name == project, f'This key store belongs to {name}. Restore its original settings '
                    'and run ./chronicle up in its original directory.')
        if ((labels.get('com.docker.compose.project') == name and labels.get('com.docker.compose.volume') == role) or
                (role == identity.KEYRING_VOLUME and volume == identity.default_keyring(name) and
                 labels.get(identity.KEYRING_PROJECT) == name and labels.get(identity.KEYRING_ROLE) == role)):
            roles.setdefault(name, set()).add(role)
    # postgres_data is common to unrelated stacks. Require corroborating evidence.
    for name, found in roles.items():
        if 'postgres_tde_keyring' in found or {'postgres_data', 'guard_secrets'} <= found:
            projects.add(name)
    for name in projects & local_projects:
        require(rerun and name == project,
                f'This directory already belongs to {name}. Resume it with ./chronicle up.')
    return projects, roles.get(project, set())


def check_setup_project(state, project, *, rerun, explicit):
    """Run under the setup lock before publishing either first-start authorization or .env."""
    from . import database_identity as identity

    marker = identity.recorded(state)
    if not rerun:
        require(marker in (None, identity.FRESH) and not os.path.lexists(Path(state) / identity.OWNER_FILE)
                and not os.path.lexists(Path(state) / 'chronicle/cluster-id')
                and not os.path.lexists(Path(state) / identity.KEYRING_RESERVATION),
                'This directory already has Chronicle state. Recover its original settings first, '
                'then run ./chronicle up in its original directory.')
    try:
        projects, roles = setup_inventory(state, project, rerun)
    except subprocess.SubprocessError as error:
        raise ValueError('Could not check Docker for existing Chronicle installations. Retry setup.') from error
    if rerun:
        # Settings may point to a relocated state directory before first start. A settings
        # rewrite cannot mint a fresh identity there. OPS-01 still checks it at startup.
        if marker is None:
            require(not projects and not roles, f'Cannot identify the original database. {identity.HINT}')
        elif marker.isdigit():
            require('postgres_data' in roles,
                    f'Could not match the original database to project {project}. {identity.HINT}')
        return
    # COMPOSE_PROJECT_NAME may be inherited from the shell without any intent to start a second study.
    separate = explicit and os.environ.get('CHRONICLE_SEPARATE_PROJECT') == project
    if project in projects or (projects and not separate):
        existing = project if project in projects else sorted(projects)[0]
        raise ValueError(f'Chronicle project {existing} already exists. Run ./chronicle up in its original directory. '
                         'For a separate installation in a new directory, confirm a distinct name with '
                         'COMPOSE_PROJECT_NAME=new-study CHRONICLE_SEPARATE_PROJECT=new-study ./chronicle setup.')


def parse_setup_fields(raw):
    if not raw.endswith(b'\0'):
        raise ValueError('setup records must be NUL terminated')
    values = {}
    for record in raw[:-1].split(b'\0'):
        name, separator, encoded = record.partition(b'=')
        if not separator or name.decode('utf-8') not in SETUP_FIELDS:
            raise ValueError('unknown or malformed setup field')
        key = name.decode('utf-8')
        if key in values:
            raise ValueError('duplicate setup field: ' + key)
        values[key] = encoded.decode('utf-8')
    missing = set(SETUP_FIELDS) - values.keys()
    if missing:
        raise ValueError('missing setup fields: ' + ', '.join(sorted(missing)))
    return values


def validate_alert_webhook(alert_webhook):
    """The rule guard-config.sh --validate-alert-webhook applies at the setup prompt: HTTPS, or plain
    HTTP to this host's loopback only; no credentials, quotes, spaces or line breaks."""
    if alert_webhook:
        from .egress import is_local
        parsed = urlsplit(alert_webhook)
        if parsed.scheme not in ('https', 'http') or not parsed.hostname or parsed.username or parsed.password or (
            parsed.scheme == 'http' and not is_local(parsed.hostname)) or any(
            char in alert_webhook for char in "'\"\\\r\n \t"
        ):
            from .ui import OperatorError
            raise OperatorError('settings.alert-address-invalid',
                                detail='alert webhook must be an HTTPS URL without credentials, quotes or line breaks')


def append_unique_list_setting(text, existing, key, item, separator):
    items = [entry for entry in value(existing, key).split(separator) if entry]
    if item not in items:
        items.append(item)
    return set_env_values(text, {key: (separator or ' ').join(items)}, require_existing=False)


def add_management_origin(s, existing, management_url):
    if management_url:
        parsed = urlsplit(management_url)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.path or parsed.query or parsed.fragment or parsed.username:
            from .ui import OperatorError
            raise OperatorError('settings.dashboard-address-invalid', detail='researcher URL must be an HTTPS origin')
        try:
            ipaddress.ip_address(parsed.hostname)
            san = 'IP:' + parsed.hostname
        except ValueError:
            san = 'DNS:' + parsed.hostname
        s = append_unique_list_setting(s, existing, 'INTERNAL_CERT_SANS', san, ',')
        s = append_unique_list_setting(s, existing, 'DASHBOARD_ORIGINS', management_url, None)
    return s


def apply_setup_memory(s, existing, compose_file):
    # The shipped ceilings (6.25 GB) assume an 8 GB host. On a smaller Linux host, size them to
    # the documented 4 GB pilot minimum so load cannot push the stack into the OOM killer.
    mem_kb = total_memory_kib()
    if not existing and mem_kb is not None and mem_kb < SMALL_HOST_MEMORY_KIB:
        s = set_env_values(s, SMALL_HOST_LIMITS, require_existing=False)
        from .ui import show
        show('host.memory-sized-small', mib=mem_kb // 1024,
             detail='sized backend/Postgres limits for a 4 GB host (see README Sizing)')
    if mem_kb is not None:
        services = rendered_services(parse_env_text(s), compose_file)
        if services is None:
            # check and up render the written .env and warn about the same ceilings.
            from .ui import show
            show('host.memory-unrendered', detail='could not render the Compose configuration to size memory ceilings')
        else:
            require_memory(services, mem_kb)
    return s


def write_setup_environment():
    fields = parse_setup_fields(sys.stdin.buffer.read())
    validate_alert_webhook(fields['CHRONICLE_ALERT_WEBHOOK_URL'])
    existing = read_env('.env') if Path('.env').exists() else {}
    from .storage import OVERLAY, fresh_restic_supported
    if not existing and fresh_restic_supported():
        fields['CHRONICLE_BACKUP_ENGINE'] = 'restic'
    for overlay in ('overlays/restic.yml', 'overlays/restic-copy.yml', 'overlays/restic-consent.yml'):
        if overlay in value(existing, 'COMPOSE_FILE').split(':'):
            fields['COMPOSE_FILE'] += ':' + overlay
    if value(existing, 'CHRONICLE_DATA_DIR'):
        fields['COMPOSE_FILE'] += ':' + OVERLAY
        if value(existing, 'CHRONICLE_STORAGE_GENERATION'):
            fields['COMPOSE_FILE'] += ':overlays/storage-move.yml'
    compose_file = fields['COMPOSE_FILE']
    text = merge_env(existing, Path('.env.example').read_text(), None, fields['CHRONICLE_STATE_DIR'],
                     compose_file.split(':'), preserve_images=True)
    credentials = setup_credentials(existing, fields)
    fields.update(credentials.values)
    from .egress import ALERT_EGRESS_ENV, alert_egress_for_url
    fields[ALERT_EGRESS_ENV] = alert_egress_for_url(fields['CHRONICLE_ALERT_WEBHOOK_URL'])
    fields[GENERATION_DATES_KEY] = json.dumps(credentials.generated_at, sort_keys=True)
    text = set_env_values(text, fields, require_existing=False)
    text = add_management_origin(text, existing, fields['DASHBOARD_BASE_URL'])
    text = apply_setup_memory(text, existing, compose_file)
    text = default_reconciliation(text, existing)
    write_text('.env', text)


def default_reconciliation(text, existing):
    """A new install on a host without Linux cron starts with reconciliation off instead of
    failing setup; an operator's saved choice is kept."""
    from .reconcile import ENABLED_ENV, unavailable
    if value(existing, ENABLED_ENV) or value(parse_env_text(text), ENABLED_ENV) != 'true':
        return text
    reason = unavailable()
    if not reason:
        return text
    from .ui import show
    show('reconcile.off-by-default', detail=reason)
    return set_env_values(text, {ENABLED_ENV: 'false'}, require_existing=False)


def confirm_storage_encryption():
    from .verify import STORAGE_ENCRYPTION_WAIVER, reviewed_storage_waiver, verify_backup_storage, verify_database_storage
    root = Path.cwd()
    settings_path = root / '.env'
    settings = read_env(settings_path)
    waiver = value(settings, STORAGE_ENCRYPTION_WAIVER)
    if reviewed_storage_waiver(waiver):
        return
    project = os.environ.get('CHRONICLE_OPS_PROJECT') or compose_project(settings)
    database_confirmed = verify_database_storage(project, waiver) == 0
    # Before the first start, Docker only reports the default storage hosting the key store.
    selected = value(settings, 'CHRONICLE_DATA_DIR')
    if selected:
        database_confirmed = verify_backup_storage(selected, waiver, 'database volume') == 0 and database_confirmed
    backup_confirmed = verify_backup_storage(os.environ.get('CHRONICLE_OPS_BACKUPS', root / 'backups'), waiver) == 0
    if database_confirmed and backup_confirmed:
        return
    from .ui import OperatorError, show
    required = 'confirmed encryption or a reviewed storage-encryption waiver is required'
    show('settings.waiver-question')
    try:
        waiver = input('Reviewed exception reference: ').strip()
    except EOFError:
        raise OperatorError('settings.waiver-required', detail=required) from None
    if not reviewed_storage_waiver(waiver):
        raise OperatorError('settings.waiver-required', detail=required)
    write_text(settings_path, set_env_values(settings_path.read_text(), {STORAGE_ENCRYPTION_WAIVER: waiver}, require_existing=False))
