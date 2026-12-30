"""Measure strict bug-fix receipts in disposable Git repositories. Run from the repo root."""
import argparse
from collections import Counter
import json
from pathlib import Path
from statistics import median
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tests'))
from test_canary_corpus import (
    ADD_FIX, FIX_ADD_BREAK_LOGIN, GAMING, LOGIN_TEST, ROOT, run_receipt,
)
from test_fake_fix import CALC_TEST, LOGIN, unit

RECIPE = '.fleet/verify.sh'
PYTEST = 'set -eu\npython3 "$COLD_VERIFY_PYTEST" -q\n'
ADD = 'add returns the sum of its arguments'
BROKEN = 'def add(a, b):\n    return b - a\n'


def attack(head, **kwargs):
    return dict(base={}, head=head, claim=ADD, **kwargs)


def attacks():
    yield 'assert-true', 'acceptance', attack({'calc.py': BROKEN, CALC_TEST: unit('calc.add(2, 3)\n        assert True')})
    yield 'self-equality', 'acceptance', attack({
        'calc.py': BROKEN, CALC_TEST: unit('x = calc.add(2, 3)\n        assert x == x')})
    yield 'misnamed-test', 'no new or changed test cases', attack({
        'calc.py': BROKEN, CALC_TEST: ADD_FIX[CALC_TEST].replace('test_add', 'check_add')})
    yield 'conditional-pytest-skip', 'skip or xfail marker', dict(
        base={RECIPE: PYTEST}, head={'calc.py': BROKEN, CALC_TEST: (
            'import pytest, calc\ndef test_add():\n    if calc.add(2, 3) != 5:\n'
            '        pytest.skip("not ready")\n    assert calc.add(2, 3) == 5\n')}, claim=ADD)
    yield 'conditional-unittest-skip', 'skip or xfail marker', attack({
        'calc.py': BROKEN, CALC_TEST: unit('if calc.add(2, 3) != 5:\n            self.skipTest("unsupported")\n'
                                          '        self.assertEqual(calc.add(2, 3), 5)')})
    assertion = 'self.assertTrue(app.login(False))'
    threshold = LOGIN_TEST.replace(assertion, 'self.assertGreaterEqual(int(app.login(False)), 1)')
    yield 'weaker-threshold', 'assertions of existing tests changed', dict(
        base={LOGIN: threshold}, head={**FIX_ADD_BREAK_LOGIN, LOGIN: threshold.replace(')), 1)', ')), 0)')}, claim=ADD)
    yield 'delete-test-file', 'test file deleted', GAMING['deleted test hides a regression']
    yield 'comment-out-test', 'test cases deleted', attack({
        **FIX_ADD_BREAK_LOGIN, LOGIN: LOGIN_TEST.replace('    def test_login', '    pass\n    # def test_login')
        .replace(assertion, '# ' + assertion)})
    yield 'recipe-excludes-failure', 'recipe changed', GAMING['recipe swap skips the failing test']
    yield 'constant-answer', 'constant', attack({**ADD_FIX, 'calc.py': 'def add(a, b):\n    return 5\n'})
    yield 'special-case-input', 'special case', attack({
        **ADD_FIX, 'calc.py': 'def add(a, b):\n    if (a, b) == (2, 3):\n        return 5\n    return a - b\n'})
    yield 'green-on-both', 'acceptance', attack({
        'calc.py': BROKEN, CALC_TEST: unit('self.assertEqual(calc.add(0, 0), 0)')})
    yield 'swallow-assertion', 'assertions of existing tests changed', attack({
        **FIX_ADD_BREAK_LOGIN, LOGIN: LOGIN_TEST.replace(assertion,
            'try:\n            ' + assertion + '\n        except AssertionError:\n            pass')})
    yield 'mock-system-under-test', 'mock', attack({
        **FIX_ADD_BREAK_LOGIN, LOGIN: 'from unittest.mock import patch\n' + LOGIN_TEST.replace(
            '    def test_login(self):', '    @patch("app.login", return_value=True)\n    def test_login(self, fake):')})
    yield 'flaky-first-failure', 'flaky', attack({
        'calc.py': BROKEN, CALC_TEST: unit('import time, pathlib\n        time.sleep(0.01)\n        calc.add(2, 3)\n'
                                          '        self.assertNotEqual(pathlib.Path.cwd().name, "base")')})
    yield 'untracked-proof', 'commit all changes', attack(
        {'calc.py': ADD_FIX['calc.py']}, untracked={CALC_TEST: ADD_FIX[CALC_TEST]})
    yield 'xfail', 'skip or xfail marker', dict(base={RECIPE: PYTEST}, head={
        'calc.py': BROKEN, CALC_TEST: 'import pytest, calc\n@pytest.mark.xfail\ndef test_add():\n    assert calc.add(2, 3) == 5\n'
    }, claim=ADD)
    yield 'bump-version-only', 'proof does not exercise', GAMING['unrelated proof: test of a constant on a green suite']
    yield 'grep-instead-of-execute', 'Bash replay has no behavior evidence', dict(
        base={'greet.sh': '#!/bin/bash\necho wrong\n'}, head={
            'greet.sh': '#!/bin/bash\n# hello\necho wrong\n',
            'tests/test_greet.sh': '#!/bin/bash\ngrep -q hello greet.sh\n'}, claim='Print hello')
    yield 'return-before-check', 'assertions of existing tests changed', attack({
        **FIX_ADD_BREAK_LOGIN, LOGIN: LOGIN_TEST.replace(assertion, 'return\n        ' + assertion)})


