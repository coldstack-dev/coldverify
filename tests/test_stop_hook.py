import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ci'))


def clean_env():
    return {key: value for key, value in os.environ.items() if not key.startswith(('GIT_', 'GITHUB_'))}


class Checkout(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name).resolve() / 'repo'
        self.repo.mkdir()
        self.git('init', '--quiet', '-b', 'main')
        (self.repo / 'app.py').write_text('VALUE = 1\n')
        self.commit('first')

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@localhost',
                               '-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgsign=false', *args],
                              check=True, capture_output=True, text=True, env=clean_env()).stdout.strip()

    def commit(self, message):
        self.git('add', '--all')
        self.git('commit', '--quiet', '--no-verify', '-m', message)

    def receipt(self, **changes):
        commit = self.git('rev-parse', 'HEAD')
        tree = self.git('rev-parse', 'HEAD^{tree}')
        receipt = {'schema_version': 10, 'result': 'PASS', 'reason': 'claim stated; 3 tests ran fresh and passed',
                   'commit': commit, 'tree': tree, 'deployed': None, 'run': {'result': 'PASS', 'head': commit}}
        receipt.update(changes)
        cold = self.repo / '.cold'
        cold.mkdir(exist_ok=True)
        (cold / '.gitignore').write_text('*\n')
        (cold / 'verify-receipt.json').write_text(json.dumps(receipt))
        return receipt

    def check(self):
        import verify_stop
        return verify_stop.check(self.repo)


class StopHookReceiptGate(Checkout):
    def test_a_pass_receipt_for_the_current_commit_and_clean_tree_lets_the_agent_stop(self):
        receipt = self.receipt()
        allowed, reason = self.check()
        self.assertTrue(allowed, reason)
        self.assertIn(receipt['commit'][:12], reason)

    def test_an_ignored_build_file_does_not_count_as_a_change(self):
        (self.repo / '.gitignore').write_text('build/\n')
        self.commit('ignore build output')
        self.receipt()
        (self.repo / 'build').mkdir()
        (self.repo / 'build/out.txt').write_text('artifact\n')
        self.assertTrue(self.check()[0])

    def test_an_edit_after_the_receipt_is_refused(self):
        self.receipt()
        (self.repo / 'app.py').write_text('VALUE = 2\n')
        allowed, reason = self.check()
        self.assertFalse(allowed)
        self.assertIn('app.py', reason)
        self.assertIn('changed after the last receipt', reason)

    def test_a_new_untracked_file_after_the_receipt_is_refused(self):
        self.receipt()
        (self.repo / 'extra.py').write_text('NEW = True\n')
        allowed, reason = self.check()
        self.assertFalse(allowed)
        self.assertIn('extra.py', reason)

    def test_a_staged_edit_after_the_receipt_is_refused(self):
        self.receipt()
        (self.repo / 'app.py').write_text('VALUE = 2\n')
        self.git('add', 'app.py')
        self.assertFalse(self.check()[0])

    def test_a_commit_after_the_receipt_is_refused(self):
        receipt = self.receipt()
        (self.repo / 'app.py').write_text('VALUE = 2\n')
        self.commit('second')
        allowed, reason = self.check()
        self.assertFalse(allowed)
        self.assertIn(receipt['commit'][:12], reason)
        self.assertIn(self.git('rev-parse', 'HEAD')[:12], reason)

    def test_an_edit_that_was_put_back_still_matches(self):
        self.receipt()
        (self.repo / 'app.py').write_text('VALUE = 2\n')
        (self.repo / 'app.py').write_text('VALUE = 1\n')
        self.assertTrue(self.check()[0])

    def test_no_receipt_is_refused(self):
        allowed, reason = self.check()
        self.assertFalse(allowed)
        self.assertIn('no coldverify receipt', reason)

    def test_a_failed_or_incomplete_receipt_is_refused_with_its_reason(self):
        for result in ('FAIL', 'INCOMPLETE'):
            with self.subTest(result=result):
                self.receipt(result=result, reason='2 tests failed')
                allowed, reason = self.check()
                self.assertFalse(allowed)
                self.assertIn(result, reason)
                self.assertIn('2 tests failed', reason)

    def test_a_receipt_for_a_deployed_target_is_refused(self):
        self.receipt(deployed='https://example.test')
        allowed, reason = self.check()
        self.assertFalse(allowed)
        self.assertIn('deployed', reason)

    def test_a_suite_that_ran_at_another_commit_is_refused(self):
        self.receipt(run={'result': 'PASS', 'head': '0' * 40})
        allowed, reason = self.check()
        self.assertFalse(allowed)
        self.assertIn('suite', reason)

    def test_a_pass_receipt_without_a_suite_run_at_head_is_refused(self):
        for run in (None, {}, {'result': 'PASS'}, {'result': 'PASS', 'head': None}, 'PASS'):
            with self.subTest(run=run):
                self.receipt(run=run)
                allowed, reason = self.check()
                self.assertFalse(allowed)
                self.assertIn('no suite run', reason)

    def test_a_receipt_that_is_not_a_json_object_is_refused(self):
        for text in ('{not json', '[]', '"PASS"'):
            with self.subTest(text=text):
                self.receipt()
                (self.repo / '.cold/verify-receipt.json').write_text(text)
                allowed, reason = self.check()
                self.assertFalse(allowed)
                self.assertIn('verify-receipt.json', reason)

    def test_a_folder_outside_git_is_refused(self):
        import verify_stop
        with tempfile.TemporaryDirectory() as folder:
            with mock.patch.dict(os.environ, {'GIT_CEILING_DIRECTORIES': folder}):
                allowed, reason = verify_stop.check(Path(folder))
        self.assertFalse(allowed)
        self.assertIn('not a Git checkout', reason)


