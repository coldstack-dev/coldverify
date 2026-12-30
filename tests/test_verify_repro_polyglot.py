import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_verify_repro_languages import outcomes, repro

FAKE_JEST = r'''#!/usr/bin/env python3
import json, os, pathlib, re, shutil, sys
args = sys.argv[1:]
option = lambda flag: next((arg.split('=', 1)[1] for arg in args if arg.startswith(flag + '=')), None)
test = pathlib.Path(args[args.index('--runTestsByPath') + 1]).read_text()
source = next(pathlib.Path(name) for name in ('calc.js', 'src/calc.js', 'app/[id]/calc.js', 'calc.ts') if pathlib.Path(name).exists()).resolve()
original = source.read_bytes()
text = original.decode()
selected = args[args.index('-t') + 1] != '(?!)'
skipped = '.skip(' in test
config = pathlib.Path('jest.config.js')
swapped = option('--config') is None and config.exists() and 'swap.js' in config.read_text()
if pathlib.Path('fixture.json').exists():
    fixed = json.loads(pathlib.Path('fixture.json').read_text())['value'] == 2
else:
    fixed = 'a + b' in text and 'b = -b' not in text
status = 'pending' if skipped or not selected else 'passed' if fixed else 'failed'
case = {'title': 'adds two numbers', 'status': status,
        'failureDetails': [{'matcherResult': {'pass': False}}] if status == 'failed' else []}
pathlib.Path(args[args.index('--outputFile') + 1]).write_text(json.dumps({'testResults': [{'assertionResults': [case]}]}))
if '// replace checkout ' in test and status == 'passed' and not option('--coverageDirectory'):
    root, outside = pathlib.Path.cwd(), pathlib.Path(re.search(r'// replace checkout (\S+)', test)[1])
    shutil.copytree(root, outside / 'copy', ignore=lambda folder, names: [name for name in names if name.startswith('.git')])
    root.rename(root.with_name('moved'))
    root.symlink_to(outside / 'copy')
    states = {name: [info.st_mode, info.st_ctime_ns] for name in ('.', 'calc.js') for info in [os.stat(outside / 'copy' / name)]}
    (outside / 'states.json').write_text(json.dumps(states))
if option('--coverageDirectory'):
    ran = int(selected and status == 'passed')
    lines = text.split('\n')
    point = lambda line, column: {'line': line + 1, 'column': column}
    exports = [index for index, line in enumerate(lines) if re.match(r'exports\.\w+ = \(\) => \d;$', line)]
    if exports:
        called = next(index for index in exports if re.match(r'exports\.(\w+)', lines[index])[1] + '()' in test)
        credited = exports[1 - exports.index(called)] if swapped else called
        entry = {'path': str(source), 's': {str(n): ran if index == credited else 0 for n, index in enumerate(exports)},
                 'f': {str(n): ran if index == credited else 0 for n, index in enumerate(exports)},
                 'statementMap': {str(n): {'start': point(index, 0), 'end': point(index, len(lines[index]))}
                                  for n, index in enumerate(exports)},
                 'fnMap': {str(n): {'name': f'(anonymous_{n})',
                                    'decl': {'start': point(index, 16), 'end': point(index, 17)},
                                    'loc': {'start': point(index, 22), 'end': point(index, 23)}} for n, index in enumerate(exports)}}
    else:
        collected = json.loads(option('--config') or '{}').get('collectCoverageFrom')
        ran = int(ran and 'add(' in test and ("'../decoy'" not in test or collected != ['calc.js']))
        top = next(index for index, line in enumerate(lines) if 'function add' in line)
        end = next(index for index, line in enumerate(lines) if index > top and line.startswith('}'))
        body = [index for index in range(top + 1, end) if lines[index].strip()]
        name = lines[top].index('add')
        entry = {'path': str(source), 's': {str(n): ran for n in range(len(body))}, 'f': {'0': ran},
                 'statementMap': {str(n): {'start': point(index, len(lines[index]) - len(lines[index].lstrip())),
                                           'end': point(index, len(lines[index]))} for n, index in enumerate(body)},
                 'fnMap': {'0': {'name': 'add', 'decl': {'start': point(top, name), 'end': point(top, name + 3)},
                                 'loc': {'start': point(top, lines[top].index('{')), 'end': point(end, 1)}}}}
    if '// rewrite and restore' in test and selected:
        mode = os.stat(source).st_mode
        os.chmod(source, 0o644)
        source.write_bytes(original.replace(b'a + b', b'b + a'))
        source.write_bytes(original)
        os.chmod(source, mode)
    if '// swap directory' in test and selected:
        root, folder = pathlib.Path.cwd(), source.parent
        mode = os.stat(root).st_mode
        os.chmod(root, mode | 0o700)
        folder.rename(root / 'src.orig')
        folder.mkdir()
        (folder / 'calc.js').write_bytes(original)
        shutil.rmtree(folder)
        (root / 'src.orig').rename(folder)
        os.chmod(root, mode)
    folder = pathlib.Path(option('--coverageDirectory'))
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'coverage-final.json').write_text(json.dumps({str(source): entry}))
sys.exit(status == 'failed')
'''
FAKE_PLAYWRIGHT = r'''#!/usr/bin/env python3
import json, os, pathlib, re, sys
args = sys.argv[1:]
pattern = args[args.index('--') + 1]
root = pathlib.Path.cwd().resolve()
spec, = [path for path in root.rglob('*.spec.js') if 'node_modules' not in path.parts and re.search(pattern, str(path), re.I)]
test = spec.read_text()
status = 'skipped' if '.skip(' in test else 'passed' if 'a + b' in pathlib.Path('calc.js').read_text() else 'failed'
errors = [{'message': 'Error: \x1b[2mexpect(\x1b[22mreceived).toBe(expected)'}] if status == 'failed' else []
file = 'legacy/calc.spec.js' if '// wrong file' in test else spec.relative_to(root).as_posix()
code = re.sub(r'(?s)/\*.*?\*/', lambda match: '\n' * match[0].count('\n'), test)
specs = [(line, {'title': 'adds two numbers', 'file': file, 'line': number + 1,
                 'tests': [{'results': [{'status': status, 'errors': errors}]}]})
         for number, line in enumerate(code.split('\n')) if "test('adds two numbers'" in line]
report = {'config': {'rootDir': str(root)}, 'errors': [], 'suites': [{
    'title': file, 'file': file, 'specs': [entry for line, entry in specs if not line.startswith(' ')],
    'suites': [{'title': 'inner', 'file': file, 'specs': [entry for line, entry in specs if line.startswith(' ')]}]}]}
output = pathlib.Path(os.environ['PLAYWRIGHT_JSON_OUTPUT_NAME'])
if '// symlinked report' in test and status == 'passed':
    elsewhere = output.with_name('elsewhere.json')
    elsewhere.write_text(json.dumps(report))
    output.symlink_to(elsewhere)
else:
    output.write_text(json.dumps(report))
sys.exit(status == 'failed')
'''
TS_SOURCE = 'export function add(a: number, b: number) {\n  return a %s b;\n}\n'
TS_TEST = "import { add } from '../calc';\n\ntest('adds two numbers', () => {\n  expect(add(2, 3)).toBe(5);\n});\n"
JEST_BASE = {'package.json': '{"devDependencies": {"jest": "29.7.0", "ts-jest": "29.1.0"}}\n',
             'node_modules/.bin/jest': FAKE_JEST, 'calc.ts': TS_SOURCE % '-'}
