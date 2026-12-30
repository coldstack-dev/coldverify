import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from repro_gate import ReproGate, repro

PREAMBLE = 'import unittest\nfrom pathlib import Path\nfrom value import VALUE\nclass Check(unittest.TestCase):\n'
STEADY = ' def test_steady(self):\n  self.assertEqual(VALUE, 1)\n'
ACCEPTANCE = ' def test_acceptance(self):\n  self.assertIn(VALUE, (0, 1))\n'
LEAVES_A_FILE = (' def test_leaves_a_file(self):\n'
                 '  left = Path("left-by-the-first-run")\n'
                 '  again = left.exists()\n'
                 '  left.write_text("")\n'
                 '  self.assertTrue(VALUE == 1 or again)\n')
FAILS_ONLY_IN_THE_FIRST_CHECKOUT = (' def test_depends_on_the_checkout(self):\n'
                                    '  self.assertTrue(VALUE == 1 or Path.cwd().name != "base")\n')


class Replay(ReproGate):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.attempts = Path(folder.name) / 'attempts'

    def counted(self, name, later):
        return (f' def {name}(self):\n'
                f'  with open({str(self.attempts)!r}, "a") as attempts:\n'
                '   attempts.write("x")\n'
                f'  attempt = len(Path({str(self.attempts)!r}).read_text())\n'
                f'  if VALUE != 1 and attempt > 1:\n   {later}\n'
                '  self.assertEqual(VALUE, 1)\n')

    def replay(self, body, exercised=False):
        calls = []
        real = repro.run_test

        def counting(command, *args, **kwargs):
            calls.append(command)
            return real(command, *args, **kwargs)

        with patch.object(repro, 'run_test', counting), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            code, evidence = self.gate({'test_value.py': PREAMBLE + body}, exercised=exercised)
        cases = [command for command in calls if '--case' in command]
        return code, evidence, cases

    def kinds(self, evidence):
        return {test['name'].rsplit('.', 1)[-1]: test['kind'] for test in evidence['tests']}


