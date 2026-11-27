import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_coldverify_cli import ROOT, commit_all, git, project

sys.path.insert(0, str(ROOT / 'ci'))
import verify_cache
import verify_receipt


class CLIContract(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = {key: value for key, value in os.environ.items() if not key.startswith(('GIT_', 'GITHUB_'))}

    def cli(self, *args, **environ):
        return subprocess.run([sys.executable, str(ROOT / 'coldverify'), *args], cwd=self.root,
                              env={**self.env, **environ}, text=True, capture_output=True, timeout=30)

    def test_json_version_has_schema_and_commit(self):
        done = self.cli('--version', '--json')
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(done.stdout)
        self.assertEqual((result['schema_version'], result['exit_code'], result['data']['version']),
                         (1, 0, project()['version']))
        self.assertIn('commit', result['data'])

    def test_json_argument_errors_have_a_versioned_result(self):
        for args in (('--not-a-coldverify-option',), ('--manifest',)):
            with self.subTest(args=args):
                done = self.cli('--json', *args)
                self.assertEqual(done.returncode, 2)
                self.assertTrue(done.stdout, done.stderr)
                self.assertEqual(json.loads(done.stdout), {'schema_version': 1, 'exit_code': 2})
                self.assertIn('error:', done.stderr)

    def test_quickstart_json_errors_have_the_same_envelope(self):
        git(self.root, 'init', '--quiet')
        workflow = self.root / '.github/workflows/coldverify.yml'
        workflow.parent.mkdir(parents=True)
        workflow.write_text('existing workflow\n')
        for args, expected, diagnostic in (
            (('init', '--json'), 1, 'already exists'),
            (('proof-card', '--json', 'missing.json'), 2, 'expected a Coldverify receipt'),
            (('proof-card', '--json'), 2, 'required: receipt'),
            (('init', '--json', '--unknown'), 2, 'unrecognized arguments'),
        ):
            with self.subTest(args=args):
                done = self.cli(*args)
                self.assertEqual(done.returncode, expected, done.stderr)
                self.assertTrue(done.stdout, done.stderr)
                self.assertEqual(json.loads(done.stdout), {'schema_version': 1, 'exit_code': expected})
                self.assertIn(diagnostic, done.stderr)
        self.assertEqual(workflow.read_text(), 'existing workflow\n')

    def test_quickstart_json_success_includes_the_workflow_or_card(self):
        git(self.root, 'init', '--quiet')
        done = self.cli('--json', 'init')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), {'schema_version': 1, 'exit_code': 0,
                                                   'data': {'workflow': '.github/workflows/coldverify.yml'}})
        self.assertTrue((self.root / '.github/workflows/coldverify.yml').is_file())

        receipt = self.root / 'receipt.json'
        receipt.write_text(json.dumps({'result': 'FAIL', 'checks': {}, 'commit': 'a' * 40}))
        done = self.cli('proof-card', 'receipt.json', '--json')
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(done.stdout)
        self.assertEqual((result['schema_version'], result['exit_code']), (1, 0))
        self.assertTrue(result['data']['card'].startswith('## Coldverify receipt: FAIL\n'))

    def test_quickstart_json_help_is_a_success(self):
        done = self.cli('proof-card', '--json', '--help')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), {'schema_version': 1, 'exit_code': 0})
        self.assertIn('usage: coldverify proof-card', done.stderr)

    def test_version_works_without_git_or_a_build_stamp(self):
        copy = self.root
        for name in ("coldverify", "pyproject.toml"):
            (copy / name).write_bytes((ROOT / name).read_bytes())
        done = subprocess.run([sys.executable, str(copy / 'coldverify'), '--version'], env={**self.env, 'PATH': ''},
                              cwd=copy, text=True, capture_output=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, f'coldverify {project()["version"]} (unknown commit)\n')

    def test_json_preview_reports_scratch_cleanup_and_all_three_exit_codes(self):
        recipe = self.root / '.fleet/verify.sh'
        recipe.parent.mkdir()
        recipe.write_text('test "$COLD_VERIFY_PREVIEW" = 1 || exit 99\n'
                          'printf "%s\\n" "$COLD_VERIFY_CHANGES"\nexit "$FIXTURE_EXIT"\n')
        commit_all(self.root)
        for recipe_code, exit_code in ((0, 0), (1, 1), (2, 2), (7, 2)):
            with self.subTest(recipe_code=recipe_code):
                done = self.cli('--preview', '--json', FIXTURE_EXIT=str(recipe_code), TMPDIR=str(self.root))
                self.assertEqual(done.returncode, exit_code, done.stderr)
                self.assertTrue(done.stdout, done.stderr)
                self.assertEqual(json.loads(done.stdout), {'schema_version': 1, 'exit_code': exit_code})
                lines = done.stderr.splitlines()
                self.assertEqual(lines[1:], ["COLDVERIFY INCOMPLETE: command returned exit 7"] if recipe_code == 7 else [])
                changes = Path(lines[0])
                self.assertEqual(changes.parent.parent, self.root.resolve())
                self.assertFalse(changes.parent.exists())

    def test_host_refusal_and_checkout_error_use_contract_codes(self):
        args = ('--host-receipt', '1', 'a' * 40, 'b' * 40, '--manifest')
        for expected, message, env in ((1, 'only on the trusted host', {'GITHUB_ACTIONS': 'true'}),
                                       (2, 'needs a checkout of', {})):
            with self.subTest(expected=expected):
                legacy = self.cli(*args, COLDBOX_GUEST='0', **env)
                self.assertEqual((legacy.returncode, legacy.stdout), (3, ''))
                done = self.cli(*args, '--json', COLDBOX_GUEST='0', **env)
                self.assertEqual(done.returncode, expected, done.stderr)
                self.assertTrue(done.stdout, done.stderr)
                self.assertEqual(json.loads(done.stdout), {'schema_version': 1, 'exit_code': expected})
                self.assertIn(message, done.stderr)

    def test_json_bare_run_without_a_verification_skill_names_the_reason(self):
        git(self.root, 'init', '--quiet')
        done = self.cli('--json')
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(json.loads(done.stdout), {'schema_version': 1, 'exit_code': 2,
                                                  'reason': 'missing-verification-skill'})
        self.assertIn('Missing project verification skill', done.stderr)
        self.assertFalse((self.root / '.cold').exists())

    def test_json_history_reports_an_empty_archive(self):
        git(self.root, 'init', '--quiet')
        done = self.cli('--history', '--json')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), {'schema_version': 1, 'exit_code': 0,
                                                  'data': {'runs': 0, 'unreadable': 0, 'rows': []}})


class ScratchCleanup(unittest.TestCase):
    def test_clear_removes_only_owned_receipt_scratch(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            partial = (root / verify_receipt.RECEIPT_JSON).with_suffix('.json.partial')
            partial.parent.mkdir()
            partial.write_text('unfinished')
            neighbor = partial.with_name('unrelated.json.partial')
            neighbor.write_text('keep')
            verify_receipt.clear(root)
            self.assertFalse(partial.exists())
            self.assertEqual(neighbor.read_text(), 'keep')

    def test_failed_cache_replace_removes_its_scratch(self):
        with tempfile.TemporaryDirectory() as folder:
            path = verify_cache.entry_path(folder, 'a' * 64)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('previous result')
            with patch.object(verify_cache.os, 'replace', side_effect=OSError('rename failed')):
                with self.assertRaisesRegex(OSError, 'rename failed'):
                    verify_cache.store(folder, 'a' * 64, 'tests', 'head', 'tree')
            self.assertEqual(list(path.parent.iterdir()), [path])
            self.assertEqual(path.read_text(), 'previous result')
