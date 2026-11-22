import argparse
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import stat
import sys

from evidence_export import MARKER, RECORD
from verify_context import REDACTED, redact
from verify_fastlane import docs_only, load_release_check
from verify_trace import RESULT_PATH
from verify_flows import ARTIFACTS, EVIDENCE, REPRO as REPRO_PATH

CURRENT = Path('.cold/verify-current')
RUNS = CURRENT.with_name('verify-runs')
RUN_DIRECTORY = re.compile(r'(?:run|legacy|empty)-[0-9a-f]{32}')
RECEIPT_JSON = Path('.cold/verify-receipt.json')
RECEIPT_MD = Path('.cold/verify-receipt.md')
ADDRESS = re.compile(r'(?<![\w.:])(?:[0-9A-Fa-f:]*:)?(?:\d{1,3}\.){3}\d{1,3}(?!\w|\.\d)'
                     r'|(?<![\w:])[0-9A-Fa-f:]*:[0-9A-Fa-f:]+(?:%[\w-]+)?(?![\w:])')
REVIEWED_SCREENSHOTS = {
    ARTIFACTS / 'check-discount/base/artifacts/discount.png': '5f7736c7538cb6a678470a212dca8c5177d35eaf1bddcb11bbd1bb2ad73ef3cd',
    ARTIFACTS / 'check-discount/head/artifacts/discount.png': 'a88d00c74355caa0007437e37d13927a53d35254c569fbc06801826e197e4c50',
}


class BundleError(OSError):
    pass


def read_file(root, path):
    location = root
    for part in path.parts:
        location /= part
        if location.is_symlink():
            raise BundleError('evidence contains a symbolic link')
    if not stat.S_ISREG(location.stat().st_mode):
        raise BundleError('evidence contains a non-regular file')
    return location.read_bytes()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def published_directory(root):
    current = root / CURRENT
    if current.is_symlink():
        target = current.readlink()
        if target.parent != Path(RUNS.name) or not RUN_DIRECTORY.fullmatch(target.name):
            raise BundleError('invalid evidence directory')
        return CURRENT.parent / target
    if current.exists():
        raise BundleError('invalid evidence pointer')
    return Path()


def bundle_files(root, commit, prefix=None):
    if prefix is None:
        prefix = published_directory(root)
    receipt_data = read_file(root, prefix / RECEIPT_JSON)
    record_data = read_file(root, prefix / RECORD)
    receipt = json.loads(receipt_data)
    record = json.loads(record_data)
    if 'run_id' in receipt and receipt['run_id'] != record['run_id']:
        raise BundleError('evidence run IDs differ')
    if prefix != Path():
        run_id = record['run_id']
        marker = json.loads(read_file(root, prefix / '.cold' / MARKER))
        summary = read_file(root, prefix / RECEIPT_MD).decode('utf-8')
        if marker['provenance'].get('run_id') != run_id or (prefix.name.startswith('run-') and (
                prefix.name != 'run-' + run_id or receipt.get('run_id') != run_id or not summary.endswith(f'\nRun: `{run_id}`\n'))):
            raise BundleError('evidence run IDs differ')
    if receipt['commit'] != commit or record['repo']['commit'] != commit:
        raise BundleError('evidence has the wrong revision')
    if record['procedure']['commands'] != [step['command'] for step in receipt['procedure']]:
        raise BundleError('evidence procedures differ')

    files = {RECEIPT_JSON: receipt_data, RECORD: record_data}
    inventory = [{'path': RECEIPT_JSON.as_posix(), 'sha256': digest(receipt_data)}]
    for artifact in receipt['artifacts']:
        name = artifact['path']
        path = Path(name)
        if path.as_posix() != name or '\\' in name or '..' in path.parts or path in files or (
                path not in (REPRO_PATH, RESULT_PATH, EVIDENCE) and ARTIFACTS not in path.parents):
            raise BundleError('evidence contains an invalid or repeated artifact path')
        data = read_file(root, prefix / path)
        if digest(data) != artifact['sha256']:
            raise BundleError('artifact SHA-256 mismatch')
        files[path] = data
        inventory.append(artifact)

    if REVIEWED_SCREENSHOTS.keys() & files.keys() and any(
            digest(files.get(path, b'')) != expected for path, expected in REVIEWED_SCREENSHOTS.items()):
        raise BundleError('evidence does not match the reviewed browser screenshot pair')
    for field, path in (('repro', REPRO_PATH), ('run', RESULT_PATH), ('flows', EVIDENCE)):
        if receipt[field] is not None and path not in files:
            raise BundleError('an artifact required by the receipt is missing')
    if [{key: item[key] for key in ('path', 'sha256')} for item in record['artifacts']] != inventory[1:] + inventory[:1]:
        raise BundleError('shared evidence inventory differs from the receipt')
    return files


