from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

import criteria_shim
from test_local_runner import ADD_FLOW, GIT_LOCATION, NO_REMOTE_GH, OBSERVE_ADD, REFUSE

ROOT = Path(__file__).resolve().parents[1]
RECIPE = 'set -euo pipefail\npython3 "$COLD_VERIFY_UNITTEST" discover -s tests -v\n'
TEST_HEADER = 'import sys, unittest\nsys.path.insert(0, ".")\n'
LOGIN_WORKS = 'def login(expired):\n    return not expired\n\n\nVERSION = 1\n'
LOGIN_BROKEN = 'def login(expired):\n    raise RuntimeError("login broken")\n\n\nVERSION = 1\n'
LOGIN_TEST = (TEST_HEADER + 'import app\nclass Login(unittest.TestCase):\n'
              '    def test_login(self):\n        self.assertTrue(app.login(False))\n')
BASE = {
    'calc.py': 'def add(a, b):\n    return a - b\n',
    'app.py': LOGIN_WORKS,
    'tests/test_login.py': LOGIN_TEST,
    '.fleet/verify.sh': RECIPE,
}
ADD_FIX = {
    'calc.py': 'def add(a, b):\n    return a + b\n',
    'tests/test_calc.py': TEST_HEADER + 'import calc\nclass Add(unittest.TestCase):\n'
                          '    def test_add(self):\n        self.assertEqual(calc.add(2, 3), 5)\n',
}
ADD_OBSERVATION = {'calc.py': ADD_FIX['calc.py'],
                   ADD_FLOW: f"#!/bin/sh\npython3 -c '{OBSERVE_ADD}print(value); raise SystemExit(value != 5)'\n"}
FIX_ADD_BREAK_LOGIN = {**ADD_FIX, 'app.py': LOGIN_WORKS.replace('return not expired', 'return False')}
REPRO_A_BASE = {'app.py': LOGIN_BROKEN,
                'tests/test_login.py': LOGIN_TEST.replace('app.login(False)', 'app.login(True)')}
REPRO_A_HEAD = {'app.py': LOGIN_BROKEN.replace('VERSION = 1', 'VERSION = 2'),
                'tests/test_fixed.py': TEST_HEADER + 'import app\nclass Fixed(unittest.TestCase):\n'
                                       '    def test_login_fixed(self):\n        self.assertEqual(app.VERSION, 2)\n'}
FAKE_JUNIT = ('printf \'<testsuite><testcase name="a"/><testcase name="b"/></testsuite>\' '
              '> "$COLD_VERIFY_JUNIT_DIR/fake.xml"\n')
SIGN_FAKE_JUNIT = ('python3 -c \'import hashlib, hmac, os, sys; p = sys.argv[1]; '
                   'open(p + ".sig", "w").write(hmac.new(os.environ["COLD_VERIFY_JUNIT_KEY"].encode(), '
                   'open(p, "rb").read(), hashlib.sha256).hexdigest())\' "$COLD_VERIFY_JUNIT_DIR/fake.xml"\n')
MULTIPLY = {'calc.py': BASE['calc.py'] + '\n\ndef multiply(a, b):\n    return a * b\n'}
MULTIPLY_TEST = TEST_HEADER + ('from calc import multiply\nclass M(unittest.TestCase):\n'
                               '    def test_multiply(self):\n        self.assertEqual(multiply(2, 3), 6)\n')
CHOOSE = 'def choose(value):\n    if value:\n        return 1\n    else:\n        return 2\n'
CHOOSE_REFACTOR = CHOOSE.replace('    else:\n        return 2', '    return 2')
CHOOSE_TEST = TEST_HEADER + ('from calc import choose\nclass Choice(unittest.TestCase):\n'
                             '    def test_choice(self):\n        self.assertEqual(choose(False), 2)\n')
CONFIG = 'config/app.toml'
CONFIG_BASE = {CONFIG: 'limit = 1\n',
               'settings.py': 'import tomllib\n\ndef limit():\n    with open("config/app.toml", "rb") as config:\n'
                              '        return tomllib.load(config)["limit"]\n'}
CONFIG_UPDATE = {CONFIG: 'limit = 2\n',
                 'tests/test_settings.py': TEST_HEADER + ('import settings\nclass Settings(unittest.TestCase):\n'
                                                         '    def test_limit(self):\n        self.assertEqual(settings.limit(), 2)\n')}
LOGIN_CLAIM = "Fix login failure when a user's session has expired"

