import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

from verify_context import coldbox_guest

NAMESPACE = 'coldverify-receipt-v1'
CHECK_NAME = 'coldbox verify (signed receipt)'
APP_ID = 5897152
MAX_BYTES = 65535
SHA = re.compile(r'[0-9a-f]{40}')
REPOSITORY = re.compile(r'[A-Za-z0-9-]+/[A-Za-z0-9_.-]+')
SIGNER = re.compile(r'[A-Za-z0-9_.@-]+')


class ReceiptError(ValueError):
    pass


def unique_keys(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ReceiptError('duplicate JSON key')
    return dict(pairs)


def finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ReceiptError('nonfinite JSON number')
    return number


def read_json(data):
    try:
        return json.loads(data, object_pairs_hook=unique_keys, parse_constant=finite_float, parse_float=finite_float)
    except (ValueError, RecursionError) as error:
        if isinstance(error, ReceiptError):
            raise
        raise ReceiptError('invalid receipt JSON') from None


def canonical(document):
    try:
        return json.dumps(document, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError):
        raise ReceiptError('invalid receipt data') from None


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def binding(repository, number, base, head, tree):
    if (not matches(REPOSITORY, repository) or repository.split('/')[1] in ('.', '..')
            or type(number) is not int or number < 1 or not all(matches(SHA, sha) for sha in (base, head, tree))):
        raise ReceiptError('expected a repository, positive PR number and full base, head and tree SHAs')
    return {'repository': repository.lower(), 'pull_request': number, 'base': base, 'head': head, 'tree': tree}


def validate(receipt, target):
    if not isinstance(receipt, dict):
        raise ReceiptError('missing receipt')
    try:
        claim, result, checks = (receipt[key] for key in ('claim', 'result', 'checks'))
        verifier = receipt['verifier']
        builders = receipt['builders']
        if (not isinstance(claim, str) or not claim.strip() or not isinstance(builders, list)
                or not all(isinstance(builder, str) and builder.strip() for builder in builders)
                or not all(isinstance(verifier[key], str) and verifier[key].strip() for key in ('version', 'commit'))
                or result not in ('PASS', 'FAIL', 'INCOMPLETE') or not isinstance(checks, dict) or not checks
                or any(not isinstance(check, (tuple, list)) or len(check) != 2
                       or check[0] not in ('PASS', 'FAIL', 'INCOMPLETE')
                       or not isinstance(check[1], str) or not check[1].strip()
                       for check in checks.values())):
            raise ReceiptError('malformed receipt verdict or identity')
        if (type(receipt['pull_request']) is not int
                or (receipt['pull_request'], receipt['commit'], receipt['tree']) !=
                (target['pull_request'], target['head'], target['tree'])):
            raise ReceiptError('receipt does not match the expected PR, head and tree')
        repro, run = receipt['repro'], receipt['run']
        if ((repro['base'], repro['head'], repro['backend']) != (target['base'], target['head'], 'coldbox')
                or (run['head'], run['tree'], run['backend']) != (target['head'], target['tree'], 'coldbox')):
            raise ReceiptError('receipt does not match the host observations')
        if result == 'PASS':
            if not isinstance(receipt['builder_identity'], str) or not receipt['builder_identity'].strip():
                raise ReceiptError('PASS requires a trusted builder identity')
            if (run['result'] != 'PASS' or any(check[0] != 'PASS' for check in checks.values())
                    or not {'claim', 'repro', 'tests', 'tamper', 'criteria'} <= checks.keys()):
                raise ReceiptError('PASS requires matching host observations and passing checks')
    except (KeyError, TypeError, IndexError):
        raise ReceiptError('receipt is missing required fields') from None


def protected_file(path, root, *, private=False):
    try:
        path = Path(path).resolve(strict=True)
        metadata = path.stat()
    except (OSError, RuntimeError, TypeError, ValueError):
        raise ReceiptError('could not open a trusted key file') from None
    owners = (os.geteuid(),) if private else (0, os.geteuid())
    if (path.is_relative_to(Path(root).resolve()) or not stat.S_ISREG(metadata.st_mode)
            or metadata.st_mode & (0o077 if private else 0o022)
            or metadata.st_uid not in owners):
        raise ReceiptError('key file must be protected and outside the target checkout')
    return path


def crypto(command, data):
    env = {'PATH': os.defpath, 'LC_ALL': 'C'}
    try:
        result = subprocess.run(command, input=data, capture_output=True, env=env, cwd='/', timeout=15)
    except (OSError, subprocess.SubprocessError):
        raise ReceiptError('could not run the signature tool') from None
    if result.returncode:
        raise ReceiptError('signature rejected by the signature tool')
    return result.stdout


def host_only():
    if (os.environ.get('GITHUB_ACTIONS') == 'true' or os.environ.get('COLDBOX_GUEST') == '1'
            or coldbox_guest()):
        raise ReceiptError('signing and publishing require the trusted host')


def sign(receipt, target, signer, key, root):
    host_only()
    validate(receipt, target)
    if not matches(SIGNER, signer):
        raise ReceiptError('invalid signer identity')
    payload = {'schema': NAMESPACE, **target, 'signer': signer, 'receipt': receipt}
    private = protected_file(key, root, private=True)
    signature = crypto(['ssh-keygen', '-Y', 'sign', '-n', NAMESPACE, '-f', str(private)], canonical(payload))
    envelope = canonical({**payload, 'signature': signature.decode('ascii')})
    if len(envelope) > MAX_BYTES:
        raise ReceiptError('signed receipt exceeds the check run size limit')
    return envelope


def verify(data, target, allowed_signers, root):
    if not isinstance(data, (bytes, str)) or len(data) > MAX_BYTES:
        raise ReceiptError('signed receipt exceeds the check run size limit')
    envelope = read_json(data)
    if not isinstance(envelope, dict) or set(envelope) != {*target, 'schema', 'signer', 'receipt', 'signature'}:
        raise ReceiptError('missing or malformed signed receipt')
    signature = envelope.pop('signature')
    if (envelope['schema'] != NAMESPACE or not matches(SIGNER, envelope['signer'])
            or not isinstance(signature, str) or not signature.isascii()):
        raise ReceiptError('invalid receipt signature or signer')
    if (type(envelope['pull_request']) is not int
            or any(envelope[key] != value for key, value in target.items())):
        raise ReceiptError('signed receipt does not match the expected repository, PR, base, head and tree')
    trusted = protected_file(allowed_signers, root)
    with tempfile.TemporaryDirectory(prefix='cold-receipt-') as folder:
        detached = Path(folder) / 'receipt.sig'
        detached.write_bytes(signature.encode('ascii'))
        crypto(['ssh-keygen', '-Y', 'verify', '-n', NAMESPACE, '-f', str(trusted),
                '-I', envelope['signer'], '-s', str(detached)], canonical(envelope))
    receipt = envelope['receipt']
    validate(receipt, target)
    return receipt
