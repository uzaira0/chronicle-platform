"""Verification verdicts and dashboard password refusals."""

SCREENS = (
    ("verify-passed", "verify.passed", {}),
    ("verify-passed-behind-proxy", "verify.passed.behind-proxy", {}),
    ("verify-failed", "verify.failed", {}),
    ("verify-exposure", "verify.failed.exposure", {}),
    ("verify-password-both", "verify.password.both", {}),
    ("verify-password-missing", "verify.password.missing", {}),
    ("verify-password-empty", "verify.password.empty", {}),
)
