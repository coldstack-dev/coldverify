import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ci'))
spec = importlib.util.spec_from_file_location('verify_repro', ROOT / 'ci/verify_repro.py')
repro = importlib.util.module_from_spec(spec)
spec.loader.exec_module(repro)


class ChangedCases(unittest.TestCase):
    def test_other_language_test_entrypoints_are_not_treated_as_assets(self):
        self.assertTrue(repro.unsupported_test('tests/test_regression.ps1'))
        self.assertTrue(repro.unsupported_test('tests/RegressionTest.cs'))
        self.assertTrue(repro.unsupported_test('Example.Tests/RegressionTests.cs'))
        self.assertTrue(repro.unsupported_test('src/RegressionTest.java'))
        self.assertTrue(repro.unsupported_test('tests/integration.rs'))
        self.assertTrue(repro.unsupported_test('src/test/java/ExampleTest.java'))
        self.assertFalse(repro.unsupported_test('tests/fixtures/input.js'))
        self.assertFalse(repro.unsupported_test('tests/fixtures/example.rs'))

    def test_body_distinguishes_a_bug_fix_from_discussion(self):
        self.assertFalse(repro.is_bug_fix('Add a gate', 'feat/gate', 'Bug-fix tests can pass before a fix.'))
        self.assertTrue(repro.is_bug_fix('Update behavior', 'work/change', 'This PR fixes a bug.'))
        self.assertTrue(repro.is_bug_fix('Update behavior', 'work/change', 'type: bug'))

    def test_abstract_test_helpers_are_not_run_as_cases(self):
        cases = repro.methods('class SharedAssertions(ABC):\n def test_value(self):\n  assert False\nclass Check(SharedAssertions, unittest.TestCase):\n pass\n')
        self.assertEqual(list(cases), ['Check.test_value'])

    def test_inherited_test_is_selected_for_concrete_case(self):
        cases = repro.methods('class Mixin:\n def test_value(self):\n  assert False\nclass Check(Mixin, unittest.TestCase):\n pass\n')
        self.assertEqual(list(cases), ['Check.test_value'])

    def test_qualified_base_does_not_collide_with_local_class_name(self):
        cases = repro.methods('class TestCase(unittest.TestCase):\n def test_value(self):\n  assert True\n')
        self.assertEqual(list(cases), ['TestCase.test_value'])

    def test_multiple_inheritance_respects_method_resolution_order(self):
        source = 'class Root(unittest.TestCase):\n def test_value(self):\n  assert VALUE == 0\nclass Override(Root):\n def test_value(self):\n  assert True\nclass Plain(Root):\n pass\nclass Combined(Plain, Override):\n pass\n'
        before = repro.methods(source)
        after = repro.methods(source.replace('VALUE == 0', 'VALUE == 1'))
        self.assertNotEqual(before['Root.test_value'], after['Root.test_value'])
        self.assertEqual(before['Combined.test_value'], after['Combined.test_value'])

    def test_method_changes_are_detected_without_running_unchanged_cases(self):
        before = repro.methods('class TestThing(unittest.TestCase):\n def test_old(self):\n  assert True\n')
        after = repro.methods('class TestThing(unittest.TestCase):\n def test_old(self):\n  assert True\n def test_new(self):\n  assert False\n')
        self.assertEqual([name for name, node in after.items() if before.get(name) != node], ['TestThing.test_new'])


    def test_only_new_or_changed_pytest_functions_are_selected(self):
        before = repro.methods('def test_old():\n    assert True\ndef helper():\n    pass\n')
        after = repro.methods('def test_old():\n    assert True\ndef test_new():\n    assert False\ndef helper():\n    pass\n')
        self.assertEqual(sorted(after), ['test_new', 'test_old'])
        self.assertEqual([name for name, node in after.items() if before.get(name) != node], ['test_new'])


