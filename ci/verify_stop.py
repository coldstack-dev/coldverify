import json
import select
import sys
from pathlib import Path

from verify_cache import git_output

RECEIPT = Path('.cold/verify-receipt.json')
NEXT = 'Next: commit the work, run coldverify, and stop only after it prints COLDVERIFY PASS'
SHOWN_PATHS = 5
SHOWN_REASON = 300
STDIN_WAIT_SECONDS = 1


def check(directory):
    top = git_output(directory, 'rev-parse', '--show-toplevel')
    if not top:
        return False, f'{directory} is not a Git checkout'
    root = Path(top)
    try:
        receipt = json.loads((root / RECEIPT).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return False, f'no coldverify receipt in this checkout ({RECEIPT} is missing)'
    except (OSError, ValueError) as error:
        return False, f'{RECEIPT} cannot be read: {error}'
    if not isinstance(receipt, dict):
        return False, f'{RECEIPT} is not a receipt'
    if receipt.get('deployed'):
        return False, 'the last receipt is for a --deployed target, which proves the deployment and not this tree'
    if receipt.get('result') != 'PASS':
        return False, f"the last receipt is {receipt.get('result')}, not PASS: {str(receipt.get('reason'))[:SHOWN_REASON]}"
    revisions = (git_output(root, 'rev-parse', 'HEAD', 'HEAD^{tree}') or '').split()
    if len(revisions) != 2:
        return False, 'HEAD cannot be read'
    commit, tree = revisions
    if (receipt.get('commit'), receipt.get('tree')) != (commit, tree):
        return False, (f"the PASS receipt is for commit {str(receipt.get('commit'))[:12]}, but HEAD is {commit[:12]}: "
                       'the tree changed after the last receipt')
    suite = receipt.get('run')
    ran_at = suite.get('head') if isinstance(suite, dict) else None
    if ran_at != commit:
        return False, (f"the receipt's suite ran at commit {str(ran_at)[:12]}, not HEAD {commit[:12]}" if ran_at else
                       f'the PASS receipt records no suite run at HEAD {commit[:12]}')
    status = git_output(root, 'status', '--porcelain', '--untracked-files=all')
    if status is None:
        return False, 'git status failed, so the working tree cannot be compared with the receipt'
    changed = [line.split(maxsplit=1)[-1] for line in status.splitlines()]
    if changed:
        more = f' and {len(changed) - SHOWN_PATHS} more' if len(changed) > SHOWN_PATHS else ''
        return False, (f'{len(changed)} uncommitted or untracked path(s) changed after the last receipt: '
                       + ', '.join(changed[:SHOWN_PATHS]) + more)
    return True, f'PASS receipt matches commit {commit[:12]} and the working tree has no other changes'


def already_continued(stream):
    try:
        if stream is None or stream.isatty() or not select.select([stream], [], [], STDIN_WAIT_SECONDS)[0]:
            return False
        payload = json.loads(stream.read())
    except (OSError, ValueError):
        return False
    return isinstance(payload, dict) and bool(payload.get('stop_hook_active'))


def run(directory):
    allowed, reason = check(directory)
    if allowed:
        print(f'COLDVERIFY STOP OK: {reason}', file=sys.stderr, flush=True)
        return 0
    if already_continued(sys.stdin):
        print(f'COLDVERIFY STOP WARNING: {reason}. The Stop hook already continued this turn (stop_hook_active), so it may '
              'end now, but the work is NOT verified: do not report it as verified', file=sys.stderr, flush=True)
        return 0
    print(f'COLDVERIFY STOP REFUSED: {reason}. {NEXT}', file=sys.stderr, flush=True)
    return 2