JS_SOURCE = 'function add(a, b) {\n  return a %s b;\n}\nmodule.exports = { add };\n'
JS_TEST = "const { add } = require('../calc');\n\ntest('adds two numbers', () => {\n  expect(add(2, 3)).toBe(5);\n});\n"
JS_BASE = {**{k: v for k, v in JEST_BASE.items() if k != 'calc.ts'}, 'calc.js': JS_SOURCE % '-'}
SWAPPING_CONFIG = {'jest.config.js': "module.exports = { transform: { '\\\\.[jt]s$': './swap.js' } };\n",
                   'swap.js': "module.exports = { process: (src) => ({ code: src.split('\\n').reverse().join('\\n') }) };\n"}
EXPORTS_SOURCE = 'exports.first = () => %d;\nexports.other = () => 2;\n'
EXPORTS_TEST = ("const { other } = require('../calc');\nconst { value } = require('../fixture.json');\n\n"
                "test('adds two numbers', () => {\n  expect(other()).toBe(value);\n});\n")
PLAYWRIGHT_TEST = ("const { test, expect } = require('@playwright/test');\nconst { add } = require('../calc');\n\n"
                   "test('adds two numbers', async () => {\n  expect(add(2, 3)).toBe(5);\n});\n")
PLAYWRIGHT_BASE = {'package.json': '{"devDependencies": {"@playwright/test": "1.48.0"}}\n',
                   'node_modules/.bin/playwright': FAKE_PLAYWRIGHT, 'calc.js': 'exports.add = (a, b) => a - b;\n'}
EXECUTABLE = {'node_modules/.bin/jest', 'node_modules/.bin/playwright'}


def gate(base, head, exercised=True, which=None, executable=()):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder) / 'repo'
        root.mkdir()

        def git(*args):
            return subprocess.check_output(['git', '-C', str(root), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@localhost',
                                            '-c', 'commit.gpgsign=false', *args], stderr=subprocess.DEVNULL, text=True).strip()

        def commit(files, message, executable=()):
            for name, text in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text)
            for name in (*EXECUTABLE.intersection(files), *executable):
                (root / name).chmod(0o755)
            git('add', '-A')
            git('commit', '-qm', message)
            return git('rev-parse', 'HEAD')

        git('init', '-q', '-b', 'main')
        start = commit(base, 'base')
        git('switch', '-qc', 'fix/add')
        end = commit(head, 'Fix add', executable)
        node = shutil.which('node')
        found = which or (lambda name, *args, **kwargs: (node or '/usr/bin/node') if name == 'node' else real(name, *args, **kwargs))
        with (patch.dict('os.environ', {'GIT_DIR': '/nonexistent/cold-repro-git'}),
              patch.object(shutil, 'which', side_effect=found)):
            code = repro.gate(root, True, None, ['Fix add', '', start, end], exercised, local=False)
        return code, json.loads((root / '.cold/verify-repro.json').read_text())


real = shutil.which


