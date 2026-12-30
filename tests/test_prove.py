from contextlib import chdir, redirect_stdout
from importlib.util import find_spec
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import venv

from test_coldverify_cli import ROOT, coldverify, git


UNIT_TEST = """from unittest import TestCase
from calculator import value

class CalculatorTest(TestCase):
    def test_value(self):
        self.assertEqual(value, 2)
"""
UNRELATED_TEST = """
class Unrelated(TestCase):
    def test_still_passes(self):
        self.assertTrue(True)
"""


class Prove(unittest.TestCase):
    def setUp(self):
        with patch.object(sys, 'path', [str(ROOT / 'ci'), *sys.path]):
            import prove
        self.command = prove
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '--quiet', '--initial-branch=main')
        git(self.repo, 'config', 'user.name', 'Fixture')
        git(self.repo, 'config', 'user.email', 'fixture@localhost')
        git(self.repo, 'config', 'core.hooksPath', '/dev/null')
        git(self.repo, 'config', 'commit.gpgsign', 'false')
        self.env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        self.env.update(TMPDIR=str(self.root), PATH=f'{Path(sys.executable).parent}{os.pathsep}{self.env["PATH"]}')
        self.worktrees = git(self.repo, 'worktree', 'list', '--porcelain').splitlines()[0]
        self.addCleanup(self.assert_cleaned_up)

    def assert_cleaned_up(self):
        listing = git(self.repo, 'worktree', 'list', '--porcelain').splitlines()
        self.assertEqual([line for line in listing if line.startswith('worktree ')], [self.worktrees])
        self.assertEqual(list(self.root.glob('coldverify-prove-*')), [])

    def commit(self, files):
        for name, contents in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents, encoding='utf-8')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '--quiet', '-m', 'snapshot')
        return git(self.repo, 'rev-parse', 'HEAD')

    def pair(self, before=1, after=2, test=UNIT_TEST):
        base = self.commit({'calculator.py': f'value = {before}\n', 'tests/test_calculator.py': test,
                            'tests/test_other.py': 'from unittest import TestCase\n'
                                                  'class Other(TestCase):\n'
                                                  '    def test_other(self): self.assertTrue(True)\n'})
        head = self.commit({'calculator.py': f'value = {after}  # updated\n'})
        return base, head

    def prove(self, *args, code=0, verdict='PROVEN'):
        result = {}
        with chdir(self.repo), patch.dict(os.environ, self.env, clear=True), patch.object(sys, 'path', sys.path[:]):
            returned = coldverify.dispatch(['prove', '--json', *args], result)
        self.assertEqual(returned, code, result)
        self.assertEqual(result['verdict'], verdict)
        return result

    def test_default_proves_fix_with_full_unittest_and_reports_exact_range(self):
        base, head = self.pair()
        result = self.prove()
        self.assertEqual((result['base_sha'], result['head_sha']), (base, head))
        self.assertEqual(result['changed_files'], ['calculator.py'])
        self.assertEqual(result['runner'], 'unittest')
        self.assertEqual(result['selected_tests'], [])
        reproduced = 'tests/test_calculator.py::test_calculator.CalculatorTest.test_value'
        expected = {reproduced: 'failed', 'tests/test_other.py::test_other.Other.test_other': 'passed'}
        self.assertEqual(result['base_outcome'], dict(status='fail', exit_code=1, tests_run=2, reason=None, cases=expected))
        expected = {**expected, reproduced: 'passed'}
        self.assertEqual(result['head_outcome'], dict(status='pass', exit_code=0, tests_run=2, reason=None, cases=expected))
        self.assertEqual(result['reproduced_tests'], [reproduced])
        self.assertGreaterEqual(result['duration_ms'], 0)
        run = subprocess.run([sys.executable, str(ROOT / 'coldverify'), 'prove', '--json'],
                             cwd=self.repo, env=self.env, text=True, capture_output=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        actual = json.loads(run.stdout)
        self.assertGreaterEqual(actual.pop('duration_ms'), 0)
        self.assertEqual(actual, {**{key: value for key, value in result.items() if key != 'duration_ms'},
                                  'schema_version': 1, 'exit_code': 0})
        self.assertEqual(git(self.repo, 'status', '--porcelain'), '')
        self.assertFalse((self.repo / '.cold').exists())

    def test_card_has_five_lines_with_both_outcomes(self):
        base, head = self.pair()
        stdout = io.StringIO()
        with chdir(self.repo), patch.dict(os.environ, self.env, clear=True), redirect_stdout(stdout):
            self.assertEqual(self.command.cli(['main~1..main', '--serial']), 0)
        card = stdout.getvalue()
        self.assertEqual(card.splitlines()[:4], [
            '## Coldverify diff proof: PROVEN',
            f'{base[:12]}..{head[:12]} | 1 changed file',
            'Runner unittest | full suite',
            'BASE 2 tests, exit 1 | HEAD 2 tests, exit 0',
        ])
        self.assertRegex(card.splitlines()[4], r'^Wall time \d+ ms$')
        self.assertEqual(len(card.splitlines()), 5)
        run = subprocess.run([sys.executable, str(ROOT / 'coldverify'), 'prove', '--serial'],
                             cwd=self.repo, env=self.env, text=True, capture_output=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines()[:4], card.splitlines()[:4])

    def test_clean_pass_and_require_repro(self):
        self.pair(before=2)
        for options, code in (((), 0), (('--require-repro',), 1)):
            with self.subTest(options=options):
                result = self.prove(*options, code=code, verdict='PASS_NO_REPRO')
                self.assertEqual(result['base_outcome']['status'], 'pass')
                self.assertEqual(result['head_outcome']['status'], 'pass')

    def test_head_failure_cleans_up_detached_worktrees(self):
        self.pair(before=2, after=1)
        result = self.prove(code=1, verdict='FAIL')
        self.assertEqual(result['head_outcome']['status'], 'fail')
        self.assertEqual(result['head_outcome']['tests_run'], 2)

    def test_explicit_merge_base_and_feature_default_agree(self):
        ancestor = self.commit({'calculator.py': 'value = 1\n', 'test_calculator.py': UNIT_TEST})
        self.commit({'note.md': 'default branch moved\n'})
        git(self.repo, 'switch', '--quiet', '-c', 'feature', ancestor)
        self.commit({'note.md': 'feature has two commits\n'})
        head = self.commit({'calculator.py': 'value = 2\n'})
        for args in ((), ('main...HEAD',)):
            result = self.prove(*args)
            self.assertEqual((result['base_sha'], result['head_sha']), (ancestor, head))
        result = self.prove('main..HEAD')
        self.assertEqual(result['base_sha'], git(self.repo, 'rev-parse', 'main'))

    def test_bad_refs_and_malformed_ranges(self):
        self.pair()
        git(self.repo, 'tag', 'main')
        for revision, reason in (('missing..HEAD', 'invalid or ambiguous commit ref'),
                                 ('main..HEAD', 'invalid or ambiguous commit ref'),
                                 ('HEAD', 'expected a range'),
                                 ('HEAD....HEAD', 'expected a range'),
                                 ('..HEAD', 'expected a range')):
            with self.subTest(revision=revision):
                result = self.prove(revision, code=2, verdict='INCOMPLETE')
                self.assertIn(reason, result['reason'])

    def test_dirty_caller_is_refused_and_allow_dirty_keeps_staged_and_untracked_files(self):
        self.pair()
        (self.repo / 'calculator.py').write_text('value = 9\n')
        git(self.repo, 'add', 'calculator.py')
        (self.repo / 'untracked').write_text('local\n')
        status = git(self.repo, 'status', '--porcelain')
        result = self.prove('HEAD~1..HEAD', code=2, verdict='INCOMPLETE')
        self.assertIn('working tree is dirty', result['reason'])
        self.prove('--allow-dirty')
        self.assertEqual(git(self.repo, 'status', '--porcelain'), status)
        self.assertEqual(git(self.repo, 'show', ':calculator.py'), 'value = 9')
        self.assertEqual((self.repo / 'untracked').read_text(), 'local\n')

    def test_full_runs_both_test_files(self):
        self.pair()
        result = self.prove('--full')
        self.assertEqual(result['selected_tests'], [])
        self.assertEqual(result['base_outcome']['tests_run'], 2)
        self.assertEqual(result['head_outcome']['tests_run'], 2)

    def test_unmapped_file_falls_back_to_full_suite(self):
        self.pair()
        self.commit({'config.toml': 'example = 1\n'})
        result = self.prove('HEAD~2..HEAD')
        self.assertEqual(result['selected_tests'], [])
        self.assertEqual(result['head_outcome']['tests_run'], 2)

    def test_override_takes_literal_argv_and_runs_from_each_worktree(self):
        self.pair()
        probe = self.root / 'runner with spaces.py'
        marker = self.root / 'shell-was-used'
        calls = self.root / 'override-calls'
        payload = f'$(touch {marker})'
        probe.write_text(
            'from pathlib import Path\nimport subprocess, sys\n'
            f'assert sys.argv[1] == {payload!r}\n'
            f'with Path({str(calls)!r}).open("a") as out: print(Path.cwd().name, file=out)\n'
            "raise SystemExit(subprocess.call([sys.executable, '-m', 'unittest', 'discover', '-s', 'tests']))\n"
        )
        command = shlex.join([sys.executable, str(probe), payload])
        result = self.prove('--test-command', command, code=2, verdict='INCOMPLETE')
        self.assertEqual(result['runner'], 'custom')
        self.assertEqual(calls.read_text().splitlines(), ['base', 'head'])
        self.assertIn('per-test IDs', result['reason'])
        self.assertFalse(marker.exists())
        supported = shlex.join([sys.executable, '-m', 'unittest', 'discover', '-s', 'tests'])
        result = self.prove('--test-command', supported)
        self.assertEqual(result['head_outcome']['tests_run'], 2)

    def test_no_runner_and_missing_executable_are_incomplete(self):
        self.commit({'README.md': 'first\n'})
        self.commit({'README.md': 'second\n'})
        result = self.prove(code=2, verdict='INCOMPLETE')
        self.assertIn('no test runner detected', result['reason'])
        result = self.prove('--test-command', str(self.root / 'missing'), code=2, verdict='INCOMPLETE')
        self.assertIn('could not start', result['head_outcome']['reason'])

    def test_zero_tests_is_incomplete(self):
        self.commit({'test_empty.py': '# no executed tests\n'})
        self.commit({'calculator.py': 'value = 2\n'})
        result = self.prove(code=2, verdict='INCOMPLETE')
        self.assertEqual(result['head_outcome']['tests_run'], 0)
        self.assertIn('no executed tests', result['reason'])

    def test_import_error_on_base_cannot_prove_a_fix(self):
        self.commit({'test_real.py': UNIT_TEST})
        self.commit({'calculator.py': 'value = 2\n'})
        result = self.prove(code=2, verdict='INCOMPLETE')
        self.assertEqual(result['base_outcome']['status'], 'incomplete')
        self.assertEqual(result['head_outcome']['status'], 'pass')

    def test_pytest_function_detected_without_config(self):
        base = self.commit({'calculator.py': 'value = 1\n',
                            'test_calculator.py': 'from calculator import value\ndef test_value(): assert value == 2\n'})
        head = self.commit({'calculator.py': 'value = 2\n'})
        result = self.prove(f'{base}..{head}')
        self.assertEqual(result['runner'], 'pytest')
        self.assertEqual(result['selected_tests'], [])
        self.assertEqual(result['head_outcome']['tests_run'], 1)

    def test_suite_setup_failure_on_base_cannot_prove_a_fix(self):
        self.pair()
        script = (
            'from calculator import value\n'
            'import sys, unittest\n'
            'class Sample(unittest.TestCase):\n'
            '    def test_passes(self): self.assertTrue(True)\n'
            'unittest.main(exit=False)\n'
            'sys.exit(value == 1)\n'
        )
        command = shlex.join([sys.executable, '-c', script])
        result = self.prove('--test-command', command, code=2, verdict='INCOMPLETE')
        self.assertEqual(result['base_outcome']['status'], 'incomplete')
        self.assertIn('per-test IDs', result['base_outcome']['reason'])
        self.assertEqual(result['head_outcome']['status'], 'incomplete')

    def test_timeout_is_incomplete_and_cleans_worktrees(self):
        self.pair()
        command = shlex.join([sys.executable, '-c', 'import time; time.sleep(60)'])
        result = self.prove('--timeout', '.1', '--test-command', command, code=2, verdict='INCOMPLETE')
        self.assertIn('timed out', result['head_outcome']['reason'])

    def test_class_and_module_setup_errors_on_base_are_not_test_failures(self):
        for fixture in ('setUpClass', 'setUpModule'):
            with self.subTest(fixture=fixture):
                setup = ('    @classmethod\n    def setUpClass(cls): raise RuntimeError("setup crashed")\n'
                         if fixture == 'setUpClass' else 'def setUpModule(): raise RuntimeError("setup crashed")\n')
                ready = 'from unittest import TestCase\nclass Sample(TestCase):\n    def test_ready(self): pass\n'
                red = self.commit({'test_setup.py': ready + setup})
                green = self.commit({'test_setup.py': ready})
                result = self.prove(f'{red}..{green}', code=2, verdict='INCOMPLETE')
                self.assertEqual(result['base_outcome']['tests_run'], 0)

    def test_missing_unittest_method_on_base_is_not_a_test_failure(self):
        source = 'from unittest import TestCase\nclass Sample(TestCase):\n    def {}(self): pass\n'
        self.commit({'test_method.py': source.format('test_old')})
        self.commit({'test_method.py': source.format('test_new')})
        command = shlex.join([sys.executable, '-m', 'unittest', 'test_method.Sample.test_new'])
        result = self.prove('--test-command', command, code=2, verdict='INCOMPLETE')
        self.assertEqual(result['base_outcome']['tests_run'], 0)

    def test_removing_or_skipping_red_unittest_does_not_prove_a_fix(self):
        red = self.commit({'calculator.py': 'value = 1\n', 'test_calculator.py': UNIT_TEST + UNRELATED_TEST})
        deleted = self.commit({'test_calculator.py': 'from unittest import TestCase\n' + UNRELATED_TEST})
        skipped = self.commit({'test_calculator.py': 'from unittest import skip as fixture_skip\n' + UNIT_TEST.replace(
            '    def test_value', '    @fixture_skip("skipped")\n    def test_value') + UNRELATED_TEST})
        for head in (deleted, skipped):
            with self.subTest(head=head):
                result = self.prove(f'{red}..{head}', code=2, verdict='INCOMPLETE')
                self.assertEqual(result['selected_tests'], [])
                self.assertEqual(result['head_outcome']['tests_run'], 1)
                cases = result['head_outcome']['cases']
                self.assertEqual(cases.get('test_calculator.py::test_calculator.CalculatorTest.test_value'),
                                 'skipped' if head == skipped else None)

    def test_same_unittest_method_in_a_different_file_is_not_the_same_id(self):
        self.commit({'calculator.py': 'value = 1\n', 'test_calculator.py': UNIT_TEST})
        (self.repo / 'test_calculator.py').unlink()
        self.commit({'tests/test_calculator.py': UNIT_TEST.replace('self.assertEqual(value, 2)', 'self.assertEqual(value, 1)')})
        self.prove(code=2, verdict='INCOMPLETE')

    def test_xfailing_red_pytest_does_not_prove_a_fix(self):
        test = 'import pytest\ndef test_value(): assert 1 == 2\ndef test_other(): assert True\n'
        self.commit({'test_sample.py': test})
        marked = test.replace('def test_value', 'fixture_xfail = getattr(pytest.mark, "xfail")\n'
                              '@fixture_xfail\ndef test_value')
        self.commit({'test_sample.py': marked})
        result = self.prove(code=2, verdict='INCOMPLETE')
        self.assertEqual(result['head_outcome']['tests_run'], 1)
        self.assertEqual(result['head_outcome']['cases']['test_sample.py::test_value'], 'xfail')

    def test_editable_pth_resolves_src_imports_in_each_worktree(self):
        self.commit({
            'src/editable_sample/__init__.py': 'value = 1\n',
            'expected': '1',
            'test_editable.py': (
                'from pathlib import Path\nfrom unittest import TestCase\nfrom editable_sample import value\n'
                'class Sample(TestCase):\n'
                '    def test_value(self): self.assertEqual(value, int(Path("expected").read_text()))\n'
            ),
        })
        self.commit({'src/editable_sample/__init__.py': 'value = 2\n', 'expected': '2'})
        python, editable = self.editable_python(self.repo / 'src')
        probe = subprocess.check_output([python, '-B', '-c', 'import editable_sample; print(editable_sample.value)'], text=True)
        self.assertEqual(probe.strip(), '2')
        self.prove(verdict='PASS_NO_REPRO')
        (self.repo / 'src/editable_sample/__init__.py').write_text('value = 9\n')
        self.prove('--allow-dirty', verdict='PASS_NO_REPRO')
        editable.write_text(str(self.repo / 'src') + '\nimport editable_sample\n')
        result = self.prove('--allow-dirty', code=2, verdict='INCOMPLETE')
        self.assertIn('imported \'editable_sample\' from another repository checkout', result['base_outcome']['reason'])

    def editable_python(self, source):
        folder = self.root / 'venv'
        venv.create(folder, with_pip=False, system_site_packages=True)
        python = folder / 'bin' / 'python'
        site_packages = subprocess.check_output(
            [python, '-c', 'import sysconfig; print(sysconfig.get_path("purelib"))'], text=True).strip()
        editable = Path(site_packages, 'editable_fixture.pth')
        editable.write_text(str(source) + '\n')
        self.env['PATH'] = f'{python.parent}{os.pathsep}{self.env["PATH"]}'
        return python, editable

    def child_import_pair(self, layout):
        test = '''import subprocess
import sys
from pathlib import Path
from unittest import TestCase

class ChildImports(TestCase):
    def test_child(self):
        value = subprocess.check_output([sys.executable, "-m", "mytool"], text=True)
        self.assertEqual(value.strip(), Path("expected").read_text())
'''
        module = f'{layout}/mytool.py'
        self.commit({module: 'print(1)\n', 'expected': '1', 'test_child.py': test})
        self.commit({module: 'print(2)\n', 'expected': '2'})
        self.editable_python(self.repo / layout)
        return self.repo / module

    def test_editable_src_imports_in_child_python(self):
        self.child_import_pair('src')
        self.prove(verdict='PASS_NO_REPRO')

    def test_dirty_editable_src_imports_in_child_python(self):
        module = self.child_import_pair('src')
        module.write_text('print(9)\n')
        self.prove('--allow-dirty', verdict='PASS_NO_REPRO')
        self.assertEqual(module.read_text(), 'print(9)\n')

    def test_linked_checkout_remaps_editable_python_layout_in_child(self):
        self.child_import_pair('python')
        linked = self.root / 'linked'
        git(self.repo, 'worktree', 'add', '--quiet', '--detach', str(linked))
        self.addCleanup(git, self.repo, 'worktree', 'remove', '--force', str(linked))
        with patch.object(self, 'repo', linked):
            self.prove(verdict='PASS_NO_REPRO')

    def test_child_python_import_from_another_checkout_is_reported(self):
        module = self.child_import_pair('src')
        self.commit({'test_child.py': (
            'import subprocess, sys\nfrom unittest import TestCase\n'
            'class ChildImports(TestCase):\n'
            '    def test_child(self):\n'
            f'        subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import mytool", {str(module.parent)!r}], check=True)\n'
        )})
        result = self.prove(code=2, verdict='INCOMPLETE')
        self.assertIn('imported \'mytool\'', result['head_outcome']['reason'])

    def test_pytest_unittest_setup_error_and_unexpected_success_are_incomplete(self):
        passed = ('import unittest\nclass Sample(unittest.TestCase):\n'
                  '    def test_body(self): self.assertTrue(True)\n')
        for source, status in (
            (passed + '    def setUp(self): raise RuntimeError("setup crashed")\n', 'error'),
            ('from unittest import expectedFailure as expected_failure\n'
             + passed.replace('    def test_body', '    @expected_failure\n    def test_body'), 'xfail'),
        ):
            with self.subTest(status=status):
                base = self.commit({'pytest.ini': '[pytest]\n', 'test_sample.py': source})
                head = self.commit({'test_sample.py': passed})
                result = self.prove(f'{base}..{head}', code=2, verdict='INCOMPLETE')
                self.assertEqual(result['base_outcome']['cases'], {'test_sample.py::Sample::test_body': status})

    def test_python_runners_can_start_spawn_and_forkserver_workers(self):
        self.commit({'test_workers.py': '''from concurrent.futures import ProcessPoolExecutor
import multiprocessing
from unittest import TestCase

def double(n):
    return n * 2

class Workers(TestCase):
    def test_spawn(self):
        spawn = multiprocessing.get_context("spawn")
        child = spawn.Process(target=double, args=(3,))
        child.start()
        try:
            child.join(10)
            self.assertEqual(child.exitcode, 0)
        finally:
            if child.is_alive():
                child.kill()
                child.join()

    def test_forkserver(self):
        forkserver = multiprocessing.get_context("forkserver")
        with ProcessPoolExecutor(max_workers=1, mp_context=forkserver) as pool:
            self.assertEqual(pool.submit(double, 3).result(timeout=10), 6)
'''})
        self.commit({'README.md': 'same tests\n'})
        for args in ((), ('--test-command', shlex.join([sys.executable, '-m', 'pytest', '-q']))):
            with self.subTest(args=args):
                result = self.prove(*args, verdict='PASS_NO_REPRO')
                for outcome in (result['base_outcome'], result['head_outcome']):
                    self.assertEqual(outcome['tests_run'], 2)
                    self.assertEqual(list(outcome['cases'].values()), ['passed', 'passed'])

    def test_pytest_reports_keep_worker_classification_when_serialized(self):
        self.commit({
            'pytest.ini': '[pytest]\n',
            'conftest.py': '''import json
import pytest

def assert_proof(report):
    if report.when == "call":
        properties = dict(json.loads(json.dumps(report.user_properties)))
        assert properties["coldverify_prove_outcome"] in ("passed", "failed", "error", "xfail")

def pytest_runtest_logreport(report):
    assert_proof(report)

@pytest.hookimpl(wrapper=True)
def pytest_report_from_serializable(data):
    report = yield
    if data.get("$report_type") == "TestReport":
        assert_proof(report)
    return report
''',
            'test_plain.py': 'from unittest import TestCase\nclass Example(TestCase):\n'
                             '    def setUp(self): self.assertTrue(False)\n'
                             '    def test_setup(self): pass\n',
            'test_sample.py': 'def test_value(): assert 1 == 2\n',
        })
        self.commit({
            'test_plain.py': 'from unittest import TestCase\nclass Example(TestCase):\n    def test_setup(self): pass\n',
            'test_sample.py': 'def test_value(): assert 2 == 2\n',
        })
        workers = ([], ['-n', '2']) if find_spec('xdist') else ([],)
        for options in workers:
            with self.subTest(options=options):
                command = shlex.join([sys.executable, '-m', 'pytest', '-q', *options])
                result = self.prove('--test-command', command)
                self.assertEqual(result['base_outcome']['cases'], {
                    'test_plain.py::Example::test_setup': 'error', 'test_sample.py::test_value': 'failed',
                })
                self.assertEqual(result['reproduced_tests'], ['test_sample.py::test_value'])

    def test_pytest_doctest_failures_are_test_body_failures(self):
        source = '"""Example.\n\n>>> value\n2\n"""\nvalue = {}\n'
        red = self.commit({'example.py': source.format(1)})
        green = self.commit({'example.py': source.format(2)})
        command = shlex.join([sys.executable, '-m', 'pytest', '-q', '--doctest-modules'])
        result = self.prove(f'{red}..{green}', '--test-command', command)
        self.assertEqual(result['reproduced_tests'], ['example.py::example'])
        result = self.prove(f'{green}..{red}', '--test-command', command, code=1, verdict='FAIL')
        self.assertEqual(result['head_outcome']['cases'], {'example.py::example': 'failed'})

    def test_js_hook_failures_are_not_test_body_failures(self):
        bindir = self.root / 'bin'
        bindir.mkdir()
        self.env['PATH'] = f'{bindir}{os.pathsep}{self.env["PATH"]}'
        for runner in ('jest', 'vitest'):
            exe = bindir / runner
            exe.write_text(
                f'#!{sys.executable}\n'
                'from pathlib import Path\nimport json, os, sys\n'
                'data = json.loads(Path("evidence.json").read_bytes())\n'
                'observation = data.pop("observation")\n'
                'if observation is not None:\n'
                '    Path(os.environ["COLD_PROVE_JS_EVENTS"]).write_text(json.dumps(observation) + "\\n")\n'
                'report = next(value.split("=", 1)[1] for value in sys.argv if value.startswith("--outputFile="))\n'
                'Path(report).write_text(json.dumps(data))\n'
                'raise SystemExit(data["testResults"][0]["status"] == "failed")\n'
            )
            exe.chmod(0o755)

        def commit_result(title, status, observation):
            outcome = 'passed' if status == 'passed' else 'failed'
            case = {'fullName': title, 'status': outcome, 'failureMessages': ['Error: failure'] if outcome == 'failed' else []}
            suite = {'name': 'sample.test.js', 'status': outcome, 'assertionResults': [case]}
            return self.commit({'evidence.json': json.dumps({'testResults': [suite], 'observation': observation})})

        empty = {'file': 'sample.test.js', 'failed': [], 'errors': []}
        for runner, title in (('jest', 'root beforeAll'), ('jest', 'nested beforeAll'), ('jest', 'beforeEach'),
                              ('vitest', 'beforeEach'), ('vitest', 'ambiguous')):
            with self.subTest(runner=runner, title=title):
                observation = None if title == 'ambiguous' else {**empty, 'errors': [title]}
                base = commit_result(title, 'failed', observation)
                head = commit_result(title, 'passed', empty)
                result = self.prove(f'{base}..{head}', '--test-command', runner, code=2, verdict='INCOMPLETE')
                self.assertEqual(result['base_outcome']['cases'], {f'sample.test.js::{title}': 'error'})

        for runner in ('jest', 'vitest'):
            with self.subTest(runner=runner):
                base = commit_result('test body', 'failed', {**empty, 'failed': ['test body']})
                head = commit_result('test body', 'passed', empty)
                self.prove(f'{base}..{head}', '--test-command', runner)

    def test_js_async_bodies_and_hooks_in_native_runners(self):
        installed = os.environ.get('COLDVERIFY_PROVE_JS_TOOLS')
        if not installed:
            self.commit({'sample.test.js': 'test("case", () => {});\n'})
            self.commit({'README.md': 'native runner fixture\n'})
            absent = shlex.quote(str(self.root / 'missing' / 'jest'))
            result = self.prove('--test-command', absent, code=2, verdict='INCOMPLETE')
            self.assertIn('could not start', result['head_outcome']['reason'])
            return
        modules = Path(installed) / 'node_modules'
        (self.root / 'node_modules').symlink_to(modules, target_is_directory=True)
        body = '''
const { value, read } = require("./value.cjs");
const pause = () => new Promise(resolve => setTimeout(resolve, 1));
test("sync assertion", () => expect(value).toBe(2));
test("assertion after timer", async () => {
    await pause();
    expect(globalThis.projectConfigured).toBe(true);
    expect(value).toBe(2);
});
test("await product", async () => {
    await read();
});
test("await resolves", async () => {
    await expect(pause().then(() => value)).resolves.toBe(2);
});
'''
        product = '''const value = VALUE;
async function read() {
    await new Promise(resolve => setTimeout(resolve, 1));
    if (value !== 2) throw Error("product threw");
    return value;
}
module.exports = {value, read};
'''
        with patch.object(tempfile, 'tempdir', str(self.root)):
            for runner, formatter in (('jest', '--runInBand'), ('vitest', 'run')):
                exe = modules / '.bin' / runner
                command = shlex.join([str(exe), formatter])
                native_imports = ('import { beforeAll, beforeEach, afterAll, afterEach, describe, test, expect } from "vitest";\n'
                                  if runner == 'vitest' else '')
                if runner == 'vitest':
                    source = body.replace('const { value, read } = require("./value.cjs");',
                                          'import product from "./value.cjs";\nconst { value, read } = product;')
                else:
                    source = body
                red = self.commit({
                    'package.json': '{}\n',
                    'jest.config.cjs': 'module.exports = { setupFilesAfterEnv: ["<rootDir>/project-setup.cjs"] };\n',
                    'vitest.config.cjs': 'module.exports = { test: { setupFiles: ["./project-setup.cjs"], '
                                         'minWorkers: 1, maxWorkers: 1 } };\n',
                    'project-setup.cjs': 'globalThis.projectConfigured = true;\n',
                    'value.cjs': product.replace('VALUE', '1'),
                    'sample.test.js': native_imports + source,
                })
                green = self.commit({'value.cjs': product.replace('VALUE', '2')})
                with self.subTest(runner=runner, direction='PROVEN'):
                    result = self.prove(f'{red}..{green}', '--test-command', command)
                    self.assertCountEqual(result['reproduced_tests'], [
                        'sample.test.js::assertion after timer', 'sample.test.js::await product', 'sample.test.js::await resolves',
                        'sample.test.js::sync assertion',
                    ])
                with self.subTest(runner=runner, direction='FAIL'):
                    result = self.prove(f'{green}..{red}', '--test-command', command, code=1, verdict='FAIL')
                    self.assertEqual(result['head_outcome']['tests_run'], 4)

                hooks = []
                repaired = []
                for hook in ('beforeAll', 'beforeEach', 'afterAll', 'afterEach'):
                    for mode, callback in (('sync', '() => { throw Error("broken hook"); }'),
                                           ('async', 'async () => { await Promise.resolve(); throw Error("broken hook"); }')):
                        hooks.append(f'describe("{mode} {hook}", () => {{ {hook}({callback}); test("case", () => {{}}); }});')
                        repaired.append(f'describe("{mode} {hook}", () => {{ test("case", () => {{}}); }});')
                hooked = self.commit({'sample.test.js': native_imports + '\n'.join(hooks)})
                healthy = self.commit({'sample.test.js': native_imports + '\n'.join(repaired)})
                with self.subTest(runner=runner, phases='hooks'):
                    result = self.prove(f'{hooked}..{healthy}', '--test-command', command, code=2, verdict='INCOMPLETE')
                    self.assertEqual(sorted(result['base_outcome']['cases'].values()), ['error'] * 8)
                    self.assertEqual(result['head_outcome']['tests_run'], 8)

    def test_native_js_result_classifies_cleanup_fixtures_and_late_assertions(self):
        installed = os.environ.get('COLDVERIFY_PROVE_JS_TOOLS')
        if not installed:
            self.commit({'sample.test.js': 'test("case", () => {});\n'})
            self.commit({'README.md': 'native runner fixture\n'})
            missing = shlex.quote(str(self.root / 'missing' / 'vitest'))
            result = self.prove('--test-command', missing, code=2, verdict='INCOMPLETE')
            self.assertIn('could not start', result['head_outcome']['reason'])
            return
        modules = Path(installed) / 'node_modules'
        (self.root / 'node_modules').symlink_to(modules, target_is_directory=True)
        vitest = '''import {beforeEach, describe, test, expect} from "vitest";
import {broken} from "./value.js";
function check() { if (broken) throw Error("fixture failed"); }
describe("sync cleanup", () => {
    beforeEach(() => () => check());
    test("case", () => {});
});
describe("async cleanup", () => {
    beforeEach(() => async () => { await 0; check(); });
    test("case", () => {});
});
const setup = test.extend({value: async ({}, use) => { await 0; check(); await use(2); }});
setup("fixture setup", ({value}) => expect(value).toBe(2));
const teardown = test.extend({value: async ({}, use) => { await use(2); await 0; check(); }});
teardown("fixture teardown", ({value}) => expect(value).toBe(2));
teardown("body and fixture fail", ({value}) => expect(value).toBe(broken ? 1 : 2));
'''
        jest = '''const {broken} = require("./value.js");
test("snapshot", () => expect(broken ? "red" : "green").toMatchSnapshot());
test("assertion count", () => { expect.assertions(1); if (!broken) expect(true).toBe(true); });
test("has assertions", () => { expect.hasAssertions(); if (!broken) expect(true).toBe(true); });
'''
        with patch.object(tempfile, 'tempdir', str(self.root)):
            with self.subTest(runner='vitest'):
                red = self.commit({'package.json': '{}', 'sample.test.js': vitest,
                                   'value.js': 'exports.broken = true;\n'})
                green = self.commit({'value.js': 'exports.broken = false;\n'})
                command = shlex.join([str(modules / '.bin' / 'vitest'), 'run'])
                for start, end, side in ((red, green, 'base'), (green, red, 'head')):
                    result = self.prove(f'{start}..{end}', '--test-command', command, code=2, verdict='INCOMPLETE')
                    self.assertEqual(result[f'{side}_outcome']['cases'], {
                        f'sample.test.js::{name}': 'error'
                        for name in ('sync cleanup case', 'async cleanup case', 'fixture setup',
                                     'fixture teardown', 'body and fixture fail')
                    })
            with self.subTest(runner='jest'):
                self.commit({'sample.test.js': jest, 'value.js': 'exports.broken = false;\n',
                             'jest.config.cjs': 'module.exports = { testEnvironment: "node" };\n'})
                argv = [str(modules / '.bin' / 'jest'), '--runInBand']
                snapshot = subprocess.run([*argv, '--updateSnapshot'], cwd=self.repo, env=self.env,
                                          capture_output=True, text=True, timeout=30)
                self.assertEqual(snapshot.returncode, 0, snapshot.stderr)
                green = self.commit({})
                red = self.commit({'value.js': 'exports.broken = true;\n'})
                command = shlex.join(argv)
                result = self.prove(f'{red}..{green}', '--test-command', command)
                cases = {f'sample.test.js::{name}' for name in ('assertion count', 'has assertions', 'snapshot')}
                self.assertEqual(set(result['reproduced_tests']), cases)
                result = self.prove(f'{green}..{red}', '--test-command', command, code=1, verdict='FAIL')
                self.assertEqual(result['head_outcome']['cases'], dict.fromkeys(cases, 'failed'))

    def test_native_js_classifies_unhandled_hooks_and_body_assertions(self):
        installed = os.environ.get('COLDVERIFY_PROVE_JS_TOOLS')
        if not installed:
            self.commit({'sample.test.js': 'test("case", () => {});\n'})
            self.commit({'README.md': 'native runner fixture\n'})
            missing = shlex.quote(str(self.root / 'missing' / 'jest'))
            result = self.prove('--test-command', missing, code=2, verdict='INCOMPLETE')
            self.assertIn('could not start', result['head_outcome']['reason'])
            return
        modules = Path(installed) / 'node_modules'
        (self.root / 'node_modules').symlink_to(modules, target_is_directory=True)
        jest = '''const {EventEmitter} = require("node:events");
const {broken} = require("./value.cjs");
const pause = () => new Promise(resolve => setTimeout(resolve, 30));
function fail() { if (broken) throw Error("hook crash"); }
async function setup() { await 0; fail(); }
describe("rejection", () => {
    beforeEach(async () => { setup(); await pause(); });
    test("case", () => {});
});
describe("before timer", () => {
    beforeEach(async () => { setTimeout(fail, 0); await pause(); });
    test("case", () => {});
});
describe("emitter", () => {
    beforeEach(async () => {
        setTimeout(() => { if (broken) new EventEmitter().emit("error", Error("emitter crash")); }, 0);
        await pause();
    });
    test("case", () => {});
});
describe("after timer", () => {
    afterEach(async () => { setTimeout(fail, 0); await pause(); });
    test("case", () => {});
});
describe("hook snapshot", () => {
    beforeEach(() => expect(broken ? "red" : "green").toMatchInlineSnapshot(`"green"`));
    test("case", () => {});
});
'''
        vitest = '''import {expect, test} from "vitest";
import values from "./value.cjs";
const {broken} = values;
test("assertion count", () => { expect.assertions(1); if (!broken) expect(true).toBe(true); });
test("has assertions", () => { expect.hasAssertions(); if (!broken) expect(true).toBe(true); });
test("soft assertion", () => expect.soft(broken).toBe(false));
test("soft and hard", () => { expect.soft(broken).toBe(false); expect(broken).toBe(false); });
test("body timeout", async () => { if (broken) await new Promise(() => {}); }, 100);
'''
        with patch.object(tempfile, 'tempdir', str(self.root)):
            with self.subTest(runner='jest'):
                red = self.commit({'package.json': '{}', 'sample.test.js': jest, 'value.cjs': 'exports.broken = true;\n'})
                green = self.commit({'value.cjs': 'exports.broken = false;\n'})
                command = shlex.join([str(modules / '.bin' / 'jest'), '--runInBand'])
                cases = {f'sample.test.js::{name} case': 'error'
                         for name in ('rejection', 'before timer', 'emitter', 'after timer', 'hook snapshot')}
                for start, end, side in ((red, green, 'base'), (green, red, 'head')):
                    with self.subTest(side=side):
                        result = self.prove(f'{start}..{end}', '--test-command', command, code=2, verdict='INCOMPLETE')
                        self.assertEqual(result[f'{side}_outcome']['cases'], cases)
            with self.subTest(runner='vitest'):
                red = self.commit({'sample.test.js': vitest, 'value.cjs': 'exports.broken = true;\n'})
                green = self.commit({'value.cjs': 'exports.broken = false;\n'})
                command = shlex.join([str(modules / '.bin' / 'vitest'), 'run'])
                cases = {f'sample.test.js::{name}' for name in
                         ('assertion count', 'has assertions', 'soft assertion', 'soft and hard', 'body timeout')}
                result = self.prove(f'{red}..{green}', '--test-command', command)
                self.assertEqual(set(result['reproduced_tests']), cases)
                result = self.prove(f'{green}..{red}', '--test-command', command, code=1, verdict='FAIL')
                self.assertEqual(result['head_outcome']['cases'], dict.fromkeys(cases, 'failed'))

    def test_jest_async_errors_require_test_body_provenance(self):
        installed = os.environ.get('COLDVERIFY_PROVE_JS_TOOLS')
        if not installed:
            self.commit({'sample.test.js': 'test("case", () => {});\n'})
            self.commit({'README.md': 'native runner fixture\n'})
            missing = shlex.quote(str(self.root / 'missing' / 'jest'))
            result = self.prove('--test-command', missing, code=2, verdict='INCOMPLETE')
            self.assertIn('could not start', result['head_outcome']['reason'])
            return
        modules = Path(installed) / 'node_modules'
        (self.root / 'node_modules').symlink_to(modules, target_is_directory=True)
        wait = 'const pause = () => new Promise(resolve => setTimeout(resolve, 120));\n'
        outside_test = wait + 'test("case", async () => { await pause(); });\n'
        rejection = '''const {broken} = require("./value.cjs");
async function rejectLater() {
    await new Promise(resolve => setTimeout(resolve, 10));
    if (broken) throw Error("outside rejection");
}
rejectLater();
'''
        bodies = wait + '''const {broken} = require("./value.cjs");
describe("requires an assertion", () => {
    beforeEach(() => { expect.hasAssertions(); });
    test("body TypeError", () => { if (broken) (null).call(); expect(true).toBe(true); });
});
describe("requires an assertion count", () => {
    beforeEach(() => { expect.assertions(1); });
    test("body TypeError", () => { if (broken) (null).call(); expect(true).toBe(true); });
});
test("body timer", async () => {
    setTimeout(() => { if (broken) throw Error("inside body"); }, 10);
    await pause();
});
'''
        red = self.commit({
            'package.json': '{}',
            'jest.config.cjs': 'module.exports = { setupFilesAfterEnv: ["<rootDir>/setup.cjs"] };\n',
            'value.cjs': 'exports.broken = true;\n',
            'require.cjs': rejection,
            'setup.cjs': f'if (expect.getState().testPath.endsWith("setup.test.js")) {{\n{rejection}\n}}\n',
            'require.test.js': 'require("./require.cjs");\n' + outside_test,
            'setup.test.js': outside_test,
            'timer.test.js': 'const {broken} = require("./value.cjs");\n'
                             'setTimeout(() => { if (broken) throw Error("module timer"); }, 10);\n' + outside_test,
            'body.test.js': bodies,
        })
        green = self.commit({'value.cjs': 'exports.broken = false;\n'})
        argv = [str(modules / '.bin' / 'jest'), '--runInBand']
        version = json.loads((modules / 'jest' / 'package.json').read_bytes())['version']
        errors_on_cases = version.startswith('29.')
        with patch.object(tempfile, 'tempdir', str(self.root)):
            outside = shlex.join([*argv, 'require.test.js', 'setup.test.js', 'timer.test.js'])
            for start, end, side in ((red, green, 'base'), (green, red, 'head')):
                with self.subTest(side=side):
                    result = self.prove(f'{start}..{end}', '--test-command', outside, code=2, verdict='INCOMPLETE')
                    outcome = result[f'{side}_outcome']
                    self.assertEqual(outcome['cases'], {
                        f'{name}.test.js::case': 'error' if errors_on_cases else 'passed'
                        for name in ('require', 'setup', 'timer')
                    })
                    if not errors_on_cases:
                        self.assertIn('jest reported a suite error', outcome['reason'])
            command = shlex.join([*argv, 'body.test.js'])
            cases = {f'body.test.js::{name}' for name in
                     ('requires an assertion body TypeError', 'requires an assertion count body TypeError', 'body timer')}
            result = self.prove(f'{red}..{green}', '--test-command', command)
            self.assertEqual(set(result['reproduced_tests']), cases)
            result = self.prove(f'{green}..{red}', '--test-command', command, code=1, verdict='FAIL')
            self.assertEqual(result['head_outcome']['cases'], dict.fromkeys(cases, 'failed'))

    def test_jest_assertion_formatting_preserves_body_and_hook_attribution(self):
        installed = os.environ.get('COLDVERIFY_PROVE_JS_TOOLS')
        if not installed:
            self.commit({'sample.test.js': 'test("case", () => {});\n'})
            self.commit({'README.md': 'native runner fixture\n'})
            missing = shlex.quote(str(self.root / 'missing' / 'jest'))
            result = self.prove('--test-command', missing, code=2, verdict='INCOMPLETE')
            self.assertIn('could not start', result['head_outcome']['reason'])
            return
        common = '''const assert = require("node:assert");
const {value, check} = require("./value.cjs");
function customAssertion(properties) {
    if (value !== 2) throw Object.assign(new Error("custom assertion"), properties);
}
'''
        assertions = {
            'assert': 'assert(value === 2);',
            'strictEqual': 'assert.strictEqual(value, 2);',
            'throws': 'assert.throws(() => { if (value === 2) throw Error("expected"); });',
            'named assertion': 'customAssertion({name: "AssertionError"});',
            'coded assertion': 'customAssertion({code: "ERR_ASSERTION"});',
        }
        bodies = {f'{mode} {name}': f'{body_prefix}{assertion}'
                  for mode, body_prefix in (('sync', ''), ('async', 'await Promise.resolve(); '))
                  for name, assertion in assertions.items()}
        test_bodies = '\n'.join(f'test("{name}", async () => {{ {body} }});' if name.startswith('async ')
                                else f'test("{name}", () => {{ {body} }});' for name, body in bodies.items())
        product = ('const assert = require("node:assert");\nconst value = VALUE;\n'
                   'module.exports = {value, check: () => assert.strictEqual(value, 2)};\n')
        red = self.commit({
            'package.json': '{}',
            'value.cjs': product.replace('VALUE', '1'),
            'body.test.js': common + test_bodies + '''
test("product assert", () => check());
test("timer assert", async () => {
    setTimeout(() => assert.strictEqual(value, 2), 0);
    await new Promise(resolve => setTimeout(resolve, 30));
});
describe("assertion count", () => {
    beforeEach(() => { expect.hasAssertions(); });
    test("body assert", () => { assert(value === 2); expect(value).toBe(2); });
});
''',
            'hooks.test.js': common + '''
describe("fixture", () => {
    beforeEach(() => assert.strictEqual(value, 2));
    test("hook assert", () => {});
});
describe("mixed", () => {
    afterEach(() => assert.strictEqual(value, 2));
    test("body and hook assert", () => assert(value === 2));
});
describe("named fixture", () => {
    beforeEach(() => customAssertion({name: "AssertionError"}));
    test("hook assert", () => {});
});
describe("coded fixture", () => {
    afterEach(() => customAssertion({code: "ERR_ASSERTION"}));
    test("hook assert", () => {});
});
''',
        })
        green = self.commit({'value.cjs': product.replace('VALUE', '2')})
        argv = [str(Path(installed) / 'node_modules' / '.bin' / 'jest'), '--runInBand']
        body_cases = {f'body.test.js::{name}' for name in
                      (*bodies, 'product assert', 'timer assert', 'assertion count body assert')}
        hook_cases = {f'hooks.test.js::{name}' for name in
                      ('fixture hook assert', 'mixed body and hook assert', 'named fixture hook assert',
                       'coded fixture hook assert')}
        with patch.object(tempfile, 'tempdir', str(self.root)):
            for start, end, side in ((red, green, 'base'), (green, red, 'head')):
                with self.subTest(side=side, failure='body'):
                    verdict, code = ('PROVEN', 0) if side == 'base' else ('FAIL', 1)
                    result = self.prove(f'{start}..{end}', '--test-command', shlex.join([*argv, 'body.test.js']),
                                        code=code, verdict=verdict)
                    self.assertEqual(result[f'{side}_outcome']['cases'], dict.fromkeys(body_cases, 'failed'))
                    if side == 'base':
                        self.assertEqual(set(result['reproduced_tests']), body_cases)
                with self.subTest(side=side, failure='hook'):
                    result = self.prove(f'{start}..{end}', '--test-command', shlex.join([*argv, 'hooks.test.js']),
                                        code=2, verdict='INCOMPLETE')
                    self.assertEqual(result[f'{side}_outcome']['cases'], dict.fromkeys(hook_cases, 'error'))

    def test_vitest_reporter_loads_without_dirtying_worktree_or_requiring_repo_root(self):
        installed = os.environ.get('COLDVERIFY_PROVE_JS_TOOLS')
        if not installed:
            self.commit({'sample.test.js': 'test("case", () => {});\n'})
            self.commit({'README.md': 'native runner fixture\n'})
            missing = shlex.quote(str(self.root / 'missing' / 'vitest'))
            result = self.prove('--test-command', missing, code=2, verdict='INCOMPLETE')
            self.assertIn('could not start', result['head_outcome']['reason'])
            return
        modules = Path(installed) / 'node_modules'
        (self.root / 'node_modules').symlink_to(modules, target_is_directory=True)
        self.commit({
            'package.json': json.dumps({'private': True, 'workspaces': ['packages/*']}),
            'packages/app/package.json': '{"name": "fixture-app"}',
            'packages/app/clean.test.js': '''import { execFileSync } from "node:child_process";
import { expect, test } from "vitest";
test("clean checkout", () => {
    expect(execFileSync("git", ["status", "--porcelain"], {encoding: "utf8"})).toBe("");
});
''',
        })
        self.commit({'README.md': 'same tests\n'})
        exclude = self.repo / '.git' / 'info' / 'exclude'
        before = exclude.read_bytes()
        with patch.object(tempfile, 'tempdir', str(self.root)):
            for options in ([], ['--root', 'packages/app']):
                with self.subTest(options=options):
                    command = shlex.join([str(modules / '.bin' / 'vitest'), 'run', *options])
                    result = self.prove('--test-command', command, verdict='PASS_NO_REPRO')
                    for outcome in ('base_outcome', 'head_outcome'):
                        self.assertEqual(result[outcome]['cases'], {'packages/app/clean.test.js::clean checkout': 'passed'})
        self.assertEqual(exclude.read_bytes(), before)

    def test_node_load_failure_does_not_prove_a_fix(self):
        missing = self.commit({
            'package.json': json.dumps({'scripts': {'test': 'node --test sample.test.cjs'}}),
            'sample.test.cjs': (
                'const value = require("./value.cjs");\n'
                'require("node:test")("value", () => require("node:assert/strict").equal(value, 2));\n'
            ),
        })
        red = self.commit({'value.cjs': 'module.exports = 1;\n'})
        green = self.commit({'value.cjs': 'module.exports = 2;\n'})
        result = self.prove(f'{missing}..{green}', code=2, verdict='INCOMPLETE')
        if shutil.which('node') and shutil.which('npm'):
            self.assertEqual(result['base_outcome']['tests_run'], 0)
            self.assertEqual(result['head_outcome']['tests_run'], 1)
            self.assertEqual(self.prove(f'{red}..{green}')['head_outcome']['tests_run'], 1)

    def test_default_serial_runs_can_reuse_a_fixed_port(self):
        with socket.socket() as reserve:
            reserve.bind(('localhost', 0))
            port = reserve.getsockname()[1]
        ready = self.root / 'base-ready'
        self.commit({'side': 'base', 'test_socket.py': (
            'from pathlib import Path\nimport socket, time\nfrom unittest import TestCase\n'
            'class PortTest(TestCase):\n'
            '    def test_reuse_port(self):\n'
            '        base = Path("side").read_text() == "base"\n'
            f'        ready = Path({str(ready)!r})\n'
            '        deadline = time.monotonic() + 5\n'
            '        while not base and not ready.exists() and time.monotonic() < deadline: time.sleep(.01)\n'
            '        self.assertTrue(base or ready.exists())\n'
            '        with socket.socket() as server:\n'
            f'            server.bind(("localhost", {port}))\n'
            '            if base:\n'
            '                ready.touch()\n'
            '                time.sleep(.5)\n'
        )})
        self.commit({'side': 'head'})
        self.prove(verdict='PASS_NO_REPRO')

    def test_cargo_gets_a_target_directory_for_each_checkout(self):
        self.commit({'Cargo.toml': '[package]\nname = "sample"\nversion = "0.1.0"\n'})
        self.commit({'src/lib.rs': ''})
        bindir = self.root / 'bin'
        bindir.mkdir()
        capture = self.root / 'targets'
        cargo = bindir / 'cargo'
        cargo.write_text(
            f'#!{sys.executable}\nimport json, os\n'
            f'with open({str(capture)!r}, "a") as out:\n'
            '    out.write(json.dumps([os.getcwd(), os.environ["CARGO_TARGET_DIR"]]) + "\\n")\n'
            'print("     Running unittests src/lib.rs (target/debug/deps/sample-abc)")\n'
            'print("running 1 test\\ntest tests::works ... ok")\n'
            'print("test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out")\n'
        )
        cargo.chmod(0o755)
        self.env['PATH'] = f'{bindir}{os.pathsep}{self.env["PATH"]}'
        self.env['CARGO_TARGET_DIR'] = str(self.root / 'shared-target')
        self.prove(verdict='PASS_NO_REPRO')
        targets = [json.loads(line) for line in capture.read_text().splitlines()]
        self.assertEqual(len({target for _, target in targets}), 2)
        for checkout, target in targets:
            self.assertTrue(Path(target).is_relative_to(checkout), targets)

    def test_interrupted_checkout_removes_its_locked_registration(self):
        self.pair()
        original = self.command.git

        def timed_out(root, *args):
            if args[:2] == ('worktree', 'add'):
                completed = original(root, 'worktree', 'add', '--detach', '--lock', '--reason', 'initializing', *args[-2:])
                self.assertEqual(completed.returncode, 0, completed.stderr)
                raise subprocess.TimeoutExpired('git worktree add', 60)
            return original(root, *args)

        with patch.object(self.command, 'git', timed_out):
            self.prove(code=2, verdict='INCOMPLETE')
        self.assert_cleaned_up()

    def test_interrupted_checkout_prunes_its_missing_directory_registration(self):
        self.pair()
        original = self.command.git

        def timed_out(root, *args):
            if args[:2] == ('worktree', 'add'):
                completed = original(root, *args)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                shutil.rmtree(args[-2])
                raise subprocess.TimeoutExpired('git worktree add', 60)
            if args[:2] == ('worktree', 'remove'):
                return subprocess.CompletedProcess(args, 1, stdout=b'', stderr=b'checkout directory is gone')
            return original(root, *args)

        with patch.object(self.command, 'git', timed_out):
            self.prove(code=2, verdict='INCOMPLETE')
        self.assert_cleaned_up()

    def test_checkout_timeout_stops_the_git_filter_process_tree_before_cleanup(self):
        self.pair()
        self.commit({'.gitattributes': 'generated filter=slow\n', 'generated': 'smudge me\n'})
        heartbeat = self.root / 'checkout-heartbeat'
        pid_file = self.root / 'checkout-worker'
        worker = (
            'import os, sys, time\nfrom pathlib import Path\n'
            'heartbeat, pid = map(Path, sys.argv[1:])\n'
            'pid.write_text(str(os.getpid()))\n'
            'root = Path.cwd()\n'
            'assert root.parent.name.startswith("coldverify-prove-"), root\n'
            'target = root / "filter-writes"\n'
            'while True:\n'
            '    try:\n'
            '        target.mkdir(parents=True, exist_ok=True)\n'
            '        (target / str(time.monotonic_ns())).touch()\n'
            '        with heartbeat.open("a") as stream: stream.write("x")\n'
            '    except OSError: pass\n'
            '    time.sleep(.005)\n'
        )
        smudge = self.root / 'smudge.py'
        smudge.write_text(
            'import subprocess, sys\n'
            f'arguments = [sys.executable, "-c", {worker!r}, {str(heartbeat)!r}, {str(pid_file)!r}]\n'
            'subprocess.run(arguments, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)\n'
        )
        git(self.repo, 'config', 'filter.slow.smudge', shlex.join([sys.executable, str(smudge)]))
        git(self.repo, 'config', 'filter.slow.clean', 'cat')
        git(self.repo, 'config', 'filter.slow.required', 'true')

        try:
            with (
                patch.object(self.command, 'GIT_TIMEOUT', 1),
                patch.object(tempfile, 'tempdir', str(self.root)),
            ):
                result = self.prove(code=2, verdict='INCOMPLETE')
            self.assertTrue(heartbeat.exists(), result)
            self.assertEqual(result['reason'], 'git worktree add timed out after 1s')
            written = heartbeat.stat().st_size
            time.sleep(.15)
            self.assertEqual(heartbeat.stat().st_size, written)
            self.assert_cleaned_up()
        finally:
            if pid_file.is_file():
                try:
                    os.kill(int(pid_file.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_python_product_change_runs_tests_beyond_matching_basenames(self):
        self.commit({
            'a/utils.py': 'value = 2\n',
            'b/utils.py': 'value = 2\n',
            'test_utils.py': UNIT_TEST.replace('from calculator', 'from b.utils'),
            'test_other.py': UNIT_TEST.replace('from calculator', 'from a.utils'),
        })
        self.commit({'a/utils.py': 'value = 1\n'})
        result = self.prove(code=1, verdict='FAIL')
        self.assertEqual(result['selected_tests'], [])
        self.assertEqual(result['head_outcome']['tests_run'], 2)

    def test_python_test_like_modules_do_not_limit_the_suite(self):
        for path in ('app/testing.py', 'test_base.py'):
            with self.subTest(path=path):
                module = path.removesuffix('.py').replace('/', '.')
                code = 'value = 2\n\ndef test_unrelated(): pass\n'
                self.commit({path: code, 'test_app.py': UNIT_TEST.replace('from calculator', f'from {module}')})
                self.commit({path: code.replace('value = 2', 'value = 1')})
                result = self.prove(code=1, verdict='FAIL')
                self.assertEqual(result['selected_tests'], [])
                self.assertEqual(result['head_outcome']['cases']['test_app.py::CalculatorTest::test_value'], 'failed')

    def test_go_product_change_runs_reverse_dependencies_including_test_imports(self):
        self.commit({
            'go.mod': 'module example.test/prove\n\ngo 1.20\n',
            'lib/value.go': 'package lib\nconst Value = 2\n',
            'lib/value_test.go': 'package lib\nimport "testing"\nfunc TestOwn(t *testing.T) {}\n',
            'app/app.go': 'package app\n',
            'app/app_test.go': (
                'package app_test\nimport ("testing"; "example.test/prove/lib")\n'
                'func TestImport(t *testing.T) { if lib.Value != 2 { t.Fatal(lib.Value) } }\n'
            ),
            'other/other_test.go': 'package other\nimport "testing"\nfunc TestOther(t *testing.T) {}\n',
        })
        self.commit({'lib/value.go': 'package lib\nconst Value = 1\n'})
        if not shutil.which('go'):
            self.prove(code=2, verdict='INCOMPLETE')
            return
        result = self.prove(code=1, verdict='FAIL')
        self.assertEqual(result['selected_tests'], ['./app', './lib'])
        self.assertEqual(result['head_outcome']['tests_run'], 2)

    def test_signal_during_parallel_tests_cleans_up(self):
        self.pair()
        command = shlex.join([sys.executable, '-c',
                              "from pathlib import Path; import time; Path('ready').touch(); time.sleep(60)"])
        argv = [sys.executable, str(ROOT / 'coldverify'), 'prove', '--json', '--parallel', '--test-command', command]
        with subprocess.Popen(argv, cwd=self.repo, env=self.env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            try:
                deadline = time.monotonic() + 10
                while len(list(self.root.glob('coldverify-prove-*/*/ready'))) < 2 and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertEqual(len(list(self.root.glob('coldverify-prove-*/*/ready'))), 2)
            finally:
                process.send_signal(signal.SIGTERM)
                stdout, stderr = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 2, stdout + stderr)
        result = json.loads(stdout)
        self.assertEqual(result['reason'], 'interrupted')
        self.assertEqual(self.command.diff_card(result).splitlines()[0], '## Coldverify diff proof: INCOMPLETE (interrupted)')
