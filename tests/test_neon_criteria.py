import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ci'))
import verify_criteria as criteria


NEON = {'provider': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'default'}
CODEX = {'provider': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'high'}
ANSWER = {'criteria': [{'id': 'C1', 'text': 'Accepts a valid request.'}]}


def stream(model=NEON['model'], status='SUCCESS', answer=ANSWER, steps=(), permission='request-review', error=None):
    result = {'status': status, 'structured_output': answer}
    if error is not None:
        result['error'] = error
    return '\n'.join(map(json.dumps, [
        {'event': 'init', 'init': {'model': model, 'permission_mode': permission}},
        *steps,
        {'event': 'result', 'result': result},
    ]))


class NeonAndCodexCriteria(unittest.TestCase):
    def test_router_resolves_antigravity_and_codex_with_effort_and_thought_level(self):
        cases = [
            (NEON, ['gpt-6.3-astra'], NEON),
            ({'provider': 'antigravity', 'model': 'antigravity/gemini-4-neon', 'effort': 'medium'},
             ['gpt-6.3-astra'], {'provider': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium'}),
            ({'provider': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'default', 'thought_level': 'high'},
             ['gpt-6.3-astra'], {'provider': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'high'}),
            ({'provider': 'antigravity', 'model': 'gemini-4-neon', 'thought_level': 'medium'},
             ['claude-opus-5-5'], {'provider': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium'}),
            (CODEX, ['claude-opus-5-5'], CODEX),
            (CODEX, ['gemini-4-neon'], CODEX),
        ]
        for payload, builders, expected in cases:
            with self.subTest(payload=payload, builders=builders):
                with patch.object(criteria, 'run', return_value=json.dumps(payload)) as run:
                    self.assertEqual(criteria.route(builders), expected)
                args = run.call_args.args[0]
                self.assertEqual(args[:4], ['cold', 'model', 'get', 'auditor/verifier'])
                for builder in builders:
                    self.assertIn(builder, args)

    def test_router_enforces_cross_family_and_exact_builder_exclusions(self):
        exact_cases = [
            (NEON, ['GEMINI-4-NEON']),
            (NEON, ['antigravity/gemini-4-neon']),
            ({'provider': 'antigravity', 'model': 'antigravity/gemini-4-neon', 'effort': 'medium'}, ['gemini-4-neon']),
            (CODEX, ['GPT-6.3-ASTRA']),
            (CODEX, ['codex/gpt-6.3-astra']),
        ]
        for payload, builders in exact_cases:
            with self.subTest(exact=payload, builders=builders), patch.object(criteria, 'run', return_value=json.dumps(payload)):
                with self.assertRaisesRegex(criteria.Unverified, 'built the change'):
                    criteria.route(builders)

        same_family_cases = [
            (NEON, ['gemini-3-pro']),
            (NEON, ['antigravity/gemini-2.5-flash']),
            (NEON, ['google/gemini-3-pro']),
            (NEON, ['claude-opus-5-5', 'gemini-3-flash']),
            (CODEX, ['gpt-6.1-terra']),
            (CODEX, ['codex/gpt-6-luna']),
            (CODEX, ['claude-opus-5-5', 'gpt-6.1-terra']),
        ]
        for payload, builders in same_family_cases:
            with self.subTest(same_family=payload, builders=builders), patch.object(criteria, 'run', return_value=json.dumps(payload)):
                with self.assertRaisesRegex(criteria.Unverified, 'same model family'):
                    criteria.route(builders)

    def test_router_and_runner_never_allow_max_effort_or_unsupported_models(self):
        forbidden = [
            {'provider': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'max'},
            {'provider': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'MAX'},
            {'provider': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'default', 'thought_level': 'max'},
            {'provider': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium', 'thought_level': 'max'},
            {'provider': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'max'},
        ]
        for payload in forbidden:
            with self.subTest(forbidden=payload), patch.object(criteria, 'run', return_value=json.dumps(payload)):
                with self.assertRaisesRegex(criteria.Unverified, 'not allowed'):
                    criteria.route(['claude-opus-5-5'])

        for direct in (
            {'provider': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'max'},
            {'provider': 'antigravity', 'model': 'gemini-4-neon', 'thought_level': 'max'},
            {'provider': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'max'},
        ):
            with self.subTest(direct=direct), patch.object(criteria, 'run') as run:
                with self.assertRaisesRegex(criteria.Unverified, 'not allowed'):
                    criteria.ask(direct, 'claim', criteria.CRITERIA_SCHEMA, '.')
                run.assert_not_called()

        with patch.object(criteria, 'run', return_value=json.dumps(
                {'provider': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'xhigh'})):
            with self.assertRaisesRegex(criteria.Unverified, 'unsupported antigravity effort'):
                criteria.route(['gpt-6.3-astra'])

        with patch.object(criteria, 'run', return_value=json.dumps(
                {'provider': 'antigravity', 'model': 'claude-opus-5-5', 'effort': 'medium'})):
            with self.assertRaisesRegex(criteria.Unverified, 'expected a Gemini model'):
                criteria.route(['gpt-6.3-astra'])

        with patch.object(criteria, 'run', return_value=json.dumps(
                {'provider': 'unknown-provider', 'model': 'other-1', 'effort': 'medium'})):
            with self.assertRaisesRegex(criteria.Unverified, 'not supported'):
                criteria.route(['gpt-6.3-astra'])

    def test_neon_argument_construction_for_default_and_explicit_effort(self):
        seen = []

        def check(command, cwd, stdin=None):
            seen.append((command, list(Path(cwd).iterdir()), stdin))
            return stream(steps=[
                {'event': 'step_update', 'step_update': {'step_type': 'user_input'}},
                {'event': 'step_update', 'step_update': {'step_type': 'agent_response'}},
                {'event': 'step_update', 'step_update': {'step_type': 'finish'}},
            ])

        with patch.object(criteria, 'run', side_effect=check):
            self.assertEqual(criteria.ask(NEON, 'private claim', criteria.CRITERIA_SCHEMA, '.'), ANSWER)
            self.assertEqual(criteria.ask({**NEON, 'effort': 'medium'}, 'private claim', criteria.CRITERIA_SCHEMA, '.'), ANSWER)
            self.assertEqual(criteria.ask({'provider': 'antigravity', 'model': 'gemini-4-neon', 'thought_level': 'high'},
                                          'private claim', criteria.CRITERIA_SCHEMA, '.'), ANSWER)

        default_cmd, default_files, default_stdin = seen[0]
        self.assertEqual(default_cmd[0], 'agy')
        self.assertEqual(default_cmd[default_cmd.index('--model') + 1], 'gemini-4-neon')
        self.assertNotIn('--effort', default_cmd)
        self.assertNotIn('private claim', str(default_cmd))
        self.assertIn('private claim', json.loads(default_stdin)['message']['content'])
        self.assertEqual(default_files, [])
        self.assertIn('--sandbox', default_cmd)
        self.assertIn('--disable-slash-commands', default_cmd)
        self.assertEqual(default_cmd[default_cmd.index('--input-format') + 1], 'stream-json')
        self.assertEqual(default_cmd[default_cmd.index('--output-format') + 1], 'stream-json')
        settings = json.loads(default_cmd[default_cmd.index('--settings') + 1])
        self.assertFalse(settings['allowNonWorkspaceAccess'])
        self.assertTrue({'command(*)', 'mcp(*)', 'read_file(/)', 'read_file(*)', 'write_file(/)',
                         'write_file(*)', 'read_url(*)', 'execute_url(*)'}.issubset(settings['permissions']['deny']))

        medium_cmd = seen[1][0]
        self.assertEqual(medium_cmd[medium_cmd.index('--effort') + 1], 'medium')
        high_cmd = seen[2][0]
        self.assertEqual(high_cmd[high_cmd.index('--effort') + 1], 'high')

    def test_codex_argument_construction_and_sandbox_profile(self):
        seen = {}

        def fake_run(command, cwd, stdin=None):
            seen['command'] = command
            seen['cwd'] = cwd
            seen['stdin'] = stdin
            out = Path(command[command.index('--output-last-message') + 1])
            out.write_text(json.dumps(ANSWER), encoding='utf-8')
            return ''

        with tempfile.TemporaryDirectory() as folder:
            with (patch.object(criteria, 'confined', return_value=['--config', 'default_permissions="cold-verifier"']) as confined,
                  patch.object(criteria, 'run', side_effect=fake_run)):
                reply = criteria.ask(CODEX, 'codex claim', criteria.CRITERIA_SCHEMA, folder)
        self.assertEqual(reply, ANSWER)
        confined.assert_called_once()
        cmd = seen['command']
        self.assertEqual(cmd[:4], ['codex', 'exec', '--ephemeral', '--skip-git-repo-check'])
        self.assertEqual(cmd[cmd.index('--model') + 1], 'gpt-6.3-astra')
        self.assertIn('model_reasoning_effort="high"', cmd)
        self.assertIn('project_doc_max_bytes=0', cmd)
        self.assertEqual(seen['stdin'], 'codex claim')

    def test_run_formats_antigravity_errors_and_timeouts_without_leaking_output(self):
        failed = subprocess.CompletedProcess(['agy', '--model', 'gemini-4-neon'], 1, stdout='secret-stdout', stderr='secret-stderr')
        with patch.object(criteria.subprocess, 'run', return_value=failed):
            with self.assertRaises(criteria.Unverified) as caught:
                criteria.run(['agy', '--model', 'gemini-4-neon'], '.')
        self.assertEqual(str(caught.exception), 'Antigravity exited 1')
        self.assertNotIn('secret', str(caught.exception))

        with patch.object(criteria.subprocess, 'run', side_effect=subprocess.TimeoutExpired(['agy', '--model'], 1800)):
            with self.assertRaisesRegex(criteria.Unverified, r'^Antigravity timed out after 1800s$'):
                criteria.run(['agy', '--model', 'gemini-4-neon'], '.')

        with patch.object(criteria.subprocess, 'run', side_effect=FileNotFoundError), \
                patch.object(criteria, 'coldbox_guest', return_value=None):
            with self.assertRaisesRegex(criteria.Unverified, r'^agy is not installed$'):
                criteria.run(['agy', '--model', 'gemini-4-neon'], '.')

    def test_neon_rejects_tool_use_wrong_model_auto_permission_and_malformed_streams(self):
        duplicate_permission = '\n'.join([
            '{"event":"init","init":{"model":"gemini-4-neon","permission_mode":"auto","permission_mode":"request-review"}}',
            json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': ANSWER}}),
        ])
        duplicate_step = '\n'.join([
            json.dumps({'event': 'init', 'init': {'model': 'gemini-4-neon', 'permission_mode': 'request-review'}}),
            '{"event":"step_update","step_update":{"step_type":"tool","step_type":"agent_response"}}',
            json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': ANSWER}}),
        ])
        duplicate_status = '\n'.join([
            json.dumps({'event': 'init', 'init': {'model': 'gemini-4-neon', 'permission_mode': 'request-review'}}),
            '{"event":"result","result":{"status":"ERROR","status":"SUCCESS","structured_output":{"criteria":[{"id":"C1","text":"ok"}]}}}',
        ])
        bad_replies = [
            stream(model='another-model'),
            stream(status='ERROR'),
            stream(error='quota exceeded'),
            stream(permission='auto'),
            stream(answer={'criteria': [{}]}),
            stream(steps=[{'event': 'step_update', 'step_update': {'step_type': 'tool'}}]),
            stream(steps=[{'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'tool_name': 'view_file'}}]),
            stream(steps=[{'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'tool_info': {'path': '/etc/passwd'}}}]),
            duplicate_permission,
            duplicate_step,
            duplicate_status,
            stream() + '\n' + stream(),
            '{}',
            'not-json',
            '',
        ]
        for reply in bad_replies:
            with self.subTest(reply=reply), patch.object(criteria, 'run', return_value=reply):
                with self.assertRaises(criteria.Unverified):
                    criteria.ask(NEON, 'claim', criteria.CRITERIA_SCHEMA, '.')

    def test_neon_sanitizes_malformed_criteria_and_unknown_links(self):
        marker = 'unrepeated_reply_text'
        malformed = stream(answer={'criteria': [{'id': 'BAD', 'text': marker}]})
        with patch.object(criteria, 'snapshot'), patch.object(criteria, 'run', return_value=malformed):
            with self.assertRaises(criteria.Unverified) as caught:
                criteria.derive('.', NEON, 'claim', 'base')
        self.assertIn('malformed criterion', str(caught.exception))
        self.assertNotIn(marker, str(caught.exception))

        def snapshot(root, head, folder):
            Path(folder, 'test_app.py').write_text('assert True\n', encoding='utf-8')

        bad_link = stream(answer={'links': [{'id': 'C1', 'tests': [f'tests/{marker}.py::test_x']}]})
        with patch.object(criteria, 'snapshot', snapshot), patch.object(criteria, 'run', return_value=bad_link):
            with self.assertRaises(criteria.Unverified) as caught:
                criteria.link('.', NEON, ANSWER['criteria'], 'head', ['test_app.py::test_ok'], {})
        self.assertIn('tests that are not proofs', str(caught.exception))
        self.assertNotIn(marker, str(caught.exception))

    def test_link_supplies_only_named_proof_sources_and_refuses_flows_for_neon(self):
        def snapshot(root, head, folder):
            Path(folder, 'test_app.py').write_text('assert double(2) == 4\n', encoding='utf-8')
            Path(folder, 'unrelated.txt').write_text('secret unrelated file\n', encoding='utf-8')

        name = 'test_app.py::test_double'

        def check(command, cwd, stdin=None):
            self.assertEqual(command[0], 'agy')
            content = json.loads(stdin)['message']['content']
            self.assertIn('assert double(2) == 4', content)
            self.assertNotIn('secret unrelated file', content)
            return stream(answer={'links': [{'id': 'C1', 'tests': [name]}]})

        with patch.object(criteria, 'snapshot', snapshot), patch.object(criteria, 'run', side_effect=check):
            linked = criteria.link('.', NEON, ANSWER['criteria'], 'head', [name], {})
        self.assertEqual(linked[0]['covered_by'], [name])

        with patch.object(criteria, 'snapshot', snapshot), patch.object(criteria, 'run') as run:
            with self.assertRaisesRegex(criteria.Unverified, 'snapshot helpers'):
                criteria.link('.', NEON, ANSWER['criteria'], 'head', [name], {'flow.sh': {'head': 'ok'}})
        run.assert_not_called()

    def test_routed_neon_criteria_check_passes_end_to_end(self):
        name = 'test_app.py::test_accepts'
        repro = {'base': 'base', 'head': 'head', 'tests': [{'name': name}]}
        replies = [json.dumps(NEON), stream(), stream(answer={'links': [{'id': 'C1', 'tests': [name]}]})]

        def snapshot(root, commit, folder):
            if commit == 'head':
                Path(folder, 'test_app.py').write_text('assert accepts(valid_request)\n', encoding='utf-8')

        with (patch.object(criteria, 'coldbox_guest', return_value=False),
              patch.object(criteria.verify_repro, 'git', return_value=b'base'),
              patch.object(criteria, 'snapshot', snapshot),
              patch.object(criteria, 'run', side_effect=replies) as run):
            check, rows, model = criteria.check('.', 'Accepts a valid request.', repro, ['gpt-6.3-astra'], lambda test: True)
        self.assertEqual(check[0], 'PASS', check)
        self.assertEqual(model, NEON)
        self.assertEqual(rows[0]['covered_by'], [name])
        self.assertNotIn('assert accepts', run.call_args_list[1].args[2])
        self.assertIn('assert accepts', run.call_args_list[2].args[2])

    def test_neon_cannot_issue_protected_signoff(self):
        with patch.object(criteria, 'run') as run, self.assertRaisesRegex(criteria.Unverified, 'protected sign-off'):
            criteria.ask(NEON, 'approve', criteria.SIGN_OFF_SCHEMA, '.')
        run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