class FlakyOnUnchangedBase(Replay, unittest.TestCase):
    def test_a_base_failure_that_passes_when_the_unchanged_base_runs_again_is_flaky_not_proof(self):
        code, evidence, _ = self.replay(self.counted('test_passes_later', 'return'))
        self.assertEqual((code, evidence['result']), (1, 'FAIL'))
        [test] = evidence['tests']
        self.assertEqual((test['base_exit'], test['head_exit'], test['kind']), (1, 0, 'flaky'))
        self.assertEqual(len(test['commands']), 2)
        self.assertIn('flaky', evidence['error'])
        self.assertIn('test_value.py::Check.test_passes_later', evidence['error'])

    def test_a_base_failure_that_does_not_fail_again_is_not_proof_even_when_the_second_run_is_inconclusive(self):
        code, evidence, _ = self.replay(self.counted('test_errors_later', 'raise RuntimeError("could not tell")'))
        self.assertEqual((code, evidence['result']), (1, 'FAIL'))
        self.assertEqual(self.kinds(evidence), {'test_errors_later': 'flaky'})
        self.assertIn('exit 1, then 2', evidence['error'])

    def test_the_second_base_run_starts_from_a_clean_checkout_so_a_leftover_file_cannot_fake_a_pass(self):
        code, evidence, _ = self.replay(LEAVES_A_FILE)
        self.assertEqual((code, evidence['result']), (0, 'PASS'))
        self.assertEqual(self.kinds(evidence), {'test_leaves_a_file': 'proof'})

    def test_the_receipt_says_the_repro_failed_because_the_test_is_flaky(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ci'))
        import verify_receipt
        code, evidence, _ = self.replay(self.counted('test_passes_later', 'return'))
        verdict, reason = verify_receipt.repro_check(code, evidence)
        self.assertEqual(verdict, 'FAIL')
        self.assertIn('flaky', reason)

    def test_a_base_failure_that_fails_again_is_still_proof(self):
        code, evidence, cases = self.replay(STEADY)
        self.assertEqual((code, evidence['result']), (0, 'PASS'))
        self.assertEqual(self.kinds(evidence), {'test_steady': 'proof'})
        self.assertEqual(len(cases), 3, 'base, head, then base once more')
        self.assertNotIn('error', evidence)

    def test_only_a_base_failure_with_a_head_pass_runs_base_again(self):
        code, evidence, cases = self.replay(ACCEPTANCE)
        self.assertEqual((code, self.kinds(evidence)), (1, {'test_acceptance': 'acceptance'}))
        self.assertEqual(len(cases), 2)

    def test_a_flaky_test_beside_a_steady_proof_leaves_the_proof_standing(self):
        code, evidence, _ = self.replay(self.counted('test_passes_later', 'return') + STEADY)
        self.assertEqual((code, evidence['result']), (0, 'PASS'))
        self.assertEqual(self.kinds(evidence), {'test_passes_later': 'flaky', 'test_steady': 'proof'})

    def test_flaky_evidence_matches_the_receipt_schema(self):
        from jsonschema import Draft202012Validator
        schema = json.loads((Path(__file__).resolve().parents[1] / 'ci/verify-receipt.schema.json').read_text(encoding='utf-8'))
        _, evidence, _ = self.replay(self.counted('test_passes_later', 'return'))
        validator = Draft202012Validator({'$ref': '#/$defs/repro', '$defs': schema['$defs']})
        self.assertEqual([error.message for error in validator.iter_errors(evidence)], [])

    def test_no_worktree_of_the_second_base_run_is_left_behind(self):
        import os
        import subprocess
        self.replay(STEADY + LEAVES_A_FILE)
        env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        listed = subprocess.run(['git', '-C', str(self.checkout), 'worktree', 'list', '--porcelain'], capture_output=True,
                                text=True, env=env, check=True).stdout
        self.assertEqual(listed.count('worktree '), 1, listed)


class FlakyInTheStrictSandbox(Replay, unittest.TestCase):
    def test_a_strict_run_calls_the_flaky_test_flaky_instead_of_an_unobserved_proof(self):
        code, evidence, _ = self.replay(FAILS_ONLY_IN_THE_FIRST_CHECKOUT, exercised=True)
        self.assertEqual((code, evidence['result']), (1, 'FAIL'))
        self.assertEqual(self.kinds(evidence), {'test_depends_on_the_checkout': 'flaky'})
        self.assertIn('flaky', evidence['error'])

    def test_a_flaky_test_beside_an_unobserved_one_fails_instead_of_hiding_behind_incomplete(self):
        code, evidence, _ = self.replay(FAILS_ONLY_IN_THE_FIRST_CHECKOUT + STEADY, exercised=True)
        self.assertEqual((code, evidence['result']), (1, 'FAIL'))
        self.assertEqual(self.kinds(evidence), {'test_depends_on_the_checkout': 'flaky', 'test_steady': 'unproven'})
        self.assertIn('flaky', evidence['error'])

    def test_a_second_base_run_that_cannot_run_is_recorded_and_fails_the_merge_gate_beside_an_unobserved_test(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ci'))
        import verify_receipt
        real = repro.isolated_test
        again = []

        def sandbox_fails_for_b(root, writable, command, directory, *args, **kwargs):
            if '--case' in command and directory.name == 'base-again':
                name = command[command.index('--case') + 2]
                again.append(name)
                if name == 'Check.test_b_steady':
                    raise repro.NoRepro('the sandbox did not start (exit 1)')
            return real(root, writable, command, directory, *args, **kwargs)

        body = STEADY.replace('test_steady', 'test_a_steady') + STEADY.replace('test_steady', 'test_b_steady')
        with patch.object(repro, 'isolated_test', sandbox_fails_for_b):
            code, evidence, _ = self.replay(body, exercised=True)
        self.assertEqual((code, evidence['result']), (2, 'INCOMPLETE'))
        self.assertIn('the sandbox did not start', evidence['error'])
        self.assertCountEqual(again, ['Check.test_a_steady', 'Check.test_b_steady'])
        self.assertEqual(list(self.kinds(evidence)), ['test_a_steady', 'test_b_steady'])
        self.assertEqual(self.kinds(evidence), {'test_a_steady': 'unproven', 'test_b_steady': 'unconfirmed'})
        receipt = {'result': 'INCOMPLETE', 'run': {'result': 'PASS'}, 'repro': evidence,
                   'checks': {'repro': verify_receipt.repro_check(code, evidence), 'tests': ('PASS', '9 tests ran fresh and passed')}}
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(verify_receipt.ci_exit(receipt, True), 1)


if __name__ == '__main__':
    unittest.main()