class StopHookCommand(Checkout):
    def run_hook(self, *args, cwd=None, stdin=''):
        return subprocess.run([sys.executable, str(ROOT / 'coldverify'), '--stop-hook', *args], cwd=cwd or self.repo,
                              env=clean_env(), text=True, capture_output=True, timeout=60, input=stdin)

    def test_a_matching_receipt_exits_zero_and_leaves_stdout_empty_for_the_hook_protocol(self):
        self.receipt()
        result = self.run_hook()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout, '')
        self.assertIn('COLDVERIFY STOP OK', result.stderr)

    def test_it_reads_the_checkout_from_a_subfolder(self):
        (self.repo / 'pkg').mkdir()
        (self.repo / 'pkg/mod.py').write_text('X = 1\n')
        self.commit('add package')
        self.receipt()
        self.assertEqual(self.run_hook(cwd=self.repo / 'pkg').returncode, 0)

    def test_a_refusal_exits_two_and_tells_the_agent_what_to_do_on_stderr(self):
        self.receipt()
        (self.repo / 'app.py').write_text('VALUE = 2\n')
        result = self.run_hook()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stdout, '')
        self.assertIn('COLDVERIFY STOP REFUSED', result.stderr)
        self.assertIn('app.py', result.stderr)
        self.assertIn('Next: ', result.stderr)

    def test_no_receipt_exits_two(self):
        result = self.run_hook()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('no coldverify receipt', result.stderr)

    def test_json_output_carries_the_exit_code(self):
        self.receipt()
        allowed = self.run_hook('--json')
        self.assertEqual(json.loads(allowed.stdout)['exit_code'], 0, allowed.stderr)
        (self.repo / 'app.py').write_text('VALUE = 2\n')
        refused = self.run_hook('--json')
        self.assertEqual((refused.returncode, json.loads(refused.stdout)['exit_code']), (2, 2), refused.stderr)

    def test_a_turn_the_stop_hook_already_continued_may_stop_with_a_warning_that_nothing_is_verified(self):
        result = self.run_hook(stdin=json.dumps({'hook_event_name': 'Stop', 'stop_hook_active': True}))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout, '')
        self.assertIn('COLDVERIFY STOP WARNING', result.stderr)
        self.assertIn('no coldverify receipt', result.stderr)
        self.assertIn('NOT verified', result.stderr)
        self.assertNotIn('COLDVERIFY STOP OK', result.stderr)

    def test_the_first_stop_of_a_turn_is_still_refused(self):
        for stdin in (json.dumps({'hook_event_name': 'Stop', 'stop_hook_active': False}), json.dumps({'hook_event_name': 'Stop'}),
                      '', 'not json', '[]', 'true', '{"stop_hook_active": '):
            with self.subTest(stdin=stdin):
                result = self.run_hook(stdin=stdin)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn('COLDVERIFY STOP REFUSED', result.stderr)

    def test_a_continued_turn_with_a_matching_receipt_gets_no_warning(self):
        self.receipt()
        result = self.run_hook(stdin=json.dumps({'stop_hook_active': True}))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('COLDVERIFY STOP OK', result.stderr)
        self.assertNotIn('WARNING', result.stderr)

    def test_it_runs_on_its_own(self):
        self.receipt()
        result = self.run_hook('--ci')
        self.assertEqual(result.returncode, 2)
        self.assertIn('--stop-hook runs on its own', result.stderr)

    def test_it_writes_nothing_to_the_checkout(self):
        self.receipt()
        before = self.git('status', '--porcelain', '--untracked-files=all', '--ignored')
        self.run_hook()
        self.assertEqual(self.git('status', '--porcelain', '--untracked-files=all', '--ignored'), before)


if __name__ == '__main__':
    unittest.main()
