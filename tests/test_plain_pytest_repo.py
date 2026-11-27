import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from test_verify_receipt import ROOT, schema_errors

OFFLINE_PYTEST = {'PIP_NO_INDEX': '1', 'PYTHONPATH': os.pathsep.join(
    path for path in sys.path if path.endswith(('site-packages', 'dist-packages')))} if importlib.util.find_spec('pytest') else {}


class PlainPytestRepository(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name)
        self.repo, shims, home = base / 'sample', base / 'shims', base / 'home'
        for directory in (self.repo, shims, home):
            directory.mkdir()
        (shims / 'gh').write_text('#!/usr/bin/env bash\nexit 1\n')
        (shims / 'gh').chmod(0o755)
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(('GITHUB_', 'COLD_', 'GIT_')) and key != 'PYTHONPATH'}
        no_coldbox = [entry for entry in self.env['PATH'].split(os.pathsep) if not (Path(entry) / 'coldbox').exists()]
        self.env.update(OFFLINE_PYTEST, PATH=os.pathsep.join([str(shims), *no_coldbox]), HOME=str(home), COLDBOX_GUEST='0',
                        GIT_AUTHOR_NAME='Fixture', GIT_AUTHOR_EMAIL='fixture@localhost',
                        GIT_COMMITTER_NAME='Fixture', GIT_COMMITTER_EMAIL='fixture@localhost')
        (self.repo / 'calc.py').write_text('def add(a, b):\n    return a + b\n')
        (self.repo / 'test_calc.py').write_text('from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n')
        for args in (('init', '-q', '-b', 'main'), ('add', '-A'), ('commit', '-qm', 'base')):
            subprocess.run(['git', '-C', str(self.repo), '-c', 'commit.gpgsign=false', *args], check=True, env=self.env)

    def test_ci_discovers_and_runs_bare_pytest_functions(self):
        result = subprocess.run([sys.executable, str(ROOT / 'coldverify'), '--ci'], cwd=self.repo, env=self.env,
                                text=True, capture_output=True, timeout=600)
        output = result.stdout + result.stderr
        receipt = json.loads((self.repo / '.cold/verify-receipt.json').read_text())
        self.assertEqual(schema_errors(receipt), [])
        self.assertEqual(receipt['checks']['tests'], ['PASS', '1 tests ran fresh and passed'], output)
        self.assertIn('1 passed', output)
        self.assertNotIn('Ran 0 tests', output)


if __name__ == '__main__':
    unittest.main()
