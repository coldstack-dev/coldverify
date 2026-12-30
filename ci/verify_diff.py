"""Compare two receipts, or the two newest archived runs, offline. Reads only, runs no tests and verifies nothing."""
import argparse
import ast
from collections import Counter
import json
import math
from pathlib import Path
import re
from typing import NamedTuple

import verify_doctor as doctor
import verify_history

SECTIONS = ('source', 'verdict', 'regressed', 'summary', 'metadata', 'regressions', 'entries', 'truncated')
CHANGES = ('added', 'removed', 'regressed', 'improved', 'changed', 'unchanged')
SIDES = ('base', 'head')
FIELD_LIMIT = 200
MAX_DURATION = 2 ** 53
FAILED = 2
CHECKS = {'PASS': 0, 'INCOMPLETE': 1, 'FAIL': FAILED}
STEPS = {'pass': 0, 'skip': 1, 'fail': FAILED}
TESTS = {'proof': 0, 'missing-on-base': 0, 'acceptance': 0, 'invariant': 0, 'unchanged': 1, 'unproven': 1, 'flaky': 1,
         'unconfirmed': 1, 'regression': FAILED}
FLOWS = {'proof': 0, 'acceptance': 0, 'deployed': 0, 'unrunnable': 1, 'regression': FAILED}
SEVERITY = {**dict.fromkeys(verify_history.STRATEGIES, 0), **CHECKS, **STEPS, **TESTS, **FLOWS}
HOST_PATH = re.compile(r'''(?x)(?s:
    (?: (?<![\w./]) (?! (?: (?<=\bhttp:) | (?<=\bhttps:) ) //[\w\[] ) /+ [^\s/]
      | (?<![\w.\\]) \\+ [^\s\\"'`]
      | (?<![\w./\\-]) -[\w-]* [/\\]
      | \b[A-Za-z]: [/\\]
      | (?<!\w) ~\S | ~[^\s\d]
      | \b(?i:file): \S
      | [/\\] (?:home|Users) [/\\]
    ) .* )''')


class DiffError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Item(NamedTuple):
    status: str
    command: str | None = None
    duration_ms: int | None = None


class Run(NamedTuple):
    result: str
    metadata: dict
    items: dict


def unique_keys(pairs):
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError('duplicate key')
    return found


def finite(text):
    number = float(text)
    if not math.isfinite(number):
        raise ValueError('not a finite number')
    return number


STRICT_JSON = {'object_pairs_hook': unique_keys, 'parse_float': finite}


def optional_object(owner, name):
    value = owner.get(name)
    if value is not None and not isinstance(value, dict):
        raise ValueError(f'{name} is not an object or null')
    return value or {}


def optional_text(owner, name):
    value = owner.get(name)
    if value is not None and not isinstance(value, str):
        raise ValueError(f'{name} is not a string or null')
    return value


def objects(owner, name, valid):
    values = owner.get(name, [])
    if not isinstance(values, list) or not all(isinstance(value, dict) and valid(value) for value in values):
        raise ValueError(f'{name} is malformed')
    return values


def one_of(value, allowed):
    return isinstance(value, str) and value in allowed


def valid_step(step):
    duration = step.get('duration_ms', 0)
    return (verify_history.text(step.get('step')) and isinstance(step.get('command'), str)
            and one_of(step.get('status'), STEPS) and type(duration) is int and abs(duration) <= MAX_DURATION)


def test_kind(test):
    return test.get('kind', 'proof' if (test.get('base_exit'), test.get('head_exit')) == (1, 0) else 'unproven')


def number_repeats(found):
    """Key items by kind, name and occurrence, because a run can repeat a name."""
    seen, items = Counter(), {}
    for kind, name, item in found:
        seen[kind, name] += 1
        items[kind, name, seen[kind, name]] = item
    return items


def receipt_run(receipt):
    repro, run, flows = (optional_object(receipt, name) for name in ('repro', 'run', 'flows'))
    fingerprint = optional_object(receipt, 'fingerprint')
    if repro and not one_of(repro.get('result'), CHECKS):
        raise ValueError('repro.result is not PASS, FAIL or INCOMPLETE')
    steps = objects(run, 'steps', valid_step)
    tests = objects(repro, 'tests', lambda test: verify_history.text(test.get('name')) and one_of(test_kind(test), TESTS))
    cases = objects(flows, 'flows', lambda flow: verify_history.text(flow.get('name')) and one_of(flow.get('kind'), FLOWS))
    found = [('check', name, Item(status)) for name, (status, _) in receipt['checks'].items()]
    found += [('repro', 'result', Item(repro['result']))] if repro else []
    found += [('step', step['step'], Item(step['status'], step['command'], step.get('duration_ms'))) for step in steps]
    found += [('test', test['name'], Item(test_kind(test))) for test in tests]
    found += [('flow', flow['name'], Item(flow['kind'])) for flow in cases]
    metadata = {'schema_version': receipt['schema_version'], 'commit': receipt['commit'], 'tree': optional_text(receipt, 'tree'),
                'recipe': optional_text(fingerprint, 'recipe'), 'environment': optional_text(fingerprint, 'environment'),
                'repro_base': optional_text(repro, 'base'), 'repro_head': optional_text(repro, 'head'),
                'claim_type': optional_text(repro, 'claim_type'), 'deployed': optional_text(receipt, 'deployed') is not None}
    return Run(receipt['result'], metadata, number_repeats(found))


