import ast
import base64
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from datetime import datetime
from functools import partial
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
import zlib

from evidence_bundle import CURRENT, RECEIPT_JSON, RECEIPT_MD, REPRO_PATH, RUN_DIRECTORY, RUNS, BundleError, published_directory, read_file
from verify_context import SECRET_NAME, coldbox_guest, lock, redact
import evidence_export
import signed_receipt as signed
import verify_backend
import verify_cache
import verify_criteria
import verify_flows
import verify_history
import verify_repro
import verify_trace

RECEIPT_PARTIAL = RECEIPT_JSON.with_suffix('.json.partial')
SCHEMA_VERSION = 10
CLAIM = re.compile(r'^##[ \t]+Claim[ \t]*\r?\n(.*?)(?=^##[ \t]|\Z)', re.MULTILINE | re.DOTALL | re.IGNORECASE)
CODES = {'PASS': 0, 'INCOMPLETE': 2}
BUILDER = re.compile(r'^[ \t]*Builder-Model:[ \t]*(\S+)[ \t]*\r?$', re.MULTILINE | re.IGNORECASE)
CLAIM_TYPE = re.compile(r'^[ \t]*Claim-Type\b(.*)$', re.MULTILINE | re.IGNORECASE)
CLAIM_TYPE_VALUE = re.compile(r'[ \t]*:[ \t]*(\S+)[ \t]*\r?')
CLAIM_TYPES = ('bugfix', 'feature', 'refactor', 'docs', 'config')
NO_PULL_REQUEST = ('no pull requests found', 'no git remotes found')
RECIPES = ':(glob).fleet/verify.*'
RISK_CONFIG = '.fleet/risk.json'
SKIP = re.compile(r'[.@](?:skip|skipif|skipIf|skipUnless|skipTest|xfail|expectedFailure)\b|\bSkipTest\b|\bx(?:it|describe|test)\s*\(')
ASSERTING = ('assert', 'fail', 'raises')
RECEIPT_CHECK = signed.CHECK_NAME
LEGACY_RECEIPT_CHECK = 'coldverify receipt'
ATTACHED = re.compile(r'^Coldverify-Receipt:[ \t]*(?:https://\S+/runs/)?(\d+)[ \t\r]*$', re.MULTILINE)
CHECK_TEXT_LIMIT = 65535
REASON_LIMIT = 1000
CLAIM_DISPLAY_LIMIT = 8000
CRITERIA_CHECK = 'coldverify criteria'
RECEIPT_AUTHOR = 'github-actions[bot]'
REPRO_BLOCK = '<!-- coldverify repro: '
STRICT_HEADER = re.compile(r'## coldverify [A-Z]+\n')
REPRO_BLOCK_LIMIT = 20000
MAX_PROOFS = 200
MAX_PROOF_NAME = 300
HOST_PROOF = re.compile(r'`((?:[\w-][\w.-]*/)*([A-Za-z_]\w*)\.py)::([A-Za-z_]\w*\.[A-Za-z_]\w*)`', re.ASCII)
INFORMATIONAL = ('Informational only: nothing may require or gate on this check until a publisher that other workflows '
                 'cannot imitate exists. The host resolves the builder from a T3 pull request link.')
FLEET_VERIFY = Path(__file__).with_name('fleet-verify.sh')
SCHEMA = Path(__file__).with_name('verify-receipt.schema.json')


class PullRequestUnknown(Exception):
    pass


class HostInputs(Exception):
    pass


class GitHubError(Exception):
    pass


def builders_from(body):
    return BUILDER.findall(body or '')


def builder_set(models):
    return sorted({model.lower() for model in models})


def claim_type_from(body):
    found = CLAIM_TYPE.findall(body or '')
    if len(found) > 1:
        raise HostInputs('the PR description has more than one "Claim-Type:" line')
    if not found:
        return None
    value = CLAIM_TYPE_VALUE.fullmatch(found[0])
    if not value or value[1] not in CLAIM_TYPES:
        raise HostInputs(f'"Claim-Type{clip(found[0])[:80]}" must be "Claim-Type: " and one of {", ".join(CLAIM_TYPES)}')
    return value[1]


def pr_body(root, number):
    try:
        query = subprocess.run(['gh', 'pr', 'view', str(number), '--json', 'body'], cwd=root, text=True,
                               capture_output=True, env=verify_repro.clean_environment(), check=False)
    except FileNotFoundError:
        raise GitHubError('gh is not installed') from None
    if query.returncode:
        raise GitHubError(verify_repro.excerpt(query.stderr) or f'gh exited {query.returncode}')
    try:
        body = json.loads(query.stdout)['body']
    except (KeyError, TypeError, ValueError):
        body = None
    if not isinstance(body, str):
        raise GitHubError(f'gh pr view {number} returned no PR body')
    return body


def claim_from(body):
    match = CLAIM.search(body or '')
    return match[1].strip() if match else ''


def has_typed_claim(body):
    sections = CLAIM.findall(body)
    return len(sections) == 1 and any(line.strip() and not (CLAIM_TYPE.fullmatch(line) or BUILDER.fullmatch(line))
                                      for line in sections[0].splitlines())


def has_no_remote(root):
    try:
        remotes = subprocess.run(['git', '-C', str(root), 'remote'], capture_output=True, text=True,
                                 env=verify_repro.clean_environment(), check=False)
    except OSError:
        return False
    return remotes.returncode == 0 and not remotes.stdout.strip()


def pull_request(root):
    event = os.environ.get('GITHUB_EVENT_PATH')
    if event and verify_repro.pr_event_applies(root):
        pull = json.loads(Path(event).read_text(encoding='utf-8')).get('pull_request')
        return (pull['number'], pull.get('body') or '') if pull else None
    if not os.environ.get('GH_REPO') and not verify_repro.pr_event_applies(root) and has_no_remote(root):
        return None
    try:
        query = subprocess.run(['gh', 'pr', 'view', '--json', 'number,body'], cwd=root, text=True,
                               capture_output=True, env=verify_repro.clean_environment(), check=False)
    except FileNotFoundError:
        raise PullRequestUnknown('gh is not installed') from None
    if query.returncode:
        if any(message in query.stderr.lower() for message in NO_PULL_REQUEST):
            return None
        raise PullRequestUnknown(verify_repro.excerpt(query.stderr) or f'gh pr view exited {query.returncode}')
    pull = json.loads(query.stdout)
    return pull['number'], pull.get('body') or ''


def clear(root):
    for path in (REPRO_PATH, verify_trace.RESULT_PATH, verify_flows.EVIDENCE, RECEIPT_PARTIAL):
        (Path(root) / path).unlink(missing_ok=True)
    shutil.rmtree(Path(root) / verify_flows.ARTIFACTS, ignore_errors=True)


def read(path):
    return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else None


def proved(test, claim_type=None):
    if claim_type in verify_repro.TYPED_PROOFS:
        return verify_repro.typed_proof(claim_type, test)
    if claim_type == 'bugfix':
        return (test.get('kind', 'proof'), test.get('base_exit'), test.get('head_exit')) == ('proof', 1, 0)
    if 'kind' in test:
        return test['kind'] in ('proof', 'missing-on-base')
    return test['base_exit'] == 1 and test['head_exit'] == 0


def repro_check(code, evidence):
    evidence = evidence or {}
    if code == 0:
        claim_type = evidence.get('claim_type')
        tests = evidence.get('tests', [])
        if claim_type in verify_repro.TYPED_PROOFS:
            count = sum(verify_repro.typed_proof(claim_type, test) for test in tests)
            if (evidence.get('result') != 'PASS' or evidence.get('opt_out_reason') or not count
                    or any(verify_repro.incompatible_test(claim_type, test) for test in tests)):
                return 'INCOMPLETE', f'replay does not establish the required {claim_type} proof'
        if claim_type == 'refactor':
            return 'PASS', f'{count} invariant tests passed on both revisions and ran changed Python lines on head'
        if claim_type == 'config':
            return 'PASS', f'{count} tests failed with base config and passed with head config in the same checkout'
        proofs = sum(proved(test, claim_type) for test in tests)
        if claim_type == 'bugfix' and not proofs:
            return 'INCOMPLETE', 'no assertion failure on base was reproduced and passed on head'
        return 'PASS', f"{proofs} repro tests failed on base and passed on head"
    if code == 2:
        if evidence.get('opt_out_reason'):
            return 'INCOMPLETE', 'repro opted out: ' + evidence['opt_out_reason']
        return 'INCOMPLETE', 'repro: ' + verify_repro.excerpt(evidence.get('error', 'nothing reproduced the claim'))
    if evidence.get('error'):
        return 'FAIL', 'repro: ' + verify_repro.excerpt(evidence['error'])
    if any(map(proved, evidence.get('tests', []))):
        return 'FAIL', 'repro has proof but a selected test regressed'
    return 'FAIL', 'repro tests did not fail on base and pass on head'


def recipe_change(root, base, head, *, typed=False):
    try:
        fork = verify_repro.git(root, 'merge-base', base, head).decode().strip()
        changed = verify_repro.git(root, 'diff', '--name-only', '--no-renames', '-z', fork, head, '--', RECIPES)
        listing = verify_repro.git(root, 'ls-tree', '-r', '-z', head, '--', '.fleet')
        dirty = verify_repro.git(root, 'status', '--porcelain', '-z', '--untracked-files=all', '--', RECIPES)
    except subprocess.CalledProcessError as error:
        return 'could not compare the verify recipe with base: ' + verify_repro.excerpt((error.stderr or b'').decode(errors='replace'))
    if dirty.strip(b'\0'):
        return 'recipe has uncommitted changes; needs review: ' + ', '.join(
            entry[3:] for entry in dirty.decode(errors='replace').split('\0') if entry[3:])
    entries = [entry.split('\t', 1) for entry in listing.decode(errors='replace').split('\0') if entry]
    links = [path for mode, path in entries if mode.startswith('120000 ') and (path == '.fleet' or path.startswith('.fleet/verify.'))]
    if links:
        return 'recipe is a symlink; needs review: ' + ', '.join(links)
    changed = [path for path in changed.decode().split('\0') if path]
    recipes = [path for _, path in entries if path.startswith('.fleet/verify.')]
    return 'recipe changed; needs review: ' + ', '.join(changed) if changed and (recipes or typed) else None


def assertions(function):
    found = Counter()

    def visit(node, context):
        name = getattr(getattr(node, 'func', None), 'attr', None) or getattr(getattr(node, 'func', None), 'id', '')
        if isinstance(node, ast.Assert) or isinstance(node, ast.Call) and name.startswith(ASSERTING):
            found[(context, ast.dump(node, include_attributes=False))] += 1
        header = type(node).__name__ + ''.join(ast.dump(value, include_attributes=False)
                                               for _, value in ast.iter_fields(node) if isinstance(value, ast.AST))
        for field, value in ast.iter_fields(node):
            for child in value if isinstance(value, list) else [value]:
                if isinstance(child, ast.AST):
                    visit(child, context + ((header, field),))

    for statement in function.body:
        visit(statement, ())
    return found


def test_cases(source):
    cases = verify_repro.test_functions(source)
    for node in ast.parse(source).body:
        if isinstance(node, ast.ClassDef) and node.name.startswith('Test'):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith('test'):
                    cases.setdefault(f'{node.name}.{item.name}', item)
    return cases


def marked_lines(text):
    return Counter(line.strip() for line in text.splitlines() if SKIP.search(line))


def exits(function):
    return sum(isinstance(node, (ast.Return, ast.Break, ast.Continue)) for node in ast.walk(function))


def skips(node):
    return len(SKIP.findall(ast.unparse(node)))


