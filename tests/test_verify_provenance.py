import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ci'))
import verify_receipt
from receipt_fixture import ReceiptKey, signed

FAKE_GH = '''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
if args[:2] == ['pr', 'view']:
    if os.environ.get('FAKE_GH_LOG'):
        with open(os.environ['FAKE_GH_LOG'], 'a') as log:
            log.write(' '.join(args) + '\\n')
    absent = os.environ.get('FAKE_GH_NO_PR_ONCE')
    if absent and not os.path.exists(absent):
        open(absent, 'w').close()
        print('no pull requests found for branch "fixture"', file=sys.stderr)
        sys.exit(1)
    once = os.environ.get('FAKE_GH_VIEW_FAIL_ONCE')
    if once and not os.path.exists(once):
        open(once, 'w').close()
        print('HTTP 503: Service Unavailable', file=sys.stderr)
        sys.exit(1)
    if '--repo' in args and args[2].startswith('--'):
        print('argument required when using the --repo flag', file=sys.stderr)
        sys.exit(1)
    expected_repo = os.environ.get('FAKE_EXPECT_REPO')
    if expected_repo and os.environ.get('GH_REPO') != expected_repo:
        print('wrong PR lookup repository', file=sys.stderr)
        sys.exit(1)
    if args[2:3] == ['7'] and 'FAKE_GH_LIVE_RAW' in os.environ:
        print(os.environ['FAKE_GH_LIVE_RAW'])
        sys.exit(0)
    number = int(args[2]) if args[2].isdigit() else 7
    if number == 8:
        body = '## Claim\\nAdds two.'
    else:
        body = os.environ.get('FAKE_GH_LIVE_BODY', os.environ.get('FAKE_GH_BODY')) if args[2:3] == ['7'] else os.environ.get('FAKE_GH_BODY')
    if body is None:
        print('no pull requests found for branch "fixture"', file=sys.stderr)
        sys.exit(1)
    print(json.dumps({'number': number, 'body': body, 'baseRefOid': os.environ['FAKE_PR_BASE'],
                      'headRefOid': os.environ['FAKE_PR_HEAD']}))
    sys.exit(0)
if args[0] == 'api':
    if os.environ.get('FAKE_GH_API_ERROR'):
        print(os.environ['FAKE_GH_API_ERROR'], file=sys.stderr)
        sys.exit(1)
    path = next(arg for arg in args if arg.startswith('repos/o/r/'))[len('repos/o/r/'):]
    responses = json.loads(os.environ.get('FAKE_GH_API', '{}'))
    if path not in responses:
        print('gh: Not Found (HTTP 404)', file=sys.stderr)
        sys.exit(1)
    found = responses[path]
    if 'check_runs' in found and '--paginate' not in args:
        found = {**found, 'check_runs': found['check_runs'][:1]}
    if '--jq' in args:
        for run in found['check_runs']:
            print(json.dumps(run))
    else:
        print(json.dumps(found))
    sys.exit(0)
sys.exit(1)
'''