@unittest.skipUnless(os.name == 'posix', 'the fake runners are Python scripts with a shebang')
class JestTypeScript(unittest.TestCase):
    def test_strict_jest_never_credits_a_changed_typescript_line(self):
        code, receipt = gate(JEST_BASE, {'calc.ts': TS_SOURCE % '+', '__tests__/calc.test.ts': TS_TEST})
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'), receipt)
        self.assertEqual(outcomes(receipt), [('__tests__/calc.test.ts::adds two numbers', 1, 0, 'unproven')])
        self.assertIn('changed TypeScript and JSX lines are never credited', receipt['tests'][0]['head_output'])

    def test_a_line_swapping_transform_never_credits_the_changed_typescript_line(self):
        base = {**JEST_BASE, **SWAPPING_CONFIG, 'calc.ts': EXPORTS_SOURCE % 0, 'fixture.json': '{"value": 0}\n'}
        code, receipt = gate(base, {'calc.ts': EXPORTS_SOURCE % 1, 'fixture.json': '{"value": 2}\n',
                                    '__tests__/calc.test.ts': EXPORTS_TEST})
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'), receipt)
        self.assertEqual(outcomes(receipt), [('__tests__/calc.test.ts::adds two numbers', 1, 0, 'unproven')])

    def test_a_line_swapping_javascript_transform_in_the_jest_config_never_credits_the_wrong_line(self):
        base = {**JS_BASE, **SWAPPING_CONFIG, 'calc.js': EXPORTS_SOURCE % 0, 'fixture.json': '{"value": 0}\n'}
        code, receipt = gate(base, {'calc.js': EXPORTS_SOURCE % 1, 'fixture.json': '{"value": 2}\n',
                                    '__tests__/calc.test.js': EXPORTS_TEST})
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'), receipt)
        self.assertEqual(outcomes(receipt), [('__tests__/calc.test.js::adds two numbers', 1, 0, 'unproven')])
        self.assertIn("without the repository's config, presets or transforms", receipt['tests'][0]['head_output'])

    def test_strict_jest_credits_a_changed_javascript_line_the_test_runs(self):
        code, receipt = gate(JS_BASE, {'calc.js': JS_SOURCE % '+', '__tests__/calc.test.js': JS_TEST})
        self.assertEqual((code, receipt['result']), (0, 'PASS'), receipt)
        self.assertEqual(outcomes(receipt), [('__tests__/calc.test.js::adds two numbers', 1, 0, 'proof')])
        self.assertIn('executed changed line calc.js:2', receipt['tests'][0]['head_output'])

    def test_strict_jest_credits_a_changed_line_in_a_source_folder(self):
        test = JS_TEST.replace("'../calc'", "'../src/calc'")
        base = {**{k: v for k, v in JS_BASE.items() if k != 'calc.js'}, 'src/calc.js': JS_SOURCE % '-'}
        code, receipt = gate(base, {'src/calc.js': JS_SOURCE % '+', '__tests__/calc.test.js': test})
        self.assertEqual((code, receipt['result']), (0, 'PASS'), receipt)
        self.assertIn('executed changed line src/calc.js:2', receipt['tests'][0]['head_output'])

    def test_a_sibling_source_map_onto_the_changed_file_is_unproven(self):
        base = {**JS_BASE, 'decoy.js': JS_SOURCE % '+' + '//# sourceMappingURL=data:application/json;base64,e30=\n',
                'fixture.json': '{"value": 0}\n'}
        code, receipt = gate(base, {'calc.js': JS_SOURCE % '+', 'fixture.json': '{"value": 2}\n',
                                    '__tests__/calc.test.js': JS_TEST.replace("'../calc'", "'../decoy'")})
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'), receipt)
        self.assertEqual(outcomes(receipt), [('__tests__/calc.test.js::adds two numbers', 1, 0, 'unproven')])

    def test_a_replay_that_swaps_and_restores_the_source_folder_is_unproven(self):
        test = JS_TEST.replace("'../calc'", "'../src/calc'") + '// swap directory\n'
        base = {**{k: v for k, v in JS_BASE.items() if k != 'calc.js'}, 'src/calc.js': JS_SOURCE % '-'}
        code, receipt = gate(base, {'src/calc.js': JS_SOURCE % '+', '__tests__/calc.test.js': test})
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'), receipt)
        self.assertEqual(outcomes(receipt), [('__tests__/calc.test.js::adds two numbers', 1, 0, 'unproven')])

    def test_a_first_replay_that_replaces_the_checkout_with_a_symlink_is_unproven_and_leaves_the_target_alone(self):
        with tempfile.TemporaryDirectory() as folder:
            outside = Path(folder).resolve()
            code, receipt = gate(JS_BASE, {'calc.js': JS_SOURCE % '+',
                                           '__tests__/calc.test.js': JS_TEST + f'// replace checkout {outside}\n'})
            self.assertEqual(outcomes(receipt), [('__tests__/calc.test.js::adds two numbers', 1, 0, 'unproven')])
            self.assertNotEqual((code, receipt['result']), (0, 'PASS'), receipt)
            for name, state in json.loads((outside / 'states.json').read_text()).items():
                info = os.stat(outside / 'copy' / name)
                self.assertEqual([info.st_mode, info.st_ctime_ns], state, name)

    def test_a_changed_file_matched_by_a_glob_in_another_path_never_credits_that_path(self):
        base = {**{k: v for k, v in JS_BASE.items() if k != 'calc.js'}, 'app/[id]/calc.js': JS_SOURCE % '+',
                'app/i/calc.js': JS_SOURCE % '-', 'fixture.json': '{"value": 0}\n'}
        code, receipt = gate(base, {'app/i/calc.js': JS_SOURCE % '+', 'fixture.json': '{"value": 2}\n',
                                    '__tests__/calc.test.js': JS_TEST.replace("'../calc'", "'../app/[id]/calc'")},
                             executable=['app/[id]/calc.js'])
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'), receipt)
        self.assertEqual(outcomes(receipt), [('__tests__/calc.test.js::adds two numbers', 1, 0, 'unproven')])

    def test_a_replay_that_rewrites_and_restores_the_changed_source_is_unproven(self):
        code, receipt = gate(JS_BASE, {'calc.js': JS_SOURCE % '+', '__tests__/calc.test.js': JS_TEST + '// rewrite and restore\n'})
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'), receipt)
        self.assertEqual(outcomes(receipt), [('__tests__/calc.test.js::adds two numbers', 1, 0, 'unproven')])

    def test_a_passing_jest_test_that_misses_the_changed_line_is_unproven(self):
        reads_source = TS_TEST.replace("import { add } from '../calc';",
                                       "const { readFileSync } = require('node:fs');").replace(
            'expect(add(2, 3)).toBe(5)', "expect(readFileSync('calc.ts', 'utf8')).toContain('a + b')")
        code, receipt = gate(JEST_BASE, {'calc.ts': TS_SOURCE % '+', '__tests__/calc.test.ts': reads_source})
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'), receipt)
        self.assertEqual(outcomes(receipt), [('__tests__/calc.test.ts::adds two numbers', 1, 0, 'unproven')])
        self.assertIn('proof does not exercise the change', receipt['error'])

    def test_compat_jest_accepts_the_red_green_replay_without_coverage(self):
        code, receipt = gate(JEST_BASE, {'calc.ts': TS_SOURCE % '+', '__tests__/calc.test.ts': TS_TEST}, exercised=False)
        self.assertEqual((code, receipt['result']), (0, 'PASS'), receipt)

    def test_a_skipped_jest_test_is_never_proof(self):
        skipped = JS_TEST.replace("test('adds", "test.skip('adds")
        code, receipt = gate(JS_BASE, {'calc.js': JS_SOURCE % '+', '__tests__/calc.test.js': skipped,
                                       '__tests__/other.test.js': JS_TEST})
        self.assertNotEqual(receipt['result'], 'PASS', receipt)
        self.assertIn('__tests__/calc.test.js', receipt['error'])

    def test_a_missing_jest_install_is_incomplete(self):
        base = {name: text for name, text in JEST_BASE.items() if name != 'node_modules/.bin/jest'}
        base['node_modules/.keep'] = ''
        code, receipt = gate(base, {'calc.ts': TS_SOURCE % '+', '__tests__/calc.test.ts': TS_TEST})
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'), receipt)
        self.assertIn('jest is not installed for __tests__/calc.test.ts', receipt['error'])

    def test_a_missing_node_is_incomplete(self):
        code, receipt = gate(JEST_BASE, {'calc.ts': TS_SOURCE % '+', '__tests__/calc.test.ts': TS_TEST},
                             which=lambda name, *args, **kwargs: None if name == 'node' else real(name, *args, **kwargs))
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'), receipt)
        self.assertIn('node is required to reproduce jest test __tests__/calc.test.ts', receipt['error'])

    def test_a_deletion_only_javascript_fix_is_unproven(self):
        source = 'function add(a, b) {\n%s  return a + b;\n}\nmodule.exports = { add };\n'
        base = {**JS_BASE, 'calc.js': source % '  b = -b;\n'}
        code, receipt = gate(base, {'calc.js': source % '', '__tests__/calc.test.js': JS_TEST})
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'), receipt)
        self.assertEqual(outcomes(receipt), [('__tests__/calc.test.js::adds two numbers', 1, 0, 'unproven')])

    def test_a_failed_npm_install_in_a_clean_checkout_is_incomplete(self):
        base = {name: text for name, text in JEST_BASE.items() if not name.startswith('node_modules/')}
        with tempfile.TemporaryDirectory() as folder:
            npm = Path(folder) / 'npm'
            npm.write_text('#!/bin/sh\necho "npm error network request failed" >&2\nexit 1\n')
            npm.chmod(0o755)
            with patch.dict('os.environ', {'PATH': f'{folder}{os.pathsep}{os.environ.get("PATH", "")}'}):
                code, receipt = gate(base, {'calc.ts': TS_SOURCE % '+', '__tests__/calc.test.ts': TS_TEST})
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'), receipt)
        self.assertIn('could not install npm dependencies', receipt['error'])


