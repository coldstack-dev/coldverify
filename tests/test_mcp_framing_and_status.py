from contextlib import redirect_stderr, redirect_stdout, suppress
import io
import json
import os
import queue
import shlex
import shutil
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

from test_coldverify_cli import ROOT, coldverify, git
from test_doctor_and_mcp import CLI, SCHEMA_VERSION, Fixture, frames, request, snapshot, verify_doctor, verify_mcp

with patch.object(sys, 'path', [str(ROOT / 'ci'), *sys.path]):
    import verify_backend
    import verify_criteria
    import verify_flows
    import verify_receipt
    import verify_repro
    import verify_trace

PRIVATE = 'private-customer-name'
LIMIT = verify_mcp.MAX_HEADER_BYTES
MAX = verify_mcp.FRAME_BYTES
ABANDONED = b'{"abandoned":true}'
OVERSIZED = b'Content-Length: %d\r\n\r\n' % (MAX + 1)
TRUNCATED = b'Content-Length: 999999999\r\n\r\n'
REJECTED = ('framed', None, -32600)


def ping(identifier):
    return json.dumps(request('ping', identifier=identifier)).encode()


def framed(body, headers=b''):
    return headers + b'Content-Length: %d\r\n\r\n' % len(body) + body


def sized(body, size, padding=0):
    start, end = b' ' * padding + b'Content-Length:', b'%d\r\n' % len(body)
    return start + b' ' * (size - len(start) - len(end)) + end + b'\r\n' + body


BAD_FRAMES = {
    'truncated oversized': (OVERSIZED + ABANDONED, -32600),
    'oversized and 8185 bytes': (OVERSIZED + b'x' * 8185, -32600),
    'oversized and 20000 bytes': (OVERSIZED + b'x' * 20000, -32600),
    '20 digits': (b'Content-Length: ' + b'9' * 20 + b'\r\n\r\n' + ABANDONED, -32600),
    '5000 digits': (b'Content-Length: ' + b'9' * 5000 + b'\r\n\r\n' + ABANDONED, -32600),
    'negative length': (b'Content-Length: -1\r\n\r\n' + ABANDONED, -32600),
    'text length': (b'Content-Length: abc\r\n\r\n' + ABANDONED, -32600),
    'no length': (b'Content-Type: application/json\r\n\r\n' + ABANDONED, -32600),
    'vertical tab before length': (b'Content-Length:\v18\r\n\r\n' + ABANDONED, -32600),
    'vertical tab in name': (b'Content-Length\v: 18\r\n\r\n' + ABANDONED, -32600),
    'form feed after length': (b'Content-Length: 18\f\r\n\r\n' + ABANDONED, -32600),
    'header over the limit': (sized(ping('never'), LIMIT + 1), -32600),
    'padding of 8192 spaces': (b' ' * LIMIT + framed(ping('never')), -32600),
    'padding over the message limit': (b' ' * (2 * MAX + 5) + framed(ping('never')), -32600),
    'padding that splits the name across reads': (b' ' * (2 * MAX - 5) + framed(ping('never')), -32600),
    'unfinished header over the limit': (b'Content-Length: ' + b'1' * (LIMIT + 1000), -32600),
    'header without a colon': (b'Content-Length: 18\r\nNotAHeader\r\n\r\n' + ABANDONED, -32600),
    'same length twice': (framed(ping('never'), b'Content-Length: %d\r\n' % len(ping('never'))), -32600),
    'different lengths': (framed(ping('never'), b'Content-Length: 5\r\n'), -32600),
    'other header over the limit': (framed(ping('never'), b'X-Pad: ' + b'a' * 8200 + b'\r\n'), -32600),
    'too short': (b'Content-Length: 5\r\n\r\n' + ABANDONED, -32700),
    'empty': (b'Content-Length: 0\r\n\r\n' + ABANDONED, -32700),
    **{f'{constant} body': (framed(constant), -32700) for constant in (b'NaN', b'Infinity', b'-Infinity')},
    **{f'{value!r} first': (framed(ping('never'), b'X-Header: ' + value + b'\r\n'), -32600)
       for value in (b'\xff', b'bad\x07', b'bad\x7f', b'\v', b'\f', b'\0')},
    **{f'{value!r} second': (b'Content-Length: 18\r\nX-Header: ' + value + b'\r\n\r\n' + ABANDONED, -32600)
       for value in (b'\xff', b'bad\x07')},
    **{f'no blank line before {body[:1]!r}': (b'Content-Length: 18\r\n' + body, -32600)
       for body in (b' {}', b'\t{}', ABANDONED, b'[1]', b'"text"', b'12', b'-1', b'\0', b'\xff')},
}


BAD_BLOCKS = {
    'bad byte': b'X-Header: \xff\r\n',
    'value over the limit': b'X-Pad: ' + b'a' * 8193 + b'\r\n',
    'value over the message limit': b'X-Pad: ' + b'a' * 65537 + b'\r\n',
    'text length': b'Content-Length: abc\r\n',
    'indented length': b'Content-Type: application/json\r\n ',
    'indented length after a tab': b'Content-Length: 2\r\n\t',
    'number line': b'X-First: ok\r\n123\r\n',
    'number line after a length': b'Content-Length: 2\r\n123\r\n',
    'indented length after a bad byte': b'X-Header: \xff\r\n ',
    'carriage return': b'Content-Type: text\r\n\r',
    'carriage return after a bad byte': b'X-Header: \xff\r\n\r',
    'two bad lines': b'X-Header: \xff\r\n123\r\n\t \r\n',
    'block over the limit': b'X-A: 1\r\n' * 1024 + b'X-B: 1\r\n',
}


def read_replies(stream):
    while line := stream.readline():
        if line.lower().startswith(b'content-length:'):
            size = int(line.partition(b':')[2])
            if stream.readline() != b'\r\n':
                raise AssertionError('the reply has no blank line after its header')
            yield 'framed', json.loads(stream.read(size))
        else:
            yield 'line', json.loads(line)


def summary(reply):
    mode, message = reply
    return mode, message.get('id'), message.get('error', {}).get('code')


def serve(data, source=io.BytesIO):
    sink = io.BytesIO()
    verify_mcp.serve(source(data), sink)
    return list(read_replies(io.BytesIO(sink.getvalue())))


class Trickle(io.BytesIO):
    def read1(self, size=-1):
        return super().read1(1)