def redact_address(match):
    value = match[0]
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return value
    return '***'


def redact_text(text, patterns):
    text = redact(text).replace(REDACTED, '***')
    for pattern in patterns:
        text = re.sub(pattern, '***', text, flags=re.IGNORECASE)
    return ADDRESS.sub(redact_address, text)


def redact_fields(value, patterns):
    if isinstance(value, str):
        return redact_text(value, patterns)
    if isinstance(value, list):
        return [redact_fields(item, patterns) for item in value]
    if isinstance(value, dict):
        return {key: redact_fields(item, patterns) for key, item in value.items()}
    return value


def json_bytes(value):
    return (json.dumps(value, indent=2) + '\n').encode('utf-8')


def redact_bundle(files, release_check):
    patterns = release_check.PATTERNS.values()
    sanitized = {}
    for path, data in files.items():
        if path in REVIEWED_SCREENSHOTS:
            sanitized[path] = data
            continue
        try:
            content = data.decode('utf-8')
        except UnicodeDecodeError:
            raise BundleError('privacy screen cannot clear a binary artifact') from None
        if '\0' in content:
            raise BundleError('privacy screen cannot clear a binary artifact')
        if path.suffix == '.json':
            sanitized[path] = json_bytes(redact_fields(json.loads(content), patterns))
        else:
            sanitized[path] = redact_text(content, patterns).encode('utf-8')

    receipt = json.loads(sanitized[RECEIPT_JSON])
    record = json.loads(sanitized[RECORD])
    original = json.loads(files[RECORD])
    if record['repo'] != original['repo']:
        raise BundleError('privacy screen would change the evidence repository')
    for artifact in receipt['artifacts']:
        path = Path(artifact['path'])
        if path not in sanitized:
            raise BundleError('privacy screen would change an artifact path')
        artifact['sha256'] = digest(sanitized[path])
    sanitized[RECEIPT_JSON] = json_bytes(receipt)
    for artifact in record['artifacts']:
        path = Path(artifact['path'])
        if path not in sanitized:
            raise BundleError('privacy screen would change an artifact path')
        artifact['sha256'] = digest(sanitized[path])
    sanitized[RECORD] = json_bytes(record)
    return sanitized


def screen(files, release_check):
    approvals = [
        {'scope': 'evidence', 'kind': 'manual-review', 'path': path.as_posix(),
         'fingerprint': release_check.fingerprint(files[path])}
        for path in REVIEWED_SCREENSHOTS if path in files
    ]
    scanner = release_check.Scanner([], approvals=approvals) if approvals else release_check.Scanner([])
    for path, data in files.items():
        name = path.as_posix()
        if redact(name) != name:
            raise BundleError('privacy screen found an artifact path requiring redaction')
        scanner.file(data, 'evidence', name)
    if not all(finding.get('reviewed') for finding in scanner.findings):
        kinds = ', '.join(sorted({finding['kind'] for finding in scanner.findings}))
        raise BundleError(f'privacy screen blocked evidence ({kinds})')


def main():
    parser = argparse.ArgumentParser(description='Check or stage a Coldverify CI evidence directory.')
    parser.add_argument('source', type=Path)
    parser.add_argument('commit')
    parser.add_argument('destination', type=Path, nargs='?')
    args = parser.parse_args()
    try:
        prefix = published_directory(args.source)
        receipt_free = prefix == Path() or prefix.name.startswith('empty-')
        if (args.destination and receipt_free and not any((args.source / prefix / path).exists() for path in (RECEIPT_JSON, RECORD))
                and docs_only(args.source)):
            print('Coldverify evidence bundle skipped for docs-only verification')
            return 0
        files = bundle_files(args.source, args.commit, prefix)
        if args.destination:
            release_check = load_release_check()
            files = redact_bundle(files, release_check)
            screen(files, release_check)
            args.destination.mkdir()
            for path, data in files.items():
                target = args.destination / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            bundle_files(args.destination, args.commit)
            print('Coldverify evidence privacy screen PASS')
        print(f'Coldverify evidence hashes verified ({len(files)} files)')
    except BundleError as error:
        print(f'Coldverify evidence bundle failed: {error}', file=sys.stderr)
        return 1
    except FileNotFoundError:
        print('Coldverify evidence bundle failed: a required file is missing', file=sys.stderr)
        return 1
    except Exception as error:
        print(f'Coldverify evidence bundle could not be read, screened or staged ({type(error).__name__})', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
