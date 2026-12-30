from bisect import bisect_left
from contextlib import chdir
import json
import os
import subprocess
import unittest
from unittest.mock import patch

from test_doctor_and_mcp import CLI, Fixture, PRIVATE_PATHS, frames, request, snapshot, verify_history, verify_mcp

SECTIONS = {'schema_version', 'ok', 'exit_code', 'source', 'verdict', 'regressed', 'summary', 'metadata', 'regressions',
            'entries', 'truncated', 'errors'}
ELSEWHERE = '/'.join(('', 'srv', 'private', 'project'))
SYNTHETIC = '/'.join(('', 'synthetic', 'host', 'path'))
SPACED = '/'.join(('', 'srv', 'synthetic', 'Private Project', 'receipt.json'))
TOKEN, PASSWORD = '--tok' + 'en=', '--pass' + 'word='
LOGIN = '://'.join(('https', 'user' + ':' + 'real_secret'))
WINDOWS = '\\'.join(('', 'Users', 'alice', 'secret'))
INVALID_REQUEST = -32600
INVALID_PARAMS = -32602
RESPONSE_BYTES = 60_000
MAX_ID_BYTES = 1000


def step(name='unit', status='pass', duration=100, command='run unit'):
    return {'step': name, 'command': command, 'status': status, 'duration_ms': duration}


def replay(name='test_a.py::A.test', **fields):
    return {'name': name, 'base_exit': 1, 'head_exit': 0, **fields}


class DiffFixture(Fixture):
    def save(self, name, **changes):
        path = self.repo / name
        path.write_text(json.dumps(self.receipt(**changes)))
        return str(path)

    def run_diff(self, *argv):
        done = subprocess.run([*CLI, 'diff', '--json', *argv], capture_output=True, text=True, timeout=60)
        output, code = json.loads(done.stdout), done.returncode
        self.assertEqual(output['exit_code'], code)
        self.assertEqual(set(output), SECTIONS)
        self.assertEqual((output['schema_version'], output['ok']), (1, code == 0))
        self.assertNotIn(str(self.root), done.stdout + done.stderr)
        return output

    def compare(self, base, head, *argv):
        return self.run_diff(self.save('base.json', **base), self.save('head.json', **head), *argv)

    def changes(self, report):
        return {(found['kind'], found['name'], found['number']): found['change'] for found in report['entries']}

    def record(self, *entries):
        path = self.repo / '.git' / verify_history.ARCHIVE
        path.parent.mkdir(exist_ok=True)
        entry = {'schema_version': 1, 'archived_at': '2026-01-01T00:00:00Z', 'commit': 'a', 'tree': None, 'pull_request': None,
                 'result': 'PASS', 'change_type': 'py', 'paths': ['a.py'], 'proofs': []}
        path.write_text(''.join('\n' + (found if isinstance(found, str) else json.dumps({**entry, **found})) + '\n'
                                for found in entries))
        return path


