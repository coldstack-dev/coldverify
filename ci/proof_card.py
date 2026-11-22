import json
from pathlib import Path
import sys

from verify_receipt import markdown_code, markdown_field


def proof_card(receipt):
    statuses = ('PASS', 'FAIL', 'INCOMPLETE')
    result = receipt['result']
    if result not in statuses:
        raise ValueError('unknown receipt result')
    target = receipt.get('deployed')
    scope = f' against {markdown_code(target)}' if target else ''
    lines = [f'## Coldverify receipt: {result}{scope}', '']
    if commit := receipt.get('commit'):
        label = 'Flow source commit' if target else 'Commit'
        lines += [f'{label}: {markdown_code(commit)}', '']
    claim_check = receipt['checks'].get('claim')
    if receipt.get('claim') and claim_check and claim_check[0] == 'PASS':
        lines += [f"Submitted claim: {markdown_field(receipt['claim'], code=True, limit=240)}", '']
    for name, (status, _) in receipt['checks'].items():
        if status not in statuses:
            raise ValueError('unknown check result')
        lines.append(f'- {markdown_field(name, limit=30)}: {status}')

    rows = []
    for key, entries, label in (('repro', 'tests', 'Replay'), ('flows', 'flows', 'Flow')):
        for row in (receipt.get(key) or {}).get(entries, []):
            name = markdown_field(row['name'], code=True, limit=100)
            kind = markdown_field(row.get('kind', 'unclassified'), limit=30)
            base, head = row.get('base_exit'), row.get('head_exit')
            if any(exit_code is not None and type(exit_code) is not int for exit_code in (base, head)):
                raise ValueError('invalid exit code')
            if base is not None or head is not None:
                rows.append(f"| {label} | {name} | {base if base is not None else '—'} | "
                            f"{head if head is not None else '—'} | {kind} |")
    if rows:
        lines += ['', '| Observation | Name | Before exit | After exit | Kind |',
                  '| --- | --- | ---: | ---: | --- |', *rows]
    else:
        lines += ['', 'No before/after exits recorded.']
    return '\n'.join(lines) + '\n'


if __name__ == '__main__':
    print(proof_card(json.loads(Path(sys.argv[1]).read_bytes())), end='')
