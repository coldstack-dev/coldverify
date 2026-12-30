"""Compare local test runs at two committed Git revisions."""
import argparse
import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
from threading import Event
import time
import tomllib

from generic_verify import discovered, unittest_starts
from prove_evidence import read_evidence
from verify_cache import GIT_VARIABLES


GIT_TIMEOUT = 60


class Incomplete(ValueError):
    pass


@dataclass(frozen=True)
class Plan:
    runner: str
    argv: tuple[str, ...]
    selected_tests: tuple[str, ...] = ()
    engine: str | None = None


@dataclass(frozen=True)
class Outcome:
    status: str
    exit_code: int | None = None
    tests_run: int | None = None
    reason: str | None = None
    cases: dict[str, str] = field(default_factory=dict)


@contextmanager
def process_group(argv, *, env, cwd=None, stderr=subprocess.PIPE):
    with subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=stderr, start_new_session=True) as process:
        try:
            yield process
        finally:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            with suppress(subprocess.TimeoutExpired):
                process.communicate(timeout=1)


def git(root, *args):
    env = {key: value for key, value in os.environ.items() if key not in GIT_VARIABLES}
    argv = ['git', '--no-optional-locks', '--no-replace-objects', '-C', root,
            '-c', 'core.hooksPath=/dev/null', '-c', 'core.warnAmbiguousRefs=true', *args]
    with process_group(argv, env=env) as process:
        stdout, stderr = process.communicate(timeout=GIT_TIMEOUT)
        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def git_output(root, *args):
    result = git(root, *args)
    if result.returncode:
        raise Incomplete(os.fsdecode(result.stderr).strip() or f'git {args[0]} failed')
    return os.fsdecode(result.stdout)


def commit(root, ref):
    result = git(root, 'rev-parse', '--verify', '--end-of-options', ref + '^{commit}')
    if result.returncode or result.stderr:
        raise Incomplete(f'invalid or ambiguous commit ref {ref!r}')
    return result.stdout.decode('ascii').strip()


def merge_base(root, base, head):
    result = git(root, 'merge-base', '--all', base, head)
    bases = result.stdout.decode('ascii').split()
    if result.returncode or len(bases) != 1:
        raise Incomplete('range needs exactly one merge base')
    return bases[0]


def default_base(root, head):
    branch = git(root, 'symbolic-ref', '-q', 'HEAD').stdout.decode().strip()
    remote = git(root, 'symbolic-ref', '-q', 'refs/remotes/origin/HEAD').stdout.decode().strip()
    candidates = [remote] if remote else []
    candidates += [f'refs/{prefix}{name}' for name in ('main', 'master') for prefix in ('remotes/origin/', 'heads/')]
    for ref in candidates if branch else ():
        if git(root, 'show-ref', '--verify', '--quiet', ref).returncode:
            continue
        name = ref.removeprefix('refs/remotes/origin/').removeprefix('refs/heads/')
        if branch != f'refs/heads/{name}':
            return merge_base(root, commit(root, ref), head)
        break
    return commit(root, 'HEAD~1')


def resolve_range(root, revision):
    if revision is None:
        head = commit(root, 'HEAD')
        return default_base(root, head), head
    parts = re.split(r'(\.{2,})', revision)
    if len(parts) != 3 or not parts[0] or not parts[2] or parts[1] not in ('..', '...'):
        raise Incomplete('expected a range in the form BASE..HEAD or BASE...HEAD')
    base, head = commit(root, parts[0]), commit(root, parts[2])
    return (merge_base(root, base, head) if parts[1] == '...' else base), head


def paths(root, *args):
    return sorted(set(git_output(root, *args).split('\0')) - {''})


def remove_worktree(root, checkout):
    result = git(root, 'worktree', 'remove', '--force', '--force', checkout)
    if result.returncode:
        listing = git_output(root, 'worktree', 'list', '--porcelain', '-z')
        registered = [record.split('\0') for record in listing.split('\0\0') if record]
        target = f'worktree {checkout}'
        if any(record[0] == target for record in registered):
            prunable = [record[0] for record in registered if any(line.startswith('prunable ') for line in record)]
            if not checkout.exists() and prunable == [target]:
                dry_run = git(root, 'worktree', 'prune', '--dry-run', '--verbose', '--expire=now')
                candidates = (dry_run.stdout + dry_run.stderr).splitlines()
                if dry_run.returncode == 0 and len(candidates) == 1:
                    git_output(root, 'worktree', 'prune', '--expire=now')
                    if target not in git_output(root, 'worktree', 'list', '--porcelain', '-z').split('\0'):
                        return
            raise Incomplete(f'could not remove temporary worktree: {os.fsdecode(result.stderr).strip()}')


