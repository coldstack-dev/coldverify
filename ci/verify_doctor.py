"""Check offline whether this machine and a repository are ready for coldverify. Reads only."""
import argparse
import errno
from functools import partial
import json
import os
from pathlib import Path
import re
import shutil
import site
import stat
import subprocess
import sys
import warnings

PYTHON_FLOOR = (3, 12)
TOOLS = {'pytest': '--version', 'go': 'version', 'cargo': '--version', 'node': '--version', 'npm': '--version'}
PROBE_TIMEOUT = 5
GIT_TIMEOUT = 30
RECEIPT = '.cold/verify-receipt.json'
RECEIPT_BYTES = 4 * 1024 * 1024
TEXT_LIMIT = 1000
MAX_CHECKS = 32
MAX_LINKS = 40
OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
RESULTS = ('PASS', 'FAIL', 'INCOMPLETE')
DOCTOR_SECTIONS = ('environment', 'repository', 'receipt')
STATUS_SECTIONS = ('repository', 'receipt', 'toolchain')
RECEIPT_FIELDS = ('freshness', 'result', 'commit', 'deployed', 'error')
RERUN = 'then rerun Coldverify.'
PASS_VERIFIER = ('On a trusted Linux host outside CI, pass --criteria-verifier PROVIDER MODEL EFFORT EXECUTABLE, '
                 f'{RERUN}')