class Server:
    """A real server whose input stays open between messages."""

    def __init__(self, test, *options, cwd=ROOT):
        self.process = subprocess.Popen([*CLI, 'mcp', *options], cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE)
        test.addCleanup(self.stop)
        self.replies = queue.Queue()
        self.reader = threading.Thread(target=self.collect, daemon=True)
        self.reader.start()

    def collect(self):
        for reply in read_replies(self.process.stdout):
            self.replies.put(reply)

    def ask(self, data, count=1):
        self.process.stdin.write(data)
        self.process.stdin.flush()
        return [self.replies.get(timeout=30) for _ in range(count)]

    def finish(self):
        self.process.stdin.close()
        errors = self.process.stderr.read()
        code = self.process.wait(timeout=30)
        self.reader.join(timeout=30)
        return code, errors, self.replies.empty()

    def stop(self):
        self.process.kill()
        self.process.wait()
        self.reader.join(timeout=30)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            with suppress(OSError):
                stream.close()


class Framing(unittest.TestCase):
    def check(self, data, expected):
        self.assertEqual([summary(reply) for reply in serve(data)], expected)

    def test_replies_use_the_framing_of_each_request(self):
        data = (frames(request('ping', identifier='a')) + framed(ping('b')) + b'\n \t\r\n' + frames(request('ping', identifier='c'))
                + b'content-LENGTH\t :\t%d \t\nX-Any: \t~\nContent-Type: text\r\n\n' % len(ping('d')) + ping('d')
                + framed(ping('e'), b'X-First: yes\r\n') + b' \t' + framed(ping('f')) + b'  ' + frames(request('ping', identifier='g'))
                + framed(b'{"jsonrpc": "2.0", "method": "notifications/initialized"}') + framed(b'[]') + ping('h'))
        expected = [('line', 'a', None), ('framed', 'b', None), ('line', 'c', None), ('framed', 'd', None), ('framed', 'e', None),
                    ('framed', 'f', None), ('line', 'g', None), REJECTED, ('line', 'h', None)]
        self.check(data, expected)
        self.assertEqual([summary(reply) for reply in serve(data, Trickle)], expected)
        server = Server(self)
        self.assertEqual([summary(reply) for reply in server.ask(data + b'\n', len(expected))], expected)
        self.assertEqual(server.finish(), (0, b'', True))

    def test_bad_frames_are_rejected_and_the_next_frame_is_answered(self):
        for name, (bad, code) in BAD_FRAMES.items():
            with self.subTest(name):
                self.check(bad + framed(ping('a')) + framed(ping('b')),
                           [('framed', None, code), ('framed', 'a', None), ('framed', 'b', None)])

    def test_bad_frames_are_rejected_at_once_while_input_stays_open(self):
        server = Server(self)
        for name, (bad, code) in BAD_FRAMES.items():
            with self.subTest(name):
                self.assertEqual([summary(reply) for reply in server.ask(bad)], [('framed', None, code)])
                for identifier, padding in (('a', 0), ('b', 17), ('c', 100)):
                    replies = server.ask(b' ' * padding + framed(ping(identifier)))
                    self.assertEqual([summary(reply) for reply in replies], [('framed', identifier, None)])
        self.assertEqual(server.finish(), (0, b'', True))

    def test_truncated_oversized_frame_and_the_next_frame_arrive_together(self):
        for filler in (ABANDONED, b'x' * 8185, b'x' * 20000):
            with self.subTest(size=len(filler)):
                server = Server(self)
                replies = server.ask(OVERSIZED + filler + framed(ping('next')), 2)
                self.assertEqual([summary(reply) for reply in replies], [REJECTED, ('framed', 'next', None)])
                self.assertEqual(server.finish(), (0, b'', True))

    def test_recovery_works_one_byte_at_a_time(self):
        for name in ('truncated oversized', 'padding of 8192 spaces', 'header over the limit', 'same length twice', 'too short',
                     "b'\\xff' first", 'other header over the limit'):
            with self.subTest(name):
                bad, code = BAD_FRAMES[name]
                replies = serve(bad + b' ' * 100 + framed(ping('a')), Trickle)
                self.assertEqual([summary(reply) for reply in replies], [('framed', None, code), ('framed', 'a', None)])

    def test_fresh_parsing_and_recovery_share_one_header_limit(self):
        for padding in (0, 1, 4000, LIMIT - 30):
            with self.subTest(padding=padding):
                allowed = sized(ping('a'), LIMIT, padding)
                self.check(allowed, [('framed', 'a', None)])
                self.check(OVERSIZED + allowed, [REJECTED, ('framed', 'a', None)])
                for prefix in (b'', OVERSIZED, OVERSIZED + b'x' * 100):
                    self.check(prefix + sized(ping('never'), LIMIT + 1, padding) + framed(ping('b')),
                               [REJECTED, ('framed', 'b', None)])

    def test_padded_frame_never_runs_as_a_line(self):
        body = ping('never') + b'\n'
        for padding in (LIMIT, MAX - 5, MAX, MAX + 1, 3 * MAX):
            for blank in (b' ', b'\t'):
                for prefix in (b'', TRUNCATED, *([OVERSIZED] if padding <= MAX else [])):
                    with self.subTest(padding=padding, blank=blank, prefix=prefix):
                        self.check(prefix + blank * padding + framed(body) + framed(ping('a')), [REJECTED, ('framed', 'a', None)])
        for prefix in (b'', OVERSIZED):
            server = Server(self)
            replies = server.ask(prefix + b' ' * LIMIT + framed(body) + framed(ping('a')), 2)
            self.assertEqual([summary(reply) for reply in replies], [REJECTED, ('framed', 'a', None)])
            self.assertEqual(server.finish(), (0, b'', True))

    def test_header_inside_a_line(self):
        following = frames(request('ping', identifier='line'))
        for start, code in ((b'junk', -32700), (b'x' * (MAX + 1), -32600), (b'x' * (3 * MAX), -32600)):
            with self.subTest(size=len(start)):
                over = start + sized(b'', LIMIT + 1).removesuffix(b'\r\n') + following
                self.check(over, [('line', None, code), ('line', 'line', None)])
                replies = Server(self).ask(over, 2)
                self.assertEqual([summary(reply) for reply in replies], [('line', None, code), ('line', 'line', None)])
                self.check(start + sized(ping('a'), LIMIT), [REJECTED, ('framed', 'a', None)])

    def test_unfinished_header_recovers_at_the_next_frame(self):
        for start in (b'Content-Length: 12', b'Content-Type: text', b'Content-Length: 12\r\nX-Other: ',
                      b'Content-Type: ' + b'a' * LIMIT, b'Content-Length: ' + b'1' * 20000):
            with self.subTest(start=start[:20], size=len(start)):
                data = start + framed(ping('a')) + framed(ping('b'))
                expected = [REJECTED, ('framed', 'a', None), ('framed', 'b', None)]
                self.check(data, expected)
                server = Server(self)
                self.assertEqual([summary(reply) for reply in server.ask(data, 3)], expected)
                self.assertEqual(server.finish(), (0, b'', True))

    def test_message_limit_is_exact_and_input_may_end_inside_a_frame(self):
        largest = ping('a').ljust(MAX)
        self.check(framed(largest), [('framed', 'a', None)])
        self.check(framed(b'x' * (MAX + 1)) + framed(ping('b')), [REJECTED, ('framed', 'b', None)])
        self.check(largest[:-1] + b'\n', [('line', 'a', None)])
        self.check(largest + b'\n' + frames(request('ping')), [('line', None, -32600), ('line', 1, None)])
        for data in (b'Content-Length: 50', b'Content-Length: 50\r\n', b'Content-Length: 50\r\n\r\n', b'Content-Length: 50\r\n\r\n{'):
            self.check(data, [REJECTED])

    def check_live(self, data, expected):
        self.check(data, expected)
        self.assertEqual([summary(reply) for reply in serve(data, Trickle)], expected)
        server = Server(self)
        self.assertEqual([summary(reply) for reply in server.ask(data, len(expected))], expected)
        self.assertEqual(server.finish(), (0, b'', True))

    def test_complete_bad_body_does_not_affect_the_next_message(self):
        spaces = b'{"a":1}' + b' ' * 9000
        bodies = {'spaces': b' ' * 196608, 'trailing spaces': b'x' * (MAX + 1 - len(spaces)) + spaces,
                  'object and spaces': b'{"a":1}'.ljust(MAX + 1), 'bad header': b'x' * MAX + b'\r\nX-Header: \xff\r\n',
                  'header lines': b'X-A: 1\r\n' * 10000}
        for name, body in bodies.items():
            with self.subTest(name):
                self.check_live(framed(body) + framed(ping(2)), [REJECTED, ('framed', 2, None)])
                self.check(framed(body) + ping(2) + b'\n', [REJECTED, ('line', 2, None)])
        for body in (spaces[1:], b'X-Header: \xff\r\n', b''):
            with self.subTest(size=len(body)):
                self.check_live(framed(body) + framed(ping(2)), [('framed', None, -32700), ('framed', 2, None)])
                self.check_live(framed(body) + ping(99) + b'\n' + framed(ping(2)), [('framed', None, -32700), ('framed', 2, None)])

    def test_body_cut_short_near_its_end_still_recovers(self):
        for missing in (*range(1, 25), 40, 80, 100):
            for following in (framed(ping(2)), b' ' * 17 + framed(ping(2))):
                with self.subTest(missing=missing, size=len(following)):
                    data = OVERSIZED + b'x' * (MAX + 1 - missing) + following
                    self.check(data, [REJECTED, ('framed', 2, None)])
        for missing in (1, 10, 19, 21, 23, 40):
            server = Server(self)
            replies = server.ask(OVERSIZED + b'x' * (MAX + 1 - missing) + framed(ping(2)), 2)
            self.assertEqual([summary(reply) for reply in replies], [REJECTED, ('framed', 2, None)])

    def test_bad_header_block_never_runs_its_body(self):
        for name, block in BAD_BLOCKS.items():
            data = block + framed(ping(99)) + framed(ping(2))
            for prefix in (b'', *(TRUNCATED + text for text in (b'', ABANDONED, b'x' * 20000 + b'\r\n', b'{"id": 12',
                                                                b'{"url": "http://x", "list": ['))):
                with self.subTest(name, size=len(prefix)):
                    replies = [summary(reply) for reply in serve(prefix + data)]
                    self.assertEqual((replies[0], replies[-1]), (REJECTED, ('framed', 2, None)))
                    self.assertEqual(set(replies[1:-1]) - {REJECTED}, set())
                    self.assertEqual([summary(reply) for reply in serve(prefix + data, Trickle)], replies)
            with self.subTest(name):
                self.check_live(data, [REJECTED, ('framed', 2, None)])
        for name in ('bad byte', 'value over the limit', 'text length'):
            with self.subTest(name):
                self.check_live(OVERSIZED + BAD_BLOCKS[name] + framed(ping(99)) + framed(ping(2)), [REJECTED, ('framed', 2, None)])

    def test_declared_end_inside_a_rejected_frame_never_runs_its_body(self):
        never = framed(ping(99) + b'\n')
        header = never.index(b'{')
        bad_frames = {'padding': (b' ' * (LIMIT + 1), never), 'bad byte': (b'X-Header: \xff\r\n', never),
                      'text length': (b'Content-Length: abc\r\n', never),
                      'only a text length': (b'Content-Length: abc\r\n', b'\r\n' + ping(99) + b'\n')}
        for name, (bad, rest) in bad_frames.items():
            for inside in range(1 if name != 'only a text length' else 0, len(rest) + 60):
                with self.subTest(name, inside=inside):
                    fill = (b' ' if name == 'padding' else b'x') * (MAX + 1 - len(bad) - inside)
                    self.check(OVERSIZED + fill + bad + rest + framed(ping(2)), [REJECTED, ('framed', 2, None)])
        for bad, fill in ((b'', b' '), (b'X-Header: \xff\r\n', b'x'), (b'Content-Length: abc\r\n', b'x')):
            with self.subTest(bad=bad):
                start = OVERSIZED + fill * (MAX + 1 - len(bad) - header) + bad
                self.check_live(start + never + framed(ping(2)), [REJECTED, ('framed', 2, None)])

    def test_second_oversized_frame_never_runs_its_body(self):
        for bad, replies in ((b'X-Header: \xff\r\n', [REJECTED]), (b'', [REJECTED, REJECTED])):
            with self.subTest(bad=bad):
                body = b'a' * (MAX + 1) + b'\n' + ping(77) + b'\n' + bad + b'b' * 500
                self.check_live(framed(body)[:-500] + framed(body) + framed(ping(2)), [*replies, ('framed', 2, None)])

    def test_long_header_with_a_bare_newline_never_runs_its_body(self):
        for start in (b'Content-Type: a', b'Content-Length: 1', b'X-Pad: a', b'X-Pad://a'):
            for size in (9000, 16384, 16500, 70000):
                for padding in (b'', b' ' * LIMIT):
                    with self.subTest(start=start, size=size, padding=len(padding)):
                        data = padding + start + start[-1:] * size + b'\n' + framed(ping(99)) + framed(ping(2))
                        self.check(TRUNCATED + data, [REJECTED, ('framed', 2, None)])
                        if size == 16500 and not padding:
                            self.check_live(OVERSIZED + data, [REJECTED, ('framed', 2, None)])

    def test_abandoned_json_line_does_not_drop_the_next_frame(self):
        url = b'{"jsonrpc":"2.0","id":1,"params":{"url":"https://example.com/\xc3\xa9"}}'
        long_url = b'{"url": "http://example.com/' + b'a' * 8200 + b'"}'
        for text in (url, long_url):
            with self.subTest(size=len(text)):
                self.check_live(TRUNCATED + text + b'\r\n' + framed(ping(2)), [REJECTED, ('framed', 2, None)])
        for text in (url[:-3], long_url[:-2], b'["http://a/\xff", "Error: caf\xc3\xa9"]', b'{"note": "Error: ' + b'a' * 20000 + b'"}',
                     b'{"text": "Content-Length: abc"}', b'{\r\n  "note": "Error: \xff",\r\n  "url": "http://a/\xff"\r\n}'):
            for end in (b'\n', b'\r\n'):
                for padding in (b'', b' ' * 17):
                    with self.subTest(text=text[:40], end=end, padding=len(padding)):
                        self.check(TRUNCATED + text + end + padding + framed(ping(2)), [REJECTED, ('framed', 2, None)])

    def test_header_block_limit_is_exact_and_rejects_at_once(self):
        length = b'Content-Length: %d\r\n' % len(ping('a'))
        for padding in (0, 100):
            for extra, expected in ((0, [('framed', 'a', None)]), (1, [REJECTED])):
                with self.subTest(padding=padding, extra=extra):
                    fill = LIMIT - padding - len(length) - 2 * len(b'X-A: \r\n') - 4000 + extra
                    block = b' ' * padding + b'X-A: ' + b'a' * 4000 + b'\r\nX-A: ' + b'a' * fill + b'\r\n' + length
                    self.assertEqual(len(block), LIMIT + extra)
                    for prefix, before in ((b'', []), (OVERSIZED, [REJECTED])):
                        replies = [summary(reply) for reply in serve(prefix + block + b'\r\n' + ping('a') + framed(ping(2)))]
                        self.assertEqual(replies, (before + expected if not extra else [REJECTED]) + [('framed', 2, None)])
        many = b'X-A: 1\r\n' * 20000
        for data in (many, b'Content-Length: 2\r\n' + many, many + framed(ping(99)), b'X-A: 1\r\n' * 1023 + b'X-A: 1234',
                     b'X-A: ' + b'a' * LIMIT):
            with self.subTest(size=len(data)):
                server = Server(self)
                self.assertEqual([summary(reply) for reply in server.ask(data)], [REJECTED])
                replies = server.ask(b'\r\n\r\n' + framed(ping(2)))
                self.assertEqual([summary(reply) for reply in replies], [('framed', 2, None)])
                self.assertEqual(server.finish(), (0, b'', True))

    def test_bare_carriage_return_is_rejected_at_once(self):
        for data in (b'Content-Length: 2\r\n\r{}', b'Content-Type: text\r\n\r\r', b'Content-Length: 2\r\n\rX'):
            with self.subTest(data=data):
                server = Server(self)
                self.assertEqual([summary(reply) for reply in server.ask(data)], [REJECTED])
                following = (b'\r\n\r\n' if data.endswith(b'\r') else b'') + framed(ping(2))
                self.assertEqual([summary(reply) for reply in server.ask(following)], [('framed', 2, None)])
                self.assertEqual(server.finish(), (0, b'', True))

    def test_plain_text_with_a_colon_stays_in_line_mode(self):
        self.check(b'warning: text\n' + frames(request('ping')), [('line', None, -32700), ('line', 1, None)])

    def test_constants_and_null_arguments_are_rejected_in_both_framings(self):
        for constant in ('NaN', 'Infinity', '-Infinity'):
            body = ping('a').replace(b'"a"', constant.encode())
            self.check(body + b'\n' + framed(body) + framed(ping('b')),
                       [('line', None, -32700), ('framed', None, -32700), ('framed', 'b', None)])
        for arguments in (None, [], '', 0, False):
            call = request('tools/call', {'name': 'verify_status', 'arguments': arguments}, 'call')
            self.check(frames(call) + framed(json.dumps(call).encode()), [('line', 'call', -32602), ('framed', 'call', -32602)])
        server = Server(self)
        call = request('tools/call', {'name': 'verify_status', 'arguments': None}, 'call')
        replies = server.ask(framed(json.dumps(call).encode()))
        self.assertEqual([summary(reply) for reply in replies], [('framed', 'call', -32602)])
        self.assertEqual(server.finish(), (0, b'', True))

    def test_output_is_never_nonstandard_json(self):
        call = frames(request('tools/call', {'name': 'verify_status'}))
        tool = (lambda path: ({'value': float('nan')}, False), {}, '')
        with patch.dict(verify_mcp.TOOLS, {'verify_status': tool}):
            self.assertEqual(verify_mcp.respond(call)['error']['code'], -32603)
        with patch.object(verify_mcp, 'respond', return_value={'value': float('inf')}), self.assertRaises(ValueError):
            serve(call)

    def test_closed_stdout_exits_zero_in_both_framings(self):
        for data in (frames(request('ping')), framed(ping('a')), OVERSIZED + ABANDONED):
            reader, writer = os.pipe()
            os.close(reader)
            try:
                done = subprocess.run([*CLI, 'mcp'], input=data, stdout=writer, stderr=subprocess.PIPE, timeout=60)
            finally:
                os.close(writer)
            self.assertEqual((done.returncode, done.stderr), (0, b''))
            closed = subprocess.run(['/bin/sh', '-c', 'exec "$@" >&-', 'sh', *CLI, 'mcp'], input=data, stderr=subprocess.PIPE,
                                    timeout=60)
            self.assertEqual((closed.returncode, closed.stderr), (0, b''))


