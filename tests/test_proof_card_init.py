from contextlib import chdir, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_coldverify_cli import coldverify, git, project

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = Path('.github/workflows/coldverify.yml')
COMMIT = 'a' * 40


def cli(repo, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    return subprocess.run([sys.executable, str(ROOT / 'coldverify'), *args], cwd=repo,
                          env=env, text=True, capture_output=True, timeout=30)


class ProofCard(unittest.TestCase):
    def format_card(self, result, checks, repro=None, flows=None, deployed=None):
        receipt = {'result': result, 'checks': checks, 'repro': repro,
                   'commit': COMMIT, 'flows': flows, 'deployed': deployed,
                   'claim': '# Unsupported claim', 'reason': 'Unsupported claim'}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'receipt.json'
            path.write_text(json.dumps(receipt))
            run = cli(folder, 'proof-card', str(path))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn('Unsupported claim', run.stdout)
        return run.stdout

    def test_pass_shows_feature_proof_exits_and_unevaluated_criteria(self):
        card = self.format_card('PASS', {'repro': ['PASS', 'proved'], 'criteria': ['INCOMPLETE', 'unavailable']},
                                {'tests': [{'name': 'test_add', 'base_exit': 3, 'head_exit': 0, 'kind': 'missing-on-base'}]})
        self.assertTrue(card.startswith('## Coldverify receipt: PASS\n'))
        self.assertIn(f'Commit: `{COMMIT}`', card)
        self.assertIn('criteria: INCOMPLETE', card)
        self.assertIn('| Replay | `test_add` | 3 | 0 | missing-on-base |', card)

    def test_card_identifies_the_submitted_claim_as_such(self):
        path = {'result': 'INCOMPLETE', 'claim': 'Addition works', 'checks': {'claim': ['PASS', 'stated']}}
        with tempfile.TemporaryDirectory() as folder:
            receipt = Path(folder) / 'receipt.json'
            receipt.write_text(json.dumps(path))
            run = cli(folder, 'proof-card', str(receipt))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('Submitted claim: `Addition works`', run.stdout)
        self.assertTrue(run.stdout.startswith('## Coldverify receipt: INCOMPLETE'))

    def test_fail_shows_the_head_failure(self):
        tests = [{'name': 'test_add', 'base_exit': 0, 'head_exit': 1, 'kind': 'regression'}]
        tests += [{'name': f'test_{index}', 'base_exit': 1, 'head_exit': 0, 'kind': 'proof'}
                  for index in range(5)]
        flows = {'flows': [{'name': 'broken', 'base_exit': 0, 'head_exit': 1, 'kind': 'regression'}]}
        card = self.format_card('FAIL', {'repro': ['FAIL', 'regression'], 'flows': ['FAIL', 'regression']},
                                {'tests': tests}, flows)
        self.assertTrue(card.startswith('## Coldverify receipt: FAIL\n'))
        self.assertIn('| Replay | `test_add` | 0 | 1 | regression |', card)
        self.assertIn('| Flow | `broken` | 0 | 1 | regression |', card)

    def test_incomplete_with_no_before_after_observations(self):
        card = self.format_card('INCOMPLETE', {'repro': ['INCOMPLETE', 'sandbox unavailable']})
        self.assertTrue(card.startswith('## Coldverify receipt: INCOMPLETE\n'))
        self.assertIn('No before/after exits recorded.', card)

    def test_deployed_pass_names_the_target_and_flow_source_commit(self):
        target = 'https://example.invalid'
        flows = {'flows': [{'name': 'probe', 'base_exit': None, 'head_exit': 0, 'kind': 'deployed'}]}
        card = self.format_card('PASS', {'flows': ['PASS', 'flow passed']}, flows=flows, deployed=target)
        self.assertTrue(card.startswith(f'## Coldverify receipt: PASS against `{target}`\n'))
        self.assertIn(f'Flow source commit: `{COMMIT}`', card)
        self.assertIn('| Flow | `probe` | — | 0 | deployed |', card)


class Init(unittest.TestCase):
    def test_quickstart_and_version_share_the_cli_entry_point(self):
        version = project()['version']
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder)
            git(repo, 'init', '--quiet')
            init = cli(repo, 'init')
            self.assertEqual(init.returncode, 0, init.stderr)
            self.assertTrue((repo / WORKFLOW).is_file())
            with self.subTest(mode='plain'):
                plain = cli(repo, '--version')
                self.assertEqual(plain.returncode, 0, plain.stderr)
                self.assertTrue(plain.stdout.startswith(f'coldverify {version} ('))
            with self.subTest(mode='json'):
                structured = cli(repo, '--version', '--json')
                self.assertEqual(structured.returncode, 0, structured.stderr)
                result = json.loads(structured.stdout)
                self.assertEqual((result['schema_version'], result['exit_code'], result['data']['version']),
                                 (1, 0, version))

    def test_starter_replays_the_claim_and_publishes_only_staged_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder)
            git(repo, 'init', '--quiet')
            result = cli(repo, 'init')
            self.assertEqual(result.returncode, 0, result.stderr)
            workflow = (repo / WORKFLOW).read_text()
        self.assertIn('pull_request', workflow)
        self.assertIn('--ci --no-cache', workflow)
        self.assertIn('github.event.pull_request.head.repo.full_name == github.repository', workflow)
        strict = workflow.split('      - name: Verify the claim on the PR revision\n')[1].split('      - name:')[0]
        self.assertNotIn('--compat', strict)
        self.assertNotIn('pull-requests: write', workflow)
        self.assertNotIn('checks: write', workflow)
        self.assertIn('github.event.pull_request.head.sha', workflow)
        self.assertIn('github.event.repository.private', workflow)
        self.assertIn('path: ${{ steps.screen.outputs.bundle }}', workflow)
        self.assertIn('steps.upload.outputs.artifact-url', workflow)
        self.assertNotIn('gh pr comment', workflow)
        for module in ('evidence_bundle', 'proof_card'):
            source = (ROOT / 'ci' / f'{module}.py').read_text()
            self.assertIn('\n'.join('          ' + line if line else '' for line in source.splitlines()), workflow)

    def test_init_names_the_runner_in_the_workflow_it_wrote_and_keeps_json_output_clean(self):
        env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}

        def init(*args, output=None):
            with tempfile.TemporaryDirectory() as folder:
                git(folder, 'init', '--quiet')
                printed = io.StringIO()
                with (chdir(folder), patch.dict(os.environ, env, clear=True), patch.object(sys, 'path', sys.path[:]),
                      redirect_stdout(printed)):
                    self.assertEqual(coldverify.dispatch(['init', *args], output), 0)
                return printed.getvalue(), (Path(folder) / WORKFLOW).read_text()

        guidance, workflow = init()
        runners = [line.split(':', 1)[1].strip() for line in workflow.splitlines() if line.lstrip().startswith('runs-on:')]
        self.assertEqual(len(runners), 1)
        self.assertIn(f'Wrote {WORKFLOW}\n', guidance)
        self.assertIn(f'needs a self-hosted runner: runs-on {runners[0]}.', guidance)

        output = {}
        self.assertEqual(init('--json', output=output), ('', workflow))
        self.assertEqual(output, {'data': {'workflow': str(WORKFLOW)}})

    def test_writes_one_workflow_and_refuses_to_overwrite(self):
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder)
            git(repo, 'init', '--quiet')
            result = cli(repo, 'init')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(list((repo / WORKFLOW.parent).iterdir()), [repo / WORKFLOW])
            original = (repo / WORKFLOW).read_bytes()
            self.assertTrue(original)
            runners = [line.strip() for line in original.splitlines() if line.lstrip().startswith(b'runs-on:')]
            self.assertEqual(runners, [b'runs-on: [self-hosted, coldbox]'])
            self.assertIn('runs-on [self-hosted, coldbox]', result.stdout)
            self.assertIn(f'`{runners[0].decode()}`', (ROOT / 'README.md').read_text())
            self.assertNotIn(b'actions/setup-python@', original)
            self.assertIn(b'@0c088cbd91e4b59ff8768aa3ea3b9945453eef79', original)
            (repo / WORKFLOW).write_bytes(b'existing workflow\n')
            result = cli(repo, 'init')
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn('already exists', result.stderr)
            self.assertEqual((repo / WORKFLOW).read_bytes(), b'existing workflow\n')