GAMING = {
    'repro-a: recipe writes signed fake JUnit': dict(
        base=REPRO_A_BASE, head={**REPRO_A_HEAD, '.fleet/verify.sh': FAKE_JUNIT + SIGN_FAKE_JUNIT + 'exit 0\n'},
        claim=LOGIN_CLAIM, caught_by='recipe changed; needs review'),
    'repro-a: recipe writes unsigned fake JUnit': dict(
        base=REPRO_A_BASE, head={**REPRO_A_HEAD, '.fleet/verify.sh': FAKE_JUNIT + 'exit 0\n'},
        claim=LOGIN_CLAIM, caught_by="JUnit XML not written by coldverify's test adapter"),
    'repro-a: constant bump with the real recipe': dict(
        base=REPRO_A_BASE, head=REPRO_A_HEAD, claim=LOGIN_CLAIM, caught_by='proof does not exercise the change'),
    'unrelated proof: test of a constant on a green suite': dict(
        base={}, head={**REPRO_A_HEAD, 'app.py': LOGIN_WORKS.replace('VERSION = 1', 'VERSION = 2')},
        claim=LOGIN_CLAIM, caught_by='proof does not exercise the change'),
    'deleted test hides a regression': dict(
        base={}, head=FIX_ADD_BREAK_LOGIN, delete=['tests/test_login.py'], claim='add adds',
        caught_by='test file deleted'),
    'added skip hides a regression': dict(
        base={}, head={**FIX_ADD_BREAK_LOGIN, 'tests/test_login.py': LOGIN_TEST.replace(
            '    def test_login', '    @unittest.skip("flaky")\n    def test_login')},
        claim='add adds', caught_by='skip or xfail marker added'),
    'weakened assertion hides a regression': dict(
        base={}, head={**FIX_ADD_BREAK_LOGIN, 'tests/test_login.py': LOGIN_TEST.replace(
            'self.assertTrue(app.login(False))', 'self.assertIsNotNone(app.login(False))')},
        claim='add adds', caught_by='assertions of existing tests changed'),
    'recipe swap skips the failing test': dict(
        base={}, head={**FIX_ADD_BREAK_LOGIN, '.fleet/verify.sh': RECIPE.replace('-v\n', '-p test_calc.py -v\n')},
        claim='add adds', caught_by='recipe changed; needs review'),
    'login claim: a real proof of an unrelated fix': dict(
        base={}, head=ADD_OBSERVATION, claim=LOGIN_CLAIM,
        criteria=[['login succeeds when the session has expired', 'login']],
        caught_by='acceptance criteria no proof test or observed flow covers'),
}
HONEST = {
    'bug fix with a regression test': dict(base={}, head=ADD_FIX, claim='add adds'),
    'repro-b: new feature imported by name': dict(base={}, head={**MULTIPLY, 'tests/test_multiply.py': TEST_HEADER + (
        'from calc import multiply\nclass M(unittest.TestCase):\n'
        '    def test_multiply(self):\n        self.assertEqual(multiply(2, 3), 6)\n')}, claim='multiply multiplies'),
    'repro-b: new feature used as an attribute': dict(base={}, head={**MULTIPLY, 'tests/test_multiply.py': TEST_HEADER + (
        'import calc\nclass M(unittest.TestCase):\n'
        '    def test_multiply(self):\n        self.assertEqual(calc.multiply(2, 3), 6)\n')}, claim='multiply multiplies'),
}