class Receipts(DiffFixture):
    def test_verdict_transitions(self):
        for base, head, change in (('PASS', 'FAIL', 'regressed'), ('PASS', 'INCOMPLETE', 'regressed'),
                                   ('INCOMPLETE', 'FAIL', 'regressed'), ('FAIL', 'PASS', 'improved'),
                                   ('INCOMPLETE', 'PASS', 'improved'), ('FAIL', 'INCOMPLETE', 'changed'),
                                   ('PASS', 'PASS', 'unchanged'), ('FAIL', 'FAIL', 'unchanged')):
            with self.subTest(base=base, head=head):
                report = self.compare({'result': base}, {'result': head})
                self.assertEqual(report['verdict'], {'base': base, 'head': head, 'change': change})
                self.assertIs(report['regressed'], change == 'regressed')
                self.assertEqual(report['regressions'], [
                    {'kind': 'verdict', 'name': 'result', 'number': 1, 'base': base, 'head': head}] if report['regressed'] else [])
                self.assertEqual(report['summary']['regressions'], len(report['regressions']))

    def test_added_removed_and_changed_checks_are_sorted_and_counted(self):
        base = {'better': ['FAIL', ''], 'gone': ['PASS', ''], 'same': ['PASS', ''], 'softer': ['FAIL', ''], 'worse': ['PASS', '']}
        head = {'worse': ['INCOMPLETE', ''], 'softer': ['INCOMPLETE', ''], 'same': ['PASS', 'new reason'], 'new_pass': ['PASS', ''],
                'new_open': ['INCOMPLETE', ''], 'new_fail': ['FAIL', ''], 'better': ['PASS', '']}
        report = self.compare({'checks': base}, {'checks': head})
        self.assertEqual({name: change for (_, name, _), change in self.changes(report).items()}, {
            'better': 'improved', 'gone': 'removed', 'new_fail': 'added', 'new_open': 'added', 'new_pass': 'added',
            'same': 'unchanged', 'softer': 'changed', 'worse': 'regressed'})
        names = [found['name'] for found in report['entries']]
        self.assertEqual(names, sorted(names))
        self.assertEqual(report['regressions'], [
            {'kind': 'check', 'name': 'new_fail', 'number': 1, 'base': None, 'head': 'FAIL'},
            {'kind': 'check', 'name': 'worse', 'number': 1, 'base': 'PASS', 'head': 'INCOMPLETE'}])
        self.assertEqual(report['summary'], {'total': 8, 'regressions': 2, 'added': 3, 'removed': 1, 'regressed': 1,
                                             'improved': 1, 'changed': 1, 'unchanged': 1, 'command_changed': 0})
        self.assertEqual(report, self.compare({'checks': dict(reversed(base.items()))}, {'checks': dict(reversed(head.items()))}))

    def test_steps_report_status_command_and_duration_changes(self):
        base = [step(), step('unit', duration=10), step('lint'), step('build', 'fail'), step('cached')]
        head = [step(duration=350, command='run unit --all'), step('unit', 'fail', 4), step('lint', 'skip', 0),
                step('build'), step('cached', duration=100)]
        del head[-1]['duration_ms']
        report = self.compare({'run': {'steps': base}}, {'run': {'steps': head}})
        found = {(row['name'], row['number']): (row['change'], row['command_changed'], row['duration_delta_ms'])
                 for row in report['entries'] if row['kind'] == 'step'}
        self.assertEqual(found, {('unit', 1): ('unchanged', True, 250), ('unit', 2): ('regressed', False, -6),
                                 ('lint', 1): ('changed', False, -100), ('build', 1): ('improved', False, 0),
                                 ('cached', 1): ('unchanged', False, None)})
        self.assertEqual([(row['name'], row['number']) for row in report['regressions']], [('unit', 2)])
        self.assertEqual(report['summary']['command_changed'], 1)

    def test_repro_tests_and_flows_report_lost_proof(self):
        base = {'repro': {'result': 'PASS', 'base': '1' * 40, 'claim_type': 'bugfix',
                          'tests': [replay('a'), replay('b'), replay('c', kind='missing-on-base')]},
                'flows': {'flows': [{'name': 'a', 'kind': 'proof'}]}}
        head = {'repro': {'result': 'INCOMPLETE', 'base': '2' * 40, 'claim_type': 'feature',
                          'tests': [replay('a', base_exit=0), replay('b', kind='regression'), replay('c', kind='proof')]},
                'flows': {'flows': [{'name': 'a', 'kind': 'acceptance'}]}}
        report = self.compare(base, head)
        self.assertEqual({key[:2]: change for key, change in self.changes(report).items() if key[0] != 'check'}, {
            ('repro', 'result'): 'regressed', ('test', 'a'): 'regressed', ('test', 'b'): 'regressed',
            ('test', 'c'): 'changed', ('flow', 'a'): 'changed'})
        self.assertEqual([(row['kind'], row['name'], row['base'], row['head']) for row in report['regressions']], [
            ('repro', 'result', 'PASS', 'INCOMPLETE'), ('test', 'a', 'proof', 'unproven'), ('test', 'b', 'proof', 'regression')])
        self.assertEqual(report['metadata']['repro_base'], {'base': '1' * 40, 'head': '2' * 40, 'changed': True})
        self.assertEqual(report['metadata']['claim_type'], {'base': 'bugfix', 'head': 'feature', 'changed': True})

    def test_metadata_shows_commit_tree_and_environment_changes(self):
        shared = {'recipe': 'r', 'tree': None}
        report = self.compare({'commit': 'a' * 40, 'tree': 'b' * 40, 'fingerprint': {**shared, 'environment': 'x'}},
                              {'commit': 'c' * 40, 'tree': 'd' * 40, 'fingerprint': {**shared, 'environment': 'y'}, 'deployed': 'u'})
        self.assertEqual({name for name, value in report['metadata'].items() if value['changed']},
                         {'commit', 'tree', 'environment', 'deployed'})
        self.assertEqual(report['metadata']['commit'], {'base': 'a' * 40, 'head': 'c' * 40, 'changed': True})
        self.assertEqual(report['metadata']['deployed'], {'base': False, 'head': True, 'changed': True})
        self.assertFalse(report['regressed'])

    def test_exit_codes_follow_fail_on_regression(self):
        worse = ({'result': 'PASS'}, {'result': 'FAIL'})
        self.assertEqual(self.compare(*worse)['exit_code'], 0)
        report = self.compare(*worse, '--fail-on-regression')
        self.assertEqual((report['exit_code'], report['errors']),
                         (1, [{'code': 'regression', 'message': 'the head run regressed'}]))
        self.assertEqual(self.compare(*reversed(worse), '--fail-on-regression')['exit_code'], 0)
        self.assertEqual(self.run_diff('--fail-on-regression', str(self.repo / 'missing'), 'missing')['exit_code'], 2)

    def test_text_output_is_a_table_without_control_characters(self):
        base = self.save('base.json', run={'steps': [step('unit\x1b[31m\nfake', duration=100), step('quiet')]})
        head = self.save('head.json', result='FAIL', run={'steps': [step('unit\x1b[31m\nfake', 'fail', 350), step('quiet')]})
        done = subprocess.run([*CLI, 'diff', base, head], capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stderr), (0, ''))
        self.assertIn('Verdict: PASS -> FAIL (regressed)\n', done.stdout)
        self.assertRegex(done.stdout, r'(?m)^CHANGE +KIND +BASE +HEAD +TIME +NAME$')
        self.assertRegex(done.stdout, r'(?m)^regressed +step +pass +fail +\+250 ms +unit\?\[31m\?fake$')
        self.assertTrue(done.stdout.endswith('Regressed: yes\n'))
        self.assertNotIn('quiet', done.stdout)
        self.assertNotIn('\x1b', done.stdout)

    def test_invalid_arguments_exit_two(self):
        receipt = self.save('base.json')
        for argv in ([receipt], [receipt] * 3, [receipt, receipt, '--repo', '.'], ['--unknown'], ['--fail-on']):
            with self.subTest(argv=argv):
                report = self.run_diff(*argv)
                self.assertEqual((report['exit_code'], report['errors'][0]['code'], report['regressed']),
                                 (2, 'invalid-arguments', None))

    def test_rejected_arguments_do_not_echo_host_paths(self):
        for argument in (f'--unknown={SYNTHETIC}', f'-I{SYNTHETIC}', f'--json={SYNTHETIC}', f'--unknown={SYNTHETIC} with spaces',
                         f'--unknown={WINDOWS}', f'--unknown=C:{WINDOWS}', '--unknown=~alice/secret',
                         f'--unknown=file://{SYNTHETIC}'):
            for flags in ([], ['--json']):
                with self.subTest(argument=argument, flags=flags):
                    done = subprocess.run([*CLI, 'diff', *flags, argument], capture_output=True, text=True, timeout=60)
                    self.assertEqual(done.returncode, 2)
                    self.assertIn('coldverify diff: error: ', done.stderr)
                    for private in ('synthetic', 'spaces', 'alice', 'secret'):
                        self.assertNotIn(private, done.stdout + done.stderr)

    def test_rejected_arguments_hide_paths_given_as_secrets(self):
        secret = 'ghp_' + '1234567890abcdef' * 2
        for value in (f'{TOKEN}{SPACED}', f'{PASSWORD}C:{WINDOWS} Project/receipt.json', f'{TOKEN}{secret} {SPACED}'):
            for argv, echoed in (([f'--json={value}'], True), ([f'--fail-on-regression={value}'], True),
                                 (['--json', f'--fail-on-regression={value}'], True), ([value], False),
                                 (['--json', value], False), (['--json', f'--unknown={value}'], False)):
                with self.subTest(argv=argv):
                    done = subprocess.run([*CLI, 'diff', *argv], capture_output=True, text=True, timeout=60)
                    self.assertEqual(done.returncode, 2)
                    self.assertEqual('[REDACTED][path]' in done.stderr, echoed)
                    for private in ('synthetic', 'Project', 'receipt.json', 'alice', secret):
                        self.assertNotIn(private, done.stdout + done.stderr)

    def test_rejected_arguments_hide_secrets_with_escaped_characters(self):
        for middle in ('\\', '\'"', '\n', '\t', '\x1b', '\udcff'):
            secret = f'secret_head{middle}secret_tail'
            for option in ('--json=', '--fail-on-regression=', '-h'):
                with self.subTest(middle=middle, option=option), patch.dict(os.environ, {'SYNTHETIC_TOKEN': secret}):
                    done = subprocess.run([*CLI, 'diff', f'{option}{secret}'], capture_output=True, text=True, timeout=60)
                    if option != '-h':
                        self.assertEqual(done.returncode, 2)
                        self.assertIn("ignored explicit argument '[REDACTED]'", done.stderr)
                    for private in ('secret_head', 'secret_tail', 'Traceback'):
                        self.assertNotIn(private, done.stdout + done.stderr)

    def test_unsafe_and_malformed_receipts_exit_two(self):
        good = self.save('good.json')
        text = json.dumps(self.receipt())
        contents = {'empty': '', 'malformed': '{', 'array': '[]', 'deep': '[' * 100_000, 'NaN': text[:-1] + ', "x": NaN}',
                    'Infinity': text[:-1] + ', "x": -Infinity}', 'overflow': text[:-1] + ', "x": 1e999}',
                    'duplicate': text[:-1] + ', "result": "PASS"}', 'nested duplicate': text[:-1] + ', "x": {"a": 1, "a": 2}}',
                    'oversized': text + ' ' * (4 * 1024 * 1024), 'surrogate': b'\xff'}
        for name, value in {'run': [], 'repro': {'result': 'pass'}, 'flows': {'flows': [{'name': 'a', 'kind': []}]},
                            'fingerprint': {'recipe': 1}, 'tree': {}, 'deployed': True}.items():
            contents[f'bad {name}'] = json.dumps(self.receipt(**{name: value}))
        for name, change in {'bool duration': {'duration_ms': True}, 'huge duration': {'duration_ms': 10 ** 400},
                             'float duration': {'duration_ms': 1.5}, 'list status': {'status': []}, 'no name': {'step': ''}}.items():
            contents[name] = json.dumps(self.receipt(run={'steps': [{**step(), **change}]}))
        path = self.repo / 'bad.json'
        for name, content in contents.items():
            path.write_bytes(content if isinstance(content, bytes) else content.encode())
            for side, pair in (('base', (str(path), good)), ('head', (good, str(path)))):
                with self.subTest(name=name, side=side):
                    report = self.run_diff(*pair)
                    self.assertEqual((report['exit_code'], report['errors'][0]['code']), (2, 'unreadable-receipt'))
                    self.assertTrue(report['errors'][0]['message'].startswith(f'{side} receipt: '))

    def test_fifos_folders_and_missing_files_exit_two_without_hanging(self):
        good = self.save('good.json')
        os.mkfifo(self.repo / 'fifo')
        (self.repo / 'folder').mkdir()
        for name in ('fifo', 'folder', 'missing', 'missing/receipt.json', 'good.json/receipt.json'):
            with self.subTest(name=name):
                report = self.run_diff(good, str(self.repo / name))
                self.assertEqual((report['exit_code'], report['errors'][0]['code']), (2, 'unreadable-receipt'))

    def test_links_must_stay_inside_their_folder(self):
        good = self.save('good.json')
        outside = self.root / 'outside.json'
        outside.write_text(json.dumps(self.receipt()))
        (self.repo / 'escape').symlink_to(outside)
        (self.repo / 'loop').symlink_to('loop')
        for name in ('escape', 'loop', '..'):
            with self.subTest(name=name):
                report = self.run_diff(good, os.path.join(self.repo, name))
                self.assertEqual(report['exit_code'], 2)
                self.assertIsNone(report['verdict'])
        self.assertEqual(self.run_diff(good, str(self.repo / 'escape'))['errors'][0]['code'], 'unsafe-path')
        self.publish(self.receipt(result='FAIL'))
        report = self.run_diff(good, str(self.repo / '.cold/verify-receipt.json'))
        self.assertEqual((report['exit_code'], report['verdict']['head']), (0, 'FAIL'))


