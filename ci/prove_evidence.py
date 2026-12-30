"""Read per-test observations from the runners used by prove."""
from dataclasses import dataclass, field
import json
from pathlib import Path
import re


STATUSES = {'passed', 'failed', 'error', 'skipped', 'xfail'}


@dataclass
class Evidence:
    cases: dict[str, str] = field(default_factory=dict)
    problem: str | None = None

    def add(self, identifier, status):
        if not identifier or status not in STATUSES:
            raise ValueError('runner reported an invalid test observation')
        if identifier in self.cases:
            raise ValueError(f'runner reported an ambiguous test ID {identifier!r}')
        self.cases[identifier] = status


def relative_file(root, name):
    path = (root / name).resolve()
    if not path.is_relative_to(root):
        raise ValueError('runner reported a test file outside the worktree')
    return path.relative_to(root).as_posix()


def report_evidence(report):
    data = json.loads(report.read_bytes())
    evidence = Evidence(problem=data.get('problem'))
    for identifier, status in data['cases'].items():
        evidence.add(identifier, status)
    return evidence


def go_evidence(log):
    states = {'pass': 'passed', 'fail': 'failed', 'skip': 'skipped'}
    evidence = Evidence()
    started = set()
    parents = set()
    failed_packages = set()
    packages_with_failure = set()
    for line in log.splitlines():
        if not line.startswith('{'):
            continue
        event = json.loads(line)
        pkg, test, action = event.get('Package'), event.get('Test'), event.get('Action')
        if action == 'build-fail' or event.get('FailedBuild'):
            evidence.problem = 'Go reported a package build failure'
        if not pkg:
            continue
        if test:
            identifier = f'{pkg}::{test}'
            if action == 'run':
                started.add(identifier)
            if action in states:
                if identifier not in started:
                    raise ValueError(f'Go did not report a start for test {identifier!r}')
                started.remove(identifier)
                evidence.add(identifier, states[action])
                parts = test.split('/')
                parents.update(f'{pkg}::' + '/'.join(parts[:i]) for i in range(1, len(parts)))
                if action == 'fail':
                    packages_with_failure.add(pkg)
        elif action == 'fail':
            failed_packages.add(pkg)
    if started or failed_packages - packages_with_failure:
        evidence.problem = evidence.problem or 'Go reported an unfinished test or package failure'
    for identifier in parents & evidence.cases.keys():
        del evidence.cases[identifier]
    return evidence


def cargo_evidence(log):
    states = {'ok': 'passed', 'FAILED': 'failed', 'ignored': 'skipped'}
    header = re.compile(r'^\s*(?:Running (.+?) \(.+\)|Doc-tests (\S+))$')
    observation = re.compile(r'^test (.+) \.\.\. (ok|FAILED|ignored)(?:, .*)?$')
    summary = re.compile(r'^test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored;')
    evidence = Evidence()
    target = None
    seen = False
    cases = []
    for line in log.splitlines():
        if match := header.fullmatch(line):
            if target is not None:
                raise ValueError('Cargo did not complete its previous test target')
            target = match[1] or f'doctest {match[2]}'
        elif target is not None and (match := observation.fullmatch(line)):
            status = states[match[2]]
            evidence.add(f'{target}::{match[1]}', status)
            cases.append(status)
        elif target is not None and (match := summary.match(line)):
            if [cases.count(status) for status in states.values()] != list(map(int, match.groups())):
                raise ValueError('Cargo test observations did not match the target summary')
            seen, target, cases = True, None, []
    if target is not None or not seen:
        evidence.problem = 'Cargo did not report a completed test target'
    return evidence


def js_evidence(root, report, runner):
    data = json.loads(report.read_bytes())
    evidence = Evidence()
    event_file = report.with_suffix('.events.jsonl')
    observations = {}
    if event_file.is_file():
        for line in event_file.read_text(encoding='utf-8').splitlines():
            observation = json.loads(line)
            file = relative_file(root, observation['file'])
            if file in observations:
                raise ValueError(f'{runner} reported duplicate lifecycle evidence for {file}')
            observations[file] = observation

    statuses = {'passed': 'passed', 'failed': 'failed', 'pending': 'skipped',
                'skipped': 'skipped', 'todo': 'xfail', 'disabled': 'skipped'}
    for suite in data['testResults']:
        tests = suite.get('assertionResults', [])
        file = relative_file(root, suite['name'])
        observation = observations.get(file, {})
        errors = set(observation.get('errors', ()))
        failures = set(observation.get('failed', ()))
        expected = set(observation.get('expected', ()))
        if not observation:
            evidence.problem = f'{runner} did not report lifecycle evidence for {file}'
        elif observation.get('suiteError'):
            evidence.problem = f'{runner} reported a suite hook or setup error'
        failed_body = False
        for case in tests:
            name = case['fullName']
            status = statuses.get(case['status'], 'error')
            if name in errors:
                status = 'error'
            elif case.get('failing') or name in expected:
                status = 'xfail'
            elif status == 'failed' and name not in failures:
                status = 'error'
            evidence.add(f'{file}::{name}', status)
            failed_body |= status == 'failed'
        if not evidence.problem and (suite.get('testExecError') or suite.get('status') == 'failed' and not failed_body):
            evidence.problem = f'{runner} reported a suite error or a failure without test-body evidence'
    if data.get('numRuntimeErrorTestSuites') or data.get('unhandledErrors'):
        evidence.problem = f'{runner} reported a suite error'
    return evidence


def read_evidence(root, engine, report, log):
    if engine in ('unittest', 'discover', 'pytest', 'node'):
        return report_evidence(report)
    if engine == 'go':
        return go_evidence(log)
    if engine == 'cargo':
        return cargo_evidence(log)
    if engine in ('vitest', 'jest'):
        return js_evidence(root, report, engine)
    raise ValueError('runner did not provide per-test IDs and outcomes')
