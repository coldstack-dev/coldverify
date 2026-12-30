from datetime import datetime, timedelta, timezone
import functools
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

import test_verify_receipt as receipts

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ci'))
import evidence_export
import synthetic_policy
import verify_context
import verify_policy
import verify_repro as repro
import verify_repro_transport as transport

SHARED = ROOT / 'docs/coldstack'
CI_SCREENSHOTS = ROOT / 'tests/fixtures/browser-archive'


@functools.cache
def shared_schemas():
    marker = json.loads((SHARED / 'artifact-marker.schema.json').read_text())
    record_file = marker['properties']['retention']['$ref'].split('#')[0]
    record = json.loads((SHARED / record_file).read_text())
    return {'marker': marker, 'record': record}, Registry().with_resource(record_file, Resource.from_contents(record))


def errors(kind, document):
    schemas, registry = shared_schemas()
    validator = Draft202012Validator(schemas[kind], registry=registry, format_checker=FormatChecker())
    return [f'{list(error.absolute_path)}: {error.message}' for error in validator.iter_errors(document)]


def parse(moment):
    return datetime.strptime(moment, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)


class Export(unittest.TestCase):
    commit = receipts.Receipt.commit
    coldverify = receipts.Receipt.coldverify

    def setUp(self):
        receipts.Receipt.setUp(self)
        self.env = {key: value for key, value in self.env.items() if not key.startswith('GITHUB_')}

    def exported(self, *args, **env):
        subprocess.run(['git', '-C', str(self.repo), 'remote', 'add', 'origin', 'git@' 'github.com:example/project.git'], check=False)
        result, receipt = self.coldverify(*args, **env)
        path = self.repo / '.cold/verify-evidence.json'
        record = json.loads(path.read_text()) if path.is_file() else None
        marker = json.loads((self.repo / '.cold/.cold-artifact.json').read_text())
        self.assertEqual(errors('marker', marker), [])
        if record:
            self.assertEqual(errors('record', record), [])
            self.assertEqual(marker['retention'], record['retention'])
            self.assertEqual(marker['provenance']['run_id'], record['run_id'])
        return result, receipt, record, marker

    def test_a_verified_receipt_exports_a_valid_shared_record_with_every_evidence_field(self):
        before = datetime.now(timezone.utc).replace(microsecond=0)
        result, receipt, record, marker = self.exported('--claim', 'Adds a value')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(record['outcome'], 'pass')
        self.assertNotIn('failure', record)
        self.assertEqual(record['repo'], {'name': 'example/project', 'commit': self.head})
        self.assertEqual(record['claim'], {'statement': 'Adds a value', 'source': 'coldverify --claim'})
        self.assertEqual([step['step'] for step in record['steps']], ['check claim', 'check repro', 'check tests', 'check tamper', 'check criteria'])
        self.assertEqual(record['procedure']['commands'], [step['command'] for step in receipt['procedure']])
        self.assertEqual((record['environment']['host'], record['environment']['isolation']),
                         (receipt['environment']['host'], receipt['environment']['isolation']))
        self.assertEqual([artifact['path'] for artifact in record['artifacts']],
                         ['.cold/verify-repro.json', '.cold/verify-result.json', '.cold/verify-receipt.json'])
        for artifact in record['artifacts']:
            self.assertEqual(artifact['sha256'], hashlib.sha256((self.repo / artifact['path']).read_bytes()).hexdigest())
        self.assertEqual((record['retention']['owner'], record['retention']['policy']), ('coldverify', 'temporary'))
        self.assertNotIn('preserved_at', record['retention'])
        created = parse(marker['provenance']['created_at'])
        self.assertGreaterEqual(created, before)
        self.assertEqual(parse(record['retention']['expires']) - created, timedelta(days=14))
        self.assertEqual(marker['provenance']['repo'], record['repo'])

    def test_an_explicit_claim_is_never_attributed_to_the_pull_request(self):
        for args, source in ((('--claim', 'Typed by hand'), 'coldverify --claim'), (('--claim', 'From the PR'), 'coldverify --claim'),
                             ((), 'pull request')):
            with self.subTest(source=source):
                _, receipt, record, _ = self.exported(*args, FAKE_GH_BODY='## Claim\nFrom the PR\n')
                self.assertEqual(receipt['pull_request'], 7)
                self.assertEqual(record['claim'], {'statement': receipt['claim'], 'source': source})

    def install_write_fault(self):
        transport = self.tool / 'ci/verify_repro_transport.py'
        with transport.open('a') as script:
            script.write("""
import errno
import signal

original_write_text = Path.write_text

def fault_at_record(path, *args, **kwargs):
    fault = os.environ.get('FIXTURE_RECORD_FAULT')
    if path.name == 'verify-evidence.json' and fault:
        if fault == 'kill':
            os.kill(os.getpid(), signal.SIGKILL)
        if fault == 'full':
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
    return original_write_text(path, *args, **kwargs)

Path.write_text = fault_at_record
""")

    def reader(self):
        return subprocess.run([sys.executable, str(self.tool / 'ci/evidence_bundle.py'), str(self.repo), self.head],
                              text=True, capture_output=True)

    def test_an_interrupted_or_unwritable_record_preserves_the_last_complete_set(self):
        self.install_write_fault()
        for fault, expected_exit in [('kill', -9), ('full', 2)]:
            with self.subTest(fault=fault):
                _, previous, _, _ = self.exported('--claim', 'before ' + fault)
                current = self.repo / '.cold/verify-current'
                before = current.resolve()
                files = {p.relative_to(before): p.read_bytes() for p in before.rglob('*') if p.is_file()}
                result, receipt = self.coldverify('--claim', 'interrupted', FIXTURE_RECORD_FAULT=fault)
                self.assertEqual(result.returncode, expected_exit, result.stdout + result.stderr)
                if fault == 'full':
                    self.assertIn('No space left on device', result.stderr)
                self.assertEqual(current.resolve(), before)
                self.assertEqual(receipt, previous)
                self.assertEqual({p.relative_to(before): p.read_bytes() for p in before.rglob('*') if p.is_file()}, files)
                readback = self.reader()
                self.assertEqual(readback.returncode, 0, readback.stderr)
                retry, receipt, record, marker = self.exported('--claim', 'after ' + fault)
                self.assertEqual(retry.returncode, 0, retry.stderr)
                run_id = receipt['run_id']
                self.assertNotEqual(run_id, previous['run_id'])
                self.assertEqual((record['run_id'], marker['provenance']['run_id']), (run_id, run_id))
                self.assertIn(run_id, (self.repo / '.cold/verify-receipt.md').read_text())
                self.assertEqual(self.reader().returncode, 0)
                (current / '.cold/verify-receipt.md').unlink()
                incomplete = self.reader()
                self.assertEqual(incomplete.returncode, 1)
                self.assertIn('a required file is missing', incomplete.stderr)

    def test_a_flat_checkout_keeps_its_previous_files_during_the_first_atomic_run(self):
        self.install_write_fault()
        self.exported('--claim', 'old layout')
        current = self.repo / '.cold/verify-current'
        old = current.resolve()
        for path in (old / '.cold').iterdir():
            target = self.repo / '.cold' / path.name
            if target.is_symlink():
                target.unlink()
                target.write_bytes(path.read_bytes())
        current.unlink()
        cold = self.repo / '.cold'
        receipt_path = cold / 'verify-receipt.json'
        receipt = json.loads(receipt_path.read_bytes())
        run_id = receipt.pop('run_id')
        receipt_path.write_text(json.dumps(receipt))
        summary = cold / 'verify-receipt.md'
        summary.write_text(summary.read_text().removesuffix(f'\nRun: `{run_id}`\n'))
        record_path = cold / 'verify-evidence.json'
        record = json.loads(record_path.read_bytes())
        record['artifacts'][-1]['sha256'] = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
        record_path.write_text(json.dumps(record))
        snapshot = {path.name: (cold / path.name).read_bytes() for path in (old / '.cold').iterdir()}
        failed, _ = self.coldverify('--claim', 'new layout', FIXTURE_RECORD_FAULT='full')
        self.assertEqual(failed.returncode, 2)
        for name, data in snapshot.items():
            self.assertEqual((current / '.cold' / name).read_bytes(), data)
        self.assertEqual(self.reader().returncode, 0)
        retry, _, record, _ = self.exported('--claim', 'retry')
        self.assertEqual(retry.returncode, 0)
        self.assertEqual(current.readlink().name, 'run-' + record['run_id'])

    def test_a_retry_can_finish_a_first_publication_killed_before_its_pointer_switch(self):
        cold = self.repo / '.cold'
        cold.mkdir(exist_ok=True)
        for name in ('verify-receipt.json', 'verify-receipt.md', 'verify-evidence.json', '.cold-artifact.json'):
            (cold / name).symlink_to(Path('verify-current/.cold') / name)
        result, receipt, record, _ = self.exported('--claim', 'retry')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(receipt['run_id'], record['run_id'])
        self.assertEqual(self.reader().returncode, 0)

    def test_an_unwritable_first_record_exits_incomplete_without_a_published_set(self):
        self.install_write_fault()
        result = subprocess.run([sys.executable, str(self.tool / 'coldverify'), '--ci', '--claim', 'first run',
                                 '--builder-model', receipts.criteria_shim.BUILDER],
                                cwd=self.repo, env={**self.env, 'GITHUB_REPOSITORY': 'example/project',
                                                   'FIXTURE_RECORD_FAULT': 'full'}, text=True, capture_output=True)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertFalse((self.repo / '.cold/verify-current').exists())
        self.assertFalse((self.repo / '.cold/verify-receipt.json').is_file())
        self.assertEqual(self.reader().returncode, 1)

    def test_a_failed_receipt_exports_a_product_failure(self):
        result, receipt, record, _ = self.exported('--claim', 'Adds a value', FAKE_RECIPE_EXIT='1')
        self.assertEqual((result.returncode, receipt['result']), (1, 'FAIL'))
        self.assertEqual(record['outcome'], 'fail')
        self.assertEqual(record['failure'], {'class': 'product', 'cause': 'test_failure', 'detail': receipt['reason']})
        failed = [step for step in record['steps'] if step['status'] == 'fail']
        self.assertEqual([step['step'] for step in failed], ['check tests'])
        self.assertEqual(failed[0]['failing_excerpt'], receipt['checks']['tests'][1])

    def test_a_wrong_repro_is_a_behavior_mismatch(self):
        evidence = {**self.repro_pass, 'result': 'FAIL', 'tests': [{'name': 't', 'base_exit': 0, 'head_exit': 0}]}
        _, receipt, record, _ = self.exported('--claim', 'Adds a value', FAKE_REPRO_CODE='1', FAKE_REPRO_EVIDENCE=json.dumps(evidence))
        self.assertEqual((receipt['result'], receipt['checks']['repro'][0], receipt['checks']['criteria'][0]), ('FAIL', 'FAIL', 'INCOMPLETE'))
        self.assertEqual(record['outcome'], 'incomplete')
        answered = {**receipt, 'checks': {**receipt['checks'], 'criteria': ['PASS', 'covered']}}
        record = evidence_export.evidence_record(answered, 'example/project', self.repo, record['run_id'], record['retention'], 'coldverify --claim')
        self.assertEqual(errors('record', record), [])
        self.assertEqual((record['outcome'], record['failure']['cause']), ('fail', 'behavior_mismatch'))

    def test_an_incomplete_receipt_is_never_exported_as_pass_or_fail(self):
        result, receipt, record, _ = self.exported()
        self.assertEqual((result.returncode, receipt['result']), (2, 'INCOMPLETE'))
        self.assertEqual((record['outcome'], record['failure']['class'], record['failure']['cause']),
                         ('incomplete', 'harness', 'skipped_step'))
        self.assertNotIn('claim', record)

    def test_a_failure_beside_an_unanswered_check_follows_the_shared_rule_and_is_incomplete(self):
        evidence = {**self.repro_pass, 'result': 'FAIL', 'tests': [{'name': 't', 'base_exit': 0, 'head_exit': 0}]}
        _, receipt, record, _ = self.exported(FAKE_REPRO_CODE='1', FAKE_REPRO_EVIDENCE=json.dumps(evidence))
        self.assertEqual(receipt['result'], 'FAIL')
        self.assertEqual(record['outcome'], 'incomplete')

    def test_an_actions_run_claims_no_preserved_copy(self):
        event = self.repo.parent / 'event.json'
        for private in (True, False):
            with self.subTest(private=private):
                event.write_text(json.dumps({'repository': {'private': private}}))
                _, _, record, marker = self.exported('--claim', 'Adds a value', GITHUB_STEP_SUMMARY=str(self.repo.parent / 'summary.md'),
                                                     GITHUB_EVENT_PATH=str(event), GITHUB_EVENT_NAME='push',
                                                     GITHUB_REPOSITORY='example/project', GITHUB_SERVER_URL='https://github.com',
                                                     GITHUB_RUN_ID='42')
                self.assertNotIn('preserved_at', record['retention'])
                self.assertNotIn('preserved_at', marker['retention'])

    def test_bundle_validation_checks_the_receipt_inventory_in_a_separate_directory(self):
        _, receipt, record, _ = self.exported('--claim', 'Adds a value')
        bundle = self.repo.parent / 'downloaded'
        for item in record['artifacts'] + [{'path': '.cold/verify-evidence.json'}]:
            path = bundle / item['path']
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((self.repo / item['path']).read_bytes())
        command = [sys.executable, str(ROOT / 'ci/evidence_bundle.py'), str(bundle), self.head]

        verified = subprocess.run(command, cwd=self.tool, text=True, capture_output=True)
        self.assertEqual(verified.returncode, 0, verified.stderr)
        self.assertIn('hashes verified (4 files)', verified.stdout)

        path = bundle / receipt['artifacts'][0]['path']
        path.write_text('{}')
        changed = subprocess.run(command, cwd=self.tool, text=True, capture_output=True)
        self.assertEqual(changed.returncode, 1, changed.stderr)
        self.assertIn('artifact SHA-256 mismatch', changed.stderr)

        path.unlink()
        missing = subprocess.run(command, cwd=self.tool, text=True, capture_output=True)
        self.assertEqual(missing.returncode, 1, missing.stderr)
        self.assertIn('a required file is missing', missing.stderr)

    def test_staging_redacts_receipt_and_artifacts_before_screening_and_rehashing(self):
        scanner = self.tool.parent / 'release-check'
        scanner.mkdir()
        (scanner / 'release_check.py').write_text('''PATTERNS = {}

class Scanner:
    def __init__(self, terms):
        self.findings = []

    def file(self, data, scope, path):
        if b'screen-fixture' in data:
            self.findings.append({'kind': 'fixture-finding'})
''')
        value = 'fixture-' + 'value-for-redaction'
        test = {**self.repro_pass['tests'][0], 'head_output': f'{value} 127.0.0.1. :' ':1 :' ':ffff:192.0.2.1'}
        repro = {**self.repro_pass, 'tests': [test]}
        self.exported('--claim', f'Affects {value}', FAKE_REPRO_EVIDENCE=json.dumps(repro))
        bundle = self.repo.parent / 'bundle'
        command = [sys.executable, str(self.tool / 'ci/evidence_bundle.py'), str(self.repo), self.head]
        staged = subprocess.run([*command, str(bundle)], env={**self.env, 'FIXTURE_SECRET': value},
                                text=True, capture_output=True)
        self.assertEqual(staged.returncode, 0, staged.stderr)
        self.assertIn('privacy screen PASS', staged.stdout)
        self.assertEqual(json.loads((bundle / '.cold/verify-receipt.json').read_text())['claim'], 'Affects ***')
        staged_repro = json.loads((bundle / '.cold/verify-repro.json').read_text())
        self.assertEqual(staged_repro['tests'][0]['head_output'], '*** ***. *** ***')
        verified = subprocess.run([sys.executable, str(self.tool / 'ci/evidence_bundle.py'), str(bundle), self.head],
                                  text=True, capture_output=True)
        self.assertEqual(verified.returncode, 0, verified.stderr)

        self.exported('--claim', 'screen-fixture')
        blocked = bundle.with_name('blocked')
        refused = subprocess.run([*command, str(blocked)], text=True, capture_output=True)
        self.assertEqual(refused.returncode, 1)
        self.assertIn('privacy screen blocked evidence (fixture-finding)', refused.stderr)
        self.assertFalse(blocked.exists())

    def stage_browser_bundle(self, receipt, record, screenshots, destination):
        fixture = self.repo.parent / 'bundle-input'
        if fixture.exists():
            shutil.rmtree(fixture)
        shutil.copytree(self.repo / '.cold/verify-current', fixture)
        for name, data in screenshots.items():
            path = fixture / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        artifacts = [{'path': name, 'sha256': hashlib.sha256(data).hexdigest()} for name, data in screenshots.items()]
        receipt = {**receipt, 'artifacts': receipt['artifacts'] + artifacts}
        receipt_path = fixture / '.cold/verify-receipt.json'
        receipt_path.write_text(json.dumps(receipt))
        record['artifacts'] = receipt['artifacts'] + [
            {**record['artifacts'][-1], 'sha256': hashlib.sha256(receipt_path.read_bytes()).hexdigest()}]
        (fixture / '.cold/verify-evidence.json').write_text(json.dumps(record))
        return subprocess.run([sys.executable, str(self.tool / 'ci/evidence_bundle.py'),
                               str(fixture), self.head, str(destination)], text=True, capture_output=True)

    def test_staging_and_readback_preserve_the_reviewed_pair_and_reject_other_binary_evidence(self):
        scanner = self.tool.parent / 'release-check'
        scanner.mkdir()
        (scanner / 'release_check.py').write_text('''import hashlib

PATTERNS = {}

def fingerprint(data):
    return hashlib.sha256(data).hexdigest()[:16]

class Scanner:
    def __init__(self, terms, approvals=()):
        self.approvals = approvals
        self.findings = []

    def file(self, data, scope, path):
        if path.endswith('.png'):
            finding = dict(scope=scope, path=path, kind='manual-review', fingerprint=fingerprint(data))
            self.findings.append({**finding, 'reviewed': finding in self.approvals})
        if b'screen-fixture' in data:
            self.findings.append({'kind': 'fixture-finding', 'reviewed': False})
''')
        screenshots = {f'.cold/flows/check-discount/{side}/artifacts/discount.png':
                       (CI_SCREENSHOTS / f'{side}.png').read_bytes() for side in ('base', 'head')}
        base, head = screenshots
        _, receipt, record, _ = self.exported('--claim', 'Applies the cart discount')
        bundle = self.repo.parent / 'bundle'
        staged = self.stage_browser_bundle(receipt, record, screenshots, bundle)
        self.assertEqual(staged.returncode, 0, staged.stderr)
        downloaded = bundle.with_name('downloaded')
        shutil.copytree(bundle, downloaded)
        command = [sys.executable, str(ROOT / 'ci/evidence_bundle.py'), str(downloaded), self.head]
        verified = subprocess.run(command, cwd=self.tool, text=True, capture_output=True)
        self.assertEqual(verified.returncode, 0, verified.stderr)
        for name, data in screenshots.items():
            path = downloaded / name
            with self.subTest(path=name):
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), hashlib.sha256(data).hexdigest())
                path.write_bytes(b'changed')
                refused = subprocess.run(command, cwd=self.tool, text=True, capture_output=True)
                self.assertEqual(refused.returncode, 1)
                self.assertIn('artifact SHA-256 mismatch', refused.stderr)
                path.write_bytes(data)

        for bad_screenshots, reason in (
            ({base: screenshots[head], head: screenshots[base]}, 'reviewed browser screenshot pair'),
            ({base: screenshots[base]}, 'reviewed browser screenshot pair'),
            ({**screenshots, head: screenshots[base]}, 'reviewed browser screenshot pair'),
            ({**screenshots, head: screenshots[head] + b'changed'}, 'reviewed browser screenshot pair'),
            ({**screenshots, base.replace('discount.png', 'another.png'): screenshots[base]}, 'binary artifact'),
            ({**screenshots, base.replace('discount.png', 'note.txt'): b'screen-fixture'}, 'fixture-finding'),
        ):
            with self.subTest(reason=reason):
                blocked = bundle.with_name('blocked')
                refused = self.stage_browser_bundle(receipt, record, bad_screenshots, blocked)
                self.assertEqual(refused.returncode, 1)
                self.assertIn(reason, refused.stderr)
                self.assertFalse(blocked.exists())

    def test_without_a_repository_name_only_the_receipt_and_marker_are_written(self):
        result, receipt = self.coldverify('--claim', 'Adds a value')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.repo / '.cold/verify-evidence.json').exists())
        marker = json.loads((self.repo / '.cold/.cold-artifact.json').read_text())
        self.assertEqual(errors('marker', marker), [])
        self.assertNotIn('repo', marker['provenance'])

    def test_a_stale_evidence_record_never_survives_a_later_run(self):
        self.exported('--claim', 'Adds a value')
        subprocess.run(['git', '-C', str(self.repo), 'remote', 'remove', 'origin'], check=True)
        self.coldverify('--claim', 'Adds a value')
        self.assertFalse((self.repo / '.cold/verify-evidence.json').exists())

    def test_completed_compat_retires_the_strict_receipt_and_refreshes_retention(self):
        self.exported('--claim', 'previous strict run')
        current = self.repo / '.cold/verify-current'
        previous = current.resolve()
        marker_path = self.repo / '.cold' / evidence_export.MARKER
        marker = json.loads(marker_path.read_bytes())
        marker['retention']['expires'] = '2000-01-01T00:00:00Z'
        marker_path.write_text(json.dumps(marker))
        previous_bytes = {p.name: p.read_bytes() for p in (previous / '.cold').iterdir()}
        result = subprocess.run([sys.executable, self.tool / 'coldverify', '--ci', '--compat'], cwd=self.repo,
                                env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.repo / '.cold/verify-receipt.json').exists())
        self.assertFalse((self.repo / '.cold/verify-receipt.md').exists())
        self.assertFalse((self.repo / '.cold/verify-evidence.json').exists())
        self.assertEqual({p.name: p.read_bytes() for p in (previous / '.cold').iterdir()}, previous_bytes)
        refreshed = json.loads(marker_path.read_bytes())
        self.assertGreater(parse(refreshed['retention']['expires']), datetime.now(timezone.utc))
        self.assertNotIn('run_id', refreshed['provenance'])

    def test_a_later_run_reclaims_expired_directories_but_preserves_the_current_set(self):
        self.install_write_fault()
        self.exported('--claim', 'old')
        current = self.repo / '.cold/verify-current'
        expired = current.resolve()
        self.exported('--claim', 'current')
        selected = current.resolve()
        for path in (selected, expired):
            os.utime(path, times=(1, 1))
        result, _ = self.coldverify('--claim', 'failure', FIXTURE_RECORD_FAULT='full')
        self.assertEqual(result.returncode, 2)
        self.assertFalse(expired.exists())
        self.assertEqual(current.resolve(), selected)
        self.assertEqual(self.reader().returncode, 0)

    def test_a_compat_run_marks_its_evidence_directory_but_writes_no_record(self):
        result = subprocess.run([sys.executable, str(self.tool / 'coldverify'), '--ci', '--compat'], cwd=self.repo,
                                env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.repo / '.cold/verify-result.json').is_file())
        self.assertFalse((self.repo / '.cold/verify-evidence.json').exists())
        marker = json.loads((self.repo / '.cold/.cold-artifact.json').read_text())
        self.assertEqual(errors('marker', marker), [])
        self.assertEqual(marker['retention']['owner'], 'coldverify')


