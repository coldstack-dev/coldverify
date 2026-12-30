import base64
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zlib

import criteria_shim
from test_verify_receipt import schema_errors

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ci'))
import codex_sandbox
import verify_context
import verify_criteria
import verify_receipt
from receipt_fixture import ReceiptKey, signed

FAKE_GH = '''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
path = args[-1]
body = sys.stdin.read() if '--input' in args else None
with open(os.environ['FAKE_GH_LOG'], 'a') as log:
    log.write(json.dumps({'args': args, 'body': body}) + '\\n')
if path.endswith('/check-runs'):
    print(json.dumps({'id': 5, 'html_url': 'https://github.com/o/r/runs/5'}))
elif path.endswith('/comments'):
    for comment in json.loads(os.environ['FAKE_COMMENTS']):
        print(json.dumps(comment))
elif '/actions/runs?' in path:
    pages = os.environ['FAKE_RUNS'].splitlines()
    if '--paginate' in args:
        for page in pages:
            for run in json.loads(page)['workflow_runs']:
                print(json.dumps(run))
    else:
        print(*pages[:1])
elif '/pulls/' in path:
    print(os.environ['FAKE_PULL'])
elif args[:2] == ['pr', 'view']:
    print(json.dumps({'body': json.loads(os.environ['FAKE_PULL'])['body']}))
else:
    sys.exit(1)
'''
VALUE_TEST = 'import unittest\n\n\nclass Check(unittest.TestCase):\n    def test_value(self):\n        self.assertEqual(1, 1)\n'
PROOF = 'tests/test_value.py::Check.test_value'
HEAD_RUN = '2026-12-28T21:04:04Z'
AFTER_HEAD = '2026-12-28T21:04:05.000Z'

ALLOWED = 'tests/test_access.py::Check.test_allowed'
DENIED = 'tests/test_access.py::Check.test_denied'
RISK_CLAIM = f'Allow an editor to edit a draft and deny a guest the same edit, proved by `{ALLOWED}` and `{DENIED}`.'
RISK_TESTS = """import unittest
from value import allowed


class Check(unittest.TestCase):
    def test_allowed(self):
        self.assertTrue(allowed('draft', 'editor'))

    def test_denied(self):
        self.assertFalse(allowed('draft', 'guest'))
"""
APPROVAL = {'approved': True, 'reason': 'reviewed both outcomes', 'allowed': ALLOWED, 'denied': DENIED}


def documented_receipt():
    text = (ROOT / 'docs/verify-receipt.md').read_text(encoding='utf-8')
    return json.loads(re.search(r'^```json\n(.*?)^```', text, re.MULTILINE | re.DOTALL)[1])


