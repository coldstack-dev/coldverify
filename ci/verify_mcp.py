"""Serve read-only coldverify tools to an agent as an MCP server on stdin and stdout. Runs no repository code."""
import argparse
from collections import deque
from contextlib import redirect_stdout
import json
import math
import os
from pathlib import Path
import re
import sys
import tomllib

from proof_card import proof_card
import verify_diff
import verify_doctor as doctor
import verify_history

PROTOCOLS = ('2025-11-25', '2025-06-18', '2024-11-05')
FRAME_BYTES = 64 * 1024
MAX_HEADER_BYTES = 8192
MAX_LENGTH_DIGITS = 19
LENGTH_HEADER = re.compile(rb'(?<![ \t])[ \t]*+content-length[ \t]*+:[ \t]*+([0-9]++)[ \t]*+\r?\n', re.IGNORECASE)
OTHER_HEADER = re.compile(rb'(?!content-length[ \t]*:)[a-z][a-z0-9-]*+[ \t]*+:[\t\x20-\x7e]*+\r?\n', re.IGNORECASE)
HEADER_START = re.compile(rb'[a-z]', re.IGNORECASE)
NAME = rb'(?![a-z0-9-]*content-length)[a-z][a-z0-9-]*+[ \t]*+:'
FRAME_START = re.compile(rb'content-(?:length|type)|(?=[^\n]{%d}|[^\n]*\r\n)%b' % (MAX_HEADER_BYTES, NAME), re.IGNORECASE)
HEADER_NAME = re.compile(rb'(?<![a-z0-9-])[0-9-]++(%b)|(?<![ \t])[ \t]*+(?:content-(?:length|type)(?!")|(?<![a-z0-9-])%b)'
                         % ((NAME + rb'(?!//)',) * 2), re.IGNORECASE)
LENGTH_NAME = re.compile(rb'content-length[ \t]*+:', re.IGNORECASE)
BLANK_LINE = re.compile(rb'\r?\n')
PADDING = re.compile(rb'[ \t]*+')
JSON_EDGES = (b'{', b'}', b'[', b']', b'"', b',')
CARD_LIMIT = 20_000
HISTORY_DEFAULT, HISTORY_MAX = 20, 100
FIELD_LIMIT = 200
MAX_PROOFS = 5
DIFF_BYTES = 60_000
MAX_ID_BYTES = 1000
MAX_DIFF_ENTRIES = 1000
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603

REPO = {'type': 'string', 'minLength': 1,
        'description': 'Repository directory. Defaults to the pinned repository, or else the current directory.'}
RECEIPT_PATH = {'type': 'string', 'minLength': 1,
                'description': f'Receipt path relative to the repository root. Defaults to {doctor.RECEIPT}.'}
DIFF_RECEIPT = {'type': 'string', 'minLength': 1,
                'description': 'Receipt path relative to the repository root. Give both receipts, or neither to compare '
                               'the two newest archived runs.'}
LIMIT = {'type': 'integer', 'minimum': 1, 'maximum': HISTORY_MAX, 'default': HISTORY_DEFAULT,
         'description': 'How many of the newest runs to return.'}


class RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class ToolError(Exception):
    pass


class FrameError(Exception):
    pass


def scrub(value):
    if isinstance(value, str):
        return doctor.clean(value)[0]
    if isinstance(value, list):
        return [scrub(item) for item in value]
    if isinstance(value, dict):
        return {key: scrub(item) for key, item in value.items()}
    return value


def check_health(path):
    report = doctor.diagnose(path)
    return report, not report['ok']


def check_status(path):
    report = doctor.read_status(path)
    return report, not report['ok']


def read_receipt(path, receipt_path=doctor.RECEIPT):
    repository = doctor.Repository(path)
    found = doctor.summarize_receipt(repository, *doctor.load_receipt(repository, receipt_path))
    return found, found['error'] is not None


def read_proof_card(path, receipt_path=doctor.RECEIPT):
    repository = doctor.Repository(path)
    receipt, error = doctor.load_receipt(repository, receipt_path)
    if receipt is None:
        raise ToolError(error or 'there is no receipt at that path')
    try:
        card = proof_card(scrub(receipt))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise ToolError('the receipt is corrupt: it cannot be formatted as a proof card') from None
    found = doctor.summarize_receipt(repository, receipt, None)
    markdown, truncated = doctor.clean(card, CARD_LIMIT)
    return {'freshness': found['freshness'], 'commit': found['commit'], 'head': found['head'],
            'markdown': markdown, 'truncated': truncated}, False