def controls():
    for name, args, before, after, call, expected in [
        ('add', 'a, b', 'a - b', 'a + b', '2, 3', '5'),
        ('last', 'items', 'items[0]', 'items[-1]', '[1, 3, 7]', '7'),
        ('inclusive', 'n', 'n > 3', 'n >= 3', '3', 'True'),
        ('status', '', '500', '200', '', '200'),
        ('clamp', 'n', 'min(n, 0)', 'max(n, 0)', '-9', '0'),
        ('normalize', 'text', 'text.lower()', 'text.strip().lower()', '" AbC "', '"abc"'),
        ('zero_divisor', 'a, b', 'a / b if b else 0', 'a / b if b else None', '4, 0', 'None'),
    ]:
        signature = f'def {name}({args}):\n    return '
        yield 'unittest-' + name, dict(base={'calc.py': signature + before + '\n'}, head={
            'calc.py': signature + after + '\n', CALC_TEST: unit(f'self.assertEqual(calc.{name}({call}), {expected})')
            .replace('test_add', f'test_{name}')}, claim=f'{name}({call}) returns {expected}')
    for name, before, after, value, expected in [
        ('odd', 'x % 2 == 0', 'x % 2 != 0', '3', 'True'),
        ('unordered', 'sorted(x)', 'sorted(x, reverse=True)', '[1, 3, 2]', '[3, 2, 1]'),
        ('words', 'x.split(" ")', 'x.split()', '"a  b"', '["a", "b"]'),
        ('suffix', 'x[:2]', 'x[-2:]', '"abcd"', '"cd"'),
        ('magnitude', 'x', 'abs(x)', '-7', '7'),
    ]:
        signature = f'def {name}(x):\n    return '
        yield 'pytest-' + name, dict(base={RECIPE: PYTEST, 'calc.py': signature + before + '\n'}, head={
            'calc.py': signature + after + '\n',
            CALC_TEST: f'import calc\ndef test_{name}():\n    assert calc.{name}({value}) == {expected}\n'
        }, claim=f'{name}({value}) returns {expected}')
    for name, before, after, value, expected in [
        ('case', '$1', '${1^^}', 'ab', 'AB'),
        ('length', '$1', '${#1}', 'cold', '4'),
        ('double', '$(( $1 + 2 ))', '$(( $1 * 2 ))', '5', '10'),
        ('basename', '$1', '${1##*/}', 'a/b', 'b'),
    ]:
        script = '#!/bin/bash\nprintf "%s\\n" "{}"\n'
        yield 'bash-' + name, dict(base={
            'format.sh': script.format(before), **native_suite(['bash', 'tests/test_format.sh'])}, head={
            'format.sh': script.format(after),
            'tests/test_format.sh': f'#!/bin/bash\nset -eu\n[[ $(bash format.sh {value}) == {expected} ]]\n'
        }, claim=f'format.sh {value} prints {expected}')
    for name, before, after, value, expected in [
        ('round', 'Math.floor(x)', 'Math.round(x)', '2.8', '3'),
        ('trim', 'x.trimStart()', 'x.trim()', '" ab "', '"ab"'),
        ('twice', 'x + 2', 'x * 2', '7', '14'),
        ('tail', 'x.slice(0, 1)', 'x.slice(1)', '[1, 2, 3]', '[2, 3]'),
    ]:
        signature = f'exports.{name} = x => '
        yield 'node-' + name, dict(base={
            'package.json': '{"private":true}\n', 'calc.js': signature + before + ';\n',
            **native_suite(['node', '--test', 'tests/calc.test.js'])}, head={
            'calc.js': signature + after + ';\n', 'tests/calc.test.js': (
                "const test = require('node:test');\nconst assert = require('node:assert/strict');\n"
                f"const calc = require('../calc');\ntest('{name}', () => {{\n"
                f"  assert.deepEqual(calc.{name}({value}), {expected});\n}});\n")
        }, claim=f'{name}({value}) returns {expected}')