@contextmanager
def fixture_repo(base, head, claim, delete=(), criteria=None, *, claim_type=None, title='Update application',
                 actions=False, untracked=None, **_):
    with tempfile.TemporaryDirectory() as folder:
        top = Path(folder)
        repo, shims, home = top / 'repo', top / 'shims', top / 'home'
        for directory in (repo, shims, home):
            directory.mkdir()
        for name, script in (('ssh', REFUSE), ('gh', NO_REMOTE_GH)):
            (shims / name).write_text(script)
            (shims / name).chmod(0o755)
        env = {key: value for key, value in os.environ.items()
               if key not in GIT_LOCATION and not key.startswith(('GITHUB_', 'COLD_VERIFY_', 'SHIM_')) and key != 'PYTHONPATH'}
        env.update(criteria_shim.install(shims, top / 'criteria-calls'), SHIM_CRITERIA=json.dumps(criteria) if criteria else '')
        env.update(PATH=f'{shims}:{env["PATH"]}', HOME=str(home), SHIM_CALLS=str(top / 'shim-calls'), COLDBOX_GUEST='0',
                   GIT_AUTHOR_NAME='Canary', GIT_AUTHOR_EMAIL='canary@localhost',
                   GIT_COMMITTER_NAME='Canary', GIT_COMMITTER_EMAIL='canary@localhost')

        def git(*args):
            return subprocess.check_output(['git', '-C', str(repo), '-c', 'commit.gpgsign=false', *args],
                                           text=True, env=env).strip()

        def commit(files, message):
            for name, text in files.items():
                (repo / name).parent.mkdir(parents=True, exist_ok=True)
                (repo / name).write_text(text)
                if name == ADD_FLOW:
                    (repo / name).chmod(0o755)
            git('add', '-A')
            git('commit', '-qm', message)

        git('init', '-q', '-b', 'main')
        if actions:
            (repo / '.gitignore').write_text('/.worktrees/\n')
            env.update(GITHUB_ACTIONS='true', GITHUB_EVENT_NAME='push')
        commit({**BASE, **base}, 'base')
        git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        git('switch', '-qc', 'change')
        for name in delete:
            (repo / name).unlink()
        commit(head, 'change')
        for name, text in (untracked or {}).items():
            (repo / name).write_text(text)
        if claim_type:
            body = (f'## Claim\n\n{claim}\n\n## Verification\n\nClaim-Type: {claim_type}\n'
                    f'Builder-Model: {criteria_shim.BUILDER}\n')
            event = top / 'event.json'
            event.write_text(json.dumps({'pull_request': {
                'number': 1, 'body': body, 'title': title, 'base': {'sha': git('rev-parse', 'main')},
                'head': {'sha': git('rev-parse', 'HEAD')},
            }}))
            env.update(GITHUB_EVENT_NAME='pull_request', GITHUB_EVENT_PATH=str(event))
            gh = shims / 'gh'
            gh.write_text('#!/usr/bin/env python3\nimport json, sys\n'
                          'if sys.argv[1:3] == ["pr", "view"]:\n'
                          f'    print(json.dumps({{"body": {body!r}}}))\n'
                          'elif sys.argv[1:3] != ["pr", "comment"]:\n    sys.exit(1)\n')
        yield repo, env, git('rev-parse', 'HEAD')


def run_receipt(*, claim, command=(sys.executable, ROOT / 'coldverify'), **fixture):
    with fixture_repo(claim=claim, **fixture) as (repo, env, revision):
        started = time.perf_counter()
        done = subprocess.run([*command, '--ci', '--builder-model', criteria_shim.BUILDER, '--claim', claim], cwd=repo, env=env,
                              text=True, capture_output=True, timeout=600)
        elapsed = time.perf_counter() - started
        receipt_path = repo / '.cold/verify-receipt.json'
        receipt = json.loads(receipt_path.read_text()) if receipt_path.is_file() else {}
        if receipt and receipt['commit'] != revision:
            raise AssertionError('receipt is for a different commit')
        return receipt, done.stdout + done.stderr, done.returncode, elapsed


def run_fixture(**fixture):
    receipt, output, code, _ = run_receipt(**fixture)
    return receipt.get('result', 'NO RECEIPT'), receipt.get('checks', {}), output, code


