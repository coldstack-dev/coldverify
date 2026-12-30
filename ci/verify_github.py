import argparse
import base64
import json
import os
from pathlib import Path
import sys
import time
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener, ProxyHandler

import signed_receipt as signed


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def github(path, token, body=None):
    request = Request(f'https://api.github.com/{path}', data=None if body is None else signed.canonical(body),
                      headers={'Authorization': f'Bearer {token}', 'Accept': 'application/vnd.github+json',
                               'Content-Type': 'application/json', 'User-Agent': 'coldverify',
                               'X-GitHub-Api-Version': '2022-11-28'})
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=30) as response:
            result = signed.read_json(response.read(1 << 20))
            if not isinstance(result, dict):
                raise signed.ReceiptError('invalid GitHub response')
            return result
    except (OSError, URLError, ValueError):
        raise signed.ReceiptError('GitHub rejected the request or could not be reached') from None


def jwt(key, root):
    private = signed.protected_file(key, root, private=True)

    def encode(data):
        return base64.urlsafe_b64encode(data).rstrip(b'=')

    now = int(time.time())
    message = b'.'.join(encode(signed.canonical(part)) for part in
                        ({'alg': 'RS256', 'typ': 'JWT'}, {'iss': str(signed.APP_ID), 'iat': now - 60, 'exp': now + 480}))
    signature = signed.crypto(['openssl', 'dgst', '-sha256', '-sign', str(private)], message)
    return (message + b'.' + encode(signature)).decode('ascii')


def app_token(target, key, root, comment):
    authentication = jwt(key, root)
    repository = target['repository']
    installation = github(f'repos/{repository}/installation', authentication)
    if (installation.get('app_id') != signed.APP_ID or type(installation.get('id')) is not int
            or installation['id'] < 1):
        raise signed.ReceiptError('repository has no installation of the trusted Coldbox App')
    permissions = {'contents': 'read', 'checks': 'write', 'pull_requests': 'write' if comment else 'read'}
    issued = github(f"app/installations/{installation['id']}/access_tokens", authentication,
                    {'repositories': [repository.split('/')[1]], 'permissions': permissions})
    if not isinstance(issued.get('token'), str) or not issued['token']:
        raise signed.ReceiptError('GitHub did not issue an installation token')
    return issued['token']


def live_binding(target, token, receipt):
    from verify_receipt import GitHubError, receipt_mismatch

    repository, pr, head = (target[key] for key in ('repository', 'pull_request', 'head'))
    pull = github(f'repos/{repository}/pulls/{pr}', token)
    commit = github(f'repos/{repository}/commits/{head}', token)
    try:
        actual = signed.binding(pull['base']['repo']['full_name'], pull['number'], pull['base']['sha'],
                                pull['head']['sha'], commit['commit']['tree']['sha'])
        if (pull['state'] != 'open' or actual != target or commit['sha'] != head
                or receipt_mismatch(receipt, pull)):
            raise signed.ReceiptError('current PR inputs differ from the signed receipt')
    except (AttributeError, KeyError, TypeError, GitHubError):
        raise signed.ReceiptError('could not confirm current PR inputs') from None


def publish(data, target, allowed_signers, root, *, app_key=None, dry_run=False, comment=False):
    signed.host_only()
    receipt = signed.verify(data, target, allowed_signers, root)
    result = receipt['result']
    repository, pr, head, tree = (target[key] for key in ('repository', 'pull_request', 'head', 'tree'))
    summary = f'{result} for PR #{pr} at {head}'
    if dry_run:
        return {'result': result, 'repository': repository, 'pull_request': pr, 'head': head, 'dry_run': True}
    if app_key is None:
        raise signed.ReceiptError('publication needs the Coldbox App private key')
    token = app_token(target, app_key, root, comment)
    live_binding(target, token, receipt)
    payload = {'name': signed.CHECK_NAME, 'head_sha': head, 'external_id': tree, 'status': 'completed',
               'conclusion': 'success' if result == 'PASS' else 'failure',
               'output': {'title': summary, 'summary': summary, 'text': signed.canonical(signed.read_json(data)).decode()}}
    check = github(f'repos/{repository}/check-runs', token, payload)
    if ((check.get('app') or {}).get('id'), check.get('head_sha'), check.get('external_id'), check.get('name'),
            check.get('status'), check.get('conclusion')) != (
            signed.APP_ID, head, tree, signed.CHECK_NAME, 'completed', payload['conclusion']
            ) or type(check.get('id')) is not int or check['id'] < 1:
        raise signed.ReceiptError('GitHub did not confirm the bound Coldbox App check')
    if comment:
        github(f'repos/{repository}/issues/{pr}/comments', token,
               {'body': f'{summary}. [Signed Coldbox check](https://github.com/{repository}/runs/{check["id"]}).'})
    return {'result': result, 'check_run': f'https://github.com/{repository}/runs/{check["id"]}'}


def cli(argv, output=None):
    parser = argparse.ArgumentParser(prog='coldverify signed-receipt')
    actions = parser.add_subparsers(dest='action', required=True)
    for name in ('verify', 'publish'):
        action = actions.add_parser(name)
        action.add_argument('--json', action='store_true')
        action.add_argument('receipt', type=Path)
        action.add_argument('--checkout', type=Path, required=True)
        action.add_argument('--allowed-signers', type=Path, required=True)
        for key in ('repository', 'base', 'head', 'tree'):
            action.add_argument('--' + key, required=True)
        action.add_argument('--pr', type=int, required=True)
        if name == 'publish':
            action.add_argument('--app-key', type=Path)
            action.add_argument('--dry-run', action='store_true')
            action.add_argument('--comment', action='store_true')
    args = parser.parse_args(argv)
    try:
        target = signed.binding(args.repository, args.pr, args.base, args.head, args.tree)
        with args.receipt.open('rb') as stream:
            data = stream.read(signed.MAX_BYTES + 1)
        if args.action == 'publish':
            result = publish(data, target, args.allowed_signers, args.checkout,
                             app_key=args.app_key, dry_run=args.dry_run, comment=args.comment)
        else:
            receipt = signed.verify(data, target, args.allowed_signers, args.checkout)
            result = {'result': receipt['result']}
    except (OSError, AttributeError, signed.ReceiptError) as error:
        reason = str(error) if isinstance(error, signed.ReceiptError) else 'receipt or GitHub data could not be read'
        print(f'COLDVERIFY RECEIPT INCOMPLETE: {reason}', file=sys.stderr)
        return 2
    if output is None:
        print(json.dumps(result))
    else:
        output['data'] = result
    return {'PASS': 0, 'FAIL': 1, 'INCOMPLETE': 2}[result['result']]