def test_file(path):
    return path.suffix == '.py' and (path.name.startswith('test') or path.stem.endswith('_test'))


def pytest_style(path):
    if path.is_symlink():
        return False
    try:
        tree = ast.parse(path.read_bytes())
    except (SyntaxError, ValueError):
        return False
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith('test'):
            return True
        if isinstance(node, ast.ClassDef) and node.name.startswith('Test') and not node.bases:
            return True
    return False


def npm_test(root):
    package = root / 'package.json'
    if not package.is_file() or package.is_symlink():
        return {}
    config = json.loads(package.read_bytes())
    if not isinstance(config, dict) or not isinstance(config.get('scripts', {}), dict):
        raise Incomplete('package.json must define scripts as an object')
    script = config.get('scripts', {}).get('test')
    if script is not None and not isinstance(script, str):
        raise Incomplete('package.json must define the test script as a string')
    return config


def npm_engine(config):
    script = config.get('scripts', {}).get('test') or ''
    if re.match(r'^\s*node\s+.*--test(?:\s|$)', script):
        return 'node'
    return next((name for name in ('vitest', 'jest') if re.match(rf'^\s*{name}(?:\s|$)', script)), None)


def detect(root, files):
    config = npm_test(root)
    script = config.get('scripts', {}).get('test')
    if script and 'Error: no test specified' not in script:
        engine = npm_engine(config)
        return Plan('vitest' if engine == 'vitest' else 'npm', ('npm', 'test'), engine=engine)
    if any(isinstance(deps, dict) and 'vitest' in deps
           for deps in (config.get('dependencies'), config.get('devDependencies'))):
        return Plan('vitest', ('vitest', 'run'), engine='vitest')
    if 'go.mod' in files:
        return Plan('go', ('go', 'test', '-json', '-count=1', './...'), engine='go')
    if 'Cargo.toml' in files:
        return Plan('cargo', ('cargo', 'test', '--color', 'never'), engine='cargo')
    candidates = [root / name for name in files if test_file(Path(name))]
    if not candidates:
        return None
    pyproject = root / 'pyproject.toml'
    config = tomllib.loads(pyproject.read_text(encoding='utf-8')) if pyproject.is_file() and not pyproject.is_symlink() else {}
    tools = config.get('tool')
    pytest = (isinstance(tools, dict) and 'pytest' in tools or 'pytest.ini' in files or '.pytest.ini' in files
              or any(Path(name).name == 'conftest.py' for name in files))
    starts = unittest_starts(root)
    if pytest or any(not discovered(test.parent, starts) or not test.name.startswith('test')
                     or pytest_style(test) for test in candidates):
        return Plan('pytest', ('python3', '-q', '--color=no'), engine='pytest')
    discovery = tuple(arg for start in starts for arg in (str(start.relative_to(root)), 'test*.py'))
    return Plan('unittest', ('python3', *discovery), engine='discover')


def test_environment():
    env = {key: value for key, value in os.environ.items()
           if key not in (*GIT_VARIABLES, 'PYTHONPATH', 'COLD_VERIFY_JUNIT_DIR', 'COLD_VERIFY_JUNIT_KEY')}
    env.update(CI='true', NO_COLOR='1', GIT_OPTIONAL_LOCKS='0', PYTHONDONTWRITEBYTECODE='1')
    return env


def run_command(argv, root, env, timeout, stopped):
    if stopped.is_set():
        raise Incomplete('interrupted')
    with process_group(argv, cwd=root, env=env, stderr=subprocess.STDOUT) as process:
        deadline = time.monotonic() + timeout
        while not stopped.is_set() and time.monotonic() < deadline:
            try:
                output, _ = process.communicate(timeout=min(0.2, max(0, deadline - time.monotonic())))
                return process.returncode, output.decode(errors='replace')
            except subprocess.TimeoutExpired:
                continue
        raise Incomplete('interrupted' if stopped.is_set() else f'timed out after {timeout:g}s')