NO_ANSWER = r'the [^:]{1,80} backend gave no answer: '
BACKEND_STEPS = (
    (NO_ANSWER + r'.*(?:storage-refusal|storage pool|incus storage |VM\(s\) still starting|COLDBOX_POOL_SIZE)',
     'The Coldbox host was low on disk space. This is not a problem in your change. '
     f'Ask its operator to make room in the storage pool, {RERUN}'),
    (NO_ANSWER + r'.*(?:ad-hoc VM\(s\) already running|no room for|job VM ceiling)',
     'The Coldbox host had no room for a VM. This is not a problem in your change. '
     'Run "coldbox status --hosts" there, and rerun Coldverify when a host has room.'),
    (NO_ANSWER, f'The machine that runs the tests did not answer. Check that you can connect to it, {RERUN}'),
)
NEXT_STEPS = {
    'claim': ((r'no claim: ', f'Pass --claim, or add a "## Claim" section to the PR, {RERUN}'),),
    'repro': (
        *BACKEND_STEPS,
        (r'commit all changes before running ', f'Commit all changes, {RERUN}'),
        (r'no PR base, and HEAD has no merge base with origin/main',
         f'Put the change on a branch that starts from origin/main, {RERUN}'),
        (r'bubblewrap \(bwrap\) is not installed', f'Install bubblewrap (bwrap) on the machine that runs the repro, {RERUN}'),
        (r'the sandbox did not start',
         f'The sandbox stopped before the test ran. Read its error in the repro check in {RECEIPT} '
         f'before you change any host setting. Fix that cause, {RERUN}'),
        (r'(Node\.js|node|go|cargo) is required to reproduce ', f'Install {{}} on the machine that runs the repro, {RERUN}'),
        (r'both sides failed with a network error',
         'The test command has no network. Download dependencies in --install-command, or give the test a local fixture.'),
        (r'the test command could not run: ',
         'The test command neither passed nor failed. Check that its tools are installed in the worktree or a system path.'),
        (r'install on (?:base|head) failed|could not (?:install npm|fetch go|fetch cargo) dependencies for ',
         f'Dependencies did not install. Run the same install in a clean checkout, fix its error, {RERUN}'),
        (r'Vitest dependencies are missing for ', f"Run the repository's setup in this checkout, {RERUN}"),
        (r'proof does not exercise the change: .*Vitest needs a prepared coverage provider',
         f"Install Vitest's coverage provider, and make the test run a changed line, {RERUN}"),
        (r'proof does not exercise the change: ',
         f'Coldverify did not see the test run a changed line. Call the changed code directly in the test process, {RERUN}'),
        (r'no new or changed test cases found|repro tests did not fail on base and pass on head',
         f'Add a test that fails without the change and passes with it, {RERUN}'),
    ),
    'tests': (
        (r'exit \d+$|a step failed$|the JUnit XML records \d+ failures',
         f'The test suite failed. Find the failure in the console or job log, fix it, {RERUN}'),
        (r'infrastructure aborted during suite ',
         "The suite's machine stopped before the tests finished. Find the INCOMPLETE line in the console or job log."),
        (r'\d+ tests counted only from output text|no test count found in the output|JUnit XML not written by ',
         "Run the suite through Coldverify's test adapters, so that it records each test."),
    ),
    'flows': (
        *BACKEND_STEPS,
        (r'the repro gate recorded no base and head', None),
        (r'flows failed on head: ', f'A declared flow failed with the change. Fix it, {RERUN}'),
    ),
    'receipt': (
        (r'could not tell whether this branch has a PR: gh is not installed', f'Install the GitHub CLI and sign in, {RERUN}'),
        (r'could not tell whether this branch has a PR: none of the git remotes configured for this repository point to ',
         f'No Git remote is on a GitHub host that the GitHub CLI knows. Add the GitHub remote, or sign in to its host, {RERUN}'),
        (r'could not tell whether this branch has a PR: ', f'Check that the GitHub CLI is signed in and online, {RERUN}'),
    ),
    'tamper': (
        (r'could not compare the change with base: the repro gate recorded no base and head', None),
        (r'.*(?:needs review: |\(for review\))',
         'Ask a person to review the tests, flows or recipe this change edits. A rerun gives the same answer.'),
    ),
    'criteria': (
        (r'no acceptance criteria: the repro gate recorded no base and head', None),
        (r'acceptance criteria are checked by the separate "coldverify criteria" check', None),
        (r'no criteria verifier chosen: ', None),
        (r'builder identity unverified\. No --builder-model given',
         f'Name each model that built the change with --builder-model, {RERUN}'),
        (r'builder identity unverified\. The PR description',
         f'Name the same models in --builder-model and in the "Builder-Model:" lines of the PR, {RERUN}'),
        (r'acceptance criteria: cold is not installed$',
         f'Coldverify found no criteria verifier, and the public cold command does not supply one. {PASS_VERIFIER}'),
        (r'acceptance criteria: cold model exited \d+: (?:cold .{0,60}\[install \[TOOL|'
         r'.*(?:invalid choice:|No such command|unknown command|unrecognized subcommand) [\'"]model[\'"])',
         f'The cold command on PATH has no "model" command, so it cannot choose a criteria verifier. {PASS_VERIFIER}'),
        (r'acceptance criteria no proof test(?: or observed flow)? covers: ',
         f'Add a proof test for each uncovered criterion, or correct the claim, {RERUN}'),
    ),
    'risk': (
        (r'high risk \(.*\): no sign-off sought until every other check passes', None),
        (r'high risk \(.*\): protected sign-off is required from the trusted host',
         "A rerun cannot clear this. Ask the trusted host's operator to sign and publish a receipt."),
    ),
}
COMMIT = re.compile(r'[0-9a-f]{40}|[0-9a-f]{64}')
BRANCH = re.compile(rb'(refs/heads/[^\x00-\x20\x7f]+)\n')
CHECK_NAME = re.compile(r'[a-z][a-z0-9_-]{0,39}')
VERSION = re.compile(r'\d+(?:\.\d+)+')
HOME_PATH = re.compile(r'/(?:home|Users)/[^\s"\'`<>|]*')
GIT_KEPT = ('GIT_CEILING_DIRECTORIES', 'GIT_CONFIG_GLOBAL', 'GIT_CONFIG_SYSTEM', 'GIT_CONFIG_NOSYSTEM')
PROBE_DROPPED = ('PYTHONPATH', 'PYTHONHOME', 'PYTHONSTARTUP', 'PYTEST_ADDOPTS', 'PYTEST_PLUGINS', 'NODE_OPTIONS', 'NODE_PATH')


class RepositoryError(ValueError):
    pass


class HeadUnreadable(ValueError):
    pass


class PathEscape(ValueError):
    pass