def expected_literals(cases, common):
    values = defaultdict(list)
    for name, function in cases.items():
        for statement in function.body:
            if isinstance(statement, ast.Assert):
                expr = statement.test
                if not isinstance(expr, ast.Compare) or len(expr.ops) != 1 or not isinstance(expr.ops[0], ast.Eq):
                    continue
                operands = (expr.left, expr.comparators[0])
            elif isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
                call = statement.value
                if ast.unparse(call.func) != 'self.assertEqual' or len(call.args) != 2 or call.keywords:
                    continue
                operands = call.args
            else:
                continue
            for subject, expected in (operands, operands[: :-1]):
                if not isinstance(subject, (ast.Name, ast.Attribute, ast.Subscript, ast.Call)):
                    continue
                target = ast.unparse(subject)
                literals = [(target, expected)]
                if isinstance(expected, ast.Dict):
                    keys = [k.value for k in expected.keys if isinstance(k, ast.Constant) and type(k.value) is str]
                    if len(set(keys)) != len(expected.keys):
                        continue
                    literals = [(f'{target}[{key!r}]', value) for key, value in zip(keys, expected.values)]
                group = name if name in common else name.rpartition('.')[0] + ':' ':'
                for target, value in literals:
                    if isinstance(value, ast.Constant) and type(value.value) in (str, int):
                        values[group, target].append((name, value))
    return values


def differs_only_in_reported_literals(before, after, pairs):
    if type(before) is not type(after):
        return False
    if isinstance(before, ast.AST):
        return (before, after) in pairs or all(
            differs_only_in_reported_literals(getattr(before, key, None), getattr(after, key, None), pairs)
            for key in before._fields)
    if isinstance(before, list):
        return len(before) == len(after) and all(
            differs_only_in_reported_literals(left, right, pairs) for left, right in zip(before, after))
    return before == after


def assertion_replacements(path, old, new, changed_cases):
    common = old.keys() & new.keys()
    before = expected_literals(old, common)
    after = expected_literals(new, common)
    details = []
    pairs = defaultdict(set)
    for key in sorted(before.keys() & after.keys()):
        if len(before[key]) != 1 or len(after[key]) != 1:
            continue
        old_case, previous = before[key][0]
        new_case, current = after[key][0]
        if old_case not in changed_cases or type(previous.value) is not type(current.value) or previous.value == current.value:
            continue
        cases = old_case if old_case == new_case else f'{old_case} -> {new_case}'
        subject = key[1]
        values = '[REDACTED] -> [REDACTED]' if SECRET_NAME.search(subject) else f'{previous.value!r} -> {current.value!r}'
        detail = f'{subject} expected {values}'
        details.append(f'replaced assertion (for review) in {path}::{cases}: ' + verify_repro.excerpt(redact(detail)))
        if old_case == new_case:
            pairs[old_case].add((previous, current))
    fully_described = {name for name, literals in pairs.items()
                       if differs_only_in_reported_literals(old[name], new[name], literals)}
    return details, fully_described


def weakened_file(path, before, after):
    skip = f'skip or xfail marker added in {path}'
    reasons = [skip] if marked_lines(after) - marked_lines(before) else []
    if not path.endswith('.py') or not before:
        return reasons
    try:
        old, new = test_cases(before), test_cases(after)
    except (SyntaxError, ValueError) as error:
        return reasons + [f'could not read the test cases in {path}: {error}']
    if not reasons and any(skips(new[name]) > skips(old[name]) for name in old.keys() & new.keys()):
        reasons.append(skip)
    deleted = sorted(old.keys() - new.keys())
    if deleted:
        reasons.append(f'test cases deleted in {path}: ' + ', '.join(deleted))
    loosened = sorted(name for name in old.keys() & new.keys() if assertions(old[name]) - assertions(new[name]) or exits(new[name]) > exits(old[name]))
    if deleted or loosened:
        details, fully_described = assertion_replacements(path, old, new, set(deleted + loosened))
        reasons.extend(details)
        loosened = [name for name in loosened if name not in fully_described]
    if loosened:
        reasons.append(f'assertions of existing tests changed in {path}: ' + ', '.join(loosened))
    return reasons


def is_test(path):
    return bool(verify_repro.TEST_PATH.search(path)) or Path(path).name == 'conftest.py'


def weakened_tests(root, base, head, *, typed=False):
    try:
        fork = verify_repro.git(root, 'merge-base', base, head).decode().strip()
        listing = verify_repro.git(root, 'diff', '--name-status', '--find-renames', '-z', fork, head).decode().split('\0')
        reasons = []
        index = 0
        while index < len(listing) and listing[index]:
            status, old = listing[index], listing[index + 1]
            new = listing[index + 2] if status[0] in 'RC' else old
            index += 3 if status[0] in 'RC' else 2
            if not is_test(old) and not is_test(new):
                continue
            if status == 'D' or not is_test(new):
                reasons.append(f'test file deleted: {old}')
                continue
            if typed and status != 'A' and (not new.endswith('.py') or Path(new).name in ('conftest.py', '__init__.py')):
                reasons.append(f'cannot establish that the test or test setup was preserved: {new}')
                continue
            before = '' if status == 'A' else verify_repro.git(root, 'show', f'{fork}:{old}').decode(errors='replace')
            reasons += weakened_file(new, before, verify_repro.git(root, 'show', f'{head}:{new}').decode(errors='replace'))
        return reasons
    except subprocess.CalledProcessError as error:
        return ['could not compare the tests with base: ' + verify_repro.excerpt((error.stderr or b'').decode(errors='replace'))]


def claim_change(root, claim, pull):
    if not pull:
        return None
    try:
        body = pr_body(root, pull[0])
    except GitHubError as error:
        return f'could not re-read the claim of PR #{pull[0]}: {error}'
    if claim_from(body) != claim or len(CLAIM.findall(body)) != len(CLAIM.findall(pull[1] or '')):
        return f'the claim differs from the "## Claim" section of PR #{pull[0]}; rerun coldverify on the current claim'
    if builders_from(body) != builders_from(pull[1]):
        return f'the Builder-Model lines of PR #{pull[0]} changed during the run; rerun coldverify on the current description'
    if CLAIM_TYPE.findall(body) != CLAIM_TYPE.findall(pull[1] or ''):
        return f'the Claim-Type line of PR #{pull[0]} changed during the run; rerun coldverify on the current description'
    return None


def tamper_check(root, repro, claim, pull):
    base, head = (repro or {}).get('base'), (repro or {}).get('head')
    if base and head:
        typed = repro.get('claim_type') in verify_repro.TYPED_PROOFS
        reasons = [recipe_change(root, base, head, typed=typed), flow_change(root, base, head),
                   *weakened_tests(root, base, head, typed=typed)]
    else:
        reasons = ['could not compare the change with base: the repro gate recorded no base and head']
    reasons = [reason for reason in [*reasons, claim_change(root, claim, pull)] if reason]
    return ('INCOMPLETE', '; '.join(reasons)) if reasons else ('PASS', 'no tests weakened, recipe and claim unchanged')


def risk_patterns(text):
    config = json.loads(text)
    if not (isinstance(config, dict) and set(config) == {'high'} and isinstance(config['high'], list)):
        raise ValueError('it must be an object with only a "high" list of path globs')
    bad = [pattern for pattern in config['high'] if not (isinstance(pattern, str) and pattern.strip() and not pattern.startswith(':'))]
    if bad:
        raise ValueError('every "high" entry must be a non-empty path glob not starting with ":", not ' + json.dumps(bad[0]))
    return config['high']


def risk_tier(root, repro):
    base, head = (repro or {}).get('base'), (repro or {}).get('head')
    if not (base and head):
        return None, 'could not tell the risk tier: the repro gate recorded no base and head'
    try:
        fork = verify_repro.git(root, '--no-replace-objects', 'merge-base', base, head).decode().strip()
        configs = [commit for commit in dict.fromkeys((fork, base))
                   if verify_repro.git(root, '--no-replace-objects', 'ls-tree', commit, '--', RISK_CONFIG).strip()]
        patterns = sorted({pattern for commit in configs
                           for pattern in risk_patterns(verify_repro.git(root, '--no-replace-objects', 'show',
                                                                        f'{commit}:{RISK_CONFIG}'))})
        changed = verify_repro.git(root, '--no-replace-objects', 'diff', '--name-only', '--no-renames', '-z', fork, head, '--',
                                   RISK_CONFIG, *[':(glob)' + pattern for pattern in patterns])
    except subprocess.CalledProcessError as error:
        return None, 'could not tell the risk tier: ' + verify_repro.excerpt((error.stderr or b'').decode(errors='replace'))
    except ValueError as error:
        return None, f'could not tell the risk tier: {RISK_CONFIG} at base is invalid: {verify_repro.excerpt(error)}'
    matched = sorted(path for path in changed.decode(errors='replace').split('\0') if path)
    return {'tier': 'high' if matched else 'normal', 'config': RISK_CONFIG if configs else None,
            'matched': matched, 'signoff': None}, None


def risk_check(root, repro, checks):
    risk, error = risk_tier(root, repro)
    if error:
        return ('INCOMPLETE', error), None
    if risk['tier'] == 'normal':
        return None, risk
    if combine(checks)[0] != 'PASS':
        return ('INCOMPLETE', f"high risk ({', '.join(risk['matched'])}): no sign-off sought until every other check passes"), risk
    return ('INCOMPLETE', f"high risk ({', '.join(risk['matched'])}): protected sign-off is required from the trusted host"), risk


def flow_change(root, base, head):
    try:
        fork = verify_repro.git(root, 'merge-base', base, head).decode().strip()
        listing = verify_repro.git(root, 'diff', '--name-status', '--no-renames', '-z', fork, head, '--', verify_flows.FLOWS)
    except subprocess.CalledProcessError as error:
        return 'could not compare the flows with base: ' + verify_repro.excerpt((error.stderr or b'').decode(errors='replace'))
    entries = listing.decode(errors='replace').split('\0')
    changed = [path for status, path in zip(*[iter(entries)] * 2) if status != 'A']
    return 'flow changed; needs review: ' + ', '.join(changed) if changed else None


GUEST_CRITERIA = ('criteria not evaluated in a CI guest, so this verdict does not cover them; '
                  'see the "coldverify criteria" check on the PR head')
GUEST_BUILDER = ('the builder identity was not checked: neither --builder-model nor the PR\'s "Builder-Model:" lines were '
                 'compared with a record the author cannot write')


def combine(checks):
    if tuple(checks.get('criteria') or ()) == ('INCOMPLETE', verify_criteria.GUEST) and coldbox_guest():
        result, reason = combine({name: check for name, check in checks.items() if name != 'criteria'})
        return result, f'{reason}; {GUEST_CRITERIA}; {GUEST_BUILDER}'
    for wanted in ('FAIL', 'INCOMPLETE'):
        reasons = [reason for result, reason in checks.values() if result == wanted]
        if reasons:
            return wanted, '; '.join(reasons)
    return 'PASS', '; '.join(reason for _, reason in checks.values())


def revision(root, name):
    found = subprocess.run(['git', '-C', str(root), 'rev-parse', name], text=True, capture_output=True,
                           env=verify_repro.clean_environment(), check=False)
    return found.stdout.strip() if found.returncode == 0 else None


def environment(repro, run=None):
    guest = coldbox_guest()
    host = guest or platform.node()
    ran_on = (repro or {}).get('host', host)
    try:
        configured = verify_backend.configured()
    except verify_backend.Unavailable:
        configured = None
    backend = (run or {}).get('backend') or (repro or {}).get('backend') or configured or ('local' if ran_on.casefold() == host.casefold() else 'ssh:' + ran_on)
    return {'host': host, 'os': platform.platform(), 'python': platform.python_version(), 'backend': backend,
            'isolation': 'coldbox-guest' if guest and backend == 'local' else verify_backend.isolation(backend),
            'guest_id': platform.node() if guest else None}


