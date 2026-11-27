#!/usr/bin/env python3
"""Detect and run a repository's tests on Linux when it has no .fleet/verify.sh.

Detects a package.json test script, Python, Cargo and Go. Zero tests is a failure, never a pass.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from unittest.loader import VALID_MODULE_NAME

from junit_unittest import JUNIT_ENV, JUNIT_KEY_ENV, sign, take_junit_environment

IGNORED = {'.git', 'node_modules', '.venv-verify', '.worktrees', '.cold'}


def run(arguments, capture=False, env=None):
    result = subprocess.run(arguments, text=True, stdout=subprocess.PIPE if capture else None,
                            stderr=subprocess.STDOUT if capture else None, env=env)
    if capture:
        print(result.stdout, end='', flush=True)
    return result


def require(arguments):
    if run(arguments).returncode:
        print(f'FAILED: {" ".join(arguments)}', flush=True)
        raise SystemExit(1)


def files(root, pattern):
    return [path for path in root.rglob(pattern) if not IGNORED & set(path.relative_to(root).parts)]


def test_files(root):
    return files(root, 'test_*.py') + files(root, '*_test.py')


def unittest_starts(root):
    return [root] + ([root / 'tests'] if (root / 'tests').is_dir() and not (root / 'tests/__init__.py').exists() else [])


def discovered(folder, starts):
    return any(folder == start or start in folder.parents and all(
        (part / '__init__.py').is_file() for part in (folder, *folder.parents) if start in part.parents) for start in starts)


def probe(python, root, mode, payload):
    try:
        result = subprocess.run([python, str(Path(__file__).with_name('python_probe.py')), mode, json.dumps(payload)],
                                cwd=root, capture_output=True, text=True)
        if result.returncode:
            print(result.stdout + result.stderr, end='', flush=True)
            return None
        return json.loads(result.stdout.splitlines()[-1])
    except (OSError, IndexError, ValueError):
        return None


def refuse(reason):
    print(f'FAILED: {reason}. Add .fleet/verify.sh to run them.', flush=True)
    raise SystemExit(1)


def relative_starts(root):
    return [str(start.relative_to(root)) for start in unittest_starts(root)]


def pytest_tests(root, python, configured=False):
    starts = unittest_starts(root)
    loaded = {path for path in files(root, 'test*.py') if VALID_MODULE_NAME.match(path.name) and discovered(path.parent, starts)}
    packages = {path for path in files(root, '__init__.py') if root in path.parent.parents and discovered(path.parent, starts)}
    collected = set(test_files(root))
    facts = {}
    for start in starts:
        targets = sorted(str(path.resolve()) for path in loaded | packages if discovered(path.parent, [start]))
        if targets:
            facts.update(probe(python, root, 'facts', [[str(start.relative_to(root))], targets]) or {})

    def runs(path, runner):
        return facts.get(str(path.resolve()), {'hook': False, 'pytest': True})[runner]
    needs_pytest = configured or bool(collected - loaded) or any(runs(path, 'pytest') for path in collected & loaded)
    if needs_pytest and any(runs(path, 'hook') for path in loaded | packages):
        refuse('some tests need pytest and others need a unittest load_tests hook')
    return needs_pytest


def tests_pytest_skips(root, python):
    if not files(root, 'test*.py'):
        return []
    unittest_ids = {}
    for start in relative_starts(root):
        found = probe(python, root, 'unittest', [start])
        if found is None:
            refuse(f'could not list the tests unittest discovery runs from {start}')
        unittest_ids.update(found)
    if not unittest_ids:
        return []
    pytest_keys = probe(python, root, 'pytest', None)
    if pytest_keys is None:
        refuse('could not list the tests pytest collects')
    return sorted({test for key, test in unittest_ids.items() if key not in set(pytest_keys)})


def python_tests(root, junit_environment=(None, None)):
    junit, key = junit_environment
    venv = root / '.venv-verify'
    require([sys.executable, '-m', 'venv', str(venv)])
    python = str(venv / 'bin/python')
    for requirements in sorted(root.glob('requirements*.txt')):
        require([python, '-m', 'pip', 'install', '-q', '-r', str(requirements)])
    if (root / 'pyproject.toml').exists() or (root / 'setup.py').exists():
        require([python, '-m', 'pip', 'install', '-q', str(root)])
    config = [path for pattern in ('conftest.py', 'pytest.ini', 'requirements*.txt', 'pyproject.toml') for path in files(root, pattern)]
    if pytest_tests(root, python, (root / 'conftest.py').exists() or any(b'pytest' in path.read_bytes() for path in config)):
        require([python, '-m', 'pip', 'install', '-q', 'pytest'])
        skipped = tests_pytest_skips(root, python)
        if skipped:
            refuse(f'pytest would skip tests that unittest discovery runs ({", ".join(skipped[:3])})')
        plugins = str(Path(__file__).with_name('pytest_plugins'))
        env = {**os.environ,
               'PYTHONPATH': os.pathsep.join(filter(None, [os.environ.get('PYTHONPATH'), plugins])),
               'PYTEST_PLUGINS': ','.join(filter(None, [os.environ.get('PYTEST_PLUGINS'), 'coldverify_module_cleanups']))}
        result = run([python, '-m', 'pytest', '-q', *([f'--junit-xml={junit}/pytest.xml'] if junit else [])], capture=True, env=env)
        if junit:
            sign(Path(junit) / 'pytest.xml', key)
        count = re.search(r'(\d+) passed', result.stdout)
        return result.returncode, int(count[1]) if count else 0
    starts = relative_starts(root)
    runner = Path(__file__).with_name('unittest_evidence.py')
    env = {**os.environ, JUNIT_ENV: junit, JUNIT_KEY_ENV: key} if junit and key else None
    result = run([python, str(runner), *starts], capture=True, env=env)
    counts = re.findall(r'(?m)^GENERIC_EXECUTED_TESTS=(\d+)$', result.stdout)
    return result.returncode, int(counts[-1]) if counts else 0


def main():
    root = Path.cwd()
    junit_environment = take_junit_environment()
    package = root / 'package.json'
    if package.is_file() and json.loads(package.read_text()).get('scripts', {}).get('test'):
        require(['npm', 'ci'] if (root / 'package-lock.json').exists() else ['npm', 'install'])
        return run(['npm', 'test']).returncode
    if (root / 'pyproject.toml').exists() or (root / 'setup.py').exists() or test_files(root) or files(root, 'test*.py'):
        code, count = python_tests(root, junit_environment)
        if count < 1:
            print('FAILED: python run reported no tests executed', flush=True)
            return 1
        if code:
            print('FAILED: python tests', flush=True)
            return code
        print(f'python tests passed: {count}', flush=True)
        return 0
    if (root / 'Cargo.toml').exists():
        return run(['cargo', 'test']).returncode
    if (root / 'go.mod').exists():
        return run(['go', 'test', './...']).returncode
    print('FAILED: no tests detected. Add .fleet/verify.sh that runs this repo\'s tests.', flush=True)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
