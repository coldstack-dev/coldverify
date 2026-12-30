from contextlib import chdir, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from test_coldverify_cli import ROOT, coldverify, git

with patch.object(sys, 'path', [str(ROOT / 'ci'), *sys.path]):
    import verify_doctor
    import verify_history
    import verify_mcp
    from verify_receipt import SCHEMA_VERSION

CLI = [sys.executable, str(ROOT / 'coldverify')]
TOOL_NAMES = ['verify_doctor', 'verify_receipt', 'verify_proof_card', 'verify_history', 'verify_status', 'verify_diff']
PRIVATE_PATHS = ['/'.join(('', folder, 'somebody', 'private')) for folder in ('home', 'Users')]


def request(method, params=None, identifier=1):
    message = {'jsonrpc': '2.0', 'id': identifier, 'method': method}
    return message if params is None else {**message, 'params': params}


def frames(*messages):
    return b''.join(json.dumps(message).encode() + b'\n' for message in messages)


def snapshot(root):
    found = {}
    for path in (root, *sorted(root.rglob('*'))):
        info = path.lstat()
        content = os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None
        found[str(path.relative_to(root))] = (info.st_mode, info.st_size, info.st_mtime_ns, info.st_ino, content)
    return found


class Fixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / 'fresh'
        self.home.mkdir()
        env = {key: value for key, value in os.environ.items() if not key.startswith(('GIT_', 'XDG_'))}
        env.update(HOME=str(self.home), GIT_CEILING_DIRECTORIES=str(self.root))
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.enterContext(patch.object(sys, 'path', [str(ROOT / 'ci'), *sys.path]))
        self.enterContext(patch.object(sys, 'dont_write_bytecode', True))
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '--quiet', '--initial-branch=main')
        for key, value in {'user.name': 'Fixture', 'user.email': 'fixture@localhost',
                           'core.hooksPath': '/dev/null', 'commit.gpgsign': 'false'}.items():
            git(self.repo, 'config', key, value)
        (self.repo / '.gitignore').write_text('.cold/\n')
        (self.repo / 'test_sample.py').write_text('import unittest\n\n\nclass Sample(unittest.TestCase):\n    pass\n')
        self.head = self.commit()

    def commit(self):
        git(self.repo, 'add', '--all')
        git(self.repo, 'commit', '--quiet', '--allow-empty', '-m', 'snapshot')
        return git(self.repo, 'rev-parse', 'HEAD')

    def receipt(self, **changes):
        return {'schema_version': SCHEMA_VERSION, 'commit': self.head, 'result': 'PASS', 'claim': 'adds a feature',
                'checks': {'claim': ['PASS', 'stated'], 'tests': ['PASS', 'one test ran']}, **changes}

    def publish(self, content):
        run = self.repo / '.cold/verify-runs/run-1/.cold'
        run.mkdir(parents=True)
        (run / 'verify-receipt.json').write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode())
        (self.repo / '.cold/verify-current').symlink_to('verify-runs/run-1')
        (self.repo / '.cold/verify-receipt.json').symlink_to('verify-current/.cold/verify-receipt.json')

    def archive(self, count):
        path = self.repo / '.git' / verify_history.ARCHIVE
        path.parent.mkdir()
        entry = {'schema_version': 1, 'archived_at': '2026-01-01T00:00:00Z', 'tree': None, 'pull_request': None,
                 'result': 'PASS', 'change_type': 'py', 'paths': ['a.py'],
                 'proofs': [{'strategy': 'repro', 'name': PRIVATE_PATHS[0]}] * 7}
        path.write_text('not json\n' + ''.join(json.dumps({**entry, 'commit': str(number)}) + '\n' for number in range(count)))

    def distort_git(self, match, action):
        tools = self.root / 'tools'
        tools.mkdir(exist_ok=True)
        shim = tools / 'git'
        real = shutil.which('git', path=os.environ['PATH'].removeprefix(f'{tools}{os.pathsep}'))
        shim.write_text(f'#!/bin/sh\ncase " $* " in\n*"{match}"*) {action.format(git=real)} ;;\n*) exec {real} "$@" ;;\nesac\n')
        shim.chmod(0o755)
        if not os.environ['PATH'].startswith(str(tools)):
            self.enterContext(patch.dict(os.environ, {'PATH': os.pathsep.join((str(tools), os.environ['PATH']))}))

    def call(self, tool, pinned=None, **arguments):
        response = verify_mcp.respond(frames(request('tools/call', {'name': tool, 'arguments': arguments})), pinned)
        if 'error' in response:
            return response['error']['code']
        result = response['result']
        return json.loads(result['content'][0]['text']), result['isError']

    def doctor(self, path):
        output = {}
        code = verify_doctor.cli([str(path), '--json'], output)
        self.assertEqual(code, output['exit_code'])
        self.assertEqual(output['ok'], code == 0)
        return output