def history_entry(item):
    def short(text):
        return doctor.clean(text, FIELD_LIMIT)[0]

    proofs = [{'strategy': proof['strategy'], 'name': short(proof['name'])} for proof in item['proofs'][:MAX_PROOFS]]
    return {'archived_at': short(item['archived_at']), 'commit': short(item['commit']), 'result': item['result'],
            'change_type': short(item['change_type']), 'pull_request': item['pull_request'],
            'path_count': len(item['paths']), 'proof_count': len(item['proofs']), 'proofs': proofs}


def read_history(path, limit=HISTORY_DEFAULT):
    repository = doctor.Repository(path)
    common = repository.git_directory('--path-format=absolute', '--git-common-dir')
    if common is None:
        raise ToolError('the Git directory could not be found')
    archive = doctor.contained(common, str(verify_history.ARCHIVE))
    newest, total, unreadable = deque(maxlen=limit), 0, 0
    try:
        if archive.is_file() and archive.stat().st_size > verify_history.ARCHIVE_BYTES:
            raise ToolError(f'the history is larger than {verify_history.ARCHIVE_BYTES} bytes')
        for item in verify_history.records(archive):
            if item is None:
                unreadable += 1
            else:
                total += 1
                newest.appendleft(item)
    except (OSError, RecursionError):
        raise ToolError('the history could not be read') from None
    return {'total': total, 'returned': len(newest), 'truncated': total > len(newest), 'unreadable': unreadable,
            'entries': [history_entry(item) for item in newest]}, False


def tool_result(payload, failed):
    return {'content': [{'type': 'text', 'text': json.dumps(payload, allow_nan=False)}], 'isError': failed}


def success(identifier, result):
    return {'jsonrpc': '2.0', 'id': identifier, 'result': result}


def encode(response):
    return json.dumps(response, allow_nan=False).encode()


def largest_size(payload):
    """Return the size of the whole response to a request with the longest allowed id."""
    return len(encode(success('x' * MAX_ID_BYTES, tool_result(payload, False))))


def read_diff(path, base_receipt=None, head_receipt=None):
    if (base_receipt is None) != (head_receipt is None):
        raise RpcError(INVALID_PARAMS, 'base_receipt and head_receipt go together')
    repository = doctor.Repository(path)
    if base_receipt is None:
        source, runs = 'history', verify_diff.load_archived(repository)
    else:
        source = 'receipts'
        runs = [verify_diff.load_receipt(repository.root, relative, side)
                for relative, side in zip((base_receipt, head_receipt), verify_diff.SIDES)]
    return verify_diff.fit(verify_diff.compare(source, *runs, limit=MAX_DIFF_ENTRIES), largest_size, DIFF_BYTES), False


TOOLS = {
    'verify_doctor': (check_health, {'repo': REPO},
                      'Check Python, Git, toolchains, the repository and its receipt. Runs no tests.'),
    'verify_receipt': (read_receipt, {'repo': REPO, 'receipt_path': RECEIPT_PATH},
                       'Read a verify receipt: result, checks and freshness. Fresh means the receipt is for HEAD; '
                       'uncommitted changes are not compared.'),
    'verify_proof_card': (read_proof_card, {'repo': REPO, 'receipt_path': RECEIPT_PATH},
                          'Format a verify receipt as a Markdown proof card. Check freshness before relying on it.'),
    'verify_history': (read_history, {'repo': REPO, 'limit': LIMIT},
                       'List the newest archived verify runs, newest first.'),
    'verify_status': (check_status, {'repo': REPO},
                      'Summarize HEAD, the working tree, the receipt verdict and freshness, and which tools are on PATH. '
                      'Runs no tests and verifies nothing.'),
    'verify_diff': (read_diff, {'repo': REPO, 'base_receipt': DIFF_RECEIPT, 'head_receipt': DIFF_RECEIPT},
                    'Compare two receipts, or the two newest archived runs, and list regressions. Long lists are '
                    'cut and marked truncated. Runs no tests and verifies nothing.'),
}