class History(DiffFixture):
    def test_the_two_newest_runs_are_compared(self):
        proofs = [{'strategy': 'repro', 'name': 'a'}, {'strategy': 'flow', 'name': 'a'}]
        self.record('not json', {'commit': 'old', 'result': 'INCOMPLETE'}, {'commit': 'base', 'proofs': proofs * 2},
                    {'commit': 'head', 'result': 'FAIL', 'proofs': [{'strategy': 'invariant', 'name': 'a'}]})
        report = self.run_diff('--repo', str(self.repo))
        self.assertEqual((report['source'], report['verdict']),
                         ('history', {'base': 'PASS', 'head': 'FAIL', 'change': 'regressed'}))
        self.assertEqual(report['metadata']['commit'], {'base': 'base', 'head': 'head', 'changed': True})
        self.assertEqual(self.changes(report), {('flow', 'a', 1): 'removed', ('test', 'a', 1): 'changed'})
        self.assertEqual([row['kind'] for row in report['regressions']], ['verdict'])
        with chdir(self.repo):
            self.assertEqual([self.run_diff(), self.run_diff('--repo')], [report, report])
        self.assertEqual(self.run_diff('--repo', str(self.repo), '--fail-on-regression')['exit_code'], 1)

    def test_fewer_than_two_runs_exits_two_and_says_what_to_do(self):
        for entries in (None, [], [{}], ['not json', {}], [{}, '{"schema_version": 1}']):
            with self.subTest(entries=entries):
                if entries is not None:
                    self.record(*entries)
                report = self.run_diff('--repo', str(self.repo))
                self.assertEqual((report['exit_code'], report['errors'][0]['code']), (2, 'not-enough-history'))
                self.assertIn('run coldverify --ci', report['errors'][0]['message'])

    def test_an_unreadable_newest_run_is_not_replaced_by_an_older_one(self):
        for entries in ([{}, {}, 'not json'], [{}, {}, 'not json', {}]):
            with self.subTest(entries=entries):
                self.record(*entries)
                report = self.run_diff('--repo', str(self.repo))
                self.assertEqual((report['exit_code'], report['errors'][0]['code']), (2, 'unreadable-history'))

    def test_unsafe_history_and_repositories_exit_two_without_hanging(self):
        path = self.record({}, {})
        path.write_bytes(b' ' * (verify_history.ARCHIVE_BYTES + 1))
        self.assertEqual(self.run_diff('--repo', str(self.repo))['errors'][0]['code'], 'unreadable-history')
        path.unlink()
        os.mkfifo(path)
        self.assertEqual(self.run_diff('--repo', str(self.repo))['errors'][0]['code'], 'unreadable-history')
        path.unlink()
        outside = self.root / 'outside.jsonl'
        outside.write_text('{}\n{}\n')
        path.symlink_to(outside)
        self.assertEqual(self.run_diff('--repo', str(self.repo))['errors'][0]['code'], 'unsafe-path')
        for target in (self.home, self.root / 'missing'):
            self.assertEqual(self.run_diff('--repo', str(target))['errors'][0]['code'], 'invalid-repository')


