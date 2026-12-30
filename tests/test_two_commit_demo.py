import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / 'examples/two-commit-demo.sh'
REPRODUCED = 'tests/test_calc.py::test_calc.Add.test_add'


class TwoCommitDemo(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / 'home'
        self.bin = self.root / 'bin'
        self.home.mkdir()
        self.bin.mkdir()
        (self.bin / 'python3').symlink_to(sys.executable)
        for tool in ('bash', 'dirname', 'git', 'mkdir'):
            (self.bin / tool).symlink_to(shutil.which(tool))
        self.env = {'HOME': str(self.home), 'PATH': str(self.bin), 'TMPDIR': str(self.root)}

    def run_command(self, *argv, cwd=None, code=0):
        run = subprocess.run(argv, cwd=cwd or self.root, env=self.env, text=True, capture_output=True, timeout=60)
        self.assertEqual(run.returncode, code, run.stdout + run.stderr)
        return run.stdout

    def prove(self, repo, code):
        return json.loads(self.run_command('python3', str(ROOT / 'coldverify'), 'prove', 'main..HEAD', '--require-repro',
                                           '--json', cwd=repo, code=code))

    def test_prove_variant_gives_a_first_proof_without_an_install(self):
        self.assertIsNone(shutil.which('coldverify', path=self.env['PATH']))
        repo = self.root / 'my demo'
        printed = self.run_command('bash', str(DEMO), str(repo), '--prove').splitlines()
        change, command = (shlex.split(line) for line in printed[1:3])
        self.assertEqual(change, ['cd', str(repo)])
        card = self.run_command(*command, cwd=change[1]).splitlines()
        self.assertEqual(card[0], '## Coldverify diff proof: PROVEN')
        self.assertEqual(card[3], 'BASE 2 tests, exit 1 | HEAD 2 tests, exit 0')

        result = self.prove(repo, code=0)
        self.assertEqual(result['reproduced_tests'], [REPRODUCED])
        self.assertEqual(result['changed_files'], ['calc.py'])
        self.assertEqual(self.run_command('git', 'status', '--porcelain', cwd=repo), '')
        self.assertFalse((repo / '.cold').exists())

    def test_default_demo_keeps_main_green_and_adds_the_test_with_the_fix(self):
        self.assertIsNone(shutil.which('coldverify', path=self.env['PATH']))
        repo = self.root / 'my demo'
        printed = self.run_command('bash', str(DEMO), str(repo)).splitlines()
        change, command = (shlex.split(line) for line in printed[printed.index('Run:') + 1:][:2])
        self.assertEqual(change, ['cd', str(repo)])
        self.assertEqual(command, ['python3', str(ROOT / 'coldverify'), '--ci', '--claim', 'add(2, 3) returns 5'])
        self.assertEqual(self.run_command('git', 'diff', '--name-status', 'main..HEAD', cwd=repo).splitlines(),
                         ['M\tcalc.py', 'A\ttests/test_calc.py'])
        self.assertTrue((repo / '.github/workflows/coldverify.yml').is_file())
        result = self.prove(repo, code=1)
        self.assertEqual(result['verdict'], 'PASS_NO_REPRO')
        self.assertEqual(result['base_outcome']['status'], 'pass')

    def test_default_demo_names_both_things_the_criteria_need(self):
        printed = self.run_command('bash', str(DEMO), 'demo').splitlines()
        advice = ' '.join(printed[printed.index('Run:') + 3:])
        self.assertIn('--builder-model for each model that really built the change', advice)
        self.assertIn('a criteria verifier independent of all of them', advice)
        self.assertIn('A script wrote this change, so do not make up a model name', advice)

    def test_bad_arguments_create_nothing(self):
        before = sorted(self.root.iterdir())
        for args in ([], ['--prove'], ['--help'], ['demo', '--proof']):
            with self.subTest(args=args):
                self.run_command('bash', str(DEMO), *args, code=2)
                self.assertEqual(sorted(self.root.iterdir()), before)

    def test_missing_python_creates_nothing(self):
        (self.bin / 'python3').unlink()
        for args in ([], ['--prove']):
            with self.subTest(args=args):
                self.run_command('bash', str(DEMO), 'demo', *args, code=127)
                self.assertFalse((self.root / 'demo').exists())

    def test_missing_git_creates_nothing(self):
        (self.bin / 'git').unlink()
        for args in ([], ['--prove']):
            with self.subTest(args=args):
                self.run_command('bash', str(DEMO), 'demo', *args, code=127)
                self.assertFalse((self.root / 'demo').exists())


if __name__ == '__main__':
    unittest.main()