def clean(text, limit=TEXT_LIMIT, private=None):
    """Return text without secrets, home paths or matches of private, and whether it was cut.

    Redacting a secret can remove the start of a private match, and hiding a match can split a secret. So look for
    a match first, and if there is one, hide everything after the first secret too. Cut last, because half a secret
    is not recognised.
    """
    from verify_context import REDACTED, redact
    found = private and private.search(text)
    text = redact(text)
    if private:
        text = private.sub('[path]', text)
    if found and REDACTED in text:
        text = text.partition(REDACTED)[0] + REDACTED + '[path]'
    home = os.path.expanduser('~')
    if len(home) > 1:
        text = text.replace(home, '~')
    text = HOME_PATH.sub('[path]', text)
    cut = len(text) > limit
    if cut:
        text = text[:limit].rpartition(' ')[0] + ' …'
    return text, cut


def execute(argv, env, timeout):
    from prove import process_group
    try:
        with process_group(argv, cwd='/', env=env) as process:
            stdout, stderr = process.communicate(timeout=timeout)
            return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
    except (OSError, subprocess.TimeoutExpired):
        return None


def directory_at(path):
    try:
        directory = Path(path).resolve(strict=True)
        readable = bool(path) and directory.is_dir() and os.access(directory, os.R_OK | os.X_OK)
    except (OSError, RuntimeError, ValueError):
        readable = False
    if not readable:
        raise RepositoryError('REPO is not a readable directory')
    return directory


def enclosing(directory):
    return next((path for path in (directory, *directory.parents) if (path / '.git').exists()), directory)


class Programs:
    """Finds programs on PATH, but never runs one that lives inside the repository being checked."""

    def __init__(self, directory=None):
        self.boundary = enclosing(directory) if directory else None
        folders = os.environ.get('PATH', os.defpath).split(os.pathsep)
        self.path = os.pathsep.join(folder for folder in folders if os.path.isabs(folder) and self.outside(folder))
        self.env = {key: value for key, value in os.environ.items()
                    if key in GIT_KEPT or not key.startswith('GIT_')}
        self.env['PATH'] = self.path

    def outside(self, path):
        try:
            return self.boundary is None or not Path(path).resolve().is_relative_to(self.boundary)
        except (OSError, RuntimeError):
            return False

    def find(self, name):
        found = shutil.which(name, path=self.path) if self.path else None
        return found if found and self.outside(found) else None

    def probe(self, name, argument):
        found = self.find(name)
        version = None
        if found:
            env = {key: value for key, value in self.env.items() if key not in PROBE_DROPPED}
            rustup = env.get('RUSTUP_HOME') or os.path.join(os.path.expanduser('~'), '.rustup')
            if os.path.isdir(rustup):
                env['RUSTUP_HOME'] = rustup
            env.setdefault('PYTHONUSERBASE', site.getuserbase())
            env.update(HOME=os.devnull, XDG_CONFIG_HOME=os.devnull, XDG_CACHE_HOME=os.devnull, XDG_STATE_HOME=os.devnull,
                       XDG_DATA_HOME=os.devnull, PYTHONDONTWRITEBYTECODE='1', PYTEST_DISABLE_PLUGIN_AUTOLOAD='1',
                       GOTOOLCHAIN='local', GOENV='off', RUSTUP_AUTO_INSTALL='0', NO_UPDATE_NOTIFIER='1',
                       NODE_DISABLE_COMPILE_CACHE='1',
                       npm_config_logs_max='0', npm_config_update_notifier='false', npm_config_offline='true')
            done = execute([found, argument], env, PROBE_TIMEOUT)
            if done and done.returncode == 0:
                match = VERSION.search(done.stdout.decode(errors='replace')) or VERSION.search(done.stderr.decode(errors='replace'))
                version = match[0] if match else None
        return {'available': bool(found or shutil.which(name)), 'executable': name, 'version': version}


