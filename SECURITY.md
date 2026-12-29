# Security policy

Chronicle handles research participant data.

## Self-host release signing key

Dual-signed releases authenticate the archive checksum with Ed25519 and
SLH-DSA-SHAKE-256s. The guided installer from GitHub checks the archive checksum
and the Ed25519 fingerprint against values pinned in that installer. This
trusts GitHub for the initial download. For independent verification, obtain
both public keys from a separate trusted source before installation. The
Ed25519 fingerprint is `SHA256:PuOdejZ2d1CQgrWEF/tf95asMPC5RnsbCidg1PB6VSo`.
See the optional manual checks for both signatures and the archive in [Quick start](selfhost/README.md#quick-start).

Releases through 2026.11.28 authenticate their next update with Ed25519 alone.
The first dual-signed release installs the SLH-DSA public key for future updates.
The maintainer can rotate the Ed25519 key using `scripts/endorse-release-key.sh`.
The installed key signs its successor in the `chronicle-release-key` namespace.
The [upgrade and rollback guide](selfhost/docs/UPGRADE-ROLLBACK.md#release-signatures-and-key-rotation)
gives the operator commands for replacing a lost or compromised SLH-DSA key
and explains which key is trusted after a rollback.

## Reporting a vulnerability

Use GitHub's private vulnerability reporting on the affected repository
(**Security → Report a vulnerability**). It reaches the maintainers without creating a
public issue. Include the component, steps to reproduce, and the impact. For a source
checkout, include the commit from `git rev-parse --short HEAD`. For a self-host release
bundle, include `release_version`, `source_revision`, and `public_revision` when present in
the bundle-root `release-manifest.json`; the archive may not contain Git metadata.

Do not open a public issue or pull request for a security problem, and do not test against
deployments you do not operate.

## What to expect

- Acknowledgement of the report, and a first assessment of severity.
- A fix on the default branch, with credit in the changelog unless you prefer to stay anonymous.
- Coordinated disclosure: we ask that you hold details until the fix has shipped.

## Supported versions

Only the tip of each repository's default branch receives security fixes in the source
repositories. Only the latest post-reset self-host release bundle receives security and
bug fixes. See the [release support policy](selfhost/README.md#support) and update guidance.