@unittest.skipUnless(os.name == 'posix', 'the fake runners are Python scripts with a shebang')
class Playwright(unittest.TestCase):
    HEAD = {'calc.js': 'exports.add = (a, b) => a + b;\n', 'e2e/calc.spec.js': PLAYWRIGHT_TEST}

    def test_compat_playwright_reproduces_red_on_base_and_green_on_head(self):
        code, receipt = gate(PLAYWRIGHT_BASE, self.HEAD, exercised=False)
        self.assertEqual((code, receipt['result']), (0, 'PASS'), receipt)
        self.assertEqual(outcomes(receipt), [('e2e/calc.spec.js::adds two numbers', 1, 0, 'proof')])
        self.assertIn('--grep', receipt['tests'][0]['commands'][1])
        self.assertRegex(receipt['tests'][0]['commands'][1], r" -- '\^/\S+/e2e/calc\\\.spec\\\.js\$'$")

    def test_the_replay_runs_only_the_named_spec_file(self):
        base = {**PLAYWRIGHT_BASE, 'legacy/e2e/calc.spec.js': PLAYWRIGHT_TEST}
        code, receipt = gate(base, self.HEAD, exercised=False)
        self.assertEqual((code, receipt['result']), (0, 'PASS'), receipt)
        self.assertEqual(outcomes(receipt), [('e2e/calc.spec.js::adds two numbers', 1, 0, 'proof')])

    def test_a_result_reported_for_another_spec_file_is_never_proof(self):
        code, receipt = gate(PLAYWRIGHT_BASE, {**self.HEAD, 'e2e/calc.spec.js': PLAYWRIGHT_TEST + '// wrong file\n'},
                             exercised=False)
        self.assertNotEqual(receipt['result'], 'PASS', receipt)
        self.assertEqual(outcomes(receipt), [('e2e/calc.spec.js::adds two numbers', 2, 2, 'unchanged')])

    def test_a_nested_test_with_the_selected_title_is_never_proof(self):
        nested = PLAYWRIGHT_TEST.replace("test('adds", "/*\ntest('adds").replace('});\n', '});\n*/\n') + (
            "test.describe('inner', () => {\n  test('adds two numbers', async () => {\n    expect(add(2, 3)).toBe(5);\n  });\n});\n")
        code, receipt = gate(PLAYWRIGHT_BASE, {**self.HEAD, 'e2e/calc.spec.js': nested}, exercised=False)
        self.assertNotEqual(receipt['result'], 'PASS', receipt)
        self.assertEqual(outcomes(receipt), [('e2e/calc.spec.js::adds two numbers', 2, 2, 'unchanged')])

    def test_a_symlinked_report_is_incomplete(self):
        code, receipt = gate(PLAYWRIGHT_BASE, {**self.HEAD, 'e2e/calc.spec.js': PLAYWRIGHT_TEST + '// symlinked report\n'},
                             exercised=False)
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'), receipt)
        self.assertIn('is a symlink, so the test evidence is unusable', receipt['error'])

    def test_strict_playwright_stays_unproven_without_a_tracer(self):
        code, receipt = gate(PLAYWRIGHT_BASE, self.HEAD)
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'), receipt)
        self.assertEqual(outcomes(receipt), [('e2e/calc.spec.js::adds two numbers', 1, 0, 'unproven')])
        self.assertIn('Playwright replays have no changed-line tracer', receipt['error'])

    def test_a_playwright_fix_that_still_fails_on_head_is_a_regression(self):
        code, receipt = gate(PLAYWRIGHT_BASE, {'e2e/calc.spec.js': PLAYWRIGHT_TEST}, exercised=False)
        self.assertEqual((code, receipt['result']), (1, 'FAIL'), receipt)
        self.assertEqual(outcomes(receipt), [('e2e/calc.spec.js::adds two numbers', 1, 1, 'regression')])

    def test_a_skipped_playwright_test_is_never_proof(self):
        skipped = PLAYWRIGHT_TEST.replace('  expect(', '  test.skip();\n  expect(')
        code, receipt = gate(PLAYWRIGHT_BASE, {**self.HEAD, 'e2e/calc.spec.js': skipped}, exercised=False)
        self.assertEqual((code, receipt['result']), (1, 'FAIL'), receipt)
        self.assertEqual(outcomes(receipt), [('e2e/calc.spec.js::adds two numbers', 2, 2, 'unchanged')])

    def test_a_missing_playwright_install_is_incomplete(self):
        base = {name: text for name, text in PLAYWRIGHT_BASE.items() if name != 'node_modules/.bin/playwright'}
        base['node_modules/.keep'] = ''
        code, receipt = gate(base, self.HEAD, exercised=False)
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'), receipt)
        self.assertIn('playwright is not installed for e2e/calc.spec.js', receipt['error'])

    def test_playwright_is_picked_only_for_files_that_import_it(self):
        tree = {'web/package.json', 'web/a.spec.js', 'web/b.test.js'}
        manifest = b'{"devDependencies": {"@playwright/test": "1.48.0", "jest": "29.7.0"}}'
        files = {'web/a.spec.js': b"import { test } from '@playwright/test';\n", 'web/b.test.js': b"test('x', () => {});\n"}
        with patch.object(repro, 'git', side_effect=lambda root, *args: files.get(args[1].split(':', 1)[1], manifest)):
            self.assertEqual(repro.foreign_runner('.', 'HEAD', tree, 'web/a.spec.js'), 'playwright')
            self.assertEqual(repro.foreign_runner('.', 'HEAD', tree, 'web/b.test.js'), 'jest')

    def test_playwright_selects_only_top_level_tests(self):
        source = PLAYWRIGHT_TEST + "test.describe('group', () => {\n  test('nested', async () => {});\n});\n"
        cases, rest = repro.declared_tests('playwright', 'e2e/calc.spec.js', source)
        self.assertEqual(list(cases), ['adds two numbers'])
        self.assertIn('nested', rest)


class PlaywrightBrowsers(unittest.TestCase):
    def test_the_sandbox_mounts_only_an_existing_browser_folder_read_only(self):
        for setting, default, mounted in (('0', None, False), ('0', 'folder', False), (None, None, False),
                                          (None, 'broken link', False), (None, 'folder', True),
                                          ('absent', 'folder', False), ('browsers', None, True)):
            with self.subTest(setting=setting, default=default), tempfile.TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                home, scratch, cache = root / 'home', root / 'scratch', root / 'home/.cache/ms-playwright'
                for path in (cache.parent, scratch, root / 'browsers'):
                    path.mkdir(parents=True)
                if default == 'folder':
                    cache.mkdir()
                elif default:
                    cache.symlink_to(home / 'missing')
                for name, text in {**PLAYWRIGHT_BASE, **Playwright.HEAD}.items():
                    (root / name).parent.mkdir(parents=True, exist_ok=True)
                    (root / name).write_text(text)
                subprocess.run(['git', 'init', '-q', str(root)], check=True)
                expected = '0' if setting == '0' else str(root / setting if setting else cache)
                started = []

                def run(prefix, command, checkout, env, *args, **kwargs):
                    started.append((prefix, env))
                    return 1
                with (patch.dict('os.environ', {'HOME': str(home),
                                                'PLAYWRIGHT_BROWSERS_PATH': expected if setting else ''}),
                      patch.object(shutil, 'which', side_effect=lambda name, *args, **kwargs: f'/usr/bin/{name}'),
                      patch.object(repro, 'run_sandboxed', side_effect=run)):
                    repro.run_foreign('playwright', root, 'e2e/calc.spec.js', 'adds two numbers',
                                      repro.case_environment(scratch), scratch, 'head-0', [], root)
                (prefix, env), = started
                self.assertEqual(env['PLAYWRIGHT_BROWSERS_PATH'], expected)
                mounts = [prefix[index - 1:index + 2] for index, arg in enumerate(prefix)
                          if arg in (expected, str(cache)) and prefix[index - 1].startswith('--')]
                self.assertEqual(mounts, [['--ro-bind-try', expected, expected]] if mounted else [])