def fingerprint(root, repro, verifier, env=None):
    found = environment(repro)
    try:
        suite = verify_backend.configured()
    except verify_backend.Unavailable:
        suite = None
    variables = {name: None if SECRET_NAME.search(name) else value
                 for name, value in (os.environ if env is None else env).items() if name not in ('_', 'OLDPWD')}
    setting = {**{key: found[key] for key in ('host', 'os', 'python', 'backend', 'isolation')}, 'verifier': verifier,
               'suite_backend': suite, 'variables': variables}
    known = verifier['commit'] and not verifier['commit'].endswith('-dirty')
    recipes = {**verify_cache.recipe_contents(root), 'coldverify:ci/fleet-verify.sh': FLEET_VERIFY.read_bytes()}
    return {'tree': verify_cache.tree_sha(root), 'recipe': verify_cache.inputs_hash(recipes, 'recipe'),
            'environment': hashlib.sha256(json.dumps(setting, sort_keys=True).encode()).hexdigest() if known else None}


def valid_result(run):
    try:
        from jsonschema import Draft202012Validator
    except ImportError:
        return False
    definitions = json.loads(SCHEMA.read_text(encoding='utf-8'))['$defs']
    return Draft202012Validator({'$defs': definitions, '$ref': '#/$defs/result'}).is_valid(run)


def reuse(root, wanted, pull, claim):
    root = Path(root)
    risk, error = risk_tier(root, read(root / REPRO_PATH))
    if error or risk['tier'] != 'normal' or not all(wanted.values()):
        return None
    try:
        current = live_pull(root, pull[0]) if pull else None
        if current is None or revision(root, 'HEAD') != current['headRefOid']:
            return None
        runs = published_runs(root, current['headRefOid'], current['body'])
    except (GitHubError, KeyError, TypeError):
        return None
    digest = claim_digest(claim)
    for run in runs:
        try:
            if distrust(run) or run.get('external_id') != wanted['tree']:
                continue
            prior = read_signed(root, run, current, wanted['tree'])
            if receipt_mismatch(prior, current):
                continue
        except (GitHubError, KeyError, TypeError, ValueError):
            continue
        tests = prior.get('run') if isinstance(prior, dict) else None
        if (isinstance(tests, dict) and prior.get('schema_version') == SCHEMA_VERSION and prior.get('fingerprint') == wanted
                and isinstance(prior.get('claim'), str) and claim_digest(prior['claim']) == digest
                and tests.get('result') == 'PASS' and valid_result(tests)):
            url = run.get('html_url')
            reused = {**tests, 'reason': f"reused from {url}: {tests.get('reason')}", 'reused_from': url}
            (root / verify_trace.RESULT_PATH).write_text(json.dumps(reused, indent=2) + '\n', encoding='utf-8')
            print(f"TESTS PASS: {reused['reason']}", flush=True)
            return url
    return None


def procedure(command, repro, run, flows=None, sides=('base', 'head')):
    steps = [{'step': 'coldverify', 'command': shlex.join(command)}]
    for test in (repro or {}).get('tests', []):
        steps += [{'step': f"repro {side} {test['name']}", 'command': command}
                  for side, command in zip(('base', 'head'), test.get('commands', []))]
    steps += [{'step': step['step'], 'command': step['command']} for step in (run or {}).get('steps', [])]
    for flow in (flows or {}).get('flows', []):
        steps += [{'step': f"flow {side} {flow['name']}", 'command': command} for side, command in zip(sides, flow['commands'])]
    return steps


def artifacts(root):
    paths = [REPRO_PATH, verify_trace.RESULT_PATH, verify_flows.EVIDENCE]
    paths += sorted(path.relative_to(root) for path in (root / verify_flows.ARTIFACTS).rglob('*') if path.is_file())
    return [{'path': path.as_posix(), 'sha256': hashlib.sha256((root / path).read_bytes()).hexdigest()}
            for path in paths if (root / path).is_file()]


def summarize(receipt):
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if not summary:
        return
    text = markdown(receipt)
    if private_repository():
        text += '\n<details><summary>Evidence package (verify-receipt.json)</summary>\n\n```json\n' + \
                json.dumps(receipt, indent=2) + '\n```\n\n</details>\n'
    with open(summary, 'a', encoding='utf-8') as stream:
        stream.write(text)