def archived_run(entry):
    metadata = {name: entry[name] for name in ('archived_at', 'commit', 'tree', 'change_type', 'pull_request')}
    found = sorted({(proof['name'], proof['strategy']) for proof in entry['proofs']})
    return Run(entry['result'], metadata, number_repeats(
        ('flow' if strategy == 'flow' else 'test', name, Item(strategy)) for name, strategy in found))


def load_receipt(root, relative, side):
    """Return the run in a receipt that stays inside root. Raises DiffError and PathEscape."""
    receipt, error = doctor.read_receipt(root, relative, **STRICT_JSON)
    if receipt is None:
        raise DiffError('unreadable-receipt', f"{side} receipt: {error or 'there is no file at that path'}")
    try:
        return receipt_run(receipt)
    except ValueError as problem:
        raise DiffError('unreadable-receipt', f'{side} receipt: the receipt is corrupt: {problem}') from None


def load_file(path, side):
    """Load a receipt the user named. A link, such as .cold/verify-receipt.json, must stay inside the folder that holds it."""
    try:
        return load_receipt(doctor.directory_at(Path(path).parent), Path(path).name, side)
    except doctor.RepositoryError:
        raise DiffError('unreadable-receipt', f'{side} receipt: its folder could not be read') from None
    except doctor.PathEscape:
        raise DiffError('unsafe-path', f'{side} receipt: the path must name a file that stays inside its own folder') from None


def parse_entry(line):
    try:
        entry = json.loads(line.decode('utf-8'), parse_constant=doctor.reject_constant, **STRICT_JSON)
    except (ValueError, RecursionError):
        return None
    return entry if verify_history.valid(entry) else None


def load_archived(repository):
    """Return the two newest archived runs, oldest first. Raises DiffError and PathEscape."""
    common = repository.git_directory('--path-format=absolute', '--git-common-dir')
    if common is None:
        raise DiffError('unreadable-history', 'the Git directory could not be found')
    try:
        data = doctor.read_regular(common, str(verify_history.ARCHIVE), verify_history.ARCHIVE_BYTES)
    except OSError:
        raise DiffError('unreadable-history', 'the history could not be read') from None
    except doctor.PathEscape:
        raise
    except ValueError as problem:
        raise DiffError('unreadable-history', f'the history could not be read: {problem}') from None
    entries = [parse_entry(line) for line in (data or b'').splitlines() if line.strip()]
    readable = len(entries) - entries.count(None)
    if readable < 2:
        raise DiffError('not-enough-history', f'two archived runs are needed and {readable} can be read; run coldverify --ci '
                                              'again, or compare two receipt files')
    if None in entries[-2:]:
        raise DiffError('unreadable-history', 'one of the two newest archived runs is corrupt; compare two receipt files instead')
    return [archived_run(entry) for entry in entries[-2:]]


def classify(base, head):
    if base == head:
        return 'unchanged'
    if base is None:
        return 'added'
    if head is None:
        return 'removed'
    before, after = SEVERITY[base], SEVERITY[head]
    return 'regressed' if after > before and head != 'skip' else 'improved' if after == 0 < before else 'changed'


def entry(key, base, head):
    kind, name, number = key
    timed = base and head and None not in (base.duration_ms, head.duration_ms)
    statuses = base and base.status, head and head.status
    return {'kind': kind, 'name': name, 'number': number, 'base': statuses[0], 'head': statuses[1],
            'change': classify(*statuses), 'command_changed': bool(base and head) and base.command != head.command,
            'duration_delta_ms': head.duration_ms - base.duration_ms if timed else None}


def is_regression(found):
    return found['change'] == 'regressed' or found['change'] == 'added' and SEVERITY[found['head']] == FAILED


def safe(value, limit=doctor.TEXT_LIMIT):
    """Hide secrets, and everything from the first host path on, because a path can contain spaces and quotes."""
    return doctor.clean(value, limit, HOST_PATH)[0] if isinstance(value, str) else value


def compare(source, base, head, limit=None):
    """Return the report. Names are matched before they are redacted; limit caps each list."""
    entries = [entry(key, base.items.get(key), head.items.get(key)) for key in sorted(base.items.keys() | head.items.keys())]
    verdict = entry(('verdict', 'result', 1), Item(base.result), Item(head.result))
    regressions = [found for found in (*entries, verdict) if is_regression(found)]
    counts = Counter(found['change'] for found in entries)
    metadata = {name: {'base': safe(base.metadata[name], FIELD_LIMIT), 'head': safe(value, FIELD_LIMIT),
                       'changed': base.metadata[name] != value} for name, value in head.metadata.items()}
    report = doctor.new_report(SECTIONS)
    report.update(source=source, verdict={name: verdict[name] for name in (*SIDES, 'change')}, regressed=bool(regressions),
                  summary={'total': len(entries), 'regressions': len(regressions), **{name: counts[name] for name in CHANGES},
                           'command_changed': sum(found['command_changed'] for found in entries)},
                  metadata=metadata,
                  regressions=[{name: safe(found[name]) for name in ('kind', 'name', 'number', *SIDES)}
                               for found in regressions[:limit]],
                  entries=[{**found, 'name': safe(found['name'])} for found in entries[:limit]],
                  truncated=limit is not None and max(len(entries), len(regressions)) > limit)
    return report


