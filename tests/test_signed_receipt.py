import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from receipt_fixture import ReceiptKey, signed
import verify_github

ROOT = Path(__file__).resolve().parents[1]


class SignedReceipt(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.checkout = directory / 'checkout'
        self.checkout.mkdir()
        self.key = ReceiptKey(directory)
        self.target = signed.binding('fixture/example', 7, 'a' * 40, 'b' * 40, 'c' * 40)
        self.receipt = {'pull_request': 7, 'commit': self.target['head'], 'tree': self.target['tree'],
                        'claim': 'Observe the result.', 'builders': ['fixture-builder'],
                        'builder_identity': 'fixture-builder', 'verifier': {'version': '1', 'commit': 'd' * 40},
                        'result': 'PASS', 'checks': {key: ['PASS', 'observed'] for key in
                                                     ('claim', 'repro', 'tests', 'tamper', 'criteria')},
                        'repro': {'base': self.target['base'], 'head': self.target['head'], 'backend': 'coldbox'},
                        'run': {'result': 'PASS', 'head': self.target['head'], 'tree': self.target['tree'],
                                'backend': 'coldbox'}}
        self.enterContext(patch.dict(os.environ, {'GITHUB_ACTIONS': 'false', 'COLDBOX_GUEST': '0'}))
        self.data = signed.sign(self.receipt, self.target, self.key.signer, self.key.key, self.checkout)

    def verify(self, data, *, target=None, allowed=None):
        return signed.verify(data, target or self.target, allowed or self.key.allowed, self.checkout)

    def test_verifies_ed25519_signature_over_canonical_receipt(self):
        reordered = json.dumps(json.loads(self.data), indent=4)
        self.assertEqual(self.verify(reordered), self.receipt)

    def test_unsigned_wrong_signer_and_mutated_fields_fail_closed(self):
        with self.assertRaises(signed.ReceiptError):
            self.verify(json.dumps(self.receipt))
        unknown = self.key.key.parent / 'unknown'
        unknown.write_text(self.key.allowed.read_text().replace(self.key.signer, 'another-host', 1))
        with self.assertRaises(signed.ReceiptError):
            self.verify(self.data, allowed=unknown)
        for key, value in {'claim': 'Edited claim', 'result': 'FAIL', 'checks': {},
                           'builders': [], 'builder_identity': 'different-builder', 'verifier': {}}.items():
            with self.subTest(field=key), self.assertRaises(signed.ReceiptError):
                envelope = json.loads(self.data)
                envelope['receipt'][key] = value
                self.verify(json.dumps(envelope))

    def test_duplicate_keys_and_nonfinite_numbers_fail_before_signature_verification(self):
        for prefix in (b'"schema":"shadow",', b'"x":Infinity,', b'"x":-Infinity,', b'"x":NaN,', b'"x":1e999,'):
            with self.subTest(prefix=prefix), self.assertRaises(signed.ReceiptError), patch.object(signed, 'crypto') as tool:
                self.verify(b'{' + prefix + self.data[1:])
            tool.assert_not_called()

    def test_replay_fails_on_every_changed_target_field(self):
        changes = {'repository': 'fixture/other', 'pull_request': 8, 'base': 'e' * 40,
                   'head': 'f' * 40, 'tree': 'd' * 40}
        for key, value in changes.items():
            with self.subTest(key=key), self.assertRaisesRegex(signed.ReceiptError, 'expected repository'):
                self.verify(self.data, target={**self.target, key: value})

    def test_signer_refuses_guest_ci_and_checkout_keys(self):
        for environment in ({'GITHUB_ACTIONS': 'true'}, {'COLDBOX_GUEST': '1'}):
            with self.subTest(env=environment), patch.dict(os.environ, environment), patch.object(signed, 'crypto') as tool:
                with self.assertRaisesRegex(signed.ReceiptError, 'trusted host'):
                    signed.sign(self.receipt, self.target, self.key.signer, self.key.key, self.checkout)
                with self.assertRaisesRegex(signed.ReceiptError, 'trusted host'):
                    verify_github.publish(self.data, self.target, self.key.allowed, self.checkout, dry_run=True)
                tool.assert_not_called()
        key_in_checkout = self.checkout / 'receipt-key'
        key_in_checkout.write_bytes(self.key.key.read_bytes())
        key_in_checkout.chmod(0o600)
        with self.assertRaisesRegex(signed.ReceiptError, 'outside the target'):
            signed.sign(self.receipt, self.target, self.key.signer, key_in_checkout, self.checkout)

    def test_publish_dry_run_checks_signature_without_network_or_app_credentials(self):
        with patch.object(verify_github, 'github') as github:
            outcome = verify_github.publish(self.data, self.target, self.key.allowed, self.checkout, dry_run=True)
            self.assertEqual(outcome, {'result': 'PASS', 'repository': 'fixture/example', 'pull_request': 7,
                                       'head': self.target['head'], 'dry_run': True})
            with self.assertRaises(signed.ReceiptError):
                verify_github.publish(b'{}', self.target, self.key.allowed, self.checkout, dry_run=True)
        github.assert_not_called()

    def replies(self, *, head=None, app=signed.APP_ID, body='## Claim\nObserve the result.\n\n## Builder\nBuilder-Model: fixture-builder'):
        head = head or self.target['head']
        return [{'id': 12, 'app_id': app}, {'token': 'fixture-installation'},
                {'number': 7, 'state': 'open', 'body': body,
                 'base': {'repo': {'full_name': 'Fixture/Example'}, 'sha': self.target['base']}, 'head': {'sha': head}},
                {'sha': self.target['head'], 'commit': {'tree': {'sha': self.target['tree']}}},
                {'id': 19, 'app': {'id': signed.APP_ID}, 'head_sha': head, 'name': signed.CHECK_NAME,
                 'external_id': self.target['tree'], 'status': 'completed', 'conclusion': 'success'}, {}]

    def test_publisher_scopes_app_token_and_writes_signed_check_before_comment(self):
        with patch.object(verify_github, 'jwt', return_value='fixture-authentication'), \
                patch.object(verify_github, 'github', side_effect=self.replies()) as github:
            outcome = verify_github.publish(self.data, self.target, self.key.allowed, self.checkout,
                                            app_key=self.key.key, comment=True)
        self.assertEqual(outcome, {'result': 'PASS', 'check_run': 'https://github.com/fixture/example/runs/19'})
        installation, token, pull, commit, check, comment = [call.args for call in github.call_args_list]
        self.assertEqual(installation[0], 'repos/fixture/example/installation')
        self.assertEqual(token, ('app/installations/12/access_tokens', 'fixture-authentication',
                                 {'repositories': ['example'], 'permissions': {'checks': 'write',
                                  'contents': 'read', 'pull_requests': 'write'}}))
        self.assertEqual((pull[0], commit[0]), ('repos/fixture/example/pulls/7',
                                               f'repos/fixture/example/commits/{self.target["head"]}'))
        self.assertEqual(check[0], 'repos/fixture/example/check-runs')
        payload = check[2]
        self.assertEqual((payload['name'], payload['head_sha'], payload['external_id'], payload['conclusion']),
                         (signed.CHECK_NAME, self.target['head'], self.target['tree'], 'success'))
        self.assertEqual(self.verify(payload['output']['text']), self.receipt)
        self.assertEqual(comment[0], 'repos/fixture/example/issues/7/comments')

    def test_only_the_coldstack_dev_app_is_trusted_as_publisher(self):
        import verify_receipt
        check = {'name': signed.CHECK_NAME, 'status': 'completed', 'conclusion': 'success'}
        self.assertIsNone(verify_receipt.distrust({**check, 'app': {'id': 5897152, 'slug': 'coldbox-coldstack-dev'}}))
        self.assertEqual(verify_receipt.distrust({**check, 'app': {'id': 5687456, 'slug': 'coldboxciapp'}}),
                         'published by coldboxciapp, expected the Coldbox App')

    def test_wrong_installation_or_stale_pr_inputs_prevent_publication(self):
        for replies, reads in ((self.replies(app=1), 1), (self.replies(head='e' * 40), 4),
                               (self.replies(body='## Claim\nEdited.'), 4)):
            with patch.object(verify_github, 'jwt', return_value='fixture-authentication'), \
                    patch.object(verify_github, 'github', side_effect=replies) as github:
                with self.assertRaises(signed.ReceiptError):
                    verify_github.publish(self.data, self.target, self.key.allowed, self.checkout, app_key=self.key.key)
                self.assertEqual(github.call_count, reads)

    def run_cli(self, action, data, *flags):
        path = self.checkout / 'signed.json'
        path.write_bytes(data)
        args = [sys.executable, str(ROOT / 'coldverify'), 'signed-receipt', action, *flags, str(path),
                '--checkout', str(self.checkout), '--allowed-signers', str(self.key.allowed), '--pr', '7']
        for key in ('repository', 'base', 'head', 'tree'):
            args += ['--' + key, self.target[key]]
        return subprocess.run(args, cwd=self.checkout, capture_output=True, text=True)

    def test_signed_receipt_verify_cli_has_credential_free_json_output(self):
        result = self.run_cli('verify', self.data, '--json')
        self.assertEqual((result.returncode, result.stderr), (0, ''))
        self.assertEqual(json.loads(result.stdout)['data'], {'result': 'PASS'})

    def test_verify_cli_reports_pass_and_incomplete_without_json_flag(self):
        receipt = {**self.receipt, 'result': 'INCOMPLETE',
                   'checks': {**self.receipt['checks'], 'criteria': ['INCOMPLETE', 'missing observation']}}
        incomplete = signed.sign(receipt, self.target, self.key.signer, self.key.key, self.checkout)
        for data, verdict, exit_code in ((self.data, 'PASS', 0), (incomplete, 'INCOMPLETE', 2)):
            with self.subTest(verdict=verdict):
                result = self.run_cli('verify', data)
                self.assertEqual((result.returncode, result.stderr), (exit_code, ''))
                self.assertEqual(json.loads(result.stdout), {'result': verdict})

    def test_publish_dry_run_cli_reports_pass_without_json_flag(self):
        result = self.run_cli('publish', self.data, '--dry-run')
        self.assertEqual((result.returncode, result.stderr), (0, ''))
        self.assertEqual(json.loads(result.stdout), {'result': 'PASS', 'repository': 'fixture/example',
                                                     'pull_request': 7, 'head': self.target['head'], 'dry_run': True})