def go_targets(root, directories, timeout, stopped):
    code, log = run_command(('go', 'list', '-deps', '-test', '-json', './...'), root,
                            test_environment(), timeout, stopped)
    if code:
        raise Incomplete('Go could not resolve test dependencies')
    decoder = json.JSONDecoder()
    imports = {}
    packages = {}
    while log := log.lstrip():
        package, end = decoder.raw_decode(log)
        log = log[end:]
        name = package['ImportPath'].split(' [', 1)[0]
        deps = imports.setdefault(name, set())
        for field in ('Imports', 'TestImports', 'XTestImports'):
            deps.update(dependency.split(' [', 1)[0] for dependency in package.get(field, ()))
        if package.get('Dir') and not package.get('DepOnly') and not package.get('ForTest'):
            directory = Path(package['Dir']).resolve()
            if directory.is_relative_to(root):
                packages.setdefault(directory.relative_to(root), name)
    if not directories <= packages.keys():
        raise Incomplete('Go could not map all changed package directories')
    affected = {packages[path] for path in directories}
    while extra := {name for name, deps in imports.items() if deps & affected} - affected:
        affected.update(extra)
    return {'.' if path == Path('.') else f'./{path}' for path, name in packages.items() if name in affected}, {
        '.' if path == Path('.') else f'./{path}' for path in packages}


def affected_go(plan, base, head, common, changes, timeout, stopped):
    if any(not name.endswith('.go') or name not in common for name in changes):
        return plan
    directories = {Path(name).parent for name in changes}
    try:
        base_targets, base_packages = go_targets(base, directories, timeout, stopped)
        head_targets, head_packages = go_targets(head, directories, timeout, stopped)
    except (OSError, ValueError, KeyError):
        return plan
    targets = tuple(sorted(base_targets | head_targets))
    if not targets or not set(targets) <= base_packages & head_packages:
        return plan
    return Plan(plan.runner, (*plan.argv[:-1], *targets), targets, plan.engine)


def custom_plan(root, argv):
    executable, *arguments = argv
    name = Path(executable).name
    engine = None
    if re.fullmatch(r'python(?:[0-9.]+)?', name) and arguments[:2] in (['-m', 'pytest'], ['-m', 'unittest']):
        engine = arguments[1]
        argv = [executable, *arguments[2:]]
    elif name in ('pytest', 'py.test'):
        installed = shutil.which(executable)
        python = Path(installed).with_name('python3') if installed else None
        argv = [str(python) if python is not None and python.is_file() else 'python3', *arguments]
        engine = 'pytest'
    elif name == 'npm' and arguments[:1] == ['test']:
        engine = npm_engine(npm_test(root))
    elif name == 'node' and '--test' in arguments:
        engine = 'node'
    elif name == 'go' and arguments[:1] == ['test']:
        engine = 'go'
        if '-json' not in arguments:
            argv = [executable, 'test', '-json', '-count=1', *arguments[1:]]
    elif (name == 'cargo' and arguments[:1] == ['test']) or name in ('vitest', 'jest'):
        engine = name
    return Plan('custom', tuple(argv), engine=engine)


def select_plan(args, base, head, changes, stopped):
    if args.test_command is not None:
        argv = shlex.split(args.test_command)
        if not argv:
            raise Incomplete('--test-command needs an executable')
        return custom_plan(head, argv)
    base_files, head_files = (set(paths(root, 'ls-files', '-z')) for root in (base, head))
    plan = detect(head, sorted(head_files)) or detect(base, sorted(base_files))
    if plan is None:
        raise Incomplete('no test runner detected. Use --test-command to supply one')
    if args.full or not changes:
        return plan
    common = base_files & head_files
    if plan.runner == 'go':
        return affected_go(plan, base, head, common, changes, min(30, args.timeout), stopped)
    return plan


def test_command(plan, root, report, env):
    tool, *arguments = plan.argv
    engine = plan.engine
    if engine in ('pytest', 'unittest', 'discover'):
        adapter = Path(__file__).with_name('prove_python.py').resolve()
        return [tool, str(adapter), engine, str(report), *arguments]
    if engine == 'node':
        reporter = Path(__file__).with_name('prove_node.mjs').resolve()
        env['COLD_PROVE_REPORT'] = str(report)
        option = '--test-reporter=' + str(reporter)
        if Path(tool).name == 'node':
            return [tool, option, *arguments]
        env['NODE_OPTIONS'] = (env.get('NODE_OPTIONS', '') + ' ' + json.dumps(option)).strip()
    if engine in ('vitest', 'jest'):
        if Path(tool).name == 'npm' and '--' not in arguments:
            arguments.append('--')
        support = Path(__file__).resolve().parent
        env['COLD_PROVE_JS_EVENTS'] = str(report.with_suffix('.events.jsonl'))
        if engine == 'vitest':
            preload = '--import=' + (support / 'prove_vitest_preload.mjs').as_uri()
            env['VITEST_FS_MODULE_CACHE_PATH'] = str(report.with_suffix('.vitest-cache'))
            options = ['--reporter=json', '--reporter=coldverify-prove']
        else:
            preload = '--require=' + str(support / 'prove_jest.cjs')
            options = ['--json']
        env['NODE_OPTIONS'] = (env.get('NODE_OPTIONS', '') + ' ' + json.dumps(preload)).strip()
        return [tool, *arguments, *options, f'--outputFile={report}']
    if engine == 'cargo':
        env['CARGO_TARGET_DIR'] = str(root / '.coldverify-cargo-target')
    return plan.argv