class Status(Fixture):
    def status(self, path=None):
        output = {}
        code = verify_doctor.status_cli([str(path or self.repo), '--json'], output)
        self.assertEqual((code, output['ok']), (output['exit_code'], code == 0))
        self.assertNotIn(str(self.root), json.dumps(output))
        return output

    def codes(self, report):
        return report['exit_code'], [error['code'] for error in report['errors']]

    def test_status_is_the_same_in_the_cli_and_the_tool(self):
        self.publish(self.receipt())
        report = self.status()
        self.assertEqual(list(report), ['schema_version', 'ok', 'exit_code', 'repository', 'receipt', 'toolchain', 'errors'])
        self.assertEqual((report['schema_version'], *self.codes(report)), (1, 0, []))
        self.assertEqual(report['repository'], {'head': self.head, 'working_tree': 'clean'})
        self.assertEqual(report['receipt'], {'freshness': 'fresh', 'result': 'PASS', 'commit': self.head, 'deployed': False,
                                             'error': None})
        self.assertEqual(set(report['toolchain']), {'ready', 'python', 'git', *verify_doctor.TOOLS})
        self.assertIs(report['toolchain']['ready'], True)
        for argv in (['status', '--json', str(self.repo)], ['--json', 'status', str(self.repo)]):
            done = subprocess.run([*CLI, *argv], capture_output=True, text=True)
            self.assertEqual((done.returncode, done.stdout, done.stderr), (0, json.dumps(report) + '\n', ''))
        self.assertEqual(self.call('verify_status', repo=str(self.repo)), (report, False))
        call = json.dumps(request('tools/call', {'name': 'verify_status'}, 'status')).encode()
        server = Server(self, '--repo', str(self.repo), cwd=self.home)
        for data, mode in ((framed(call), 'framed'), (call + b'\n', 'line')):
            (found, reply), = server.ask(data)
            self.assertEqual((found, reply['result']['isError']), (mode, False))
            self.assertEqual(json.loads(reply['result']['content'][0]['text']), report)
        self.assertEqual(server.finish(), (0, b'', True))

    def test_text_shows_the_verdict_without_claiming_one(self):
        self.publish(self.receipt(result='FAIL', deployed='https://example.test'))
        text = io.StringIO()
        with redirect_stdout(text):
            self.assertEqual(coldverify.main(['status', str(self.repo)]), 0)
            self.assertEqual(verify_doctor.status_cli([str(self.root)]), 2)
        self.assertIn(f'HEAD: {self.head} (clean)', text.getvalue())
        self.assertIn('Receipt: fresh, FAIL (deployed target, not this tree)', text.getvalue())
        self.assertIn('Error: REPO is not a readable Git worktree', text.getvalue())
        for hidden in ('OK', str(self.root)):
            self.assertNotIn(hidden, text.getvalue())

    def next_line(self, **changes):
        """Publish a receipt and return the one Next line that the executable and the in-process CLI both print."""
        shutil.rmtree(self.repo / '.cold', ignore_errors=True)
        if changes:
            self.publish(self.receipt(**changes))
        done = subprocess.run([*CLI, 'status', str(self.repo)], capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stderr), (0, ''))
        text, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(text), redirect_stderr(errors):
            code = coldverify.main(['status', str(self.repo)])
        self.assertEqual((code, text.getvalue(), errors.getvalue()), (done.returncode, done.stdout, done.stderr))
        self.assertNotIn(PRIVATE, done.stdout)
        found = [line for line in done.stdout.splitlines() if line.startswith('Next')]
        self.assertLessEqual(len(found), 1)
        return found[0] if found else None

    def test_next_step_when_no_receipt_covers_head(self):
        self.assertEqual(self.next_line(), 'Next: run Coldverify with a claim to write a receipt.')
        self.assertIsNone(self.next_line(result='PASS'))
        failed = {'result': 'FAIL', 'checks': {'tests': ['FAIL', PRIVATE]}}
        self.assertEqual(self.next_line(**failed, commit='0' * 40),
                         'Next: rerun Coldverify. This receipt is for another commit.')
        self.assertEqual(self.next_line(**failed, schema_version=SCHEMA_VERSION + 1),
                         'Next: rerun Coldverify. This receipt is from another version of Coldverify.')
        (self.repo / 'new.py').write_text('')
        self.assertEqual(self.next_line(), 'Next: commit your changes, then run Coldverify with a claim to write a receipt.')
        self.assertEqual(self.next_line(commit='0' * 40),
                         'Next: commit your changes, then rerun Coldverify. This receipt is for another commit.')
        self.assertEqual(self.next_line(result='PASS'),
                         'Next: commit your changes, then rerun Coldverify. This receipt does not cover uncommitted changes.')
        self.assertIsNone(self.next_line(result='PASS', deployed='https://example.test'))

    def test_next_step_names_the_known_problem(self):
        def refused(line):
            with self.assertRaises(verify_backend.Unavailable) as stopped:
                verify_backend.answer(['sh', '-c', 'printf "%s\\n" "$1" >&2; exit 1', 'sh', line], 'coldbox on builder-a')
            return repro(str(stopped.exception))

        def repro(error):
            return 'repro', verify_receipt.repro_check(2, {'error': error})

        def suite(*args, **options):
            return 'tests', verify_trace.verdict(*args, **options)

        ranking = f'coldbox: least-load ranking: {PRIVATE} room 0 (busy 9.0, load 9.0, booting 0, 6/6 VMs, 64 CPUs); ' * 2
        pool = ('coldbox: storage pool cbx has 10 GiB free after 2 worker disk commitment(s), below one 40 GiB root disk plus a '
                '10 GiB reserve (80% used, 90% with VMs still starting, limit 50%); ')
        unknown_pr = 'could not tell whether this branch has a PR: '
        with patch.object(verify_repro.shutil, 'which', return_value=None), self.assertRaises(verify_repro.NoRepro) as unsandboxed:
            verify_repro.sandbox(self.repo, (), False)
        cases = [
            (refused('coldbox: 4 ad-hoc VM(s) already running, the limit in /etc/coldbox/vm-max; coldbox vm down one first'),
             'The Coldbox host had no room'),
            (refused('coldbox: the host has no room for another job VM; try again later'), 'The Coldbox host had no room'),
            (refused(f'{ranking}\n{pool}wait for the 2 VM(s) still starting, which hold 80 GiB until they are ready, then retry; '
                     'coldbox vm up --wait SECONDS retries for you'), 'The Coldbox host was low on disk space'),
            (refused(f'{ranking}\n{pool}run coldbox reap, delete unused instances and images (incus storage info cbx lists them), '
                     'or grow it with incus storage set cbx size=700GiB or larger'), 'The Coldbox host was low on disk space'),
            (refused(f'ssh: connect to host {PRIVATE}: timed out'), 'The machine that runs the tests did not answer'),
            (repro(str(unsandboxed.exception)), 'Install bubblewrap (bwrap)'),
            (repro(f'the sandbox did not start (exit 1): {PRIVATE}'), 'The sandbox stopped before the test ran'),
            (repro(f'go is required to reproduce go test {PRIVATE}, and it is not installed'), 'Install go on'),
            (repro('both sides failed with a network error and the test command gets no network'),
             'The test command has no network'),
            (repro('the test command could not run: base exit 127, head exit 127'), 'The test command neither passed nor failed'),
            (repro(f'install on head failed with exit 1: {PRIVATE}'), 'Dependencies did not install'),
            (repro(f'could not install npm dependencies for {PRIVATE}'), 'Dependencies did not install'),
            (repro(f'could not fetch cargo dependencies for base: {PRIVATE}'), 'Dependencies did not install'),
            (repro(f'Vitest dependencies are missing for {PRIVATE}'), "Run the repository's setup"),
            (repro('commit all changes before running the repro gate'), 'Commit all changes'),
            (repro('no PR base, and HEAD has no merge base with origin/main'), 'Put the change on a branch'),
            (repro(verify_repro.NO_TEST_CASES), 'Add a test that fails without the change'),
            (repro(verify_repro.untraced_reason({'missed': [(PRIVATE, 3)]})), 'Coldverify did not see the test run a changed line'),
            (repro('proof does not exercise the change: no replay established execution of changed production code'
                   '; Vitest needs a prepared coverage provider and a changed line hit beyond collection'),
             "Install Vitest's coverage provider"),
            (('repro', verify_receipt.repro_check(1, {})), 'Add a test that fails without the change'),
            (suite(1, []), 'The test suite failed'),
            (suite(1, [], infrastructure_phase='setup'), "The suite's machine stopped"),
            (suite(0, [{'step': 'a', 'status': 'pass', 'lines': ['Ran 3 tests in 1s']}]),
             "Run the suite through Coldverify's test adapters"),
            (('claim', ('INCOMPLETE', 'no claim: add a "## Claim" section to the PR description or pass --claim')), 'Pass --claim'),
            (('receipt', ('INCOMPLETE', f'{unknown_pr}{PRIVATE}')), 'Check that the GitHub CLI is signed in and online'),
            (('receipt', ('INCOMPLETE', f'{unknown_pr}gh is not installed')), 'Install the GitHub CLI'),
            (('receipt', ('INCOMPLETE', f'{unknown_pr}none of the git remotes configured for this repository point to a known '
                                        'GitHub host. To tell gh about a new GitHub host, please use `gh auth login`')),
             'No Git remote is on a GitHub host'),
            (('flows', verify_flows.judge(self.repo, [{'name': PRIVATE, 'kind': 'regression'}])), 'A declared flow failed'),
            (('tamper', ('INCOMPLETE', f'recipe changed; needs review: {PRIVATE}')), 'Ask a person to review'),
            (('criteria', ('INCOMPLETE', verify_criteria.builder_doubt([], None))), 'Name each model that built the change'),
            (('criteria', ('INCOMPLETE', verify_criteria.builder_doubt([PRIVATE], []))), 'Name the same models in --builder-model'),
            (('criteria', ('INCOMPLETE', f'acceptance criteria no proof test covers: C1 ({PRIVATE})')),
             'Add a proof test for each uncovered criterion'),
            (('risk', ('INCOMPLETE', f'high risk ({PRIVATE}): protected sign-off is required from the trusted host')),
             'A rerun cannot clear this'),
        ]
        for (name, (status, reason)), step in cases:
            with self.subTest(reason):
                checks = {'claim': ['PASS', 'claim stated'], name: [status, reason]}
                self.assertIn(status, ('FAIL', 'INCOMPLETE'))
                line = self.next_line(result=status, checks=checks)
                self.assertTrue(line and line.startswith(f'Next ({name}): {step}'), line)

    def test_next_step_when_cold_cannot_choose_a_criteria_verifier(self):
        folder = self.root / 'bin'
        folder.mkdir()

        def reason(output=None, code=2):
            """Return the criteria check for a cold that prints output and exits with code, or for no cold."""
            if output is not None:
                (folder / 'cold').write_text(f'#!/bin/sh\nprintf "%s\\n" {shlex.quote(output)} >&2\nexit {code}\n')
                (folder / 'cold').chmod(0o755)
            with patch.dict(os.environ, PATH=str(folder)), patch.object(verify_criteria, 'coldbox_guest', return_value=None):
                check, _, _ = verify_criteria.check(self.repo, 'claim', {'base': self.head, 'head': self.head}, ['builder'], None)
            return check

        verifier = ('On a trusted Linux host outside CI, pass --criteria-verifier PROVIDER MODEL EFFORT EXECUTABLE, '
                    'then rerun Coldverify.')
        missing = f'Coldverify found no criteria verifier, and the public cold command does not supply one. {verifier}'
        unrelated = f'The cold command on PATH has no "model" command, so it cannot choose a criteria verifier. {verifier}'
        unknown = 'Read the reason for this check in .cold/verify-receipt.json, fix it, then rerun Coldverify.'
        router = 'usage: cold [-h] {model,launch} ...\ncold: error: INCOMPLETE: '
        cases = [
            ((), 'cold is not installed', missing),
            (('cold [install [TOOL ...] [--apply]]\ncold list | status [--json] | doctor [--json]\n'
              'cold update [TOOL ...] | uninstall TOOL\ncold agent-setup [--apply]\ninstall.sh [--apply | --check]',),
             'cold model exited 2: ', unrelated),
            (('cold --version | --help\ncold [--bin-dir DIR] [install [TOOL[@REF] ...] [--with-runtime] [--apply]]\n'
              'cold list | guide [TOOL] | guide try | status [--json] | doctor [--fix [--with-runtime]] [--json]\n'
              'cold self-update | update [TOOL[@REF] ...] | update --unpin TOOL | uninstall TOOL\n'
              'cold agent-setup [--from DIR] [--apply]\ninstall.sh [--apply | --check | --refresh-cli]',),
             'cold model exited 2: ', unrelated),
            ((f"usage: cold [-h] {{{PRIVATE}}} ...\ncold: error: argument command: invalid choice: 'model' (choose from {PRIVATE})",),
             'cold model exited 2: ', unrelated),
            ((f'Error: unknown command "model" for "cold"\n{PRIVATE}', 1), 'cold model exited 1: ', unrelated),
            ((f'{router}no independent reviewer for unrecognized builder: {PRIVATE}',), 'cold model exited 2: ', unknown),
            ((f'{router}provider telemetry unavailable ({PRIVATE})',), 'cold model exited 2: ', unknown),
            ((PRIVATE, 1), 'cold model exited 1: ', unknown),
            ((PRIVATE, 0), 'the model router did not return JSON', unknown),
        ]
        for command, error, step in cases:
            with self.subTest(command):
                status, found = reason(*command)
                self.assertEqual(status, 'INCOMPLETE')
                self.assertTrue(found.startswith(f'acceptance criteria: {error}'), found)
                self.assertEqual(self.next_line(result=status, checks={'criteria': [status, found]}), f'Next (criteria): {step}')

    def test_next_step_for_any_sandbox_failure_is_to_read_its_error(self):
        expected = ('Next (repro): The sandbox stopped before the test ran. Read its error in the repro check in '
                    '.cold/verify-receipt.json before you change any host setting. Fix that cause, then rerun Coldverify.')
        for error in ('bwrap: No permissions to create new namespace', 'bwrap: setting up uid map: Permission denied',
                      f"bwrap: Can't find source path {PRIVATE}: No such file or directory",
                      f'/bin/sh: 1: cannot create {PRIVATE}: Read-only file system', ''):
            with self.subTest(error):
                fails = ['sh', '-c', 'printf "%s" "$1"; exit 1', 'sh', error]
                with self.assertRaises(verify_repro.NoRepro) as stopped:
                    verify_repro.run_sandboxed(fails, ['true'], self.repo, {**os.environ, 'HOME': str(self.home)})
                status, reason = verify_receipt.repro_check(2, {'error': str(stopped.exception)})
                self.assertTrue(reason.startswith('repro: the sandbox did not start (exit 1):'), reason)
                self.assertIn(error, reason)
                self.assertEqual(self.next_line(result=status, checks={'repro': [status, reason]}), expected)

    def test_dirty_tree_exceptions_get_no_next_step(self):
        (self.repo / 'new.py').write_text('')
        for name, code, shown in (('deployed', 0, 'Receipt: fresh, PASS (deployed target, not this tree)'),
                                  ('corrupt', 1, 'Receipt: corrupt')):
            with self.subTest(name):
                shutil.rmtree(self.repo / '.cold', ignore_errors=True)
                self.publish(self.receipt(result='PASS', deployed='https://example.test'))
                if name == 'corrupt':
                    (self.repo / verify_doctor.RECEIPT).write_text('{')
                done = subprocess.run([*CLI, 'status', str(self.repo)], capture_output=True, text=True, timeout=60)
                self.assertEqual((done.returncode, done.stderr), (code, ''))
                self.assertIn(f'HEAD: {self.head} (dirty)', done.stdout)
                self.assertIn(shown, done.stdout)
                self.assertEqual('Error: ' in done.stdout, name == 'corrupt')
                self.assertNotIn('Next', done.stdout)

    def test_next_step_starts_with_the_first_problem_that_is_not_waiting(self):
        waiting = {'tamper': ['INCOMPLETE', 'could not compare the change with base: the repro gate recorded no base and head'],
                   'criteria': ['INCOMPLETE', verify_criteria.GUEST],
                   'risk': ['INCOMPLETE', f'high risk ({PRIVATE}): no sign-off sought until every other check passes']}
        repro = ['INCOMPLETE', 'repro: commit all changes before running the repro gate']
        line = self.next_line(result='INCOMPLETE', checks={**waiting, 'repro': repro})
        self.assertTrue(line and line.startswith('Next (repro): Commit all changes'), line)
        line = self.next_line(result='FAIL', checks={**waiting, 'repro': repro, 'tests': ['FAIL', 'exit 1']})
        self.assertTrue(line and line.startswith('Next (tests): The test suite failed'), line)
        unknown_pr = {'receipt': ['INCOMPLETE', f'could not tell whether this branch has a PR: {PRIVATE}'],
                      'criteria': ['INCOMPLETE', f'no criteria verifier chosen: {PRIVATE}']}
        no_claim = {'claim': ['INCOMPLETE', 'no claim: add a "## Claim" section to the PR description or pass --claim']}
        for checks, step in (({**unknown_pr, **no_claim, 'repro': repro}, 'Next (claim): Pass --claim'),
                             ({**unknown_pr, 'repro': repro}, 'Next (repro): Commit all changes'),
                             (unknown_pr, 'Next (receipt): Check that the GitHub CLI')):
            line = self.next_line(result='INCOMPLETE', checks=checks)
            self.assertTrue(line and line.startswith(step), line)

    def test_next_step_never_repeats_an_unknown_reason_or_check(self):
        where = 'in .cold/verify-receipt.json, fix it, then rerun Coldverify.'
        for reason in (PRIVATE, f'repro: {PRIVATE} bubblewrap (bwrap) is not installed', 'exit 1'):
            self.assertEqual(self.next_line(result='FAIL', checks={'repro': ['FAIL', reason]}),
                             f'Next (repro): Read the reason for this check {where}')
        self.assertEqual(self.next_line(result='FAIL', checks={PRIVATE: ['FAIL', 'exit 1']}), f'Next: Read "checks" {where}')

    def test_next_step_stays_out_of_json_and_the_tool(self):
        self.publish(self.receipt(result='FAIL', checks={'tests': ['FAIL', 'exit 1']}))
        report = self.status()
        self.assertEqual(report['receipt'], {'freshness': 'fresh', 'result': 'FAIL', 'commit': self.head, 'deployed': False,
                                             'error': None})
        self.assertEqual(self.call('verify_status', repo=str(self.repo)), (report, False))

    def test_failed_receipt_is_the_same_in_text_json_and_the_tool(self):
        reason = verify_flows.judge(self.repo, [{'name': PRIVATE, 'kind': 'regression'}])
        self.assertIn(PRIVATE, reason[1])
        self.publish(self.receipt(result='FAIL', claim=PRIVATE, checks={'claim': ['PASS', 'stated'], 'flows': reason}))
        tools = {'git': True, **{name: shutil.which(name) is not None for name in verify_doctor.TOOLS}}
        python = '.'.join(map(str, sys.version_info[:3]))
        report = {'schema_version': 1, 'ok': True, 'exit_code': 0, 'repository': {'head': self.head, 'working_tree': 'clean'},
                  'receipt': {'freshness': 'fresh', 'result': 'FAIL', 'commit': self.head, 'deployed': False, 'error': None},
                  'toolchain': {'ready': True, 'python': python, **tools}, 'errors': []}
        text = ['coldverify status (read only, verifies nothing)', f'HEAD: {self.head} (clean)', 'Receipt: fresh, FAIL',
                'Next (flows): A declared flow failed with the change. Fix it, then rerun Coldverify.', f'Python: {python}',
                *(f"{name}: {'found' if found else 'not found'}" for name, found in tools.items())]
        output, errors = self.root / 'output', self.root / 'errors'
        for options, expected in (([], '\n'.join(text)), (['--json'], json.dumps(report))):
            argv = ['status', *options, str(self.repo)]
            with output.open('w') as shown, errors.open('w') as failed, redirect_stdout(shown), redirect_stderr(failed):
                code = coldverify.main(argv)
            self.assertNotIn(PRIVATE, output.read_text())
            self.assertEqual((code, output.read_text(), errors.read_text()), (0, expected + '\n', ''))
            done = subprocess.run([*CLI, *argv], capture_output=True, text=True, timeout=60)
            self.assertEqual((done.returncode, done.stdout, done.stderr), (0, expected + '\n', ''))
        call = frames(request('tools/call', {'name': 'verify_status'}))
        content = [{'type': 'text', 'text': json.dumps(report)}]
        reply = {'jsonrpc': '2.0', 'id': 1, 'result': {'content': content, 'isError': False}}
        self.assertEqual(verify_mcp.respond(call, self.repo), reply)
        server = Server(self, '--repo', str(self.repo), cwd=self.home)
        replies = server.ask(call)
        self.assertEqual(replies, [('line', reply)])
        self.assertEqual(server.finish(), (0, b'', True))

    def test_known_reasons_still_exist_in_the_source(self):
        sources = '\n'.join((ROOT / 'ci' / f'verify_{name}.py').read_text(encoding='utf-8')
                            for name in ('receipt', 'criteria', 'repro', 'explicit'))
        for phrase in ('the sandbox did not start (exit ', ' is required to reproduce ', 'both sides failed with a network error',
                       'the test command could not run: ', 'install on {side} failed with exit ',
                       'could not install npm dependencies for ', 'could not fetch {runner} dependencies for ',
                       'Vitest dependencies are missing for ', 'commit all changes before running the repro gate',
                       'no PR base, and HEAD has no merge base with origin/main', 'no claim: add a "## Claim" section',
                       'could not tell whether this branch has a PR: ', 'gh is not installed', 'no criteria verifier chosen: ',
                       'proof does not exercise the change: no replay', '; Vitest needs a prepared coverage provider',
                       "f'acceptance criteria: {error}'", "f'{command[0]} is not installed'", '; needs review: ', '(for review)',
                       'acceptance criteria no {proof_kind} covers: ', 'protected sign-off is required from the trusted host',
                       'no sign-off sought until every other check passes', 'the repro gate recorded no base and head'):
            self.assertIn(phrase, sources)

    def test_receipt_freshness_follows_head(self):
        self.assertEqual(self.status()['receipt']['freshness'], 'missing')
        self.publish(self.receipt())
        (self.repo / 'new.py').write_text('')
        report = self.status()
        self.assertEqual((report['receipt']['freshness'], report['repository']['working_tree']), ('fresh', 'dirty'))
        head = self.commit()
        report = self.status()
        self.assertEqual((report['repository']['head'], report['receipt']['commit']), (head, self.head))
        self.assertEqual((report['receipt']['freshness'], report['receipt']['result']), ('stale', 'PASS'))

    def test_unsafe_receipts_are_corrupt_and_never_block(self):
        outside = self.root / 'outside.json'
        outside.write_text(json.dumps(self.receipt()))
        path = self.repo / verify_doctor.RECEIPT
        path.parent.mkdir()
        makers = {'fifo': lambda: os.mkfifo(path), 'folder': path.mkdir, 'outside link': lambda: path.symlink_to(outside),
                  'link loop': lambda: path.symlink_to(path.name), 'not JSON': lambda: path.write_text('{'),
                  'constant': lambda: path.write_text(json.dumps(self.receipt(extra=float('nan')))),
                  'too large': lambda: path.write_bytes(b' ' * (verify_doctor.RECEIPT_BYTES + 1))}
        for name, make in makers.items():
            with self.subTest(name):
                make()
                report = self.status()
                self.assertEqual((self.codes(report), report['receipt']['freshness']), ((1, ['corrupt-receipt']), 'corrupt'))
                done = subprocess.run([*CLI, 'status', '--json', str(self.repo)], capture_output=True, text=True, timeout=60)
                self.assertEqual((done.returncode, json.loads(done.stdout)), (1, report))
                self.assertEqual(self.call('verify_status', repo=str(self.repo)), (report, True))
                shutil.rmtree(path) if name == 'folder' else path.unlink()

    def test_invalid_input_and_repository_errors(self):
        empty = self.root / 'empty'
        empty.mkdir()
        git(empty, 'init', '--quiet')
        self.assertEqual(self.status(empty)['repository'], {'head': None, 'working_tree': 'clean'})
        for path in (self.root, self.root / 'absent'):
            self.assertEqual(self.codes(self.status(path)), (2, ['invalid-repository']))
        for argv in (['--bad'], ['a', 'b']):
            output = {}
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                verify_doctor.status_cli(argv, output)
            self.assertEqual(self.codes(output), (2, ['invalid-arguments']))
        with patch.dict(os.environ, {'PATH': str(self.home)}):
            report = self.status()
        self.assertEqual((*self.codes(report), report['toolchain']['ready']), (1, ['git-unavailable'], False))
        self.distort_git('HEAD^{commit}', 'exit 128')
        report = self.status()
        self.assertEqual((*self.codes(report), report['receipt']), (2, ['head-unreadable'], None))
        self.distort_git(' status ', 'exit 128')
        report = self.status()
        self.assertEqual((*self.codes(report), report['repository']['working_tree']), (2, ['git-status-failed'], 'unknown'))

    def test_tool_validates_arguments_and_stays_pinned(self):
        for arguments in ({'extra': 1}, {'repo': 1}, {'repo': None}, {'repo': ''}, {'receipt_path': 'a'},
                          {'repo': str(self.root / 'absent')}):
            self.assertEqual(self.call('verify_status', **arguments), -32602, arguments)
        self.assertEqual(self.call('verify_status', pinned=self.repo, repo=str(self.root)), -32602)
        self.assertEqual(self.call('verify_status', pinned=self.repo)[0]['repository']['head'], self.head)

    def test_status_writes_nothing_and_runs_only_git(self):
        tools = self.root / 'tools'
        tools.mkdir()
        for name in verify_doctor.TOOLS:
            (tools / name).write_text(f'#!/bin/sh\ntouch {self.root}/ran\n')
            (tools / name).chmod(0o755)
        self.publish(self.receipt())
        os.utime(self.repo / 'test_sample.py', (1, 1))
        before = snapshot(self.root)
        with patch.dict(os.environ, {'PATH': os.pathsep.join((str(tools), os.environ['PATH']))}):
            report = self.status()
            subprocess.run([*CLI, 'status', '--json', str(self.repo)], capture_output=True, check=True)
            self.assertEqual(self.call('verify_status', repo=str(self.repo)), (report, False))
        self.assertTrue(all(report['toolchain'][name] for name in verify_doctor.TOOLS))
        self.assertEqual(snapshot(self.root), before)


if __name__ == '__main__':
    unittest.main()