def tool_list():
    return [{'name': name, 'description': description,
             'inputSchema': {'type': 'object', 'properties': properties, 'additionalProperties': False},
             'annotations': {'readOnlyHint': True, 'destructiveHint': False, 'idempotentHint': True, 'openWorldHint': False}}
            for name, (_, properties, description) in TOOLS.items()]


def validate(arguments, properties):
    if not isinstance(arguments, dict):
        raise RpcError(INVALID_PARAMS, 'arguments must be an object')
    if arguments.keys() - properties.keys():
        raise RpcError(INVALID_PARAMS, 'unknown argument; allowed: ' + ', '.join(properties))
    for name, value in arguments.items():
        schema = properties[name]
        if schema['type'] == 'string':
            if not isinstance(value, str) or not value or '\0' in value:
                raise RpcError(INVALID_PARAMS, f'{name} must be a non-empty string')
        elif type(value) is not int or not schema['minimum'] <= value <= schema['maximum']:
            raise RpcError(INVALID_PARAMS, f"{name} must be an integer from {schema['minimum']} to {schema['maximum']}")


def select_repository(requested, pinned):
    if requested is None:
        return pinned or '.'
    try:
        directory = doctor.directory_at(requested)
    except doctor.RepositoryError:
        directory = None
    if pinned is not None and directory not in (pinned, doctor.enclosing(pinned)):
        raise RpcError(INVALID_PARAMS, 'this server is pinned to another repository')
    if directory is None:
        raise RpcError(INVALID_PARAMS, 'repo is not a readable directory')
    return pinned or directory


def call_tool(params, pinned):
    if params.keys() - {'name', 'arguments', '_meta'}:
        raise RpcError(INVALID_PARAMS, 'unknown parameter; allowed: name, arguments, _meta')
    name = params.get('name')
    if not isinstance(name, str) or name not in TOOLS:
        raise RpcError(INVALID_PARAMS, 'unknown tool')
    handler, properties, _ = TOOLS[name]
    arguments = params.get('arguments', {})
    validate(arguments, properties)
    options = {key: value for key, value in arguments.items() if key != 'repo'}
    try:
        payload, failed = handler(select_repository(arguments.get('repo'), pinned), **options)
    except doctor.PathEscape as error:
        raise RpcError(INVALID_PARAMS, str(error)) from None
    except (ToolError, verify_diff.DiffError, doctor.RepositoryError, doctor.HeadUnreadable) as error:
        payload, failed = {'error': str(error)}, True
    return tool_result(payload, failed)


def initialize(params):
    requested = params.get('protocolVersion')
    if not isinstance(requested, str):
        raise RpcError(INVALID_PARAMS, 'protocolVersion must be a string')
    project = tomllib.loads((Path(__file__).resolve().parent.parent / 'pyproject.toml').read_text(encoding='utf-8'))
    return {'protocolVersion': requested if requested in PROTOCOLS else PROTOCOLS[0],
            'capabilities': {'tools': {}},
            'serverInfo': {'name': 'coldverify', 'version': project['project']['version']}}


def dispatch(method, params, pinned):
    if not isinstance(params, dict):
        raise RpcError(INVALID_PARAMS, 'params must be an object')
    if method == 'initialize':
        return initialize(params)
    if method == 'tools/call':
        return call_tool(params, pinned)
    if method not in ('ping', 'tools/list'):
        raise RpcError(METHOD_NOT_FOUND, 'method not found')
    if params.keys() - {'_meta'}:
        raise RpcError(INVALID_PARAMS, 'unknown parameter; allowed: _meta')
    return {} if method == 'ping' else {'tools': tool_list()}


def failure(identifier, code, message):
    return {'jsonrpc': '2.0', 'id': identifier, 'error': {'code': code, 'message': message}}


def respond(frame, pinned=None):
    """Return the response to one frame, or None when it needs no response."""
    try:
        request = json.loads(frame.decode('utf-8'), parse_constant=doctor.reject_constant)
    except (ValueError, RecursionError):
        return failure(None, PARSE_ERROR, 'the message is not valid JSON')
    if not isinstance(request, dict):
        return failure(None, INVALID_REQUEST, 'the message must be one JSON-RPC object')
    identifier, method = request.get('id'), request.get('method')
    known = isinstance(identifier, str) or type(identifier) is int
    if known and len(encode(identifier)) > MAX_ID_BYTES:
        return failure(None, INVALID_REQUEST, f'the id is larger than {MAX_ID_BYTES} bytes')
    if request.get('jsonrpc') != '2.0' or not isinstance(method, str) or 'id' in request and not known:
        return failure(identifier if known else None, INVALID_REQUEST, 'the message is not a valid JSON-RPC 2.0 request')
    if 'id' not in request:
        return None
    try:
        return success(identifier, dispatch(method, request.get('params', {}), pinned))
    except RpcError as error:
        return failure(identifier, error.code, str(error))
    except Exception:
        return failure(identifier, INTERNAL_ERROR, 'internal error')


