import functools
import importlib
import inspect
import json
from pathlib import Path
import sys
import tempfile
import unittest

from unittest_evidence import cases


def explicit_test(value):
    return getattr(value, '__test__', False) is True


def pytest_function(name, value):
    if not (name.startswith('test') or explicit_test(value)):
        return False
    if isinstance(value, staticmethod | classmethod):
        value = getattr(value, '__func__', None)
    if not callable(value):
        return False
    value = getattr(value, '__func__', value)
    real = inspect.unwrap(value)
    real = real.func if isinstance(real, functools.partial) else real
    return (inspect.isfunction(value) or inspect.isfunction(real)) and getattr(value, '__test__', True)


def pytest_object(name, value):
    origin = value.__name__ if inspect.ismodule(value) else getattr(value, '__module__', None)
    if isinstance(origin, str) and origin.partition('.')[0] in ('pytest', '_pytest'):
        return True
    if inspect.isclass(value):
        return ((name.startswith('Test') or explicit_test(value)) and not issubclass(value, unittest.TestCase)
                and not inspect.isabstract(value) and getattr(value, '__test__', True)
                and value.__init__ is object.__init__ and value.__new__ is object.__new__
                and any(pytest_function(attr, getattr(value, attr, None)) for attr in dir(value)))
    return pytest_function(name, value)


def facts(module):
    values = vars(module)
    return {
        'hook': callable(values.get('load_tests')),
        'pytest': any(pytest_object(name, value) for name, value in values.items()),
    }


def imported():
    return {str(Path(module.__file__).resolve()): module for module in list(sys.modules.values())
            if isinstance(getattr(module, '__file__', None), str)}


def module_name(path, starts):
    start = max((start for start in starts if start in path.parents), key=lambda start: len(start.parts))
    return '.'.join(path.relative_to(start).with_suffix('').parts).removesuffix('.__init__')


def file_facts(starts, targets):
    for start in starts:
        unittest.TestLoader().discover(start, pattern='test*.py')
    roots = [Path(start).resolve() for start in starts]
    for target in sorted(set(targets) - imported().keys()):
        try:
            importlib.import_module(module_name(Path(target), roots))
        except Exception:
            pass
    report = {}
    for path, module in imported().items():
        if path in targets:
            try:
                report[path] = facts(module)
            except Exception:
                pass
    return report


def case_key(collecting, cls, method):
    try:
        source = str(Path(inspect.getfile(cls)).resolve())
    except (TypeError, OSError):
        source = cls.__module__
    return f'{collecting}::{source}::{cls.__qualname__}::{method}'


def module_file(path):
    return str((path / '__init__.py' if path.is_dir() else path.with_suffix('.py')).resolve())


def unittest_key(start, test):
    method = getattr(test, '_testMethodName', '')
    if type(test).__module__ == 'unittest.loader':
        return module_file(Path(start).joinpath(*method.split('.')))
    key = case_key(getattr(test, 'collecting_file', ''), type(test), method)
    return key + '::defining-module-fixture' if getattr(test, 'foreign_module_fixture', False) else key


class RecordingLoader(unittest.TestLoader):
    def loadTestsFromModule(self, module, *args, **kwargs):
        suite = super().loadTestsFromModule(module, *args, **kwargs)
        source = getattr(module, '__file__', None)
        for test in cases(suite):
            if not hasattr(test, 'collecting_file') and isinstance(source, str):
                test.collecting_file = str(Path(source).resolve())
                defining = sys.modules.get(type(test).__module__)
                test.foreign_module_fixture = defining is not module and any(
                    getattr(defining, name, None) is not None for name in ('setUpModule', 'tearDownModule'))
        return suite


def registers_module_cleanup(module):
    code = getattr(getattr(module, 'setUpModule', None), '__code__', None)
    return code is not None and any(name in code.co_names for name in ('addModuleCleanup', 'enterModuleContext'))


def unittest_cases(starts):
    found = {}
    for start in starts:
        tests = list(cases(RecordingLoader().discover(start, pattern='test*.py')))
        found.update((unittest_key(start, test), test.id()) for test in tests)
        modules = {sys.modules.get(type(test).__module__) for test in tests}
        if unittest.case._module_cleanups or any(registers_module_cleanup(module) for module in modules):
            found['unittest.addModuleCleanup'] = 'unittest.addModuleCleanup'
    return found


class PytestCases:
    def __init__(self):
        self.keys = []
        self.skipped = []

    def pytest_collectreport(self, report):
        if report.skipped:
            self.skipped.append(report.nodeid.partition(':' ':')[0])

    def pytest_collection_finish(self, session):
        from _pytest.unittest import TestCaseFunction
        self.keys = [case_key(str(Path(item.path).resolve()), item.cls, item.name)
                     for item in session.items if isinstance(item, TestCaseFunction)]
        for nodeid in self.skipped:
            path = session.config.rootpath / nodeid
            self.keys.append(str((path / '__init__.py' if path.is_dir() else path).resolve()))


def pytest_cases():
    import pytest
    sys.path[0] = str(Path.cwd())
    plugin = PytestCases()
    with tempfile.TemporaryDirectory() as cache:
        code = int(pytest.main(['--collect-only', '-q', '-o', f'cache_dir={cache}'], plugins=[plugin]))
    if code not in (pytest.ExitCode.OK, pytest.ExitCode.NO_TESTS_COLLECTED):
        raise SystemExit(code)
    return plugin.keys


def main(mode, payload):
    if mode == 'facts':
        result = file_facts(*payload)
    elif mode == 'unittest':
        result = unittest_cases(payload)
    else:
        result = pytest_cases()
    print('\n' + json.dumps(result), flush=True)


if __name__ == '__main__':
    main(sys.argv[1], json.loads(sys.argv[2]))
