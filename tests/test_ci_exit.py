import contextlib
import io
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ci'))
import verify_receipt

DOCS_ONLY = {'claim': ('INCOMPLETE', 'no claim'), 'repro': ('INCOMPLETE', 'repro: no new or changed test cases found'),
             'tests': ('PASS', '9 tests ran fresh and passed'), 'tamper': ('INCOMPLETE', 'assertions of existing tests changed'),
             'risk': ('INCOMPLETE', 'high risk (.github/workflows/verify.yml)')}


def receipt(result='INCOMPLETE', run=True, evidence=None, **checks):
    return {'result': result, 'checks': {**DOCS_ONLY, **checks}, 'run': {'result': 'PASS'} if run else None,
            'repro': evidence or {'opt_out_reason': None}}


def exit_code(*args):
    with contextlib.redirect_stdout(io.StringIO()) as output:
        code = verify_receipt.ci_exit(*args)
    return code, output.getvalue()


class MergeGateExit(unittest.TestCase):
    def test_a_change_without_a_claim_or_proof_passes_and_says_the_receipt_is_incomplete(self):
        code, output = exit_code(receipt(), False)
        self.assertEqual(code, 0)
        self.assertIn('COLDVERIFY CI PASS: the receipt says INCOMPLETE', output)

    def test_a_repro_that_fails_on_a_change_that_is_not_a_bug_fix_passes(self):
        self.assertEqual(exit_code(receipt('FAIL', repro=('FAIL', 'repro tests did not fail on base and pass on head')), False)[0], 0)

    def test_failing_tests_fail(self):
        code, output = exit_code(receipt('FAIL', tests=('FAIL', 'exit 1')), False)
        self.assertEqual(code, 1)
        self.assertIn('COLDVERIFY CI FAIL: tests', output)

    def test_tests_that_did_not_run_fail(self):
        self.assertEqual(exit_code(receipt(run=False, tests=('INCOMPLETE', 'the tests did not run')), False)[0], 1)

    def test_a_recorded_incomplete_suite_fails(self):
        run = receipt(tests=('INCOMPLETE', 'the JUnit XML records no test that ran'))
        run['run'] = {'result': 'INCOMPLETE'}
        self.assertEqual(exit_code(run, False), (1, 'COLDVERIFY CI FAIL: tests\n'))

    def test_failing_flows_fail(self):
        self.assertEqual(exit_code(receipt('FAIL', flows=('FAIL', 'flows failed on head: health')), False)[0], 1)

    def test_declared_flows_that_could_not_run_fail(self):
        self.assertEqual(exit_code(receipt(flows=('INCOMPLETE', 'flows could not run: health')), False)[0], 1)

    def test_a_bug_fix_without_a_proof_fails(self):
        code, output = exit_code(receipt(), True)
        self.assertEqual(code, 1)
        self.assertIn('COLDVERIFY CI FAIL: repro of a bug fix', output)
        self.assertIn('This PR is marked as a fix; add a test that fails without your change and passes with it.', output)
        self.assertIn('title or branch starts with "fix"', output)

    def test_a_bug_fix_whose_repro_fails_fails(self):
        self.assertEqual(exit_code(receipt('FAIL', repro=('FAIL', 'repro tests did not fail on base and pass on head')), True)[0], 1)

    def test_a_bug_fix_that_opted_out_of_the_repro_passes(self):
        opted = receipt(evidence={'opt_out_reason': 'needs hardware'}, repro=('INCOMPLETE', 'repro opted out: needs hardware'))
        self.assertEqual(exit_code(opted, True)[0], 0)

    def test_a_bug_fix_whose_proof_does_not_exercise_a_changed_line_passes_as_compat_does(self):
        unexercised = receipt(evidence={'opt_out_reason': None, 'tests': [{'name': 'pin', 'base_exit': 1, 'head_exit': 0, 'kind': 'unproven'}]},
                              repro=('INCOMPLETE', 'proof does not exercise the change'))
        self.assertEqual(exit_code(unexercised, True)[0], 0)

    def test_a_bug_fix_whose_only_failing_test_is_flaky_on_base_fails_even_when_the_repro_is_incomplete(self):
        flaky = receipt(evidence={'opt_out_reason': None, 'tests': [{'name': 'pin', 'base_exit': 1, 'head_exit': 0, 'kind': 'flaky'}]},
                        repro=('INCOMPLETE', 'repro: Bash test could not run on base'))
        self.assertEqual(exit_code(flaky, True)[0], 1)

    def test_a_bug_fix_with_a_flaky_test_and_no_proof_fails_even_beside_an_unobserved_test(self):
        tests = [{'name': 'pin', 'base_exit': 1, 'head_exit': 0, 'kind': 'flaky'},
                 {'name': 'other', 'base_exit': 1, 'head_exit': 0, 'kind': 'unproven'}]
        for verdict in ('INCOMPLETE', 'FAIL'):
            with self.subTest(repro=verdict):
                mixed = receipt(evidence={'opt_out_reason': None, 'tests': tests}, repro=(verdict, 'repro: flaky on base'))
                self.assertEqual(exit_code(mixed, True)[0], 1)

    def test_a_bug_fix_whose_second_base_run_could_not_run_fails_even_beside_an_unobserved_test(self):
        tests = [{'name': 'first', 'base_exit': 1, 'head_exit': 0, 'kind': 'unproven'},
                 {'name': 'second', 'base_exit': 1, 'head_exit': 0, 'kind': 'unconfirmed'}]
        aborted = receipt(evidence={'opt_out_reason': None, 'tests': tests}, repro=('INCOMPLETE', 'repro: the sandbox did not start'))
        self.assertEqual(exit_code(aborted, True)[0], 1)

    def test_a_bug_fix_with_a_proof_passes_beside_a_flaky_test(self):
        tests = [{'name': 'pin', 'base_exit': 1, 'head_exit': 0, 'kind': 'flaky'},
                 {'name': 'other', 'base_exit': 1, 'head_exit': 0, 'kind': 'proof'}]
        proven = receipt('PASS', evidence={'opt_out_reason': None, 'tests': tests}, repro=('PASS', '1 repro tests failed on base and passed on head'))
        self.assertEqual(exit_code(proven, True)[0], 0)

    def test_a_bug_fix_with_only_acceptance_tests_fails(self):
        accepted = receipt(evidence={'opt_out_reason': None, 'tests': [{'name': 'a', 'base_exit': 0, 'head_exit': 0, 'kind': 'acceptance'}]},
                           repro=('INCOMPLETE', 'proof does not exercise the change'))
        self.assertEqual(exit_code(accepted, True)[0], 1)

    def test_a_bug_fix_with_a_regression_fails_even_with_a_test_that_fails_then_passes(self):
        mixed = receipt(evidence={'opt_out_reason': None, 'tests': [{'name': 'pin', 'base_exit': 1, 'head_exit': 0, 'kind': 'unproven'},
                                                                     {'name': 'old', 'base_exit': 0, 'head_exit': 1, 'kind': 'regression'}]},
                        repro=('INCOMPLETE', 'proof does not exercise the change'))
        self.assertEqual(exit_code(mixed, True)[0], 1)

    def test_a_feature_needs_a_missing_on_base_row_even_with_a_green_suite(self):
        def feature(*rows, repro=('PASS', '1 repro tests failed on base and passed on head')):
            tests = [{'name': f'case{index}', 'base_exit': base, 'head_exit': head, 'kind': kind}
                     for index, (base, head, kind) in enumerate(rows)]
            return exit_code(receipt(evidence={'opt_out_reason': None, 'tests': tests}, repro=repro), True, 'feature')
        self.assertEqual(feature((3, 0, 'missing-on-base'))[0], 0)
        for rows in ([(3, 0, 'unproven')], [(1, 0, 'proof')], [(1, 0, 'unproven')], [(0, 0, 'acceptance')], [],
                     [(3, 0, 'missing-on-base'), (0, 1, 'regression')]):
            with self.subTest(rows=rows):
                code, output = feature(*rows)
                self.assertEqual(code, 1)
                self.assertIn('COLDVERIFY CI FAIL: repro of a feature', output)
        self.assertEqual(feature((3, 0, 'missing-on-base'), repro=('FAIL', 'repro failed'))[0], 1)
        opted = receipt(evidence={'opt_out_reason': 'needs hardware'}, repro=('INCOMPLETE', 'repro opted out: needs hardware'))
        self.assertEqual(exit_code(opted, True, 'feature')[0], 1)

    def test_a_refactor_needs_an_invariant_that_passes_on_base_and_head(self):
        def refactor(*rows, bug_fix=False):
            tests = [{'name': f'case{index}', 'base_exit': base, 'head_exit': head, 'kind': kind}
                     for index, (base, head, kind) in enumerate(rows)]
            return exit_code(receipt(evidence={'opt_out_reason': None, 'tests': tests},
                                     repro=('INCOMPLETE', 'proof does not exercise the change')), bug_fix, 'refactor')
        self.assertEqual(refactor((0, 0, 'acceptance'))[0], 0)
        for rows in ([], [(0, 0, 'unchanged')], [(0, 0, 'acceptance'), (0, 1, 'regression')], [(1, 0, 'proof')]):
            with self.subTest(rows=rows):
                code, output = refactor(*rows)
                self.assertEqual(code, 1)
                self.assertIn('COLDVERIFY CI FAIL: repro of a refactor', output)
        self.assertEqual(refactor((0, 0, 'acceptance'), bug_fix=True)[1].splitlines()[-1], 'COLDVERIFY CI FAIL: repro of a bug fix')
        self.assertEqual(refactor((0, 0, 'acceptance'), (1, 0, 'proof'), bug_fix=True)[0], 0)

    def test_a_bug_fix_with_a_proof_passes(self):
        self.assertEqual(exit_code(receipt(repro=('PASS', '1 repro tests failed on base and passed on head')), True)[0], 0)


if __name__ == '__main__':
    unittest.main()
