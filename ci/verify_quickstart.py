import argparse
from pathlib import Path
import subprocess
import sys
from textwrap import indent

WORKFLOW = Path('.github/workflows/coldverify.yml')
HERE = Path(__file__).resolve().parent


def workflow_yaml():
    template = (HERE / 'starter-workflow.yml.in').read_text(encoding='utf-8')
    for module in ('evidence_bundle', 'proof_card'):
        source = (HERE / f'{module}.py').read_text(encoding='utf-8').rstrip()
        template = template.replace(f'@{module}@', indent(source, ' ' * 10))
    return template


def init(output=None):
    top = subprocess.run(['git', 'rev-parse', '--show-toplevel'], text=True, capture_output=True)
    if top.returncode:
        raise ValueError('run init inside a Git checkout')
    root = Path(top.stdout.strip()).resolve()
    path = root / WORKFLOW
    if not path.parent.resolve().is_relative_to(root):
        raise ValueError(f'{WORKFLOW.parent} points outside the checkout')
    path.parent.mkdir(parents=True, exist_ok=True)
    workflow = workflow_yaml()
    try:
        with path.open('x', encoding='utf-8') as stream:
            stream.write(workflow)
    except FileExistsError:
        print(f'coldverify init: {WORKFLOW} already exists', file=sys.stderr)
        return 1
    if output is None:
        print(f'Wrote {WORKFLOW}')
        print('Its job needs a self-hosted runner: runs-on [self-hosted, coldbox]. GitHub-hosted runners do not match.')
    else:
        output['data'] = {'workflow': str(WORKFLOW)}
    return 0


def run(argv, output=None):
    command = argv[0]
    cli = argparse.ArgumentParser(prog=f'coldverify {command}')
    cli.add_argument('--json', action='store_true', help='Print a versioned JSON result to stdout and diagnostics to stderr')
    if command == 'proof-card':
        cli.add_argument('receipt', type=Path, help='Path to a Coldverify receipt JSON file')
    args = cli.parse_args(argv[1:])
    try:
        if command == 'init':
            return init(output)
        from proof_card import proof_card
        from verify_receipt import read

        try:
            card = proof_card(read(args.receipt))
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ValueError('expected a Coldverify receipt JSON file') from None
        if output is None:
            print(card, end='')
        else:
            output['data'] = {'card': card}
        return 0
    except (OSError, ValueError) as error:
        print(f'{cli.prog}: {error}', file=sys.stderr)
        return 2