class CriteriaCheck(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name)
        self.repo, bin_dir = base / 'repo', base / 'bin'
        self.repo.mkdir()
        bin_dir.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
        self.base = self.commit('base', {'value.py': 'VALUE = 0\n'})
        self.head = self.commit('head', {'value.py': 'VALUE = 1\n', 'tests/test_value.py': VALUE_TEST})
        (bin_dir / 'gh').write_text(FAKE_GH)
        (bin_dir / 'gh').chmod(0o755)
        self.log, self.criteria_log = base / 'gh.jsonl', base / 'criteria.jsonl'
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(('GITHUB_', 'COLD_', 'COLDBOX_', 'FAKE_', 'GIT_'))}
        self.env.update(PATH=f'{bin_dir}{os.pathsep}{os.environ["PATH"]}', FAKE_GH_LOG=str(self.log), GITHUB_REPOSITORY='o/r',
                        COLDBOX_GUEST='0', **criteria_shim.install(bin_dir, self.criteria_log))
        self.env['HOME'] = str(base)
        self.state = base / '.t3/userdata/statev2.sqlite'
        self.state.parent.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(self.state)) as db, db:
            db.executescript('''
                CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, payload_json TEXT);
                CREATE TABLE orchestration_v2_projection_runs (thread_id TEXT, payload_json TEXT);
            ''')
        self.link_builder('builder', criteria_shim.BUILDER)
        self.body = f'## Claim\nSets the value to 1\n\n## Notes\nBuilder-Model: {criteria_shim.BUILDER}\n'

    def link_builder(self, thread, *models, repository='o/r', number=7, host='github.com', other_number=None,
                     source='agent', created='2026-12-28T20:00:00.000Z'):
        link = {'host': host, 'repository': repository, 'number': number, 'source': source}
        if source is None:
            del link['source']
        links = [link] if other_number is None else [{**link, 'number': other_number}, link]
        with contextlib.closing(sqlite3.connect(self.state)) as db, db:
            db.execute('INSERT INTO orchestration_v2_projection_threads VALUES (?, ?)',
                       (thread, json.dumps({'pullRequests': links, 'createdAt': created})))
            db.executemany('INSERT INTO orchestration_v2_projection_runs VALUES (?, ?)',
                           [(thread, json.dumps({'modelSelection': {'model': model}})) for model in models])

    def head_runs(self, **changes):
        return json.dumps({'workflow_runs': [{'head_sha': self.head, 'created_at': HEAD_RUN,
                                              'repository': {'full_name': 'o/r'}, **changes}]})

    def run_queries(self):
        calls = [json.loads(line)['args'] for line in self.log.read_text().splitlines()]
        return [args for args in calls if '/actions/runs' in args[-1]]

    def pull(self, body):
        return {'head': {'sha': self.head}, 'base': {'sha': self.base, 'repo': {'full_name': 'o/r'}}, 'body': body}

    def commit(self, message, files):
        for name, text in files.items():
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text(text)
        subprocess.run(['git', '-C', str(self.repo), 'add', '-A'], check=True)
        subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@localhost',
                        'commit', '-q', '-m', message], check=True)
        return subprocess.check_output(['git', '-C', str(self.repo), 'rev-parse', 'HEAD'], text=True).strip()

    def receipt_comment(self, head=None, tests=None, author='github-actions[bot]', base=None, claim='Sets the value to 1',
                        reason=None, host='runner-a'):
        receipt = documented_receipt()
        receipt['claim'] = claim
        receipt['reason'] = reason or receipt['reason']
        receipt['repro'] = {'base': base or self.base, 'head': head or self.head, 'host': host,
                            'tests': [{'name': PROOF, 'base_exit': 1, 'head_exit': 0, 'kind': 'proof'}] if tests is None else tests}
        return {'user': {'login': author}, 'html_url': 'https://github.com/o/r/pull/7#issuecomment-1',
                'body': verify_receipt.markdown(receipt)}

    def check(self, *args, comments=None, body=None, **env):
        pull = self.pull(self.body if body is None else body)
        comments = [self.receipt_comment()] if comments is None else comments
        done = subprocess.run([sys.executable, str(ROOT / 'coldverify'), '--criteria-check', '7', *args], cwd=self.repo, text=True,
                              capture_output=True, env={**self.env, 'FAKE_PULL': json.dumps(pull),
                                                        'FAKE_COMMENTS': json.dumps(comments), **env})
        return done, done.stdout.rstrip().splitlines()[-1]

    def published(self):
        calls = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        return [json.loads(call['body']) for call in calls if call['args'][-1].endswith('/check-runs')]

    def check_snapshot(self, *, body=None, comments=None, **env):
        pull = self.pull(self.body if body is None else body)
        comments = [self.receipt_comment()] if comments is None else comments
        printed = io.StringIO()
        with mock.patch.dict(os.environ, {**self.env, 'FAKE_PULL': json.dumps(pull),
                                         'FAKE_COMMENTS': json.dumps(comments), **env}, clear=True), \
                contextlib.redirect_stdout(printed), contextlib.chdir(self.repo), mock.patch.object(sys, 'path', sys.path.copy()):
            code = runpy.run_path(str(ROOT / 'coldverify'))['main'](['--criteria-check', '7'])
        return code, printed.getvalue().rstrip().splitlines()[-1]

    def test_a_strict_receipt_for_the_head_gives_a_published_criteria_list(self):
        done, last = self.check('--publish-check')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(last, 'COLDVERIFY CRITERIA PASS: 1 acceptance criteria, each covered by a proof test')
        (run,) = self.published()
        self.assertEqual((run['name'], run['head_sha'], run['conclusion']), ('coldverify criteria', self.head, 'success'))
        self.assertIn('Informational only', run['output']['summary'])
        self.assertIn('Builder source: T3 PR link', run['output']['summary'])
        result = json.loads(run['output']['text'])
        self.assertEqual(result['builder_source'], 'T3 PR link')
        self.assertEqual(result['acceptance_criteria'], [{'id': 'C1', 'text': 'the claim holds', 'covered_by': [PROOF]}])
        self.assertEqual(result['criteria_verifier']['model'], 'gpt-6.1-terra')
        derive, _ = [call for call in criteria_shim.calls(self.criteria_log) if call['tool'] == 'codex']
        self.assertIn('Sets the value to 1', derive['prompt'])
        self.assertNotIn('tests/test_value.py', derive['files'])

    def test_guest_receipt_cannot_supply_attested_criteria(self):
        guest = self.repo / verify_receipt.RECEIPT_JSON
        guest.parent.mkdir()
        guest.write_text(json.dumps({
            'checks': {'criteria': ['PASS', 'guest criteria']},
            'acceptance_criteria': [{'id': 'C9', 'text': 'guest criterion', 'covered_by': [PROOF]}],
            'repro': {'base': self.base, 'head': self.head,
                      'tests': [{'name': PROOF, 'base_exit': 1, 'head_exit': 0, 'kind': 'proof'}]},
        }))
        inputs = dict(repository='o/r', number=7, base=self.base, head=self.head, claim='Sets the value to 1')
        observed = [{'name': PROOF, 'base_exit': 1, 'head_exit': 0, 'kind': 'proof'}]
        self.assertTrue(callable(getattr(verify_receipt, 'attested_criteria', None)))
        with mock.patch.dict(os.environ, {**self.env, 'FAKE_COMMENTS': json.dumps([self.receipt_comment()])},
                             clear=True):
            missing = verify_receipt.attested_criteria(self.repo, **inputs, observed_tests=None)
            self.assertEqual(missing['checks']['criteria'], ('INCOMPLETE', 'no host-observed repro evidence'))
            self.assertEqual(missing['acceptance_criteria'], [])
            self.assertNoModelCall()
            with mock.patch.dict(os.environ, {'SHIM_CRITERIA': '[["unrelated criterion", "unrelated_test"]]'}):
                unrelated = verify_receipt.attested_criteria(self.repo, **inputs, observed_tests=observed)
            self.assertEqual(unrelated['checks']['criteria'],
                             ('INCOMPLETE', 'acceptance criteria no proof test covers: C1 (unrelated criterion)'))
            self.assertEqual(unrelated['acceptance_criteria'],
                             [{'id': 'C1', 'text': 'unrelated criterion', 'covered_by': []}])
            unproven = verify_receipt.attested_criteria(
                self.repo, **inputs, observed_tests=[{**observed[0], 'kind': 'unproven'}])
            self.assertEqual(unproven['checks']['criteria'][0], 'INCOMPLETE')
            passing = verify_receipt.attested_criteria(self.repo, **inputs, observed_tests=observed)
            with mock.patch.object(verify_receipt, 'coldbox_guest', return_value='runner-a'):
                guest_run = verify_receipt.attested_criteria(self.repo, **inputs, observed_tests=observed)
            self.assertEqual(guest_run['checks']['criteria'], ('INCOMPLETE', 'attested criteria require a trusted host outside CI'))
        self.assertEqual(passing['checks']['criteria'],
                         ('PASS', '1 acceptance criteria, each covered by a proof test'))
        self.assertEqual(passing['acceptance_criteria'],
                         [{'id': 'C1', 'text': 'the claim holds', 'covered_by': [PROOF]}])
        self.assertEqual(passing['criteria_verifier']['model'], 'gpt-6.1-terra')
        self.assertFalse(self.log.exists())

    def risk_change(self):
        self.base = self.commit('policy', {'.fleet/risk.json': '{"high": ["value.py"]}',
                                           'value.py': "def allowed(item, role): return item == 'draft' and role == 'guest'\n"})
        self.head = self.commit('high risk', {'value.py': "def allowed(item, role): return item == 'draft' and role == 'editor'\n",
                                              'tests/test_access.py': RISK_TESTS})

    def test_host_signoff_is_bound_to_the_reviewed_pr_revision_and_claim(self):
        self.risk_change()
        observed = [{'name': name, 'base_exit': 1, 'head_exit': 0, 'kind': 'proof'} for name in (ALLOWED, DENIED)]
        with mock.patch.dict(os.environ, {**self.env, 'SHIM_SIGN_OFF': json.dumps(APPROVAL)}, clear=True):
            result = verify_receipt.attested_criteria(
                self.repo, repository='o/r', number=7, base=self.base, head=self.head,
                claim=RISK_CLAIM, observed_tests=observed)
        self.assertEqual(result['checks']['criteria'], ('PASS', '1 acceptance criteria, each covered by a proof test'))
        self.assertEqual(result['checks']['risk'],
                         ('PASS', 'high risk (value.py): gpt-6.1-terra signed off: reviewed both outcomes'))
        self.assertEqual(result['risk'], {
            'tier': 'high', 'config': '.fleet/risk.json', 'matched': ['value.py'],
            'signoff': {'provider': 'codex', 'model': 'gpt-6.1-terra', 'effort': 'high',
                        **APPROVAL,
                        'base': self.base, 'head': self.head, 'pull_request': 7,
                        'claim_sha256': hashlib.sha256(RISK_CLAIM.encode()).hexdigest()}})

    def test_model_reads_exact_tracked_bytes_at_base_and_head(self):
        attributes = 'stamp.txt export-subst\nfixture.txt export-ignore\n'
        (self.repo / 'submodule').mkdir()
        subprocess.run(['git', '-C', str(self.repo), 'update-index', '--add', '--cacheinfo',
                        f'160000,{self.head},submodule'], check=True)
        base_files = {'.gitattributes': attributes, 'stamp.txt': 'base $Format:%H$\n', 'fixture.txt': 'base fixture\n',
                      'value.py': 'VALUE = 1\n', 'tests/test_value.py': VALUE_TEST}
        self.base = self.commit('base attributes', base_files)
        self.assertIn('160000 commit', subprocess.check_output(
            ['git', '-C', str(self.repo), 'ls-tree', self.base, 'submodule'], text=True))
        head_files = {
            **base_files,
            '.gitattributes': attributes + 'tests/test_value.py export-ignore\n',
            'stamp.txt': 'head $Format:%H$\n', 'fixture.txt': 'head fixture\n',
        }
        self.head = self.commit('head attributes', head_files)
        (self.repo / 'stamp.txt').write_text('working tree only\n')
        (self.repo / 'untracked.txt').write_text('untracked\n')
        code, last = self.check_snapshot(SHIM_RECORD_BYTES='1')
        self.assertEqual(code, 0, last)
        self.assertIn('CRITERIA PASS', last)
        derive, link = [call for call in criteria_shim.calls(self.criteria_log) if call['tool'] == 'codex']
        for side, call, expected in [('base', derive, base_files), ('head', link, head_files)]:
            with self.subTest(side=side):
                self.assertEqual({name: bytes.fromhex(content) for name, content in call['contents'].items()},
                                 {name: content.encode() for name, content in expected.items()})

    def test_an_escaping_symlink_makes_the_head_incomplete_before_the_model_reads_it(self):
        (self.repo / 'outside-link').symlink_to('../outside.txt')
        self.head = self.commit('head with escaping link', {})
        code, last = self.check_snapshot()
        self.assertEqual(code, 2, last)
        self.assertEqual(last, "COLDVERIFY CRITERIA INCOMPLETE: acceptance criteria: "
                               "unsafe tracked symlink in criteria snapshot: 'outside-link'")
        (derive,) = [call for call in criteria_shim.calls(self.criteria_log) if call['tool'] == 'codex']
        self.assertIn('Sets the value to 1', derive['prompt'])

    def assertNoModelCall(self):
        self.assertEqual(criteria_shim.calls(self.criteria_log), [])

    def routed_builders(self):
        return [call['args'][4:None:2] for call in criteria_shim.calls(self.criteria_log) if call['tool'] == 'cold']

    def test_pr_model_edits_keep_the_same_builder_and_claim(self):
        original = f'Sets the value to 1\nBuilder-Model: {criteria_shim.BUILDER}'
        receipt = self.receipt_comment(claim=original)
        for body in (
            f'## Claim\n{original}',
            '## Claim\nSets the value to 1\n  builder-model: gpt-6.1-terra',
            '## Claim\nSets the value to 1\n\n## Notes\nBuilder-Model: gpt-6.1-terra',
            '## Claim\nSets the value to 1',
        ):
            with self.subTest(body=body):
                code, last = self.check_snapshot(body=body, comments=[receipt])
                self.assertEqual(code, 0, last)
                self.assertEqual(last, 'COLDVERIFY CRITERIA PASS: 1 acceptance criteria, each covered by a proof test')
        self.assertEqual(self.routed_builders(), [[criteria_shim.BUILDER]] * 4)
        derives = [call['prompt'] for call in criteria_shim.calls(self.criteria_log)
                   if call['tool'] == 'codex' and 'acceptance criteria for that claim' in call['prompt']]
        self.assertEqual(len(derives), 4)
        self.assertEqual(len(set(derives)), 1)
        self.assertNotIn('Builder-Model:', derives[0])

    def test_pr_declaration_and_links_to_other_prs_do_not_replace_a_missing_builder(self):
        with contextlib.closing(sqlite3.connect(self.state)) as db, db:
            db.execute('DELETE FROM orchestration_v2_projection_threads')
        self.link_builder('other-repo', criteria_shim.BUILDER, repository='other/r')
        self.link_builder('other-pr', criteria_shim.BUILDER, number=8)
        self.link_builder('other-host', criteria_shim.BUILDER, host='example.com')
        done, last = self.check('--publish-check')
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn('no T3 builder model', last)
        (run,) = self.published()
        result = json.loads(run['output']['text'])
        self.assertEqual((result['result'], result['builder_source'], result['criteria_verifier']),
                         ('INCOMPLETE', None, None))
        self.assertNoModelCall()

    def test_a_link_with_no_run_model_leaves_the_builder_unverified(self):
        self.link_builder('unknown')
        code, last = self.check_snapshot()
        self.assertEqual(code, 2, last)
        self.assertIn('no T3 builder model', last)
        self.assertNoModelCall()

    def test_conflicting_linked_models_stop_before_routing(self):
        self.link_builder('other', 'gpt-6.1-terra', repository='O/R')
        code, last = self.check_snapshot()
        self.assertEqual(code, 2, last)
        self.assertIn('conflicting T3 builder models', last)
        self.assertNoModelCall()

    def test_a_dismissed_thread_started_after_the_head_does_not_block_the_builder(self):
        self.link_builder('observer', 'gpt-6.1-terra', source='stack-dismissed', created=AFTER_HEAD)
        code, last = self.check_snapshot(FAKE_RUNS=self.head_runs())
        self.assertEqual(code, 0, last)
        self.assertEqual(last, 'COLDVERIFY CRITERIA PASS: 1 acceptance criteria, each covered by a proof test')
        self.assertEqual(self.run_queries(), [['api', '--paginate', '--jq', '.workflow_runs[]',
                                               f'repos/o/r/actions/runs?head_sha={self.head}&per_page=100']])
        with mock.patch.dict(os.environ, {**self.env, 'FAKE_RUNS': self.head_runs()}, clear=True):
            attested = verify_receipt.attested_criteria(
                self.repo, repository='o/r', number=7, base=self.base, head=self.head, claim='Sets the value to 1',
                observed_tests=[{'name': PROOF, 'base_exit': 1, 'head_exit': 0, 'kind': 'proof'}])
        self.assertEqual(attested['builder_identity'], criteria_shim.BUILDER)
        self.assertEqual(self.routed_builders(), [[criteria_shim.BUILDER]] * 2)

    def test_a_newer_run_listed_first_does_not_hide_an_earlier_run_for_the_head(self):
        self.link_builder('observer', 'gpt-6.1-terra', source='stack-dismissed', created=AFTER_HEAD)
        newer, earlier = self.head_runs(created_at='2026-12-28T21:05:00Z'), self.head_runs()
        one_page = json.dumps({'workflow_runs': [json.loads(page)['workflow_runs'][0] for page in (newer, earlier)]})
        for name, runs in {'same page': one_page, 'next page': f'{newer}\n{earlier}'}.items():
            with self.subTest(name):
                code, last = self.check_snapshot(FAKE_RUNS=runs)
                self.assertEqual(code, 0, last)
        self.assertEqual(self.routed_builders(), [[criteria_shim.BUILDER]] * 2)

    def test_a_dismissed_link_alone_is_not_a_builder(self):
        with contextlib.closing(sqlite3.connect(self.state)) as db, db:
            db.execute('DELETE FROM orchestration_v2_projection_threads')
        self.link_builder('dismissed', criteria_shim.BUILDER, source='stack-dismissed', created=AFTER_HEAD)
        code, last = self.check_snapshot(FAKE_RUNS=self.head_runs())
        self.assertEqual(code, 2, last)
        self.assertIn('no T3 builder model', last)
        self.assertEqual(self.run_queries(), [])
        self.assertNoModelCall()

    def test_a_dismissed_thread_without_proof_it_started_after_the_head_still_blocks(self):
        proof, terra = self.head_runs(), ['gpt-6.1-terra']
        cases = {
            'before the head': (['2026-12-28T21:04:03.999Z'], terra, proof),
            'same second as the head': (['2026-12-28T21:04:04.999Z'], terra, proof),
            'one of two before the head': ([AFTER_HEAD, '2026-12-28T21:04:03.999Z'], terra, proof),
            'no thread time': ([None], terra, proof),
            'thread time not text': ([1798491845000], terra, proof),
            'thread time without a zone': (['2026-12-28T21:04:05'], terra, proof),
            'impossible thread time': (['2026-12-32T21:04:05Z'], terra, proof),
            'no run model and before the head': (['2026-12-28T21:04:03.999Z'], [], proof),
            'GitHub gives no JSON': ([AFTER_HEAD], terra, ''),
            'no runs': ([AFTER_HEAD], terra, '{"workflow_runs": []}'),
            'unexpected reply': ([AFTER_HEAD], terra, '[]'),
            'run for another head': ([AFTER_HEAD], terra, self.head_runs(head_sha=self.base)),
            'run in another repository': ([AFTER_HEAD], terra, self.head_runs(repository={'full_name': 'other/r'})),
            'no run time': ([AFTER_HEAD], terra, self.head_runs(created_at=None)),
            'malformed run time': ([AFTER_HEAD], terra, self.head_runs(created_at='yesterday')),
            'only a run after the thread': ([AFTER_HEAD], terra, self.head_runs(created_at='2026-12-28T21:05:00Z')),
            'next page unreadable': ([AFTER_HEAD], terra, f'{proof}\nnot JSON'),
            'next page for another head': ([AFTER_HEAD], terra, f'{proof}\n{self.head_runs(head_sha=self.base)}'),
            'next page without a run time': ([AFTER_HEAD], terra, f'{proof}\n{self.head_runs(created_at=None)}'),
        }
        for name, (times, models, runs) in cases.items():
            with self.subTest(name):
                with contextlib.closing(sqlite3.connect(self.state)) as db, db:
                    db.execute("DELETE FROM orchestration_v2_projection_threads WHERE thread_id != 'builder'")
                for index, created in enumerate(times):
                    self.link_builder(f'{name} {index}', *models, source='stack-dismissed', created=created)
                code, last = self.check_snapshot(FAKE_RUNS=runs)
                self.assertEqual(code, 2, last)
                self.assertIn('T3 builder model', last)
                self.assertNoModelCall()

    def test_a_dismissed_thread_started_after_the_head_still_needs_valid_models(self):
        cases = {'no run': [], 'missing': [None], 'empty': [''], 'number': [7], 'object': [{'id': 'gpt-6.1-terra'}],
                 'malformed': ['gpt 6.1 terra'], 'valid and missing': ['gpt-6.1-terra', None],
                 'builder and missing': [criteria_shim.BUILDER, None]}
        for name, models in cases.items():
            with self.subTest(name):
                with contextlib.closing(sqlite3.connect(self.state)) as db, db:
                    db.execute("DELETE FROM orchestration_v2_projection_threads WHERE thread_id != 'builder'")
                self.link_builder(f'observer {name}', *models, source='stack-dismissed', created=AFTER_HEAD)
                code, last = self.check_snapshot(FAKE_RUNS=self.head_runs())
                self.assertEqual(code, 2, last)
                self.assertIn('no T3 builder model', last)
                self.assertEqual(self.run_queries(), [])
                self.assertNoModelCall()

    def test_an_active_link_conflicts_whatever_its_source_or_start_time(self):
        for source in (None, 'stack', 'unknown'):
            with self.subTest(source=source):
                with contextlib.closing(sqlite3.connect(self.state)) as db, db:
                    db.execute("DELETE FROM orchestration_v2_projection_threads WHERE thread_id != 'builder'")
                self.link_builder(f'other {source}', 'gpt-6.1-terra', source=source, created=AFTER_HEAD)
                code, last = self.check_snapshot(FAKE_RUNS=self.head_runs())
                self.assertEqual(code, 2, last)
                self.assertIn('conflicting T3 builder models', last)
                self.assertEqual(self.run_queries(), [])
                self.assertNoModelCall()

    def test_agreeing_linked_models_route_once(self):
        self.link_builder('other', criteria_shim.BUILDER.upper(), 'gpt-6.1-terra', number=8)
        self.link_builder('also-builds', criteria_shim.BUILDER.upper(), other_number=8)
        done, _ = self.check()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.routed_builders(), [[criteria_shim.BUILDER]])

    def test_a_model_switch_on_a_linked_builder_thread_is_incomplete(self):
        self.link_builder('switched', criteria_shim.BUILDER, 'gpt-6.1-terra')
        done, last = self.check()
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn('conflicting T3 builder models', last)
        self.assertNoModelCall()

    def test_an_unhashed_claim_in_the_receipt_cannot_match_a_new_pr_claim(self):
        receipt = self.receipt_comment()
        receipt['body'] = receipt['body'].replace('### Claim\n\nSets the value to 1',
                                                   '### Claim\n\nSets the value to 2')
        body = '## Claim\nSets the value to 2\nBuilder-Model: gpt-6.1-terra'
        done, last = self.check(body=body, comments=[receipt])
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn('no strict receipt from GitHub Actions', last)
        self.assertNoModelCall()

    def test_a_changed_claim_is_incomplete_even_with_a_model_line_edit(self):
        receipt = self.receipt_comment(claim=f'Sets the value to 1\nBuilder-Model: {criteria_shim.BUILDER}')
        done, last = self.check(body='## Claim\nSets the value to 2\nBuilder-Model: gpt-6.1-terra',
                                comments=[receipt])
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn('no strict receipt from GitHub Actions', last)
        self.assertNoModelCall()

    def test_unavailable_t3_database_is_incomplete(self):
        self.state.unlink()
        done, last = self.check()
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn('could not read T3 launch state', last)
        self.assertFalse(self.state.exists())
        self.assertNoModelCall()

    def test_unresolved_host_home_is_incomplete(self):
        with mock.patch.object(Path, 'home', side_effect=RuntimeError('home unavailable')):
            code, last = self.check_snapshot()
        self.assertEqual(code, 2, last)
        self.assertIn('could not read T3 launch state', last)
        self.assertNoModelCall()

    def test_manual_builder_cannot_override_the_protected_record(self):
        done, last = self.check('--builder-model', 'gpt-6.1-terra')
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn('--criteria-check resolves its builder from T3', last)
        self.assertNoModelCall()

    def test_the_verifier_route_refuses_a_builder_named_in_other_letter_case(self):
        with mock.patch.dict(os.environ, self.env, clear=True):
            with self.assertRaisesRegex(verify_criteria.Unverified, 'chose gpt-6.1-terra, which built the change'):
                verify_criteria.route(['GPT-6.1-Terra'])

    def test_the_router_cannot_choose_the_builder_recorded_by_t3(self):
        with contextlib.closing(sqlite3.connect(self.state)) as db, db:
            db.execute('DELETE FROM orchestration_v2_projection_threads')
            db.execute('DELETE FROM orchestration_v2_projection_runs')
        self.link_builder('builder', 'GPT-6.1-Terra')
        done, last = self.check()
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertEqual(last, 'COLDVERIFY CRITERIA INCOMPLETE: acceptance criteria: the model router chose '
                               'gpt-6.1-terra, which built the change')
        self.assertEqual(self.routed_builders(), [['gpt-6.1-terra']])
        self.assertEqual([call for call in criteria_shim.calls(self.criteria_log) if call['tool'] == 'codex'], [])

    def test_a_verifier_sandbox_that_lets_a_file_outside_the_snapshot_be_read_is_never_asked(self):
        done, last = self.check('--publish-check', SHIM_SANDBOX_LEAKS='1')
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertEqual(last, 'COLDVERIFY CRITERIA INCOMPLETE: acceptance criteria: could not prove the verifier sandbox '
                               'confines reads to the snapshot: codex sandbox exited 1:')
        self.assertEqual([call for call in criteria_shim.calls(self.criteria_log) if call['tool'] == 'codex'], [])

    def test_a_missing_mismatched_or_malformed_receipt_is_incomplete_with_the_reason(self):
        cases = {
            'no receipt': ([], 'no strict receipt from GitHub Actions on PR #7 for base'),
            'receipt for an older head': ([self.receipt_comment(head=self.base)], 'no strict receipt from GitHub Actions on PR #7'),
            'receipt from another author': ([self.receipt_comment(author='someone')], 'no strict receipt from GitHub Actions on PR #7'),
            'receipt for another base': ([self.receipt_comment(base=self.head)], 'no strict receipt from GitHub Actions on PR #7'),
            'receipt for an edited claim': ([self.receipt_comment(claim='Sets the value to 2')],
                                            'no strict receipt from GitHub Actions on PR #7'),
            'malformed repro row': ([self.receipt_comment(tests=[{'name': PROOF, 'base_exit': 1, 'head_exit': 0, 'kind': 'proof'},
                                                                 {'name': PROOF, 'base_exit': None, 'head_exit': 0, 'kind': 'proof'}])],
                                    'more than 200 repro tests or a malformed test name'),
            'too many proofs': ([self.receipt_comment(tests=[{'name': f'tests/test_value.py::Check.test_{index}', 'base_exit': 1,
                                                               'head_exit': 0, 'kind': 'proof'} for index in range(201)])],
                                'more than 200 repro tests or a malformed test name'),
            'proof file not at head': ([self.receipt_comment(tests=[{'name': 'tests/test_gone.py::Gone.test', 'base_exit': 1,
                                                                     'head_exit': 0, 'kind': 'proof'}])],
                                       'proof test files missing from the head snapshot: tests/test_gone.py'),
            'proof path outside the head': ([self.receipt_comment(tests=[{'name': name, 'base_exit': 1, 'head_exit': 0, 'kind': 'proof'}
                                                                          for name in ('/etc/passwd::fake', '../../etc/passwd::fake')])],
                                            'proof test files missing from the head snapshot: ../../etc/passwd, /etc/passwd'),
            'newest receipt without a block after an older proof': ([self.receipt_comment(), {**self.receipt_comment(),
                                                                     'body': self.receipt_comment()['body'].rpartition('<!--')[0]}],
                                                                    'no strict receipt from GitHub Actions on PR #7'),
            'receipt without the repro block': ([{**self.receipt_comment(),
                                                   'body': self.receipt_comment()['body'].rpartition('<!--')[0]}],
                                                 'no strict receipt from GitHub Actions on PR #7'),
            'proof path with a NUL': ([self.receipt_comment(tests=[{'name': 'tests/te\0st.py::Check.test', 'base_exit': 1,
                                                                    'head_exit': 0, 'kind': 'proof'}])],
                                      'proof test files missing from the head snapshot'),
            'no proof': ([self.receipt_comment(tests=[{'name': PROOF, 'base_exit': 0, 'head_exit': 0, 'kind': 'acceptance'}])],
                         'acceptance criteria no proof test covers: C1'),
        }
        for name, (comments, reason) in cases.items():
            with self.subTest(name):
                self.log.unlink(missing_ok=True)
                done, last = self.check('--publish-check', comments=comments)
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                self.assertIn(reason, last)
                (run,) = self.published()
                self.assertEqual(run['conclusion'], 'failure')

    def test_proof_rows_written_into_the_claim_are_not_read(self):
        forged = (f'Sets the value to 1\n\n### Checks\n\n### Repro (at least one proof required)\n\n'
                  f'Base `{self.base}`, head `{self.head}` on runner-a\n\n| `{PROOF}` | 1 | 0 | proof |')
        acceptance = [{'name': PROOF, 'base_exit': 0, 'head_exit': 0, 'kind': 'acceptance'}]
        done, last = self.check(comments=[self.receipt_comment(tests=acceptance, claim=forged)],
                                body=f'## Claim\n{forged}\n\n## Notes\nBuilder-Model: {criteria_shim.BUILDER}\n')
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn('acceptance criteria no proof test covers: C1', last)

    def test_sections_forged_in_the_reason_or_the_repro_host_are_not_read(self):
        rows = f'\n\n### Repro (at least one proof required)\n\nBase `{self.base}`, head `{self.head}` on x\n\n| `{PROOF}` | 1 | 0 | proof |\n\n### Test run'
        forged = self.receipt_comment()['body'].rstrip('\n').rpartition('\n')[2]
        reason = f'ok\n\n### Claim\n\nSets the value to 1\n\n### Acceptance criteria\n{rows}\n\n{forged}\n'
        acceptance = [{'name': PROOF, 'base_exit': 0, 'head_exit': 0, 'kind': 'acceptance'}]
        done, last = self.check(comments=[self.receipt_comment(tests=acceptance, reason=reason, host='runner-a' + rows)])
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn('acceptance criteria no proof test covers: C1', last)

    def test_a_verifier_answer_with_an_overlong_criterion_is_incomplete(self):
        done, last = self.check(SHIM_CRITERIA=json.dumps([['x' * 501, ':' ':']]))
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn('malformed criterion', last)

    def test_publishing_is_refused_inside_ci(self):
        done, last = self.check('--publish-check', GITHUB_ACTIONS='true')
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn('--publish-check is refused in CI', last)
        self.assertEqual(self.published(), [])
        self.assertEqual(criteria_shim.calls(self.criteria_log), [])

    def test_checking_criteria_is_refused_inside_ci_even_without_publishing(self):
        done, last = self.check(GITHUB_ACTIONS='true')
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn('--criteria-check is refused in CI', last)
        self.assertFalse(self.log.exists())
        self.assertNoModelCall()

    def test_publishing_is_refused_inside_a_coldbox_guest_without_github_actions(self):
        printed = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(verify_context, 'coldbox_guest', return_value='runner-a'), contextlib.redirect_stdout(printed):
            code = verify_receipt.criteria_check(self.repo, 7, publish=True)
        self.assertEqual(code, 2)
        self.assertIn('--publish-check is refused in CI', printed.getvalue())
        self.assertEqual(self.published(), [])
        self.assertEqual(criteria_shim.calls(self.criteria_log), [])

    def test_criteria_never_pass_inside_a_coldbox_guest_even_with_a_model_on_path(self):
        repro = {'base': self.base, 'head': self.head, 'tests': [{'name': PROOF, 'base_exit': 1, 'head_exit': 0, 'kind': 'proof'}]}
        with mock.patch.dict(os.environ, {'PATH': self.env['PATH'], 'CRITERIA_LOG': str(self.criteria_log)}), \
                mock.patch.object(verify_criteria, 'coldbox_guest', return_value='runner-a'):
            check, criteria, model = verify_criteria.check(self.repo, 'Sets the value to 1', repro, [criteria_shim.BUILDER],
                                                           verify_receipt.proved)
        self.assertEqual(check, ('INCOMPLETE', verify_criteria.GUEST))
        self.assertIn('"coldverify criteria" check', check[1])
        self.assertEqual((criteria, model), ([], None))
        self.assertEqual(criteria_shim.calls(self.criteria_log), [])


    def tree(self, commit):
        return subprocess.check_output(['git', '-C', str(self.repo), 'rev-parse', f'{commit}^{{tree}}'], text=True).strip()

    def host_body(self, claim=f'Sets the value to 1, proved by `{PROOF}`.'):
        return f'## Claim\n{claim}\n\n## Notes\nBuilder-Model: {criteria_shim.BUILDER}\n'

    def host(self, *flags, stdin=None, body=None, **env):
        pull = self.pull(self.host_body() if body is None else body)
        return subprocess.run([sys.executable, str(ROOT / 'coldverify'), '--host-receipt', '7', self.base, self.head, *flags],
                              cwd=self.repo, text=True, capture_output=True, input=stdin,
                              env={**self.env, 'FAKE_PULL': json.dumps(pull), **env})

    def host_pair(self, manifest, exits=None, **changes):
        rows = [(row['name'], kind) for kind in ('proof', 'suite') for row in json.loads(manifest)[kind]]
        exits = exits or {name: (1, 0) if kind == 'proof' else (0, 0) for name, kind in rows}
        digest = hashlib.sha256(manifest.encode()).hexdigest()

        def side(name, commit, tests, passed, **extra):
            return {'schema': 'coldbox.receipt/v1', 'id': name, 'mode': 'local', 'sha': commit, 'repo': 'o/r', 'host': 'build-host',
                    'exit': int(not passed), 'vm': {'name': name, 'destroyed': True},
                    'suite_observation': {'schema': 'coldbox.suite-observation/v1', 'result': 'PASS' if passed else 'FAIL',
                                          'commit': commit, 'tree': self.tree(commit),
                                          'suite_sha256': digest, 'tests_ran': len(tests), 'tests': tests, **extra}}
        pair = {'base': side('cbx-base', self.base, [{'name': name, 'group': kind, 'base_exit': exits[name][0]}
                                                     for name, kind in rows], not any(exits[name][0] for name, _ in rows)),
                'head': side('cbx-head', self.head, [{'name': name, 'group': kind, 'base_exit': exits[name][0],
                                                      'head_exit': exits[name][1]} for name, kind in rows],
                             not any(exits[name][1] for name, _ in rows),
                             base_receipt='cbx-base', base_commit=self.base, base_tree=self.tree(self.base))}
        for change in changes.values():
            change(pair)
        return json.dumps(pair)

    def host_check(self, stdin=None, body=None, **env):
        manifest = self.host('--manifest', body=body, **env)
        self.assertEqual(manifest.returncode, 0, manifest.stderr)
        done = self.host(stdin=self.host_pair(manifest.stdout) if stdin is None else stdin(manifest.stdout), body=body, **env)
        payload = json.loads(done.stdout)
        return done.returncode, payload, json.loads(payload['output']['text'])

    def required(self, payload, body=None):
        receipt = json.loads(payload['output']['text'])
        if not hasattr(self, 'receipt_key'):
            self.receipt_key = ReceiptKey(self.repo.parent)
        key = self.receipt_key
        target = signed.binding('o/r', 7, self.base, self.head, self.tree(self.head))
        envelope = key.envelope({**receipt, 'builder_identity': criteria_shim.BUILDER}, target)
        published = {**payload, 'name': signed.CHECK_NAME, 'output': {'text': envelope},
                     'app': {'id': signed.APP_ID, 'slug': 'coldbox'}, 'html_url': 'https://github.com/o/r/runs/9'}
        pull = {'number': 7, 'body': self.host_body() if body is None else body, 'baseRefOid': self.base, 'headRefOid': self.head}
        with mock.patch.dict(os.environ, {**self.env, 'COLD_VERIFY_ALLOWED_SIGNERS': str(key.allowed)}, clear=True), \
                mock.patch.object(verify_receipt, 'live_pull', return_value=pull), \
                mock.patch.object(verify_receipt, 'published_runs', return_value=[published]):
            return verify_receipt.require(self.repo)

    def assertRejected(self, payload):
        self.assertEqual(self.required(payload),
                         ('FAIL', f'no PASS receipt from the Coldbox App for tree {self.tree(self.head)}; '
                                  'rejected https://github.com/o/r/runs/9: conclusion failure, not success'))

    def test_an_npm_codex_shim_lets_the_sandbox_read_its_package_with_the_native_binary(self):
        package = self.repo.parent / 'npm/@openai/codex'
        (package / 'bin').mkdir(parents=True)
        (package / 'bin/codex.js').write_text('#!/usr/bin/env node\n')
        (package / 'bin/codex.js').chmod(0o755)
        (self.repo.parent / 'shim').mkdir()
        (self.repo.parent / 'shim/codex').symlink_to(package / 'bin/codex.js')
        calls = []
        with mock.patch.dict(os.environ, {'PATH': str(self.repo.parent / 'shim')}):
            profile = codex_sandbox.confined(self.repo, self.log, lambda argv, cwd: calls.append(argv))
        self.assertEqual(criteria_shim.filesystem(profile), {':minimal': 'read', str(package.resolve()): 'read',
                                                             str(self.repo): 'read', '/etc': 'none'})
        self.assertEqual(calls[0][:2], ['codex', 'sandbox'])

    def test_host_manifest_names_the_claimed_proof_and_its_module(self):
        done = self.host('--manifest')
        self.assertEqual(done.returncode, 0, done.stderr)
        blob = base64.b64encode(zlib.compress(VALUE_TEST.encode(), 9)).decode()
        digest = hashlib.sha256(VALUE_TEST.encode()).hexdigest()
        self.assertEqual(json.loads(done.stdout), {
            'base': self.base,
            'claim': {'sha256': hashlib.sha256(f'Sets the value to 1, proved by `{PROOF}`.'.encode()).hexdigest(),
                      'builders': [criteria_shim.BUILDER]},
            'proof': [{'name': PROOF, 'argv': ['python3', '-I', '-c', verify_receipt.HOST_CASE, 'tests/test_value.py',
                                               'Check.test_value', digest, blob]}],
            'suite': [{'name': 'tests/test_value.py',
                       'argv': ['python3', '-m', 'unittest', 'discover', '-s', 'tests', '-p', 'test_value.py', '-t', 'tests']}]})
        self.assertNoModelCall()

    def run_cases(self, commit, rows, prepare=None, after=None):
        with tempfile.TemporaryDirectory() as vm:
            archive = subprocess.run(['git', '-C', str(self.repo), 'archive', commit], capture_output=True, check=True).stdout
            subprocess.run(['tar', '-x', '-C', vm], input=archive, check=True)
            if prepare:
                prepare(Path(vm))
            codes = []
            for argv in rows:
                program = argv[3].replace(repr(verify_receipt.GUEST_REPRO), repr(str(ROOT / 'ci/verify_repro.py')))
                codes.append(subprocess.run([sys.executable, '-I', '-c', program.replace("'python3'", repr(sys.executable)),
                                             *argv[4:]], cwd=vm, capture_output=True, text=True, timeout=120).returncode)
            if after:
                after(Path(vm))
            return codes

    def test_a_proof_runs_the_head_test_file_on_base_and_tells_an_assertion_from_a_missing_name(self):
        tests = {'tests/test_value.py': 'import unittest\nimport value\n\n\nclass Check(unittest.TestCase):\n'
                                        '    def test_value(self):\n        self.assertEqual(value.VALUE, 1)\n\n'
                                        '    def test_new(self):\n        self.assertEqual(value.NEW, 2)\n\n'
                                        '    def test_old(self):\n        self.assertEqual(value.OLD, 3)\n\n\n'
                                        'class Setup(unittest.TestCase):\n    def setUp(self):\n        self.assertEqual(value.FLAG, 1)\n\n'
                                        '    def test_value(self):\n        self.assertEqual(value.OLD, 3)\n',
                 'test_value.py': 'import unittest\n\n\nclass Check(unittest.TestCase):\n'
                                  '    def test_value(self):\n        self.fail("the root file ran")\n'}
        self.base = self.commit('base', {'value.py': 'VALUE = 0\nOLD = 3\nFLAG = 0\n', 'test_value.py': tests['test_value.py']})
        self.head = self.commit('head', {'value.py': 'VALUE = 1\nNEW = 2\nOLD = 3\nFLAG = 1\n',
                                         'tests/test_value.py': tests['tests/test_value.py']})
        claim = ' '.join(f'`tests/test_value.py::{name}`' for name in ('Check.test_value', 'Check.test_new', 'Check.test_old',
                                                                        'Setup.test_value'))
        done = self.host('--manifest', body=self.host_body(claim))
        self.assertEqual(done.returncode, 0, done.stderr)
        proofs = {row['name'].split(':' ':')[-1].replace('Check.', ''): row['argv'] for row in json.loads(done.stdout)['proof']}
        self.assertEqual([bool(argv[-1]) for argv in proofs.values()], [True, False, False, False])
        exits = dict(zip(proofs, zip(self.run_cases(self.base, proofs.values()), self.run_cases(self.head, proofs.values()))))
        self.assertEqual(exits, {'test_value': (1, 0), 'test_new': (3, 0), 'test_old': (0, 0), 'Setup.test_value': (2, 0)})
        self.assertEqual(self.run_cases(self.base, [proofs['test_new']]), [2])

        def file_link(vm):
            (vm / 'tests').mkdir(exist_ok=True)
            (vm / 'tests/test_value.py').unlink(missing_ok=True)
            (vm / 'tests/test_value.py').symlink_to('../value.py')

        def folder_link(vm):
            (vm / 'elsewhere').mkdir()
            (vm / 'tests').rename(vm / 'elsewhere/tests')
            (vm / 'tests').symlink_to('elsewhere/tests')

        def base_code_kept(vm):
            self.assertEqual((vm / 'value.py').read_text(), 'VALUE = 0\nOLD = 3\nFLAG = 0\n')

        def folder_at_path(vm):
            (vm / 'tests/test_value.py').unlink(missing_ok=True)
            (vm / 'tests/test_value.py').mkdir(parents=True)

        self.assertEqual(self.run_cases(self.base, [proofs['test_value']], file_link, base_code_kept), [1])
        self.assertEqual(self.run_cases(self.base, [proofs['test_value']], folder_link), [2])
        self.assertEqual(self.run_cases(self.base, [proofs['test_value']], folder_at_path), [2])

    def test_a_proof_file_is_carried_once_and_a_manifest_over_the_caller_limit_is_incomplete(self):
        names = [f'test_case_{index}' for index in range(20)]
        source = 'import unittest\n\n\nclass Check(unittest.TestCase):\n' + ''.join(
            f'    def {name}(self):\n        self.assertTrue({index!r} * 400)\n' for index, name in enumerate(names))
        self.head = self.commit('many', {'tests/test_value.py': source})
        claim = ' '.join(f'`tests/test_value.py::Check.{name}`' for name in names)
        done = self.host('--manifest', body=self.host_body(claim))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([bool(row['argv'][-1]) for row in json.loads(done.stdout)['proof']], [True] + [False] * 19)
        self.head = self.commit('large', {'tests/test_value.py': VALUE_TEST + ''.join(f'# {os.urandom(32).hex()}\n' for _ in range(2000))})
        done = self.host('--manifest')
        payload = json.loads(done.stdout)
        self.assertEqual((done.returncode, payload['conclusion']), (2, 'failure'))
        self.assertIn('over the 65535-byte limit', json.loads(payload['output']['text'])['checks']['repro'][1])
        self.assertNoModelCall()

    def test_a_suite_row_that_finds_no_tests_is_not_a_pass(self):
        suite = json.loads(self.host('--manifest').stdout)['suite'][0]['argv']
        with tempfile.TemporaryDirectory() as vm:
            (Path(vm) / 'tests').mkdir()
            done = subprocess.run([sys.executable, *suite[1:]], cwd=vm, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 5, done.stderr)
        code, _, receipt = self.host_check(stdin=lambda manifest: self.host_pair(manifest, {PROOF: (1, 0), 'tests/test_value.py': (5, 5)}))
        self.assertEqual((code, receipt['checks']['tests'][0]), (2, 'INCOMPLETE'))

    def test_a_claim_without_a_named_proof_gives_an_incomplete_check_and_no_manifest(self):
        done = self.host('--manifest', body=self.host_body('Sets the value to 1, see `../x.py::A.b` and `value.py`.'))
        self.assertEqual(done.returncode, 2)
        payload = json.loads(done.stdout)
        self.assertEqual((payload['name'], payload['conclusion'], payload['head_sha']), ('coldverify receipt', 'failure', self.head))
        self.assertIn('names no proof test', json.loads(payload['output']['text'])['checks']['repro'][1])

    def test_host_manifest_rejects_missing_or_malformed_claim_before_carrying_current_claim(self):
        claim = f'Restores the value, proved by `{PROOF}`.'
        builders = '\n\n## Notes\nBuilder-Model: ZETA\nBuilder-Model: Alpha\nBuilder-Model: zeta\n'
        for heading in ('## Summary', '### Claim'):
            with self.subTest(heading=heading):
                done = self.host('--manifest', body=f'{heading}\n{claim}{builders}')
                self.assertEqual(done.returncode, 2, done.stderr)
                payload = json.loads(done.stdout)
                self.assertNotIn('claim', payload)
                self.assertEqual(json.loads(payload['output']['text'])['checks']['claim'][0], 'INCOMPLETE')
        done = self.host('--manifest', body=f'## Claim\n  {claim}  {builders}')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout).get('claim'), {
            'sha256': hashlib.sha256(claim.encode()).hexdigest(), 'builders': ['alpha', 'zeta']})
        self.assertNoModelCall()

    def test_host_manifest_rejects_a_claim_with_invalid_utf8(self):
        done = self.host('--manifest', body=self.host_body(f'Proved by `{PROOF}`. \ud800'))
        self.assertEqual(done.returncode, 2, done.stderr)
        payload = json.loads(done.stdout)
        self.assertNotIn('claim', payload)
        receipt = json.loads(payload['output']['text'])
        self.assertEqual(receipt['result'], 'INCOMPLETE')
        self.assertIn('not valid UTF-8', receipt['checks']['repro'][1])
        self.assertNoModelCall()

    def test_host_manifest_omits_the_binding_when_only_it_exceeds_the_caller_limit(self):
        original = self.host('--manifest')
        self.assertEqual(original.returncode, 0, original.stderr)
        manifest = json.loads(original.stdout)
        del manifest['claim']
        original_bytes = json.dumps(manifest, indent=2) + '\n'
        extra = verify_receipt.CHECK_TEXT_LIMIT - len(original.stdout.encode()) + 1
        builder = criteria_shim.BUILDER + 'b' * extra
        done = self.host('--manifest', body=self.host_body().replace(criteria_shim.BUILDER, builder))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, original_bytes)
        self.assertNoModelCall()

    def test_host_receipt_from_coldbox_observations_is_a_check_that_require_accepts(self):
        code, payload, receipt = self.host_check()
        self.assertEqual(code, 0, receipt['reason'])
        self.assertEqual(receipt['run']['tests_ran'], 1)
        self.assertEqual((payload['conclusion'], payload['status'], payload['head_sha'], payload['external_id']),
                         ('success', 'completed', self.head, self.tree(self.head)))
        self.assertEqual(receipt['repro']['tests'], [{'name': PROOF, 'kind': 'proof', 'base_exit': 1, 'head_exit': 0}])
        self.assertEqual(schema_errors(receipt), [])
        self.assertEqual([step['step'] for step in receipt['procedure']],
                         [f'base VM cbx-base: {PROOF}', 'base VM cbx-base: tests/test_value.py',
                          f'head VM cbx-head: {PROOF}', 'head VM cbx-head: tests/test_value.py'])
        self.assertEqual(receipt['criteria_verifier']['model'], 'gpt-6.1-terra')
        self.assertEqual(self.required(payload)[0], 'PASS')

    def test_signed_host_command_authenticates_paired_observations_for_the_current_repo(self):
        key = ReceiptKey(self.repo.parent)
        manifest = self.host('--manifest')
        self.assertEqual(manifest.returncode, 0, manifest.stderr)
        flags = ('--sign-key', str(key.key), '--signer', key.signer)
        pair = self.host_pair(manifest.stdout)
        signed_run = self.host(*flags, stdin=pair)
        self.assertEqual(signed_run.returncode, 0, signed_run.stderr)
        target = signed.binding('o/r', 7, self.base, self.head, self.tree(self.head))
        evidence = signed.verify(signed_run.stdout, target, key.allowed, self.repo)
        self.assertEqual((evidence['result'], evidence['builder_identity']), ('PASS', criteria_shim.BUILDER))
        self.assertNotIn(str(key.key), signed_run.stdout + signed_run.stderr)
        self.assertNotIn(str(key.key), manifest.stdout)

        for untrusted in ('{"result":"PASS"}', pair.replace('"repo": "o/r"', '"repo": "other/repo"')):
            with self.subTest(evidence=untrusted[:40]):
                rejected = self.host(*flags, stdin=untrusted)
                self.assertEqual((rejected.returncode, rejected.stdout), (2, ''))
                self.assertIn('bound pair of Coldbox host observations', rejected.stderr)

    def test_guest_report_cannot_override_the_host_observed_verdict(self):
        key = ReceiptKey(self.repo.parent)
        manifest = self.host('--manifest')
        self.assertEqual(manifest.returncode, 0, manifest.stderr)
        observations = json.loads(self.host_pair(manifest.stdout, {PROOF: (1, 1), 'tests/test_value.py': (0, 0)}))
        observations['repro'] = {'result': 'PASS', 'tests': [{'name': PROOF, 'kind': 'proof',
                                                               'base_exit': 1, 'head_exit': 0}]}
        result = self.host('--sign-key', str(key.key), '--signer', key.signer, stdin=json.dumps(observations))
        self.assertEqual(result.returncode, 1, result.stderr)
        target = signed.binding('o/r', 7, self.base, self.head, self.tree(self.head))
        evidence = signed.verify(result.stdout, target, key.allowed, self.repo)
        self.assertEqual((evidence['result'], evidence['repro']['tests'][0]['head_exit']), ('FAIL', 1))

    def test_an_unrelated_test_that_goes_one_to_zero_is_incomplete(self):
        code, payload, receipt = self.host_check(SHIM_CRITERIA='[["unrelated criterion", "unrelated_test"]]')
        self.assertEqual((code, payload['conclusion'], receipt['result']), (2, 'failure', 'INCOMPLETE'))
        self.assertEqual(receipt['checks']['repro'][0], 'PASS')
        self.assertEqual(receipt['checks']['criteria'], ['INCOMPLETE', 'acceptance criteria no proof test covers: C1 (unrelated criterion)'])
        self.assertRejected(payload)

    def test_high_risk_host_refuses_approval_without_a_denied_observation(self):
        self.base = self.commit('policy', {'.fleet/risk.json': '{"high": ["value.py"]}'})
        self.head = self.commit('high risk', {'value.py': 'VALUE = 2\n'})
        approved = json.dumps({'approved': True, 'reason': 'reviewed', 'allowed': PROOF, 'denied': ''})
        code, payload, receipt = self.host_check(SHIM_SIGN_OFF=approved)
        self.assertEqual((code, payload['conclusion'], receipt['result']), (2, 'failure', 'INCOMPLETE'))
        self.assertIn('denied', receipt['checks']['risk'][1])
        self.assertRejected(payload)

    def test_a_high_risk_change_without_sign_off_is_never_pass(self):
        self.risk_change()
        body = self.host_body(RISK_CLAIM)
        refused = json.dumps({'approved': False, 'reason': 'the diff is unsafe'})
        code, payload, receipt = self.host_check(body=body, SHIM_SIGN_OFF=refused)
        self.assertEqual((code, receipt['checks']['criteria'][0], receipt['checks']['risk'][0]), (2, 'PASS', 'INCOMPLETE'))
        self.assertRejected(payload)

    def test_high_risk_host_retains_allowed_and_denied_observations(self):
        self.risk_change()
        body = self.host_body(RISK_CLAIM)
        code, payload, receipt = self.host_check(body=body, SHIM_SIGN_OFF=json.dumps(APPROVAL))
        self.assertEqual((code, receipt['risk']['signoff']['head']), (0, self.head))
        self.assertEqual(self.required(payload, body)[0], 'PASS')
        self.assertEqual(schema_errors(receipt), [])
        self.assertEqual((receipt['risk']['signoff'].get('allowed'), receipt['risk']['signoff'].get('denied')), (ALLOWED, DENIED))
        prompt = criteria_shim.calls(self.criteria_log)[-1]['prompt']
        self.assertIn('PROOF_TESTS_JSON: ' + json.dumps([ALLOWED, DENIED]), prompt)

    def test_high_risk_approval_must_identify_two_distinct_observed_proofs(self):
        self.risk_change()
        body = self.host_body(RISK_CLAIM)
        for denied in (None, ALLOWED, 'unobserved', 'tests/test_access.py'):
            with self.subTest(denied=denied):
                code, _, receipt = self.host_check(body=body, SHIM_SIGN_OFF=json.dumps({**APPROVAL, 'denied': denied}))
                self.assertEqual((code, receipt['result'], receipt['checks']['risk'][0]), (2, 'INCOMPLETE', 'INCOMPLETE'))

    def test_signoff_needs_the_proof_source_that_ran_in_the_guest(self):
        self.risk_change()
        self.head = self.commit('hide the test source', {'.gitattributes': 'tests/test_access.py export-ignore\n'})
        code, _, receipt = self.host_check(body=self.host_body(RISK_CLAIM), SHIM_SIGN_OFF=json.dumps(APPROVAL))
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'))
        self.assertIn('head snapshot lacks the observed proof file bytes', receipt['checks']['risk'][1])

    def test_a_receipt_too_large_for_the_check_run_text_is_never_success(self):
        body = self.host_body(f'Sets the value to 1, proved by `{PROOF}`. ' + 'x' * verify_receipt.CHECK_TEXT_LIMIT)
        manifest = self.host('--manifest', body=body)
        self.assertEqual(manifest.returncode, 0, manifest.stderr)
        done = self.host(stdin=self.host_pair(manifest.stdout), body=body)
        payload = json.loads(done.stdout)
        receipt = json.loads(payload['output']['text'])
        self.assertEqual((done.returncode, payload['conclusion'], receipt['result']), (2, 'failure', 'INCOMPLETE'))
        self.assertEqual(receipt['checks']['receipt'], ['INCOMPLETE', 'the receipt is over the 65535-character check run text'])
        self.assertEqual(schema_errors(receipt), [])
        self.assertLessEqual(len(payload['output']['text']), verify_receipt.CHECK_TEXT_LIMIT)
        criteria = json.dumps([[f'{index} ' + '\U0001f600' * 495, f'test_{index}'] for index in range(40)], ensure_ascii=False)
        code, payload, receipt = self.host_check(SHIM_CRITERIA=criteria)
        self.assertEqual((code, receipt['checks']['receipt'][0], schema_errors(receipt)), (2, 'INCOMPLETE', []))
        self.assertLessEqual(len(payload['output']['text']), verify_receipt.CHECK_TEXT_LIMIT)

    def test_a_suite_row_imports_a_test_package_from_its_top_folder(self):
        self.head = self.commit('package', {'tests/__init__.py': '', 'tests/helper.py': 'VALUE = 1\n',
                                            'tests/test_value.py': VALUE_TEST.replace('import unittest\n',
                                                                                      'import unittest\nfrom .helper import VALUE\n')})
        suite = json.loads(self.host('--manifest').stdout)['suite'][0]['argv']
        self.assertEqual(suite[-2:], ['-t', '.'])
        self.assertEqual(self.run_cases(self.head, [['python3', '-I', '-c', 'import runpy; runpy.run_module("unittest", run_name="__main__")',
                                                     *suite[3:]]]), [0])

    def test_host_receipts_that_do_not_bind_to_the_manifest_and_revisions_are_incomplete_without_a_model_call(self):
        self.assertEqual(self.host('--manifest').returncode, 0)
        def edit(path, value):
            def change(pair):
                *keys, last = path
                target = pair
                for key in keys:
                    target = target[key]
                target[last] = value
            return change
        cases = {
            'the head host receipt is not a destroyed Coldbox VM run': edit(('head', 'vm', 'destroyed'), False),
            'the base host receipt is not a destroyed Coldbox VM run': edit(('base', 'sha'), self.head),
            'does not name the separate base host receipt': edit(('head', 'suite_observation', 'base_receipt'), 'cbx-other'),
            'disagree on the base exit': edit(('head', 'suite_observation', 'tests', 0, 'base_exit'), 0),
            'does not list exactly the manifest tests': edit(('head', 'suite_observation', 'tests', 1, 'group'), 'proof'),
            'the head host receipt result does not match its test exits': edit(('head', 'suite_observation', 'result'), 'INCOMPLETE'),
            'the base host receipt result does not match its test exits': edit(('base', 'exit'), 125),
            'not JSON': None,
        }
        for reason, change in cases.items():
            with self.subTest(reason):
                stdin = (lambda manifest: 'not json') if change is None else (lambda manifest: self.host_pair(manifest, edit=change))
                code, _, receipt = self.host_check(stdin=stdin)
                self.assertEqual((code, receipt['checks']['repro'][0]), (2, 'INCOMPLETE'))
                self.assertIn(reason, receipt['checks']['repro'][1])
                self.assertEqual(schema_errors(receipt), [])
        self.assertNoModelCall()
        manifest = self.host('--manifest').stdout
        changed = self.host(stdin=self.host_pair(manifest), body=self.host_body(f'Sets the value to 1 via `{PROOF}` and `tests/test_value.py::Check.test_other`.'))
        self.assertIn('is not a destroyed Coldbox VM run of this manifest', json.loads(json.loads(changed.stdout)['output']['text'])['reason'])
        moved = self.host(stdin=self.host_pair(manifest), FAKE_PULL=json.dumps({**self.pull(self.host_body()), 'head': {'sha': self.base}}))
        self.assertIn('not the job inputs', json.loads(json.loads(moved.stdout)['output']['text'])['reason'])
        self.assertNoModelCall()

    def test_a_proof_failing_on_head_fails_and_a_proof_passing_on_base_is_incomplete(self):
        suite = 'tests/test_value.py'
        code, _, receipt = self.host_check(stdin=lambda manifest: self.host_pair(manifest, {PROOF: (1, 1), suite: (0, 0)}))
        self.assertEqual((code, receipt['checks']['repro']), (1, ['FAIL', f'proof tests failed on head: {PROOF}']))
        for base_exit in (0, 2, 3):
            with self.subTest(base_exit=base_exit):
                code, payload, receipt = self.host_check(
                    stdin=lambda manifest: self.host_pair(manifest, {PROOF: (base_exit, 0), suite: (0, 0)}))
                self.assertEqual((code, receipt['checks']['repro']),
                                 (2, ['INCOMPLETE', f'proof tests did not fail on base: {PROOF} exited {base_exit}']))
                self.assertRejected(payload)
        code, _, receipt = self.host_check(stdin=lambda manifest: self.host_pair(manifest, {PROOF: (1, 0), suite: (0, 137)}))
        self.assertEqual((code, receipt['checks']['tests'][0], receipt['run']['result']), (2, 'INCOMPLETE', 'INCOMPLETE'))

    def typed_body(self, claim_type, claim=f'Sets the value to 1, proved by `{PROOF}`.'):
        return self.host_body(claim) + f'Claim-Type: {claim_type}\n'

    def test_a_feature_proof_may_be_missing_on_base_only_for_names_the_change_adds(self):
        source = ('import unittest\nimport value\n\n\nclass Check(unittest.TestCase):\n'
                  '    def test_new(self):\n        self.assertEqual(value.NEW, 2)\n\n'
                  '    def test_value(self):\n        self.assertEqual(value.VALUE, 1)\n\n'
                  '    def test_fixture(self):\n        from tests import fixture_values\n        self.assertEqual(fixture_values.NEW, 2)\n\n'
                  '    def test_crash(self):\n        self.assertEqual(1 // (value.VALUE - 0), 1)\n')
        self.head = self.commit('feature', {'value.py': 'VALUE = 1\nNEW = 2\n', 'tests/__init__.py': '',
                                            'tests/fixture_values.py': 'NEW = 2\n', 'tests/test_value.py': source})
        names = ('Check.test_new', 'Check.test_value', 'Check.test_fixture', 'Check.test_crash')
        body = self.typed_body('feature', 'Adds NEW, proved by ' + ' '.join(f'`tests/test_value.py::{name}`' for name in names))
        done = self.host('--manifest', body=body)
        self.assertEqual(done.returncode, 0, done.stderr)
        manifest = json.loads(done.stdout)
        self.assertEqual(manifest['claim']['type'], 'feature')
        argvs = [row['argv'] for row in manifest['proof']]
        self.assertTrue(all(argv[3] == verify_receipt.HOST_FEATURE_CASE for argv in argvs))
        self.assertEqual(json.loads(argvs[0][-1]), ['value.NEW'])
        self.assertEqual(list(zip(self.run_cases(self.base, argvs), self.run_cases(self.head, argvs))),
                         [(3, 0), (1, 0), (2, 0), (2, 0)])
        legacy = [[*argv[:3], verify_receipt.HOST_CASE, *argv[4:-1]] for argv in argvs]
        self.assertEqual(self.run_cases(self.base, legacy), [3, 1, 3, 2])

    def test_a_feature_claim_passes_on_host_observed_absence_and_head_acceptance(self):
        self.head = self.commit('feature', {'value.py': 'VALUE = 1\nNEW = 2\n', 'tests/test_value.py': (
            'import unittest\nimport value\n\n\nclass Check(unittest.TestCase):\n'
            '    def test_value(self):\n        self.assertEqual(value.NEW, 2)\n')})
        body = self.typed_body('feature', f'Adds NEW, proved by `{PROOF}`.')
        suite = 'tests/test_value.py'
        argvs = [row['argv'] for row in json.loads(self.host('--manifest', body=body).stdout)['proof']]
        observed = list(zip(self.run_cases(self.base, argvs), self.run_cases(self.head, argvs)))
        self.assertEqual(observed, [(3, 0)])
        code, payload, receipt = self.host_check(stdin=lambda manifest: self.host_pair(manifest, {PROOF: observed[0], suite: (0, 0)}),
                                                 body=body)
        self.assertEqual(code, 0, receipt['reason'])
        self.assertEqual(receipt['repro']['tests'], [{'name': PROOF, 'kind': 'missing-on-base', 'base_exit': 3, 'head_exit': 0}])
        self.assertEqual(receipt['repro']['claim_type'], 'feature')
        self.assertIn('1 proof tests were missing on base only names the change adds in VM cbx-base', receipt['checks']['repro'][1])
        self.assertEqual(schema_errors(receipt), [])
        self.assertEqual(self.required(payload, body)[0], 'PASS')
        self.assertIn('issued for a feature claim, but PR #7 now claims bugfix', self.required(payload)[1])
        for base_exit in (0, 1, 2):
            with self.subTest(base_exit=base_exit):
                code, payload, receipt = self.host_check(
                    stdin=lambda manifest: self.host_pair(manifest, {PROOF: (base_exit, 0), suite: (0, 0)}), body=body)
                self.assertEqual((code, receipt['checks']['repro']), (2, [
                    'INCOMPLETE', f'proof tests were not missing on base only names the change adds: {PROOF} exited {base_exit}']))
                self.assertEqual(receipt['repro']['tests'][0]['kind'], 'unproven')
                self.assertRejected(payload)
        code, _, receipt = self.host_check(stdin=lambda manifest: self.host_pair(manifest, {PROOF: (3, 1), suite: (0, 0)}), body=body)
        self.assertEqual((code, receipt['checks']['repro']), (1, ['FAIL', f'proof tests failed on head: {PROOF}']))

    def test_a_refactor_claim_needs_an_invariant_that_passes_on_base_and_head(self):
        body = self.typed_body('refactor', f'Keeps the value behavior, proved by `{PROOF}`.')
        suite = 'tests/test_value.py'
        code, payload, receipt = self.host_check(stdin=lambda manifest: self.host_pair(manifest, {PROOF: (0, 0), suite: (0, 0)}),
                                                 body=body)
        self.assertEqual(code, 0, receipt['reason'])
        self.assertEqual(receipt['repro']['tests'], [{'name': PROOF, 'kind': 'acceptance', 'base_exit': 0, 'head_exit': 0}])
        self.assertEqual(receipt['checks']['repro'],
                         ['PASS', '1 invariant tests passed on base in VM cbx-base and on head in VM cbx-head'])
        self.assertEqual(receipt['checks']['criteria'][0], 'PASS')
        self.assertEqual(schema_errors(receipt), [])
        self.assertEqual(self.required(payload, body)[0], 'PASS')
        code, payload, receipt = self.host_check(stdin=lambda manifest: self.host_pair(manifest, {PROOF: (1, 0), suite: (0, 0)}),
                                                 body=body)
        self.assertEqual((code, receipt['checks']['repro']), (2, ['INCOMPLETE', f'invariant tests did not pass on base: {PROOF} exited 1']))
        self.assertRejected(payload)
        code, _, receipt = self.host_check(stdin=lambda manifest: self.host_pair(manifest, {PROOF: (0, 1), suite: (0, 0)}), body=body)
        self.assertEqual((code, receipt['checks']['repro']), (1, ['FAIL', f'invariant tests failed on head: {PROOF}']))
        self.assertEqual(receipt['repro']['tests'][0]['kind'], 'regression')

    def test_an_explicit_bugfix_claim_keeps_the_one_to_zero_rule(self):
        body = self.typed_body('bugfix')
        manifest = json.loads(self.host('--manifest', body=body).stdout)
        self.assertEqual((manifest['claim']['type'], manifest['proof'][0]['argv'][3]), ('bugfix', verify_receipt.HOST_CASE))
        code, payload, receipt = self.host_check(body=body)
        self.assertEqual((code, receipt['repro']['claim_type'], receipt['repro']['tests'][0]['kind']), (0, 'bugfix', 'proof'))
        self.assertEqual(self.required(payload, body)[0], 'PASS')
        code, _, receipt = self.host_check(
            stdin=lambda manifest: self.host_pair(manifest, {PROOF: (3, 0), 'tests/test_value.py': (0, 0)}), body=body)
        self.assertEqual((code, receipt['checks']['repro']), (2, ['INCOMPLETE', f'proof tests did not fail on base: {PROOF} exited 3']))

    def test_host_flow_observes_output_on_both_revisions(self):
        path = '.fleet/flows/read-value'
        for name, source in {path: '#!/bin/sh\ncat value\ngrep -qx 1 value\n',
                             '.fleet/verify.sh': '#!/bin/sh\ntest -s value\n'}.items():
            file = self.repo / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source)
            file.chmod(0o755)
        self.base = self.commit('baseline', {'value': '0\n'})
        self.head = self.commit('enable', {'value': '1\n'})
        for mode, outputs, expected in [('bugfix', '["0","1"]', (1, 0)),
                                         ('feature', '["0","1"]', (1, 0)),
                                         ('refactor', '["1","1"]', (0, 0))]:
            if mode == 'refactor':
                self.base, self.head = self.head, self.commit('refactor', {'other': 'unchanged result'})
            body = self.typed_body(mode, f'Reads the value.\nFlow: {path} {outputs}')
            done = self.host('--manifest', body=body)
            self.assertEqual(done.returncode, 0, done.stdout)
            argv = json.loads(done.stdout)['proof'][0]['argv']
            pair = tuple(self.run_cases(commit, [argv])[0] for commit in (self.base, self.head))
            self.assertEqual(pair, expected)
            code, payload, receipt = self.host_check(body=body, SHIM_CRITERIA=json.dumps([['reads value', path]]),
                stdin=lambda manifest: self.host_pair(manifest, {path: pair, '.fleet/verify.sh': (0, 0)}))
            self.assertEqual(code, 0, receipt['reason'])
            row, = receipt['repro']['tests']
            self.assertEqual([row['base_output'], row['head_output']], json.loads(outputs))
            self.assertEqual(self.required(payload, body)[0], 'PASS')
            self.assertEqual(schema_errors(receipt), [])
            self.assertEqual(self.run_cases(self.head, [argv], lambda vm: (vm / 'value').write_text('')), [2])
            code, _, receipt = self.host_check(body=body,
                stdin=lambda manifest: self.host_pair(manifest, {path: (2, 0), '.fleet/verify.sh': (0, 0)}))
            self.assertEqual((code, receipt['checks']['repro'][0]), (2, 'INCOMPLETE'))
            self.assertNotIn('base_output', receipt['repro']['tests'][0])

    def test_a_passing_python_proof_cannot_hide_missing_flow_evidence(self):
        path = '.fleet/flows/measure'
        file = self.repo / path
        file.parent.mkdir(parents=True)
        file.write_text('#!/bin/sh\nwc -l < value.py\n')
        file.chmod(0o755)
        self.head = self.commit('measurement', {})
        for declaration in (f'{path} ["","1"]', f'{path} ["1","1"]', f'{path} [1,2]',
                            '.fleet/flows/missing ["0","1"]'):
            with self.subTest(declaration=declaration):
                body = self.typed_body('feature', f'Adds a command. `{PROOF}`\nFlow: {declaration}')
                done = self.host('--manifest', body=body)
                self.assertEqual(done.returncode, 2)
                self.assertEqual(json.loads(json.loads(done.stdout)['output']['text'])['result'], 'INCOMPLETE')
        body = self.typed_body('feature', f'Adds a command. `{PROOF}`\nFlow: {path} ["0","1"]')
        for exits in [(0, 0), (3, 0), (1, 2)]:
            with self.subTest(exits=exits):
                code, payload, receipt = self.host_check(body=body, stdin=lambda manifest: self.host_pair(
                    manifest, {PROOF: (3, 0), 'tests/test_value.py': (0, 0), path: exits}))
                self.assertEqual((code, receipt['checks']['repro'][0]), (2, 'INCOMPLETE'))
                self.assertRejected(payload)
        done = self.host('--manifest', body=self.typed_body('feature', f'Flow: {path} ["0","1"]'))
        self.assertEqual(done.returncode, 2)
        self.assertIn('regression suite', json.loads(json.loads(done.stdout)['output']['text'])['reason'])

    def test_a_typed_manifest_never_drops_its_claim_binding_to_fit(self):
        claim = f'Sets the value to 1, proved by `{PROOF}`.'
        with mock.patch.dict(os.environ, self.env, clear=True):
            for claim_type in (None, 'bugfix', 'refactor'):
                bound = verify_receipt.host_manifest(self.repo, self.base, self.head, claim, [criteria_shim.BUILDER], claim_type)
                with self.subTest(claim_type=claim_type), \
                        mock.patch.object(verify_receipt, 'CHECK_TEXT_LIMIT', len(bound.encode()) - 1):
                    if claim_type is None:
                        self.assertNotIn('claim', json.loads(verify_receipt.host_manifest(
                            self.repo, self.base, self.head, claim, [criteria_shim.BUILDER])))
                        continue
                    with self.assertRaisesRegex(verify_receipt.HostInputs, f'bound to the {claim_type} claim is over'):
                        verify_receipt.host_manifest(self.repo, self.base, self.head, claim, [criteria_shim.BUILDER], claim_type)

    def test_a_repeated_unknown_docs_or_changed_claim_type_is_incomplete_without_a_model_call(self):
        cases = {'more than one "Claim-Type:" line': self.typed_body('bugfix') + 'Claim-Type: feature\n',
                 '"Claim-Type: Feature" must be "Claim-Type: " and one of bugfix, feature, refactor, docs': self.typed_body('Feature'),
                 '"Claim-Type: bug fix" must be': self.typed_body('bug fix'),
                 '"Claim-Type feature" must be': self.host_body() + 'Claim-Type feature\n',
                 'description has more than one "Claim-Type:" line': self.typed_body('feature') + 'Claim-Type feature\n',
                 'a docs claim has no code proof for the host receipt': self.typed_body('docs')}
        for reason, body in cases.items():
            with self.subTest(reason):
                done = self.host('--manifest', body=body)
                payload = json.loads(done.stdout)
                receipt = json.loads(payload['output']['text'])
                self.assertEqual((done.returncode, payload['conclusion'], receipt['checks']['repro'][0]), (2, 'failure', 'INCOMPLETE'))
                self.assertIn(reason, receipt['checks']['repro'][1])
                self.assertEqual(schema_errors(receipt), [])
        manifest = self.host('--manifest', body=self.typed_body('feature')).stdout
        changed = self.host(stdin=self.host_pair(manifest, {PROOF: (3, 0), 'tests/test_value.py': (0, 0)}))
        self.assertIn('is not a destroyed Coldbox VM run of this manifest', json.loads(json.loads(changed.stdout)['output']['text'])['reason'])
        self.assertNoModelCall()

    def owner_record(self, entries, folder=None):
        folder = folder or Path(self.env['HOME']) / '.config'
        (folder / 'coldverify').mkdir(parents=True, exist_ok=True)
        (folder / 'coldverify/owner-exceptions.json').write_text(entries if isinstance(entries, str) else json.dumps(entries))
        return {'XDG_CONFIG_HOME': str(folder)}

    def test_an_owner_exception_is_logged_for_its_exact_head_and_never_makes_a_pass(self):
        entry = {'repository': 'O/R', 'pull_request': 7, 'head': self.head, 'reason': 'synthetic owner exception'}
        env = self.owner_record([entry], Path(self.env['HOME']) / 'owner')
        done = self.host(stdin=self.host_pair(self.host('--manifest').stdout), **env)
        code, payload = done.returncode, json.loads(done.stdout)
        receipt = json.loads(payload['output']['text'])
        self.assertEqual((code, payload['conclusion'], receipt['result']), (2, 'failure', 'INCOMPLETE'))
        self.assertEqual(receipt['checks']['owner_exception'], [
            'INCOMPLETE', f'owner exception for PR #7 at exact head {self.head} is logged and never makes this receipt PASS: '
                          'synthetic owner exception'])
        self.assertEqual(receipt['checks']['repro'][0], 'PASS')
        self.assertEqual(schema_errors(receipt), [])
        self.assertRejected(payload)
        manifest = self.host('--manifest', **env)
        receipt = json.loads(json.loads(manifest.stdout)['output']['text'])
        self.assertEqual((manifest.returncode, receipt['result'], receipt['checks']['owner_exception'][0]), (2, 'INCOMPLETE', 'INCOMPLETE'))
        self.assertIn('no manifest is issued', receipt['checks']['repro'][1])
        self.head = self.commit('next', {'NOTES.txt': 'next\n'})
        code, payload, receipt = self.host_check(**env)
        self.assertEqual(code, 0, receipt['reason'])
        self.assertNotIn('owner_exception', receipt['checks'])
        for other in ({**entry, 'pull_request': 8, 'head': self.head}, {**entry, 'repository': 'o/other', 'head': self.head}):
            with self.subTest(other=other):
                code, _, receipt = self.host_check(**self.owner_record([other]))
                self.assertEqual((code, 'owner_exception' in receipt['checks']), (0, False))

    def test_a_pr_body_cannot_claim_an_owner_exception(self):
        body = self.host_body() + f'Owner-Exception: {self.head}\n'
        code, _, receipt = self.host_check(body=body)
        self.assertEqual(code, 0, receipt['reason'])
        self.assertNotIn('owner_exception', receipt['checks'])

    def test_an_owner_exception_record_the_change_can_write_or_that_is_malformed_fails_closed(self):
        entry = {'repository': 'o/r', 'pull_request': 7, 'head': self.head, 'reason': 'synthetic'}
        cases = {'is inside the checkout the change controls': self.owner_record([entry], self.repo / '.config'),
                 'is malformed': self.owner_record([{**entry, 'pull_request': True}], Path(self.env['HOME']) / 'bool'),
                 'is malformed; each entry': self.owner_record([{**entry, 'extra': 1}], Path(self.env['HOME']) / 'extra'),
                 'could not read the owner exception record: JSONDecodeError': self.owner_record('[', Path(self.env['HOME']) / 'bad')}
        link = Path(self.env['HOME']) / 'linked/coldverify'
        link.parent.mkdir()
        link.symlink_to(self.repo / '.config/coldverify')
        cases['inside the checkout'] = {'XDG_CONFIG_HOME': str(link.parent)}
        (self.repo / '.cfg').mkdir()
        (self.repo / '.cfg/coldverify').symlink_to(Path(self.env['HOME']) / 'nowhere')
        cases['record is inside the checkout'] = {'XDG_CONFIG_HOME': str(self.repo / '.cfg')}
        outside = Path(self.env['HOME']) / 'real'
        self.owner_record([entry], outside)
        (self.repo / '.hop').mkdir()
        (self.repo / '.hop/coldverify').symlink_to(outside / 'coldverify')
        (Path(self.env['HOME']) / 'through').symlink_to(self.repo / '.hop')
        cases['record is inside the checkout the change'] = {'XDG_CONFIG_HOME': str(Path(self.env['HOME']) / 'through')}
        self.owner_record([entry], self.repo / '.dot/cfg')
        (self.repo / '.dot/inner').mkdir()
        (Path(self.env['HOME']) / 'dotlink').symlink_to(self.repo / '.dot/inner')
        cases['the owner exception record is inside the checkout'] = {
            'XDG_CONFIG_HOME': f"{self.env['HOME']}/dotlink/../cfg"}
        duplicate = json.dumps([entry])[:-2] + ', "head": "' + '0' * 40 + '"}]'
        cases['could not read the owner exception record: ValueError'] = self.owner_record(duplicate, Path(self.env['HOME']) / 'dup')
        for reason, env in cases.items():
            with self.subTest(reason):
                for done in (self.host('--manifest', **env), self.host(stdin=self.host_pair(self.host('--manifest').stdout), **env)):
                    receipt = json.loads(json.loads(done.stdout)['output']['text'])
                    self.assertEqual((done.returncode, receipt['checks']['owner_exception'][0]), (2, 'INCOMPLETE'))
                    self.assertIn(reason, receipt['checks']['owner_exception'][1])
                    self.assertEqual(schema_errors(receipt), [])

    def test_host_receipt_is_refused_in_ci_and_in_a_guest(self):
        done = self.host('--manifest', GITHUB_ACTIONS='true')
        self.assertEqual((done.returncode, done.stdout), (3, ''))
        with mock.patch.dict(os.environ, {**self.env, 'FAKE_PULL': json.dumps(self.pull(self.host_body()))}, clear=True), \
                mock.patch.object(verify_receipt, 'coldbox_guest', return_value='runner-a'), \
                contextlib.redirect_stdout(io.StringIO()) as printed, contextlib.redirect_stderr(io.StringIO()):
            code = verify_receipt.host_receipt(self.repo, 7, self.base, self.head, {'version': '0', 'commit': None})
        self.assertEqual((code, printed.getvalue()), (3, ''))

    def test_public_export_keeps_only_the_host_receipt_wrapper_from_ops(self):
        excludes = set(json.loads((ROOT / 'release-check.json').read_text())['exclude'])
        self.assertNotIn('ops/', excludes)
        shipped = {path.name for path in (ROOT / 'ops').iterdir()
                   if path.is_file() and path.relative_to(ROOT).as_posix() not in excludes}
        self.assertEqual(shipped, {'host-receipt-ssh.sh'})

    def test_ssh_wrapper_runs_only_the_host_receipt_on_a_fresh_checkout_of_the_head(self):
        home = self.repo.parent / 'ssh-home'
        (home / '.local/bin').mkdir(parents=True)
        fake = home / '.local/bin/coldverify'
        fake.write_text('#!/bin/sh\necho "$PWD $GITHUB_REPOSITORY $(git rev-parse HEAD) $*"\ncat\n')
        fake.chmod(0o755)
        checkouts = self.repo.parent / 'checkouts'
        subprocess.run(['git', 'clone', '-q', str(self.repo), str(checkouts / 'o/r')], check=True)
        (checkouts / 'o/r/stray.txt').write_text('left over')
        env = {**self.env, 'HOME': str(home), 'COLDVERIFY_HOST_CHECKOUTS': str(checkouts)}
        wrapper = str(ROOT / 'ops/host-receipt-ssh.sh')
        self.assertTrue(os.access(wrapper, os.X_OK), wrapper)
        for command in ('', 'coldverify --version', f'host-receipt o/r 7 {self.base} {self.head} manifest; id',
                        f'host-receipt ../r 7 {self.base} {self.head} manifest', f'host-receipt o/r 07 {self.base} {self.head} receipt',
                        f'host-receipt o/r 7 {self.base} {self.head[:12]} receipt', f'host-receipt o/r 7 {self.base} {self.head} receipt x',
                        f'host-receipt o/r 7 {self.base} {self.head} receipt\nid'):
            with self.subTest(command):
                done = subprocess.run([wrapper], env={**env, 'SSH_ORIGINAL_COMMAND': command}, text=True, capture_output=True)
                self.assertEqual((done.returncode, done.stdout), (64, ''))
        done = subprocess.run([wrapper], env={**env, 'SSH_ORIGINAL_COMMAND': f'host-receipt o/r 7 {self.base} {self.head} receipt'},
                              input='{"pair": 1}', text=True, capture_output=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, f'{checkouts / "o/r"} o/r {self.head} --host-receipt 7 {self.base} {self.head}\n{{"pair": 1}}')
        self.assertFalse((checkouts / 'o/r/stray.txt').exists())
        done = subprocess.run([wrapper], env={**env, 'SSH_ORIGINAL_COMMAND': f'host-receipt o/r 7 {self.base} {self.head} manifest'},
                              input='ignored', text=True, capture_output=True)
        self.assertEqual(done.stdout, f'{checkouts / "o/r"} o/r {self.head} --host-receipt 7 {self.base} {self.head} --manifest\n')
        done = subprocess.run([wrapper], env={**env, 'SSH_ORIGINAL_COMMAND': f'host-receipt o/r 7 {self.base} {"0" * 40} manifest'},
                              text=True, capture_output=True)
        self.assertEqual((done.returncode, done.stdout), (3, ''))
    def test_ssh_wrapper_drops_the_environment_sshd_accepts_from_a_client(self):
        home = self.repo.parent / 'ssh-home'
        (home / '.local/bin').mkdir(parents=True)
        (home / '.local/bin/coldverify').write_text('#!/bin/sh\nenv | grep -E "^(LANG|LC_|COLORTERM|NO_COLOR)" | sort\nexit 0\n')
        (home / '.local/bin/coldverify').chmod(0o755)
        checkouts = self.repo.parent / 'checkouts'
        subprocess.run(['git', 'clone', '-q', str(self.repo), str(checkouts / 'o/r')], check=True)
        sent = {'LANG': 'C', 'LC_ALL': 'C', 'LC_TIME': 'C', 'COLORTERM': 'truecolor', 'NO_COLOR': '1'}
        done = subprocess.run([str(ROOT / 'ops/host-receipt-ssh.sh')], text=True, capture_output=True,
                              env={**self.env, **sent, 'HOME': str(home), 'COLDVERIFY_HOST_CHECKOUTS': str(checkouts),
                                   'SSH_ORIGINAL_COMMAND': f'host-receipt o/r 7 {self.base} {self.head} manifest'})
        self.assertEqual((done.returncode, done.stdout), (0, ''), done.stderr)


if __name__ == '__main__':
    unittest.main()