def python_environment(root, worktrees, env, engine):
    bootstrap = root.parent / f'{root.name}-python'
    bootstrap.mkdir()
    support = Path(__file__).resolve().parent
    shutil.copyfile(support / 'prove_sitecustomize.py', bootstrap / 'sitecustomize.py')
    support_files = [str(support / name) for name in ('prove_python.py', 'junit_unittest.py', 'unittest_evidence.py')]
    if engine == 'pytest':
        plugin = bootstrap / 'coldverify_prove_pytest.py'
        shutil.copyfile(support / 'prove_python.py', plugin)
        support_files.append(str(plugin))
    sentinel = bootstrap / 'foreign-imports'
    env['PYTHONPATH'] = os.pathsep.join(filter(None, (str(bootstrap), os.environ.get('PYTHONPATH'))))
    env['COLD_PROVE_PYTHON'] = json.dumps([
        str(root), sorted(str(checkout) for checkout in worktrees if checkout != root), str(sentinel),
        support_files,
    ])
    return sentinel


def run_test(root, worktrees, plan, timeout, stopped):
    env = test_environment()
    report = root.parent / f'{root.name}.json'
    sentinel = python_environment(root, worktrees, env, plan.engine)
    argv = test_command(plan, root, report, env)
    try:
        code, log = run_command(argv, root, env, timeout, stopped)
    except OSError as error:
        return Outcome('incomplete', reason=f'could not start {argv[0]!r}: {error.strerror}')
    except Incomplete as error:
        return Outcome('incomplete', reason=str(error))
    if sentinel.exists():
        module = sentinel.read_text(encoding='utf-8').strip().partition('\n')[0]
        return Outcome('incomplete', code, reason=f'Python imported {module!r} from another repository checkout')
    log = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', log)
    try:
        evidence = read_evidence(root, plan.engine, report, log)
    except FileNotFoundError:
        return Outcome('incomplete', code, reason=f'runner did not provide per-test IDs and outcomes (exit {code})')
    except (OSError, ValueError, KeyError, TypeError) as error:
        return Outcome('incomplete', code, reason=str(error))
    observed = dict(sorted(evidence.cases.items()))
    count = sum(status in ('passed', 'failed') for status in observed.values())
    failure = 'failed' in observed.values()
    if code in (1, 101) and failure:
        return Outcome('fail', code, count, evidence.problem, observed)
    problem = evidence.problem or ('runner reported a test setup or runtime error' if 'error' in observed.values() else None)
    if code == 0 and count > 0 and not failure and not problem:
        return Outcome('pass', code, count, cases=observed)
    reason = problem or ('runner reported no executed tests' if count == 0 else 'runner exited inconsistently with its tests')
    return Outcome('incomplete', code, count, f'{reason} (exit {code})', observed)


def compare(args, root, result, stopped):
    if not args.allow_dirty and git_output(root, 'status', '--porcelain', '--untracked-files=all'):
        raise Incomplete('working tree is dirty. Commit the changes or use --allow-dirty to check committed revisions')
    base, head = resolve_range(root, args.range)
    changes = paths(root, 'diff', '--name-only', '--no-renames', '-z', base, head, '--')
    result.update(base_sha=base, head_sha=head, changed_files=changes)
    with tempfile.TemporaryDirectory(prefix='coldverify-prove-') as temp, ExitStack() as cleanup:
        checkouts = [Path(temp).resolve() / name for name in ('base', 'head')]
        for checkout, sha in zip(checkouts, (base, head)):
            if stopped.is_set():
                raise Incomplete('interrupted')
            cleanup.callback(remove_worktree, root, checkout)
            try:
                git_output(root, 'worktree', 'add', '--quiet', '--detach', checkout, sha)
            except subprocess.TimeoutExpired as error:
                raise Incomplete(f'git worktree add timed out after {error.timeout:g}s') from error
        plan = select_plan(args, *checkouts, changes, stopped)
        result.update(runner=plan.runner, selected_tests=list(plan.selected_tests))
        listing = git_output(root, 'worktree', 'list', '--porcelain', '-z')
        worktrees = {Path(entry.removeprefix('worktree ')).resolve()
                     for entry in listing.split('\0') if entry.startswith('worktree ')} | {root}

        def run(checkout):
            return run_test(checkout, worktrees, plan, args.timeout, stopped)

        if args.parallel:
            with ThreadPoolExecutor(max_workers=2) as executor:
                before, after = executor.map(run, checkouts)
        else:
            before, after = map(run, checkouts)
        result.update(base_outcome=asdict(before), head_outcome=asdict(after))
    if stopped.is_set():
        raise Incomplete('interrupted')
    if after.status == 'fail':
        return 'FAIL', 1
    for side, outcome in (('HEAD', after), ('BASE', before)):
        if outcome.status == 'incomplete':
            raise Incomplete(f'{side}: {outcome.reason}')
    if before.status == 'fail':
        matched = [name for name, status in before.cases.items()
                   if status == 'failed' and after.cases.get(name) == 'passed']
        if not matched:
            raise Incomplete('no failed BASE test also ran and passed on HEAD')
        result['reproduced_tests'] = matched
        return 'PROVEN', 0
    return 'PASS_NO_REPRO', int(args.require_repro)


