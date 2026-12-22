"""Supply the active signing bundle only over the private backend volume."""
import fcntl
import os
import select
import signal
import socket
import struct
import subprocess
import sys
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

import consent_check
import restic_set


@contextmanager
def listener(path):
    # secrets-init owns the parent for the operator and grants traversal to the backend group.
    directory = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.is_socket():
            path.unlink()
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(path))
            try:
                path.chmod(0o660)
                server.listen(8)
                yield server
            finally:
                path.unlink(missing_ok=True)
    finally:
        os.close(directory)


def respond(clients, repo, database, source):
    expected = f'{source["system_identifier"]} {source["timeline"]} {database}'.encode("ascii")
    pending = dict.fromkeys(clients, b"")
    ready = []
    deadline = time.monotonic() + 3
    while pending and (left := deadline - time.monotonic()) > 0:
        for client in select.select(list(pending), [], [], left)[0]:
            prefix = pending.pop(client)
            try:
                chunk = client.recv(len(expected) + 34 - len(prefix))
            except OSError:
                continue
            # A decision (?) or retry (!) lookup has a 32-byte selector. Truncation cannot request signing keys.
            if chunk and len(prefix + chunk) <= len(expected) + 33:
                pending[client] = prefix + chunk
            elif not chunk and prefix == expected:
                ready.append((client, None))
            elif not chunk and prefix.startswith((b"?", b"!")) and prefix[33:] == expected:
                ready.append((client, prefix[:33]))
            else:
                client.close()
    for client in pending:
        client.close()
    if not ready:
        raise ValueError("receipt database mismatch")
    with repo.consent_lock(reader=True, wait_seconds=10):
        history, (decision, data) = consent_check._sync_primary(repo, database, source, False, True, signing=True)
        header = struct.pack(">Q16s32s", decision["generation"], uuid.UUID(decision["signing_key_id"]).bytes,
                             bytes.fromhex(decision["signing_sha256"]))
        frame = header + data
        for client, lookup in ready:
            try:
                client.settimeout(0.25)
                if lookup is None:
                    client.sendall(frame)
                elif lookup.startswith(b"!"):
                    client.sendall(consent_check.retry_digest(history, lookup[1:], database, source))
                else:
                    client.sendall(consent_check.decision_digest(history, lookup[1:]))
            except ValueError as error:
                report_failure(error)
            except OSError:
                pass  # A disconnected caller cannot cancel the other replies.
            finally:
                client.close()


def timed_out(*_):
    # Per-client I/O failures are OSErrors. The batch deadline must escape those handlers.
    raise RuntimeError("receipt request timed out")


def serve_batch(server, database):
    with ExitStack() as stack:
        clients = [stack.enter_context(server.accept()[0])]
        signal.alarm(24)
        stack.callback(signal.alarm, 0)
        # The signing process survives database password rotation.
        restic_set.refresh_postgres_password()
        source = restic_set.consent_source(database)
        # Freeze membership before verification. No key or repository identity survives the batch.
        while len(clients) < 8 and select.select([server], [], [], 0)[0]:
            clients.append(stack.enter_context(server.accept()[0]))
        repo = restic_set.Repository(os.environ["RESTIC_REPOSITORY"])
        respond(clients, repo, database, source)


def main():
    signal.signal(signal.SIGALRM, timed_out)
    os.umask(0o077)
    database = restic_set.postgres()
    with listener(Path(os.environ["CHRONICLE_RECEIPT_SOCKET"])) as server:
        while True:
            try:
                serve_batch(server, database)
            except (OSError, ValueError, KeyError, RuntimeError, TypeError, subprocess.SubprocessError) as error:
                report_failure(error)


def report_failure(error):
    # Exception text can contain commands, connection details or participant data.
    trace = error.__traceback__
    while trace.tb_next:
        trace = trace.tb_next
    code = trace.tb_frame.f_code
    location = f"{Path(code.co_filename).name}:{trace.tb_lineno} ({code.co_name})"
    print(f"Receipt request refused. {type(error).__name__} at {location}", file=sys.stderr)


if __name__ == "__main__":
    main()