class RequireReceipt(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = folder / 'repo'
        self.repo.mkdir()
        self.git('init', '-q')
        self.git('remote', 'add', 'fixture', 'https://example.invalid/o/r.git')
        self.parent = self.commit('parent', 'one')
        self.head = self.commit('head', 'two')
        self.git('update-ref', 'refs/remotes/origin/main', self.parent)
        bin_dir = folder / 'bin'
        bin_dir.mkdir()
        (bin_dir / 'gh').write_text(FAKE_GH)
        (bin_dir / 'gh').chmod(0o755)
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(('GITHUB_', 'COLD_VERIFY_', 'FAKE_', 'GIT_', 'GH_'))}
        self.key = ReceiptKey(folder)
        self.env.update(PATH=f'{bin_dir}{os.pathsep}{os.environ["PATH"]}', GITHUB_REPOSITORY='o/r',
                        COLD_VERIFY_ALLOWED_SIGNERS=str(self.key.allowed))

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@localhost',
                               *args], check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, message, text):
        (self.repo / 'value.txt').write_text(text)
        self.git('add', '-A')
        self.git('commit', '-q', '-m', message)
        return self.git('rev-parse', 'HEAD')

    def tree(self, commit):
        return self.git('rev-parse', f'{commit}^{{tree}}')

    def run_id(self, number, commit, tree=None, app='coldboxciapp', conclusion='success', name=signed.CHECK_NAME,
               builders=(), pull_request=7, suite=None, base=None, claim='Adds two.'):
        suite = suite or commit
        evidence = {'schema_version': 10, 'pull_request': pull_request, 'builders': list(builders),
                    'result': 'PASS', 'commit': suite, 'tree': tree or self.tree(suite), 'claim': claim,
                    'builder_identity': 'fixture-builder', 'verifier': {'version': '1', 'commit': '1' * 40},
                    'checks': {key: ['PASS', 'every criterion has an independent proof']
                               for key in ('criteria', 'claim', 'repro', 'tests', 'tamper')},
                    'repro': {'base': base or self.parent, 'head': commit, 'backend': 'coldbox'},
                    'run': {'result': 'PASS', 'head': suite, 'tree': self.tree(suite), 'backend': 'coldbox'}}
        return {'id': number, 'name': name, 'head_sha': commit, 'status': 'completed', 'conclusion': conclusion,
                'external_id': evidence['tree'], 'app': {'slug': app, 'id': signed.APP_ID if app == 'coldboxciapp' else 1},
                'output': {'text': json.dumps(evidence)},
                'html_url': f'https://github.com/o/r/runs/{number}'}

    def signed_check(self, check):
        try:
            receipt = json.loads(check['output']['text'])
            target = signed.binding('o/r', receipt['pull_request'], receipt['repro']['base'],
                                    check['head_sha'], check['external_id'])
        except (KeyError, TypeError, ValueError):
            return check
        return {**check, 'output': {'text': self.key.envelope(receipt, target)}}

    def require(self, runs=(), attached=None, **env):
        api = {f'commits/{self.head}/check-runs': {'total_count': len(runs), 'check_runs': [self.signed_check(check) for check in runs]}}
        api.update({f'check-runs/{run["id"]}': self.signed_check(run) for run in attached or ()})
        if not any(key in env for key in ('FAKE_GH_LIVE_BODY', 'FAKE_GH_LIVE_RAW')):
            env.setdefault('FAKE_GH_BODY', '## Claim\nAdds two.')
        result = subprocess.run([sys.executable, str(ROOT / 'coldverify'), '--require-receipt', '--claim', 'Adds two.'], cwd=self.repo,
                                env={**self.env, 'FAKE_GH_API': json.dumps(api), 'FAKE_PR_BASE': self.parent,
                                     'FAKE_PR_HEAD': self.head, **{key: value for key, value in env.items() if value is not None}}, text=True, capture_output=True)
        return result.returncode, result.stdout.strip().splitlines()[-1] if result.stdout.strip() else result.stderr

    def test_the_suite_reports_its_own_committed_tree_only_when_the_snapshot_matches(self):
        (self.repo / '.fleet').mkdir()
        (self.repo / '.fleet/verify.sh').write_text('python3 "$COLD_VERIFY_UNITTEST" discover\n')
        (self.repo / 'test_value.py').write_text(
            'import unittest\nfrom pathlib import Path\n'
            'class Value(unittest.TestCase):\n'
            '    def test_value(self):\n'
            '        self.assertIn(Path("value.txt").read_text(), ("two", "dirty"))\n')
        head = self.commit('suite recipe', 'two')
        command = [sys.executable, str(ROOT / 'ci/verify_trace.py'), '--root', str(self.repo), '--',
                   'bash', str(ROOT / 'ci/fleet-verify.sh')]
        for value, tree in (('two', self.tree(head)), ('dirty', None)):
            with self.subTest(value=value):
                (self.repo / 'value.txt').write_text(value)
                result = subprocess.run(command, cwd=self.repo, env={**self.env, 'COLD_VERIFY_BACKEND': 'local'},
                                        text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                report = json.loads((self.repo / '.cold/verify-result.json').read_text())
                self.assertIn('tree', report)
                self.assertEqual((report['head'], report['tree'], report['tests_ran']), (head, tree, 1))

    def test_no_receipt_for_the_head_tree_fails(self):
        code, line = self.require()
        self.assertEqual(code, 1, line)
        self.assertEqual(line, f'COLDVERIFY RECEIPT FAIL: no PASS receipt from the Coldbox App for tree {self.tree(self.head)}')

    def test_a_generic_actions_pass_cannot_supply_proof(self):
        check = self.run_id(5, self.head, app='github-actions')
        code, line = self.require([check])
        self.assertEqual(code, 1, line)
        self.assertIn('published by github-actions', line)

    def test_a_guest_pass_without_criteria_cannot_supply_proof(self):
        check = self.run_id(5, self.head)
        evidence = json.loads(check['output']['text'])
        del evidence['checks']
        check['output']['text'] = json.dumps(evidence)
        code, line = self.require([check])
        self.assertEqual(code, 1, line)
        self.assertIn('receipt is missing required fields', line)

    def test_a_coldbox_app_pass_requires_a_trusted_criteria_pass(self):
        for checks in (None, {}, {'criteria': ['INCOMPLETE', 'criteria were not evaluated in the guest']}, {'criteria': 'PASS'},
                       {'criteria': ['PASS', '']}):
            with self.subTest(checks=checks):
                check = self.run_id(5, self.head)
                evidence = json.loads(check['output']['text'])
                evidence['checks'] = checks
                check['output']['text'] = json.dumps(evidence)
                code, line = self.require([check])
                self.assertEqual(code, 1, line)
                self.assertIn('receipt', line)

    def test_a_trusted_negative_verdict_fails(self):
        for update, reason in (
            ({'result': 'FAIL'}, 'receipt reports FAIL'),
            ({'checks': {'criteria': ['FAIL', 'a criterion is uncovered']}}, 'passing checks'),
        ):
            with self.subTest(update=update):
                check = self.run_id(5, self.head)
                evidence = json.loads(check['output']['text'])
                check['output']['text'] = json.dumps({**evidence, **update})
                code, line = self.require([check])
                self.assertEqual(code, 1, line)
                self.assertIn(reason, line)

    def test_the_coldbox_slug_without_the_app_id_cannot_supply_proof(self):
        check = self.run_id(5, self.head)
        check['app']['id'] = 1
        code, line = self.require([check])
        self.assertEqual(code, 1, line)
        self.assertIn('published by coldboxciapp, expected the Coldbox App', line)

    def test_unsigned_coldbox_check_cannot_supply_proof(self):
        check = self.run_id(5, self.head)
        check['output']['text'] = '{}'
        code, line = self.require([check])
        self.assertEqual(code, 1, line)
        self.assertIn('missing or malformed signed receipt', line)

    def test_legacy_coldbox_check_cannot_supply_proof(self):
        code, line = self.require([self.run_id(5, self.head, name='coldbox verify')])
        self.assertEqual(code, 1, line)
        self.assertIn('named coldbox verify, not coldbox verify (signed receipt)', line)

    def test_a_trusted_pass_receipt_bound_to_the_head_tree_passes(self):
        code, line = self.require([self.run_id(5, self.head)])
        self.assertEqual(code, 0, line)
        self.assertEqual(line, f'COLDVERIFY RECEIPT PASS: https://github.com/o/r/runs/5 is a PASS receipt from the Coldbox App '
                               f'for tree {self.tree(self.head)}')

    def block(self, head, claim='Adds two.'):
        digest = hashlib.sha256(claim.encode()).hexdigest()
        return f'## Claim\nAdds two.\n\n## Coldverify receipt\n<!-- coldverify-receipt head={head} tree={self.tree(head)} claim_sha256={digest} -->\n'

    def test_a_pr_body_block_for_the_current_head_keeps_the_receipt_check(self):
        code, line = self.require([self.run_id(5, self.head)], FAKE_GH_BODY=self.block(self.head))
        self.assertEqual(code, 0, line)
        self.assertIn('COLDVERIFY RECEIPT PASS:', line)

    def test_a_pr_body_block_for_an_earlier_head_is_stale_even_with_a_pass_receipt(self):
        code, line = self.require([self.run_id(5, self.head)], FAKE_GH_BODY=self.block(self.parent))
        self.assertEqual(code, 2, line)
        self.assertEqual(line, f'COLDVERIFY RECEIPT INCOMPLETE: stale receipt block: the PR body block is for head {self.parent}, '
                               f'but the PR head is {self.head}; rerun coldverify for the new head and replace the block')

    def test_a_pr_body_lookup_error_before_a_pass_is_incomplete(self):
        once = self.repo.parent / 'view-failed'
        code, line = self.require([self.run_id(5, self.head)], FAKE_GH_BODY=self.block(self.parent),
                                  FAKE_GH_VIEW_FAIL_ONCE=str(once))
        self.assertTrue(once.exists())
        self.assertEqual(code, 2, line)
        self.assertEqual(line, 'COLDVERIFY RECEIPT INCOMPLETE: could not read the PR body to check its receipt block: '
                               'HTTP 503: Service Unavailable')

    def test_a_stale_block_on_the_pr_a_receipt_names_is_incomplete_without_a_branch_pr(self):
        code, line = self.require([self.run_id(5, self.head, pull_request=7)], FAKE_GH_LIVE_BODY=self.block(self.parent))
        self.assertEqual(code, 2, line)
        self.assertIn(f'stale receipt block: the PR body block is for head {self.parent}', line)
        code, line = self.require([self.run_id(5, self.head, pull_request=7)], FAKE_GH_LIVE_BODY=self.block(self.head))
        self.assertEqual(code, 0, line)

    def test_a_malformed_block_is_incomplete(self):
        for old, new in (('coldverify-receipt head=', 'coldverify-receipt  head='), ('<!-- ', '<!--')):
            with self.subTest(new=new):
                body = self.block(self.parent).replace(old, new)
                code, line = self.require([self.run_id(5, self.head)], FAKE_GH_BODY=body)
                self.assertEqual(code, 2, line)
                self.assertIn('malformed coldverify receipt block', line)

    def test_the_block_check_and_the_receipt_check_read_one_pr_snapshot(self):
        log = self.repo.parent / 'gh.log'
        code, line = self.require([self.run_id(5, self.head)], FAKE_GH_BODY=self.block(self.parent),
                                  FAKE_GH_NO_PR_ONCE=str(self.repo.parent / 'absent'), FAKE_GH_LOG=str(log))
        views = [entry for entry in log.read_text().splitlines() if entry.startswith('pr view')]
        self.assertEqual(views, ['pr view --json number,body,baseRefOid,headRefOid',
                                 'pr view 7 --json number,body,baseRefOid,headRefOid'], line)
        self.assertEqual(code, 2, line)
        self.assertIn('stale receipt block', line)

    def test_a_checkout_that_moves_during_the_check_is_incomplete_and_restores_the_lookups(self):
        import verify_explicit
        originals = verify_receipt.live_pull, verify_receipt.published_runs
        api = {f'commits/{self.head}/check-runs': {'total_count': 0, 'check_runs': []}}

        def moved(root, claim):
            self.git('checkout', '-q', '--detach', self.parent)
            return 'PASS', 'https://github.com/o/r/runs/5 is a PASS receipt from the Coldbox App'
        with patch.dict(os.environ, {**self.env, 'FAKE_GH_API': json.dumps(api), 'FAKE_PR_BASE': self.parent,
                                     'FAKE_PR_HEAD': self.head}, clear=True), patch.object(verify_receipt, 'require', moved):
            result = verify_explicit.require_current(self.repo, 'Adds two.')
        self.assertEqual(result, ('INCOMPLETE', 'the checkout moved while the receipt was checked; rerun --require-receipt'))
        self.assertEqual((verify_receipt.live_pull, verify_receipt.published_runs), originals)

    def test_a_stale_block_on_a_rejected_receipts_pr_does_not_veto_a_valid_receipt(self):
        obsolete = self.run_id(4, self.head, pull_request=7, claim='Something else.')
        code, line = self.require([obsolete, self.run_id(5, self.head, pull_request=8)], FAKE_GH_LIVE_BODY=self.block(self.parent))
        self.assertEqual(code, 0, line)
        self.assertIn('runs/5 is a PASS receipt', line)

    def test_an_untrusted_check_naming_a_stale_pr_does_not_veto_a_trusted_receipt(self):
        untrusted = self.run_id(4, self.head, app='github-actions', pull_request=7)
        code, line = self.require([untrusted, self.run_id(5, self.head, pull_request=8)], FAKE_GH_LIVE_BODY=self.block(self.parent))
        self.assertEqual(code, 0, line)

    def test_a_multiline_claim_block_matches_after_crlf_conversion(self):
        from verify_explicit import claim_sha256
        claim = 'Adds two.\nKeeps one.'
        block = (f'<!-- coldverify-receipt head={self.head} tree={self.tree(self.head)} '
                 f'claim_sha256={claim_sha256(claim)} -->')
        for newline in ('\n', '\r\n'):
            with self.subTest(newline=repr(newline)):
                body = f'## Claim\n{claim}\n\n## Coldverify receipt\n{block}\n'.replace('\n', newline)
                code, line = self.require([self.run_id(5, self.head, claim=claim)], FAKE_GH_BODY=body)
                self.assertNotIn('stale receipt block', line)

    def test_receipt_matches_multiline_claim_across_line_endings_only(self):
        for recorded in ('Adds two.\nKeeps one.', 'Adds two.\r\nKeeps one.'):
            check = self.run_id(5, self.head, claim=recorded)
            for current in ('Adds two.\nKeeps one.', 'Adds two.\r\nKeeps one.', 'Adds two.\r\nKeeps none.'):
                with self.subTest(recorded=recorded, current=current):
                    code, line = self.require([check], FAKE_GH_BODY=f'## Claim\r\n{current}')
                    if current.endswith('Keeps none.'):
                        self.assertEqual(code, 2, line)
                        self.assertIn('receipt claim differs', line)
                    else:
                        self.assertEqual(code, 0, line)
                        self.assertIn('COLDVERIFY RECEIPT PASS:', line)

    def test_a_pr_body_block_for_another_claim_or_tree_is_stale(self):
        wrong_tree = self.block(self.head).replace(self.tree(self.head), self.tree(self.parent))
        for body, reason in ((self.block(self.head, 'Adds three.'), 'its claim digest does not match the "## Claim" section'),
                             (wrong_tree, f'tree {self.tree(self.parent)} is not the tree of head {self.head}'),
                             (self.block(self.head) + self.block(self.parent), 'more than one coldverify receipt block')):
            with self.subTest(reason=reason):
                code, line = self.require([self.run_id(5, self.head)], FAKE_GH_BODY=body)
                self.assertEqual(code, 2, line)
                self.assertIn(reason, line)

    def test_a_trusted_normal_risk_receipt_works_from_a_shallow_pr_checkout(self):
        shallow = self.repo.parent / 'shallow'
        self.git('clone', '-q', '--depth=1', self.repo.as_uri(), str(shallow))
        self.repo = shallow
        self.assertEqual(self.git('rev-parse', '--is-shallow-repository'), 'true')
        code, line = self.require([self.run_id(5, self.head, pull_request=7)], FAKE_GH_BODY='## Claim\nAdds two.')
        self.assertEqual(code, 0, line)

    def high_risk_receipt(self):
        self.git('checkout', '-q', '--detach', self.parent)
        (self.repo / '.fleet').mkdir()
        (self.repo / '.fleet/risk.json').write_text('{"high": ["value.txt"]}')
        self.parent = self.commit('protected policy', 'one')
        self.head = self.commit('high-risk head', 'two')
        self.git('update-ref', 'refs/remotes/origin/main', self.parent)
        return self.run_id(5, self.head, pull_request=7)

    def require_signoff(self, check, signoff, **updates):
        evidence = json.loads(check['output']['text'])
        evidence['repro']['tests'] = [
            {'name': name, 'kind': 'proof', 'base_exit': 1, 'head_exit': 0}
            for name in ('test_gate.py::Gate.test_allowed', 'test_gate.py::Gate.test_denied')]
        evidence['checks']['risk'] = ['PASS', 'reviewed the exact change']
        evidence['risk'] = {'tier': 'high', 'config': '.fleet/risk.json', 'matched': ['value.txt'], 'signoff': signoff}
        if 'checks' in updates:
            updates['checks'] = {**evidence['checks'], **updates['checks']}
        if 'repro' in updates:
            updates['repro'] = {**evidence['repro'], **updates['repro']}
        check = {**check, 'output': {'text': json.dumps({**evidence, **updates})}}
        return self.require([check], FAKE_GH_BODY='## Claim\nAdds two.')

    def test_high_risk_requires_a_protected_signoff_even_when_receipt_says_pass(self):
        check = self.high_risk_receipt()
        builder_answer = {'approved': True, 'provider': 'codex', 'model': 'gpt-6.1-terra',
                          'effort': 'high', 'reason': 'reviewed the exact change'}
        for signoff, updates in ((None, {}), (builder_answer, {}), (None, {'risk': {'tier': 'normal'}})):
            with self.subTest(signoff=signoff, updates=updates):
                code, line = self.require_signoff(check, signoff, **updates)
                self.assertEqual(code, 2, line)
                self.assertIn('high risk (value.txt)', line)

    def test_protected_signoff_is_bound_to_the_reviewed_inputs(self):
        check = self.high_risk_receipt()
        signed = {'allowed': 'test_gate.py::Gate.test_allowed', 'denied': 'test_gate.py::Gate.test_denied',
                  'approved': True, 'provider': 'codex', 'model': 'gpt-6.1-terra', 'effort': 'high',
                  'reason': 'reviewed the exact change', 'base': self.parent, 'head': self.head,
                  'claim_sha256': hashlib.sha256(b'Adds two.').hexdigest(), 'pull_request': 7}
        code, line = self.require_signoff(check, signed)
        self.assertEqual(code, 0, line)
        code, line = self.require_signoff(check, signed, checks={
            'criteria': ['PASS', 'covered by proof'], 'risk': ['INCOMPLETE', 'approval not confirmed']})
        self.assertEqual(code, 1, line)
        self.assertIn('passing checks', line)
        code, line = self.require_signoff(check, signed, risk={
            'tier': 'high', 'config': '.fleet/risk.json', 'matched': [], 'signoff': signed})
        self.assertEqual(code, 2, line)
        self.assertIn('no protected sign-off', line)
        for field, value in (('base', '3' * 40), ('head', '4' * 40), ('claim_sha256', '5' * 64),
                             ('pull_request', 8), ('approved', False), ('denied', None), ('denied', signed['allowed']),
                             ('allowed', 'unobserved')):
            with self.subTest(field=field):
                code, line = self.require_signoff(check, {**signed, field: value})
                self.assertEqual(code, 2, line)
                self.assertIn('high risk (value.txt)', line)
        rows = [{'name': name, 'kind': 'proof', 'base_exit': 1, 'head_exit': 0}
                for name in (signed['allowed'], signed['denied'])]
        for change in ({'kind': 'suite'}, {'head_exit': 1}, {'base_exit': False}):
            with self.subTest(change=change):
                repro = {'base': self.parent, 'head': self.head, 'tests': [rows[0], {**rows[1], **change}]}
                code, line = self.require_signoff(check, signed, repro=repro)
                self.assertEqual(code, 2, line)
                self.assertIn('no protected sign-off', line)
        for slug in ('github-actions', 'builder'):
            with self.subTest(slug=slug):
                code, line = self.require_signoff({**check, 'app': {'id': 1, 'slug': slug}}, signed)
                self.assertEqual(code, 1, line)
                self.assertIn(f'published by {slug}', line)

    def test_high_risk_signoff_cannot_be_replayed_on_a_same_tree_amend(self):
        self.high_risk_receipt()
        original = self.head
        signed = {'allowed': 'test_gate.py::Gate.test_allowed', 'denied': 'test_gate.py::Gate.test_denied',
                  'approved': True, 'provider': 'codex', 'model': 'gpt-6.1-terra', 'effort': 'high',
                  'reason': 'reviewed the exact change', 'base': self.parent, 'head': original,
                  'claim_sha256': hashlib.sha256(b'Adds two.').hexdigest(), 'pull_request': 7}
        self.git('commit', '-q', '--amend', '-m', 'a new source commit with the same tree')
        self.head = self.git('rev-parse', 'HEAD')
        self.assertEqual(self.tree(original), self.tree(self.head))
        self.assertNotEqual(original, self.head)
        check = self.run_id(5, self.head, pull_request=7)
        code, line = self.require_signoff(check, signed)
        self.assertEqual(code, 2, line)
        self.assertIn('no protected sign-off for the current PR, base, head and claim', line)

    def test_branch_lookup_uses_the_configured_repository_without_a_pr_number(self):
        code, line = self.require([self.run_id(5, self.head)], GH_REPO='other/repo', FAKE_EXPECT_REPO='o/r',
                                  FAKE_GH_BODY='## Claim\nAdds two.')
        self.assertEqual(code, 0, line)
        self.assertIn('https://github.com/o/r/runs/5 is a PASS receipt', line)

    def test_mismatched_receipt_inputs_fail_even_when_the_check_matches_the_tree(self):
        for field, value, reason in (
            ('claim', 'Adds three.', 'receipt claim differs from the current claim'),
            ('pull_request', 8, 'expected repository, PR, base, head and tree'),
            ('repro', {'base': self.head, 'head': self.head}, 'expected repository, PR, base, head and tree'),
            ('repro', {'base': self.parent, 'head': self.parent}, 'host observations'),
            ('run', {'result': 'PASS', 'head': self.parent, 'tree': self.tree(self.head)}, 'host observations'),
            ('run', {'result': 'PASS', 'head': self.head, 'tree': self.tree(self.parent)}, 'host observations'),
            ('run', {'result': 'PASS', 'head': self.head}, 'missing required fields'),
        ):
            with self.subTest(field=field, value=value):
                check = self.run_id(5, self.head)
                evidence = json.loads(check['output']['text'])
                if field in ('repro', 'run'):
                    value = {**value, 'backend': 'coldbox'}
                evidence[field] = value
                check['output']['text'] = json.dumps(evidence)
                code, line = self.require([check], FAKE_GH_BODY='## Claim\nAdds two.')
                self.assertEqual(code, 2 if field == 'claim' else 1, line)
                self.assertIn(reason, line)

    def test_a_live_pr_claim_edit_invalidates_the_same_published_check(self):
        check = self.run_id(5, self.head, pull_request=7)
        api = {f'commits/{self.head}/check-runs': {'check_runs': [self.signed_check(check)]}}
        env = {**self.env, 'FAKE_GH_API': json.dumps(api), 'FAKE_PR_BASE': self.parent, 'FAKE_PR_HEAD': self.head}
        with patch.dict(os.environ, {**env, 'FAKE_GH_BODY': '## Claim\nAdds two.'}, clear=True):
            self.assertEqual(verify_receipt.require(self.repo)[0], 'PASS')
        with patch.dict(os.environ, {**env, 'FAKE_GH_BODY': '## Claim\nAdds three.'}, clear=True):
            result, reason = verify_receipt.require(self.repo)
        self.assertEqual(result, 'INCOMPLETE', reason)
        self.assertIn('receipt claim differs from the current claim', reason)

    def test_a_base_ref_move_invalidates_evidence_on_the_same_pr_head(self):
        self.git('checkout', '-q', '--detach', self.parent)
        current_base = self.commit('new base', 'new base contents')
        self.git('checkout', '-q', '--detach', self.head)
        code, line = self.require([self.run_id(5, self.head)], FAKE_PR_BASE=current_base, FAKE_GH_BODY='## Claim\nAdds two.')
        self.assertEqual(code, 1, line)
        self.assertIn('expected repository, PR, base, head and tree', line)

    def test_a_receipt_bound_to_another_tree_is_stale(self):
        code, line = self.require([self.run_id(5, self.head, tree=self.tree(self.parent))])
        self.assertEqual(code, 1, line)
        self.assertIn('check run does not match the current head and tree', line)

    def test_a_receipt_from_another_app_is_not_trusted(self):
        code, line = self.require([self.run_id(5, self.head, app='someone-else')])
        self.assertEqual(code, 1, line)
        self.assertIn('https://github.com/o/r/runs/5: published by someone-else, expected the Coldbox App', line)

    def test_a_failed_receipt_fails(self):
        for conclusion in ('failure', 'neutral', 'skipped'):
            code, line = self.require([self.run_id(5, self.head, conclusion=conclusion)])
            self.assertEqual(code, 1, line)
            self.assertIn(f'https://github.com/o/r/runs/5: conclusion {conclusion}, not success', line)

    def test_a_receipt_on_a_later_page_is_found(self):
        code, line = self.require([self.run_id(4, self.head, app='someone-else'), self.run_id(5, self.head)])
        self.assertEqual(code, 0, line)
        self.assertIn('https://github.com/o/r/runs/5 is a PASS receipt', line)

    def test_a_receipt_still_in_progress_is_not_a_pass(self):
        code, line = self.require([{**self.run_id(5, self.head), 'status': 'in_progress', 'conclusion': None}])
        self.assertEqual(code, 1, line)
        self.assertIn('https://github.com/o/r/runs/5: conclusion in_progress, not success', line)

    def test_another_check_name_is_not_a_receipt(self):
        code, line = self.require([self.run_id(5, self.head, name='verify')])
        self.assertEqual(code, 1, line)
        self.assertIn('https://github.com/o/r/runs/5: named verify, not coldbox verify (signed receipt)', line)

    def test_an_attached_pre_pr_receipt_on_another_commit_with_the_same_tree_fails(self):
        before = self.head
        self.git('commit', '-q', '--amend', '-m', 'head, reworded')
        self.head = self.git('rev-parse', 'HEAD')
        self.assertNotEqual(before, self.head)
        code, line = self.require(attached=[self.run_id(42, before)],
                                  FAKE_GH_BODY='## Claim\nAdds two.\n\n## Evidence\nColdverify-Receipt: https://github.com/o/r/runs/42\n')
        self.assertEqual(code, 1, line)
        self.assertIn('check run does not match the current head and tree', line)

    def test_an_attached_receipt_in_a_body_with_windows_line_endings_is_read(self):
        code, line = self.require(attached=[self.run_id(42, self.head)],
                                  FAKE_GH_BODY='## Claim\r\nAdds two.\r\n\r\n## Evidence\r\nColdverify-Receipt: https://github.com/o/r/runs/42\r\n')
        self.assertEqual(code, 0, line)

    def test_an_attached_receipt_for_an_ancestor_is_not_enough(self):
        code, line = self.require(attached=[self.run_id(42, self.parent)], FAKE_GH_BODY='Coldverify-Receipt: 42\n')
        self.assertEqual(code, 1, line)
        self.assertIn('check run does not match the current head and tree', line)

    def test_an_unreadable_receipt_list_is_incomplete_not_fail(self):
        code, line = self.require(FAKE_GH_API_ERROR='HTTP 401: Bad credentials')
        self.assertEqual(code, 2, line)
        self.assertEqual(line, 'COLDVERIFY RECEIPT INCOMPLETE: could not read the receipts: HTTP 401: Bad credentials')

    def builder_require(self, recorded, body):
        return self.require([self.run_id(5, self.head, builders=recorded)], FAKE_GH_BODY=f'## Claim\nAdds two.\n\n## Builder\n{body}')

    def test_a_builder_model_line_edited_after_the_pass_rejects_the_receipt(self):
        code, line = self.builder_require(['claude-opus-5-5'], 'Builder-Model: gpt-6.1-terra\n')
        self.assertEqual(code, 2, line)
        self.assertIn('https://github.com/o/r/runs/5: issued for builders claude-opus-5-5, but the "Builder-Model:" lines of '
                      'PR #7 now name gpt-6.1-terra; rerun coldverify on the current description', line)

    def test_a_builder_model_line_removed_after_the_pass_rejects_the_receipt(self):
        code, line = self.builder_require(['claude-opus-5-5'], '')
        self.assertEqual(code, 2, line)
        self.assertIn('issued for builders claude-opus-5-5, but the "Builder-Model:" lines of PR #7 now name none', line)

    def test_a_second_builder_model_line_added_after_the_pass_rejects_the_receipt(self):
        code, line = self.builder_require(['claude-opus-5-5'], 'Builder-Model: claude-opus-5-5\nBuilder-Model: gpt-6.1-terra\n')
        self.assertEqual(code, 2, line)
        self.assertIn('issued for builders claude-opus-5-5, but the "Builder-Model:" lines of PR #7 now name '
                      'claude-opus-5-5, gpt-6.1-terra', line)

    def test_unchanged_builder_model_lines_keep_the_receipt(self):
        code, line = self.builder_require(['claude-opus-5-5', 'gpt-6-luna'],
                                          'Builder-Model: GPT-6-Luna\n  builder-model: claude-opus-5-5\n')
        self.assertEqual(code, 0, line)
        self.assertIn('https://github.com/o/r/runs/5 is a PASS receipt', line)

    def test_a_pull_request_event_compares_the_live_builder_lines_not_the_event_copy(self):
        event = Path(self.repo.parent) / 'event.json'
        event.write_text(json.dumps({'pull_request': {'number': 7, 'body': '## Claim\nAdds two.\n\n## Builder\nBuilder-Model: claude-opus-5-5\n',
                                                      'head': {'sha': self.head}}}))
        code, line = self.require([self.run_id(5, self.head, builders=['claude-opus-5-5'], pull_request=7)],
                                  GITHUB_EVENT_NAME='pull_request', GITHUB_EVENT_PATH=str(event),
                                  FAKE_GH_LIVE_BODY='## Claim\nAdds two.\n\n## Builder\nBuilder-Model: gpt-6.1-terra\n')
        self.assertEqual(code, 2, line)
        self.assertIn('issued for builders claude-opus-5-5, but the "Builder-Model:" lines of PR #7 now name gpt-6.1-terra', line)

    def test_a_receipt_issued_for_a_pr_is_compared_with_that_pr_when_the_branch_has_none(self):
        receipt = self.run_id(5, self.head, builders=['claude-opus-5-5'], pull_request=7)
        code, line = self.require([receipt], FAKE_GH_LIVE_BODY='## Claim\nAdds two.\n\n## Builder\nBuilder-Model: gpt-6.1-terra\n')
        self.assertEqual(code, 2, line)
        self.assertIn('issued for builders claude-opus-5-5, but the "Builder-Model:" lines of PR #7 now name gpt-6.1-terra', line)
        code, line = self.require([receipt], FAKE_GH_LIVE_BODY=None)
        self.assertEqual(code, 2, line)
        self.assertEqual(line, 'COLDVERIFY RECEIPT INCOMPLETE: could not read the current PR inputs for '
                               'https://github.com/o/r/runs/5: no pull requests found for branch "fixture"')

    def test_an_unreadable_live_pr_body_is_incomplete(self):
        for raw in ('{}', '{"body": null}', 'not json'):
            with self.subTest(raw=raw):
                code, line = self.require([self.run_id(5, self.head, pull_request=7)], FAKE_GH_LIVE_RAW=raw)
                self.assertEqual(code, 2, line)
                self.assertEqual(line, 'COLDVERIFY RECEIPT INCOMPLETE: could not read the current PR inputs for '
                                       'https://github.com/o/r/runs/5: gh pr view returned no PR body or commit identity')

    def test_an_unreadable_receipt_does_not_hide_a_later_valid_one(self):
        code, line = self.require([{**self.run_id(4, self.head), 'output': {'text': '{}'}}, self.run_id(5, self.head)])
        self.assertEqual(code, 0, line)
        self.assertIn('https://github.com/o/r/runs/5 is a PASS receipt', line)

    def test_a_receipt_that_records_no_builders_is_rejected(self):
        for output in ({}, {'text': json.dumps({'schema_version': 9})}, {'text': 'The receipt JSON is 70000 characters, over '
                                                                                   'the check run limit; the job summary keeps it.'}):
            with self.subTest(output=output):
                code, line = self.require([{**self.run_id(5, self.head), 'output': output}])
                self.assertEqual(code, 1, line)
                self.assertIn('https://github.com/o/r/runs/5:', line)

    def test_a_pr_without_a_current_claim_cannot_reuse_a_receipt(self):
        code, line = self.require([self.run_id(5, self.head)], FAKE_GH_BODY='## Summary\nAdds two.')
        self.assertEqual(code, 2, line)
        self.assertIn('no current claim', line)

    def test_a_pull_request_event_checks_the_pr_head_commit(self):
        event = Path(self.repo.parent) / 'event.json'
        self.git('checkout', '-q', '--detach', self.parent)
        (self.repo / 'integration.txt').write_text('only on the base')
        self.git('add', 'integration.txt')
        self.git('commit', '-qm', 'base integration file')
        base = self.git('rev-parse', 'HEAD')
        self.git('merge', '--no-ff', '-qm', 'merge checkout', self.head)
        merge = self.git('rev-parse', 'HEAD')
        self.assertNotEqual(self.tree(merge), self.tree(self.head))
        event.write_text(json.dumps({'pull_request': {'number': 7, 'body': '', 'head': {'sha': self.head}}}))
        receipt = self.run_id(5, self.head, base=base, pull_request=7)
        code, line = self.require([receipt], GITHUB_EVENT_NAME='pull_request', GITHUB_EVENT_PATH=str(event), FAKE_GH_LIVE_BODY='## Claim\nAdds two.', FAKE_PR_BASE=base)
        self.assertEqual(code, 0, line)

        self.git('checkout', '-q', '--detach', base)
        moved_base = self.commit('move target branch', 'new base change')
        self.git('checkout', '-q', '--detach', merge)
        code, line = self.require([receipt], GITHUB_EVENT_NAME='pull_request', GITHUB_EVENT_PATH=str(event),
                                  FAKE_GH_LIVE_BODY='## Claim\nAdds two.', FAKE_PR_BASE=moved_base)
        self.assertEqual(code, 2, line)
        self.assertIn('checkout is neither the current PR head nor its merge with the current base', line)


if __name__ == '__main__':
    unittest.main()