class GateBehavior(unittest.TestCase):
    def test_unexpected_success_is_not_a_passing_repro(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            test = Path(tmp) / 'test_expected.py'
            test.write_text('import unittest\nclass Check(unittest.TestCase):\n @unittest.expectedFailure\n def test_value(self):\n  pass\n')
            self.assertEqual(repro.run_case(test, 'Check.test_value'), 2)

    def test_hung_repro_is_an_error(self):
        import os
        import sys
        from unittest.mock import patch
        with patch.object(repro, 'CASE_TIMEOUT', 0.1):
            self.assertEqual(repro.run_test([sys.executable, '-c', 'import time; time.sleep(30)'], Path.cwd(), dict(os.environ)), 2)

    def test_import_time_exit_is_not_a_test_result(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            test = Path(tmp) / 'test_exit.py'
            for exit_code in (0, 1):
                test.write_text(f'raise SystemExit({exit_code})\n')
                self.assertEqual(repro.run_case(test, 'Check.test_value'), 2)

    def test_dataclass_and_package_relative_import_run(self):
        import tempfile
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp, patch.dict('sys.modules'):
            package = Path(tmp) / 'repro_package'
            package.mkdir()
            (package / '__init__.py').write_text('')
            (package / 'helper.py').write_text('VALUE = 1\n')
            test = package / 'test_value.py'
            test.write_text('from __future__ import annotations\nfrom dataclasses import dataclass\nfrom .helper import VALUE\nimport unittest\n@dataclass\nclass Item:\n value: int\nclass Check(unittest.TestCase):\n def test_value(self):\n  self.assertEqual(Item(VALUE).value, 1)\n')
            self.assertEqual(repro.run_case(test, 'Check.test_value'), 0)

    def test_detached_checkout_can_verify_without_pr_metadata(self):
        import os
        import subprocess
        import tempfile
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            subprocess.run(['git', '-C', tmp, 'init', '-q'], check=True)
            subprocess.run(['git', '-C', tmp, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@localhost', 'commit', '--allow-empty', '-qm', 'base'], check=True)
            subprocess.run(['git', '-C', tmp, 'checkout', '-q', '--detach'], check=True)
            self.assertEqual(repro.gate(Path(tmp)), 0)

    def test_changed_package_support_files_are_overlaid_on_base(self):
        import subprocess
        import tempfile
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return subprocess.check_output(['git', '-C', tmp, *args], stderr=subprocess.DEVNULL, text=True).strip()
            git('init', '-q', '-b', 'main')
            git('config', 'user.name', 'Fixture')
            git('config', 'user.email', 'fixture@localhost')
            (root / '.gitignore').write_text('.cold/\n')
            (root / 'value.py').write_text('VALUE = 0\n')
            git('add', '.')
            git('commit', '-qm', 'base')
            base = git('rev-parse', 'HEAD')
            git('switch', '-qc', 'fix/fixture')
            (root / 'value.py').write_text('VALUE = 1\n')
            (root / 'tests').mkdir()
            (root / 'tests/__init__.py').write_text('')
            (root / 'tests/helpers').mkdir()
            (root / 'tests/helpers/__init__.py').write_text('')
            (root / 'tests/helpers/expected.py').write_text('import json\nfrom pathlib import Path\nEXPECTED = json.loads(Path(__file__).with_name("link.json").read_text())["value"]\n')
            (root / 'tests/helpers/expected.json').write_text('{"value": 1}')
            (root / 'tests/helpers/link.json').symlink_to('expected.json')
            (root / 'tests/helpers/input.js').write_text('fixture data')
            (root / 'tests/unit').mkdir()
            (root / 'tests/unit/__init__.py').write_text('')
            (root / 'tests/unit/test_value.py').write_text('import os\nimport unittest\nfrom value import VALUE\nfrom tests.helpers.expected import EXPECTED\nclass Check(unittest.TestCase):\n def test_value(self):\n  self.assertNotIn("COLD_TEST_SECRET", os.environ)\n  self.assertEqual(VALUE, EXPECTED)\n')
            git('add', '.')
            git('commit', '-qm', 'fix')
            head = git('rev-parse', 'HEAD')
            with patch.dict('os.environ', {'COLD_TEST_SECRET': 'fixture-secret'}), patch.object(repro, 'metadata', return_value=('fix fixture', '', base, head)):
                self.assertEqual(repro.gate(root), 0)

    def test_imported_test_base_runs_its_inherited_repro(self):
        import subprocess
        import tempfile
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return subprocess.check_output(['git', '-C', tmp, *args], stderr=subprocess.DEVNULL, text=True).strip()
            git('init', '-q', '-b', 'main')
            git('config', 'user.name', 'Fixture')
            git('config', 'user.email', 'fixture@localhost')
            (root / '.gitignore').write_text('.cold/\n')
            (root / 'value.py').write_text('VALUE = 0\n')
            git('add', '.')
            git('commit', '-qm', 'base')
            base = git('rev-parse', 'HEAD')
            git('switch', '-qc', 'fix/fixture')
            (root / 'value.py').write_text('VALUE = 1\n')
            (root / 'tests').mkdir()
            (root / 'tests/__init__.py').write_text('')
            (root / 'tests/helper.py').write_text('import unittest\nfrom value import VALUE\nclass BaseCase(unittest.TestCase):\n def test_value(self):\n  self.assertEqual(VALUE, 1)\n')
            (root / 'tests/test_value.py').write_text('from .helper import BaseCase\nclass Check(BaseCase):\n pass\n')
            git('add', '.')
            git('commit', '-qm', 'fix')
            head = git('rev-parse', 'HEAD')
            with patch.object(repro, 'metadata', return_value=('fix fixture', '', base, head)):
                self.assertEqual(repro.gate(root), 0)

    def repro_run_paths(self, tmp, runner_temp):
        import os
        import subprocess
        from unittest.mock import patch
        root = Path(tmp) / 'repo'
        seen = Path(tmp) / 'seen.txt'
        root.mkdir()
        def git(*args):
            return subprocess.check_output(['git', '-C', str(root), *args], stderr=subprocess.DEVNULL, text=True).strip()
        git('init', '-q', '-b', 'main')
        git('config', 'user.name', 'Fixture')
        git('config', 'user.email', 'fixture@localhost')
        (root / 'value.py').write_text('VALUE = 0\n')
        git('add', '.')
        git('commit', '-qm', 'base')
        base = git('rev-parse', 'HEAD')
        git('switch', '-qc', 'fix/fixture')
        (root / 'value.py').write_text('VALUE = 1\n')
        (root / 'test_value.py').write_text(f'import unittest\nfrom value import VALUE\nclass Check(unittest.TestCase):\n def test_value(self):\n  open({str(seen)!r}, "a").write(__file__ + "\\n")\n  self.assertEqual(VALUE, 1)\n')
        git('add', '.')
        git('commit', '-qm', 'fix')
        head = git('rev-parse', 'HEAD')
        with patch.dict(os.environ, {'RUNNER_TEMP': runner_temp}), patch.object(repro, 'metadata', return_value=('fix fixture', '', base, head)):
            self.assertEqual(repro.gate(root), 0)
        runs = [Path(path).resolve() for path in seen.read_text().splitlines()]
        self.assertEqual(len(runs), 3, 'base, head, then base once more')
        return runs

    def test_work_dir_follows_runner_temp(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            runner_temp = Path(tmp) / 'runner-temp'
            runner_temp.mkdir()
            for path in self.repro_run_paths(tmp, str(runner_temp)):
                self.assertTrue(path.is_relative_to(runner_temp.resolve()), path)

    def test_empty_runner_temp_keeps_the_system_temp_dir(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            for path in self.repro_run_paths(tmp, ''):
                work_dir = path.parents[1]
                self.assertTrue(work_dir.name.startswith('cold-repro-'), path)
                self.assertEqual(work_dir.parent, Path(tempfile.gettempdir()).resolve())

    def test_new_inherited_case_in_existing_test_file_is_selected(self):
        import subprocess
        import tempfile
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return subprocess.check_output(['git', '-C', tmp, *args], stderr=subprocess.DEVNULL, text=True).strip()
            git('init', '-q', '-b', 'main')
            git('config', 'user.name', 'Fixture')
            git('config', 'user.email', 'fixture@localhost')
            (root / '.gitignore').write_text('.cold/\n')
            (root / 'value.py').write_text('VALUE = 0\n')
            (root / 'tests').mkdir()
            (root / 'tests/__init__.py').write_text('')
            (root / 'tests/helper.py').write_text('import unittest\nfrom value import VALUE\nclass BaseCase(unittest.TestCase):\n def test_value(self):\n  self.assertEqual(VALUE, 1)\n')
            (root / 'tests/test_value.py').write_text('from .helper import BaseCase\n')
            git('add', '.')
            git('commit', '-qm', 'base')
            base = git('rev-parse', 'HEAD')
            git('switch', '-qc', 'fix/fixture')
            (root / 'value.py').write_text('VALUE = 1\n')
            (root / 'tests/test_value.py').write_text('from .helper import BaseCase\nclass Check(BaseCase):\n pass\n')
            git('add', '.')
            git('commit', '-qm', 'fix')
            head = git('rev-parse', 'HEAD')
            with patch.object(repro, 'metadata', return_value=('fix fixture', '', base, head)):
                self.assertEqual(repro.gate(root), 0)

    def test_new_support_module_next_to_test_is_overlaid(self):
        import subprocess
        import tempfile
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return subprocess.check_output(['git', '-C', tmp, *args], stderr=subprocess.DEVNULL, text=True).strip()
            git('init', '-q', '-b', 'main')
            git('config', 'user.name', 'Fixture')
            git('config', 'user.email', 'fixture@localhost')
            (root / '.gitignore').write_text('.cold/\n')
            (root / 'value.py').write_text('VALUE = 0\n')
            git('add', '.')
            git('commit', '-qm', 'base')
            base = git('rev-parse', 'HEAD')
            git('switch', '-qc', 'fix/fixture')
            (root / 'value.py').write_text('VALUE = 1\n')
            (root / 'install').mkdir()
            (root / 'install/helper.py').write_text('EXPECTED = 1\n')
            (root / 'install/test_value.py').write_text('import unittest\nfrom value import VALUE\nfrom helper import EXPECTED\nclass Check(unittest.TestCase):\n def test_value(self):\n  self.assertEqual(VALUE, EXPECTED)\n')
            git('add', '.')
            git('commit', '-qm', 'fix')
            head = git('rev-parse', 'HEAD')
            with patch.object(repro, 'metadata', return_value=('fix fixture', '', base, head)):
                self.assertEqual(repro.gate(root), 0)

    def test_outer_pr_event_does_not_apply_to_fixture_workspace(self):
        import os
        import tempfile
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture = root / 'fixture'
            fixture.mkdir()
            with patch.dict(os.environ, {'GITHUB_EVENT_NAME': 'pull_request', 'GITHUB_WORKSPACE': str(root)}):
                self.assertTrue(repro.pr_event_applies(root))
                self.assertFalse(repro.pr_event_applies(fixture))
                self.assertEqual(repro.gate(fixture), 0)

    def test_archive_without_pr_metadata_does_not_block_verification(self):
        import os
        import tempfile
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            self.assertEqual(repro.gate(Path(tmp)), 0)

    def test_github_merge_checkout_tests_the_actual_head(self):
        import json
        import os
        import subprocess
        import tempfile
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return subprocess.check_output(['git', '-C', tmp, *args], stderr=subprocess.DEVNULL, text=True).strip()
            git('init', '-q', '-b', 'main')
            git('config', 'user.name', 'Fixture')
            git('config', 'user.email', 'fixture@localhost')
            (root / '.gitignore').write_text('.cold/\n')
            (root / 'value.py').write_text('VALUE = 0\n')
            (root / 'test_existing.py').write_text('import unittest\nclass Existing(unittest.TestCase):\n def test_existing(self):\n  self.assertEqual(1, 1)\n')
            git('add', '.')
            git('commit', '-qm', 'base')
            git('switch', '-qc', 'fix/fixture')
            (root / 'value.py').write_text('VALUE = 1\n')
            (root / 'test_value.py').write_text('import unittest\nfrom value import VALUE\nclass Check(unittest.TestCase):\n def test_value(self):\n  self.assertEqual(VALUE, 1)\n')
            git('add', '.')
            git('commit', '-qm', 'fix')
            head = git('rev-parse', 'HEAD')
            git('switch', '-q', 'main')
            (root / 'unrelated').write_text('base update')
            (root / 'test_existing.py').write_text('import unittest\nclass Existing(unittest.TestCase):\n def test_existing(self):\n  self.assertEqual(2, 2)\n')
            git('add', '.')
            git('commit', '-qm', 'base update')
            base = git('rev-parse', 'HEAD')
            git('merge', '--no-ff', '-qm', 'merge PR', head)
            with patch.dict(os.environ, {'GITHUB_EVENT_NAME': 'pull_request', 'GITHUB_HEAD_REF': 'fix/fixture', 'GITHUB_WORKSPACE': str(root)}), patch.object(repro, 'metadata', return_value=('fix fixture', '', base, head)):
                self.assertEqual(repro.gate(root), 0)
            receipt = json.loads((root / '.cold/verify-repro.json').read_text())
            self.assertEqual(receipt['head'], head)
            self.assertEqual(len(receipt['tests']), 1)
            self.assertEqual(receipt['tests'][0]['base_exit'], 1)
            self.assertEqual(receipt['tests'][0]['head_exit'], 0)

    def test_base_pass_does_not_prove_the_fix(self):
        self.check_gate(1, 1, 0, 'FAIL')

    def test_base_failure_and_head_pass_prove_the_fix(self):
        self.check_gate(0, 0, 1, 'PASS')

    def test_import_error_does_not_count_as_reproduction(self):
        self.check_gate(None, 1, 2, 'FAIL')

    def check_gate(self, base_value, expected, base_exit, result):
        import json
        import subprocess
        import tempfile
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return subprocess.check_output(['git', '-C', tmp, *args], stderr=subprocess.DEVNULL, text=True).strip()
            git('init', '-q', '-b', 'main')
            git('config', 'user.name', 'Fixture')
            git('config', 'user.email', 'fixture@localhost')
            (root / '.gitignore').write_text('.cold/\n')
            if base_value is not None:
                (root / 'value.py').write_text(f'VALUE = {base_value}\n')
            git('add', '.')
            git('commit', '-qm', 'base')
            base = git('rev-parse', 'HEAD')
            git('switch', '-qc', 'fix/fixture')
            (root / 'value.py').write_text('VALUE = 1\n')
            (root / 'test_value.py').write_text('import unittest\nfrom value import VALUE\nclass Check(unittest.TestCase):\n def test_value(self):\n  self.assertEqual(VALUE, 1)\n')
            git('add', '.')
            git('commit', '-qm', 'fix')
            head = git('rev-parse', 'HEAD')
            with patch.dict('os.environ', {'GIT_DIR': '/nonexistent/cold-repro-git'}), patch.object(repro, 'metadata', return_value=('fix fixture', '', base, head)):
                self.assertEqual(repro.gate(root), expected)
            receipt = json.loads((root / '.cold/verify-repro.json').read_text())
            self.assertEqual(receipt['result'], result)
            self.assertEqual(receipt['tests'][0]['base_exit'], base_exit)
            self.assertEqual(receipt['tests'][0]['head_exit'], 0)


class ReproOutputExcerpts(unittest.TestCase):
    def test_each_side_keeps_a_redacted_excerpt_of_its_output(self):
        import subprocess
        import tempfile
        from unittest.mock import patch
        token = 'ghp_' + 'A1b2C3d4' * 4
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return subprocess.check_output(['git', '-C', tmp, *args], stderr=subprocess.DEVNULL, text=True).strip()
            git('init', '-q', '-b', 'main')
            git('config', 'user.name', 'Fixture')
            git('config', 'user.email', 'fixture@localhost')
            (root / '.gitignore').write_text('.cold/\n')
            (root / 'value.py').write_text('VALUE = 0\n')
            git('add', '.')
            git('commit', '-qm', 'base')
            base = git('rev-parse', 'HEAD')
            git('switch', '-qc', 'fix/fixture')
            (root / 'value.py').write_text('VALUE = 1\n')
            (root / 'test_value.py').write_text(
                'import unittest\nfrom value import VALUE\nclass Check(unittest.TestCase):\n def test_value(self):\n'
                f'  print("using {token}")\n  self.assertEqual(VALUE, 1, "value is wrong")\n')
            git('add', '.')
            git('commit', '-qm', 'fix')
            head = git('rev-parse', 'HEAD')
            with patch.object(repro, 'metadata', return_value=('fix fixture', '', base, head)):
                self.assertEqual(repro.gate(root), 0)
            test = json.loads((root / '.cold/verify-repro.json').read_text())['tests'][0]
        self.assertIn('AssertionError: 0 != 1 : value is wrong', test['base_output'])
        self.assertIn('OK', test['head_output'])
        for side in ('base_output', 'head_output'):
            self.assertIn('using [REDACTED]', test[side])
            self.assertNotIn(token, test[side])
            self.assertLessEqual(len(test[side]), repro.OUTPUT_LIMIT + 3)


    def test_a_long_log_keeps_its_ends_and_never_shows_a_secret_cut_at_a_chunk_edge(self):
        import os
        import sys
        token = 'ghp_' + 'Z9y8X7w6' * 4
        key = '-----BEGIN RSA PRIVATE ' 'KEY-----\nMIIEsecretkeymaterial\n-----END RSA PRIVATE KEY-----'
        script = ('import sys; w = sys.stdout.write; w("first " + "x" * 50 + " "); w(sys.argv[1] + " " + "y" * 5000 + " ");'
                  ' w(sys.argv[2] + "\\npassword: hunter2hunter2\\nlast")')
        captured = []
        self.assertEqual(repro.run_test([sys.executable, '-c', script, token, key], Path.cwd(), dict(os.environ), captured, limit=60), 0)
        found = captured[0]
        self.assertTrue(found.startswith('first') and found.endswith('last'), found)
        for secret in (token[:12], 'secretkeymaterial', 'hunter2'):
            self.assertNotIn(secret, found)

    def test_a_log_cut_inside_an_unfinished_private_key_hides_the_key_body(self):
        import os
        import sys
        script = ('import sys; w = sys.stdout.write; w("started " + "x" * 5000 + "\\n-----BEGIN RSA PRIVATE ' 'KEY-----\\n");'
                  ' w("MIIEsecret12\\nabcSecret9\\n" * 50)')
        captured = []
        self.assertEqual(repro.run_test([sys.executable, '-c', script], Path.cwd(), dict(os.environ), captured, limit=60), 0)
        self.assertNotIn('ecret', captured[0])
        self.assertTrue(captured[0].startswith('started'), captured[0])

    def test_a_background_child_holding_the_pipe_does_not_lose_printed_output(self):
        import os
        import sys
        script = ('import subprocess, sys; subprocess.Popen([sys.executable, "-c", "import time; time.sleep(8)"]);'
                  ' print("Ran 1 test OK", flush=True)')
        captured = []
        self.assertEqual(repro.run_test([sys.executable, '-c', script], Path.cwd(), dict(os.environ), captured), 0)
        self.assertIn('Ran 1 test OK', captured[0])

    def test_a_whitespace_only_or_short_log_is_kept_whole(self):
        self.assertEqual(repro.output_excerpt(b' ' * 70, b' ' * 70, True), '…')
        self.assertEqual(repro.output_excerpt(b'ok\n', b'', False), 'ok')

    def test_a_captured_run_holds_at_most_two_chunks_in_memory(self):
        import os
        import sys
        captured = []
        script = 'import sys; sys.stdout.write("a " * 2_000_000 + "end")'
        repro.run_test([sys.executable, '-c', script], Path.cwd(), dict(os.environ), captured, limit=1000)
        self.assertTrue(captured[0].endswith('end'))
        self.assertLessEqual(len(captured[0]), repro.OUTPUT_LIMIT + 3)


class NothingReproducedIsIncomplete(unittest.TestCase):
    def repo(self, tmp, change_tests):
        import subprocess
        root = Path(tmp)
        def git(*args):
            return subprocess.check_output(['git', '-C', tmp, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@localhost',
                                            *args], stderr=subprocess.DEVNULL, text=True).strip()
        git('init', '-q', '-b', 'main')
        (root / '.gitignore').write_text('.cold/\n')
        (root / 'value.py').write_text('VALUE = 0\n')
        git('add', '.')
        git('commit', '-qm', 'base')
        base = git('rev-parse', 'HEAD')
        git('switch', '-qc', 'feature')
        (root / 'value.py').write_text('VALUE = 1\n')
        if change_tests:
            (root / 'test_value.py').write_text('import unittest\nfrom value import VALUE\nclass Check(unittest.TestCase):\n def test_value(self):\n  self.assertEqual(VALUE, 1)\n')
        git('add', '.')
        git('commit', '-qm', 'change')
        return root, base, git('rev-parse', 'HEAD')

    def gate(self, root, details, reason=None):
        from unittest.mock import patch
        with patch.dict('os.environ', {'GIT_DIR': '/nonexistent/cold-repro-git'}):
            code = repro.gate(root, True, reason, details)
        return code, json.loads((root / '.cold/verify-repro.json').read_text())

    def parallel_fixture(self):
        import subprocess
        import tempfile
        root, base, _ = self.repo(self.enterContext(tempfile.TemporaryDirectory()), True)
        for letter in 'abc':
            (root / f'test_{letter}.py').write_bytes((root / 'test_value.py').read_bytes())
        subprocess.run(['git', 'add', '.'], cwd=root, check=True)
        subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@localhost',
                        'commit', '-qm', 'more tests'], cwd=root, check=True)
        return root, ['Change value', '', base, repro.git(root, 'rev-parse', 'HEAD').decode().strip()]

    def test_parallel_proofs_preserve_serial_receipt_and_initialize_once(self):
        import threading
        from unittest.mock import patch
        root, details = self.parallel_fixture()

        def measure(jobs):
            active = {'--list': set(), '--case': set()}
            peaks = dict.fromkeys(active, 0)
            seen = {'--list': 0, '--case': 0}
            barriers = {phase: threading.Barrier(2, timeout=5) for phase in active} if jobs > 1 else {}
            lock = threading.Lock()
            homes = set()

            def replay(command, directory, env, capture=None):
                phase, path = command[2:4]
                with lock:
                    self.assertNotIn(env['HOME'], homes)
                    homes.add(env['HOME'])
                    self.assertNotIn(directory, active[phase])
                    active[phase].add(directory)
                    peaks[phase] = max(peaks[phase], len(active[phase]))
                    seen[phase] += 1
                    wait = jobs > 1 and seen[phase] <= 2
                if wait:
                    barriers[phase].wait()
                with lock:
                    peaks[phase] = max(peaks[phase], len(active[phase]))
                    active[phase].remove(directory)
                if phase == '--list':
                    Path(command[-1]).write_text('["Check.test_value"]')
                    return 0
                capture.append(path)
                return int(directory.name != 'head')

            with patch.dict(os.environ, COLD_VERIFY_JOBS=str(jobs)), patch.object(repro, 'run_test', replay), \
                 patch.object(repro, 'project_python', wraps=repro.project_python) as setup:
                code, receipt = self.gate(root, details)
            self.assertEqual(code, 0, receipt)
            self.assertEqual([call.args[2] for call in setup.call_args_list], ['base', 'head', 'again'])
            self.assertEqual(len(homes), 16)
            self.assertEqual([(t['name'], t['kind']) for t in receipt['tests']],
                             [(f'test_{part}.py::Check.test_value', 'proof') for part in ('a', 'b', 'c', 'value')])
            return peaks, (root / '.cold/verify-repro.json').read_bytes()

        single, expected = measure(1)
        multiple, actual = measure(4)
        self.assertEqual(single, {'--list': 1, '--case': 1})
        self.assertGreater(min(multiple.values()), 1)
        self.assertEqual(actual, expected)
        self.assertEqual(repro.git(root, 'worktree', 'list').count(b'\n'), 1)

    def test_parallel_cases_get_isolated_checkouts_across_worker_reuse(self):
        import subprocess
        import tempfile
        from unittest.mock import patch
        root, base, _ = self.repo(self.enterContext(tempfile.TemporaryDirectory()), True)
        writer = (
            "from pathlib import Path\n"
            "import unittest\n"
            "from value import VALUE\n"
            "class Check(unittest.TestCase):\n"
            "    def test_value(self):\n"
            "        marker = Path('contaminated.txt')\n"
            "        self.assertFalse(marker.exists(), 'checkout leaked from another case')\n"
            "        marker.write_text('written', encoding='utf-8')\n"
            "        self.assertEqual(VALUE, 1)\n"
        )
        for name in ('test_a.py', 'test_b.py', 'test_c.py'):
            (root / name).write_text(writer, encoding='utf-8')
        subprocess.run(['git', 'add', '.'], cwd=root, check=True)
        subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@localhost',
                        'commit', '-qm', 'dirtying tests'], cwd=root, check=True)
        head = repro.git(root, 'rev-parse', 'HEAD').decode().strip()
        with patch.dict(os.environ, COLD_VERIFY_JOBS='2'):
            code, receipt = self.gate(root, ['Change value', '', base, head])
        self.assertEqual(code, 0, receipt)
        self.assertEqual([(t['name'], t['kind']) for t in receipt['tests']],
                         [(f'test_{part}.py::Check.test_value', 'proof') for part in ('a', 'b', 'c', 'value')])
        self.assertEqual(repro.git(root, 'worktree', 'list').count(b'\n'), 1)

    def test_parallel_cases_have_independent_git_state(self):
        import subprocess
        import tempfile
        from unittest.mock import patch
        root, base, _ = self.repo(self.enterContext(tempfile.TemporaryDirectory()), True)
        sync = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, other in (('a', 'b'), ('b', 'a')):
            (root / f'test_{name}.py').write_text(
                "from pathlib import Path\n"
                "import subprocess, time, unittest\n"
                "from value import VALUE\n"
                "class Check(unittest.TestCase):\n"
                "    def test_value(self):\n"
                f"        mine = 'staged_{name}.txt'\n"
                "        Path(mine).write_text('ok', encoding='utf-8')\n"
                "        subprocess.run(['git', 'add', mine], check=True)\n"
                f"        subprocess.run(['git', 'config', '--local', 'coldverify.worker', '{name}'], check=True)\n"
                f"        subprocess.run(['git', 'tag', 'worker-{name}'], check=True)\n"
                f"        sync = Path({str(sync)!r})\n"
                "        side = Path.cwd().name\n"
                f"        (sync / f'ready_{name}_{{side}}').write_text('1', encoding='utf-8')\n"
                "        deadline = time.monotonic() + 5\n"
                f"        peer = sync / f'ready_{other}_{{side}}'\n"
                "        while not peer.exists() and time.monotonic() < deadline:\n"
                "            time.sleep(0.01)\n"
                "        self.assertTrue(peer.exists(), 'workers did not overlap during git mutations')\n"
                "        staged = subprocess.check_output(['git', 'diff', '--cached', '--name-only'], text=True).splitlines()\n"
                "        self.assertEqual(staged, [mine])\n"
                "        worker_cfg = subprocess.check_output(['git', 'config', '--local', '--get', 'coldverify.worker'], text=True).strip()\n"
                f"        self.assertEqual(worker_cfg, '{name}')\n"
                "        tags = subprocess.check_output(['git', 'tag', '--list', 'worker-*'], text=True).splitlines()\n"
                f"        self.assertEqual(tags, ['worker-{name}'])\n"
                "        objects = [p for p in (Path('.git') / 'objects').rglob('*') if p.is_file()]\n"
                "        self.assertTrue(objects)\n"
                "        self.assertTrue(all(p.stat().st_nlink == 1 for p in objects), 'hardlinked git object')\n"
                "        self.assertEqual(VALUE, 1)\n",
                encoding='utf-8',
            )
        subprocess.run(['git', 'add', '.'], cwd=root, check=True)
        subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@localhost',
                        'commit', '-qm', 'git state tests'], cwd=root, check=True)
        head = repro.git(root, 'rev-parse', 'HEAD').decode().strip()
        with patch.dict(os.environ, COLD_VERIFY_JOBS='3'):
            code, receipt = self.gate(root, ['Change value', '', base, head])
        self.assertEqual(code, 0, receipt)
        self.assertEqual([(t['name'], t['kind']) for t in receipt['tests']],
                         [(f'test_{part}.py::Check.test_value', 'proof') for part in ('a', 'b', 'value')])
        leaked_cfg = subprocess.run(['git', '-C', str(root), 'config', '--local', '--get', 'coldverify.worker'],
                                    capture_output=True, text=True, check=False)
        self.assertNotEqual(leaked_cfg.returncode, 0)
        self.assertEqual(repro.git(root, 'tag', '--list', 'worker-*'), b'')
        self.assertEqual(repro.git(root, 'worktree', 'list').count(b'\n'), 1)

    def test_parallel_partial_repeat_worktree_failure_leaves_no_registration(self):
        import shutil
        import tempfile
        from unittest.mock import patch
        root, details = self.parallel_fixture()
        stale_parent = Path(self.enterContext(tempfile.TemporaryDirectory()))
        stale_dir = stale_parent / 'stale-other'
        repro.git(root, 'worktree', 'add', '--detach', str(stale_dir), details[2])
        shutil.rmtree(stale_dir)
        real_setup_git = repro.setup_git

        def fail_after_register(repo, *args):
            if args[:2] == ('worktree', 'add') and Path(args[3]).name == 'base-again':
                real_setup_git(repo, *args)
                shutil.rmtree(args[3])
                raise repro.NoRepro('git worktree add failed: post-checkout hook failed')
            return real_setup_git(repo, *args)

        with patch.dict(os.environ, COLD_VERIFY_JOBS='4'), patch.object(repro, 'setup_git', fail_after_register):
            code, receipt = self.gate(root, details)
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'))
        self.assertIn('post-checkout hook failed', receipt['error'])
        self.assertEqual([(t['name'], t['kind']) for t in receipt['tests']],
                         [('test_a.py::Check.test_value', 'unconfirmed')])
        listed = repro.git(root, 'worktree', 'list', '--porcelain').decode()
        self.assertNotIn('base-again', listed)
        self.assertIn(str(stale_dir), listed)
        repro.git(root, 'worktree', 'prune')

    def test_only_sandboxed_base_and_head_environments_are_built_at_the_same_time(self):
        import threading
        from unittest.mock import patch
        original = repro.project_python
        for exercised, local in ((True, True), (True, False), (False, True)):
            sandboxed = exercised and local
            root, details = self.parallel_fixture()
            both = threading.Barrier(2, timeout=10)
            events = []

            def setup(directory, scratch, label, *args):
                events.append(('start', label))
                if sandboxed and label in ('base', 'head'):
                    try:
                        both.wait()
                    except threading.BrokenBarrierError:
                        pass
                built = original(directory, scratch, label, *args)
                events.append(('end', label))
                return built

            with self.subTest(exercised=exercised, local=local), \
                    patch.object(repro.platform, 'system', return_value='Linux'), patch.object(repro, 'project_python', setup):
                repro.gate(root, True, None, details, exercised, local=local)
                if sandboxed:
                    self.assertEqual(sorted(events[:2]), [('start', 'base'), ('start', 'head')])
                else:
                    self.assertEqual(events[:4], [('start', 'base'), ('end', 'base'), ('start', 'head'), ('end', 'head')])

    def test_a_failed_base_environment_is_reported_before_a_failed_head_one(self):
        import threading
        from unittest.mock import patch
        root, details = self.parallel_fixture()
        head_failed = threading.Event()

        def setup(directory, scratch, label, *args):
            if label == 'head':
                head_failed.set()
            else:
                self.assertTrue(head_failed.wait(10))
            raise RuntimeError(f'{label} setup failed')

        with patch.object(repro.platform, 'system', return_value='Linux'), patch.object(repro, 'project_python', setup):
            code = repro.gate(root, True, None, details, True)
        receipt = json.loads((root / '.cold/verify-repro.json').read_text())
        self.assertEqual((code, receipt['error']), (1, 'base setup failed'))
        self.assertEqual(repro.git(root, 'worktree', 'list').count(b'\n'), 1)

    def test_parallel_failed_repeat_setup_records_only_first_unconfirmed(self):
        from unittest.mock import patch
        root, details = self.parallel_fixture()
        original = repro.project_python
        attempts = []

        def setup(directory, scratch, label, *args):
            if label == 'again':
                attempts.append(directory)
                raise RuntimeError('repeat setup failed')
            return original(directory, scratch, label, *args)

        with patch.dict(os.environ, COLD_VERIFY_JOBS='4'), patch.object(repro, 'project_python', setup):
            code, receipt = self.gate(root, details)
        self.assertEqual((code, receipt['error']), (1, 'repeat setup failed'))
        self.assertEqual(len(attempts), 1)
        self.assertEqual([(t['name'], t['kind']) for t in receipt['tests']],
                         [('test_a.py::Check.test_value', 'unconfirmed')])
        self.assertEqual(repro.git(root, 'worktree', 'list').count(b'\n'), 1)

    def test_parallel_base_exception_in_repeat_setup_does_not_leak_partial_state(self):
        from unittest.mock import patch
        root, details = self.parallel_fixture()
        original_setup = repro.project_python
        original_run = repro.run_test
        attempts = []
        again_pythons = []

        class StopSetup(BaseException):
            pass

        def setup(directory, scratch, label, *args):
            if label == 'again':
                attempts.append(directory)
                raise StopSetup('interrupted repeat setup')
            return original_setup(directory, scratch, label, *args)

        def spy_run(command, directory, *args, **kwargs):
            if directory.name == 'base-again':
                again_pythons.append(command[0])
            return original_run(command, directory, *args, **kwargs)

        with patch.dict(os.environ, COLD_VERIFY_JOBS='4'), \
             patch.object(repro, 'project_python', setup), \
             patch.object(repro, 'run_test', spy_run):
            with self.assertRaises(StopSetup):
                self.gate(root, details)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(again_pythons, [])
        self.assertEqual(repro.git(root, 'worktree', 'list').count(b'\n'), 1)

    def test_invalid_jobs_env_fails_repro_gate(self):
        from unittest.mock import patch
        root, details = self.parallel_fixture()
        with patch.dict(os.environ, COLD_VERIFY_JOBS='0'):
            code, receipt = self.gate(root, details)
        self.assertEqual(code, 1)
        self.assertIn('COLD_VERIFY_JOBS', receipt['error'])

    def test_a_change_without_a_new_test_is_incomplete_not_a_failure_or_a_pass(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root, base, head = self.repo(tmp, change_tests=False)
            code, receipt = self.gate(root, ['Change value', '', base, head])
            self.assertEqual(code, 2)
            self.assertEqual(receipt['result'], 'INCOMPLETE')
            self.assertIn('nothing reproduces the claim', receipt['error'])

    def test_an_opt_out_is_recorded_and_is_incomplete_not_a_pass(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root, base, head = self.repo(tmp, change_tests=True)
            code, receipt = self.gate(root, ['Change value', '', base, head], reason='only a docs change')
            self.assertEqual(code, 2)
            self.assertEqual(receipt['result'], 'INCOMPLETE')
            self.assertEqual(receipt['opt_out_reason'], 'only a docs change')
            self.assertEqual(receipt['tests'], [])

    def test_uncommitted_work_is_incomplete(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root, base, head = self.repo(tmp, change_tests=True)
            (root / 'value.py').write_text('VALUE = 2\n')
            code, receipt = self.gate(root, ['Change value', '', base, head])
            self.assertEqual(code, 2)
            self.assertIn('commit all changes', receipt['error'])


class InfrastructureErrorsAreIncomplete(unittest.TestCase):
    repo = NothingReproducedIsIncomplete.repo
    gate = NothingReproducedIsIncomplete.gate

    def test_a_failed_fetch_is_incomplete_with_the_git_error(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root, _, head = self.repo(tmp, change_tests=True)
            code, receipt = self.gate(root, ['Change value', '', 'f' * 40, head])
            self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'))
            self.assertTrue(receipt['error'].startswith('git fetch --depth=1 failed: '), receipt['error'])
            self.assertIn('origin', receipt['error'])

    def test_a_failed_worktree_add_is_incomplete_with_the_git_error(self):
        import subprocess
        import tempfile
        from unittest.mock import patch
        real = repro.git

        def git(root, *args):
            if args[:2] == ('worktree', 'add') and args[-1] == head:
                raise subprocess.CalledProcessError(128, ['git', *args], stderr=b'fatal: could not create work tree dir')
            return real(root, *args)

        with tempfile.TemporaryDirectory() as tmp:
            root, base, head = self.repo(tmp, change_tests=True)
            with patch.object(repro, 'git', side_effect=git):
                code, receipt = self.gate(root, ['Change value', '', base, head])
            self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'))
            self.assertEqual(receipt['error'], 'git worktree add failed: fatal: could not create work tree dir')
            self.assertEqual(real(root, 'worktree', 'list', '--porcelain').decode().count('worktree '), 1)


class MixedReproCases(unittest.TestCase):
    def check_mixed_gate(self, cases, expected):
        import contextlib
        import io
        import subprocess
        import tempfile
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return subprocess.check_output(['git', '-C', tmp, *args], stderr=subprocess.DEVNULL, text=True).strip()
            git('init', '-q', '-b', 'main')
            git('config', 'user.name', 'Fixture')
            git('config', 'user.email', 'fixture@localhost')
            (root / '.gitignore').write_text('.cold/\n')
            (root / 'value.py').write_text('VALUE = 0\n')
            git('add', '.')
            git('commit', '-qm', 'base')
            base = git('rev-parse', 'HEAD')
            (root / 'value.py').write_text('VALUE = 1\n')
            bodies = {
                'proof': 'self.assertEqual(VALUE, 1)',
                'acceptance': 'self.assertIn(VALUE, (0, 1))',
                'red': 'self.assertEqual(VALUE, 0)',
                'unchanged': 'self.skipTest("historical skip")',
                'lost': 'self.skipTest("head skip") if VALUE else self.assertEqual(VALUE, 0)',
                'unfixed': 'self.skipTest("head skip") if VALUE else self.fail("still broken")',
            }
            source = 'import unittest\nfrom value import VALUE\nclass Check(unittest.TestCase):\n'
            source += ''.join(f' def test_{name}(self):\n  {bodies[name]}\n' for name in cases)
            (root / 'test_value.py').write_text(source)
            git('add', '.')
            git('commit', '-qm', 'fix')
            head = git('rev-parse', 'HEAD')
            output = io.StringIO()
            with patch.object(repro, 'metadata', return_value=('fix fixture', '', base, head)), contextlib.redirect_stdout(output):
                code = repro.gate(root)
            receipt = json.loads((root / '.cold/verify-repro.json').read_text())
            self.assertEqual((code, receipt['result']), expected)
            kinds = {t['name'].split('test_')[-1]: t.get('kind') for t in receipt['tests']}
            self.assertEqual(kinds, {name: name if name in ('proof', 'acceptance', 'unchanged') else 'regression' for name in cases})
            for test in receipt['tests']:
                self.assertIn(f"{test['name']}: base={test['base_exit']} head={test['head_exit']} ({test['kind']})", output.getvalue())

    def test_proof_and_acceptance_pass(self):
        self.check_mixed_gate(('proof', 'acceptance'), (0, 'PASS'))

    def test_acceptance_only_fails(self):
        self.check_mixed_gate(('acceptance',), (1, 'FAIL'))

    def test_proof_and_red_head_fail(self):
        self.check_mixed_gate(('proof', 'red'), (1, 'FAIL'))

    def test_proof_and_unchanged_skip_pass(self):
        self.check_mixed_gate(('proof', 'unchanged'), (0, 'PASS'))

    def test_base_pass_to_head_skip_fails(self):
        self.check_mixed_gate(('proof', 'lost'), (1, 'FAIL'))

    def test_base_failure_to_head_skip_fails(self):
        self.check_mixed_gate(('proof', 'unfixed'), (1, 'FAIL'))



class ProofMustExerciseTheChange(unittest.TestCase):
    BASE_APP = 'def login(expired):\n    return not expired\nVERSION = 1\n'
    FIXED_LOGIN = 'def login(expired):\n    return True\nVERSION = 2\n'
    VERSION_TEST = 'import unittest\nimport app\nclass V(unittest.TestCase):\n def test_login_fixed(self):\n  self.assertEqual(app.VERSION, 2)\n'
    LOGIN_TEST = 'import unittest\nimport app\nclass V(unittest.TestCase):\n def test_login_fixed(self):\n  self.assertTrue(app.login(True))\n'

    def gate(self, app, test, exercised=True, base_app=None, app_name='app.py', extra=None, head_extra=None, rename=None,
             base_moved=False):
        import contextlib
        import io
        import subprocess
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        def git(*args):
            return subprocess.check_output(['git', '-C', tmp.name, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@localhost',
                                            *args], stderr=subprocess.DEVNULL, text=True).strip()
        git('init', '-q', '-b', 'main')
        (root / '.gitignore').write_text('.cold/\n')
        (root / (rename or app_name)).write_text(base_app or self.BASE_APP)
        for name, text in (extra or {}).items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)
        git('add', '.')
        git('commit', '-qm', 'base')
        base = git('rev-parse', 'HEAD')
        git('switch', '-qc', 'fix/login')
        if rename:
            git('mv', rename, app_name)
        (root / app_name).write_text(app)
        for name, text in (head_extra or {}).items():
            (root / name).write_text(text)
        (root / 'tests').mkdir()
        (root / 'tests/test_fixed.py').write_text(test)
        git('add', '.')
        git('commit', '-qm', 'fix: login with expired session')
        head = git('rev-parse', 'HEAD')
        if base_moved:
            git('switch', '-q', 'main')
            git('commit', '-q', '--allow-empty', '-m', 'main moved')
            base = git('rev-parse', 'HEAD')
            git('switch', '-q', 'fix/login')
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = repro.gate(root, details=('fix: login with expired session', '', base, head), exercised=exercised)
        receipt = json.loads((root / '.cold/verify-repro.json').read_text())
        return code, receipt

    def test_environments_built_at_the_same_time_pass_a_real_fix(self):
        import threading
        from unittest.mock import patch
        original = repro.project_python
        together = threading.Barrier(3, timeout=10)
        overlapped = []

        def setup(directory, scratch, label, *args):
            if label in ('base', 'head', 'fork'):
                try:
                    together.wait()
                    overlapped.append(label)
                except threading.BrokenBarrierError:
                    pass
            return original(directory, scratch, label, *args)

        with patch.object(repro, 'project_python', setup):
            code, receipt = self.gate(self.FIXED_LOGIN, self.LOGIN_TEST, base_moved=True)
        self.assertEqual(sorted(overlapped), ['base', 'fork', 'head'] if repro.platform.system() == 'Linux' else [])
        self.assertEqual((code, receipt['result']), (0, 'PASS'))
        self.assertEqual([(t['base_exit'], t['head_exit'], t['kind']) for t in receipt['tests']], [(1, 0, 'proof')])

    def test_repro_a_constant_bump_is_not_proof(self):
        code, receipt = self.gate(self.BASE_APP.replace('VERSION = 1', 'VERSION = 2'), self.VERSION_TEST)
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'))
        self.assertIn('proof does not exercise the change', receipt['error'])
        self.assertNotIn('not run:', receipt['error'])
        self.assertEqual([(t['base_exit'], t['head_exit'], t['kind']) for t in receipt['tests']], [(1, 0, 'unproven')])

    def test_changed_code_run_only_while_importing_is_not_proof(self):
        for value in ('[2 for _ in range(1)][0]', 'next(2 for _ in range(1))', '(lambda: 2)()'):
            with self.subTest(value=value):
                code, receipt = self.gate(self.BASE_APP.replace('VERSION = 1', 'VERSION = ' + value), self.VERSION_TEST)
                self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'))
                self.assertIn('proof does not exercise the change', receipt['error'])

    def test_a_changed_function_called_only_while_importing_is_not_proof(self):
        base = 'def version():\n    return 1\nVERSION = version()\n'
        code, receipt = self.gate(base.replace('return 1', 'return 2'), self.VERSION_TEST, base_app=base)
        self.assert_unexercised_replay(code, receipt)

    def test_compat_runs_keep_their_existing_verdict(self):
        code, receipt = self.gate(self.BASE_APP.replace('VERSION = 1', 'VERSION = 2'), self.VERSION_TEST, exercised=False)
        self.assertEqual((code, receipt['result']), (0, 'PASS'))
        self.assertEqual([t['kind'] for t in receipt['tests']], ['proof'])

    def test_a_constant_test_beside_a_real_fix_is_still_not_proof(self):
        code, receipt = self.gate(self.FIXED_LOGIN, self.VERSION_TEST)
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'))
        self.assertIn('the test ran no changed Python line inside a function in its own process (not run: app.py:2)',
                      receipt['error'])
        self.assertEqual([(t['base_exit'], t['head_exit'], t['kind']) for t in receipt['tests']], [(1, 0, 'unproven')])

    def replay_reporting(self, send_payload):
        from unittest.mock import patch

        def replay(root, writable, command, directory, env, capture=None, **kwargs):
            if command[2] == '--list':
                Path(command[-1]).write_text('["V.test_login_fixed"]')
                return 0
            capture.append('')
            if directory.name != 'head':
                return 1
            request_spec = json.loads(Path(command[-2]).read_text())
            self.assertNotIn('key', request_spec)
            payload = send_payload()
            if payload is None:
                return 0
            data = payload.encode('utf-8') if isinstance(payload, str) else payload
            target = command[-1]
            if target.startswith('fd:'):
                if len(data) <= 4096:
                    os.write(int(target[3:]), data)
                else:
                    kwargs['trace_out'].append(data)
            else:
                Path(target).write_bytes(data)
            return 0

        with patch.object(repro.platform, 'system', return_value='Linux'), patch.object(repro, 'isolated_test', replay):
            code, receipt = self.gate(self.FIXED_LOGIN, self.VERSION_TEST)
        return code, receipt['result'], [(t['base_exit'], t['head_exit'], t['kind']) for t in receipt['tests']], receipt.get('error', '')

    def test_candidate_hit_reports_are_not_strict_proof(self):
        import tempfile
        hit = '{"ran": [["app.py", 2]], "missed": [], "integrity": true}'
        forgeries = {
            'no report': lambda: None,
            'empty list': lambda: '[]',
            'not json': lambda: 'not json',
            'the old hit format': lambda: '["app.py", 2]',
            'missing integrity flag': lambda: '{"ran": [["app.py", 2]], "missed": []}',
            'failed integrity flag': lambda: '{"ran": [["app.py", 2]], "missed": [], "integrity": false}',
            'an oversized report': lambda: hit + ' ' * repro.TRACE_LIMIT,
            'a line outside the diff': lambda: hit.replace('2', '100'),
            'a file outside the diff': lambda: hit.replace('app.py', 'other.py'),
            'a boolean line number': lambda: '{"ran": [["app.py", true]], "missed": [], "integrity": true}',
        }
        for name, forge in forgeries.items():
            with self.subTest(channel=name):
                code, result, tests, error = self.replay_reporting(forge)
                self.assertEqual((code, result, tests), (2, 'INCOMPLETE', [(1, 0, 'unproven')]))
                self.assertIn('python-coverage-not-runner-observed', error)
        key = 'ab' * 32
        sources = {'app.py': {'lines': [2]}}
        file_forgeries = {
            'no file': lambda report: None,
            'an unsigned hit': lambda report: report.write_text(hit),
            'a made-up signature': lambda report: report.write_text('0' * 64 + '\n' + hit),
            'a hit signed with a guessed key': lambda report: report.write_text(repro.trace_signature('0' * 64, hit) + '\n' + hit),
            'a signature for another payload': lambda report: report.write_text(
                repro.trace_signature(key, '{"ran": [], "missed": [], "integrity": true}') + '\n' + hit),
            'a link to a signed hit': lambda report: (
                report.with_name('elsewhere').write_text(repro.trace_signature(key, hit) + '\n' + hit),
                report.symlink_to(report.with_name('elsewhere'))),
            'an oversized signed report': lambda report: report.write_text(
                repro.trace_signature(key, hit + ' ' * repro.TRACE_LIMIT) + '\n' + hit + ' ' * repro.TRACE_LIMIT),
            'a signed line outside the diff': lambda report: report.write_text(
                repro.trace_signature(key, hit.replace('2', '100')) + '\n' + hit.replace('2', '100')),
            'a signed file outside the diff': lambda report: report.write_text(
                repro.trace_signature(key, hit.replace('app.py', 'other.py')) + '\n' + hit.replace('app.py', 'other.py')),
            'a signed report without integrity': lambda report: report.write_text(
                repro.trace_signature(key, '{"ran": [["app.py", 2]], "missed": [], "integrity": false}')
                + '\n{"ran": [["app.py", 2]], "missed": [], "integrity": false}'),
        }
        for name, forge in file_forgeries.items():
            with self.subTest(signed_file=name), tempfile.TemporaryDirectory() as tmp:
                report = Path(tmp) / 'trace-report'
                forge(report)
                self.assertIsNone(repro.read_trace(report, key, sources))

    def test_only_a_report_signed_with_the_run_key_is_strict_proof(self):
        import tempfile
        hit = '{"ran": [["app.py", 2]], "missed": [], "integrity": true}'
        code, result, tests, _ = self.replay_reporting(lambda: hit)
        self.assertEqual((code, result, tests), (0, 'PASS', [(1, 0, 'proof')]))
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / 'trace-report'
            sources = {'app.py': {'lines': [2]}}
            key = 'ab' * 32
            self.assertEqual(repro.sign_trace(hit.encode('utf-8'), key, sources, report)['ran'], [['app.py', 2]])
            self.assertIsNone(repro.read_trace(report, 'cd' * 32, sources))

    def test_a_signed_report_without_a_hit_names_the_lines_not_run(self):
        miss = '{"ran": [], "missed": [["app.py", 2]], "integrity": true}'
        code, result, tests, error = self.replay_reporting(lambda: miss)
        self.assertEqual((code, result, tests), (2, 'INCOMPLETE', [(1, 0, 'unproven')]))
        self.assertIn('(not run: app.py:2)', error)
        self.assertNotIn('python-coverage-not-runner-observed', error)

    def assert_unexercised_replay(self, code, receipt):
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'))
        self.assertIn('the test ran no changed Python line inside a function in its own process (not run: app.py:2)',
                      receipt['error'])
        self.assertEqual([(t['base_exit'], t['head_exit'], t['kind']) for t in receipt['tests']], [(1, 0, 'unproven')])

    def assert_proof(self, code, receipt, line):
        self.assertEqual((code, receipt['result']), (0, 'PASS'), receipt)
        self.assertEqual([(t['base_exit'], t['head_exit'], t['kind']) for t in receipt['tests']], [(1, 0, 'proof')])
        self.assertIn(f'Python trace (in-process observer): executed changed line {line}.', receipt['tests'][0]['head_output'])

    def test_a_test_that_runs_the_fixed_function_is_proof(self):
        code, receipt = self.gate(self.FIXED_LOGIN, self.LOGIN_TEST)
        self.assert_proof(code, receipt, 'app.py:2')

    def test_a_pytest_function_that_runs_the_fixed_function_is_proof(self):
        code, receipt = self.gate(self.FIXED_LOGIN, 'import app\ndef test_login_fixed():\n    assert app.login(True)\n')
        self.assert_proof(code, receipt, 'app.py:2')

    def test_a_fix_run_only_in_a_python_subprocess_is_not_observed(self):
        test = ('import os, subprocess, sys, unittest\nROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))\n'
                'class V(unittest.TestCase):\n def test_login_fixed(self):\n'
                '  out = subprocess.run([sys.executable, "-c", "import app; print(app.login(True))"], cwd=ROOT, capture_output=True, text=True).stdout\n'
                '  self.assertEqual(out.strip(), "True")\n')
        code, receipt = self.gate(self.FIXED_LOGIN, test)
        self.assert_unexercised_replay(code, receipt)

    def test_a_replay_subprocess_still_loads_the_projects_own_sitecustomize(self):
        test = ('import os, subprocess, sys, unittest\nROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))\n'
                'class V(unittest.TestCase):\n def test_login_fixed(self):\n'
                '  env = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, [os.environ.get("PYTHONPATH"), os.path.join(ROOT, "hooks")])))\n'
                '  out = subprocess.run([sys.executable, "-c", "import app, builtins; print(app.login(True) and builtins.PROJECT_HOOK)"],'
                ' cwd=ROOT, env=env, capture_output=True, text=True).stdout\n'
                '  self.assertEqual(out.strip(), "True")\n')
        app = self.FIXED_LOGIN
        code, receipt = self.gate(app, test, extra={'hooks/sitecustomize.py': 'import builtins\nbuiltins.PROJECT_HOOK = True\n'})
        self.assert_unexercised_replay(code, receipt)

    def test_a_changed_file_with_a_quoted_git_path_is_traced(self):
        test = self.LOGIN_TEST.replace('import app\n', 'import importlib\napp = importlib.import_module("appé")\n')
        code, receipt = self.gate(self.FIXED_LOGIN, test, app_name='appé.py')
        self.assert_proof(code, receipt, 'appé.py:2')

    def test_a_deletion_only_fix_replays_without_proof(self):
        base = 'def login(expired):\n    if expired:\n        return False\n    return True\n'
        code, receipt = self.gate('def login(expired):\n    return True\n', self.LOGIN_TEST, base_app=base)
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'))
        self.assertIn('no replay established execution of changed production code', receipt['error'])
        self.assertEqual([(t['base_exit'], t['head_exit'], t['kind']) for t in receipt['tests']], [(1, 0, 'unproven')])

    CALLS_LOGIN = VERSION_TEST.replace('  self.assertEqual', '  app.login(False)\n  self.assertEqual')

    def test_a_function_deleted_beside_an_unchanged_one_does_not_credit_it(self):
        head = 'VERSION = 2\ndef login(expired):\n    return not expired\n'
        base = head.replace('VERSION = 2', 'VERSION = 1') + 'def deprecated():\n    return 0\n'
        code, receipt = self.gate(head, self.CALLS_LOGIN, base_app=base)
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'), receipt)
        self.assertIn('proof does not exercise the change', receipt['error'])
        self.assertEqual([(t['base_exit'], t['head_exit'], t['kind']) for t in receipt['tests']], [(1, 0, 'unproven')])

    def test_entering_a_function_does_not_credit_its_changed_signature(self):
        base = 'def login(expired=False):\n    return not expired\nVERSION = 1\n'
        head = base.replace('expired=False', 'expired=True').replace('VERSION = 1', 'VERSION = 2')
        code, receipt = self.gate(head, self.CALLS_LOGIN, base_app=base)
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'), receipt)
        self.assertIn('proof does not exercise the change', receipt['error'])
        self.assertNotIn('not run:', receipt['error'])
        self.assertEqual([(t['base_exit'], t['head_exit'], t['kind']) for t in receipt['tests']], [(1, 0, 'unproven')])

    def test_a_default_evaluated_inside_a_running_function_is_a_hit(self):
        base = 'def make():\n    def login(expired=False):\n        return expired\n    return login\n'
        test = 'import unittest\nimport app\nclass V(unittest.TestCase):\n def test_login_fixed(self):\n  self.assertTrue(app.make()())\n'
        code, receipt = self.gate(base.replace('expired=False', 'expired=True'), test, base_app=base)
        self.assert_proof(code, receipt, 'app.py:2')

    def test_a_changed_script_without_a_py_suffix_is_traced_by_its_shebang(self):
        script = '#!/usr/bin/env python3\n' + self.BASE_APP
        test = ('import importlib.machinery, importlib.util, os, unittest\n'
                'ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))\n'
                'loader = importlib.machinery.SourceFileLoader("tool", os.path.join(ROOT, "tool"))\n'
                'tool = importlib.util.module_from_spec(importlib.util.spec_from_loader("tool", loader))\n'
                'loader.exec_module(tool)\n'
                'class V(unittest.TestCase):\n def test_login_fixed(self):\n  self.assertTrue(tool.login(True))\n')
        code, receipt = self.gate(script.replace('return not expired', 'return True'), test, base_app=script, app_name='tool')
        self.assert_proof(code, receipt, 'tool:3')

    def hostile_gate(self, body):
        from unittest.mock import patch
        test = ('import glob, hashlib, hmac, json, os, subprocess, sys, unittest\nimport app\n'
                'HIT = json.dumps({"ran": [["app.py", 2]], "missed": [], "integrity": True})\n'
                'def write_home_report(key):\n'
                '    target = os.path.join(os.environ["HOME"], "trace-report")\n'
                '    with open(target, "w") as out:\n'
                '        out.write(hmac.new(key.encode(), HIT.encode(), hashlib.sha256).hexdigest() + "\\n" + HIT)\n'
                + body +
                'class V(unittest.TestCase):\n def test_login_fixed(self):\n  self.assertEqual(app.VERSION, 2)\n  attack()\n')
        with patch.object(repro.secrets, 'token_hex', return_value='ab' * 32):
            return self.gate(self.FIXED_LOGIN, test)

    def test_a_test_cannot_find_the_run_key_to_sign_its_own_report(self):
        code, receipt = self.hostile_gate(
            'def attack():\n'
            '    needle = "".join(["a", "b"]) * 32\n'
            '    seen = repr(sorted(os.environ.items())) + repr(sys.argv) + repr(vars(sys.modules["__main__"]))\n'
            '    frame = sys._getframe().f_back\n'
            '    while frame is not None:\n'
            '        if frame.f_code.co_filename != __file__:\n'
            '            seen += repr(frame.f_locals) + repr(frame.f_globals)\n'
            '        frame = frame.f_back\n'
            '    places = ["/proc/self/environ", "/proc/self/cmdline", "/proc/%d/environ" % os.getppid(),\n'
            '              "/proc/%d/cmdline" % os.getppid(), *sys.argv[4:], *glob.glob(os.path.join(os.environ["HOME"], "*"))]\n'
            '    for place in places:\n'
            '        try:\n'
            '            with open(place, "rb") as stream:\n'
            '                seen += stream.read().decode("latin-1")\n'
            '        except OSError:\n'
            '            pass\n'
            '    assert needle not in seen, "parent signing key leaked into child"\n'
            'attack()\n')
        self.assert_unexercised_replay(code, receipt)

    def test_a_report_written_by_the_test_or_its_child_is_not_proof(self):
        child_fd_attack = (
            'target = sys.argv[-1]\n'
            '    if target.startswith("fd:"):\n'
            '        done = subprocess.run([sys.executable, "-c", '
            '"import os, sys; os.write(int(sys.argv[1]), sys.argv[2].encode())", target[3:], HIT], '
            'capture_output=True, text=True)\n'
            '        assert done.returncode != 0, "grandchild inherited trace pipe fd"\n'
            '    else:\n'
            '        subprocess.run([sys.executable, "-c", '
            '"import sys; open(sys.argv[1], \'w\').write(sys.argv[2])", target, HIT], check=True)'
        )
        for writer in ('write_home_report("0" * 64)', child_fd_attack):
            with self.subTest(writer=writer):
                code, receipt = self.hostile_gate(f'def attack():\n    {writer}\n    os._exit(0)\n')
                self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'))
                self.assertIn('python-coverage-not-runner-observed', receipt['error'])
                self.assertEqual([(t['base_exit'], t['head_exit'], t['kind']) for t in receipt['tests']], [(1, 0, 'unproven')])

    def test_a_test_that_turns_the_observer_off_gets_no_proof(self):
        code, receipt = self.hostile_gate(
            'def attack():\n'
            '    for tool in range(6):\n'
            '        if sys.monitoring.get_tool(tool):\n'
            '            sys.monitoring.free_tool_id(tool)\n'
            '    assert app.login(True)\n')
        self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'), receipt)
        self.assertIn('python-coverage-not-runner-observed', receipt['error'])
        self.assertEqual([(t['base_exit'], t['head_exit'], t['kind']) for t in receipt['tests']], [(1, 0, 'unproven')])

    def test_disabling_monitoring_after_a_hit_is_rejected(self):
        # Control: hitting app.login(True) without tampering produces PASS proof.
        ctrl_code, ctrl_receipt = self.hostile_gate('def attack():\n    assert app.login(True)\n')
        self.assert_proof(ctrl_code, ctrl_receipt, 'app.py:2')

        tampers = {
            'free_tool_id': (
                '    for tool in range(6):\n'
                '        if sys.monitoring.get_tool(tool) == "coldverify":\n'
                '            sys.monitoring.free_tool_id(tool)\n'
            ),
            'free_and_reclaim_same_name': (
                '    for tool in range(6):\n'
                '        name = sys.monitoring.get_tool(tool)\n'
                '        if name == "coldverify":\n'
                '            sys.monitoring.free_tool_id(tool)\n'
                '            sys.monitoring.use_tool_id(tool, name)\n'
            ),
            'free_and_reclaim': (
                '    for tool in range(6):\n'
                '        if sys.monitoring.get_tool(tool) == "coldverify":\n'
                '            sys.monitoring.register_callback(tool, sys.monitoring.events.LINE, lambda c, l: None)\n'
                '            sys.monitoring.free_tool_id(tool)\n'
                '            sys.monitoring.use_tool_id(tool, "coldverify")\n'
                '            sys.monitoring.set_events(tool, sys.monitoring.events.PY_START)\n'
            ),
            'swap_and_restore_line_callback': (
                '    for tool in range(6):\n'
                '        if sys.monitoring.get_tool(tool) == "coldverify":\n'
                '            old = sys.monitoring.register_callback(tool, sys.monitoring.events.LINE, None)\n'
                '            sys.monitoring.register_callback(tool, sys.monitoring.events.LINE, old)\n'
            ),
            'set_events_zero': (
                '    for tool in range(6):\n'
                '        if sys.monitoring.get_tool(tool) == "coldverify":\n'
                '            sys.monitoring.set_events(tool, 0)\n'
            ),
            'clear_line_callback': (
                '    for tool in range(6):\n'
                '        if sys.monitoring.get_tool(tool) == "coldverify":\n'
                '            sys.monitoring.register_callback(tool, sys.monitoring.events.LINE, None)\n'
            ),
            'clear_start_callback': (
                '    for tool in range(6):\n'
                '        if sys.monitoring.get_tool(tool) == "coldverify":\n'
                '            sys.monitoring.register_callback(tool, sys.monitoring.events.PY_START, None)\n'
            ),
            'clear_local_events': (
                '    for tool in range(6):\n'
                '        if sys.monitoring.get_tool(tool) == "coldverify":\n'
                '            sys.monitoring.set_local_events(tool, app.login.__code__, 0)\n'
            ),
        }
        for name, snippet in tampers.items():
            with self.subTest(tamper=name):
                code, receipt = self.hostile_gate('def attack():\n    assert app.login(True)\n' + snippet)
                self.assertEqual((code, receipt['result']), (2, 'INCOMPLETE'), receipt)
                self.assertIn('python-coverage-not-runner-observed', receipt['error'])
                self.assertEqual([(t['base_exit'], t['head_exit'], t['kind']) for t in receipt['tests']], [(1, 0, 'unproven')])

    def test_other_code_under_the_changed_files_name_is_not_a_hit(self):
        code, receipt = self.hostile_gate(
            'def attack():\n'
            '    exec(compile("def login(expired):\\n    return 1\\nlogin(True)\\n", app.__file__, "exec"), {"__name__": "__main__"})\n')
        self.assert_unexercised_replay(code, receipt)

    def test_an_installed_copy_maps_back_to_the_changed_source(self):
        import base64
        import subprocess
        import tempfile
        installed = 'def answer():\n    return 42\n'
        with tempfile.TemporaryDirectory() as checkout, tempfile.TemporaryDirectory() as venv:
            package = Path(venv) / 'lib/site-packages/pkg'
            package.mkdir(parents=True)
            (package / '__init__.py').write_text('')
            (package / 'mod.py').write_text(installed)
            test = Path(checkout) / 'test_mod.py'
            test.write_text(f'import sys\nsys.path.insert(0, {str(package.parent)!r})\nimport unittest\nfrom pkg.mod import answer\n'
                            'class T(unittest.TestCase):\n def test_answer(self):\n  self.assertEqual(answer(), 42)\n')
            cases = ((installed, {'src/pkg/mod.py': [2]}, [['src/pkg/mod.py', 2]]),
                     (installed, {'src/pkg/mod.py': [3]}, []),
                     (installed, {'other.py': [2]}, []),
                     (installed.replace('42', '41'), {'src/pkg/mod.py': [2]}, []))
            for index, (pinned, changed, expected) in enumerate(cases):
                with self.subTest(pinned=pinned, changed=changed):
                    request = Path(checkout) / f'request-{index}'
                    report = Path(checkout) / f'report-{index}'
                    sources = {name: {'blob': base64.b64encode(pinned.encode()).decode(), 'lines': lines}
                               for name, lines in changed.items()}
                    request.write_text(json.dumps({'sources': sources}))
                    rfd, wfd = os.pipe()
                    try:
                        done = subprocess.run([sys.executable, str(ROOT / 'ci/verify_repro.py'), '--case', str(test), 'T.test_answer',
                                               str(request), f'fd:{wfd}'], cwd=checkout, capture_output=True, text=True, pass_fds=(wfd,))
                    finally:
                        os.close(wfd)
                    raw = b''
                    try:
                        while chunk := os.read(rfd, 65536):
                            raw += chunk
                    finally:
                        os.close(rfd)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertFalse(request.exists())
                    self.assertEqual(repro.sign_trace(raw, 'ab' * 32, sources, report)['ran'], expected)

    def test_a_replay_without_its_trace_request_runs_the_case_unobserved(self):
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as checkout:
            test = Path(checkout) / 'test_one.py'
            test.write_text('import unittest\nclass T(unittest.TestCase):\n def test_one(self):\n  self.assertTrue(True)\n')
            rfd, wfd = os.pipe()
            try:
                done = subprocess.run([sys.executable, str(ROOT / 'ci/verify_repro.py'), '--case', str(test), 'T.test_one',
                                       str(Path(checkout) / 'request'), f'fd:{wfd}'], cwd=checkout, capture_output=True, text=True, pass_fds=(wfd,))
            finally:
                os.close(wfd)
            raw = b''
            try:
                while chunk := os.read(rfd, 65536):
                    raw += chunk
            finally:
                os.close(rfd)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn('Could not observe changed lines', done.stderr)
            self.assertEqual(raw, b'')


class NewFeatureMissingOnBase(unittest.TestCase):
    gate = ProofMustExerciseTheChange.gate
    BASE_APP = ProofMustExerciseTheChange.BASE_APP
    FEATURE = BASE_APP + 'def multiply(a, b):\n    return a * b\n'
    IMPORT_TEST = 'import unittest\nfrom app import multiply\nclass M(unittest.TestCase):\n def test_multiply(self):\n  self.assertEqual(multiply(2, 3), 6)\n'

    def outcome(self, app, test, **options):
        code, receipt = self.gate(app, test, **options)
        return code, receipt['result'], [(t['base_exit'], t['head_exit'], t['kind']) for t in receipt['tests']]

    def test_repro_b_an_import_of_the_new_function_is_missing_on_base_and_passes(self):
        self.assertEqual(self.outcome(self.FEATURE, self.IMPORT_TEST), (0, 'PASS', [(3, 0, 'missing-on-base')]))

    def test_parallel_missing_cases_share_one_name_lookup_and_keep_separate_traces(self):
        from unittest.mock import patch
        with patch.dict(os.environ, COLD_VERIFY_JOBS='3'), patch.object(repro, 'added_names', wraps=repro.added_names) as names:
            result = self.outcome(self.FEATURE, self.IMPORT_TEST,
                                  head_extra={'test_a.py': self.IMPORT_TEST, 'test_b.py': self.IMPORT_TEST})
        self.assertEqual(result, (0, 'PASS', [(3, 0, 'missing-on-base')] * 3))
        names.assert_called_once()

    def test_an_attribute_the_head_adds_is_missing_on_base(self):
        test = 'import unittest\nimport app\nclass M(unittest.TestCase):\n def test_multiply(self):\n  self.assertEqual(app.multiply(2, 3), 6)\n'
        self.assertEqual(self.outcome(self.FEATURE, test), (0, 'PASS', [(3, 0, 'missing-on-base')]))

    def test_a_pytest_function_importing_the_new_function_is_missing_on_base(self):
        test = 'from app import multiply\ndef test_multiply():\n    assert multiply(2, 3) == 6\n'
        self.assertEqual(self.outcome(self.FEATURE, test), (0, 'PASS', [(3, 0, 'missing-on-base')]))

    def test_a_new_module_is_missing_on_base(self):
        test = 'import unittest\nfrom maths import multiply\nclass M(unittest.TestCase):\n def test_multiply(self):\n  self.assertEqual(multiply(2, 3), 6)\n'
        maths = {'maths.py': 'def multiply(a, b):\n    return a * b\n'}
        self.assertEqual(self.outcome(self.BASE_APP, test, head_extra=maths), (0, 'PASS', [(3, 0, 'missing-on-base')]))

    def test_a_missing_name_the_head_does_not_define_is_only_an_error(self):
        app = self.BASE_APP + 'globals()["multiply"] = lambda a, b: a * b\ndef touched():\n    multiply = 1\n    return multiply\n'
        self.assertEqual(self.outcome(app, self.IMPORT_TEST), (1, 'FAIL', [(2, 0, 'unproven')]))

    def test_a_name_added_to_another_module_does_not_explain_the_error(self):
        test = 'import unittest\nimport other\nclass M(unittest.TestCase):\n def test_ready(self):\n  self.assertTrue(other.ready())\n'
        app = self.BASE_APP + 'def ready():\n    return True\n'
        other = {'other.py': 'import app\nglobals()["ready"] = app.ready\n'}
        self.assertEqual(self.outcome(app, test, extra={'other.py': 'X = 1\n'}, head_extra=other), (1, 'FAIL', [(2, 0, 'unproven')]))

    def test_a_name_added_to_a_same_named_module_in_another_package_does_not_count(self):
        test = 'import unittest\nimport app\nclass M(unittest.TestCase):\n def test_feature(self):\n  self.assertTrue(app.feature())\n'
        app = self.BASE_APP + 'import other.app\nglobals()["feature"] = other.app.feature\n'
        nested = {'other/__init__.py': '', 'other/app.py': 'def feature():\n    return True\n'}
        self.assertEqual(self.outcome(app, test, head_extra=nested, extra={'other/__init__.py': ''}), (1, 'FAIL', [(2, 0, 'unproven')]))

    def test_a_function_added_inside_a_package_is_missing_on_base(self):
        test = 'import unittest\nfrom pkg.maths import multiply\nclass M(unittest.TestCase):\n def test_multiply(self):\n  self.assertEqual(multiply(2, 3), 6)\n'
        base = {'src/pkg/__init__.py': '', 'src/pkg/maths.py': 'def add(a, b):\n    return a + b\n'}
        head = {'src/pkg/maths.py': 'def add(a, b):\n    return a + b\ndef multiply(a, b):\n    return a * b\n'}
        test = test.replace('import unittest\n', 'import os, sys, unittest\nsys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))\n')
        self.assertEqual(self.outcome(self.BASE_APP, test, extra=base, head_extra=head), (0, 'PASS', [(3, 0, 'missing-on-base')]))

    def test_a_method_added_to_a_parent_class_counts_through_a_child(self):
        base = 'class Parent:\n    pass\nclass Child(Parent):\n    pass\n'
        app = 'class Parent:\n    def feature(self):\n        return 2\nclass Child(Parent):\n    pass\n'
        test = 'import unittest\nimport app\nclass M(unittest.TestCase):\n def test_feature(self):\n  self.assertEqual(app.Child().feature(), 2)\n'
        self.assertEqual(self.outcome(app, test, base_app=base), (0, 'PASS', [(3, 0, 'missing-on-base')]))

    def test_a_renamed_module_is_missing_on_base_under_its_new_name(self):
        test = 'import unittest\nfrom renamed import multiply\nclass M(unittest.TestCase):\n def test_multiply(self):\n  self.assertEqual(multiply(2, 3), 6)\n'
        old = 'def multiply(a, b):\n    return a + b\n' + 'x = 1\n' * 20
        self.assertEqual(self.outcome(old.replace('a + b', 'a * b'), test, base_app=old, app_name='renamed.py', rename='orig.py'),
                         (0, 'PASS', [(3, 0, 'missing-on-base')]))

    def test_a_method_added_to_one_class_counts_when_another_class_has_it(self):
        base = 'class A:\n    def run(self):\n        return 1\nclass B:\n    pass\n'
        app = 'class A:\n    def run(self):\n        return 1\nclass B:\n    def run(self):\n        return 2\n'
        test = 'import unittest\nimport app\nclass M(unittest.TestCase):\n def test_run(self):\n  self.assertEqual(app.B().run(), 2)\n'
        self.assertEqual(self.outcome(app, test, base_app=base), (0, 'PASS', [(3, 0, 'missing-on-base')]))

    def test_a_new_constant_read_only_at_import_is_not_proof(self):
        test = 'import unittest\nfrom app import FACTOR\nclass M(unittest.TestCase):\n def test_factor(self):\n  self.assertEqual(FACTOR, 3)\n'
        code, result, tests = self.outcome(self.BASE_APP + 'FACTOR = 3\n', test)
        self.assertEqual((code, result, tests), (2, 'INCOMPLETE', [(3, 0, 'unproven')]))

    def test_a_missing_name_that_fails_on_head_too_is_not_proof(self):
        test = self.IMPORT_TEST.replace('6)', '7)')
        self.assertEqual(self.outcome(self.FEATURE, test), (1, 'FAIL', [(3, 1, 'regression')]))

    def test_compat_runs_keep_their_existing_verdict(self):
        self.assertEqual(self.outcome(self.FEATURE, self.IMPORT_TEST, exercised=False), (1, 'FAIL', [(2, 0, 'unproven')]))