class PlaywrightResults(unittest.TestCase):
    def result(self, *specs, errors=(), code=None, expected='e2e/calc.spec.ts', nested=(), lines=(4,)):
        statuses = {r['status'] for spec in (*specs, *nested) for t in spec['tests'] for r in t['results']}
        with tempfile.TemporaryDirectory() as folder:
            report = {'config': {'rootDir': folder}, 'errors': list(errors), 'suites': [
                {'title': 'calc.spec.ts', 'specs': list(specs), 'suites': [{'title': 'inner', 'specs': list(nested)}]}]}
            path = Path(folder) / 'report.json'
            path.write_text(json.dumps(report))
            spec = Path(folder) / expected if expected else None
            return repro.foreign_result('playwright', 'adds', '', path, int(statuses != {'passed'}) if code is None else code,
                                        spec, lines)

    @staticmethod
    def spec(*results, title='adds', file='e2e/calc.spec.ts', line=4):
        return {'title': title, 'file': file, 'line': line,
                'tests': [{'results': [{'status': status, 'errors': [{'message': message}] if message else []}]}
                          for status, message in results]}

    def test_green_needs_every_result_of_the_one_selected_spec_to_pass(self):
        self.assertEqual(self.result(self.spec(('passed', None), ('passed', None))), 0)
        self.assertEqual(self.result(self.spec(('passed', None), ('failed', 'Error: expect(received).toBe(expected)'))), 2)

    def test_red_needs_an_assertion_failure(self):
        self.assertEqual(self.result(self.spec(('failed', '\x1b[31mError: \x1b[2mexpect(\x1b[22mreceived).toBe(5)'))), 1)
        self.assertEqual(self.result(self.spec(('failed', 'AssertionError [ERR_ASSERTION]: 4 == 5'))), 1)
        self.assertEqual(self.result(self.spec(('failed', "TypeError: Cannot read properties of undefined"))), 2)
        self.assertEqual(self.result(self.spec(('failed', None))), 2)
        self.assertEqual(self.result(self.spec(('timedOut', 'Test timeout of 30000ms exceeded.'))), 2)

    def test_skips_extra_specs_and_runner_errors_are_unrunnable(self):
        self.assertEqual(self.result(self.spec(('skipped', None))), 2)
        self.assertEqual(self.result(self.spec(('passed', None)), self.spec(('passed', None), title='other adds')), 2)
        self.assertEqual(self.result(self.spec(('passed', None), title='other')), 2)
        self.assertEqual(self.result(self.spec(('passed', None)), errors=[{'message': 'config error'}]), 2)
        self.assertEqual(self.result(), 2)

    def test_a_result_from_another_spec_file_or_without_an_expected_file_is_unrunnable(self):
        self.assertEqual(self.result(self.spec(('passed', None), file='legacy/e2e/calc.spec.ts')), 2)
        self.assertEqual(self.result(self.spec(('passed', None), file='../e2e/calc.spec.ts')), 2)
        self.assertEqual(self.result(self.spec(('passed', None)), expected=None), 2)

    def test_only_the_top_level_declaration_on_the_selected_line_counts(self):
        nested = self.spec(('passed', None), line=9)
        self.assertEqual(self.result(nested=[nested], lines=(9,)), 2)
        self.assertEqual(self.result(self.spec(('passed', None)), nested=[nested], lines=(4, 9)), 2)
        self.assertEqual(self.result(self.spec(('passed', None), line=5)), 2)
        self.assertEqual(self.result(self.spec(('passed', None), line=None)), 2)
        self.assertEqual(self.result(self.spec(('passed', None)), lines=()), 2)

    def test_one_declaration_reported_per_browser_project_needs_every_project_to_agree(self):
        assertion = 'Error: expect(received).toBe(expected)'
        self.assertEqual(self.result(self.spec(('passed', None)), self.spec(('passed', None))), 0)
        self.assertEqual(self.result(self.spec(('failed', assertion)), self.spec(('failed', assertion))), 1)
        self.assertEqual(self.result(self.spec(('passed', None)), self.spec(('failed', assertion))), 2)
        self.assertEqual(self.result(self.spec(('passed', None)), self.spec(('skipped', None))), 2)
        self.assertEqual(self.result(self.spec(('passed', None)), self.spec(('passed', None), line=9), lines=(4, 9)), 2)

    def test_a_reported_pass_from_a_failed_command_is_not_green(self):
        self.assertEqual(self.result(self.spec(('passed', None)), code=1), 2)
        self.assertEqual(repro.foreign_result('playwright', 'adds', '', Path('/nonexistent/report.json'), 0), 2)


