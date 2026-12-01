"""Generate and sign with ephemeral SLH-DSA keys in a test's private directory."""
from pathlib import Path
import subprocess


def slh_keygen(key, public_key):
    subprocess.run(['openssl', 'genpkey', '-algorithm', 'SLH-DSA-SHAKE-256s', '-out', key],
                   check=True, timeout=30)
    subprocess.run(['openssl', 'pkey', '-in', key, '-pubout', '-out', public_key],
                   check=True, timeout=30)


def slh_sign(key, checksum):
    signature = Path(str(checksum) + '.slh-dsa')
    subprocess.run(['openssl', 'pkeyutl', '-sign', '-inkey', key, '-rawin', '-in', checksum, '-out', signature],
                   check=True, timeout=30)
    return signature
