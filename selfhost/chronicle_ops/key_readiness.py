"""Verify PG19 keys before a restart and record package versions before an update."""
import re
import subprocess
import uuid

from .common import require, run
from .database_identity import (
    KEYRING,
    MARKER,
    SYSTEM_ID,
    postgres_container,
    read_identity,
)
from .receipts import write_json, write_text
from .release import postgres_sql
from .ui import OperatorError

KEY_FILE = KEYRING + '/chronicle-keyring.per'
ERROR = 'doctor.keys.unsafe'


def check_preload(libraries):
    require(libraries.split(',')[0].strip() == 'pg_tde', ERROR,
            detail='PostgreSQL must load pg_tde first in shared_preload_libraries.')


def check_command(service):
    """Check the effective Compose command as well as the running server's setting."""
    command = service.get('command')
    detail = 'Cannot confirm shared_preload_libraries in the PostgreSQL startup command.'
    require(isinstance(command, list) and all(isinstance(arg, str) for arg in command), ERROR, detail=detail)
    settings = [i for i, arg in enumerate(command) if 'shared_preload_libraries' in arg.lower().replace('-', '_')]
    require(len(settings) == 1 and settings[0] > 0 and command[settings[0] - 1] == '-c'
            and command[settings[0]].startswith('shared_preload_libraries='), ERROR, detail=detail)
    check_preload(command[settings[0]].partition('=')[2])


def generation(container, prefix):
    # Only report a bounded identifier from the running server, never file contents or SQL diagnostics.
    try:
        name = postgres_sql(container, f'SELECT key_name FROM public.pg_tde_{prefix}key_info()')
    except (OSError, subprocess.SubprocessError):
        return ''
    key = 'WAL' if prefix else 'database'
    return f' Expected {key} generation {name}.' if re.fullmatch('[A-Za-z0-9_-]{1,100}', name) else ''


def check_keys(container):
    # The same file contains the database and server keys. An unreadable file can
    # produce "key not found", so check as the postgres uid before interpreting SQL.
    detail = f'{KEY_FILE} must be a readable, nonempty regular file owned by uid 26 with mode 0600.'
    prefix = None
    try:
        run(['docker', 'exec', '-u', '26', container, '/bin/bash', '-euc',
             'if [[ -x ${1%/*} && ! -e "$1" && ! -L "$1" ]]; then exit 42; fi; '
             '[[ ! -L "$1" && -f "$1" && -s "$1" && -r "$1" && $(stat -c "%u:%a" "$1") == 26:600 ]]',
             'check-key-file', KEY_FILE], quiet=True, check=True, timeout=15)
        detail = 'Cannot read shared_preload_libraries.'
        check_preload(postgres_sql(container, 'SHOW shared_preload_libraries'))
        # pg_tde 2.3 verification returns void and raises on failure. Require a
        # matching active file provider too. Never print or copy key material.
        for scope, prefix, provider in (('database', '', 'chronicle_keyring'), ('global', 'server_', 'chronicle_wal')):
            detail = f'Cannot verify the {scope} key against the {provider} file provider.'
            result = postgres_sql(container, f"""
                BEGIN READ ONLY;
                SET LOCAL search_path = pg_catalog;
                SELECT public.pg_tde_verify_{prefix}key();
                SELECT 'verified' FROM public.pg_tde_{prefix}key_info() k
                JOIN public.pg_tde_list_all_{scope}_key_providers() p
                  ON p.id = k.provider_id AND p.name = k.provider_name
                WHERE k.key_name <> '' AND p.name = '{provider}' AND p.type = 'file'
                  AND p.options->>'path' = '{KEY_FILE}';
                COMMIT;
            """)
            if result != 'verified':
                raise OperatorError(ERROR, detail=detail + generation(container, prefix), recovery=True)
    except (OSError, subprocess.SubprocessError) as error:
        missing = isinstance(error, subprocess.CalledProcessError) and error.returncode == 42
        if prefix is None:
            detail += generation(container, '') + generation(container, 'server_')
        else:
            detail += generation(container, prefix)
        raise OperatorError(ERROR, detail=detail, recovery=missing or prefix is not None) from None