def private_repository():
    try:
        event = json.loads(Path(os.environ.get('GITHUB_EVENT_PATH', '')).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    return isinstance(event, dict) and (event.get('repository') or {}).get('private') is True


def markdown_field(value, *, code=False, limit=None):
    text = ' '.join(redact(str(value)).split())
    if limit is not None and len(text) > limit:
        half = limit // 2
        text = text[:half] + ' … ' + text[-half:]
    if code and text and not any(char in text for char in '`|'):
        return f'`{text}`'
    text = re.sub(r'[\\`*_\[\]<>#&|~]', lambda match: '\\' + match[0], text)
    return re.sub(r'^(\d*)([-+=.)])', r'\1\\\2', text)


def markdown_code(value):
    return markdown_field(value, code=True)


def risk_line(risk):
    if not risk:
        return 'Risk: unknown'
    line = f"Risk: {risk['tier']}" + (f" ({', '.join(risk['matched'])})" if risk['matched'] else '')
    signoff = risk['signoff']
    if signoff:
        line += f"; {signoff['model']} {'signed off' if signoff['approved'] else 'did not sign off'}: {signoff['reason']}"
    return markdown_field(line)


def suggestion_line(suggestion):
    if not suggestion:
        return 'Suggestion: none (no earlier PASS in the receipt archive changed these paths)'
    return (f"Suggestion: {verify_history.described(suggestion, markdown_code)}; {'used' if suggestion['used'] else 'not used'} here. "
            'A suggestion never changes the verdict.')


def check_rows(checks):
    return [f'| {markdown_field(name)} | {markdown_field(result)} | {markdown_field(reason)} |'
            for name, (result, reason) in checks.items()]


def criterion_rows(criteria):
    return [f"| {markdown_field(criterion['id'])}: {markdown_field(criterion['text'])} | "
            f"{', '.join(map(markdown_code, criterion['covered_by'])) or '**no proof test**'} |" for criterion in criteria]


def deployed_markdown(receipt):
    contact = receipt['flows'].get('contact')
    reached = (f"Target contact: {contact['established_by']} ({contact['probe']}); "
               f"flow contact with the target is {contact['flow_contact']}" if contact else
               'Target contact: not established, so no flow ran against the target')
    lines = [f"## coldverify {receipt['result']} against {markdown_code(receipt['deployed'])}", '',
             markdown_field(receipt['reason']), '', markdown_field(reached), '',
             f"Commit: {markdown_code(receipt['commit'])}" + (' (its flows ran against the deployed target)' if receipt['flows']['flows'] else ''), '',
             markdown_field(f"Verifier: coldverify {receipt['verifier']['version']} ({receipt['verifier']['commit'] or 'unknown commit'}) "
                            f"on {receipt['environment']['host']}"), '', '### Claim', '',
             markdown_field(receipt['claim'] or '', limit=CLAIM_DISPLAY_LIMIT) or '_none stated_', '',
             '### Checks', '', '| check | result | why |', '| --- | --- | --- |']
    lines += check_rows(receipt['checks'])
    lines += ['', '### Flows', '', '| flow | exit | kind |', '| --- | ---: | --- |']
    lines += [f"| {markdown_code(flow['name'])} | {flow['head_exit']} | {flow['kind']} |" for flow in receipt['flows']['flows']]
    return '\n'.join(lines) + '\n'


def markdown(receipt):
    text = receipt_markdown(receipt)
    return text + f"\nRun: `{receipt['run_id']}`\n" if 'run_id' in receipt else text


def receipt_markdown(receipt):
    if receipt.get('deployed'):
        return deployed_markdown(receipt)
    lines = [f"## coldverify {receipt['result']}", '', markdown_field(receipt['reason']), '',
             f"Commit: {markdown_code(receipt['commit'])}", '', f"Tree: {markdown_code(receipt['tree'])}", '',
             markdown_field(f"Verifier: coldverify {receipt['verifier']['version']} ({receipt['verifier']['commit'] or 'unknown commit'}) "
                            f"on {receipt['environment']['host']} ({receipt['environment']['isolation']})"), '', risk_line(receipt['risk']), '',
             suggestion_line(receipt.get('suggestion')), '', '### Claim', '',
             markdown_field(receipt['claim'] or '', limit=CLAIM_DISPLAY_LIMIT) or '_none stated_', '',
             '### Acceptance criteria', '']
    if receipt['acceptance_criteria']:
        lines += ['| criterion | covered by |', '| --- | --- |']
        lines += criterion_rows(receipt['acceptance_criteria'])
    else:
        lines.append('None derived.')
    lines += ['', '### Checks', '', '| check | result | why |', '| --- | --- | --- |']
    lines += check_rows(receipt['checks'])
    repro = receipt['repro'] or {}
    lines += ['', '### Repro (at least one proof required)', '']
    if repro.get('tests'):
        lines += [f"Base {markdown_code(repro.get('base'))}, head {markdown_code(repro.get('head'))} on {markdown_field(repro.get('host'))}", '',
                  '| test | base exit | head exit | kind |', '| --- | ---: | ---: | --- |']
        lines += [f"| {markdown_code(test['name'])} | {test['base_exit']} | {test['head_exit']} | {markdown_field(test.get('kind', 'unclassified'))} |"
                  for test in repro['tests']]
    else:
        lines.append('No repro test ran.')
    run = receipt['run']
    lines += ['', '### Test run', '']
    if run:
        source = {'junit': 'from JUnit XML', 'output': 'unbound: counted from output text, not JUnit XML'}.get(run.get('tests_source'))
        lines += [f"Command: {markdown_code(' '.join(run['command']))}, exit {run['exit_code']}, tests ran: {run['tests_ran']}"
                  + (f' ({source})' if source else ''), '',
                  '| step | status | seconds | command |', '| --- | --- | ---: | --- |']
        lines += [f"| {markdown_field(step['step'])} | {step['status']} | {step['duration_ms'] / 1000:.1f} | {markdown_code(step['command'])} |"
                  for step in run['steps']]
    else:
        lines.append('The tests did not run.')
    flows = receipt.get('flows')
    if flows:
        lines += ['', '### Flows', '', f"Base {markdown_code(flows['base'])}, head {markdown_code(flows['head'])} on {markdown_field(flows['host'])}", '',
                  '| flow | base exit | head exit | kind |', '| --- | ---: | ---: | --- |']
        lines += [f"| {markdown_code(flow['name'])} | {flow['base_exit']} | {flow['head_exit']} | {flow['kind']} |" for flow in flows['flows']]
    return '\n'.join(lines) + '\n' + repro_block(receipt)


def claim_digest(claim):
    return hashlib.sha256(claim.encode()).hexdigest()


def repro_block(receipt):
    repro = receipt['repro'] or {}
    claim = receipt['claim'] or ''
    data = {'claim': claim_digest(claim), 'criteria_claim': claim_digest(criteria_claim(claim)),
            'base': repro.get('base'), 'head': repro.get('head'),
            'tests': [{key: test[key] for key in ('name', 'base_exit', 'head_exit', 'kind') if key in test}
                      for test in repro.get('tests') or []]}
    if repro.get('claim_type'):
        data['claim_type'] = repro['claim_type']
    block = json.dumps(data, separators=(',', ':')).replace('>', '\\u003e')
    return f'{REPRO_BLOCK}{block} -->\n' if len(block) <= REPRO_BLOCK_LIMIT else ''


def settle(receipt, name=None, check=None):
    checks = {**receipt['checks'], name: check} if name else receipt['checks']
    result, reason = combine(checks)
    return {**receipt, 'checks': checks, 'result': result, 'reason': reason}


COMPANIONS = (RECEIPT_JSON, RECEIPT_MD, evidence_export.RECORD, Path('.cold') / evidence_export.MARKER)


def snapshot_artifacts(root, destination, receipt):
    for artifact in receipt['artifacts']:
        name = Path(artifact['path'])
        if name.is_absolute() or '..' in name.parts or (
                name not in (REPRO_PATH, verify_trace.RESULT_PATH, verify_flows.EVIDENCE) and verify_flows.ARTIFACTS not in name.parents):
            raise BundleError('invalid receipt artifact path')
        data = read_file(root, name)
        if hashlib.sha256(data).hexdigest() != artifact['sha256']:
            raise BundleError('receipt artifact changed before publication')
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def publish_directory(root, directory):
    current = root / CURRENT
    for path in COMPANIONS:
        link = root / path
        target = Path(current.name) / path
        if link.is_symlink() and link.readlink() == target:
            continue
        temporary = directory / (path.name + '.link')
        temporary.symlink_to(target)
        temporary.replace(link)
    switch_current(current, directory)


def switch_current(current, directory):
    switch = directory / 'switch'
    switch.symlink_to(directory.relative_to(current.parent))
    switch.replace(current)


def adopt_legacy(root):
    current = root / CURRENT
    if os.path.lexists(current) or not all((root / p).is_file() for p in (RECEIPT_JSON, RECEIPT_MD)):
        return
    directory = root / RUNS / ('legacy-' + uuid.uuid4().hex)
    (directory / '.cold').mkdir(parents=True)
    try:
        for path in COMPANIONS:
            if (root / path).is_file():
                (directory / path).write_bytes(read_file(root, path))
        snapshot_artifacts(root, directory, read(directory / RECEIPT_JSON))
        switch_current(current, directory)
    except (BundleError, FileNotFoundError, ValueError, KeyError, TypeError):
        shutil.rmtree(directory)
    except OSError:
        shutil.rmtree(directory, ignore_errors=True)
        raise


@contextmanager
def checkout_run(root, producer):
    cold = root / '.cold'
    runs = root / RUNS
    if cold.is_symlink() or runs.is_symlink():
        raise OSError('evidence directory cannot be a symbolic link')
    cold.mkdir(exist_ok=True)
    with (cold / 'verify.lock').open('w') as guard:
        lock(guard)
        (cold / '.gitignore').write_text('*\n')
        runs.mkdir(exist_ok=True)
        adopt_legacy(root)
        previous = published_directory(root)
        cutoff = time.time() - evidence_export.CHECKOUT_DAYS * 86400
        for directory in runs.iterdir():
            if (RUN_DIRECTORY.fullmatch(directory.name) and directory != root / previous
                    and not directory.is_symlink() and directory.is_dir() and directory.stat().st_mtime < cutoff):
                shutil.rmtree(directory, ignore_errors=True)
        if previous == Path() and not os.path.lexists(cold / evidence_export.MARKER):
            evidence_export.write_marker(cold, producer, evidence_export.CHECKOUT_DAYS)
        clear(root)
        yield
        if published_directory(root) == previous:
            directory = runs / ('empty-' + uuid.uuid4().hex)
            (directory / '.cold').mkdir(parents=True)
            try:
                evidence_export.write_marker(directory / '.cold', producer, evidence_export.CHECKOUT_DAYS)
                publish_directory(root, directory)
            except OSError:
                shutil.rmtree(directory, ignore_errors=True)
                raise


def write(root, receipt, claim_source):
    directory = root / RUNS / ('run-' + receipt['run_id'])
    (directory / '.cold').mkdir(parents=True)
    try:
        snapshot_artifacts(root, directory, receipt)
        (directory / RECEIPT_JSON).write_text(json.dumps(receipt, indent=2) + '\n', encoding='utf-8')
        (directory / RECEIPT_MD).write_text(markdown(receipt), encoding='utf-8')
        evidence_export.export(root, directory, receipt, 'coldverify ' + receipt['verifier']['version'], claim_source)
        publish_directory(root, directory)
    except OSError:
        shutil.rmtree(directory, ignore_errors=True)
        raise


def github(root, path, *options, payload=None, lines=False):
    repository = os.environ.get('GITHUB_REPOSITORY') or os.environ.get('GH_REPO') or '{owner}/{repo}'
    try:
        found = subprocess.run(['gh', 'api', *options, f'repos/{repository}/{path}'], cwd=root, input=payload, text=True,
                               capture_output=True, env=verify_repro.clean_environment(), check=False)
    except FileNotFoundError:
        raise GitHubError('gh is not installed') from None
    if found.returncode:
        raise GitHubError(verify_repro.excerpt(found.stderr) or f'gh api exited {found.returncode}')
    try:
        return [json.loads(line) for line in found.stdout.splitlines() if line.strip()] if lines else json.loads(found.stdout)
    except ValueError:
        raise GitHubError('gh api returned no JSON') from None


def receipt_repository(root):
    repository = os.environ.get('GITHUB_REPOSITORY') or os.environ.get('GH_REPO')
    if not repository:
        try:
            remote = verify_repro.git(root, 'remote', 'get-url', 'origin').decode().strip()
        except (subprocess.CalledProcessError, UnicodeError):
            remote = ''
        match = re.fullmatch(r'(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([^/]+/[^/]+)', remote)
        repository = match[1].removesuffix('.git') if match else None
    if not signed.matches(signed.REPOSITORY, repository):
        raise signed.ReceiptError('could not identify the GitHub repository for the receipt')
    return repository.lower()


def read_signed(root, check, pull, tree):
    if not (allowed := os.environ.get('COLD_VERIFY_ALLOWED_SIGNERS')):
        raise signed.ReceiptError('configure COLD_VERIFY_ALLOWED_SIGNERS with the trusted host allowlist')
    target = signed.binding(receipt_repository(root), pull['number'], pull['baseRefOid'], pull['headRefOid'], tree)
    if check.get('head_sha') != target['head'] or check.get('external_id') != target['tree']:
        raise signed.ReceiptError('check run does not match the current head and tree')
    return signed.verify(check['output']['text'], target, allowed, root)


def check_run(receipt, head, status):
    text = json.dumps(receipt, indent=2)
    if len(text) > CHECK_TEXT_LIMIT:
        text = f'The receipt JSON is {len(text)} characters, over the check run limit; the job summary keeps it.'
    return {'name': LEGACY_RECEIPT_CHECK, 'head_sha': head, 'status': status,
            'external_id': receipt['tree'], 'output': {'title': f"{receipt['result']} for tree {receipt['tree']}",
                                                       'summary': markdown(receipt)[:CHECK_TEXT_LIMIT], 'text': text}}


def distrust(run):
    app = run.get('app') if isinstance(run, dict) else None
    if not isinstance(app, dict):
        return 'check run records no publisher'
    if app.get('id') != signed.APP_ID:
        return f"published by {app.get('slug')}, expected the Coldbox App"
    if run.get('name') != RECEIPT_CHECK:
        return f"named {run.get('name')}, not {RECEIPT_CHECK}"
    if (run.get('status'), run.get('conclusion')) != ('completed', 'success'):
        return f"conclusion {run.get('conclusion') or run.get('status')}, not success"
    return None


def published_runs(root, head, body):
    runs = github(root, f'commits/{head}/check-runs', '--method', 'GET', '--paginate',
                  '--jq', '.check_runs[]', '-f', f'check_name={RECEIPT_CHECK}', '-f', 'per_page=100', lines=True)
    return runs + [github(root, f'check-runs/{number}') for number in dict.fromkeys(ATTACHED.findall(body))]


def live_pull(root, number=None):
    selector = [str(number)] if number is not None else []
    env = verify_repro.clean_environment()
    if repository := env.get('GITHUB_REPOSITORY'):
        env['GH_REPO'] = repository
    try:
        query = subprocess.run(['gh', 'pr', 'view', *selector, '--json', 'number,body,baseRefOid,headRefOid'],
                               cwd=root, text=True, capture_output=True, env=env, check=False)
    except FileNotFoundError:
        raise GitHubError('gh is not installed') from None
    if query.returncode:
        if number is None and any(message in query.stderr.lower() for message in NO_PULL_REQUEST):
            return None
        raise GitHubError(verify_repro.excerpt(query.stderr) or f'gh exited {query.returncode}')
    try:
        pull = json.loads(query.stdout)
        if (type(pull['number']) is not int or pull['number'] <= 0 or (number is not None and pull['number'] != number)
                or not isinstance(pull['body'], str)
                or not all(isinstance(pull[key], str) and re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', pull[key])
                           for key in ('baseRefOid', 'headRefOid'))):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise GitHubError('gh pr view returned no PR body or commit identity') from None
    return pull


def receipt_mismatch(receipt, pull):
    claim = claim_from(pull['body'])
    builders, recorded = builder_set(builders_from(pull['body'])), receipt['builders']
    if builders != recorded:
        return (f'issued for builders {", ".join(recorded) or "none"}, but the "Builder-Model:" lines of PR '
                f'#{pull["number"]} now name {", ".join(builders) or "none"}; rerun coldverify on the current description')
    try:
        current_type = claim_type_from(pull['body']) or 'bugfix'
    except HostInputs as error:
        return f'{error}; rerun coldverify on the current description'
    recorded_type = (receipt.get('repro') or {}).get('claim_type') or 'bugfix'
    if current_type != recorded_type:
        return (f'issued for a {recorded_type} claim, but PR #{pull["number"]} now claims {current_type}; '
                'rerun coldverify on the current description')
    if not claim:
        raise GitHubError('no current claim: add a "## Claim" section to the PR description')
    if not has_typed_claim(pull['body']):
        return 'the PR needs exactly one nonempty "## Claim" section'
    recorded_claim = receipt.get('claim')
    if not isinstance(recorded_claim, str) or recorded_claim.replace('\r\n', '\n') != claim.replace('\r\n', '\n'):
        return 'receipt claim differs from the current claim'
    return None


def proof_verdict(receipt):
    verdict = receipt.get('result')
    if verdict == 'FAIL':
        return 'FAIL', 'receipt reports FAIL'
    if verdict != 'PASS':
        return 'INCOMPLETE', 'receipt does not report PASS'
    checks = receipt.get('checks')
    criteria = checks.get('criteria') if isinstance(checks, dict) else None
    if isinstance(criteria, list) and len(criteria) == 2 and isinstance(criteria[1], str) and criteria[1].strip():
        if criteria[0] == 'PASS':
            return 'PASS', criteria[1]
        if criteria[0] == 'FAIL':
            return 'FAIL', 'trusted criteria report FAIL'
    return 'INCOMPLETE', 'receipt has no trusted criteria PASS'


def signoff_binding(repro, claim, number):
    return {'base': repro['base'], 'head': repro['head'], 'claim_sha256': claim_digest(claim), 'pull_request': number}


def ensure_pr_history(root, base, head):
    commits = tuple(dict.fromkeys((base, head)))
    if verify_repro.git(root, 'rev-parse', '--is-shallow-repository').strip() == b'true':
        verify_repro.setup_git(root, 'fetch', '--no-tags', '--unshallow', 'origin', *commits)
    else:
        missing = [commit for commit in commits if not revision(root, f'{commit}^{{commit}}')]
        if missing:
            verify_repro.setup_git(root, 'fetch', '--no-tags', 'origin', *missing)


def published_risk(root, repro):
    try:
        ensure_pr_history(root, repro['base'], repro['head'])
    except (verify_repro.NoRepro, subprocess.CalledProcessError) as error:
        return None, f'could not read Git history for the risk check: {error}'
    return risk_tier(root, repro)


def recorded_proof_names(repro):
    tests = repro.get('tests')
    if not isinstance(tests, list):
        return []
    claim_type = repro.get('claim_type')
    if claim_type not in (None, 'bugfix', 'feature', 'refactor'):
        return []
    kind = {'refactor': 'acceptance', 'feature': 'missing-on-base'}.get(claim_type, 'proof')
    qualifies = invariant if claim_type == 'refactor' else observed_proof
    return [row['name'] for row in tests if proof_row(row) and row.get('kind') == kind and qualifies(row)]


def protected_risk_error(risk, error, receipt):
    if error or risk['tier'] == 'normal':
        return error
    recorded = receipt.get('risk')
    signoff = recorded.get('signoff') if isinstance(recorded, dict) else None
    check = receipt['checks'].get('risk')
    number = receipt.get('pull_request')
    if (type(number) is int and isinstance(signoff, dict)
            and signoff.get('approved') is True and signoff.get('provider') == 'codex'
            and all(isinstance(signoff.get(key), str) and signoff[key].strip() for key in ('model', 'effort', 'reason'))
            and verify_criteria.has_observations(signoff, recorded_proof_names(receipt['repro']))
            and type(signoff.get('pull_request')) is int
            and {**risk, 'signoff': signoff} == recorded
            and all(signoff.get(key) == value for key, value in
                    signoff_binding(receipt['repro'], receipt['claim'], number).items())
            and isinstance(check, list) and len(check) == 2 and check[0] == 'PASS'
            and isinstance(check[1], str) and check[1].strip()):
        return None
    return f"high risk ({', '.join(risk['matched'])}): no protected sign-off for the current PR, base, head and claim"


def require(root, claim=None):
    root = Path(root)
    checkout, tree = revision(root, 'HEAD'), revision(root, 'HEAD^{tree}')
    if not tree or not checkout:
        return 'INCOMPLETE', 'could not read the commit and tree of HEAD'
    try:
        event = pull_request(root) if verify_repro.pr_event_applies(root) and os.environ.get('GITHUB_EVENT_PATH') else None
        pull = live_pull(root, event[0] if event else None)
    except (GitHubError, PullRequestUnknown, OSError, ValueError, KeyError, TypeError) as error:
        return 'INCOMPLETE', f'could not read the current PR inputs: {error}'
    try:
        runs = published_runs(root, pull['headRefOid'] if pull else checkout, pull['body'] if pull else '')
    except (GitHubError, KeyError, TypeError) as error:
        return 'INCOMPLETE', 'could not read the receipts: ' + (str(error) if isinstance(error, GitHubError) else 'unexpected reply')
    rejected, incomplete, issued_pulls, risks = [], [], {}, {}
    for check in runs:
        url = check.get('html_url') if isinstance(check, dict) else None
        problem = distrust(check)
        if problem:
            rejected.append(f'{url}: {problem}')
            continue
        try:
            current = pull
            if current is None:
                raw = signed.read_json(check['output']['text'])
                issued = raw.get('pull_request') if isinstance(raw, dict) else None
                if type(issued) is not int or issued < 1:
                    raise signed.ReceiptError('signed receipt does not identify a PR')
                if issued not in issued_pulls:
                    try:
                        issued_pulls[issued] = live_pull(root, issued)
                    except GitHubError as error:
                        issued_pulls[issued] = error
                current = issued_pulls[issued]
                if isinstance(current, GitHubError):
                    raise current
            if current is None:
                raise GitHubError('could not find the PR that the receipt names')
            head, base = current['headRefOid'], current['baseRefOid']
            if checkout != head and (not verify_repro.pr_event_applies(root)
                                     or verify_repro.commit_parents(root, checkout) != [base, head]):
                raise GitHubError('checkout is neither the current PR head nor its merge with the current base')
            tree = revision(root, f'{head}^{{tree}}')
            if not tree:
                raise GitHubError('could not read the current PR head tree')
            receipt = read_signed(root, check, current, tree)
            problem = receipt_mismatch(receipt, current)
        except (KeyError, TypeError, signed.ReceiptError) as error:
            detail = str(error) if isinstance(error, signed.ReceiptError) else 'missing signed receipt'
            rejected.append(f'{url}: {detail}')
            continue
        except (GitHubError, verify_repro.NoRepro, subprocess.CalledProcessError) as error:
            incomplete.append(f'could not read the current PR inputs for {url}: {error}')
            continue
        if problem:
            incomplete.append(f'{url}: {problem}')
            continue
        verdict, reason = proof_verdict(receipt)
        if verdict == 'PASS':
            repro = receipt['repro']
            revisions = (repro['base'], repro['head'])
            if revisions not in risks:
                risks[revisions] = published_risk(root, repro)
            risk, error = risks[revisions]
            reason = protected_risk_error(risk, error, receipt)
            if reason is None:
                return 'PASS', f'{url} is a PASS receipt from the Coldbox App for tree {tree}'
            verdict = 'INCOMPLETE'
        (rejected if verdict == 'FAIL' else incomplete).append(f'{url}: {reason}')
    if incomplete:
        return 'INCOMPLETE', '; '.join(incomplete)
    return 'FAIL', f'no PASS receipt from the Coldbox App for tree {tree}' + ('; rejected ' + '; '.join(rejected) if rejected else '')


def finish(root, claim, pull, repro_code, command, verifier, pull_error=None, builders=(),
           claim_source='coldverify --claim', hashes=None, deployed=None, declared=None, suite_revision=None, flows=None,
           repro=None, criteria_adapter=None):
    root = Path(root)
    if repro is None:
        repro = read(root / REPRO_PATH)
    is_proof = partial(proved, claim_type=(repro or {}).get('claim_type'))
    checks = {'claim': ('PASS', 'claim stated') if claim else
              ('INCOMPLETE', 'no claim: add a "## Claim" section to the PR description or pass --claim')}
    if not deployed:
        checks['repro'] = repro_check(repro_code, repro)
    if pull_error:
        checks['receipt'] = ('INCOMPLETE', f'could not tell whether this branch has a PR: {pull_error}')
    run = None if deployed else read(root / verify_trace.RESULT_PATH)
    if suite_revision:
        commit = revision(root, 'HEAD')
        tree = revision(root, f'{commit}^{{tree}}') if commit else None
        if run and run.get('result') == 'PASS' and (commit != suite_revision or not tree
                or (run.get('head'), run.get('tree')) != (commit, tree)):
            run.update(result='INCOMPLETE', reason=f'suite evidence does not match the requested revision {suite_revision}')
    else:
        commit = tree = None
    if run and run.get('schema_version') != verify_trace.RESULT_SCHEMA_VERSION:
        checks['tests'] = ('INCOMPLETE', f"{verify_trace.RESULT_PATH} has schema_version {run.get('schema_version')!r}; "
                                         f'this coldverify reads only {verify_trace.RESULT_SCHEMA_VERSION}')
        run = None
    elif not deployed:
        checks['tests'] = (run['result'], run['reason']) if run else ('INCOMPLETE', 'the tests did not run')
    if flows:
        checks['flows'] = (flows['result'], flows['reason'])
    criteria, criteria_verifier, risk, suggestion = [], None, None, None
    if not deployed:
        checks['tamper'] = tamper_check(root, repro, claim, pull)
        if pull_error:
            checks['criteria'] = ('INCOMPLETE', 'no criteria verifier chosen: the PR\'s "Builder-Model:" lines could not be read '
                                                f'to compare with --builder-model: {pull_error}')
        else:
            observations = verify_flows.proof_observations(flows, repro)
            checks['criteria'], criteria, criteria_verifier = verify_criteria.check(root, claim, repro, list(builders), is_proof,
                                                                                    declared, flows=observations,
                                                                                    adapter=criteria_adapter)
            if (observations and checks['criteria'][0] == 'PASS' and repro_code == 2
                    and repro.get('claim_type') not in verify_repro.TYPED_PROOFS
                    and repro.get('error') == verify_repro.NO_TEST_CASES
                    and any(name in observations for criterion in criteria for name in criterion['covered_by'])):
                checks['repro'] = ('PASS', 'observed flows reproduced the claim on base and passed on head')
        risk_result, risk = risk_check(root, repro, checks)
        if risk_result:
            checks['risk'] = risk_result
        try:
            suggestion = verify_history.suggest(root, repro, flows)
        except (OSError, subprocess.CalledProcessError) as error:
            print(f'coldverify: the receipt archive was not searched for a suggestion: {verify_repro.excerpt(error)}',
                  file=sys.stderr, flush=True)
    receipt = settle({'schema_version': SCHEMA_VERSION, 'run_id': uuid.uuid4().hex, 'claim': claim,
                      'commit': commit if suite_revision else revision(root, 'HEAD'),
                      'tree': tree if suite_revision else revision(root, 'HEAD^{tree}'),
                      'fingerprint': hashes or fingerprint(root, {'backend': 'local'} if deployed else repro, verifier),
                      'pull_request': pull[0] if pull else None,
                      'builders': builder_set(builders if declared is None else declared),
                      'command': command, 'verifier': verifier, 'environment': environment({'backend': 'local'} if deployed else repro, run), 'deployed': deployed,
                      'procedure': procedure(command, repro, run, flows, ('deployed',) if deployed else ('base', 'head')),
                      'artifacts': artifacts(root),
                      'acceptance_criteria': criteria, 'criteria_verifier': criteria_verifier, 'risk': risk, 'suggestion': suggestion,
                      'checks': checks, 'repro': repro, 'run': run, 'flows': flows})
    write(root, receipt, claim_source)
    try:
        if not deployed:
            verify_history.record(root, receipt, is_proof)
    except (OSError, subprocess.CalledProcessError) as error:
        print(f'coldverify: the receipt was not archived: {verify_repro.excerpt(error)}', file=sys.stderr, flush=True)
    summarize(receipt)
    print(markdown(receipt), flush=True)
    print(f"COLDVERIFY {receipt['result']}: {receipt['reason']}", flush=True)
    return CODES.get(receipt['result'], 1)


BUG_FIX_HELP = ('This PR is marked as a fix; add a test that fails without your change and passes with it. '
                'A PR counts as a fix when its title or branch starts with "fix", or its description says '
                '"fixes a bug", "Bug fix: yes" or "Type: bug". If it is not a fix, change those and rerun.')


def ci_exit(receipt, bug_fix):
    """Require a passing suite, passing declared flows, and repro evidence for bug fixes."""
    checks = receipt['checks']
    tests_passed = receipt['run'] is not None and (checks.get('tests') or ('',))[0] == 'PASS'
    broken = [] if tests_passed else ['tests']
    if 'flows' in checks and checks['flows'][0] != 'PASS':
        broken.append('flows')
    evidence = receipt['repro'] or {}
    tests = evidence.get('tests') or []
    bash_unavailable = fails_then_passes = False
    for test in tests:
        base, head = test.get('base_exit'), test.get('head_exit')
        if test.get('name', '').endswith('.sh::bash'):
            bash_unavailable |= base not in (0, 1) or head not in (0, 1)
        else:
            fails_then_passes |= (base, head) == (1, 0)
    regressed = any(test.get('kind') == 'regression' for test in tests)
    repro = (checks.get('repro') or ('INCOMPLETE',))[0]
    unrepeated = repro != 'PASS' and any(test.get('kind') in ('flaky', 'unconfirmed') for test in tests)
    fails_then_passes = fails_then_passes and not regressed and not unrepeated
    incomplete_allowed = (repro == 'INCOMPLETE' and not bash_unavailable
                          and (evidence.get('opt_out_reason') or fails_then_passes))
    if bug_fix and repro != 'PASS' and not incomplete_allowed:
        broken.append('repro of a bug fix')
    if broken:
        if 'repro of a bug fix' in broken:
            print(BUG_FIX_HELP, flush=True)
        print(f"COLDVERIFY CI FAIL: {', '.join(broken)}", flush=True)
        return 1
    print(f"COLDVERIFY CI PASS: the receipt says {receipt['result']}. CI requires a passing test suite, "
          'passing declared flows, and repro evidence for bug fixes.', flush=True)
    return 0


def receipt_proofs(body, claim, base, head, claim_type=None):
    last = body.rstrip('\n').rpartition('\n')[2]
    if not claim or not last.startswith(REPRO_BLOCK) or not last.endswith(' -->'):
        return None
    try:
        data = json.loads(last[len(REPRO_BLOCK):-len(' -->')])
    except ValueError:
        return None
    if (not isinstance(data, dict) or (data.get('base'), data.get('head')) != (base, head)
            or (data.get('claim_type') or 'bugfix') != (claim_type or 'bugfix')):
        return None
    if data.get('claim') != claim_digest(claim):
        if 'criteria_claim' in data:
            if data['criteria_claim'] != claim_digest(criteria_claim(claim)):
                return None
        elif not same_criteria_claim(body, data.get('claim'), claim):
            return None
    tests = data.get('tests')
    return [test if proof_row(test) else None for test in tests] if isinstance(tests, list) else [None]


def criteria_claim(claim):
    return ''.join(line for line in claim.splitlines(keepends=True) if not BUILDER.fullmatch(line.rstrip('\r\n'))).strip()


def same_criteria_claim(body, digest, claim):
    return any(claim_digest(match[1]) == digest and criteria_claim(match[1]) == criteria_claim(claim)
               for match in re.finditer(r'^### Claim\n\n(.*?)\n\n(?=### Acceptance criteria\n)', body, re.M | re.S))


def proof_row(test):
    return (isinstance(test, dict) and isinstance(test.get('name'), str) and isinstance(test.get('kind', ''), str)
            and all(type(test.get(side)) is int for side in ('base_exit', 'head_exit')))


def strict_receipt(root, number, claim, base, head, claim_type=None):
    comments = github(root, f'issues/{number}/comments', '--paginate', '--jq', '.[]', lines=True)
    receipts = [comment for comment in comments if (comment.get('user') or {}).get('login') == RECEIPT_AUTHOR
                and STRICT_HEADER.match(str(comment.get('body')))]
    if not receipts:
        return None, None
    tests = receipt_proofs(receipts[-1]['body'], claim, base, head, claim_type)
    return (receipts[-1].get('html_url'), tests) if tests is not None else (None, None)


def utc_second(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z', value):
        raise ValueError('not a UTC time')
    return datetime.fromisoformat(value).replace(microsecond=0)


def all_started_after_head(root, repository, head, created):
    try:
        runs = github(root, f'actions/runs?head_sha={head}&per_page=100', '--paginate', '--jq', '.workflow_runs[]', lines=True)
        return (all(run['head_sha'] == head and run['repository']['full_name'].lower() == repository.lower() for run in runs)
                and min(map(utc_second, created)) > min(utc_second(run['created_at']) for run in runs))
    except (GitHubError, AttributeError, KeyError, TypeError, ValueError):
        return False


def t3_builder(root, repository, number, head):
    try:
        state = Path.home() / '.t3/userdata/statev2.sqlite'
        with closing(sqlite3.connect(state.as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
            rows = db.execute("""
                SELECT DISTINCT json_extract(r.payload_json, '$.modelSelection.model'),
                       json_extract(link.value, '$.source') IS ?, json_extract(t.payload_json, '$.createdAt')
                FROM orchestration_v2_projection_threads t
                JOIN json_each(t.payload_json, '$.pullRequests') link
                LEFT JOIN orchestration_v2_projection_runs r ON r.thread_id = t.thread_id
                WHERE json_extract(link.value, '$.host') = 'github.com'
                  AND lower(json_extract(link.value, '$.repository')) = lower(?)
                  AND json_extract(link.value, '$.number') = ?
                """, ('stack-dismissed', repository, number)).fetchall()
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        raise verify_criteria.Unverified('could not read T3 launch state') from None
    active = [model for model, dismissed, _ in rows if not dismissed]
    if not active or any(not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]*', model)
                         for model, _, _ in rows):
        raise verify_criteria.Unverified(f'no T3 builder model for {repository}#{number}')
    models = builder_set(active)
    others = [created for model, dismissed, created in rows if dismissed and model.lower() not in models]
    if len(models) != 1 or others and not all_started_after_head(root, repository, head, others):
        raise verify_criteria.Unverified(f'conflicting T3 builder models for {repository}#{number}')
    return models[0]


def criteria_result(root, number):
    try:
        pull = github(root, f'pulls/{number}')
        head, base, body = pull['head']['sha'], pull['base']['sha'], pull.get('body') or ''
        repository = pull['base']['repo']['full_name']
    except (GitHubError, KeyError, TypeError) as error:
        return None, ('INCOMPLETE', 'could not read the PR: ' + (str(error) if isinstance(error, GitHubError) else 'unexpected reply'))
    result = {'pull_request': number, 'head': head, 'base': base,
              'builder_source': None, 'receipt': None,
              'acceptance_criteria': [], 'criteria_verifier': None}
    try:
        builder = t3_builder(root, repository, number, head)
    except verify_criteria.Unverified as error:
        return result, ('INCOMPLETE', f'builder identity unverified. {error}')
    result['builder_source'] = 'T3 PR link'
    claim = claim_from(body)
    try:
        claim_type = claim_type_from(body)
        result['receipt'], tests = strict_receipt(root, number, claim, base, head, claim_type)
    except (GitHubError, HostInputs, KeyError, TypeError) as error:
        return result, ('INCOMPLETE', 'could not read the receipts: ' + (str(error) if isinstance(error, GitHubError) else 'unexpected reply'))
    if tests is None:
        return result, ('INCOMPLETE', f'no strict receipt from GitHub Actions on PR #{number} for base {base}, '
                                      f'head {head} and the current claim')
    check, result['acceptance_criteria'], result['criteria_verifier'] = evaluate_criteria(
        root, claim, base, head, builder, tests, partial(proved, claim_type=claim_type))
    return result, check


def evaluate_criteria(root, claim, base, head, builder, tests, is_proof, flows=None):
    if not isinstance(tests, list) or len(tests) > MAX_PROOFS or any(
            not proof_row(test) or len(test['name']) > MAX_PROOF_NAME or ':' ':' not in test['name'] for test in tests):
        return ('INCOMPLETE', f'the receipt lists more than {MAX_PROOFS} repro tests or a malformed test name'), [], None
    try:
        ensure_pr_history(root, base, head)
    except (verify_repro.NoRepro, subprocess.CalledProcessError) as error:
        return ('INCOMPLETE', f'could not read Git history for the criteria check: {error}'), [], None
    return verify_criteria.check(root, criteria_claim(claim), {'base': base, 'head': head, 'tests': tests}, [builder], is_proof, flows=flows)


def observed_proof(test):
    return (test.get('kind'), test['base_exit'], test['head_exit']) in (('proof', 1, 0), ('missing-on-base', 3, 0))


def attested_criteria(root, *, repository, number, claim, base, head, observed_tests, is_proof=observed_proof, flows=None):
    criteria, verifier, risk, risk_result, builder = [], None, None, None, None
    if os.environ.get('GITHUB_ACTIONS') == 'true' or coldbox_guest():
        check = ('INCOMPLETE', 'attested criteria require a trusted host outside CI')
    elif observed_tests is None:
        check = ('INCOMPLETE', 'no host-observed repro evidence')
    elif not all(isinstance(commit, str) and re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', commit)
                 for commit in (base, head)):
        check = ('INCOMPLETE', 'host observations must name the exact base and head commits')
    else:
        try:
            builder = t3_builder(root, repository, number, head)
        except verify_criteria.Unverified as error:
            check = ('INCOMPLETE', f'builder identity unverified. {error}')
        else:
            check, criteria, verifier = evaluate_criteria(
                root, claim, base, head, builder, observed_tests, is_proof, flows)
            repro = {'base': base, 'head': head}
            risk_result, risk = risk_check(root, repro, {'criteria': check})
            if risk and risk['tier'] == 'high' and check[0] == 'PASS':
                proofs = [test['name'] for test in observed_tests if is_proof(test)]
                risk_result, signoff = verify_criteria.sign_off(root, claim, repro, [builder], risk['matched'], proofs=proofs)
                if signoff:
                    risk['signoff'] = {**signoff, **signoff_binding(repro, claim, number)}
    checks = {'criteria': check}
    if risk_result:
        checks['risk'] = risk_result
    return {'checks': checks, 'acceptance_criteria': criteria, 'criteria_verifier': verifier, 'risk': risk, 'builder_identity': builder}


def criteria_markdown(result, check):
    lines = [f'## {CRITERIA_CHECK} {check[0]}', '', markdown_field(check[1]), '', INFORMATIONAL, '',
             f"Builder source: {result['builder_source'] or 'none'}", '',
             f"Head: `{result['head']}`", '', f"Receipt: {result['receipt'] or 'none'}", '']
    if result['acceptance_criteria']:
        lines += ['| criterion | covered by |', '| --- | --- |']
        lines += criterion_rows(result['acceptance_criteria'])
    return '\n'.join(lines)


def criteria_check(root, number, publish=False, *, output=None):
    from verify_context import coldbox_guest
    if os.environ.get('GITHUB_ACTIONS') == 'true' or coldbox_guest():
        mode = '--publish-check' if publish else '--criteria-check'
        print(f'COLDVERIFY CRITERIA INCOMPLETE: {mode} is refused in CI; {CRITERIA_CHECK} runs on a trusted host', flush=True)
        return 2
    result, check = criteria_result(Path(root), number)
    if result:
        result.update(result=check[0], reason=check[1])
        if output is None:
            print(json.dumps(result, indent=2), flush=True)
        else:
            output['data'] = result
    if publish and result:
        run = {'name': CRITERIA_CHECK, 'head_sha': result['head'], 'status': 'completed',
               'conclusion': 'success' if check[0] == 'PASS' else 'failure',
               'output': {'title': f"{check[0]}: {check[1]}"[:255], 'summary': criteria_markdown(result, check)[:CHECK_TEXT_LIMIT],
                          'text': json.dumps(result, indent=2)[:CHECK_TEXT_LIMIT]}}
        try:
            github(root, 'check-runs', '--method', 'POST', '--input', '-', payload=json.dumps(run))
        except GitHubError as error:
            check = ('INCOMPLETE', f'{check[1]}; the {CRITERIA_CHECK} check was not published: {error}')
    print(f'COLDVERIFY CRITERIA {check[0]}: {check[1]}', flush=True)
    return CODES.get(check[0], 1)


GUEST_REPRO = '/opt/coldverify/ci/verify_repro.py'
HOST_PREPARE = ('try:\n'
                "    folder = os.path.dirname(path) or '.'\n"
                '    os.makedirs(folder, exist_ok=True)\n'
                "    if os.path.realpath(folder) != os.path.normpath(os.path.join(os.path.realpath('.'), folder)):\n"
                "        raise OSError('the test folder leaves the checkout')\n"
                '    if blob:\n'
                '        if os.path.lexists(path):\n'
                '            os.unlink(path)\n'
                '        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644), "wb") as out:\n'
                '            out.write(zlib.decompress(base64.b64decode(blob)))\n'
                '    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as found:\n'
                '        if hashlib.sha256(found.read()).hexdigest() != digest:\n'
                "            raise OSError('the proof file is not the head copy')\n")
HOST_CASE = ('import base64, hashlib, os, sys, zlib\n'
             'path, name, digest, blob = sys.argv[1:]\n'
             + HOST_PREPARE +
             f"    os.execvp('python3', ['python3', '-I', {GUEST_REPRO!r}, '--case', path, name])\n"
             'except Exception:\n'
             '    sys.exit(2)\n')
HOST_FEATURE_CASE = ('import base64, hashlib, json, os, subprocess, sys, tempfile, zlib\n'
                     'path, name, digest, blob, added = sys.argv[1:]\n'
                     + HOST_PREPARE +
                     '    added = set(json.loads(added))\n'
                     '    with tempfile.TemporaryDirectory() as scratch:\n'
                     "        report = os.path.join(scratch, 'missing.json')\n"
                     f"        code = subprocess.run(['python3', '-I', {GUEST_REPRO!r}, '--case', path, name],\n"
                     "                              env={**os.environ, 'COLD_REPRO_MISSING': report}).returncode\n"
                     '        if code == 3:\n'
                     '            with open(report, encoding="utf-8") as found:\n'
                     '                missing = json.load(found)\n'
                     '            code = 3 if missing and all(isinstance(owners, list) and any(\n'
                     '                owner in added for owner in owners if isinstance(owner, str)) for owners in missing) else 2\n'
                     'except Exception:\n'
                     '    sys.exit(2)\n'
                     'sys.exit(code)\n')


def host_file(root, head, path):
    found = subprocess.run(['git', '-C', str(root), 'show', f'{head}:{path}'], capture_output=True,
                           env=verify_repro.clean_environment(), check=False)
    if found.returncode:
        raise HostInputs(f'the claimed proof file {path} is not in {head}')
    return hashlib.sha256(found.stdout).hexdigest(), base64.b64encode(zlib.compress(found.stdout, 9)).decode()


def suite_argv(root, head, path):
    top = path.parent
    while top != PurePosixPath('.') and revision(root, f'{head}:{top}/__init__.py'):
        top = top.parent
    return ['python3', '-m', 'unittest', 'discover', '-s', str(path.parent), '-p', path.name, '-t', str(top)]


def clip(reason):
    reason = reason[:REASON_LIMIT]
    while len(json.dumps(reason)) > REASON_LIMIT:
        reason = reason[:len(reason) // 2]
    return reason


def head_added_names(root, base, head):
    try:
        ensure_pr_history(root, base, head)
        fork = verify_repro.git(root, 'merge-base', base, head).decode().strip()
        listed = verify_repro.git(root, 'diff', '--name-only', '--no-renames', '--diff-filter=d', '-z', fork, head, '--', '*.py')
        paths = [path for path in listed.decode().split('\0') if path and not is_test(path)]
        return sorted(verify_repro.added_names(root, fork, head, {path: path for path in paths}))
    except (subprocess.CalledProcessError, UnicodeDecodeError) as error:
        raise HostInputs(f'could not list the names the change adds: {type(error).__name__}') from None


HOST_FLOW_CASE = ('import base64, hashlib, json, os, subprocess, sys, tempfile, zlib\n'
                  'path, digest, blob, outputs = sys.argv[1:]\n'
                  + HOST_PREPARE +
                  '    os.chmod(path, 0o755)\n'
                  '    before, after = (value.encode() for value in json.loads(outputs))\n'
                  '    with tempfile.TemporaryDirectory() as artifacts:\n'
                  '        with subprocess.Popen([path], stdout=subprocess.PIPE,\n'
                  '                              env={**os.environ, "COLD_FLOW_ARTIFACTS": artifacts}) as child:\n'
                  '            data = child.stdout.read(max(len(before), len(after)) + 2)\n'
                  '            child.stdout.close()\n'
                  '            code = child.wait()\n'
                  '    actual = data.removesuffix(b"\\n")\n'
                  '    if (code, actual) in ((0, after), (1, before)):\n'
                  '        sys.exit(code)\n'
                  'except Exception:\n'
                  '    pass\n'
                  'sys.exit(2)\n')


def host_flow_cases(root, head, claim, claim_type):
    cases = {}
    for line in claim.splitlines():
        if not line.lstrip().startswith('Flow:'):
            continue
        match = re.fullmatch(r'Flow: (\.fleet/flows/[\w-][\w.-]*) (.+)', line.strip(), re.ASCII)
        if not match:
            raise HostInputs('expected Flow: .fleet/flows/<name> ["base output","head output"]')
        path, values = match.groups()
        try:
            outputs = json.loads(values)
        except (ValueError, RecursionError):
            outputs = None
        if (not isinstance(outputs, list) or len(outputs) != 2 or
                not all(isinstance(value, str) and value.strip() and value.isprintable() for value in outputs)):
            raise HostInputs('a Flow needs two nonempty printable output strings')
        if (outputs[0] == outputs[1]) != (claim_type == 'refactor'):
            raise HostInputs('a refactor needs equal flow outputs; a behavior change needs distinct outputs')
        if len(cases) >= MAX_PROOFS:
            raise HostInputs(f'the claim names more than {MAX_PROOFS} flows')
        if path in cases or len(path) > MAX_PROOF_NAME:
            raise HostInputs('duplicate or oversized Flow name')
        if not verify_repro.git(root, 'ls-tree', head, '--', path).startswith(b'100755 blob '):
            raise HostInputs(f'the head does not declare an executable flow at {path}')
        cases[path] = {'name': path, 'argv': ['python3', '-I', '-c', HOST_FLOW_CASE, path,
                                              *host_file(root, head, path), json.dumps(outputs)]}
    return list(cases.values())


def host_manifest(root, base, head, claim, builders, claim_type=None):
    if claim_type == 'docs':
        raise HostInputs('a docs claim has no code proof for the host receipt; the merge gate checks it in the docs-only lane')
    if claim_type == 'config':
        raise HostInputs('config claims require strict sandbox replay, which this host receipt does not run')
    proofs = list(dict.fromkeys(HOST_PROOF.findall(claim)))
    flows = host_flow_cases(root, head, claim, claim_type)
    if not (proofs or flows):
        raise HostInputs('the "## Claim" names no proof test as `<path>.py::<Class>.<test>` or Flow observation')
    if len(proofs) + len(flows) > MAX_PROOFS or any(len(f'{path}::{test}') > MAX_PROOF_NAME for path, _, test in proofs):
        raise HostInputs(f'the "## Claim" names more than {MAX_PROOFS} proof tests or one longer than {MAX_PROOF_NAME} characters')
    files = {path: host_file(root, head, path) for path, _, _ in proofs}
    first = {path: index for index, (path, _, _) in reversed(list(enumerate(proofs)))}
    case, extra = HOST_CASE, []
    if proofs and claim_type == 'feature':
        case, extra = HOST_FEATURE_CASE, [json.dumps(head_added_names(root, base, head))]
    manifest = {'base': base,
                'proof': [{'name': f'{path}::{test}', 'argv': ['python3', '-I', '-c', case, path, test, files[path][0],
                                                               files[path][1] if first[path] == index else '', *extra]}
                          for index, (path, _, test) in enumerate(proofs)],
                'suite': [{'name': path, 'argv': suite_argv(root, head, PurePosixPath(path))} for path in files]}
    manifest['proof'].extend(flows)
    if not files:
        recipe = '.fleet/verify.sh'
        if not verify_repro.git(root, 'ls-tree', head, '--', recipe).startswith(b'100755 blob '):
            raise HostInputs('flow-only claims need an executable .fleet/verify.sh regression suite')
        manifest['suite'].append({'name': recipe, 'argv': [recipe]})
    binding = {'sha256': claim_digest(claim), 'builders': builders, **({'type': claim_type} if claim_type else {})}
    text = json.dumps({**manifest, 'claim': binding}, indent=2) + '\n'
    if len(text.encode()) <= CHECK_TEXT_LIMIT:
        return text
    if claim_type or flows:
        raise HostInputs(f'the manifest bound to the {claim_type or "bugfix"} claim is over the {CHECK_TEXT_LIMIT}-byte limit')
    text = json.dumps(manifest, indent=2) + '\n'
    if len(text.encode()) > CHECK_TEXT_LIMIT:
        raise HostInputs(f'the manifest for the claimed proof files is over the {CHECK_TEXT_LIMIT}-byte limit')
    return text


def host_pull(root, number, base, head):
    try:
        pull = github(root, f'pulls/{number}')
        bound = (pull['base']['repo']['full_name'].lower(), pull['base']['sha'], pull['head']['sha'])
        body = pull['body'] or ''
    except (GitHubError, KeyError, TypeError, AttributeError) as error:
        raise HostInputs(f'could not read PR #{number}: '
                         + (str(error) if isinstance(error, GitHubError) else 'unexpected reply')) from None
    if bound != (os.environ.get('GITHUB_REPOSITORY', '').lower(), base, head):
        raise HostInputs(f'PR #{number} of {bound[0]} now has base {bound[1]} and head {bound[2]}, not the job inputs')
    if not isinstance(body, str):
        raise HostInputs(f'PR #{number} has no description')
    try:
        body.encode()
    except UnicodeEncodeError:
        raise HostInputs(f'PR #{number} description is not valid UTF-8') from None
    return body


def host_observations(stream, manifest, base, head, trees, repository=None):
    try:
        pair = signed.read_json(stream.read())
    except signed.ReceiptError as error:
        raise HostInputs(f'the host receipts on stdin are not JSON: {error}') from None
    wanted = json.loads(manifest)
    groups = {row['name']: kind for kind in ('proof', 'suite') for row in wanted[kind]}
    digest = hashlib.sha256(manifest.encode()).hexdigest()
    sides = {}
    for side, commit in (('base', base), ('head', head)):
        receipt = pair.get(side) if isinstance(pair, dict) else None
        observation = receipt.get('suite_observation') if isinstance(receipt, dict) else None
        vm = receipt.get('vm') if isinstance(receipt, dict) else None
        tests = observation.get('tests') if isinstance(observation, dict) else None
        if not (isinstance(vm, dict) and isinstance(tests, list) and all(isinstance(test, dict) for test in tests)
                and (receipt.get('schema'), receipt.get('mode'), receipt.get('sha')) == ('coldbox.receipt/v1', 'local', commit)
                and (repository is None or receipt.get('repo') == repository)
                and isinstance(receipt.get('id'), str) and vm.get('name') == receipt['id'] and vm.get('destroyed') is True
                and (observation.get('schema'), observation.get('commit'), observation.get('tree'),
                     observation.get('suite_sha256')) == ('coldbox.suite-observation/v1', commit, trees[side], digest)):
            raise HostInputs(f'the {side} host receipt is not a destroyed Coldbox VM run of this manifest at {commit}')
        rows = {test.get('name'): test for test in tests}
        if len(rows) != len(tests) or {name: test.get('group') for name, test in rows.items()} != groups:
            raise HostInputs(f'the {side} host receipt does not list exactly the manifest tests')
        exits = [test.get(f'{side}_exit') for test in tests]
        verdict = 'PASS' if all(code == 0 for code in exits) else 'FAIL'
        if (observation.get('result'), receipt.get('exit'), observation.get('tests_ran')) != (verdict, int(verdict == 'FAIL'), len(tests)):
            raise HostInputs(f'the {side} host receipt result does not match its test exits')
        sides[side] = receipt, rows
    (base_receipt, base_rows), (head_receipt, head_rows) = sides['base'], sides['head']
    observation = head_receipt['suite_observation']
    if base_receipt['id'] == head_receipt['id'] or (
            observation.get('base_receipt'), observation.get('base_commit'), observation.get('base_tree')) != (
            base_receipt['id'], base, trees['base']):
        raise HostInputs('the head host receipt does not name the separate base host receipt')
    if type(observation.get('tests_ran')) is not int or observation['tests_ran'] <= 0:
        raise HostInputs('Coldbox did not observe a positive test count on head')
    outputs = {case['name']: json.loads(case['argv'][-1]) for case in wanted['proof'] if ':' ':' not in case['name']}
    rows = []
    for name, group in groups.items():
        before, after = base_rows[name], head_rows[name]
        if (not all(type(value) is int for value in (before.get('base_exit'), after.get('base_exit'), after.get('head_exit')))
                or before['base_exit'] != after['base_exit']):
            raise HostInputs(f'the host receipts disagree on the base exit of {name}')
        row = {'name': name, 'kind': group, 'base_exit': before['base_exit'], 'head_exit': after['head_exit']}
        if name in outputs:
            old, new = outputs[name]
            if (row['base_exit'], row['head_exit']) == (int(old != new), 0):
                row.update(base_output=old, head_output=new)
        rows.append(row)
    return rows, head_receipt, base_receipt['id']


def host_verdict(rows, what):
    unclear = [f"{row['name']} exited {row['head_exit']}" for row in rows if row['head_exit'] not in (0, 1)]
    if unclear:
        return 'INCOMPLETE', f'{what} gave no test verdict on head: ' + ', '.join(unclear)
    failed = [row['name'] for row in rows if row['head_exit']]
    return ('FAIL', f'{what} failed on head: ' + ', '.join(failed)) if failed else None


def invariant(test):
    return (test.get('kind'), test['base_exit'], test['head_exit']) == ('acceptance', 0, 0)


def typed_rows(claim_type, rows):
    if claim_type == 'feature':
        kinds = {(3, 0): 'missing-on-base'}
    elif claim_type == 'refactor':
        kinds = {(0, 0): 'acceptance'}
    else:
        return rows
    classified = []
    for row in rows:
        kind = kinds.get((row['base_exit'], row['head_exit']), 'regression' if row['head_exit'] == 1 else 'unproven')
        if claim_type == 'feature' and ':' ':' not in row['name'] and row['head_exit'] == 0:
            kind = 'proof' if 'head_output' in row else 'unproven'
        classified.append({**row, 'kind': kind})
    return classified


def host_proof_check(claim_type, proofs, base_id, head_id):
    if any(':' ':' not in row['name'] for row in proofs):
        qualifies = invariant if claim_type == 'refactor' else observed_proof
        missing = [row['name'] for row in proofs if not qualifies(row)
                   or (':' ':' not in row['name'] and 'head_output' not in row)]
        return host_verdict(proofs, 'proofs') or (
            ('INCOMPLETE', 'missing the required base/head evidence for ' + ', '.join(missing)) if missing else
            ('PASS', f'proofs matched the expected outcomes in base VM {base_id} and head VM {head_id}'))
    if claim_type == 'refactor':
        changed = [f"{row['name']} exited {row['base_exit']}" for row in proofs if row['base_exit'] != 0]
        return host_verdict(proofs, 'invariant tests') or (
            ('INCOMPLETE', 'invariant tests did not pass on base: ' + ', '.join(changed)) if changed else
            ('PASS', f'{len(proofs)} invariant tests passed on base in VM {base_id} and on head in VM {head_id}'))
    if claim_type == 'feature':
        unproven = [f"{row['name']} exited {row['base_exit']}" for row in proofs if row['base_exit'] != 3]
        return host_verdict(proofs, 'proof tests') or (
            ('INCOMPLETE', 'proof tests were not missing on base only names the change adds: ' + ', '.join(unproven)) if unproven else
            ('PASS', f'{len(proofs)} proof tests were missing on base only names the change adds in VM {base_id} '
                     f'and passed on head in VM {head_id}'))
    unproven = [f"{row['name']} exited {row['base_exit']}" for row in proofs if row['base_exit'] != 1]
    return host_verdict(proofs, 'proof tests') or (
        ('INCOMPLETE', 'proof tests did not fail on base: ' + ', '.join(unproven)) if unproven else
        ('PASS', f'{len(proofs)} proof tests failed on base in VM {base_id} and passed on head in VM {head_id}'))


OWNER_EXCEPTION_KEYS = {'repository', 'pull_request', 'head', 'reason'}


def unique_keys(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError('duplicate key')
    return dict(pairs)


def visited(path):
    pending, current, hops = list(Path(path).absolute().parts), None, 0
    while pending:
        part = pending.pop(0)
        current = Path(part) if current is None else current.parent if part == '..' else current if part == '.' else current / part
        yield current
        if current.is_symlink():
            hops += 1
            if hops > 40:
                raise OSError('too many symlinks')
            target = Path(os.readlink(current))
            current = current.parent
            pending = [*target.parts, *pending]
            if target.is_absolute():
                current = None


def owner_exception(root, number, head):
    folder = os.environ.get('XDG_CONFIG_HOME') or os.path.join(os.path.expanduser('~'), '.config')
    path, checkout = Path(folder, 'coldverify', 'owner-exceptions.json'), Path(root).resolve()
    try:
        inside = any(found == checkout or checkout in found.parents for found in visited(path))
    except OSError as error:
        return 'INCOMPLETE', f'could not read the owner exception record: {type(error).__name__}'
    if inside:
        return 'INCOMPLETE', 'the owner exception record is inside the checkout the change controls; it was not read'
    try:
        entries = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique_keys)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        return 'INCOMPLETE', f'could not read the owner exception record: {type(error).__name__}'
    if not isinstance(entries, list) or not all(
            isinstance(entry, dict) and set(entry) == OWNER_EXCEPTION_KEYS and isinstance(entry['repository'], str)
            and type(entry['pull_request']) is int and entry['pull_request'] > 0 and isinstance(entry['head'], str)
            and re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', entry['head']) and isinstance(entry['reason'], str)
            and entry['reason'].strip() for entry in entries):
        return 'INCOMPLETE', 'the owner exception record is malformed; each entry needs exactly repository, pull_request, head and reason'
    repository = os.environ.get('GITHUB_REPOSITORY', '').lower()
    for entry in entries:
        if (entry['repository'].lower(), entry['pull_request'], entry['head']) == (repository, number, head):
            return 'INCOMPLETE', clip(f'owner exception for PR #{number} at exact head {head} is logged and never makes this '
                                      f'receipt PASS: {entry["reason"].strip()}')
    return None


def host_receipt(root, number, base, head, verifier, stream=None, *, output=None, sign_key=None, signer=None):
    root = Path(root)
    if os.environ.get('GITHUB_ACTIONS') == 'true' or coldbox_guest():
        print('coldverify: --host-receipt runs only on the trusted host, never in CI or a guest', file=sys.stderr, flush=True)
        return 1 if output is not None else 3
    tree = revision(root, f'{head}^{{tree}}')
    if revision(root, 'HEAD') != head or not tree:
        print(f'coldverify: --host-receipt needs a checkout of {head}', file=sys.stderr, flush=True)
        return 2 if output is not None else 3
    body = claim = manifest = ''
    builders, claim_type = [], None
    checks, repro, run, procedure_steps, attested = {}, None, None, [], {}
    try:
        body = host_pull(root, number, base, head)
        claim = claim_from(body)
        builders = builder_set(builders_from(body))
        claim_type = claim_type_from(body)
        if not claim:
            raise HostInputs('no "## Claim" section in the PR description')
        if sign_key and not has_typed_claim(body):
            raise HostInputs('signing needs exactly one nonempty "## Claim" section')
        manifest = host_manifest(root, base, head, claim, builders, claim_type)
        if stream is None:
            if owner_exception(root, number, head):
                raise HostInputs('an owner exception record applies to this head, so no manifest is issued')
            if output is None:
                print(manifest, end='', flush=True)
            else:
                output['data'] = json.loads(manifest)
            return 0
        ensure_pr_history(root, base, head)
        rows, observed, base_id = host_observations(stream, manifest, base, head,
                                                    {'base': revision(root, f'{base}^{{tree}}'), 'head': tree},
                                                    os.environ['GITHUB_REPOSITORY'] if sign_key else None)
    except (HostInputs, verify_repro.NoRepro) as error:
        checks = {'claim': ('PASS', 'claim stated') if claim else ('INCOMPLETE', 'no claim read'),
                  'repro': ('INCOMPLETE', str(error)), **dict.fromkeys(('tests', 'tamper', 'criteria'), ('INCOMPLETE', 'not run'))}
    else:
        proofs = typed_rows(claim_type, [row for row in rows if row['kind'] == 'proof'])
        suite = [row for row in rows if row['kind'] == 'suite']
        checks['claim'] = ('PASS', 'claim stated')
        checks['repro'] = host_proof_check(claim_type, proofs, base_id, observed['id'])
        checks['tests'] = host_verdict(suite, 'suite modules') or (
            'PASS', f"{len(suite)} suite modules passed at {head} in VM {observed['id']}")
        repro = {'result': checks['repro'][0], 'base': base, 'head': head, 'backend': 'coldbox', 'tests': proofs,
                 **({'host': observed['host']} if not sign_key and isinstance(observed.get('host'), str) else {}),
                 **({'claim_type': claim_type} if claim_type else {})}
        run = {'schema_version': 1, 'result': checks['tests'][0], 'reason': checks['tests'][1], 'head': head, 'tree': tree,
               'command': ['coldbox', 'run', '--trusted-suite', 'MANIFEST'], 'exit_code': observed['exit'],
               'tests_ran': len(proofs), 'tests_source': None, 'steps': [], 'backend': 'coldbox'}
        wanted = json.loads(manifest)
        procedure_steps = [{'step': f"{side} VM {vm}: {row['name']}",
                            'command': shlex.join(row['argv'] if kind == 'suite' else [row['name']]
                                                  if ':' ':' not in row['name'] else
                                                  ['python3', '-I', GUEST_REPRO, '--case', *row['argv'][4:6]])}
                           for side, vm in (('base', base_id), ('head', observed['id']))
                           for kind in ('proof', 'suite') for row in wanted[kind]]
        checks['tamper'] = tamper_check(root, repro, claim, (number, body))
        attested = attested_criteria(root, repository=os.environ['GITHUB_REPOSITORY'], number=number, claim=claim,
                                     base=base, head=head, observed_tests=[p for p in proofs if ':' ':' in p['name']],
                                     flows={p['name']: {'base': p['base_output'], 'head': p['head_output']}
                                            for p in proofs if 'head_output' in p},
                                     is_proof=invariant if claim_type == 'refactor' else observed_proof)
        checks.update(attested['checks'])
    exception = owner_exception(root, number, head)
    if exception:
        checks['owner_exception'] = exception
    receipt = settle({'schema_version': SCHEMA_VERSION, 'claim': claim, 'commit': head, 'tree': tree,
                      'fingerprint': {'tree': tree, 'recipe': hashlib.sha256(manifest.encode()).hexdigest(), 'environment': None},
                      'pull_request': number, 'builders': builders,
                      'command': ['coldverify', '--host-receipt', str(number), base, head], 'verifier': verifier,
                      'environment': {'host': 'trusted-host' if sign_key else platform.node(),
                                      'os': platform.platform(), 'python': platform.python_version(),
                                      'backend': 'coldbox', 'isolation': 'coldbox-vm', 'guest_id': None},
                      'deployed': None, 'procedure': procedure_steps, 'artifacts': [],
                      'acceptance_criteria': attested.get('acceptance_criteria', []),
                      'criteria_verifier': attested.get('criteria_verifier'), 'risk': attested.get('risk'), 'suggestion': None,
                      'checks': checks, 'repro': repro, 'run': run, 'flows': None})
    if sign_key:
        try:
            target = signed.binding(os.environ.get('GITHUB_REPOSITORY'), number, base, head, tree)
            if repro is None:
                raise signed.ReceiptError('signing needs a bound pair of Coldbox host observations')
            data = signed.sign({**receipt, 'builder_identity': attested.get('builder_identity')},
                               target, signer, sign_key, root)
        except signed.ReceiptError as error:
            print(f'COLDVERIFY RECEIPT INCOMPLETE: {error}', file=sys.stderr, flush=True)
            return 2
        if output is None:
            sys.stdout.write(data.decode())
        else:
            output['data'] = signed.read_json(data)
        return CODES.get(receipt['result'], 1)
    if len(json.dumps(receipt, indent=2)) > CHECK_TEXT_LIMIT:
        receipt = settle({**receipt, 'claim': '', 'builders': [], 'procedure': [], 'acceptance_criteria': [], 'criteria_verifier': None,
                          'risk': None, 'repro': None, 'run': None,
                          'checks': {name: (result, clip(reason)) for name, (result, reason) in checks.items()}},
                         'receipt', ('INCOMPLETE', f'the receipt is over the {CHECK_TEXT_LIMIT}-character check run text'))
    payload = {**check_run(receipt, head, 'completed'),
               'conclusion': 'success' if receipt['result'] == 'PASS' else 'failure'}
    if output is None:
        print(json.dumps(payload), flush=True)
    else:
        output['data'] = payload
    return CODES.get(receipt['result'], 1)