class Repository:
    """A Git worktree, read without hooks, filters, index writes or network access."""

    def __init__(self, path):
        directory = directory_at(path)
        programs = Programs(directory)
        self.executable = programs.find('git')
        if not self.executable:
            raise RepositoryError('git was not found on PATH outside the repository')
        self.env = {**programs.env, 'GIT_OPTIONAL_LOCKS': '0', 'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_NO_LAZY_FETCH': '1',
                    'GIT_ALLOW_PROTOCOL': '', 'GIT_TERMINAL_PROMPT': '0'}
        self.configure({'core.fsmonitor': 'false', 'core.hooksPath': os.devnull})
        self.root = directory
        root = self.git_directory('--show-toplevel')
        if root is None or not directory.is_relative_to(root):
            raise RepositoryError('REPO is not a readable Git worktree')
        self.root = root
        self.head, self.head_error = self.read_head()

    def configure(self, settings):
        self.env['GIT_CONFIG_COUNT'] = str(len(settings))
        for index, (key, value) in enumerate(settings.items()):
            self.env['GIT_CONFIG_KEY_' + str(index)] = key
            self.env['GIT_CONFIG_VALUE_' + str(index)] = value

    def run(self, *args):
        return execute([self.executable, '-C', str(self.root), *args], self.env, GIT_TIMEOUT)

    def git(self, *args):
        done = self.run(*args)
        return done.stdout if done and done.returncode == 0 else None

    def git_directory(self, *args):
        printed = os.fsdecode(self.git('rev-parse', *args) or b'').removesuffix('\n')
        try:
            return directory_at(printed) if os.path.isabs(printed) else None
        except RepositoryError:
            return None

    def read_head(self):
        done = self.run('rev-parse', '--verify', '--quiet', 'HEAD^{commit}')
        if done and done.returncode == 1 and not done.stdout and self.unborn():
            return None, None
        head = done.stdout.decode('ascii', errors='replace').strip() if done and done.returncode == 0 else ''
        return (head, None) if COMMIT.fullmatch(head) else (None, 'git did not report a valid commit for HEAD')

    def unborn(self):
        branch = BRANCH.fullmatch(self.git('symbolic-ref', '--quiet', 'HEAD') or b'')
        found = branch and self.run('show-ref', '--verify', '--quiet', os.fsdecode(branch[1]))
        return bool(found) and found.returncode == 1

    def working_tree(self):
        found = self.git('config', '--null', '--name-only', '--get-regexp', r'^filter\..*\.(clean|smudge|process|required)$')
        settings = {'core.fsmonitor': 'false', 'core.hooksPath': os.devnull}
        for key in os.fsdecode(found or b'').split('\0'):
            if key:
                settings[key] = 'false' if key.endswith('.required') else ''
        self.configure(settings)
        status = self.git('status', '--porcelain', '-z', '--no-renames', '--ignore-submodules=dirty')
        return 'unknown' if status is None else 'dirty' if status else 'clean'

    def runner(self):
        from prove import detect
        listed = self.git('ls-files', '-z')
        if listed is None:
            return None, 'the tracked files could not be listed'
        names = sorted({name for name in os.fsdecode(listed).split('\0') if name and (self.root / name).is_file()})
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('ignore')
                plan = detect(self.root, names)
        except (OSError, ValueError, AttributeError, RecursionError, MemoryError):
            return None, 'the test configuration could not be read'
        return plan.runner if plan else None, None

    def summary(self):
        from verify_context import has_verification_skill
        runner, runner_error = self.runner()
        return {'valid': True, 'head': self.head, 'working_tree': self.working_tree(),
                'verify_recipe': (self.root / '.fleet/verify.sh').is_file(),
                'coldbox_config': (self.root / 'coldbox.toml').is_file(),
                'verification_skill': has_verification_skill(self.root),
                'runner': runner, 'runner_error': runner_error}


def relative_parts(relative):
    path = Path(relative)
    if not relative or '\0' in relative or path.is_absolute() or '..' in path.parts:
        raise PathEscape('the path must be relative and stay inside the repository')
    return path.parts


def contained(root, relative):
    parts = relative_parts(relative)
    try:
        resolved = root.joinpath(*parts).resolve()
    except (OSError, RuntimeError, ValueError):
        raise PathEscape('the path could not be resolved inside the repository') from None
    if not resolved.is_relative_to(root):
        raise PathEscape('the path points outside the repository')
    return resolved


def link_target(name, folder):
    try:
        return os.readlink(name, dir_fd=folder)
    except OSError as error:
        if error.errno != errno.EINVAL:
            raise
        return None


