"""Run a Python test command and write per-test diff-proof observations."""
from itertools import batched
import json
from pathlib import Path
import sys
import unittest


def in_test_method(test, trace):
    while trace:
        frame = trace.tb_frame
        if frame.f_code.co_name == '_callTestMethod' and frame.f_locals.get('self') is test:
            return True
        trace = trace.tb_next
    return False


PROPERTY = 'coldverify_prove_outcome'


def report_status(item, call, report):
    if report.failed and report.when != 'call':
        return 'error'
    if getattr(report, 'wasxfail', None) is not None or (
            report.failed and str(report.longrepr).startswith('[XPASS(strict)]')):
        return 'xfail'
    if report.skipped:
        return 'skipped'
    if report.when != 'call':
        return None
    if report.passed:
        return 'passed'
    test = getattr(item, 'instance', None)
    if not isinstance(test, unittest.TestCase):
        return 'failed'
    if call.excinfo is None:
        return 'error'
    error = call.excinfo.value
    expecting_failure = (getattr(item.obj, '__unittest_expecting_failure__', False)
                         or getattr(type(test), '__unittest_expecting_failure__', False))
    if type(error).__name__ == '_UnexpectedSuccess' or expecting_failure and str(error).startswith('Unexpected success'):
        return 'xfail'
    if in_test_method(test, error.__traceback__) and isinstance(error, test.failureException):
        return 'failed'
    return 'error'


def pytest_configure(config):
    import pytest

    class Metadata:
        @pytest.hookimpl(wrapper=True, tryfirst=True)
        def pytest_runtest_makereport(self, item, call):
            report = yield
            if status := report_status(item, call, report):
                report.user_properties.append((PROPERTY, status))
            return report

    config.pluginmanager.register(Metadata())


class PytestResults:
    def __init__(self):
        self.cases = {}
        self.problem = None

    def pytest_collectreport(self, report):
        if report.failed:
            self.problem = 'pytest reported a collection error'

    def pytest_runtest_logreport(self, report):
        properties = dict(report.user_properties)
        status = properties.get(PROPERTY)
        if status and self.cases.get(report.nodeid) != 'error':
            self.cases[report.nodeid] = status
        if not status and (report.when == 'call' or report.failed or report.skipped):
            self.problem = 'pytest did not report the test outcome'


def remove_adapter_path():
    adapter_dir = str(Path(__file__).resolve().parent)
    if adapter_dir in sys.path:
        sys.path.remove(adapter_dir)


def run_unittest(mode, arguments):
    from junit_unittest import JUnitResult, case_id
    from unittest_evidence import cases

    remove_adapter_path()

    class UnittestResults(JUnitResult):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.started = {}
            self.checkout = Path.cwd()

        def startTest(self, test):
            if not isinstance(test, unittest.loader._FailedTest):
                module = sys.modules.get(type(test).__module__)
                source = getattr(module, '__file__', None)
                if source:
                    path = Path(source).resolve()
                    if path.is_relative_to(self.checkout):
                        name = case_id(test)
                        self.started[name] = f'{path.relative_to(self.checkout).as_posix()}::{name}'
            super().startTest(test)

        def addError(self, test, err):
            super().addError(test, err)
            self.case(test)['outcome'] = 'error'

        def addFailure(self, test, err):
            super().addFailure(test, err)
            if not in_test_method(test, err[2]):
                self.case(test)['outcome'] = 'error'

        def addExpectedFailure(self, test, err):
            super().addExpectedFailure(test, err)
            self.case(test)['outcome'] = 'xfail'

        def addUnexpectedSuccess(self, test):
            super().addUnexpectedSuccess(test)
            self.case(test)['outcome'] = 'xfail'

        def observations(self):
            kinds = {None: 'passed', 'failure': 'failed'}
            return {self.started[name]: kinds.get(case['outcome'], case['outcome'])
                    for name, case in self.cases.items() if name in self.started}

        def problem(self):
            if any(case_id(test) not in self.started for test, _ in self.errors):
                return 'unittest reported a loader or suite setup error'
            return None

    runner = unittest.TextTestRunner(resultclass=UnittestResults)
    if mode == 'discover':
        found = {}
        for start, pattern in batched(arguments, 2):
            suite = unittest.TestLoader().discover(start, pattern=pattern)
            for test in cases(suite):
                found.setdefault(case_id(test), test)
        result = runner.run(unittest.TestSuite(found.values()))
    else:
        program = unittest.main(module=None, argv=['unittest', *arguments], testRunner=runner, exit=False)
        result = program.result
    code = 1 if not result.wasSuccessful() else 0 if result.testsRun or result.skipped else 5
    return code, result.observations(), result.problem()


def main(mode, report, *arguments):
    if mode == 'pytest':
        remove_adapter_path()
        import pytest

        results = PytestResults()
        code = int(pytest.main(['-p', 'coldverify_prove_pytest', *arguments], plugins=[results]))
        observed, problem = results.cases, results.problem
    else:
        code, observed, problem = run_unittest(mode, arguments)
    Path(report).write_text(json.dumps({'cases': observed, 'problem': problem}), encoding='utf-8')
    return code


if __name__ == '__main__':
    raise SystemExit(main(*sys.argv[1:]))