def diff_card(result):
    base = (result['base_sha'] or '?')[:12]
    head = (result['head_sha'] or '?')[:12]
    scope = result['selected_tests']
    selection = f'{len(scope)} selected' if scope else ('explicit command' if result['runner'] == 'custom' else 'full suite')

    def observation(side):
        if (outcome := result[f'{side}_outcome']) is None:
            return 'not run'
        tests, code = outcome['tests_run'], outcome['exit_code']
        return f'{tests if tests is not None else "?"} {"test" if tests == 1 else "tests"}, exit {code if code is not None else "?"}'

    reason = f" ({result['reason']})" if result.get('reason') else ''
    changed = len(result['changed_files'])
    return '\n'.join((
        f"## Coldverify diff proof: {result['verdict']}{reason}",
        f"{base}..{head} | {changed} changed {'file' if changed == 1 else 'files'}",
        f"Runner {result['runner'] or 'unknown'} | {selection if result['runner'] else 'not run'}",
        f"BASE {observation('base')} | HEAD {observation('head')}",
        f"Wall time {result['duration_ms']} ms",
    ))


def cli(argv, output=None):
    parser = argparse.ArgumentParser(prog='coldverify prove', description=__doc__, allow_abbrev=False)
    parser.add_argument('range', nargs='?', metavar='BASE..HEAD',
                        help='Commit range. Three dots use the merge base. Defaults to the branch merge base or HEAD~1..HEAD.')
    parser.add_argument('--test-command', help='Run this argv on each revision. Quote the command as one argument.')
    parser.add_argument('--full', action='store_true', help='Run the full suite with the detected runner')
    order = parser.add_mutually_exclusive_group()
    order.add_argument('--serial', action='store_true', help='Run BASE before HEAD (default)')
    order.add_argument('--parallel', action='store_true', help='Run both revisions at the same time')
    parser.add_argument('--timeout', type=float, default=300, metavar='SECONDS', help='Timeout per test run (default: 300)')
    parser.add_argument('--allow-dirty', action='store_true', help='Compare committed revisions even if the caller has local changes')
    parser.add_argument('--require-repro', action='store_true', help='Exit 1 if both revisions pass')
    parser.add_argument('--json', action='store_true', help='Print a versioned JSON result')
    args = parser.parse_args(argv)
    started = time.monotonic()
    result = dict(verdict='INCOMPLETE', base_sha=None, head_sha=None, changed_files=[], runner=None,
                  selected_tests=[], base_outcome=None, head_outcome=None, reproduced_tests=[])
    stopped = Event()
    with ExitStack() as handlers:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            previous = signal.signal(sig, lambda *_: stopped.set())
            handlers.callback(signal.signal, sig, previous)
        try:
            if not 0 < args.timeout < float('inf'):
                raise Incomplete('--timeout must be a positive, finite number')
            root = git(Path.cwd(), 'rev-parse', '--show-toplevel')
            if root.returncode:
                raise Incomplete('run coldverify prove inside a Git working tree')
            result['verdict'], code = compare(args, Path(os.fsdecode(root.stdout).rstrip('\n')), result, stopped)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            result['reason'] = ' '.join(str(error).splitlines()) if error else 'comparison could not run'
            code = 2
    result['duration_ms'] = round((time.monotonic() - started) * 1000)
    if output is not None:
        output.update(result)
    else:
        print(diff_card(result))
    return code