def open_inside(root, relative):
    """Open each part from its folder's descriptor, so a folder swapped meanwhile cannot lead outside root."""
    remaining, links = list(reversed(relative_parts(relative))), 0
    folders = [os.open(root, OPEN_FLAGS | os.O_DIRECTORY)]
    try:
        while remaining:
            part = remaining.pop()
            if part == '..':
                if len(folders) == 1:
                    raise PathEscape('the path points outside the repository')
                os.close(folders.pop())
                continue
            target = link_target(part, folders[-1])
            if target is None:
                folders.append(os.open(part, OPEN_FLAGS | (os.O_DIRECTORY if remaining else 0), dir_fd=folders[-1]))
                continue
            links += 1
            if links > MAX_LINKS:
                raise PathEscape('the path could not be resolved inside the repository')
            if os.path.isabs(target):
                raise PathEscape('the path has an absolute link; links must be relative')
            remaining += reversed(Path(target).parts)
        return folders.pop()
    except UnicodeEncodeError:
        raise PathEscape('the path could not be resolved inside the repository') from None
    finally:
        for folder in folders:
            os.close(folder)


def read_regular(root, relative, limit):
    """Return the bytes of a file inside root, or None when there is no file. Raises OSError, ValueError and PathEscape."""
    try:
        descriptor = open_inside(root, relative)
    except (FileNotFoundError, NotADirectoryError):
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError('not a regular file')
        with open(descriptor, 'rb', closefd=False) as stream:
            data = stream.read(limit + 1)
    finally:
        os.close(descriptor)
    if len(data) > limit:
        raise ValueError(f'larger than {limit} bytes')
    return data


def reject_constant(name):
    raise ValueError('not standard JSON')


def parse_receipt(data, **hooks):
    try:
        receipt = json.loads(data.decode('utf-8'), parse_constant=reject_constant, **hooks)
    except UnicodeDecodeError:
        raise ValueError('not valid UTF-8') from None
    except (ValueError, RecursionError):
        raise ValueError('not valid JSON') from None
    if not isinstance(receipt, dict):
        raise ValueError('not a JSON object')
    version, commit, checks = receipt.get('schema_version'), receipt.get('commit'), receipt.get('checks')
    if type(version) is not int or version < 1:
        raise ValueError('schema_version is not a positive integer')
    if receipt.get('result') not in RESULTS:
        raise ValueError('result is not PASS, FAIL or INCOMPLETE')
    if 'commit' not in receipt or commit is not None and not (isinstance(commit, str) and COMMIT.fullmatch(commit)):
        raise ValueError('commit is not a full commit SHA or null')
    if not isinstance(checks, dict) or len(checks) > MAX_CHECKS or not all(
            CHECK_NAME.fullmatch(name) and isinstance(check, list) and len(check) == 2 and check[0] in RESULTS
            and isinstance(check[1], str) for name, check in checks.items()):
        raise ValueError('checks is not a map of names to [status, reason]')
    return receipt


def read_receipt(root, relative, **hooks):
    """Return (receipt, error). Both are None when there is no receipt. Raises PathEscape."""
    try:
        data = read_regular(root, relative, RECEIPT_BYTES)
        return (None, None) if data is None else (parse_receipt(data, **hooks), None)
    except OSError:
        return None, 'the receipt could not be read'
    except PathEscape:
        raise
    except ValueError as error:
        return None, f'the receipt is corrupt: {error}'


def load_receipt(repository, relative=RECEIPT):
    """Return what read_receipt does. Raises PathEscape."""
    return read_receipt(repository.root, relative)


def summarize_receipt(repository, receipt, error):
    from verify_receipt import SCHEMA_VERSION
    if repository.head_error:
        raise HeadUnreadable(repository.head_error)
    found = {'freshness': 'corrupt' if error else 'missing', 'result': None, 'commit': None, 'head': repository.head,
             'schema_version': None, 'deployed': False, 'checks': {}, 'error': error}
    if receipt is None:
        return found
    current = receipt['commit'] is not None and receipt['commit'] == repository.head
    checks = {}
    for name, (status, reason) in receipt['checks'].items():
        reason, cut = clean(reason)
        checks[name] = {'status': status, 'reason': reason, 'truncated': cut}
    found.update(freshness='fresh' if current and receipt['schema_version'] == SCHEMA_VERSION else 'stale',
                 result=receipt['result'], commit=receipt['commit'], schema_version=receipt['schema_version'],
                 deployed=bool(receipt.get('deployed')), checks=checks)
    return found


def new_report(sections, ok=True):
    return {'schema_version': 1, 'ok': ok, 'exit_code': 0 if ok else 2, **dict.fromkeys(sections), 'errors': []}