class Doctor(Fixture):
    def test_clean_repository_is_ready_in_json_and_text(self):
        report = self.doctor(self.repo)
        self.assertEqual(set(report), {'schema_version', 'ok', 'exit_code', 'environment', 'repository', 'receipt', 'errors'})
        self.assertEqual((report['schema_version'], report['exit_code'], report['errors']), (1, 0, []))
        self.assertEqual(report['repository'], {
            'valid': True, 'head': self.head, 'working_tree': 'clean', 'verify_recipe': False, 'coldbox_config': False,
            'verification_skill': False, 'runner': 'unittest', 'runner_error': None})
        self.assertEqual(report['receipt']['freshness'], 'missing')
        self.assertEqual(set(report['environment']['tools']), {'pytest', 'go', 'cargo', 'node', 'npm'})
        self.assertEqual(report, self.doctor(self.repo))
        self.assertNotIn(str(self.root), json.dumps(report))
        done = subprocess.run([*CLI, 'doctor', '--json', str(self.repo)], capture_output=True, text=True)
        self.assertEqual((done.returncode, json.loads(done.stdout), done.stderr), (0, report, ''))
        text = io.StringIO()
        with redirect_stdout(text):
            self.assertEqual(coldverify.main(['doctor', str(self.repo)]), 0)
            self.assertEqual(verify_doctor.cli([str(self.repo)]), 0)
        self.assertIn('coldverify doctor: OK', text.getvalue())
        self.assertIn('Receipt: missing', text.getvalue())
        self.assertNotIn(str(self.root), text.getvalue())

    def test_repository_features_are_reported_from_a_subdirectory(self):
        for name in ('.fleet/verify.sh', 'coldbox.toml', '.claude/skills/verify-app/SKILL.md'):
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('')
        with chdir(self.repo / '.fleet'):
            found = verify_doctor.diagnose()['repository']
        self.assertTrue(found['verify_recipe'] and found['coldbox_config'] and found['verification_skill'])
        self.assertEqual(found['working_tree'], 'dirty')

    def test_receipt_is_fresh_then_stale(self):
        self.publish(self.receipt())
        fresh = self.doctor(self.repo)
        self.assertEqual((fresh['exit_code'], fresh['receipt']['freshness'], fresh['receipt']['result']), (0, 'fresh', 'PASS'))
        self.assertEqual(fresh['receipt']['checks']['tests'], {'status': 'PASS', 'reason': 'one test ran', 'truncated': False})
        self.commit()
        stale = self.doctor(self.repo)
        self.assertEqual((stale['exit_code'], stale['receipt']['freshness']), (0, 'stale'))

    def test_corrupt_receipts_exit_one(self):
        receipt = self.repo / '.cold/verify-receipt.json'
        receipt.parent.mkdir()
        cases = {'UTF-8': b'\xff\xfe', 'JSON': b'{"result":', 'not a JSON object': b'[]', 'result': json.dumps(self.receipt(result='OK')).encode(),
                 'checks': json.dumps(self.receipt(checks={'tests': 'PASS'})).encode(),
                 'larger than': b' ' * (verify_doctor.RECEIPT_BYTES + 1)}
        for reason, content in cases.items():
            receipt.write_bytes(content)
            report = self.doctor(self.repo)
            self.assertEqual((report['exit_code'], report['receipt']['freshness']), (1, 'corrupt'), reason)
            self.assertEqual([error['code'] for error in report['errors']], ['corrupt-receipt'])
            self.assertIn(reason, report['errors'][0]['message'])
        receipt.unlink()
        os.mkfifo(receipt)
        self.assertEqual(self.doctor(self.repo)['exit_code'], 1)
        receipt.unlink()
        (self.root / 'outside.json').write_text(json.dumps(self.receipt()))
        receipt.symlink_to(self.root / 'outside.json')
        escaped = self.doctor(self.repo)
        self.assertEqual((escaped['exit_code'], escaped['receipt']['freshness'], escaped['receipt']['result']), (1, 'corrupt', None))

    def test_invalid_targets_and_arguments_exit_two(self):
        plain = self.root / 'plain'
        plain.mkdir()
        for target in (plain, self.root / 'absent', self.repo / '.gitignore', self.repo / '.git'):
            report = self.doctor(target)
            self.assertEqual((report['exit_code'], report['repository'], report['receipt']), (2, None, None))
            self.assertEqual(report['errors'][0]['code'], 'invalid-repository')
            self.assertNotIn(str(self.root), json.dumps(report))
        output = {}
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stopped:
            verify_doctor.cli(['--unknown'], output)
        self.assertEqual((stopped.exception.code, output['ok'], output['exit_code']), (2, False, 2))
        self.assertEqual(output['errors'][0]['code'], 'invalid-arguments')

    def test_missing_prerequisites_exit_one(self):
        with patch.dict(os.environ, {'PATH': str(self.home)}):
            report = self.doctor(self.repo)
        self.assertEqual((report['exit_code'], report['errors'][0]['code']), (1, 'git-unavailable'))
        self.assertFalse(report['environment']['git']['available'])
        with patch.object(sys, 'version_info', (3, 11, 9)), redirect_stdout(io.StringIO()) as text:
            report = self.doctor(self.repo)
            self.assertEqual(coldverify.dispatch(['doctor', str(self.repo)]), 1)
        self.assertEqual((report['exit_code'], report['errors'][0]['code']), (1, 'python-too-old'))
        self.assertIn('NOT READY', text.getvalue())

    def test_repository_code_is_never_executed(self):
        marker = self.root / 'executed'
        tool = self.repo / 'bin/git'
        tool.parent.mkdir()
        tool.write_text(f'#!/bin/sh\ntouch {marker}\n')
        tool.chmod(0o755)
        for name in ('go', 'node', 'npm', 'cargo', 'pytest'):
            shutil.copy(tool, tool.with_name(name))
        (self.repo / 'conftest.py').write_text(f'open({str(marker)!r}, "w")\n')
        self.commit()
        (self.repo / '.gitattributes').write_text('* filter=planted\n')
        git(self.repo, 'config', 'filter.planted.clean', str(tool))
        git(self.repo, 'config', 'filter.planted.process', str(tool))
        git(self.repo, 'config', 'filter.planted.required', 'true')
        git(self.repo, 'config', 'core.fsmonitor', str(tool))
        os.utime(self.repo / 'test_sample.py', (1, 1))
        with patch.dict(os.environ, {'PATH': os.pathsep.join((str(tool.parent), os.environ['PATH']))}), chdir(self.repo):
            report = self.doctor('.')
        self.assertEqual((report['exit_code'], report['repository']['working_tree']), (0, 'dirty'))
        self.assertEqual(report['repository']['runner'], 'pytest')
        self.assertFalse(marker.exists())

    def test_head_must_be_exactly_one_commit(self):
        self.publish(self.receipt())
        diagnostic = '/'.join(('', 'Users', 'synthetic', 'diagnostic'))
        actions = {'second line': f'{{git}} "$@" && echo {diagnostic}', 'invalid UTF-8': "printf '\\377\\376\\n'",
                   'empty': 'exit 0', 'uppercase': f'echo {"A" * 40}', 'crash': 'exit 128'}
        for name, action in actions.items():
            with self.subTest(name):
                self.distort_git('HEAD^{commit}', action)
                report = self.doctor(self.repo)
                self.assertEqual((report['exit_code'], report['repository']['head'], report['receipt']), (2, None, None))
                self.assertEqual([error['code'] for error in report['errors']], ['head-unreadable'])
                done = subprocess.run([*CLI, 'doctor', '--json', str(self.repo)], capture_output=True, text=True)
                self.assertEqual((done.returncode, json.loads(done.stdout), done.stderr), (2, report, ''))
                found = [report, *(self.call(tool, repo=str(self.repo)) for tool in TOOL_NAMES[:3])]
                self.assertTrue(all(failed for _, failed in found[1:]))
                self.assertEqual(found[2][0], {'error': report['errors'][0]['message']})
                for private in ('synthetic', str(self.root), str(ROOT)):
                    self.assertNotIn(private, json.dumps(found) + done.stdout)
                self.assertIn('HEAD: unreadable', verify_doctor.describe(report))

    def test_a_repository_without_commits_is_not_an_error(self):
        empty = self.root / 'empty'
        empty.mkdir()
        git(empty, 'init', '--quiet')
        report = self.doctor(empty)
        self.assertEqual((report['exit_code'], report['repository']['head']), (0, None))
        self.assertEqual(report['receipt']['freshness'], 'missing')
        self.assertIn('HEAD: no commits yet', verify_doctor.describe(report))

    def test_a_broken_head_is_never_mistaken_for_no_commits(self):
        self.publish(self.receipt())
        self.assertEqual(self.call('verify_receipt', repo=str(self.repo))[0]['freshness'], 'fresh')
        ref, loose = 'refs/heads/main', f'objects/{self.head[:2]}/{self.head[2:]}'
        cases = {'missing-object': ([], loose, None), 'packed-ref': (['pack-refs', '--all'], loose, None),
                 'commit-graph': (['commit-graph', 'write', '--reachable'], loose, None),
                 'detached': (['checkout', '--quiet', '--detach'], loose, None), 'corrupt-object': ([], loose, b'junk'),
                 'garbage-ref': ([], ref, b'garbage\n'), 'empty-ref': ([], ref, b''), 'zero-ref': ([], ref, b'0' * 40 + b'\n')}
        for name, (command, path, content) in cases.items():
            with self.subTest(name):
                broken = self.root / name
                shutil.copytree(self.repo, broken, symlinks=True)
                if command:
                    git(broken, *command)
                target = broken / '.git' / path
                target.unlink()
                if content is not None:
                    target.write_bytes(content)
                report = self.doctor(broken)
                self.assertEqual((report['exit_code'], report['repository']['head'], report['receipt']), (2, None, None))
                errors = {error['code']: error['message'] for error in report['errors']}
                self.assertIn('head-unreadable', errors)
                done = subprocess.run([*CLI, 'doctor', '--json', str(broken)], capture_output=True, text=True)
                self.assertEqual((done.returncode, json.loads(done.stdout), done.stderr), (2, report, ''))
                found = [self.call(tool, repo=str(broken)) for tool in ('verify_receipt', 'verify_proof_card')]
                self.assertEqual(found, [({'error': errors['head-unreadable']}, True)] * 2)
                self.assertNotIn(str(self.root), done.stdout + json.dumps(found))

    def test_no_commits_needs_a_branch_that_git_confirms_is_absent(self):
        git(self.repo, 'checkout', '--quiet', '--orphan', 'topic')
        git(self.repo, 'branch', 'topic/child', self.head)
        report = self.doctor(self.repo)
        self.assertEqual((report['exit_code'], report['repository']['head'], report['errors']), (0, None, []))
        receipt, failed = self.call('verify_receipt', repo=str(self.repo))
        self.assertEqual((receipt['head'], receipt['freshness'], failed), (None, 'missing', False))
        outputs = ("printf '\\377\\376\\n'", "printf 'refs/heads/a\\000b\\n'", "printf 'refs/heads/a\\nrefs/heads/b\\n'",
                   'echo', 'exit 0', 'exit 128')
        for match in ('symbolic-ref', 'show-ref'):
            for output in outputs:
                with self.subTest(match=match, output=output):
                    self.distort_git(match, output)
                    report = self.doctor(self.repo)
                    self.assertEqual((report['exit_code'], report['receipt']), (2, None))
                    self.assertEqual([error['code'] for error in report['errors']], ['head-unreadable'])
                    self.assertTrue(self.call('verify_receipt', repo=str(self.repo))[1])

    def test_invalid_output_from_any_git_command_or_tool_is_contained(self):
        self.publish(self.receipt())
        for name in ('pytest', 'go', 'cargo', 'node', 'npm'):
            tool = self.root / 'tools' / name
            tool.parent.mkdir(exist_ok=True)
            tool.write_text("#!/bin/sh\nprintf '\\377\\376\\n'\n")
            tool.chmod(0o755)
        expected = {'--version': 1, '--show-toplevel': 2, 'HEAD^{commit}': 2, '--get-regexp': None, ' status ': 0, 'ls-files': 0,
                    '--git-common-dir': 0, ' ': 1}
        for output in ("printf '\\377\\376\\n'", "printf '/a\\000b\\n'", 'echo'):
            for match, code in expected.items():
                with self.subTest(match=match, output=output):
                    self.distort_git(match, output)
                    report = self.doctor(self.repo)
                    if code is not None:
                        self.assertEqual(report['exit_code'], code)
                    self.assertTrue(all(tool['version'] is None for tool in report['environment']['tools'].values()))
                    done = subprocess.run([*CLI, 'doctor', '--json', str(self.repo)], capture_output=True, text=True)
                    self.assertEqual((json.loads(done.stdout), done.stderr), (report, ''))
                    history = self.call('verify_history', repo=str(self.repo))
                    self.assertNotEqual(history, -32603)
                    if match == '--git-common-dir':
                        self.assertTrue(history[1])
                    for private in (str(self.root), str(ROOT)):
                        self.assertNotIn(private, done.stdout + json.dumps(history))

    def test_home_paths_are_redacted(self):
        reason = ' '.join((*PRIVATE_PATHS, str(self.home / 'file')))
        self.publish(self.receipt(claim=reason, checks={'claim': ['PASS', reason], 'tests': ['FAIL', 'word ' * 1000]}))
        report = self.doctor(self.repo)
        card, failed = self.call('verify_proof_card', repo=str(self.repo))
        self.assertFalse(failed)
        self.assertTrue(report['receipt']['checks']['tests']['truncated'])
        for text in (json.dumps(report), json.dumps(card)):
            self.assertNotIn('somebody', text)
            self.assertNotIn(str(self.home), text)


