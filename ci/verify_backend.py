"""Execution backend chosen by COLD_VERIFY_BACKEND: local, ssh:<host>, container:<image>, coldbox or coldbox-api."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import verify_policy

SPEC = re.compile(r'local|coldbox(?:-api)?|ssh:[A-Za-z0-9][A-Za-z0-9._@-]*|container:[A-Za-z0-9][A-Za-z0-9._/:@-]*')
SSH = ['ssh', '-o', 'BatchMode=yes']
POLL_SECONDS = 15
POLL_LIMIT = 7200
STORAGE_REFUSAL = (r'storage pool \S+ has -?\d+ GiB free after [1-9]\d* worker disk commitment\(s\), below one [^\n;]*; '
                   r'(?:run coldbox reap, or reinstall with a larger COLDBOX_POOL_SIZE|wait for the \d+ VM\(s\) still starting, [^\n]*)')
REFUSAL = (r'coldbox: (?:the host is at its job VM ceiling; try again when a job finishes'
           r'|the host has no room for another job VM; try again later'
           r'|[1-9]\d* ad-hoc VM\(s\) already running, the limit in /etc/coldbox/vm-max; coldbox vm down one first'
           rf'|{STORAGE_REFUSAL})\n')
REFUSAL_DETAIL = (r'(?:coldbox: (?:least-load ranking: |no room for a job VM: (?:ceiling|memory|load) \()'
                  r'|\{"schema": "coldbox\.storage-refusal/v1", )[^\n]*\n')
NO_ROOM = re.compile(f'(?:{REFUSAL_DETAIL}|{REFUSAL})*{REFUSAL}')
EXEC_INTERFACE = 'cold.exec/v0'
STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
REMOTE_EXEC = ('import shlex, subprocess, sys; sys.exit(subprocess.call([*sys.argv[1:-2], shlex.join(['
               '"coldbox", "vm", "exec", sys.argv[-2], "--", "sh", "-c", sys.argv[-1]])]))')


class Unavailable(RuntimeError):
    pass


class NoApi(Unavailable):
    pass


class NoRoom(Unavailable):
    pass


class ExecutionAborted(Unavailable):
    pass


ISOLATION = {'local': 'local', 'ssh': 'ssh', 'container': 'container', 'coldbox': 'coldbox-vm', 'coldbox-api': 'coldbox-vm'}


def configured():
    value = os.environ.get('COLD_VERIFY_BACKEND', '')
    if not value:
        return None
    if not SPEC.fullmatch(value):
        raise Unavailable(f'COLD_VERIFY_BACKEND must be local, ssh:<host>, container:<image> or coldbox[-api], not {value!r}')
    return value


def isolation(spec):
    return ISOLATION[spec.partition(':')[0]]


def answer(command, what):
    try:
        result = subprocess.run(command, text=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Unavailable(f'the {what} backend gave no answer: {error}') from error
    lines = result.stdout.split()
    if result.returncode or not lines:
        reason = ' '.join(result.stderr.split()) or f'exit {result.returncode}'
        reason = reason if len(reason) <= 300 else reason[:150] + ' … ' + reason[-150:]
        refused = result.returncode == 1 and not result.stdout and NO_ROOM.fullmatch(result.stderr)
        raise (NoRoom if refused else Unavailable)(f'the {what} backend gave no answer: {reason}')
    return lines[-1]


def start_vm(command, what):
    """Start a VM, asking again only while every line of the answer says Coldbox refused it before starting one."""
    deadline, told = time.monotonic() + POLL_LIMIT, False
    while True:
        try:
            return answer(command, what)
        except NoRoom:
            left = deadline - time.monotonic()
            if left <= 0:
                raise
        if not told:
            print(f'{what} has no room for a VM; asking again for up to {POLL_LIMIT} s', file=sys.stderr, flush=True)
            told = True
        time.sleep(min(POLL_SECONDS, left))


def coldbox_host():
    host = None if shutil.which('coldbox') else os.environ.get('COLD_VERIFY_HOST') or verify_policy.verification_policy().get('coldbox_host')
    if host and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._@-]*', host):
        raise Unavailable(f'COLD_VERIFY_HOST must be a host name, not {host!r}')
    return host, [*SSH, host] if host else [], f'coldbox on {host}' if host else 'coldbox'


def api(run, what, deadline, *args):
    late = Unavailable(f'the {what} api did not finish within {POLL_LIMIT} s')
    left = deadline - time.monotonic()
    if left <= 0:
        raise late
    try:
        return subprocess.run([*run, 'coldbox', 'api', *args], text=True, errors='replace', capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=left)
    except subprocess.TimeoutExpired as error:
        raise late from error
    except OSError as error:
        raise Unavailable(f'the {what} api gave no answer: {error}') from error


def shorten(text):
    return text if len(text) <= 300 else text[:150] + ' … ' + text[-150:]


def reason(result):
    return shorten(' '.join(result.stderr.split()) or f'exit {result.returncode}')


def unfinished(result, receipt=None):
    if receipt is None:
        try:
            receipt = json.loads(result.stdout)
        except ValueError:
            receipt = None
    if not isinstance(receipt, dict) or not receipt.get('error'):
        return reason(result)
    return shorten(f"exit {result.returncode}, {printable(receipt.get('cause') or 'no cause')}: {printable(receipt['error'])}")


def printable(value):
    return ' '.join(''.join(char if char.isprintable() else ' ' for char in str(value)).split())


def reply(result, what, codes=(0,)):
    try:
        value = json.loads(result.stdout)
    except ValueError:
        value = None
    if result.returncode not in codes or not isinstance(value, dict):
        raise Unavailable(f'the {what} api gave no answer: {reason(result)}')
    return value


def trusted_suite(root, suite, env):
    try:
        root = root.resolve()
        if Path(os.path.abspath(suite)).is_relative_to(root) or suite.resolve().is_relative_to(root):
            raise Unavailable('select the suite outside the checkout')
        coldbox = shutil.which('coldbox')
        if not coldbox or Path(coldbox).resolve().is_relative_to(root):
            raise Unavailable('the trusted suite requires a host installation of Coldbox')
        state = Path(env.get('COLDBOX_STATE', '/var/lib/coldbox')).resolve()
        receipts = (state / 'receipts').resolve()
        if state.is_relative_to(root) or receipts.is_relative_to(root):
            raise Unavailable('the trusted suite requires Coldbox state outside the checkout')
        commit, tree = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD', 'HEAD^{tree}'],
                                               env=env, stderr=subprocess.DEVNULL, text=True).splitlines()
        manifest = suite.read_bytes()
        with tempfile.TemporaryDirectory(prefix='coldverify-suite-', dir=state) as scratch:
            snapshot = Path(scratch) / 'suite.json'
            snapshot.write_bytes(manifest)
            done = subprocess.run([str(Path(coldbox).resolve()), 'run', '--offline', '--trusted-suite', str(snapshot),
                                   '--receipts', str(receipts), str(root)], cwd=scratch, env={**env, 'COLDBOX_STATE': str(state)},
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            lines = done.stderr.splitlines()
            announcement = re.fullmatch(r'coldbox: (?:PASS|FAIL|INCOMPLETE) receipt (.+)', lines[-1]) if lines else None
            if not announcement:
                raise Unavailable(f'Coldbox did not identify a host receipt ({reason(done)})')
            report = Path(announcement[1])
            if report.parent != receipts or not re.fullmatch(r'cbx-[a-z0-9-]+\.json', report.name) or report.is_symlink():
                raise Unavailable('Coldbox identified a receipt outside the expected host storage')
            receipt = json.loads(report.read_bytes())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise Unavailable(f'could not verify the Coldbox suite receipt: {error}') from error

    if not isinstance(receipt, dict) or tuple(receipt.get(key) for key in ('schema', 'id', 'mode', 'sha')) != (
            'coldbox.receipt/v1', report.stem, 'local', commit):
        raise Unavailable('the host receipt does not identify this Coldbox run and commit')
    vm = receipt.get('vm')
    if not isinstance(vm, dict) or vm.get('name') != report.stem or vm.get('destroyed') is not True:
        raise Unavailable('the host receipt does not confirm VM teardown')
    observation = receipt.get('suite_observation')
    expected = ('coldbox.suite-observation/v1', commit, tree, hashlib.sha256(manifest).hexdigest())
    if not isinstance(observation, dict) or tuple(observation.get(key) for key in (
            'schema', 'commit', 'tree', 'suite_sha256')) != expected:
        raise Unavailable('the host suite observation does not match the revision and suite')
    count = observation.get('tests_ran')
    if type(count) is not int or count <= 0:
        raise Unavailable('Coldbox did not observe a positive test count')
    outcome = (done.returncode, receipt.get('verdict'), observation.get('result'))
    if outcome == (0, 'pass', 'PASS'):
        return 'PASS', f'Coldbox observed {count} tests at {commit}. Receipt {report}'
    if outcome == (1, 'fail', 'FAIL'):
        return 'FAIL', f'Coldbox observed a failure after {count} tests at {commit}. Receipt {report}'
    raise Unavailable('the Coldbox suite did not reach a consistent pass or fail verdict')


def submit(repo, sha, root):
    """Run a pinned revision through Coldbox and save its terminal evidence in root."""
    if not re.fullmatch(r'[A-Za-z0-9-]+/[A-Za-z0-9._-]+', repo) or repo.split('/')[1] in ('.', '..'):
        raise Unavailable('the Coldbox API requires OWNER/REPO')
    if not re.fullmatch(r'[0-9a-f]{40}', sha):
        raise Unavailable('the Coldbox API requires a full lowercase commit SHA')
    _, run, what = coldbox_host()
    deadline = time.monotonic() + POLL_LIMIT
    version = api(run, what, deadline, 'version')
    if version.returncode == 2 and "invalid choice: 'api'" in version.stderr:
        raise NoApi(f'the {what} backend has no api subcommand')
    contract = reply(version, what)
    if (contract.get('interface'), contract.get('backend')) != (EXEC_INTERFACE, 'coldbox'):
        raise Unavailable(f'the {what} api does not advertise {EXEC_INTERFACE} for Coldbox')
    submitted = api(run, what, deadline, 'submit', '--repo', repo, '--sha', sha)
    if submitted.returncode:
        raise Unavailable(f'the {what} api refused the submission: {reason(submitted)}')
    name = reply(submitted, what).get('id')
    if not isinstance(name, str) or not re.fullmatch(r'cbx-[0-9]+-[0-9a-f]{6}-[a-z0-9-]+', name):
        raise Unavailable(f'the {what} api named an invalid submission {name!r}')
    try:
        fetched, evidence = await_evidence(run, what, deadline, name, repo, sha)
        path = store_evidence(root, name, evidence)
        print(f'Coldbox evidence: {path}', flush=True)
        if fetched.returncode == 125:
            raise Unavailable(f'{name} on the {what} api has no pass or fail receipt: '
                              f'{unfinished(fetched, evidence["receipt"])}')
        return fetched.returncode
    except (Unavailable, OSError) as error:
        raise ExecutionAborted(str(error)) from error


def await_evidence(run, what, deadline, name, repo, sha):
    shown = None
    while True:
        status = reply(api(run, what, deadline, 'status', name), what)
        if status.get('id') != name:
            raise Unavailable(f'the {what} api returned status for a different submission than {name}')
        state = status.get('state')
        if state in ('done', 'failed'):
            break
        if state not in ('queued', 'running'):
            raise Unavailable(f'the {what} api gave {name} an unknown state {state!r}')
        if state != shown:
            print(f'{name} on the {what} api is {state}', file=sys.stderr, flush=True)
            shown = state
        time.sleep(max(0, min(POLL_SECONDS, deadline - time.monotonic())))
    fetched = api(run, what, deadline, 'evidence', name)
    if fetched.returncode not in (0, 1, 125) or not fetched.stdout.strip():
        raise Unavailable(f'{name} on the {what} api has no pass or fail receipt: {unfinished(fetched)}')
    evidence = reply(fetched, what, codes=(0, 1, 125))
    receipt = evidence.get('receipt')
    verdicts = {0: ('pass',), 1: ('fail',), 125: ('incomplete', 'refused', 'canceled', 'idle')}
    if ((evidence.get('schema'), evidence.get('interface')) != ('coldbox.evidence/v1', EXEC_INTERFACE)
            or not isinstance(receipt, dict)
            or tuple(receipt.get(key) for key in ('schema', 'id', 'repo', 'sha')) != ('coldbox.receipt/v1', name, repo, sha)
            or receipt.get('verdict') not in verdicts[fetched.returncode]):
        raise Unavailable(f'the {what} api returned invalid evidence for {name} of {repo} at {sha}')
    return fetched, evidence


def store_evidence(root, name, evidence):
    cold = root / '.cold'
    directory = cold / 'coldbox-evidence'
    if cold.is_symlink() or directory.is_symlink():
        raise Unavailable('Coldbox evidence storage cannot be a symlink')
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with (directory / '.gitignore').open('x') as ignore:
            ignore.write('*\n')
    except FileExistsError:
        pass
    path = directory / f'{name}.json'
    staging = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=directory, delete=False)
    pending = Path(staging.name)
    try:
        with staging:
            json.dump(evidence, staging)
            staging.write('\n')
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)
    return path


@contextlib.contextmanager
def shell(spec):
    """Yield (argv prefix that runs one sh command string on the backend, the backend's node name)."""
    kind, _, target = spec.partition(':')
    if kind == 'ssh':
        yield ['ssh', '-o', 'BatchMode=yes', target], target.rpartition('@')[2]
        return
    if kind == 'container':
        engine = shutil.which('docker') or shutil.which('podman')
        if not engine:
            raise Unavailable('the container backend needs docker or podman on PATH')
        what = 'container'
        name = answer([engine, 'run', '-d', '--rm', '--hostname', 'cold-verify-' + uuid.uuid4().hex[:12],
                       target, 'sleep', 'infinity'], what)
        prefix, stop = [engine, 'exec', '-i', name, 'sh', '-c'], [engine, 'rm', '-f', name]
    elif kind in ('coldbox', 'coldbox-api'):
        host, run, what = coldbox_host()
        name = start_vm([*run, 'coldbox', 'vm', 'up'], what)
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', name):
            raise Unavailable(f'the {what} backend named an invalid VM {name!r}')
        prefix = [sys.executable, '-c', REMOTE_EXEC, *SSH, host, name] if host else ['coldbox', 'vm', 'exec', name, '--', 'sh', '-c']
        stop = [*run, 'coldbox', 'vm', 'down', name]
    else:
        raise RuntimeError(f'the {kind} backend runs in this process, not over a shell')
    previous = {}

    def ignore_stops():
        for number in previous:
            signal.signal(number, signal.SIG_IGN)

    def stopped_by(received, _):
        ignore_stops()
        sys.exit(128 + received)

    if threading.current_thread() is threading.main_thread():
        previous = {number: signal.signal(number, stopped_by) for number in STOP_SIGNALS}
    try:
        yield prefix, answer([*prefix, 'uname -n'], what)
    finally:
        ignore_stops()
        stopped = subprocess.run(stop, text=True, capture_output=True, stdin=subprocess.DEVNULL, check=False)
        for number, handler in previous.items():
            signal.signal(number, signal.SIG_DFL if handler is None else handler)
        if stopped.returncode:
            reason = ' '.join(stopped.stderr.split())[-300:] or f'exit {stopped.returncode}'
            print(f'warning: the {what} backend could not delete {name}: {reason}', file=sys.stderr, flush=True)