def fit(report, size, limit):
    """Shorten the lists until size(report) is at most limit."""
    for name in ('entries', 'regressions'):
        while report[name] and size(report) > limit:
            del report[name][len(report[name]) // 2:]
            report['truncated'] = True
    return report


def describe(report):
    lines = ['coldverify diff (read only, verifies nothing)']
    if report['verdict']:
        if report['source'] == 'history':
            lines.append('Compared: the two newest archived runs (the archive has no checks, steps or durations)')
        lines.append('Verdict: {base} -> {head} ({change})'.format(**report['verdict']))
        lines += [f"{name}: {value['base']} -> {value['head']}" for name, value in report['metadata'].items() if value['changed']]
        rows = [('CHANGE', 'KIND', 'BASE', 'HEAD', 'TIME', 'NAME')]
        for found in report['entries']:
            if found['change'] != 'unchanged' or found['command_changed'] or found['duration_delta_ms']:
                delta = found['duration_delta_ms']
                rows.append((found['change'], found['kind'], found['base'] or '-', found['head'] or '-',
                             '-' if delta is None else f'{delta:+d} ms',
                             found['name'] + (f" (#{found['number']})" if found['number'] > 1 else '')
                             + (' (command changed)' if found['command_changed'] else '')))
        if len(rows) > 1:
            widths = [max(map(len, column)) for column in zip(*rows)]
            lines += ['  '.join(cell.ljust(width) for cell, width in zip(row[:-1], widths)) + '  ' + row[-1] for row in rows]
        lines.append('Summary: ' + ', '.join(f"{count} {name.replace('_', ' ')}" for name, count in report['summary'].items()))
        lines.append(f"Regressed: {'yes' if report['regressed'] else 'no'}")
    return '\n'.join(''.join(char if char.isprintable() else '?' for char in line) for line in lines + doctor.error_lines(report))


def diff(receipts, repo, fail_on_regression=False):
    try:
        if receipts:
            report = compare('receipts', *(load_file(path, side) for path, side in zip(receipts, SIDES)))
        else:
            report = compare('history', *load_archived(doctor.Repository(repo)))
    except (DiffError, doctor.RepositoryError, doctor.PathEscape) as error:
        code = {doctor.RepositoryError: 'invalid-repository', doctor.PathEscape: 'unsafe-path'}.get(type(error))
        report = doctor.new_report(SECTIONS)
        doctor.fail(report, 2, code or error.code, str(error))
    if report['regressed'] and fail_on_regression:
        doctor.fail(report, 1, 'regression', 'the head run regressed')
    return report


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        escaped = re.fullmatch(r'(argument [^:]*: ignored explicit argument )(.*)', message)
        super().error(escaped[1] + repr(safe(ast.literal_eval(escaped[2]))) if escaped else safe(message))


def cli(argv, output=None):
    parser = SafeParser(prog='coldverify diff', description=__doc__, allow_abbrev=False,
                        usage='coldverify diff [--json] [--fail-on-regression] [BASE_RECEIPT HEAD_RECEIPT | --repo [REPO]]',
                        epilog='Exit 0: compared. Exit 1: --fail-on-regression found a regression. Exit 2: bad arguments, '
                               'fewer than two archived runs, or a receipt or history that is missing, unsafe or corrupt.')
    parser.add_argument('receipts', nargs='*', metavar='RECEIPT', help='The base receipt, then the head receipt')
    parser.add_argument('--repo', nargs='?', const='.', metavar='REPO',
                        help='Compare the two newest archived runs of REPO (default: current directory)')
    parser.add_argument('--fail-on-regression', action='store_true', help='Exit 1 if the head run regressed')
    parser.add_argument('--json', action='store_true', help='Print one versioned JSON object')
    try:
        args = parser.parse_args(argv)
        if len(args.receipts) not in (0, 2):
            parser.error('give both BASE_RECEIPT and HEAD_RECEIPT, or neither')
        if args.receipts and args.repo is not None:
            parser.error('--repo compares archived runs and cannot be combined with receipt files')
    except SystemExit as stopped:
        if stopped.code and output is not None:
            report = doctor.new_report(SECTIONS)
            doctor.fail(report, 2, 'invalid-arguments', 'invalid command-line arguments')
            output.update(report)
        raise
    report = diff(args.receipts, '.' if args.repo is None else args.repo, args.fail_on_regression)
    if output is None:
        print(describe(report))
    else:
        output.update(report)
    return report['exit_code']