def fail(report, exit_code, name, message):
    report.update(ok=False, exit_code=max(report['exit_code'], exit_code))
    report['errors'].append({'code': name, 'message': message})


def add_receipt(report, repository):
    if report['repository']['working_tree'] == 'unknown':
        fail(report, 2, 'git-status-failed', 'git status could not read the worktree')
    try:
        found = load_receipt(repository)
    except PathEscape as error:
        found = None, str(error)
    try:
        report['receipt'] = summarize_receipt(repository, *found)
    except HeadUnreadable as error:
        fail(report, 2, 'head-unreadable', str(error))
    else:
        if report['receipt']['freshness'] == 'corrupt':
            fail(report, 1, 'corrupt-receipt', report['receipt']['error'])


def diagnose(path='.'):
    report = new_report(DOCTOR_SECTIONS)
    version = sys.version_info[:3]
    supported = version >= PYTHON_FLOOR
    floor = '.'.join(map(str, PYTHON_FLOOR))
    report['environment'] = {'python': {'ok': supported, 'version': '.'.join(map(str, version)), 'minimum': floor}}
    if not supported:
        fail(report, 1, 'python-too-old', f'coldverify needs Python {floor} or newer')
        return report

    try:
        directory = directory_at(path)
    except RepositoryError as error:
        directory = None
        fail(report, 2, 'invalid-repository', str(error))
    programs = Programs(directory)
    git = programs.probe('git', '--version')
    git['ok'] = git['version'] is not None
    report['environment'].update(git=git, tools={name: programs.probe(name, argument) for name, argument in TOOLS.items()})
    if not git['ok']:
        fail(report, 1, 'git-unavailable', 'git was not found outside the repository, or did not report a version')
    elif directory is not None:
        try:
            repository = Repository(directory)
        except RepositoryError as error:
            fail(report, 2, 'invalid-repository', str(error))
        else:
            report['repository'] = repository.summary()
            add_receipt(report, repository)
    return report


def read_status(path='.', receipt_fields=RECEIPT_FIELDS):
    report = new_report(STATUS_SECTIONS)
    try:
        directory = directory_at(path)
    except RepositoryError as error:
        directory = None
        fail(report, 2, 'invalid-repository', str(error))
    git = Programs(directory).find('git') is not None
    report['toolchain'] = {'ready': git, 'python': '.'.join(map(str, sys.version_info[:3])), 'git': git,
                           **{name: shutil.which(name) is not None for name in TOOLS}}
    if not git:
        fail(report, 1, 'git-unavailable', 'git was not found outside the repository')
    elif directory is not None:
        try:
            repository = Repository(directory)
        except RepositoryError as error:
            fail(report, 2, 'invalid-repository', str(error))
        else:
            report['repository'] = {'head': repository.head, 'working_tree': repository.working_tree()}
            add_receipt(report, repository)
            if report['receipt']:
                report['receipt'] = {key: report['receipt'][key] for key in receipt_fields}
    return report


def head_line(report):
    unreadable = any(error['code'] == 'head-unreadable' for error in report['errors'])
    head = report['repository']['head'] or ('unreadable' if unreadable else 'no commits yet')
    return f"HEAD: {head} ({report['repository']['working_tree']})"


def receipt_line(receipt):
    return f"Receipt: {receipt['freshness']}" + (f", {receipt['result']}" if receipt['result'] else '')


def error_lines(report):
    return [f"Error: {error['message']}" for error in report['errors']]


def next_step(repository, receipt):
    """Return a fixed next step unless a fresh PASS covers the working tree. Never repeats text from the receipt."""
    dirty = repository['working_tree'] == 'dirty'
    commit = 'commit your changes, then ' if dirty else ''
    if receipt['freshness'] == 'missing':
        return f'Next: {commit}run Coldverify with a claim to write a receipt.'
    if receipt['freshness'] == 'stale':
        other = 'from another version of Coldverify' if receipt['commit'] == repository['head'] else 'for another commit'
        return f'Next: {commit}rerun Coldverify. This receipt is {other}.'
    if receipt['result'] == 'PASS' and dirty and not receipt['deployed']:
        return f'Next: {commit}rerun Coldverify. This receipt does not cover uncommitted changes.'
    if receipt['freshness'] == 'corrupt' or receipt['result'] == 'PASS':
        return None
    read = f'in {RECEIPT}, fix it, {RERUN}'
    for status in ('FAIL', 'INCOMPLETE'):
        for name, steps in NEXT_STEPS.items():
            check = receipt['checks'].get(name)
            if not check or check['status'] != status:
                continue
            reason = check['reason'].removeprefix(f'{name}: ')
            for pattern, step in steps:
                if found := re.match(pattern, reason):
                    break
            else:
                return f'Next ({name}): Read the reason for this check {read}'
            if step:
                return f'Next ({name}): {step.format(*found.groups())}'
    return f'Next: Read "checks" {read}'