class MessageReader:
    """Reads newline-delimited and Content-Length messages without waiting for bytes it does not need."""

    def __init__(self, source):
        self.source = source
        self.buffer = bytearray()
        self.position = 0
        self.body_end = math.inf
        self.framed = self.lost = self.in_headers = self.resume = False

    def read(self):
        """Return the next message, or None at the end of the input. Raises FrameError."""
        if self.lost and not self.recover():
            return None
        self.framed = False
        while True:
            padding = self.take_padding()
            line = self.take_line(MAX_HEADER_BYTES)
            if not padding and not line:
                return None
            if not line.endswith(b'\n') and not FRAME_START.match(line):
                line += self.take_line(FRAME_BYTES + 1 - len(line))
            if FRAME_START.match(line):
                self.unread(line)
                return self.read_frame(padding)
            if self.rewind_to_header(line):
                raise self.malformed()
            if padding + len(line) > FRAME_BYTES:
                if self.finish_line(line):
                    raise self.malformed()
                raise self.too_large()
            if line.strip():
                return line

    def read_frame(self, size):
        self.framed = True
        length = None
        while self.buffer or self.fill():
            if self.buffer == b'\r':
                self.fill()
            if blank := BLANK_LINE.match(self.buffer):
                self.take(blank.end())
                return self.read_body(length)
            line = self.take_line(max(MAX_HEADER_BYTES - size, 0)) if HEADER_START.match(self.buffer) else b''
            header = LENGTH_HEADER.search(line)
            if header and (header.start() or length is not None) or not (header or OTHER_HEADER.fullmatch(line)):
                self.unread(line)
                raise self.malformed(in_headers=True)
            size += len(line)
            length = header[1] if header else length
        raise self.malformed()

    def read_body(self, length):
        if length is None:
            raise self.malformed()
        known = len(length) <= MAX_LENGTH_DIGITS
        if not known or int(length) > FRAME_BYTES:
            self.lost = self.resume = True
            self.body_end = self.position + int(length) if known else math.inf
            raise self.too_large()
        while len(self.buffer) < int(length):
            if not self.fill():
                raise self.malformed()
        return self.take(int(length))

    def reject(self, body):
        """Scan a framed body again for the next message, because its length may have been wrong."""
        self.body_end = self.position
        self.unread(body)
        self.lost, self.resume = True, False

    def recover(self):
        """Move to the next valid Content-Length frame, or past a body that was too large. Returns False at the end
        of the input. A block is the good header lines read so far, or None in a bad block, which must never run."""
        start, line, named, block = b'', b'', False, None if self.in_headers else b''
        self.in_headers = False
        while True:
            if self.position == self.body_end:
                self.body_end = math.inf
                if not self.header_continues(line, block):
                    start, line, named, block = b'', b'', False, b''
                    if self.resume:
                        self.lost = False
                        return True
            part = self.take_line(min(MAX_HEADER_BYTES, self.body_end - self.position))
            if not part:
                return False
            start = (start + part).lstrip(b' \t')[:MAX_HEADER_BYTES]
            line = line[-MAX_HEADER_BYTES:] + part
            header = LENGTH_HEADER.search(line)
            if header:
                if line[:header.start()].strip():
                    block = b''
                indented = block and line[:1].isspace()
                if block is not None and not indented and len(block + header[0]) <= MAX_HEADER_BYTES:
                    self.unread(block + header[0])
                    self.lost, self.body_end = False, math.inf
                    return True
                block, self.body_end = None, math.inf
            elif not line.endswith(b'\n'):
                named = named or (FRAME_START.match(start) or HEADER_NAME.search(line)) is not None
                continue
            elif BLANK_LINE.fullmatch(line):
                if block is None:
                    self.body_end = math.inf
                block = b''
            elif block == b'' and start.startswith(JSON_EDGES) and line.rstrip().endswith(JSON_EDGES):
                pass
            elif named and (line.endswith(b'\r\n') or FRAME_START.match(start)):
                block = None
            elif block is not None:
                block = self.extend_block(block, line)
            start, line, named = b'', b'', False

    def header_continues(self, line, block):
        """Return whether a bad block or a Content-Length header that started before the unread input ends in it."""
        rest = self.take_line(MAX_HEADER_BYTES)
        self.unread(rest)
        line = line[-MAX_HEADER_BYTES:] + rest
        if block is None and BLANK_LINE.fullmatch(line):
            return True
        header = LENGTH_HEADER.search(line)
        return header is not None and len(header[0].lstrip(b' \t')) > len(rest)

    def extend_block(self, block, line):
        header = line
        if not block:
            if LENGTH_NAME.search(line):
                return None
            if not FRAME_START.match(line.lstrip(b' \t')):
                name = HEADER_NAME.search(line)
                line = line[name.start(name.lastindex or 0):] if name else b''
            header = line.lstrip(b' \t')
            if not FRAME_START.match(header):
                return b''
        block += line
        return block if OTHER_HEADER.fullmatch(header) and len(block) <= MAX_HEADER_BYTES else None

    def finish_line(self, line):
        """Discard the rest of a line. Returns True if it stopped at a valid header inside the line."""
        while line and not line.endswith(b'\n'):
            seen = line[-MAX_HEADER_BYTES:]
            line = self.take_line(MAX_HEADER_BYTES)
            if self.rewind_to_header(seen + line):
                return True
        return False

    def rewind_to_header(self, line):
        header = LENGTH_HEADER.search(line)
        if header is None or header.start() == 0 or header.end() - header.start() > MAX_HEADER_BYTES:
            return False
        self.unread(line[header.start():])
        return True

    def malformed(self, in_headers=False):
        self.framed = self.lost = True
        self.in_headers = in_headers
        return FrameError('the Content-Length frame is malformed')

    def too_large(self):
        return FrameError(f'the message is larger than {FRAME_BYTES} bytes')

    def take_padding(self):
        size = 0
        while self.buffer or self.fill():
            size += len(self.take(PADDING.match(self.buffer).end()))
            if self.buffer:
                break
        return size

    def take_line(self, limit):
        searched = 0
        while (end := self.buffer.find(b'\n', searched, limit)) < 0 and len(self.buffer) < limit:
            searched = len(self.buffer)
            if not self.fill():
                break
        return self.take(end + 1 if end >= 0 else limit)

    def take(self, size):
        data = bytes(self.buffer[:size])
        del self.buffer[:size]
        self.position += len(data)
        return data

    def unread(self, data):
        self.buffer[:0] = data
        self.position -= len(data)

    def fill(self):
        data = self.source.read1(FRAME_BYTES)
        self.buffer += data
        return bool(data)