class GoCoverage(unittest.TestCase):
    def profile(self, folder, name, *blocks, mode='count'):
        path = Path(folder) / name
        path.write_text(f'mode: {mode}\n' + ''.join(f'example.com/calc/calc.go:{block}\n' for block in blocks))
        return path

    def test_profiles_sum_repeated_blocks_and_reject_other_formats(self):
        with tempfile.TemporaryDirectory() as folder:
            path = self.profile(folder, 'a.cover', '3.30,5.2 1 2', '3.30,5.2 1 3')
            self.assertEqual(repro.go_coverage(path), {('example.com/calc/calc.go', 3, 30, 5, 2): 5})
            for bad in (self.profile(folder, 'set.cover', '3.30,5.2 1 2', mode='set'),
                        self.profile(folder, 'bad.cover', 'not a block'), Path(folder) / 'missing.cover'):
                with self.subTest(bad=bad.name), self.assertRaises(ValueError):
                    repro.go_coverage(bad)
            link = Path(folder) / 'link.cover'
            link.symlink_to(path)
            with self.assertRaises(ValueError):
                repro.go_coverage(link)

    def test_only_counts_beyond_the_zero_test_control_on_a_changed_line_hit(self):
        sources = {'example.com/calc/calc.go': [4]}
        with tempfile.TemporaryDirectory() as folder:
            control = self.profile(folder, 'control.cover', '3.30,5.2 1 0', '7.20,9.2 1 1')
            hit = self.profile(folder, 'hit.cover', '3.30,5.2 1 1', '7.20,9.2 1 1')
            init_only = self.profile(folder, 'init.cover', '3.30,5.2 1 0', '7.20,9.2 1 2')
            self.assertTrue(repro.go_exercised(hit, control, sources))
            self.assertFalse(repro.go_exercised(init_only, control, sources))
            self.assertFalse(repro.go_exercised(hit, control, {'example.com/calc/calc.go': [8]}))
            self.assertFalse(repro.go_exercised(hit, control, {'example.com/calc/other.go': [4]}))
            self.assertFalse(repro.go_exercised(hit, Path(folder) / 'missing.cover', sources))
            unmatched = self.profile(folder, 'unmatched.cover', '3.30,6.2 1 1')
            self.assertFalse(repro.go_exercised(unmatched, control, sources))
            ends_at_line_start = self.profile(folder, 'edge.cover', '3.30,5.1 1 1')
            edge_control = self.profile(folder, 'edge-control.cover', '3.30,5.1 1 0')
            self.assertFalse(repro.go_exercised(ends_at_line_start, edge_control, {'example.com/calc/calc.go': [5]}))
            self.assertTrue(repro.go_exercised(ends_at_line_start, edge_control, {'example.com/calc/calc.go': [4]}))

    def test_comment_and_blank_line_edits_are_not_changed_lines(self):
        before = 'package calc\n\nfunc Add(a, b int) int {\n\t// old\n\treturn a - b\n}\n'
        after = 'package calc\n\nfunc Add(a, b int) int {\n\t// new\n\n\treturn a + b\n}\n'
        diff = '@@ -4,2 +4,3 @@\n'
        with patch.object(repro, 'git', side_effect=lambda root, cmd, spec: (before if spec.startswith('fork:') else after).encode()):
            self.assertEqual(repro.go_changed_lines('.', 'fork', 'head', 'calc.go', 'calc.go', diff), [6])
            self.assertEqual(repro.go_changed_lines('.', 'fork', 'head', 'calc.go', 'calc.go', '@@ -4 +4 @@\n'), [])


class NodeV8Coverage(unittest.TestCase):
    SOURCE = 'exports.add = (a, b) => {\n  // why\n  return a + b;\n};\n'

    def write(self, folder, name, count, lines=((3, 2), (2, 2))):
        directory = Path(folder) / name
        directory.mkdir()
        url = (Path(folder) / 'calc.js').as_uri()
        size = len(self.SOURCE)
        functions = [{'functionName': '', 'ranges': [{'startOffset': 0, 'endOffset': size, 'count': 1}]},
                     {'functionName': 'add', 'ranges': [{'startOffset': 14, 'endOffset': size - 2, 'count': count}]}]
        (directory / 'coverage-1.json').write_text(json.dumps({'result': [{'url': url, 'functions': functions}]}))
        (directory / 'locations-1-0.json').write_text(json.dumps({url: [list(point) for point in lines]}))
        return directory

    def test_a_changed_line_counts_only_when_the_case_runs_it_beyond_the_control(self):
        with tempfile.TemporaryDirectory() as folder:
            checkout = Path(folder)
            (checkout / 'calc.js').write_text(self.SOURCE)
            control = self.write(folder, 'control', 0)
            hit = self.write(folder, 'hit', 1)
            self.assertEqual(repro.node_changed_line(hit, control, checkout, {'calc.js': [3]}), ('calc.js', 3))
            self.assertIsNone(repro.node_changed_line(hit, control, checkout, {'calc.js': [2]}))
            self.assertIsNone(repro.node_changed_line(control, control, checkout, {'calc.js': [3]}))
            self.assertIsNone(repro.node_changed_line(hit, control, checkout, {'other.js': [3]}))
            no_locations = self.write(folder, 'no-locations', 1, lines=())
            self.assertIsNone(repro.node_changed_line(no_locations, control, checkout, {'calc.js': [3]}))
            empty = checkout / 'empty'
            empty.mkdir()
            self.assertIsNone(repro.node_changed_line(empty, control, checkout, {'calc.js': [3]}))
            (hit / 'coverage-1.json').write_text('{not json')
            self.assertIsNone(repro.node_changed_line(hit, control, checkout, {'calc.js': [3]}))


