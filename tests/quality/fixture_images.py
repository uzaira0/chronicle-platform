"""Pinned images shared with shipped Dockerfiles."""

import re
from pathlib import Path

# A bare Debian 13: root by default, apt, no CA bundle and no /usr/lib/ssl (the apt helper's CA test
# depends on that). Read fluentbit's stage so the tests use the same base as its package resolver.
DEBIAN_13_SLIM = re.search(
    r'^FROM (debian:13-slim@sha256:[0-9a-f]{64}) AS',
    (Path(__file__).resolve().parents[2] / 'selfhost/Dockerfile.fluentbit').read_text(), re.MULTILINE,
).group(1)
