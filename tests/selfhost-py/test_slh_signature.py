"""NIST ACVP and release trust-boundary checks for the detached hash-based signature."""
import base64
import json
import os
import subprocess
from pathlib import Path
import tempfile
import unittest

from chronicle_ops import release, slh_signature, update
from slh_fixture import slh_keygen, slh_sign
from update_fixture import prepare_update


class SlhSignatureTests(unittest.TestCase):
    def test_enrollment_creates_an_encrypted_key_once(self):
        script = Path(__file__).resolve().parents[2] / 'scripts/create-slh-signing-key.sh'
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            public = root / 'trusted.pub'
            command = ['bash', str(script), '--key-dir', folder, '--public-key', str(public)]
            env = dict(os.environ, CHRONICLE_RELEASE_SLH_PASSPHRASE_FD='0')
            passphrase = b'synthetic enrollment test only\n'
            subprocess.run(command, input=passphrase, env=env, check=True, capture_output=True, timeout=120)
            private = root / 'release-signing-slh-dsa.key'
            self.assertEqual(0o600, private.stat().st_mode & 0o777)
            original = public.read_bytes()
            self.assertNotEqual(0, subprocess.run(command, input=passphrase, env=env, capture_output=True,
                                                 timeout=120).returncode)
            self.assertEqual(original, public.read_bytes())
            sign = ['openssl', 'pkeyutl', '-sign', '-rawin', '-inkey', private, '-in', public,
                    '-passin', 'fd:0', '-out', root / 'signature']
            self.assertNotEqual(0, subprocess.run(sign, input=b'wrong\n', capture_output=True, timeout=120).returncode)
            subprocess.run(sign, input=passphrase, check=True, capture_output=True, timeout=120)
            slh_signature.verify(public, root / 'signature', public)

    def test_nist_acvp_external_pure_context_is_bound_to_the_signature(self):
        vector = json.loads(Path(__file__).with_name('fixtures').joinpath('slh-dsa-sigver-399.json').read_bytes())
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            key, message, signature = (root / name for name in ('key.pub', 'checksum', 'signature'))
            # SubjectPublicKeyInfo for SLH-DSA-SHAKE-256s, NIST OID 2.16.840.1.101.3.4.3.30.
            der = bytes.fromhex('3050300b060960864801650304031e034100') + bytes.fromhex(vector['pk'])
            key.write_text('-----BEGIN PUBLIC KEY-----\n' + base64.b64encode(der).decode() + '\n-----END PUBLIC KEY-----\n')
            message.write_bytes(bytes.fromhex(vector['message']))
            signature.write_bytes(bytes.fromhex(vector['signature']))
            verifier = slh_signature.public_key(key)
            context = bytes.fromhex(vector['context'])
            self.assertTrue(verifier.verify_pure(message.read_bytes(), signature.read_bytes(), context))
            # Release signatures use the empty context. This valid NIST signature binds a different context.
            with self.assertRaisesRegex(ValueError, 'invalid SLH-DSA'):
                slh_signature.verify(message, signature, key)
            changed = bytearray(signature.read_bytes())
            changed[-1] ^= 1
            self.assertFalse(verifier.verify_pure(message.read_bytes(), bytes(changed), context))

    def test_rejects_the_prior_shake_128s_parameter_set(self):
        # Public key from NIST's valid external/pure SHAKE-128s case 343, OID 2.16.840.1.101.3.4.3.26.
        der = bytes.fromhex('3030300b060960864801650304031a032100'
                            '5153524d8622042426e76b4b818f0c45d57c602301a55955cf898c0fd2f3a7fe')
        with tempfile.TemporaryDirectory() as folder:
            key = Path(folder) / 'prior.pub'
            key.write_text('-----BEGIN PUBLIC KEY-----\n' + base64.b64encode(der).decode() + '\n-----END PUBLIC KEY-----\n')
            with self.assertRaisesRegex(ValueError, 'SLH-DSA-SHAKE-256s'):
                slh_signature.public_key(key)

    def test_ed25519_alone_cannot_stage_a_release(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            package = prepare_update(root, '2099.1.2')
            (package.release / 'release-manifest.json').write_text(json.dumps(
                {'release_version': release.UPGRADE_FROM_MINIMUM}))
            catalog = json.loads((root / 'http/latest.json').read_bytes())[0]
            archive = package.checksum.name.removesuffix('.sha256')
            second = Path(str(package.checksum) + '.slh-dsa')
            missing = dict(catalog, assets=[a for a in catalog['assets'] if a['name'] != second.name])
            with self.assertRaisesRegex(ValueError, 'missing or ambiguous release signature'):
                update.release_assets(missing, archive)
            # Invoke the installed CLI with its correct SSH signature throughout.
            second.unlink()
            for case in ('unavailable', 'other key', 'truncated'):
                with self.subTest(case=case):
                    if case == 'other key':
                        slh_keygen(root / 'other-slh-key', root / 'other-slh.pub')
                        slh_sign(root / 'other-slh-key', package.checksum)
                    if case == 'truncated':
                        second.write_bytes(second.read_bytes()[:-1])
                    result = package.invoke()
                    self.assertNotEqual(0, result.returncode)
                    self.assertIn('signature', result.stderr.lower())
                    self.assertFalse((root / 'handoff').exists())