def doctor():
    container = postgres_container()
    if not container:  # doctor_check_database reports a stopped service.
        return 0
    version = postgres_sql(container, 'SHOW server_version_num')
    if not version.isdigit():
        return 1
    if int(version) // 10000 < 19:
        return 0
    try:
        check_keys(container)
    except OperatorError as error:
        print(error.fields['detail'] + ('\x1frecovery' if error.fields.get('recovery') else ''))
        return 1
    print('PostgreSQL verified the database and WAL keys, key file permissions and pg_tde preload.')
    return 0


def package_version(target, major, *, image=False):
    # The SQL extension version (2.3) omits changes to the installed binary (2.3.0-5.3.el9).
    command = (['docker', 'run', '--rm', '--pull=never', '--network', 'none', '--read-only',
                '--cap-drop', 'ALL', '--entrypoint', '/bin/sh', target] if image else
               ['docker', 'exec', target, '/bin/sh'])
    # Release images remove SQLite, which rpm needs. PG19 records the EVR before removal.
    probe = """
        stamp=/usr/share/chronicle-pg-tde-version
        if [ "$1" = 19 ] && [ -e "$stamp" ]; then
            cat "$stamp"
        elif version=$(rpm -q --qf '%{EPOCHNUM}:%{VERSION}-%{RELEASE}' "percona-pg_tde$1" 2>/dev/null); then
            printf '%s' "$version"
        elif [ "$1" = 18 ]; then
            sha256sum /usr/pgsql-18/lib/pg_tde.so
        else
            exit 1
        fi
    """
    result = run([*command, '-ec', probe, 'pg-tde-version', str(major)],
                 capture=True, check=True, timeout=30).stdout.strip()
    # The unstamped 2026.12.12 release used Percona 18.7.1-2 (amd64 and arm64 respectively).
    if major == 18 and result in (
        '0cf305aa0c6309423cda852b080a9a704f9074a7039237093c6c6c6746fb9634  /usr/pgsql-18/lib/pg_tde.so',
        'ab4d7caf1bd896d2bc025cbf75e782d651bfa6d144969dd34b4cdf7c19015dd5  /usr/pgsql-18/lib/pg_tde.so',
    ):
        return '0:2.2.2-9.4.el9'
    version_order(result)
    return result


def version_order(version):
    # Compare the pg_tde upstream binary version, including its patch level.
    # An RPM rebuild alone changes the packaging release, not the upstream version.
    match = re.fullmatch(r'([0-9]+):([0-9]+[.][0-9]+[.][0-9]+)-([0-9]+(?:[.][0-9]+)*)[.]el9', version)
    if not match or len(version) > 100:
        raise ValueError('Cannot establish the installed pg_tde package version')
    return tuple(map(int, match[2].split('.')))


def check_versions(state, cluster, postgres, image, old, new):
    require(re.fullmatch(SYSTEM_ID, cluster), 'Missing cluster identity for pg_tde version checks')
    path = (state / MARKER).with_name('pg-tde-' + cluster)
    recorded = read_identity(path)
    running = package_version(postgres, old)
    previous = version_order(running)
    floor = version_order(recorded) if recorded is not None else previous
    if recorded is None or previous > floor:
        write_text(path, running + '\n')
    candidate = package_version(image, new, image=True)
    proposed = version_order(candidate)
    # Keep the comparison after journal cleanup, including refused downgrade attempts.
    evidence = {'cluster': cluster, 'previous_postgres': old, 'candidate_postgres': new,
                'previous_pg_tde': running, 'candidate_pg_tde': candidate, 'recorded_pg_tde': recorded}
    write_json(path.with_name(f'pg-tde-update-{uuid.uuid4().hex}.json'), evidence)
    require(previous >= floor and proposed >= previous and new >= old,
            f'Cannot downgrade PostgreSQL or pg_tde. Running {old} with {running}, '
            f'recorded {recorded or running}, candidate {new} with {candidate}')
    # On shared volumes automatic rollback would start the older binary against
    # potentially migrated key files. Only a major upgrade restores into fresh volumes.
    require(new != old or proposed == previous,
            f'Cannot change pg_tde from {running} to {candidate} on shared volumes. '
            'This release cannot roll back a key file migration on those volumes. '
            'Use a release with the same pg_tde version or restore into new volumes.')
