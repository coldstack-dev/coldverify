import errno
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_verify_explicit import needs_bwrap, verify_repro


@needs_bwrap
class ReplayTmp(unittest.TestCase):
    def setUp(self):
        try:
            folder = tempfile.TemporaryDirectory(dir='/tmp')
        except OSError as error:
            if error.errno != errno.EROFS:
                raise
            folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.tmp_fixture = self.folder
        self.outer = []
        if not self.folder.is_relative_to('/tmp'):
            self.tmp_fixture = Path('/tmp') / self.folder.name
            self.outer = ['bwrap', '--unshare-pid', '--ro-bind', '/', '/', '--proc', '/proc',
                          '--bind', self.folder, self.folder,
                          '--tmpfs', '/tmp', '--bind', self.folder, self.tmp_fixture, '--']
        self.repo = self.folder / 'repo'
        subprocess.run(['git', 'init', '-q', self.repo], check=True)

    def inside(self, *command, writable=(), env=None, **mounts):
        prefix = verify_repro.sandbox(self.repo, writable, False, **mounts)
        result = subprocess.run([*self.outer, *prefix, *command], cwd='/', capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_systemd_analyze_can_verify_a_user_service(self):
        home = self.folder / 'home'
        home.mkdir(mode=0o700)
        unit = home / 'example.service'
        unit.write_text('[Unit]\nDefaultDependencies=no\n[Service]\nExecStart=/bin/true\n')
        env = verify_repro.case_environment(home)
        env['XDG_RUNTIME_DIR'] = str(home)
        self.inside('systemd-analyze', '--user', 'verify', unit, writable=(home,), env=env)

    def test_host_files_are_hidden_and_each_run_gets_fresh_tmp(self):
        marker = self.folder / 'host-marker'
        marker.touch()
        private = '/tmp/' + self.folder.name + '-private'
        for _ in range(2):
            self.inside('sh', '-ec', 'test ! -e "$1" && mkdir "$2"', 'sh', self.tmp_fixture / marker.name, private)
        self.assertFalse(Path(private).exists())

    def test_tmp_capacity_is_64_mib(self):
        kind, blocks, block_size = self.inside('stat', '-f', '-c', '%T %b %S', '/tmp').split()
        self.assertEqual(kind, 'tmpfs')
        self.assertEqual(int(blocks) * int(block_size), 64 * 1024 * 1024)

    def test_optional_input_cannot_expose_the_host_tmp(self):
        with self.assertRaisesRegex(verify_repro.NoRepro, 'host /tmp'):
            verify_repro.sandbox(self.repo, (), False, optional_readable=('/tmp',))

    def test_readonly_mounts_stay_readonly(self):
        writable = self.folder / 'work'
        writable.mkdir()
        pinned = writable / 'pinned'
        readable = self.folder / 'input'
        pinned.touch()
        readable.touch()
        script = """import sys
from pathlib import Path
for name in sys.argv[1:]:
    try:
        Path(name).touch()
    except OSError as error:
        print(error.errno)
    else:
        print('writable')
"""
        hidden = ['/run', '/var', '/home', '/root', '/srv', '/mnt', '/media', self.repo, self.tmp_fixture]
        writable = self.tmp_fixture / writable.name
        pinned = writable / pinned.name
        readable = self.tmp_fixture / readable.name
        paths = [pinned, readable, *(Path(path) / 'write-probe' for path in hidden)]
        errors = self.inside('/usr/bin/python3', '-c', script, *paths,
                             readable=(readable,), writable=(writable,), pinned=(pinned,))
        self.assertEqual(errors.splitlines(), [str(errno.EROFS)] * len(paths))