class Mcp(Fixture):
    def serve(self, *messages, options=(), env=None):
        data = b''.join(message if isinstance(message, bytes) else frames(message) for message in messages)
        done = subprocess.run([*CLI, 'mcp', *options], input=data, capture_output=True, env=env, cwd=self.repo, timeout=120)
        self.assertEqual((done.returncode, done.stderr), (0, b''))
        return [json.loads(line) for line in done.stdout.splitlines()]

    def test_lifecycle_lists_only_the_read_only_tools(self):
        messages = [request('initialize', {'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {}}),
                    {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
                    request('ping', identifier='two'), request('tools/list', identifier=3)]
        sink = io.BytesIO()
        verify_mcp.serve(io.BytesIO(frames(*messages)), sink)
        started, pinged, listed = [json.loads(line) for line in sink.getvalue().splitlines()]
        self.assertEqual(started['result']['protocolVersion'], '2025-06-18')
        self.assertEqual(started['result']['serverInfo']['name'], 'coldverify')
        self.assertEqual(pinged, {'jsonrpc': '2.0', 'id': 'two', 'result': {}})
        self.assertEqual([tool['name'] for tool in listed['result']['tools']], TOOL_NAMES)
        for tool in listed['result']['tools']:
            self.assertIs(tool['inputSchema']['additionalProperties'], False)
            self.assertIs(tool['annotations']['readOnlyHint'], True)
        self.assertEqual(self.serve(*messages), [started, pinged, listed])

    def test_all_four_tools_return_their_data(self):
        self.publish(self.receipt())
        self.archive(25)
        repo = str(self.repo)
        health, failed = self.call('verify_doctor', repo=repo)
        self.assertEqual((health['ok'], failed), (True, False))
        receipt, failed = self.call('verify_receipt', repo=repo)
        self.assertEqual((receipt['freshness'], receipt['result'], failed), ('fresh', 'PASS', False))
        card, failed = self.call('verify_proof_card', repo=repo, receipt_path='.cold/verify-receipt.json')
        self.assertTrue(card['markdown'].startswith('## Coldverify receipt: PASS'))
        self.assertEqual((card['freshness'], card['truncated'], failed), ('fresh', False, False))
        history, failed = self.call('verify_history', repo=repo)
        self.assertEqual({key: history[key] for key in ('total', 'returned', 'truncated', 'unreadable')},
                         {'total': 25, 'returned': 20, 'truncated': True, 'unreadable': 1})
        self.assertEqual((history['entries'][0]['commit'], history['entries'][0]['proof_count']), ('24', 7))
        self.assertEqual(len(history['entries'][0]['proofs']), verify_mcp.MAX_PROOFS)
        self.assertNotIn('somebody', json.dumps(history))
        self.assertFalse(self.call('verify_history', repo=repo, limit=100)[0]['truncated'])

    def test_missing_and_corrupt_receipts_are_reported_cleanly(self):
        repo = str(self.repo)
        missing, failed = self.call('verify_receipt', repo=repo)
        self.assertEqual((missing['freshness'], failed), ('missing', False))
        self.assertTrue(self.call('verify_proof_card', repo=repo)[1])
        self.assertEqual(self.call('verify_history', repo=repo)[0]['total'], 0)
        for content in (b'\xff', json.dumps(self.receipt(repro={'tests': [{}]})).encode()):
            (self.repo / 'bad.json').write_bytes(content)
            card, failed = self.call('verify_proof_card', repo=repo, receipt_path='bad.json')
            self.assertTrue(failed)
            self.assertIn('corrupt', card['error'])
        (self.repo / 'bad.json').write_bytes(b'\xff')
        corrupt, failed = self.call('verify_receipt', repo=repo, receipt_path='bad.json')
        self.assertEqual((corrupt['freshness'], failed), ('corrupt', True))

    def test_invalid_arguments_are_rejected(self):
        repo = str(self.repo)
        for tool in TOOL_NAMES:
            for arguments in ({'extra': 1}, {'repo': True}, {'repo': 1}, {'repo': ''}, {'repo': None}):
                self.assertEqual(self.call(tool, **arguments), -32602, (tool, arguments))
        for limit in (True, False, 0, -1, 101, 1.0, '5', None):
            self.assertEqual(self.call('verify_history', repo=repo, limit=limit), -32602, limit)
        self.assertEqual(self.call('init', repo=repo), -32602)
        for tool in TOOL_NAMES:
            for target in (self.root / 'absent', self.repo / '.gitignore'):
                self.assertEqual(self.call(tool, repo=str(target)), -32602, (tool, target))
            self.assertTrue(self.call(tool, repo=str(self.root))[1], tool)
        for params in ([], {'name': 'verify_doctor', 'arguments': []}, {'name': 'verify_doctor', 'extra': 1}, {'name': ['x']}):
            self.assertEqual(verify_mcp.respond(frames(request('tools/call', params)))['error']['code'], -32602, params)

    def test_paths_cannot_escape_the_repository(self):
        outside = self.root / 'outside'
        outside.mkdir()
        (outside / 'receipt.json').write_text(json.dumps(self.receipt()))
        (self.repo / 'file.json').symlink_to(outside / 'receipt.json')
        (self.repo / 'folder').symlink_to(outside)
        for tool in ('verify_receipt', 'verify_proof_card'):
            for path in ('../outside/receipt.json', str(outside / 'receipt.json'), 'file.json', 'folder/receipt.json',
                         'a/../../outside/receipt.json', 'nul\0', '\ud800', '', True, 1):
                self.assertEqual(self.call(tool, repo=str(self.repo), receipt_path=path), -32602, (tool, path))
        archive = self.repo / '.git/coldverify'
        archive.symlink_to(outside)
        self.assertEqual(self.call('verify_history', repo=str(self.repo)), -32602)

    def test_pinned_server_rejects_other_repositories(self):
        other = self.root / 'other'
        other.mkdir()
        git(other, 'init', '--quiet')
        for tool in TOOL_NAMES:
            for target in (other, self.root, self.root / 'absent', self.repo / '.git'):
                self.assertEqual(self.call(tool, pinned=self.repo, repo=str(target)), -32602, (tool, target))
        for arguments in ({}, {'repo': str(self.repo)}):
            self.assertEqual(self.call('verify_receipt', pinned=self.repo, **arguments)[0]['head'], self.head)
        call = {'name': 'verify_doctor', 'arguments': {'repo': str(other)}}
        refused, allowed = self.serve(request('tools/call', call), request('tools/call', {'name': 'verify_doctor'}, 2),
                                      options=('--repo', str(self.repo)))
        self.assertEqual(refused['error']['code'], -32602)
        self.assertFalse(allowed['result']['isError'])
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stopped:
            verify_mcp.cli(['--repo', str(self.root / 'absent')])
        self.assertEqual(stopped.exception.code, 2)

    def test_bad_frames_get_errors_and_the_server_keeps_running(self):
        oversized = b'"' + b'x' * (3 * verify_mcp.FRAME_BYTES) + b'"\n'
        messages = [oversized, b'{\n', b'\xff\n', b'[' * 20000 + b'\n', b'[]\n', b'{}\n', b'\n',
                    request('ping', identifier=True), request('missing'), request('ping', identifier=9)]
        codes = [-32600, -32700, -32700, -32700, -32600, -32600, -32600, -32601]
        data = b''.join(message if isinstance(message, bytes) else frames(message) for message in messages)
        sink = io.BytesIO()
        verify_mcp.serve(io.BytesIO(data), sink)
        responses = [json.loads(line) for line in sink.getvalue().splitlines()]
        self.assertEqual([response['error']['code'] for response in responses[:-1]], codes)
        self.assertEqual(responses[-1], {'jsonrpc': '2.0', 'id': 9, 'result': {}})
        self.assertEqual(self.serve(*messages), responses)

    def test_no_tool_writes_anything(self):
        temporary = self.root / 'temporary'
        temporary.mkdir()
        env = {**os.environ, 'TMPDIR': str(temporary)}
        calls = [request('tools/call', {'name': name}, number) for number, name in enumerate(TOOL_NAMES)]
        for published in (False, True):
            if published:
                self.publish(self.receipt())
            os.utime(self.repo / 'test_sample.py', (1, 1))
            before = snapshot(self.root)
            responses = self.serve(*calls, env=env)
            self.assertEqual([response['id'] for response in responses], [0, 1, 2, 3, 4, 5])
            self.assertTrue(all('result' in response for response in responses))
            for name in TOOL_NAMES:
                self.call(name, repo=str(self.repo))
            subprocess.run([*CLI, 'doctor', '--json', str(self.repo)], capture_output=True, check=True, env=env)
            self.assertEqual(snapshot(self.root), before)
            self.assertEqual((self.repo / '.cold').exists(), published)
            self.assertEqual(list(self.home.iterdir()), [])

    def test_the_npm_version_probe_leaves_no_node_compile_cache(self):
        temporary, npm = self.root / 'temporary', self.root / 'tools/npm'
        temporary.mkdir()
        npm.parent.mkdir()
        npm.write_text('#!/bin/sh\n[ -n "$NODE_DISABLE_COMPILE_CACHE" ] || '
                       'mkdir -p "${NODE_COMPILE_CACHE:-$TMPDIR/node-compile-cache}"\necho 11.19.0\n')
        npm.chmod(0o755)
        env = {key: value for key, value in os.environ.items() if key != 'NODE_DISABLE_COMPILE_CACHE'}
        env.update(TMPDIR=str(temporary), PATH=os.pathsep.join((str(npm.parent), env['PATH'])))
        for cache in ('', str(self.root / 'cache')):
            with self.subTest(cache=cache):
                env['NODE_COMPILE_CACHE'] = cache
                before = snapshot(self.root)
                with patch.dict(os.environ, env, clear=True):
                    probed = verify_doctor.Programs(self.repo).probe('npm', '--version')
                self.assertEqual(probed['version'], '11.19.0')
                self.assertEqual(sorted(snapshot(self.root)), sorted(before))
                done = subprocess.run([*CLI, 'doctor', '--json', str(self.repo)], capture_output=True, check=True, env=env)
                self.assertEqual(json.loads(done.stdout)['environment']['tools']['npm']['version'], '11.19.0')
                self.assertEqual(sorted(snapshot(self.root)), sorted(before))
                response, = self.serve(request('tools/call', {'name': 'verify_doctor'}), env=env)
                report = json.loads(response['result']['content'][0]['text'])
                self.assertEqual(report['environment']['tools']['npm']['version'], '11.19.0')
                self.assertEqual(sorted(snapshot(self.root)), sorted(before))

    def test_invalid_git_output_does_not_stop_the_server(self):
        self.publish(self.receipt())
        self.distort_git('HEAD^{commit}', "printf '\\377\\376\\n'")
        messages = [request('tools/call', {'name': name}, name) for name in ('verify_doctor', 'verify_receipt')]
        responses = self.serve(*messages, request('ping', identifier='last'))
        self.assertEqual([response['id'] for response in responses], ['verify_doctor', 'verify_receipt', 'last'])
        self.assertTrue(all(response['result']['isError'] for response in responses[:2]))
        self.assertEqual(responses[2]['result'], {})
        self.assertNotIn(str(self.root), json.dumps(responses))
        self.assertNotIn(str(ROOT), json.dumps(responses))
        self.assertTrue(self.call('verify_receipt', repo=str(self.repo))[1])

    def test_a_failed_worktree_probe_is_a_tool_error(self):
        self.publish(self.receipt())
        private = '/'.join(('', 'Users', 'synthetic', 'diagnostic'))
        actions = {'crash': f'echo {private}; echo {private} >&2; exit 128', 'invalid UTF-8': "printf '\\377\\376\\n'",
                   'NUL': "printf '/a\\000b\\n'", 'empty': 'exit 0', 'blank': 'echo', 'other folder': f'echo {self.home}'}
        messages = [request('tools/call', {'name': name}, name) for name in TOOL_NAMES]
        expected = [({'error': 'REPO is not a readable Git worktree'}, True)] * 3
        for name, action in actions.items():
            with self.subTest(name):
                self.distort_git('--show-toplevel', action)
                responses = self.serve(*messages, request('ping', identifier='last'), options=('--repo', str(self.repo)))
                self.assertEqual([response['id'] for response in responses], [*TOOL_NAMES, 'last'])
                self.assertTrue(all(response['result']['isError'] for response in responses[:-1]))
                self.assertEqual(responses[-1]['result'], {})
                for hidden in ('synthetic', str(self.root), str(ROOT)):
                    self.assertNotIn(hidden, json.dumps(responses))
                for options in ({'pinned': self.repo}, {'pinned': self.repo, 'repo': str(self.repo)}, {'repo': str(self.repo)}):
                    self.assertEqual([self.call(tool, **options) for tool in TOOL_NAMES[1:4]], expected)
                self.assertEqual(self.call('verify_receipt', pinned=self.repo, repo=str(self.home)), -32602)
        self.distort_git('--show-toplevel', 'exec sleep 60')
        with patch.object(verify_doctor, 'GIT_TIMEOUT', 0.5):
            self.assertEqual([self.call(tool, pinned=self.repo) for tool in TOOL_NAMES[1:4]], expected)

    def test_subprocesses_never_read_the_servers_input(self):
        tools = self.root / 'tools'
        tools.mkdir()
        started, consumed = self.root / 'started', self.root / 'consumed'
        shim = tools / 'git'
        shim.write_text(f'#!/bin/sh\necho started >> {started}\ncat >> {consumed}\nexec {shutil.which("git")} "$@"\n')
        shim.chmod(0o755)
        self.enterContext(patch.dict(os.environ, {'PATH': os.pathsep.join((str(tools), os.environ['PATH']))}))
        calls = [request('tools/call', {'name': name}, number) for number, name in enumerate(TOOL_NAMES)]
        with subprocess.Popen([*CLI, 'mcp'], cwd=self.repo, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as server:
            self.addCleanup(server.kill)
            server.stdin.write(frames(*calls))
            server.stdin.flush()
            deadline = time.monotonic() + 60
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            output, errors = server.communicate(frames(request('ping', identifier='last')), timeout=120)
        responses = [json.loads(line) for line in output.splitlines()]
        self.assertEqual([response['id'] for response in responses], [0, 1, 2, 3, 4, 5, 'last'])
        self.assertEqual((server.returncode, errors, consumed.read_bytes()), (0, b'', b''))
        self.assertTrue(self.call('verify_doctor', repo=str(self.repo))[0]['ok'])

    def test_closed_stdout_exits_zero_without_a_traceback(self):
        class Closed(io.BytesIO):
            def flush(self):
                raise BrokenPipeError

        with self.assertRaises(BrokenPipeError):
            verify_mcp.serve(io.BytesIO(frames(request('ping'))), Closed())
        for message in (request('ping'), request('tools/list')):
            reader, writer = os.pipe()
            os.close(reader)
            try:
                done = subprocess.run([*CLI, 'mcp'], input=frames(message), stdout=writer, stderr=subprocess.PIPE, timeout=60)
            finally:
                os.close(writer)
            self.assertEqual((done.returncode, done.stderr), (0, b''))


if __name__ == '__main__':
    unittest.main()
