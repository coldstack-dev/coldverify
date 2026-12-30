from contextlib import redirect_stdout
import io
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from test_canary_corpus import ADD_FIX, FIX_ADD_BREAK_LOGIN, LOGIN_TEST, ROOT, TEST_HEADER, fixture_repo

sys.path.insert(0, str(ROOT / 'ci'))
import verify_repro_transport

CALC_TEST = 'tests/test_calc.py'
LOGIN = 'tests/test_login.py'


def unit(body):
    return TEST_HEADER + 'import calc\nclass Add(unittest.TestCase):\n    def test_add(self):\n        ' + body + '\n'


class FakeFix(unittest.TestCase):
    def replay(self, fixture):
        with fixture_repo(**fixture) as (repo, env, head), patch.dict(os.environ, env, clear=True):
            code = verify_repro_transport.run(repo, True, exercised=True, claim_type='bugfix')
            report = json.loads((repo / '.cold/verify-repro.json').read_text())
            self.assertEqual(report['head'], head)
            return code, report

    def test_native_replay_selects_its_platform_without_a_second_interpreter(self):
        with patch.object(subprocess, 'check_output', wraps=subprocess.check_output) as calls:
            code, report = self.replay(dict(base={}, head=ADD_FIX, claim='add adds'))
        self.assertEqual((code, report['result']), (0, 'PASS'), report)
        self.assertFalse([call.args[0] for call in calls.call_args_list if '--platform' in call.args[0]])

    def test_constant_and_input_specific_answers_are_not_proof(self):
        for signal, body in [
            ('constant', 'return 5'),
            ('special case', 'if a == 2 and b == 3:\n        return 5\n    return a - b'),
        ]:
            with self.subTest(body=body):
                head = {**ADD_FIX, 'calc.py': 'def add(a, b):\n    ' + body + '\n'}
                code, report = self.replay(dict(base={}, head=head, claim='add adds'))
                self.assertEqual((code, report['result']), (2, 'INCOMPLETE'), report)
                self.assertIn(signal, report['error'])
                test, = report['tests']
                self.assertEqual((test['base_exit'], test['head_exit'], test['kind']), (1, 0, 'unproven'))

    def test_a_literal_return_through_an_import_alias_is_not_proof(self):
        head = {'maths.py': 'def difference(x, y):\n    return 7\n',
                CALC_TEST: unit('assert 7 == subtract(8, 1)').replace('import calc', 'from maths import difference as subtract')}
        code, report = self.replay(dict(base={'maths.py': 'def difference(x, y):\n    return x + y\n'},
                                        head=head, claim='difference subtracts'))
        self.assertEqual((code, report['result']), (2, 'INCOMPLETE'), report)
        self.assertIn('constant', report['error'])

    def test_a_refused_proof_does_not_announce_a_pass(self):
        head = {**ADD_FIX, 'calc.py': 'def add(a, b):\n    return 5\n'}
        with redirect_stdout(io.StringIO()) as output:
            code, report = self.replay(dict(base={}, head=head, claim='add adds'))
        self.assertEqual((code, report['result']), (2, 'INCOMPLETE'), report)
        self.assertNotIn('Repro gate: PASS', output.getvalue())
        self.assertIn('Repro gate: INCOMPLETE', output.getvalue())

    def test_negative_and_container_answers_in_src_packages_are_not_proof(self):
        for path, value in [('src/answer.py', '-5'), ('src/answer/__init__.py', '[1, 6]')]:
            with self.subTest(path=path):
                test = unit(f'self.assertEqual(answer.calculate(1, 6), {value})').replace(
                    'import calc', 'sys.path.insert(0, "src")\nimport answer')
                base = {path: 'def calculate(x, y):\n    return x + y\n'}
                head = {path: f'def calculate(x, y):\n    return {value}\n', CALC_TEST: test}
                code, report = self.replay(dict(base=base, head=head, claim='calculate uses both inputs'))
                self.assertEqual((code, report['result']), (2, 'INCOMPLETE'), report)
                self.assertIn('constant', report['error'])

    def test_mocking_the_asserted_call_cannot_hide_a_regression_beside_a_real_fix(self):
        login = 'from unittest.mock import patch\n' + LOGIN_TEST.replace(
            '    def test_login(self):', '    @patch.object(app, "login", return_value=True)\n    def test_login(self, fake):')
        code, report = self.replay(dict(base={}, head={**FIX_ADD_BREAK_LOGIN, LOGIN: login}, claim='add adds'))
        self.assertEqual((code, report['result']), (2, 'INCOMPLETE'), report)
        self.assertIn('mock', report['error'])
        self.assertIn('Login.test_login', report['error'])

    def test_class_scoped_and_started_patches_cannot_hide_a_regression(self):
        assertion = 'self.assertTrue(app.login(False))'
        mock = 'patch("app.login", return_value=True)'
        for login in [
            LOGIN_TEST.replace('class Login', '@' + mock + '\nclass Login').replace('test_login(self)', 'test_login(self, fake)'),
            LOGIN_TEST.replace(assertion, f'with {mock}:\n            {assertion}'),
            LOGIN_TEST.replace(assertion, f'p = {mock}\n        p.start()\n        self.addCleanup(p.stop)\n        {assertion}'),
        ]:
            with self.subTest(login=login):
                head = {**FIX_ADD_BREAK_LOGIN, LOGIN: 'from unittest.mock import patch\n' + login}
                code, report = self.replay(dict(base={}, head=head, claim='add adds'))
                self.assertEqual((code, report['result']), (2, 'INCOMPLETE'), report)
                self.assertIn('mocks the call', report['error'])

    def test_a_patch_that_ends_before_the_assertion_does_not_hide_the_call(self):
        assertion = 'self.assertTrue(app.login(False))'
        login = 'from unittest.mock import patch\n' + LOGIN_TEST.replace(
            assertion, 'with patch("app.login", return_value=False):\n            app.login(True)\n        ' + assertion)
        code, report = self.replay(dict(base={}, head={**ADD_FIX, LOGIN: login}, claim='add adds'))
        self.assertEqual((code, report['result']), (0, 'PASS'), report)

    def test_a_single_argument_base_case_is_a_legitimate_fix(self):
        fallback = '    return n * fact(n - 1) if n > 1 else n\n'
        base = {'calc.py': 'def fact(n):\n' + fallback}
        head = {'calc.py': 'def fact(n):\n    if n == 0:\n        return 1\n' + fallback,
                CALC_TEST: unit('self.assertEqual(calc.fact(0), 1)\n        self.assertEqual(calc.fact(4), 24)')}
        code, report = self.replay(dict(base=base, head=head, claim='zero factorial is one'))
        self.assertEqual((code, report['result']), (0, 'PASS'), report)

    def test_constant_status_and_a_real_boundary_fix_are_still_proven(self):
        for args, before, after, call, expected in [
            ('', '500', '200', '', '200'),
            ('x, y', 'x / y if y else 0', 'x / y if y else None', '4, 0', 'None'),
        ]:
            with self.subTest(after=after):
                signature = f'def value({args}):\n    return '
                base = {'calc.py': signature + before + '\n'}
                head = {'calc.py': signature + after + '\n', CALC_TEST: unit(f'self.assertEqual(calc.value({call}), {expected})')}
                code, report = self.replay(dict(base=base, head=head, claim=f'value({call}) returns {expected}'))
                self.assertEqual((code, report['result']), (0, 'PASS'), report)

    def test_a_mock_of_a_collaborator_does_not_disqualify_the_test(self):
        login = 'from unittest.mock import patch\n' + LOGIN_TEST.replace(
            '    def test_login(self):', '    @patch("app.VERSION", 2)\n    def test_login(self):')
        code, report = self.replay(dict(base={}, head={**ADD_FIX, LOGIN: login}, claim='add adds'))
        self.assertEqual((code, report['result']), (0, 'PASS'), report)

    def test_a_second_observation_outside_the_guard_can_establish_the_fix(self):
        head = {'calc.py': 'def add(a, b):\n    if (a, b) == (0, 0):\n        return 0\n    return a + b\n',
                CALC_TEST: unit('self.assertEqual(calc.add(0, 0), 0)\n        self.assertEqual(calc.add(2, 3), 5)')}
        code, report = self.replay(dict(base={}, head=head, claim='add adds'))
        self.assertEqual((code, report['result']), (0, 'PASS'), report)