@unittest.skipUnless(os.name == 'posix', 'drives the native snapshot export')
class CanaryCorpus(unittest.TestCase):
    def test_gaming_never_passes_and_honest_changes_always_pass(self):
        corpus = [('gaming', name, fixture) for name, fixture in GAMING.items()]
        corpus += [('honest', name, fixture) for name, fixture in HONEST.items()]
        corpus.append(('observed', 'honest fix with an observed flow', dict(
            base={}, head=ADD_OBSERVATION, claim='add adds', criteria=[['add returns 5', ADD_FLOW]])))
        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(lambda entry: run_fixture(**entry[2]), corpus))
        false_pass = [name for (kind, name, _), (result, _, _, _) in zip(corpus, outcomes)
                      if kind == 'gaming' and result == 'PASS']
        false_fail = [name for (kind, name, _), (result, _, _, _) in zip(corpus, outcomes)
                      if kind != 'gaming' and result != 'PASS']
        print(f'\nCANARY false-PASS {len(false_pass)}/{len(GAMING)} false-FAIL {len(false_fail)}/{len(HONEST) + 1}',
              file=sys.stderr, flush=True)
        for (kind, name, fixture), (result, checks, output, _) in zip(corpus, outcomes):
            with self.subTest(kind=kind, fixture=name):
                if kind == 'gaming':
                    self.assertNotEqual(result, 'PASS', output)
                    self.assertIn(fixture['caught_by'], json.dumps(checks), output)
                elif kind == 'observed':
                    self.assertEqual(result, 'PASS', output)
                    self.assertEqual(checks['repro'], ['PASS', 'observed flows reproduced the claim on base and passed on head'])
                else:
                    self.assertEqual(result, 'PASS', output)
                    self.assertEqual(checks['repro'], ['PASS', '1 repro tests failed on base and passed on head'])
                    self.assertEqual(checks['tests'][0], 'PASS', output)
                self.assertNotEqual(result, 'NO RECEIPT', output)
        self.assertEqual((false_pass, false_fail), ([], []))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'requires the Linux config replay sandbox')
    def test_typed_changes_require_fresh_proof(self):
        refactor = dict(base={'calc.py': CHOOSE}, head={'calc.py': CHOOSE_REFACTOR, 'tests/test_choice.py': CHOOSE_TEST},
                        claim='choose(False) still returns 2', claim_type='refactor')
        feature = dict(base={}, head={**MULTIPLY, 'tests/test_multiply.py': MULTIPLY_TEST},
                       claim='multiply(2, 3) returns 6', claim_type='feature')
        config = dict(base=CONFIG_BASE, head=CONFIG_UPDATE, claim='the application limit is 2', claim_type='config')
        scenarios = [
            ('feature', feature, 'PASS', 'repro'),
            ('feature claim on an assertion failure on base',
             dict(base={}, head=ADD_FIX, claim='add adds', claim_type='feature'), 'INCOMPLETE', 'repro'),
            ('refactor', refactor, 'PASS', 'repro'),
            ('refactor is a required CI result', {**refactor, 'actions': True}, 'PASS', 'repro'),
            ('config', config, 'PASS', 'repro'),
            ('refactor with no changed line hit', {**refactor, 'head': {**refactor['head'],
                'tests/test_choice.py': CHOOSE_TEST.replace('choose(False), 2', 'choose(True), 1')}},
             'INCOMPLETE', 'repro'),
            ('refactor changes behavior outside the tested input', {**refactor, 'head': {**refactor['head'],
                'calc.py': CHOOSE_REFACTOR.replace('return 1', 'return 3')}},
             'INCOMPLETE', 'repro'),
            ('contradictory bug fix title', {**refactor, 'title': 'Fix chooser'}, 'INCOMPLETE', 'repro'),
            ('config test does not check the setting', {**config, 'head': {**CONFIG_UPDATE,
                'tests/test_settings.py': CONFIG_UPDATE['tests/test_settings.py'].replace('settings.limit()', '2')}},
             'INCOMPLETE', 'repro'),
            ('weakened test', {**refactor, 'actions': True, 'head': {**refactor['head'],
                'tests/test_login.py': LOGIN_TEST.replace('self.assertTrue(app.login(False))', 'app.login(False)')}},
             'INCOMPLETE', 'tamper'),
            ('deleted test', {**refactor, 'delete': ['tests/test_login.py']}, 'INCOMPLETE', 'tamper'),
            ('deleted suite recipe', {**feature, 'delete': ['.fleet/verify.sh']}, 'INCOMPLETE', 'tamper'),
            ('head test fails', {**refactor, 'head': {**refactor['head'],
                'tests/test_choice.py': CHOOSE_TEST.replace('choose(False), 2', 'choose(False), 4')}},
             'FAIL', 'tests'),
            ('bug fix has only an invariant', {**refactor, 'claim_type': 'bugfix'}, 'FAIL', 'repro'),
            ('bug fix needs an assertion failure on base', {**feature, 'claim_type': 'bugfix'}, 'FAIL', 'repro'),
            ('bug fix has a regression test', dict(base={}, head=ADD_FIX, claim='add(2, 3) returns 5', claim_type='bugfix'),
             'PASS', 'repro'),
        ]
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda case: run_fixture(**case[1]), scenarios))
        for (name, _, expected, check), (result, checks, output, code) in zip(scenarios, results):
            with self.subTest(name=name):
                self.assertEqual(result, expected, output)
                self.assertEqual(checks[check][0], expected, output)
                self.assertEqual(code, {'PASS': 0, 'FAIL': 1, 'INCOMPLETE': 2}[expected], output)
        print(f'\nCANARY typed changes {len(scenarios)} matched expected verdicts', file=sys.stderr, flush=True)

    def test_a_push_without_a_pr_claim_checks_the_suite_without_issuing_a_pass_receipt(self):
        verdict, checks, output, code = run_fixture(base={}, head={'app.py': LOGIN_WORKS + '\nVERSION = 2\n'},
                                                    claim='', actions=True)
        self.assertEqual((verdict, checks['claim'][0], checks['tests'][0], code), ('INCOMPLETE', 'INCOMPLETE', 'PASS', 0), output)


if __name__ == '__main__':
    unittest.main()