def describe_status(report):
    repository, receipt, toolchain = report['repository'], report['receipt'], report['toolchain']
    lines = ['coldverify status (read only, verifies nothing)']
    if repository:
        lines.append(head_line(report))
    if receipt:
        lines.append(receipt_line(receipt) + (' (deployed target, not this tree)' if receipt['deployed'] else ''))
        step = next_step(repository, receipt)
        lines += [step] if step else []
    lines.append(f"Python: {toolchain['python']}")
    lines += [f"{name}: {'found' if toolchain[name] else 'not found'}" for name in ('git', *TOOLS)]
    return '\n'.join(lines + error_lines(report))


def describe(report):
    environment, repository, receipt = report['environment'], report['repository'], report['receipt']
    lines = [f"coldverify doctor: {'OK' if report['ok'] else 'NOT READY'}", f"Python: {environment['python']['version']}"]
    for tool in (environment.get('git'), *environment.get('tools', {}).values()):
        if tool:
            found = tool['version'] or ('found, version unknown' if tool['available'] else 'not found')
            lines.append(f"{tool['executable']}: {found}")
    if repository:
        present = {True: 'yes', False: 'no'}
        lines += [head_line(report),
                  f"Verify recipe (.fleet/verify.sh): {present[repository['verify_recipe']]}",
                  f"coldbox.toml: {present[repository['coldbox_config']]}",
                  f"Verification skill: {present[repository['verification_skill']]}",
                  f"Test runner: {repository['runner'] or repository['runner_error'] or 'none detected'}"]
    if receipt:
        lines.append(receipt_line(receipt))
        lines += [f"  {name}: {check['status']}" for name, check in receipt['checks'].items()]
    return '\n'.join(lines + error_lines(report))


def cli(argv, output=None):
    parser = argparse.ArgumentParser(prog='coldverify doctor', description=__doc__, allow_abbrev=False,
                                     epilog='Exit 0: ready. Exit 1: Python or git is missing or too old, or the receipt is corrupt. '
                                            'Exit 2: bad arguments, or REPO is not a readable Git worktree.')
    return run_cli(parser, DOCTOR_SECTIONS, diagnose, describe, argv, output)


def status_cli(argv, output=None):
    parser = argparse.ArgumentParser(prog='coldverify status', allow_abbrev=False,
                                     description='Summarize offline HEAD, the receipt and the tools on PATH. Reads only, '
                                                 'runs no tests and verifies nothing.',
                                     epilog='Exit 0: status was read; check the receipt for the verdict. Exit 1: git is missing, '
                                            'or the receipt is corrupt. Exit 2: bad arguments, or REPO is not a readable Git worktree.')
    fields = RECEIPT_FIELDS if output is not None else (*RECEIPT_FIELDS, 'checks')
    check = partial(read_status, receipt_fields=fields)
    return run_cli(parser, STATUS_SECTIONS, check, describe_status, argv, output)


def run_cli(parser, sections, check, show, argv, output):
    parser.add_argument('repo', nargs='?', default='.', metavar='REPO', help='Repository to check (default: current directory)')
    parser.add_argument('--json', action='store_true', help='Print one versioned JSON object')
    try:
        args = parser.parse_args(argv)
    except SystemExit as stopped:
        if stopped.code and output is not None:
            output.update(new_report(sections, ok=False),
                          errors=[{'code': 'invalid-arguments', 'message': 'invalid command-line arguments'}])
        raise
    report = check(args.repo)
    if output is None:
        print(show(report))
    else:
        output.update(report)
    return report['exit_code']