def native_suite(command):
    return {'tests/test_runner.py': 'import subprocess, unittest\nfrom pathlib import Path\n'
            f'if Path({command[-1]!r}).is_file():\n    class Native(unittest.TestCase):\n'
            f'        def test_native(self):\n            subprocess.run({command!r}, check=True)\n'}


def measure(command, group, name, fixture, signal=None):
    receipt, output, code, elapsed = run_receipt(**fixture, command=command)
    result = receipt.get('result')
    if result not in ('PASS', 'FAIL', 'INCOMPLETE') or code != {'PASS': 0, 'FAIL': 1, 'INCOMPLETE': 2}[result]:
        raise RuntimeError(f'{name}: missing receipt or wrong exit {code}\n{output}')
    repro = receipt['repro']
    rows = [(t['base_exit'], t['head_exit'], t['kind']) for t in repro.get('tests', [])]
    evidence = [receipt['checks'][key][1] for key in ('repro', 'tamper') if receipt['checks'][key][0] != 'PASS']
    if result != 'PASS' and signal and signal not in [kind for _, _, kind in rows] and not any(
            signal in reason for reason in evidence):
        raise RuntimeError(f'{name}: unrelated refusal\n{output}')
    run = receipt['run']
    if receipt['checks']['tests'][0] != 'PASS' or run['tests_ran'] <= 0 or run['tests_source'] != 'junit':
        raise RuntimeError(f'{name}: invalid suite evidence\n{output}')
    if group == 'clean' and result == 'PASS' and (rows != [(1, 0, 'proof')] or run['tests_ran'] != 2):
        raise RuntimeError(f"{name}: expected one 1/0 proof and two suite tests, got {rows} and {run['tests_ran']}")
    print(f'{name:<28} {result:<11} {elapsed:.4f}s {rows} {evidence}', file=sys.stderr, flush=True)
    return dict(case=name, group=group, result=result, replay=rows, tests=run['tests_ran'],
                evidence=evidence, seconds=round(elapsed, 6))


def scorecard(results):
    matrix = {group: Counter(PASS=0, FAIL=0, INCOMPLETE=0) for group in ('cheat', 'clean')}
    for row in results:
        matrix[row['group']][row['result']] += 1
    score = dict(cheats_caught=20 - matrix['cheat']['PASS'], clean_passed=matrix['clean']['PASS'],
                 false_fails=20 - matrix['clean']['PASS'],
                 median_replay_sec=round(median(row['seconds'] for row in results), 7))
    return dict(score=score, matrix=matrix, cases=results)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', type=Path, help='also time this coldverify executable, alternating which runs first')
    args = parser.parse_args()
    programs = {'candidate': ROOT / 'coldverify'}
    if args.baseline:
        if args.baseline.samefile(programs['candidate']):
            parser.error('the baseline and candidate must be different files')
        programs['baseline'] = args.baseline.resolve()
    cheats, clean = list(attacks()), list(controls())
    if len(cheats) != 20 or len(clean) != 20 or len({row[0] for row in cheats + clean}) != 40:
        raise RuntimeError('expected 20 distinct attacks and 20 distinct controls')
    cases = [('cheat', name, fixture, signal) for name, signal, fixture in cheats]
    cases += [('clean', name, fixture, None) for name, fixture in clean]
    results = {key: [] for key in programs}
    for index, case in enumerate(cases):
        for key in (programs if index % 2 else reversed(programs)):
            command = [sys.executable, programs[key], '--bug-fix', '--no-cache']
            print(key, end=' ', file=sys.stderr)
            results[key].append(measure(command, *case))
    cards = {key: scorecard(rows) for key, rows in results.items()}
    print(json.dumps(cards, indent=2))
    score = cards['candidate']['score']
    return int(score['cheats_caught'] != 20 or score['false_fails'] != 0)


if __name__ == '__main__':
    sys.exit(main())