class RemoteMarkers(unittest.TestCase):
    def setUp(self):
        host_marker = patch.object(verify_context, 'COLDBOX_HOST_FILE', Path('/nonexistent/coldbox/host'))
        host_marker.start()
        self.addCleanup(host_marker.stop)
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for name in ('COLD_VERIFY_BACKEND', 'COLD_VERIFY_HOST'):
            os.environ.pop(name, None)
        os.environ['COLD_VERIFY_BACKEND'] = 'ssh:runner-a'

    def test_the_staged_repro_directory_carries_a_short_lived_coldverify_marker(self):
        markers = []

        def tar(command, **_):
            markers.append(json.loads((Path(command[4]) / '.cold-artifact.json').read_text()))
            return unittest.mock.MagicMock()

        with patch.object(transport, 'prepare', return_value={'details': ['fix', '', 'base', 'head'], 'checkout': 'head'}), \
             patch.object(verify_policy, 'platform_for', return_value='linux'), \
             patch.object(transport.platform, 'node', return_value='control-a'), \
             patch.object(transport.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')), \
             patch.object(transport.subprocess, 'Popen', side_effect=tar), \
             patch.object(transport.verify_repro, 'setup_git'), \
             patch.object(transport.shutil, 'rmtree'):
            transport.run(Path.cwd())
        self.assertEqual(len(markers), 1)
        marker = markers[0]
        self.assertEqual(errors('marker', marker), [])
        retention = marker['retention']
        self.assertEqual((retention['owner'], retention['policy']), ('coldverify', 'temporary'))
        self.assertEqual(parse(retention['expires']) - parse(marker['provenance']['created_at']), timedelta(days=1))

    def test_the_repro_working_directory_carries_the_marker_while_the_cases_run(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as out:
            root = Path(tmp)
            seen = Path(out) / 'seen.json'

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
            (root / 'tests').mkdir()
            (root / 'tests/test_value.py').write_text(
                'import json, unittest\nfrom pathlib import Path\nfrom value import VALUE\n'
                'class Check(unittest.TestCase):\n def test_value(self):\n'
                '  marker = (Path(__file__).resolve().parents[2] / ".cold-artifact.json").read_text()\n'
                f'  Path({str(seen)!r}).write_text(marker)\n'
                '  self.assertEqual(json.loads(marker)["retention"]["owner"], "coldverify")\n  self.assertEqual(VALUE, 1)\n')
            git('add', '.')
            git('commit', '-qm', 'fix')
            head = git('rev-parse', 'HEAD')
            with patch.object(repro, 'metadata', return_value=('fix fixture', '', base, head)):
                self.assertEqual(repro.gate(root), 0)
            evidence = json.loads((root / '.cold/verify-repro.json').read_text())
            self.assertEqual([(test['base_exit'], test['head_exit']) for test in evidence['tests']], [(1, 0)])
            marker = json.loads(seen.read_text())
        self.assertEqual(errors('marker', marker), [])
        self.assertEqual(parse(marker['retention']['expires']) - parse(marker['provenance']['created_at']), timedelta(days=1))

    def test_the_dispatched_linux_directory_carries_a_short_lived_coldverify_marker(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            (base / 'bin').mkdir()
            (base / 'sitecustomize.py').write_text("import os, platform\nplatform.node = lambda: os.environ.get('FIXTURE_NODE', 'fixture-controller')\n"
                                                  + synthetic_policy.SHIM)
            ssh = base / 'bin/ssh'
            ssh.write_text(f'#!/usr/bin/env bash\nexport FIXTURE_NODE=runner-a\nexport PYTHONPATH="{base}"\n'
                           'while [[ $1 == -* ]]; do shift 2; done\nshift\n'
                           f'case "$1" in "rm -rf /tmp/cold-verify-"*) cp "${{1#rm -rf }}/.cold-artifact.json" {base}/seen.json ;; esac\n'
                           'exec bash -c "$1"\n')
            ssh.chmod(0o755)
            root = base / 'repo'
            subprocess.run(['git', 'init', '-q', str(root)], check=True)
            (root / '.fleet').mkdir()
            (root / '.fleet/verify.sh').write_text('true\n')
            env = {**os.environ, 'GITHUB_REPOSITORY': 'example-org/native-tool', 'PATH': f'{base / "bin"}:{os.environ["PATH"]}',
                   'COLD_VERIFY_BACKEND': 'ssh:runner-a', 'COLDBOX_GUEST': '0', 'PYTHONPATH': str(base)}
            result = subprocess.run([sys.executable, str(ROOT / 'ci/linux-verify.py'), str(root)],
                                    env=env, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            marker = json.loads((base / 'seen.json').read_text())
        self.assertEqual(errors('marker', marker), [])
        self.assertEqual(marker['retention']['owner'], 'coldverify')
        self.assertEqual(parse(marker['retention']['expires']) - parse(marker['provenance']['created_at']), timedelta(days=1))


if __name__ == '__main__':
    unittest.main()
