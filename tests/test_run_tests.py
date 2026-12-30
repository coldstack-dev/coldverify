import contextlib
import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/run_tests.py'
PROBE = '''import importlib.machinery
import os
import unittest
from unittest import mock


class Probe(unittest.TestCase):
    def test_probe(self):
        loader, compiled = importlib.machinery.SourceFileLoader, []
        original = loader.source_to_code

        def record(self, data, path, *args, **options):
            compiled.append(os.path.basename(path))
            return original(self, data, path, *args, **options)

        with mock.patch.object(loader, 'source_to_code', record):
            import helper
        print('CANARY value', helper.VALUE, 'compiled', compiled)
        self.assertLess(helper.VALUE, 3)
'''


def load_runner():
    spec = importlib.util.spec_from_file_location('run_tests_under_test', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RunTests(unittest.TestCase):
    def test_a_module_that_skips_at_import_prints_its_reason(self):
        runner = load_runner()
        with tempfile.TemporaryDirectory() as scratch:
            tests = Path(scratch)
            (tests / 'test_rt186_skipped.py').write_text("import unittest\nraise unittest.SkipTest('rt186 widget missing \\u00e9')\n")
            (tests / 'test_rt186_ok.py').write_text(
                'import unittest\n\n\nclass Ok(unittest.TestCase):\n    def test_ok(self):\n        pass\n')
            out = io.StringIO()
            with mock.patch.object(runner, 'TESTS', tests), mock.patch('sys.argv', ['run_tests.py', '--jobs', '1']), \
                    mock.patch.object(sys, 'path', list(sys.path)), mock.patch.dict(sys.modules), \
                    contextlib.redirect_stdout(out):
                code = runner.main()
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn('Skipped 1: rt186 widget missing \\xe9\n', out.getvalue())
        self.assertIn('Ran 2 tests', out.getvalue())

    def test_the_shared_job_cap_limits_the_runner_when_no_jobs_flag_is_given(self):
        runner = load_runner()
        with tempfile.TemporaryDirectory() as scratch:
            tests = Path(scratch)
            (tests / 'test_cap.py').write_text(
                'import unittest\n\n\nclass Ok(unittest.TestCase):\n    def test_ok(self):\n        pass\n')
            out = io.StringIO()
            with mock.patch.object(runner, 'TESTS', tests), mock.patch('sys.argv', ['run_tests.py']), \
                    mock.patch.dict('os.environ', COLD_VERIFY_JOBS='1'), \
                    mock.patch.object(sys, 'path', list(sys.path)), mock.patch.dict(sys.modules), \
                    contextlib.redirect_stdout(out):
                code = runner.main()
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn('(1 jobs)', out.getvalue())

    def test_summary_line_uses_standard_unittest_format(self):
        runner = load_runner()
        with tempfile.TemporaryDirectory() as scratch:
            tests = Path(scratch)
            (tests / 'test_summary.py').write_text(
                'import unittest\n\n\nclass Ok(unittest.TestCase):\n    def test_ok(self):\n        pass\n')
            out = io.StringIO()
            with mock.patch.object(runner, 'TESTS', tests), mock.patch('sys.argv', ['run_tests.py', '--jobs', '2']), \
                    mock.patch.object(sys, 'path', list(sys.path)), mock.patch.dict(sys.modules), \
                    contextlib.redirect_stdout(out):
                code = runner.main()
        output = out.getvalue()
        self.assertEqual(code, 0, output)
        self.assertRegex(output, r'(?m)^Ran 1 tests? in [0-9]+\.[0-9]+s$')
        self.assertIn('(2 jobs)', output)

    def test_running_twice_in_one_process_gives_the_same_result(self):
        self.test_a_module_that_skips_at_import_prints_its_reason()
        self.test_a_module_that_skips_at_import_prints_its_reason()


class CompileModules(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve() / 'repo'
        for name in ('scripts/run_tests.py', 'ci/verify_parallel.py', 'ci/junit_unittest.py'):
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, self.root / name)
        self.helper = self.root / 'tests/helper.py'
        self.helper.parent.mkdir()
        self.helper.write_text('VALUE = 1\n')
        (self.root / 'tests/test_probe.py').write_text(PROBE)

    def environment(self, **extra):
        env = {key: value for key, value in os.environ.items()
               if key not in ('CI', 'PYTHONPYCACHEPREFIX') and not key.startswith('COLD_VERIFY')}
        return {**env, 'PYTHONDONTWRITEBYTECODE': '1', **extra}

    def run_suite(self, *args, **extra):
        done = subprocess.run([sys.executable, str(self.root / 'scripts/run_tests.py'), '--jobs', '1', *args],
                              env=self.environment(**extra), text=True, capture_output=True)
        return done.returncode, done.stdout + done.stderr

    def run_main_in_ci(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.environment(CI='true'), clear=True), \
                mock.patch.object(sys, 'dont_write_bytecode', True), mock.patch.object(sys, 'pycache_prefix', None), \
                mock.patch.object(sys, 'path', list(sys.path)), mock.patch.dict(sys.path_importer_cache), \
                mock.patch.dict(sys.modules), mock.patch('sys.argv', ['run_tests.py', '--jobs', '1']), \
                contextlib.redirect_stdout(out):
            runner = load_runner()
            with mock.patch.object(runner, 'TESTS', self.root / 'tests'):
                code = runner.main()
        return code, out.getvalue()

    def edit_helper(self, value):
        before = self.helper.stat()
        self.helper.write_text(f'VALUE = {value}\n')
        os.utime(self.helper, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = self.helper.stat()
        self.assertEqual((after.st_size, after.st_mtime_ns), (before.st_size, before.st_mtime_ns))

    def test_ci_compiles_once_and_still_sees_an_edit_with_the_same_size_and_time(self):
        code, output = self.run_main_in_ci()
        self.assertEqual(code, 0, output)
        self.assertIn('CANARY value 1 compiled []\n', output)
        self.assertTrue(list((self.root / 'ci').glob('__pycache__/junit_unittest.*.pyc')))
        self.edit_helper(2)
        code, output = self.run_main_in_ci()
        self.assertEqual(code, 0, output)
        self.assertIn("CANARY value 2 compiled ['helper.py']\n", output)
        self.edit_helper(3)
        code, output = self.run_main_in_ci()
        self.assertEqual(code, 1, output)
        self.assertIn('::group::FAILED test_probe.Probe.test_probe ', output)
        self.edit_helper(1)
        code, output = self.run_suite(CI='true')
        self.assertEqual(code, 0, output)
        self.assertIn('CANARY value 1 compiled []\n', output)
        self.edit_helper(3)
        code, output = self.run_suite(CI='true')
        self.assertEqual(code, 1, output)
        self.assertIn('::group::FAILED test_probe.Probe.test_probe ', output)
        self.assertIn("CANARY value 3 compiled ['helper.py']\n", output)
        self.assertIn('AssertionError: 3 not less than 3', output)

    def test_development_runs_and_rejected_arguments_leave_no_cache(self):
        code, output = self.run_suite()
        self.assertEqual(code, 0, output)
        self.assertEqual(list(self.root.rglob('__pycache__')), [])
        code, output = self.run_suite('--jobs', '0', CI='true')
        self.assertEqual(code, 2, output)
        self.assertEqual(list(self.root.rglob('__pycache__')), [])

    def test_ci_does_not_compile_through_links(self):
        outside = self.root.parent / 'outside'
        outside.mkdir()
        (outside / 'linked.py').write_text('VALUE = 1\n')
        (self.root / 'tests/__pycache__').symlink_to(outside)
        (self.root / 'ci/linked.py').symlink_to(outside / 'linked.py')
        code, output = self.run_suite(CI='true')
        self.assertEqual(code, 0, output)
        self.assertEqual([path.name for path in outside.iterdir()], ['linked.py'])
        self.assertEqual(list((self.root / 'ci').glob('__pycache__/linked*')), [])

    def test_ci_reports_a_broken_module_with_or_without_a_writable_checkout(self):
        (self.root / 'tests/test_broken.py').write_text('def broken(:\n')
        folders = (self.root / 'ci', self.root / 'tests')
        for mode in (0o555, 0o755):
            with self.subTest(mode=oct(mode)):
                for folder in folders:
                    folder.chmod(mode)
                try:
                    code, output = self.run_suite(CI='true')
                finally:
                    for folder in folders:
                        folder.chmod(0o755)
                self.assertEqual(code, 1, output)
                self.assertIn('cannot load unittest.loader._FailedTest.test_broken', output)
                self.assertIn('SyntaxError', output)


if __name__ == '__main__':
    unittest.main()