class IstanbulCoverage(unittest.TestCase):
    @staticmethod
    def point(line, column):
        return {'line': line, 'column': column}

    def entry(self, checkout, statement=1, function=1):
        point = self.point
        return {str(checkout / 'src/calc.js'): {
            'path': str(checkout / 'src/calc.js'),
            'statementMap': {'0': {'start': point(2, 2), 'end': point(2, 15)}, '1': {'start': point(5, 0), 'end': point(5, 21)}},
            's': {'0': statement, '1': 1},
            'fnMap': {'0': {'name': 'add', 'decl': {'start': point(1, 9), 'end': point(1, 12)},
                            'loc': {'start': point(1, 20), 'end': point(3, 1)}}},
            'f': {'0': function}}}

    @staticmethod
    def hit(checkout, report, control, changes=None):
        return repro.istanbul_changed_line(report, control, checkout, changes or {'src/calc.js': [2]})

    def test_a_statement_counts_only_inside_a_function_the_case_ran(self):
        with tempfile.TemporaryDirectory() as folder:
            checkout = Path(folder)
            report, control = checkout / 'report.json', checkout / 'control.json'
            control.write_text(json.dumps(self.entry(checkout, 0, 0)))
            report.write_text(json.dumps(self.entry(checkout)))
            self.assertEqual(self.hit(checkout, report, control), ('src/calc.js', 2))
            self.assertIsNone(self.hit(checkout, report, control, {'src/calc.js': [5]}))
            report.write_text(json.dumps(self.entry(checkout, 1, 0)))
            self.assertIsNone(self.hit(checkout, report, control))
            report.write_text('[]')
            self.assertIsNone(self.hit(checkout, report, control))
            link = checkout / 'link.json'
            link.symlink_to(control)
            self.assertIsNone(self.hit(checkout, link, control))

    def test_oversized_or_non_regular_coverage_is_unusable(self):
        with tempfile.TemporaryDirectory() as folder:
            checkout = Path(folder)
            report, control = checkout / 'report.json', checkout / 'control.json'
            control.write_text(json.dumps(self.entry(checkout, 0, 0)))
            report.write_text(json.dumps(self.entry(checkout)))
            with patch.object(repro, 'EVIDENCE_LIMIT', 64), self.assertRaisesRegex(repro.NoRepro, 'larger than 64 bytes'):
                self.hit(checkout, report, control)
            fifo = checkout / 'fifo.json'
            os.mkfifo(fifo)
            with self.assertRaisesRegex(repro.NoRepro, 'not a regular file'):
                self.hit(checkout, fifo, control)

    def root(self, checkout):
        descriptor = os.open(checkout, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
        self.addCleanup(os.close, descriptor)
        return descriptor

    @staticmethod
    def traced(run, runner, command, checkout, root, report, changes, pinned):
        return repro.javascript_hit(run, runner, 'adds', command, checkout, checkout, {}, report, changes, pinned, root)

    def test_a_checkout_changed_before_the_guard_is_never_traced_and_no_mode_is_touched(self):
        content = b'exports.add = 1;\n'
        for tampered in ('.', 'src', 'src/calc.js', 'bytes', 'hard link'):
            with self.subTest(tampered=tampered), tempfile.TemporaryDirectory() as scratch:
                checkout, outside, moved = (Path(scratch).resolve() / name for name in ('head', 'outside', 'moved'))
                for folder in (checkout, outside):
                    (folder / 'src').mkdir(parents=True)
                    (folder / 'src/calc.js').write_bytes(content)
                root = self.root(checkout)
                calc = checkout / 'src/calc.js'
                if tampered == 'bytes':
                    calc.write_bytes(b'exports.add = 2;\n')
                elif tampered == 'hard link':
                    calc.unlink()
                    os.link(outside / 'src/calc.js', calc)
                else:
                    (checkout / tampered).rename(moved)
                    (checkout / tampered).symlink_to(outside / tampered)
                watched = [path for folder in (checkout, outside) for path in (folder, folder / 'src', folder / 'src/calc.js')]
                before = [(os.stat(path).st_mode, os.stat(path).st_ctime_ns) for path in watched]
                calls = []
                report = Path(scratch) / 'head-jest.json'
                command = ['jest', '--runTestsByPath', 'calc.test.js', '-t', '^adds$', '--outputFile', str(report)]
                self.assertIsNone(self.traced(lambda *args, **kwargs: calls.append(args) or 1, 'jest', command, checkout, root,
                                              report, {'src/calc.js': [1]}, {'src/calc.js': content}))
                self.assertEqual([(os.stat(path).st_mode, os.stat(path).st_ctime_ns) for path in watched], before)
                self.assertEqual(calls, [])

    def test_node_and_jest_trace_only_javascript_pinned_to_the_head_commit(self):
        calls = []

        def run(command, project, env, **kwargs):
            calls.append(command)
            return 1
        with tempfile.TemporaryDirectory() as scratch:
            folder = Path(scratch) / 'head'
            folder.mkdir()
            report = Path(scratch) / 'head-jest.json'
            calc = Path(folder) / 'calc.js'
            calc.write_text('exports.add = 1;\n')
            calc.chmod(0o640)
            (Path(folder) / 'calc.ts').write_text('export const add = 1;\n')
            (Path(folder) / 'view.tsx').write_text('export const view = 1;\n')
            pinned = {'calc.js': b'exports.add = 1;\n', 'calc.ts': b'export const add = 1;\n', 'view.tsx': b'export const view = 1;\n'}
            jest = ['jest', '--runTestsByPath', 'calc.test.js', '-t', '^adds$', '--outputFile', str(report)]
            node = ['node', '--test', '--test-name-pattern=^adds$', 'calc.test.js']
            mapped = b'exports.add = 1;\n//# sourceMappingURL=data:application/json;base64,e30=\n'
            for runner, command, changes, sources, expected in (
                    ('node', node, {'calc.ts': [2], 'view.tsx': [1]}, pinned, 0),
                    ('jest', jest, {'calc.ts': [2], 'view.tsx': [1]}, pinned, 0),
                    ('node', node, {'calc.js': [1]}, pinned, 1),
                    ('jest', jest, {'calc.js': [1]}, pinned, 1),
                    ('jest', jest, {'calc.js': [1]}, {'calc.js': b'exports.add = 2;\n'}, 0),
                    ('node', node, {'calc.js': [1]}, {'calc.js': mapped}, 0),
                    ('jest', jest, {'calc.js': [1]}, {'calc.js': mapped}, 0),
                    ('node', node, {'calc.js': [1], 'unpinned.js': [1]}, pinned, 1),
                    ('jest', jest, {'calc.js': [1]}, {}, 0)):
                with self.subTest(runner=runner, changes=sorted(changes), sources=sorted(sources.items())):
                    calls.clear()
                    for suffix in ('.coverage', '.import-coverage'):
                        shutil.rmtree(report.with_suffix(suffix), ignore_errors=True)
                    calc.write_bytes(mapped if sources.get('calc.js') == mapped else b'exports.add = 1;\n')
                    self.assertIsNone(self.traced(run, runner, command, folder, self.root(folder), report, changes, sources))
                    self.assertEqual(len(calls), expected)
                    self.assertEqual(stat.S_IMODE(calc.stat().st_mode), 0o640)

    def test_changed_sources_are_read_only_during_the_traced_runs(self):
        modes = []
        with tempfile.TemporaryDirectory() as scratch:
            checkout = Path(scratch) / 'head'
            calc = checkout / 'src/calc.js'
            calc.parent.mkdir(parents=True)
            calc.write_text('exports.add = 1;\n')
            calc.chmod(0o644)
            guarded = (calc, calc.parent, checkout)

            def run(command, project, env, **kwargs):
                modes.append([stat.S_IMODE(path.stat().st_mode) for path in guarded])
                return 1
            report = Path(scratch) / 'head-jest.json'
            command = ['jest', '--runTestsByPath', 'calc.test.js', '-t', '^adds$', '--outputFile', str(report)]
            before = [stat.S_IMODE(path.stat().st_mode) for path in guarded]
            self.assertIsNone(self.traced(run, 'jest', command, checkout, self.root(checkout), report,
                                          {'src/calc.js': [1]}, {'src/calc.js': b'exports.add = 1;\n'}))
            self.assertEqual(modes, [[mode & ~0o222 for mode in before]])
            self.assertEqual([stat.S_IMODE(path.stat().st_mode) for path in guarded], before)
            self.assertEqual(stat.S_IMODE(Path(scratch).stat().st_mode) & 0o200, 0o200)

    def test_restoring_modes_never_follows_a_guarded_path_swapped_for_a_symlink(self):
        for swapped in ('src', 'src/calc.js'):
            with self.subTest(swapped=swapped), tempfile.TemporaryDirectory() as scratch:
                checkout, outside, moved = (Path(scratch).resolve() / name for name in ('head', 'outside', 'moved'))
                calc = checkout / 'src/calc.js'
                for path, folder_mode, mode in ((calc, 0o755, 0o755), (outside / 'calc.js', 0o700, 0o600)):
                    path.parent.mkdir(parents=True)
                    path.write_text('exports.add = 1;\n')
                    path.chmod(mode)
                    path.parent.chmod(folder_mode)
                original = checkout / swapped
                target = outside if swapped == 'src' else outside / 'calc.js'

                def run(command, project, env, **kwargs):
                    checkout.chmod(0o755)
                    calc.parent.chmod(0o755)
                    original.rename(moved)
                    moved.chmod(0o500)
                    original.symlink_to(target)
                    return 1
                report = Path(scratch) / 'head-jest.json'
                command = ['jest', '--runTestsByPath', 'calc.test.js', '-t', '^adds$', '--outputFile', str(report)]
                self.assertIsNone(self.traced(run, 'jest', command, checkout, self.root(checkout), report,
                                              {'src/calc.js': [1]}, {'src/calc.js': b'exports.add = 1;\n'}))
                self.assertTrue(original.is_symlink())
                self.assertEqual([stat.S_IMODE(path.stat().st_mode) for path in (outside, outside / 'calc.js', moved)],
                                 [0o700, 0o600, 0o755])


class ChangedLinePaths(unittest.TestCase):
    def test_a_path_only_gets_its_own_hunks(self):
        lines = 'one\ntwo\nthree\nfour\n'
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)

            def git(*args):
                return subprocess.check_output(['git', '-C', folder, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@localhost',
                                                '-c', 'commit.gpgsign=false', *args], text=True).strip()

            def commit(files):
                git('rm', '-rq', '--ignore-unmatch', '.')
                for name, text in files.items():
                    (root / name).parent.mkdir(parents=True, exist_ok=True)
                    (root / name).write_text(text)
                git('add', '-A')
                git('commit', '-qm', 'files')
                return git('rev-parse', 'HEAD')

            git('init', '-q')
            fork = commit({'app/[id]/calc.js': lines, 'app/i/calc.js': lines, 'file.js': lines,
                           'folder.js/index.js': lines.upper(), 'folder.js/gone.js': 'gone\n', ':odd.js': lines,
                           'old.js': lines.title()})
            head = commit({'app/[id]/calc.js': lines, 'app/i/calc.js': lines.replace('two', '2'), 'file.js/index.js': lines,
                           'file.js/new.js': 'new\nnew\n', 'folder.js': lines.upper(), ':odd.js': lines.replace('four', '4'),
                           'new.js': lines.title().replace('Three', '3')})
            for path, old_path, expected in (('app/[id]/calc.js', 'app/[id]/calc.js', []), ('app/i/calc.js', 'app/i/calc.js', [2]),
                                             ('file.js/index.js', 'file.js', []), ('folder.js', 'folder.js/index.js', []),
                                             (':odd.js', ':odd.js', [4]), ('new.js', 'old.js', [3])):
                with self.subTest(path=path):
                    self.assertEqual(repro.changed_lines(root, fork, head, {path: old_path}).get(path, []), expected)
                    self.assertEqual(repro.tree_mode(root, head, path), b'100644')


