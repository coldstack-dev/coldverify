import os
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ci'))
import windows_lane
from test_plain_pytest_repo import OFFLINE_PYTEST

ENV = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}


def git(folder, *arguments):
    subprocess.run(['git', '-C', str(folder), '-c', 'user.name=t', '-c', 'user.email=t@t', *arguments], check=True, capture_output=True, env=ENV)


def repository(folder):
    subprocess.run(['git', 'init', '-q', '-b', 'main', str(folder)], check=True, env=ENV)
    (Path(folder) / 'app.py').write_text('print("hi")\n')
    git(folder, 'add', '.')
    git(folder, 'commit', '-qm', 'base')
    git(folder, 'checkout', '-qb', 'change')


def commit(folder, name, text):
    (Path(folder) / name).parent.mkdir(parents=True, exist_ok=True)
    (Path(folder) / name).write_text(text)
    git(folder, 'add', '.')
    git(folder, 'commit', '-qm', name)


class WindowsLaneGate(unittest.TestCase):
    def reason(self, name=None, text=''):
        with tempfile.TemporaryDirectory() as folder:
            repository(folder)
            if name:
                commit(folder, name, text)
            return windows_lane.windows_reason(folder)

    def test_default_branch_push_uses_before_even_when_main_is_the_candidate(self):
        for remove in (False, True):
            with self.subTest(remove=remove), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                repository(root)
                git(root, 'checkout', '-q', 'main')
                commit(root, 'paths.py', 'import os\nIS = os.name == "nt"\n' if remove else 'IS = False\n')
                before = windows_lane.git(root, 'rev-parse', 'HEAD').stdout.decode().strip()
                commit(root, 'paths.py', 'IS = False\n' if remove else 'import os\nIS = os.name == "nt"\n')
                after = windows_lane.git(root, 'rev-parse', 'HEAD').stdout.decode().strip()
                event = root / 'push.json'
                event.write_text(json.dumps({'before': before, 'after': after}))
                with patch.dict(os.environ, GITHUB_EVENT_NAME='push', GITHUB_EVENT_PATH=str(event), GITHUB_WORKSPACE=str(root)):
                    self.assertIn('paths.py', windows_lane.windows_reason(root) or '')

    def test_push_with_unavailable_before_fails_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            repository(root)
            git(root, 'checkout', '-q', 'main')
            after = windows_lane.git(root, 'rev-parse', 'HEAD').stdout.decode().strip()
            event = root / 'push.json'
            event.write_text(json.dumps({'before': 'a' * 40, 'after': after}))
            with patch.dict(os.environ, GITHUB_EVENT_NAME='push', GITHUB_EVENT_PATH=str(event), GITHUB_WORKSPACE=str(root)):
                self.assertIsNotNone(windows_lane.windows_reason(root))

    def test_pull_request_uses_its_actual_base_for_removed_windows_code(self):
        for remove in (False, True):
            with self.subTest(remove=remove), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                subprocess.run(['git', 'init', '-q', '-b', 'trunk', folder], check=True, env=ENV)
                commit(root, 'paths.py', 'import os\nIS = os.name == "nt"\n' if remove else 'IS = False\n')
                base = windows_lane.git(root, 'rev-parse', 'HEAD').stdout.decode().strip()
                git(root, 'checkout', '-qb', 'change')
                commit(root, 'paths.py', 'IS = False\n' if remove else 'VALUE = 1\n')
                event = root / 'event.json'
                event.write_text(json.dumps({'pull_request': {'base': {'sha': base}}}))
                with patch.dict(os.environ, GITHUB_EVENT_NAME='pull_request', GITHUB_EVENT_PATH=str(event), GITHUB_WORKSPACE=str(root)):
                    reason = windows_lane.windows_reason(root)
                if remove:
                    self.assertIn('paths.py', reason or '')
                else:
                    self.assertIsNone(reason)

    def test_pull_request_with_missing_or_unavailable_base_fails_closed(self):
        for payload in ({}, {'pull_request': {'base': {'sha': 'a' * 40}}}):
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                subprocess.run(['git', 'init', '-q', '-b', 'trunk', folder], check=True, env=ENV)
                commit(root, 'app.py', 'VALUE = 1\n')
                event = root / 'event.json'
                event.write_text(json.dumps(payload))
                with patch.dict(os.environ, GITHUB_EVENT_NAME='pull_request', GITHUB_EVENT_PATH=str(event), GITHUB_WORKSPACE=str(root)):
                    self.assertIn('cannot inspect', windows_lane.windows_reason(root) or '')

    def test_unanchored_actions_events_fail_closed(self):
        for event_name in ('workflow_dispatch', 'schedule', 'pull_request_target', 'merge_group'):
            with self.subTest(event=event_name), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                repository(root)
                git(root, 'checkout', '-q', 'main')
                commit(root, 'paths.py', 'import os\nIS = os.name == "nt"\n')
                event = root / 'event.json'
                event.write_text('{}')
                with patch.dict(os.environ, GITHUB_EVENT_NAME=event_name, GITHUB_EVENT_PATH=str(event), GITHUB_WORKSPACE=str(root)):
                    self.assertIn('cannot inspect', windows_lane.windows_reason(root) or '')

    def test_manual_runs_scan_present_and_removed_windows_code_and_allow_portable_sources(self):
        for topic in (False, True):
            for change in ('portable', 'remove', 'present'):
                with self.subTest(topic=topic, change=change), tempfile.TemporaryDirectory() as folder:
                    root = Path(folder)
                    subprocess.run(['git', 'init', '-q', '-b', 'trunk', folder], check=True, env=ENV)
                    commit(root, 'paths.py', 'import os\nIS = os.name == "nt"\n' if change == 'remove' else 'IS = False\n')
                    git(root, 'update-ref', 'refs/remotes/origin/trunk', 'HEAD')
                    if topic:
                        git(root, 'checkout', '-qb', 'change')
                    commit(root, 'paths.py', 'import os\nIS = os.name == "nt"\n' if change == 'present' else 'IS = False\nVALUE = 1\n')
                    if topic:
                        commit(root, 'README.md', 'later portable commit\n')
                    else:
                        git(root, 'update-ref', 'refs/remotes/origin/trunk', 'HEAD')
                    event = root / 'event.json'
                    event.write_text(json.dumps({'repository': {'default_branch': 'trunk'}}))
                    with patch.dict(os.environ, GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_EVENT_PATH=str(event), GITHUB_WORKSPACE=str(root)):
                        reason = windows_lane.windows_reason(root)
                    if change == 'portable':
                        self.assertIsNone(reason)
                    else:
                        self.assertIn('paths.py', reason or '')

    def test_portable_change_skips_the_windows_lane(self):
        self.assertIsNone(self.reason('lib/util.py', 'def add(a, b):\n    return a + b\n'))

    def test_windows_suffix_file_requires_the_lane(self):
        self.assertIn('build.ps1', self.reason('build.ps1', 'Write-Output hi\n'))

    def test_windows_specific_code_requires_the_lane(self):
        self.assertIn('winpath.py', self.reason('winpath.py', 'import sys\nIS = sys.platform == "win32"\n'))

    def test_json_data_mentioning_powershell_does_not_require_the_lane(self):
        self.assertIsNone(self.reason('notes.json', '{"shell": "powershell"}\n'))

    def test_repository_shipping_a_windows_recipe_always_runs_the_lane(self):
        with tempfile.TemporaryDirectory() as folder:
            repository(folder)
            git(folder, 'checkout', '-q', 'main')
            commit(folder, '.fleet/verify.ps1', 'exit 0\n')
            git(folder, 'checkout', '-qb', 'docs')
            commit(folder, 'README.md', 'docs\n')
            self.assertIn('.fleet/verify.ps1', windows_lane.windows_reason(folder) or '')

    def test_untouched_windows_file_on_the_base_does_not_require_the_lane(self):
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run(['git', 'init', '-q', '-b', 'main', folder], check=True, env=ENV)
            commit(folder, 'old.bat', 'echo hi\n')
            git(folder, 'checkout', '-qb', 'change')
            commit(folder, 'lib.py', 'x = 1\n')
            self.assertIsNone(windows_lane.windows_reason(folder))

    def test_deleting_a_windows_file_requires_the_lane(self):
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run(['git', 'init', '-q', '-b', 'main', folder], check=True, env=ENV)
            commit(folder, 'old.bat', 'echo hi\n')
            git(folder, 'checkout', '-qb', 'change')
            git(folder, 'rm', '-q', 'old.bat')
            git(folder, 'commit', '-qm', 'drop')
            self.assertIn('old.bat', windows_lane.windows_reason(folder))

    def test_removing_windows_specific_code_requires_the_lane(self):
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run(['git', 'init', '-q', '-b', 'main', folder], check=True, env=ENV)
            commit(folder, 'paths.py', 'import sys\nIS = sys.platform == "win32"\n')
            git(folder, 'checkout', '-qb', 'change')
            commit(folder, 'paths.py', 'IS = False\n')
            self.assertIn('paths.py', windows_lane.windows_reason(folder))

    def test_removing_windows_code_from_quoted_filename_requires_the_lane(self):
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run(['git', 'init', '-q', '-b', 'main', folder], check=True, env=ENV)
            commit(folder, 'path ü.py', 'import sys\nIS = sys.platform == "win32"\n')
            git(folder, 'checkout', '-qb', 'change')
            commit(folder, 'path ü.py', 'IS = False\n')
            self.assertIn('path ü.py', windows_lane.windows_reason(folder) or '')

    def test_unlistable_directory_runs_the_lane(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertIn('Windows', windows_lane.windows_reason(folder))


class GenericLinuxVerify(unittest.TestCase):
    def run_generic(self, files, env=None):
        with tempfile.TemporaryDirectory() as folder:
            for name, text in files.items():
                (Path(folder) / name).parent.mkdir(parents=True, exist_ok=True)
                (Path(folder) / name).write_text(text)
            return subprocess.run([sys.executable, str(ROOT / 'ci/generic_verify.py')], cwd=folder, capture_output=True, text=True,
                                  env={**os.environ, **env} if env else None)

    def test_python_tests_pass(self):
        result = self.run_generic({'test_ok.py': 'import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertTrue(True)\n'})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('python tests passed: 1', result.stdout)

    def test_failing_python_test_fails(self):
        result = self.run_generic({'test_bad.py': 'import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertTrue(False)\n'})
        self.assertNotEqual(result.returncode, 0)

    def test_root_conftest_selects_pytest_so_bare_test_functions_run(self):
        result = self.run_generic({
            'conftest.py': '',
            'test_ok.py': 'import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertTrue(True)\n',
            'test_bare.py': 'def test_function():\n    assert False\n'})
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_bare_pytest_functions_without_pytest_config_run_under_pytest(self):
        result = self.run_generic({'calc.py': 'def add(a, b):\n    return a + b\n',
                                   'test_calc.py': 'from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n'},
                                  OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('python tests passed: 1', result.stdout)

    def test_a_failing_bare_pytest_function_without_pytest_config_fails(self):
        result = self.run_generic({'calc_test.py': 'def test_add():\n    assert 1 + 1 == 3\n'}, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('1 failed', result.stdout)

    def test_a_test_def_in_a_docstring_keeps_a_failing_load_tests_suite_under_unittest(self):
        result = self.run_generic({'test_hook.py': (
            '"""Example:\ndef test_example():\n    pass\n"""\nimport unittest\n\n\n'
            'class T(unittest.TestCase):\n    def test_a(self):\n        pass\n\n\n'
            'def broken():\n    raise AssertionError("hook")\n\n\n'
            'def load_tests(loader, tests, pattern):\n'
            '    return unittest.TestSuite([tests, unittest.FunctionTestCase(broken)])\n'
        )}, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn('passed', result.stdout)

    def test_a_failing_load_tests_hook_in_an_ancestor_package_fails_the_run(self):
        result = self.run_generic({
            'pkg/__init__.py': ('import unittest\n\n\ndef broken():\n    raise AssertionError("hook")\n\n\n'
                                'def load_tests(loader, tests, pattern):\n'
                                '    return unittest.TestSuite([unittest.FunctionTestCase(broken)])\n'),
            'pkg/sub/__init__.py': '',
            'pkg/sub/test_unit.py': 'def test_unit():\n    assert True\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn('passed', result.stdout)

    def test_a_load_tests_hook_in_a_file_pytest_does_not_collect_fails_instead_of_dropping_it(self):
        result = self.run_generic({
            'testHook.py': ('import unittest\n\n\ndef broken():\n    raise AssertionError("hook")\n\n\n'
                            'def load_tests(loader, tests, pattern):\n'
                            '    return unittest.TestSuite([unittest.FunctionTestCase(broken)])\n'),
            'test_ok.py': 'def test_ok():\n    assert True\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('Add .fleet/verify.sh', result.stdout)
        self.assertNotIn('passed', result.stdout)

    def test_pytest_config_does_not_skip_the_mixed_runner_refusal(self):
        result = self.run_generic({
            'conftest.py': '',
            'testHook.py': ('import unittest\n\n\ndef broken():\n    raise AssertionError("hook")\n\n\n'
                            'def load_tests(loader, tests, pattern):\n'
                            '    return unittest.TestSuite([unittest.FunctionTestCase(broken)])\n'),
            'test_ok.py': 'def test_ok():\n    assert True\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('Add .fleet/verify.sh', result.stdout)
        self.assertNotIn('passed', result.stdout)

    def test_a_test_helper_module_without_tests_does_not_block_pytest(self):
        result = self.run_generic({
            'testutils.py': 'def make_numbers():\n    return [1, 2]\n',
            'test_ok.py': 'from testutils import make_numbers\n\n\ndef test_ok():\n    assert make_numbers() == [1, 2]\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('python tests passed: 1', result.stdout)

    def test_an_inherited_failing_test_in_a_file_pytest_does_not_collect_fails_instead_of_dropping_it(self):
        result = self.run_generic({
            'base.py': 'import unittest\n\n\nclass BaseCase(unittest.TestCase):\n    def test_legacy(self):\n        self.fail("legacy")\n',
            'testLegacy.py': 'from base import BaseCase\n\n\nclass Legacy(BaseCase):\n    pass\n',
            'test_ok.py': 'def test_ok():\n    assert True\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('Add .fleet/verify.sh', result.stdout)
        self.assertNotIn('passed', result.stdout)

    def test_a_pytest_class_with_a_plain_mixin_base_runs_under_pytest(self):
        result = self.run_generic({
            'test_feature.py': ('class FixtureMixin:\n    pass\n\n\nclass TestFeature(FixtureMixin):\n'
                                '    def test_feature(self):\n        assert False\n'),
            'test_ok.py': 'import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('1 failed', result.stdout)

    def test_a_partial_test_function_runs_under_pytest(self):
        result = self.run_generic({
            'test_bound.py': 'import functools\n\n\ndef check(value):\n    assert value == 2\n\n\ntest_bound = functools.partial(check, 3)\n',
            'test_ok.py': 'import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('1 failed', result.stdout)

    def test_a_package_load_tests_hook_with_a_helper_beside_it_runs_under_unittest(self):
        result = self.run_generic({
            'pkg/__init__.py': ('def load_tests(loader, tests, pattern):\n    from pkg import test_main\n'
                                '    return loader.loadTestsFromModule(test_main)\n'),
            'pkg/test_main.py': 'import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n',
            'pkg/test_helpers.py': 'def make():\n    return 1\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('python tests passed: 1', result.stdout)

    def test_a_callable_test_instance_pytest_does_not_collect_keeps_unittest(self):
        result = self.run_generic({
            'pkg/__init__.py': ('def load_tests(loader, tests, pattern):\n    from pkg import test_main\n'
                                '    return loader.loadTestsFromModule(test_main)\n'),
            'pkg/test_main.py': 'import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n',
            'pkg/test_helpers.py': 'class Helper:\n    def __call__(self):\n        return 1\n\n\ntest_helper = Helper()\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('python tests passed: 1', result.stdout)

    def test_a_unittest_case_pytest_skips_with_dunder_test_fails_instead_of_dropping_it(self):
        result = self.run_generic({
            'test_legacy.py': ('import unittest\n\n__test__ = False\n\n\nclass Legacy(unittest.TestCase):\n'
                               '    def test_legacy(self):\n        self.fail("legacy")\n'),
            'test_ok.py': 'def test_ok():\n    assert True\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('pytest would skip tests that unittest discovery runs (test_legacy.Legacy.test_legacy)', result.stdout)
        self.assertNotIn('passed', result.stdout)

    def test_a_non_callable_test_object_with_wrapped_keeps_unittest(self):
        result = self.run_generic({
            'test_helper.py': ('def check():\n    assert False\n\n\nclass Helper:\n    pass\n\n\n'
                               'Helper.__wrapped__ = staticmethod(check)\ntest_helper = Helper()\n'),
            'testLegacy.py': 'import unittest\n\n\nclass Legacy(unittest.TestCase):\n    def test_a(self):\n        pass\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('python tests passed: 1', result.stdout)

    def test_same_named_test_files_under_importlib_mode_run_under_pytest(self):
        result = self.run_generic({
            'pytest.ini': '[pytest]\naddopts = --import-mode=importlib\n',
            'test_same.py': 'def test_root():\n    assert True\n',
            'tests/test_same.py': 'def test_nested():\n    assert True\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('python tests passed: 2', result.stdout)

    def test_same_named_test_files_do_not_hide_a_unittest_case_pytest_skips(self):
        result = self.run_generic({
            'pytest.ini': '[pytest]\naddopts = --import-mode=importlib\n',
            'test_same.py': 'def test_root():\n    assert True\n',
            'tests/test_same.py': 'def test_nested():\n    assert True\n',
            'test_legacy.py': ('import unittest\n\n__test__ = False\n\n\nclass Legacy(unittest.TestCase):\n'
                               '    def test_legacy(self):\n        self.fail("legacy")\n'),
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('test_legacy.Legacy.test_legacy', result.stdout)
        self.assertNotIn('passed', result.stdout)

    def test_a_module_pytest_skips_at_import_runs_under_pytest(self):
        result = self.run_generic({
            'pytest.ini': '[pytest]\n',
            'test_ok.py': 'def test_ok():\n    assert True\n',
            'test_optional.py': 'from pytest import skip\n\nskip("optional integration unavailable", allow_module_level=True)\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('python tests passed: 1', result.stdout)

    def test_nested_modules_pytest_skips_at_import_run_under_pytest(self):
        skip = 'from pytest import skip\n\nskip("optional integration unavailable", allow_module_level=True)\n'
        result = self.run_generic({
            'pytest.ini': '[pytest]\n',
            'test_ok.py': 'def test_ok():\n    assert True\n',
            'pkg/__init__.py': '',
            'pkg/test_optional.py': skip,
            'tests/test_optional.py': skip,
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('python tests passed: 1', result.stdout)

    def test_a_module_that_fails_to_import_still_fails_instead_of_counting_as_skipped(self):
        result = self.run_generic({
            'pytest.ini': '[pytest]\n',
            'test_ok.py': 'def test_ok():\n    assert True\n',
            'test_broken.py': 'import missing_module_for_coldverify\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn('python tests passed', result.stdout)

    def test_a_test_case_imported_into_a_pytest_file_does_not_cover_its_own_module(self):
        result = self.run_generic({
            'testLegacy.py': ('import unittest\n\n\ndef setUpModule():\n    raise RuntimeError("module setup")\n\n\n'
                              'class Legacy(unittest.TestCase):\n    def test_legacy(self):\n        pass\n'),
            'test_ok.py': 'from testLegacy import Legacy\n\n\ndef test_ok():\n    assert True\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('pytest would skip tests that unittest discovery runs (testLegacy.Legacy.test_legacy)', result.stdout)
        self.assertNotIn('passed', result.stdout)

    def test_a_test_case_imported_from_a_helper_module_runs_under_pytest(self):
        result = self.run_generic({
            'helpers.py': 'import unittest\n\n\nclass SharedCase(unittest.TestCase):\n    def test_shared(self):\n        pass\n',
            'test_ok.py': 'from helpers import SharedCase\n\n\ndef test_ok():\n    assert True\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('python tests passed: 2', result.stdout)

    def test_a_test_case_imported_from_a_helper_with_set_up_module_fails_instead_of_dropping_it(self):
        result = self.run_generic({
            'helpers.py': ('import unittest\n\n\ndef setUpModule():\n    raise RuntimeError("helper setup")\n\n\n'
                           'class SharedCase(unittest.TestCase):\n    def test_shared(self):\n        pass\n'),
            'test_ok.py': 'from helpers import SharedCase\n\n\ndef test_ok():\n    assert True\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('pytest would skip tests that unittest discovery runs (helpers.SharedCase.test_shared)', result.stdout)
        self.assertNotIn('passed', result.stdout)

    def test_a_test_case_imported_from_a_helper_with_tear_down_module_fails_instead_of_dropping_it(self):
        result = self.run_generic({
            'helpers.py': ('import unittest\n\n\ndef tearDownModule():\n    raise RuntimeError("helper teardown")\n\n\n'
                           'class SharedCase(unittest.TestCase):\n    def test_shared(self):\n        pass\n'),
            'test_ok.py': 'from helpers import SharedCase\n\n\ndef test_ok():\n    assert True\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('pytest would skip tests that unittest discovery runs (helpers.SharedCase.test_shared)', result.stdout)
        self.assertNotIn('passed', result.stdout)

    def test_a_module_cleanup_registered_by_an_imported_helper_fails_instead_of_dropping_it(self):
        result = self.run_generic({
            'helpers.py': ('import unittest\n\n\ndef broken_cleanup():\n    raise RuntimeError("cleanup")\n\n\n'
                           'unittest.addModuleCleanup(broken_cleanup)\n\n\n'
                           'class SharedCase(unittest.TestCase):\n    def test_shared(self):\n        pass\n'),
            'test_ok.py': 'from helpers import SharedCase\n\n\ndef test_ok():\n    assert True\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('pytest would skip tests that unittest discovery runs (unittest.addModuleCleanup)', result.stdout)
        self.assertNotIn('passed', result.stdout)

    def test_a_module_cleanup_registered_by_a_test_module_fails_instead_of_dropping_it(self):
        result = self.run_generic({
            'test_ok.py': ('import unittest\n\n\ndef broken_cleanup():\n    raise RuntimeError("cleanup")\n\n\n'
                           'unittest.addModuleCleanup(broken_cleanup)\n\n\n'
                           'class T(unittest.TestCase):\n    def test_a(self):\n        pass\n\n\ndef test_ok():\n    assert True\n'),
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('pytest would skip tests that unittest discovery runs (unittest.addModuleCleanup)', result.stdout)
        self.assertNotIn('passed', result.stdout)

    def test_a_module_cleanup_registered_in_set_up_module_fails_instead_of_dropping_it(self):
        result = self.run_generic({
            'test_ok.py': ('import unittest\n\n\ndef broken_cleanup():\n    raise RuntimeError("cleanup")\n\n\n'
                           'def setUpModule():\n    unittest.addModuleCleanup(broken_cleanup)\n\n\n'
                           'class T(unittest.TestCase):\n    def test_a(self):\n        pass\n\n\ndef test_ok():\n    assert True\n'),
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('pytest would skip tests that unittest discovery runs (unittest.addModuleCleanup)', result.stdout)
        self.assertNotIn('passed', result.stdout)

    def test_a_failing_module_cleanup_registered_through_a_helper_in_set_up_module_fails_the_run(self):
        result = self.run_generic({
            'test_ok.py': ('import unittest\n\n\ndef cleanup():\n    raise RuntimeError("module cleanup failed")\n\n\n'
                           'def register_cleanup():\n    unittest.addModuleCleanup(cleanup)\n\n\n'
                           'def setUpModule():\n    register_cleanup()\n\n\n'
                           'class T(unittest.TestCase):\n    def test_a(self):\n        pass\n\n\ndef test_ok():\n    assert True\n'),
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('RuntimeError: module cleanup failed', result.stdout)
        self.assertIn('FAILED: python tests', result.stdout)

    def test_a_failing_module_cleanup_registered_inside_a_test_fails_the_run(self):
        result = self.run_generic({
            'test_ok.py': ('import unittest\n\n\ndef cleanup():\n    raise RuntimeError("module cleanup failed")\n\n\n'
                           'class T(unittest.TestCase):\n    def test_unit(self):\n        unittest.addModuleCleanup(cleanup)\n\n\n'
                           'def test_ok():\n    assert True\n'),
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('RuntimeError: module cleanup failed', result.stdout)
        self.assertIn('FAILED: python tests', result.stdout)

    def test_a_failing_module_cleanup_after_an_expected_failure_fails_the_run(self):
        result = self.run_generic({
            'test_ok.py': ('import unittest\n\nfrom pytest import mark\n\n\ndef cleanup():\n    raise RuntimeError("module cleanup failed")\n\n\n'
                           'def register_cleanup():\n    unittest.addModuleCleanup(cleanup)\n\n\n'
                           'def setUpModule():\n    register_cleanup()\n\n\n'
                           'class T(unittest.TestCase):\n    def test_unit(self):\n        pass\n\n\n'
                           '@getattr(mark, "xfail")\ndef test_known_bug():\n    assert False\n'),
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('RuntimeError: module cleanup failed', result.stdout)
        self.assertIn('FAILED: python tests', result.stdout)

    def test_a_failing_module_cleanup_after_an_expected_failure_reports_a_failed_teardown(self):
        with tempfile.TemporaryDirectory() as folder:
            reports = Path(folder) / 'teardown.json'
            result = self.run_generic({
                'conftest.py': ('import json\nimport os\nimport pathlib\n\n\ndef pytest_runtest_logreport(report):\n'
                                '    if report.when == "teardown" and report.nodeid.endswith("test_known_bug"):\n'
                                '        pathlib.Path(os.environ["TEARDOWN_REPORT"]).write_text('
                                'json.dumps([report.outcome, hasattr(report, "wasxfail")]))\n'),
                'test_ok.py': ('import unittest\n\nfrom pytest import mark\n\n\ndef cleanup():\n    raise RuntimeError("module cleanup failed")\n\n\n'
                               'def register_cleanup():\n    unittest.addModuleCleanup(cleanup)\n\n\n'
                               'def setUpModule():\n    register_cleanup()\n\n\n'
                               'class T(unittest.TestCase):\n    def test_unit(self):\n        pass\n\n\n'
                               '@getattr(mark, "xfail")\ndef test_known_bug():\n    assert False\n'),
            }, {**OFFLINE_PYTEST, 'TEARDOWN_REPORT': str(reports)})
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertEqual(json.loads(reports.read_text()), ['failed', False])
        self.assertIn('RuntimeError: module cleanup failed', result.stdout)

    def test_a_failing_module_cleanup_after_a_failing_fixture_teardown_reports_a_failed_teardown(self):
        with tempfile.TemporaryDirectory() as folder:
            reports, junit = Path(folder) / 'teardown.json', Path(folder) / 'junit'
            junit.mkdir()
            result = self.run_generic({
                'conftest.py': ('import json\nimport os\nimport pathlib\n\n\ndef pytest_runtest_logreport(report):\n'
                                '    if report.when == "teardown" and report.nodeid.endswith("test_known_bug"):\n'
                                '        pathlib.Path(os.environ["TEARDOWN_REPORT"]).write_text('
                                'json.dumps([report.outcome, hasattr(report, "wasxfail")]))\n'),
                'test_ok.py': ('import unittest\n\nfrom pytest import fixture, mark\n\n\n'
                               'def cleanup():\n    raise RuntimeError("module cleanup failed")\n\n\n'
                               'def register_cleanup():\n    unittest.addModuleCleanup(cleanup)\n\n\n'
                               'def setUpModule():\n    register_cleanup()\n\n\n'
                               '@fixture\ndef broken_teardown():\n    yield\n    raise ValueError("fixture teardown failed")\n\n\n'
                               'class T(unittest.TestCase):\n    def test_unit(self):\n        pass\n\n\n'
                               '@getattr(mark, "xfail")(raises=ValueError)\ndef test_known_bug(broken_teardown):\n'
                               '    raise ValueError("known bug")\n'),
            }, {**OFFLINE_PYTEST, 'TEARDOWN_REPORT': str(reports), 'COLD_VERIFY_JUNIT_DIR': str(junit),
                'COLD_VERIFY_JUNIT_KEY': 'k'})
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertEqual(json.loads(reports.read_text()), ['failed', False])
            self.assertIn('<error message="failed on teardown', (junit / 'pytest.xml').read_text())
            self.assertIn('module cleanup failed', (junit / 'pytest.xml').read_text())
        self.assertIn('RuntimeError: module cleanup failed', result.stdout)

    def test_a_module_cleanup_that_calls_pytest_fail_after_an_expected_failure_reports_a_failed_teardown(self):
        with tempfile.TemporaryDirectory() as folder:
            reports, junit = Path(folder) / 'teardown.json', Path(folder) / 'junit'
            junit.mkdir()
            result = self.run_generic({
                'conftest.py': ('import json\nimport os\nimport pathlib\n\n\ndef pytest_runtest_logreport(report):\n'
                                '    if report.when == "teardown" and report.nodeid.endswith("test_known_bug"):\n'
                                '        pathlib.Path(os.environ["TEARDOWN_REPORT"]).write_text('
                                'json.dumps([report.outcome, hasattr(report, "wasxfail")]))\n'),
                'test_ok.py': ('import unittest\n\nfrom pytest import fail, mark\n\n\n'
                               'def cleanup():\n    fail("module cleanup failed")\n\n\n'
                               'def register_cleanup():\n    unittest.addModuleCleanup(cleanup)\n\n\n'
                               'def setUpModule():\n    register_cleanup()\n\n\n'
                               'class T(unittest.TestCase):\n    def test_unit(self):\n        pass\n\n\n'
                               '@getattr(mark, "xfail")\ndef test_known_bug():\n    assert False\n'),
            }, {**OFFLINE_PYTEST, 'TEARDOWN_REPORT': str(reports), 'COLD_VERIFY_JUNIT_DIR': str(junit),
                'COLD_VERIFY_JUNIT_KEY': 'k'})
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertEqual(json.loads(reports.read_text()), ['failed', False])
            self.assertIn('<error message="failed on teardown', (junit / 'pytest.xml').read_text())
            self.assertIn('module cleanup failed', (junit / 'pytest.xml').read_text())

    def test_a_passing_module_cleanup_registered_through_a_helper_runs_before_the_next_module(self):
        result = self.run_generic({
            'test_a.py': ('import pathlib\nimport unittest\n\n\ndef cleanup():\n    pathlib.Path("cleaned").write_text("yes")\n\n\n'
                          'def register_cleanup():\n    unittest.addModuleCleanup(cleanup)\n\n\n'
                          'def setUpModule():\n    register_cleanup()\n\n\n'
                          'class T(unittest.TestCase):\n    def test_a(self):\n        pass\n\n\ndef test_bare():\n    assert True\n'),
            'test_b.py': 'import pathlib\n\n\ndef test_cleanup_ran():\n    assert pathlib.Path("cleaned").read_text() == "yes"\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('python tests passed: 3', result.stdout)

    def test_a_function_marked_dunder_test_true_runs_under_pytest(self):
        result = self.run_generic({
            'test_ok.py': ('import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n\n\n'
                           'def check_feature():\n    assert False\n\n\ncheck_feature.__test__ = True\n'),
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('1 failed', result.stdout)

    def test_a_class_marked_dunder_test_true_runs_under_pytest(self):
        result = self.run_generic({
            'test_ok.py': ('import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n\n\n'
                           'class CheckSuite:\n    __test__ = True\n\n    def test_feature(self):\n        assert False\n'),
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('1 failed', result.stdout)

    def test_a_last_failed_addopts_in_pytest_config_runs_under_pytest(self):
        result = self.run_generic({
            'pytest.ini': '[pytest]\naddopts = --lf\n',
            'test_ok.py': 'import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('python tests passed: 1', result.stdout)

    def test_a_pytest_collection_error_refuses_instead_of_listing_part_of_the_tests(self):
        result = self.run_generic({
            'test_ok.py': 'import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n',
            'bad_test.py': 'import missing_module_for_coldverify\n\n\ndef test_bad():\n    pass\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('could not list the tests pytest collects', result.stdout)

    def test_a_test_file_only_unittest_discovers_runs_under_unittest(self):
        result = self.run_generic({'testFoo.py': 'import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n'})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('python tests passed: 1', result.stdout)

    def test_a_load_tests_hook_in_the_root_init_does_not_hide_a_failing_pytest_test(self):
        result = self.run_generic({
            '__init__.py': 'def load_tests(loader, tests, pattern):\n    return tests\n',
            'test_ok.py': 'import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n',
            'sub/__init__.py': '',
            'sub/test_bad.py': 'def test_bad():\n    assert 1 + 1 == 3\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('1 failed', result.stdout)

    def test_a_load_tests_hook_in_a_star_test_file_does_not_hide_its_failing_test(self):
        result = self.run_generic({
            'test_ok.py': 'import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n',
            'legacy_test.py': 'def load_tests(loader, tests, pattern):\n    return tests\n\n\ndef test_fail():\n    assert False\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('1 failed', result.stdout)

    def test_a_load_tests_hook_in_a_test_file_unittest_cannot_import_does_not_hide_its_failing_test(self):
        result = self.run_generic({
            'test_ok.py': 'import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n',
            'test_bad-name.py': 'def load_tests(loader, tests, pattern):\n    return tests\n\n\ndef test_fail():\n    assert False\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('1 failed', result.stdout)

    def test_a_load_tests_hook_unittest_cannot_reach_does_not_hide_a_failing_pytest_test(self):
        result = self.run_generic({
            'test_ok.py': 'import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n',
            'plain/pkg/__init__.py': 'def load_tests(loader, tests, pattern):\n    return tests\n',
            'plain/pkg/test_bad.py': 'def test_bad():\n    assert 1 + 1 == 3\n',
        }, OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('1 failed', result.stdout)

    def test_a_malformed_star_test_file_fails_the_run(self):
        result = self.run_generic({
            'legacy_test.py': 'def test_legacy(:\n',
            'test_ok.py': 'import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n',
        }, OFFLINE_PYTEST)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('legacy_test.py', result.stdout)
        self.assertNotIn('python tests passed', result.stdout)

    def test_a_plain_pytest_class_without_config_or_imports_runs_under_pytest(self):
        result = self.run_generic({'test_math.py': 'class TestMath:\n    def test_add(self):\n        assert 1 + 1 == 2\n'},
                                  OFFLINE_PYTEST)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('python tests passed: 1', result.stdout)

    def test_repository_with_no_tests_is_a_failure_not_a_pass(self):
        result = self.run_generic({'README.md': 'nothing\n'})
        self.assertEqual(result.returncode, 1)
        self.assertIn('no tests detected', result.stdout)

    def test_python_tests_that_all_skip_are_not_execution_evidence(self):
        result = self.run_generic({'test_skip.py': (
            'import unittest\nclass T(unittest.TestCase):\n'
            '    def test_skip(self): self.skipTest(\'not available (skipped=0)\')\n'
        )})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('no tests executed', result.stdout)

    def test_python_mixed_pass_and_skip_has_execution_evidence(self):
        result = self.run_generic({'test_mixed.py': (
            'import unittest\nclass T(unittest.TestCase):\n'
            '    def test_subtests(self):\n'
            '        with self.subTest(\'skip\'):\n'
            '            self.skipTest(\'not available\')\n'
            '        with self.subTest(\'pass\'):\n'
            '            self.assertTrue(True)\n'
        )})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('python tests passed: 1', result.stdout)

    def test_python_pass_with_skipped_class_fixture_has_execution_evidence(self):
        result = self.run_generic({'test_fixtures.py': (
            'import unittest\n'
            'class Passing(unittest.TestCase):\n'
            '    def test_pass(self): self.assertTrue(True)\n'
            'class Skipped(unittest.TestCase):\n'
            '    @classmethod\n'
            '    def setUpClass(cls): raise unittest.SkipTest(\'class unavailable\')\n'
            '    def test_skip(self): pass\n'
        )})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('python tests passed: 1', result.stdout)
        self.assertIn("skipped 'class unavailable'", result.stdout)

    def test_python_pass_with_skipped_module_fixture_has_execution_evidence(self):
        result = self.run_generic({
            'test_pass.py': (
                'import unittest\nclass T(unittest.TestCase):\n'
                '    def test_pass(self): self.assertTrue(True)\n'
            ),
            'test_skip_module.py': (
                'import unittest\n'
                'def setUpModule(): raise unittest.SkipTest(\'module unavailable\')\n'
                'class T(unittest.TestCase):\n'
                '    def test_skip(self): pass\n'
            ),
        })
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('python tests passed: 1', result.stdout)
        self.assertIn("skipped 'module unavailable'", result.stdout)

    def test_python_only_skipped_class_fixture_is_not_execution_evidence(self):
        result = self.run_generic({'test_skip.py': (
            'import unittest\n'
            'class Skipped(unittest.TestCase):\n'
            '    @classmethod\n'
            '    def setUpClass(cls): raise unittest.SkipTest(\'class unavailable\')\n'
            '    def test_skip(self): pass\n'
        )})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('no tests executed', result.stdout)
        self.assertIn("skipped 'class unavailable'", result.stdout)

    def test_python_only_skipped_module_fixture_is_not_execution_evidence(self):
        result = self.run_generic({'test_skip_module.py': (
            'import unittest\n'
            'def setUpModule(): raise unittest.SkipTest(\'module unavailable\')\n'
            'class T(unittest.TestCase):\n'
            '    def test_skip(self): pass\n'
        )})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('no tests executed', result.stdout)
        self.assertIn("skipped 'module unavailable'", result.stdout)

    def test_all_skipped_subtests_keep_method_execution_and_skip_reporting(self):
        result = self.run_generic({'test_subtests.py': (
            'import unittest\nclass T(unittest.TestCase):\n'
            '    def test_subtests(self):\n'
            '        with self.subTest(\'first\'): self.skipTest(\'first skip\')\n'
            '        with self.subTest(\'second\'): self.skipTest(\'second skip\')\n'
        )})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('python tests passed: 1', result.stdout)
        self.assertIn("skipped 'first skip'", result.stdout)
        self.assertIn("skipped 'second skip'", result.stdout)


if __name__ == '__main__':
    unittest.main()