class Mcp(DiffFixture):
    def diff(self, base='base.json', head='head.json', **options):
        return self.call('verify_diff', repo=str(self.repo), base_receipt=base, head_receipt=head, **options)

    def test_schema_has_three_optional_arguments(self):
        tools = verify_mcp.respond(frames(request('tools/list')), None)['result']['tools']
        schema = next(tool for tool in tools if tool['name'] == 'verify_diff')['inputSchema']
        self.assertEqual(set(schema['properties']), {'repo', 'base_receipt', 'head_receipt'})
        self.assertFalse(schema.get('required'))
        self.assertIs(schema['additionalProperties'], False)

    def test_receipts_and_history_match_the_cli(self):
        base, head = self.save('base.json'), self.save('head.json', result='FAIL')
        self.assertEqual(self.diff(), (self.run_diff(base, head), False))
        self.assertEqual(self.diff(pinned=self.repo)[0]['regressed'], True)
        payload, failed = self.call('verify_diff', repo=str(self.repo))
        self.assertTrue(failed)
        self.assertIn('two archived runs are needed', payload['error'])
        self.record({}, {'result': 'FAIL'})
        self.assertEqual(self.call('verify_diff', repo=str(self.repo)), (self.run_diff('--repo', str(self.repo)), False))

    def test_invalid_arguments_and_escapes_are_invalid_params(self):
        self.save('base.json')
        self.save('head.json')
        outside = self.root / 'outside.json'
        outside.write_text(json.dumps(self.receipt()))
        (self.repo / 'escape').symlink_to(outside)
        both = {'base_receipt': 'base.json', 'head_receipt': 'head.json'}
        for arguments in ({'base_receipt': 'base.json'}, {'head_receipt': 'head.json'}, {**both, 'extra': 1},
                          {**both, 'fail_on_regression': True}, {**both, 'base_receipt': 1}, {**both, 'base_receipt': ''},
                          *({**both, side: path} for side in both for path in ('escape', '../outside.json', str(outside)))):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.call('verify_diff', repo=str(self.repo), **arguments), INVALID_PARAMS)
        for arguments in ({}, both):
            self.assertEqual(self.call('verify_diff', pinned=self.repo, repo=str(self.home), **arguments), INVALID_PARAMS)

    def test_unreadable_receipts_are_tool_errors_without_host_paths(self):
        self.save('base.json')
        os.mkfifo(self.repo / 'fifo')
        (self.repo / 'bad.json').write_text('{"result": NaN}')
        for name in ('fifo', 'bad.json', 'missing.json'):
            with self.subTest(name=name):
                payload, failed = self.diff(head=name)
                self.assertTrue(failed)
                self.assertTrue(payload['error'].startswith('head receipt: '))
                self.assertNotIn(str(self.root), payload['error'])

    def test_large_results_stay_small_and_keep_the_summary(self):
        for count, name in ((3000, 'test_{}'), (400, '\\"{} ' * 100), (400, '\U0001f9ca {} ' * 100), (1000, 't{}')):
            tests = [replay(name.replace('{}', str(number)), kind='proof') for number in range(count)]
            worse = [{**test, 'kind': 'regression'} for test in tests]
            self.save('base.json', repro={'result': 'PASS', 'tests': tests})
            self.save('head.json', result='FAIL', repro={'result': 'FAIL', 'tests': worse})
            with self.subTest(name=name[:10], count=count):
                response = verify_mcp.respond(frames(request('tools/call', {'name': 'verify_diff', 'arguments': {
                    'repo': str(self.repo), 'base_receipt': 'base.json', 'head_receipt': 'head.json'}})), None)
                self.assertLess(len(json.dumps(response).encode()), verify_mcp.FRAME_BYTES)
                payload = json.loads(response['result']['content'][0]['text'])
                self.assertEqual((payload['truncated'], payload['regressed']), (True, True))
                self.assertEqual(payload['verdict'], {'base': 'PASS', 'head': 'FAIL', 'change': 'regressed'})
                self.assertEqual((payload['summary']['total'], payload['summary']['regressions']), (count + 3, count + 2))

    def test_output_hides_absolute_paths_and_keeps_test_names(self):
        hidden = [*PRIVATE_PATHS, ELSEWHERE, f'file://{ELSEWHERE}', f'/{ELSEWHERE}', f'--root={ELSEWHERE}', f'x:{ELSEWHERE}',
                  str(self.repo)]
        shown = ['tests/unit/test_a.py::A.test', './run/check', 'https://example.com/guide']
        steps = [step(name, command=f'run {ELSEWHERE}') for name in hidden + shown]
        base, head = self.save('base.json', run={'steps': steps}), self.save('head.json')
        payload = self.diff()[0]
        text = json.dumps(payload)
        for private in (*PRIVATE_PATHS, ELSEWHERE, str(self.root)):
            self.assertNotIn(private, text)
        self.assertLessEqual(set(shown), {row['name'] for row in payload['entries']})
        self.assertEqual(payload['summary']['removed'], len(hidden + shown))
        self.assertEqual(self.run_diff(base, head), payload)

    def test_every_host_path_form_is_hidden_in_text_json_and_mcp(self):
        spaced = f'{SYNTHETIC}/My secret files/a'
        hidden = [f'-I{SYNTHETIC}', f'--opt={SYNTHETIC}', f'--opt{SYNTHETIC}', f'-Wl,-L{SYNTHETIC}', f'out-{SYNTHETIC}', SYNTHETIC,
                  f'-I{spaced}', spaced, f'"{spaced}" x', f"'{SYNTHETIC}/carol's secret/a'", f'-I "{spaced}"',
                  WINDOWS, f'-I{WINDOWS}', f'C:{WINDOWS}', f'-IC:{WINDOWS} file', f'C:{SYNTHETIC}', '\\\\synthetic\\secret',
                  '~alice/secret', '~alice', '-I~alice/secret', '~/secret', '-I~/My secret', 'file:secret', f'FILE://{SYNTHETIC}',
                  f'http:{SYNTHETIC}', f'https://{SYNTHETIC}', f'https://example.com/?path={SYNTHETIC}',
                  f'backup{PRIVATE_PATHS[0]}/My secret', f'-I{self.home}/My secret', f'TOKEN=abc+{SYNTHETIC}']
        shown = ['App\\Tests\\CaseTest', 'HEAD~1', 'a / b', '--dir=tests/unit', 'TestX/case/#00', 'go test ./...',
                 'http://localhost:80/a']
        steps = [step(name) for name in hidden + shown]
        base = self.save('base.json', run={'steps': steps}, tree=f'-I{spaced}')
        head = self.save('head.json', run={'steps': [{**found, 'status': 'fail'} for found in steps]})
        done = subprocess.run([*CLI, 'diff', base, head], capture_output=True, text=True, timeout=60)
        report, payload = self.run_diff(base, head), self.diff()[0]
        self.assertEqual(payload, report)
        self.assertEqual((report['summary']['regressed'], len(report['regressions'])), (len(steps), len(steps)))
        for output in (done.stdout + done.stderr, json.dumps(report), json.dumps(payload)):
            for private in ('synthetic', 'alice', 'secret', 'carol', 'files', 'abc', *PRIVATE_PATHS, str(self.root)):
                self.assertNotIn(private, output)
        for rows in (report['entries'], report['regressions']):
            self.assertLessEqual(set(shown), {row['name'] for row in rows})

    def test_secrets_and_host_paths_in_one_name_are_both_hidden(self):
        secret, user = 'ghp_' + '1234567890abcdef' * 2, '\\'.join(('C:', 'Users', 'Alice Smith', 'key.pem'))
        paths = [SPACED, user, user.replace('\\', '/'), '\\\\srv\\synthetic\\My Project\\receipt.json',
                 '\\srv\\My Project\\receipt.json', '~alice/My Project/receipt.json', '~/My Project/receipt.json',
                 f'file://{SPACED}', f'file:{SPACED}', f'{PRIVATE_PATHS[0]}/My Project/receipt.json']
        hidden = [form.format(path) for path in paths for form in (
            TOKEN + '{}', '--token {}', TOKEN + '"{}"', 'API_KEY={}', '--password: {}', 'Authorization: Bearer {}',
            TOKEN + 'real_secret {}', f'--a=1 {TOKEN}{{}} {PASSWORD}real_secret', f'{{}} {TOKEN}real_secret',
            f'{secret} {{}}', LOGIN + '@example.com/x {}', 'envsecret1+/envsecret2 {}', 'envsecret1+/envsecret2{}')]
        hidden += [f'{TOKEN}"real_secret first second {SPACED} third"', LOGIN + '~tail@' 'example.com/x',
                   'run envsecret1+/envsecret2 now']
        shown = {LOGIN + '@example.com/a': 'https://[REDACTED]@example.com/a',
                 TOKEN + 'real_secret tests/unit/a.py': TOKEN + '[REDACTED] tests/unit/a.py',
                 TOKEN + SPACED: TOKEN + '[REDACTED][path]'}
        steps = [step(name) for name in [*hidden, *shown]]
        base = self.save('base.json', run={'steps': steps})
        head = self.save('head.json', run={'steps': [{**found, 'status': 'fail'} for found in steps]})
        with patch.dict(os.environ, {'SYNTHETIC_TOKEN': 'envsecret1+/envsecret2'}):
            done = subprocess.run([*CLI, 'diff', base, head], capture_output=True, text=True, timeout=60)
            report, payload = self.run_diff(base, head), self.diff()[0]
        self.assertEqual((payload['entries'], payload['truncated']), (report['entries'], False))
        self.assertEqual(len(report['regressions']), len(steps))
        for output in (done.stdout + done.stderr, json.dumps(report), json.dumps(payload)):
            for private in ('synthetic', 'Project', 'receipt.json', 'Alice', 'alice', 'Smith', 'key.pem', secret, 'real_secret',
                            'first', 'second', 'third', 'tail', 'user:', 'envsecret', *PRIVATE_PATHS):
                self.assertNotIn(private, output)
        for rows in (report['entries'], report['regressions'], payload['entries']):
            self.assertLessEqual(set(shown.values()), {row['name'] for row in rows})

    def test_secrets_that_cross_the_length_limit_are_hidden(self):
        boundary = 'boundary_head ' + 'Z' * 100 + '/srv/truncation_tail'
        names = ['x' * 900 + ' ' + boundary, *(f'{"x" * length} {TOKEN}"part1_secret part2_secret part3_secret"'
                                               for length in (900, 950, 960, 970, 980, 990, 1000))]
        steps = [step(name) for name in names]
        base = self.save('base.json', run={'steps': steps})
        head = self.save('head.json', run={'steps': [{**found, 'status': 'fail'} for found in steps]})
        with patch.dict(os.environ, {'BOUNDARY_TOKEN': boundary}):
            text = subprocess.run([*CLI, 'diff', base, head], capture_output=True, text=True, timeout=60)
            report, payload = self.run_diff(base, head), self.diff()[0]
            rejected = [subprocess.run([*CLI, 'diff', f'--json={name}'], capture_output=True, text=True, timeout=60)
                        for name in names]
        self.assertEqual((text.returncode, len(report['regressions']), payload['entries']), (0, len(names), report['entries']))
        outputs = {'text': text.stdout + text.stderr, 'json': json.dumps(report), 'mcp': json.dumps(payload),
                   **{f'rejected {number}': done.stdout + done.stderr for number, done in enumerate(rejected)}}
        for label, output in outputs.items():
            for private in ('boundary_head', 'ZZ', 'truncation_tail', 'part1', 'part2', 'part3'):
                with self.subTest(output=label, private=private):
                    self.assertFalse(private in output)
        self.assertEqual({done.returncode for done in rejected}, {2})
        self.assertTrue({'x' * 900 + ' [REDACTED]', f'{"x" * 960} {TOKEN}[REDACTED]'}
                        <= {row['name'] for row in report['entries']})

    def test_long_hostile_names_are_redacted_in_linear_time(self):
        for unit in ('-', '~', 'a~1', '/', 'a-', '-eyJ', 'token', 'token="'):
            with self.subTest(unit=unit):
                found = step((unit * 1_000_000)[:1_000_000])
                base = self.save('base.json', run={'steps': [found]})
                head = self.save('head.json', run={'steps': [{**found, 'status': 'fail'}]})
                done = subprocess.run([*CLI, 'diff', '--json', base, head], capture_output=True, text=True, timeout=60)
                self.assertEqual((done.returncode, len(json.loads(done.stdout)['regressions'])), (0, 1))

    def test_the_whole_response_fits_at_the_size_limit(self):
        count = 100

        def ask(length, identifier=1):
            steps = [step('x' * (length // count + (number < length % count))) for number in range(count)]
            self.save('base.json', run={'steps': steps})
            self.save('head.json', result='FAIL', run={'steps': steps})
            response = verify_mcp.respond(frames(request('tools/call', {'name': 'verify_diff', 'arguments': {
                'repo': str(self.repo), 'base_receipt': 'base.json', 'head_receipt': 'head.json'}}, identifier)), None)
            return len(json.dumps(response).encode()), json.loads(response['result']['content'][0]['text'])

        first_cut = bisect_left(range(90_000), True, lo=count, key=lambda length: ask(length)[1]['truncated'])
        self.assertLess(first_cut, 90_000)
        self.assertGreater(ask(first_cut - 1)[0], RESPONSE_BYTES - 2 * MAX_ID_BYTES)
        longest = 'x' * (MAX_ID_BYTES - 2)
        for length in (first_cut - 1, first_cut, first_cut + 1, first_cut + 93, first_cut + 5000):
            for identifier in (1, longest, '\u00e9' * (len(longest) // 6), '"' * (len(longest) // 2)):
                with self.subTest(extra=length - first_cut, identifier=str(identifier)[:3]):
                    size, payload = ask(length, identifier)
                    self.assertLessEqual(size, RESPONSE_BYTES)
                    self.assertIs(payload['truncated'], length >= first_cut)
                    self.assertEqual(len(payload['entries']) < count + 2, payload['truncated'])
                    self.assertEqual((payload['regressed'], payload['verdict']),
                                     (True, {'base': 'PASS', 'head': 'FAIL', 'change': 'regressed'}))
                    self.assertEqual((payload['summary']['total'], payload['summary']['unchanged'],
                                      payload['summary']['regressions']), (count + 2, count + 2, 1))

    def test_request_ids_that_could_overflow_a_response_are_refused(self):
        for identifier in ('x' * (MAX_ID_BYTES - 1), '\u00e9' * 200, 10 ** MAX_ID_BYTES):
            for method in ('ping', 'missing'):
                with self.subTest(identifier=str(identifier)[:3], method=method):
                    response = verify_mcp.respond(frames(request(method, identifier=identifier)), None)
                    self.assertEqual((response['id'], response['error']['code']), (None, INVALID_REQUEST))
                    self.assertLess(len(json.dumps(response)), MAX_ID_BYTES)
        longest = 'x' * (MAX_ID_BYTES - 2)
        self.assertEqual(verify_mcp.respond(frames(request('ping', identifier=longest)), None)['id'], longest)

    def test_nested_receipts_and_relative_links_inside_the_repository_work(self):
        self.save('base.json')
        self.publish(self.receipt(result='FAIL'))
        nested = self.repo / 'a/b'
        nested.mkdir(parents=True)
        (nested / 'receipt.json').write_text(json.dumps(self.receipt(result='FAIL')))
        (self.repo / 'file').symlink_to('a/../a/b/receipt.json')
        (self.repo / 'folder').symlink_to('a/b')
        (nested / 'up').symlink_to('../../a')
        for name in ('a/b/receipt.json', './a//b/./receipt.json', '.cold/verify-receipt.json', 'file', 'folder/receipt.json',
                     'a/b/up/b/receipt.json'):
            with self.subTest(name=name):
                payload, failed = self.diff(head=name)
                self.assertEqual((failed, payload['verdict']['head']), (False, 'FAIL'))
                self.assertEqual(self.call('verify_receipt', repo=str(self.repo), receipt_path=name)[0]['result'], 'FAIL')

    def test_escaping_links_are_refused_at_every_level(self):
        self.save('base.json')
        outside = self.root / 'outside'
        (outside / 'b').mkdir(parents=True)
        (outside / 'b/receipt.json').write_text(json.dumps(self.receipt()))
        (self.repo / 'a').mkdir()
        (self.repo / 'a/relative').symlink_to('../../outside/b')
        (self.repo / 'a/absolute').symlink_to(outside / 'b')
        (self.repo / 'a/twice').symlink_to('relative')
        (self.repo / 'a/return').symlink_to('../../repo')
        (self.repo / 'a/loop').symlink_to('loop')
        (self.repo / 'a/file').symlink_to('../../outside/b/receipt.json')
        for name in ('a/relative/receipt.json', 'a/absolute/receipt.json', 'a/twice/receipt.json', 'a/return/base.json',
                     'a/loop/receipt.json', 'a/file'):
            for tool, arguments in (('verify_diff', {'base_receipt': 'base.json', 'head_receipt': name}),
                                    ('verify_receipt', {'receipt_path': name})):
                with self.subTest(name=name, tool=tool):
                    self.assertEqual(self.call(tool, repo=str(self.repo), **arguments), INVALID_PARAMS)

    def test_a_folder_swapped_during_the_read_cannot_redirect_it(self):
        self.save('base.json')
        nested, outside = self.repo / 'nested', self.root / 'outside'
        outside.mkdir()
        (outside / 'receipt.json').write_text(json.dumps(self.receipt(result='FAIL')))
        real_open = os.open
        for swap_before in ('nested', 'receipt.json'):
            nested.mkdir()
            (nested / 'receipt.json').write_text(json.dumps(self.receipt()))
            moved, swapped = self.repo / f'moved before {swap_before}', []

            def swapping_open(path, *args, **options):
                if not swapped and os.path.basename(path) == swap_before:
                    swapped.append(path)
                    nested.rename(moved)
                    nested.symlink_to(outside)
                return real_open(path, *args, **options)

            with self.subTest(swap_before=swap_before):
                with patch.object(os, 'open', swapping_open):
                    payload, failed = self.diff(head='nested/receipt.json')
                self.assertTrue(swapped)
                self.assertEqual(payload.get('verdict', {}).get('head'), None if swap_before == 'nested' else 'PASS')
                self.assertEqual(failed, swap_before == 'nested')
            nested.unlink()

    def test_reads_close_every_descriptor(self):
        self.save('base.json')
        (self.repo / 'a/b').mkdir(parents=True)
        (self.repo / 'a/up').symlink_to('../..')
        (self.repo / 'a/loop').symlink_to('loop')
        os.mkfifo(self.repo / 'a/fifo')
        before = len(os.listdir('/dev/fd'))
        for name in ('base.json', 'a/b', 'a/up/x', 'a/loop', 'a/fifo', 'a/missing', 'base.json/x'):
            self.diff(head=name)
        self.assertEqual(len(os.listdir('/dev/fd')), before)

    def test_nothing_is_written(self):
        base, head = self.save('base.json'), self.save('head.json', result='FAIL')
        self.record({}, {})
        before = snapshot(self.root)
        self.diff()
        self.call('verify_diff', repo=str(self.repo))
        for argv in ([base, head], ['--repo', str(self.repo)], [base, str(self.repo / 'missing')]):
            for flags in ([], ['--json'], ['--fail-on-regression']):
                subprocess.run([*CLI, 'diff', *argv, *flags], capture_output=True, timeout=60)
        self.assertEqual(snapshot(self.root), before)


if __name__ == '__main__':
    unittest.main()