def serve(source, sink, pinned=None):
    reader = MessageReader(source)
    while True:
        try:
            message = reader.read()
            if message is None:
                return
            response = respond(message, pinned)
            if reader.framed and response and response.get('error', {}).get('code') == PARSE_ERROR:
                reader.reject(message)
        except FrameError as error:
            response = failure(None, INVALID_REQUEST, str(error))
        if response is not None:
            data = encode(response)
            sink.write(b'Content-Length: %d\r\n\r\n' % len(data) + data if reader.framed else data + b'\n')
            sink.flush()


def cli(argv, output=None):
    parser = argparse.ArgumentParser(prog='coldverify mcp', description=__doc__, allow_abbrev=False,
                                     epilog='Tools: ' + ', '.join(TOOLS) + '. Exit 0: the client disconnected. Exit 2: bad arguments.')
    parser.add_argument('--repo', metavar='PATH', help='Serve only this repository and reject requests for any other')
    args = parser.parse_args(argv)
    pinned = None
    if args.repo is not None:
        try:
            pinned = doctor.directory_at(args.repo)
        except doctor.RepositoryError:
            parser.error('--repo is not a readable directory')
    if sys.stdin is None or sys.stdout is None:
        return 0
    stdout = sys.stdout
    try:
        with redirect_stdout(sys.stderr):
            serve(sys.stdin.buffer, stdout.buffer, pinned)
    except ConnectionError:
        with open(os.devnull, 'wb') as sink:
            os.dup2(sink.fileno(), stdout.fileno())
    return 0
