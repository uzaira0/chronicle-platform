"""Sample values for operator messages, and the main screens of each command.

SAMPLES fills every {placeholder} a message uses, so each message can be rendered and checked.
SCREENS lists each command's main states (name, message id, fields); the per-area lists live in
operator_screens_<area>.py beside this file and are collected here. test_operator_ui.py checks
their composition at 60, 80 and 120 columns. The screenshot script uses the same cases."""
import importlib
from pathlib import Path

SAMPLES = {
    "command": "chronicle setup",
    "usage": "chronicle doctor [--json]",
    "address": "10.0.0.5",
    "addresses": "127.0.0.1 10.0.0.5 192.168.1.20",
    "name": "INTERNAL_PORT",
    "port": "8081",
    "holder": "127.0.0.1:8081",
    "path": "/srv/chronicle/selfhost/.env",
    "file": "/srv/chronicle/selfhost/.env",
    "file_command": "/srv/chronicle/selfhost/.env",
    "folder": "/srv/chronicle/selfhost",
    "state": "/srv/chronicle/state",
    "selfhost": "/srv/chronicle/chronicle-selfhost-2026.12.8/selfhost",
    "version": "2026.12.8",
    "current": "2026.12.7",
    "project": "chronicle-selfhost",
    "suggested": "chronicle-selfhost-2",
    "other": "/srv/other/selfhost/docker-compose.yml",
    "mode": "644",
    "service": "backend",
    "services": "backend, web",
    "url": "https://chronicle.example.org",
    "origin": "https://chronicle.example.org",
    "dashboard": "https://127.0.0.1:8081",
    "grafana": "https://127.0.0.1:3000",
    "host": "chronicle-01.lab.example.edu",
    "user": "jsmith",
    "domain": "chronicle.example.org",
    "fingerprint": "256 SHA256:3QF9h7LWk2c+abcdefghijklmnopqrstuvwxyzABCD release-signing (ED25519)",
    "tools": "curl openssl",
    "tool": "curl",
    "found": "2.12.2",
    "minimum": "2.17.0",
    "count": "3",
    "days": "7",
    "setting": "BACKUP_KEEP_DAYS",
    "value": "30d",
    "answer": "maybe",
    "viewer": "alex",
    "study": "6f1c2a9e-1d2b-4c3d-8e9f-0a1b2c3d4e5f",
    "operation": "0b7e9d4c-2a1f-4e3d-9c8b-7a6f5e4d3c2b",
    "secret": "dashboard",
    "seconds": "300",
    "bytes": "67108864",
    "size": "5 GiB",
    "free": "3 GiB",
    "release": "/srv/chronicle/chronicle-releases/2026.12.8/chronicle-selfhost-2026.12.8/selfhost",
    "releases": "/srv/chronicle/chronicle-releases",
    "digest": "9d8292a4b606085089fedbe526d26c8036e9a57da43b67ac3e97f44545e6bd9d",
    "time": "9 Dec 2026, 03:01",
    "date": "9 Dec 2026",
    "dump": "/srv/chronicle/state/backups/daily/chronicle-20261209-030100.sql.gz",
    "summary": "The backup location has 3 GiB free.",
    "action": "Free some space in the backup location.",
    "detail": "",
    "list": "web, backend",
    "subnet": "172.30.0.0/24",
    "retention": "30d",
    "webhook": "",
    "local": "https://192.168.1.20",
    "mode_name": "behind a load balancer",
    "edited": "/srv/chronicle/chronicle-selfhost-2026.12.7/selfhost/.env",
    "active": "/srv/chronicle/chronicle-releases/2026.12.8/chronicle-selfhost-2026.12.8/selfhost/.env",
    "candidate": "/srv/chronicle/chronicle-releases/2026.12.8/chronicle-selfhost-2026.12.8/selfhost",
    "previous": "/srv/chronicle/chronicle-selfhost-2026.12.7/selfhost",
    "front": "/srv/chronicle/chronicle-selfhost-2026.12.7/selfhost",
    "owner": "/srv/chronicle/chronicle-releases/2026.12.8/chronicle-selfhost-2026.12.8/selfhost",
    "kept": "/srv/chronicle/state/local-edits/2026.12.7/selfhost",
    "relative": "selfhost/docker-compose.yml",
    "prefix": "172.31.5",
    "old": "17",
    "new": "18",
    "pin": "ghcr.io/uzaira0/chronicle-backend@sha256:9d8292a4b606085089fedbe526d26c8036e9a57da43b67ac3e97f44545e6bd9d",
}


def sample_fields(message):
    """A value for every placeholder of message (a chronicle_ops.ui.Message)."""
    from chronicle_ops.ui import placeholders
    return {name: SAMPLES.get(name, f"<{name}>") for name in placeholders(message)}


def screens():
    collected = []
    here = Path(__file__).resolve().parent
    for path in sorted(here.glob("operator_screens_*.py")):
        module = importlib.import_module(path.stem)
        collected.extend(module.SCREENS)
    return collected
