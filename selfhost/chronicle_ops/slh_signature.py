"""Verify the second release signature before extracting the candidate, even on RHEL 9."""
import hashlib
from pathlib import Path
import sys

from .ui import OperatorError

PUBLIC_KEY = 'release-signing-slh-dsa.pub'
SUFFIX = '.slh-dsa'
MAX_PUBLIC_KEY_BYTES = 4096
WHEEL = 'slh_dsa-0.2.5-py3-none-any.whl'


def public_key(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_PUBLIC_KEY_BYTES:
        raise OperatorError('update.install-damaged', detail=f'missing or unsafe SLH-DSA public key: {path}')
    vendor = Path(__file__).resolve().parent / 'vendor'
    wheel = vendor / WHEEL
    lock = (vendor / 'requirements.txt').read_text('ascii').split('--hash=sha256:')[-1].strip()
    if not wheel.is_file() or hashlib.sha256(wheel.read_bytes()).hexdigest() != lock:
        raise OperatorError('update.install-damaged', detail='installed SLH-DSA verifier does not match its pinned digest')
    sys.path.insert(0, str(wheel))
    try:
        from slhdsa import PublicKey, shake_256s
    finally:
        sys.path.pop(0)
    try:
        key = PublicKey.from_pkcs(str(path))
    except (ValueError, TypeError, IndexError, KeyError, UnicodeError) as error:
        raise OperatorError('update.signature-refused', detail=f'invalid SLH-DSA public key: {path}') from error
    if key.par is not shake_256s or len(key.digest()) != 64:
        raise OperatorError('update.signature-refused', detail=f'release key must use SLH-DSA-SHAKE-256s: {path}')
    return key


def verify(checksum, signature, key_path):
    key = public_key(key_path)
    # FIPS 205 category 5, small-signature set: 29,792 bytes per release.
    if (signature.is_symlink() or not signature.is_file() or signature.stat().st_size != 29792
            or not key.verify_pure(checksum.read_bytes(), signature.read_bytes())):
        raise OperatorError('update.signature-refused', detail='missing or invalid SLH-DSA release signature; nothing extracted or executed')
