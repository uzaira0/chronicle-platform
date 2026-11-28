"""Pinned images that tests run and no shipped Dockerfile uses."""

# A bare Debian 13: root by default, apt, no CA bundle and no /usr/lib/ssl (the apt helper's CA test
# depends on that). The tests took it from the Debian stage of selfhost/Dockerfile.fluentbit until that
# stage went on 2026-11-26 (Fluent Bit 5.2.0 ships the four builds it unpacked); same digest.
DEBIAN_13_SLIM = 'debian:13-slim@sha256:f6b08b09a05725f9431502d3b5714f5c4576e82c1a84fa1debe0c24a7e0c3ec4'