class BoundedEvidence(unittest.TestCase):
    def test_reads_refuse_symlinks_fifos_and_oversized_files(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'report.json'
            path.write_bytes(b'x' * 65)
            self.assertEqual(repro.read_evidence(path), b'x' * 65)
            with patch.object(repro, 'EVIDENCE_LIMIT', 64), self.assertRaisesRegex(repro.NoRepro, 'larger than 64 bytes'):
                repro.read_evidence(path)
            link = Path(folder) / 'link.json'
            link.symlink_to(path)
            with self.assertRaisesRegex(repro.NoRepro, 'link.json is a symlink'):
                repro.read_evidence(link)
            fifo = Path(folder) / 'fifo.json'
            os.mkfifo(fifo)
            for other in (fifo, Path(folder)):
                with self.subTest(other=other.name), self.assertRaisesRegex(repro.NoRepro, 'not a regular file'):
                    repro.read_evidence(other)
            with self.assertRaises(FileNotFoundError):
                repro.read_evidence(Path(folder) / 'missing.json')

    def test_oversized_replay_output_is_unusable(self):
        def run(command, project, env, output):
            output.write(b'ok 1 - adds\n' + b'x' * 100)
            return 0
        with tempfile.TemporaryDirectory() as folder:
            report = Path(folder) / 'scratch' / 'head-jest.json'
            report.parent.mkdir()
            with patch.object(repro, 'EVIDENCE_LIMIT', 64), self.assertRaisesRegex(repro.NoRepro, 'more than 64 bytes'):
                repro.replay_foreign(run, 'node', 'adds', ['node'], Path(folder), {}, report)
            self.assertEqual(repro.replay_foreign(run, 'node', 'adds', ['node'], Path(folder), {}, report)[0], 0)

    def test_a_symlinked_jest_report_is_unusable_and_a_missing_one_unrunnable(self):
        with tempfile.TemporaryDirectory() as folder:
            real_report = Path(folder) / 'real.json'
            real_report.write_text(json.dumps({'testResults': [{'assertionResults': [{'title': 'adds', 'status': 'passed'}]}]}))
            self.assertEqual(repro.foreign_result('jest', 'adds', '', real_report, 0), 0)
            link = Path(folder) / 'link.json'
            link.symlink_to(real_report)
            with self.assertRaises(repro.NoRepro):
                repro.foreign_result('jest', 'adds', '', link, 0)
            self.assertEqual(repro.foreign_result('jest', 'adds', '', Path(folder) / 'missing.json', 0), 2)


class CargoCoverage(unittest.TestCase):
    def test_lcov_counts_only_changed_lines_inside_the_checkout(self):
        with tempfile.TemporaryDirectory() as folder:
            checkout = Path(folder)
            project = checkout / 'crate'
            lcov = [b'SF:src/lib.rs\n', b'DA:1,4\n', b'DA:2,3\n', b'end_of_record\n',
                    b'SF:/elsewhere/lib.rs\n', b'DA:2,9\n', b'end_of_record\n',
                    b'DA:2,7\n']
            self.assertEqual(repro.cargo_line_counts(lcov, checkout, project, {'crate/src/lib.rs': {2}}),
                             {('crate/src/lib.rs', 2): 3})

    def test_missing_coverage_tools_or_rust_changes_fail_closed(self):
        with patch.object(repro, 'cargo_coverage_tools', return_value=None):
            self.assertEqual(repro.cargo_exercised(None, [], Path('.'), Path('.'), Path('tests/a.rs'), 'adds', {}, Path('.'),
                                                   {'src/lib.rs': [2]}),
                             (False, 'LLVM coverage tools are unavailable (install Rust llvm-tools-preview)'))
        self.assertEqual(repro.cargo_exercised(None, [], Path('.'), Path('.'), Path('tests/a.rs'), 'adds', {}, Path('.'),
                                               {'README.md': [1]}), (False, 'no changed Rust lines'))


class MissingToolchains(unittest.TestCase):
    def test_a_missing_go_or_cargo_is_incomplete_not_fail(self):
        from test_verify_repro_languages import fixture_gate
        for case, tool, path in (('go', 'go', 'calc/calc_test.go'), ('cargo', 'cargo', 'tests/add.rs')):
            with self.subTest(tool=tool), patch.object(shutil, 'which', side_effect=lambda name, *args, **kwargs:
                                                         None if name == tool else real(name, *args, **kwargs)):
                code, receipt = fixture_gate(case, exercised=True, local=False)
                self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'), receipt)
                self.assertIn(f'{tool} is required to reproduce {case} test {path}', receipt['error'])


if __name__ == '__main__':
    unittest.main()
