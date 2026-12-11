"""Regression tests for Syslog wire formats and snapshot validation."""
import contextlib
import http.client
import io
import json
import os
import socket
import threading
import time
import unittest
from email.utils import formatdate
from unittest.mock import patch

import server
from syslog_output import SyslogOutput


TIMESTAMP = '2026-12-01T16:45:00.123456Z'
EVENT = '{"event":"test","utc":"2026-12-01T16:45:00.123456Z"}'
BUILD = 'MSC-CHATGPT-WEB-FRESHNESS-20261211-V12'


@contextlib.contextmanager
def forwarding(protocol, **settings):
    """Start a worker connected to a loopback UDP or TCP receiver."""
    kind = socket.SOCK_DGRAM if protocol == 'udp' else socket.SOCK_STREAM
    with socket.socket(socket.AF_INET, kind) as receiver:
        receiver.bind(('127.0.0.1', 0))
        if kind == socket.SOCK_STREAM:
            receiver.listen()
        receiver.settimeout(3)
        env = {
            'SYSLOG_ENABLED': 'true',
            'SYSLOG_HOST': '127.0.0.1',
            'SYSLOG_PORT': str(receiver.getsockname()[1]),
            'SYSLOG_PROTOCOL': protocol,
            'SYSLOG_HOSTNAME': 'sender-01',
            **settings,
        }
        errors = []
        with patch.dict(os.environ, env, clear=True):
            output = SyslogOutput.from_environment('msc-web-freshness-probe', errors.append)
        try:
            yield receiver, output, errors
        finally:
            output.close()


@contextlib.contextmanager
def process_timezone(zone):
    """Set a deterministic local offset for the traditional Syslog timestamp."""
    try:
        with patch.dict(os.environ, {'TZ': zone}):
            time.tzset()
            yield
    finally:
        time.tzset()


@contextlib.contextmanager
def http_origin():
    """Run the standard HTTP handler on a private loopback port."""
    output = io.StringIO()
    with contextlib.redirect_stdout(output), server.ProbeServer(('127.0.0.1', 0), server.Handler) as origin:
        thread = threading.Thread(target=origin.serve_forever, kwargs={'poll_interval': .05})
        thread.start()
        try:
            yield origin.server_port, output
        finally:
            origin.shutdown()
            thread.join()


def request(port, path, method='GET', **headers):
    """Read the complete response so conditional status and body can be checked."""
    with contextlib.closing(http.client.HTTPConnection('127.0.0.1', port, timeout=3)) as connection:
        connection.request(method, path, headers=headers)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()


class SyslogTests(unittest.TestCase):
    """Check the on-wire payload independently of the JSON stdout event."""

    def test_rfc5424_is_default_and_matches_v11(self):
        """Check both V11 priority levels and the original header bytes."""
        with forwarding('udp') as (receiver, output, errors):
            for priority in (134, 131):
                output.submit(EVENT, TIMESTAMP, priority == 131)
                expected = f'<{priority}>1 {TIMESTAMP} sender-01 msc-web-freshness-probe - - - {EVENT}'
                self.assertEqual(receiver.recv(65535), expected.encode('ascii'))
            self.assertEqual(errors, [])

    def test_rfc3164_header_uses_local_time_and_preserves_json(self):
        """Check English month, single-digit day padding, sender, tag and PRI."""
        with process_timezone('CET-1'), forwarding('udp', SYSLOG_FORMAT='rfc3164',
                                                   SYSLOG_TAG='probe-test') as (receiver, output, errors):
            for priority in (134, 131):
                output.submit(EVENT, TIMESTAMP, priority == 131)
                expected = f'<{priority}>Dec  1 17:45:00 sender-01 probe-test: {EVENT}'
                self.assertEqual(receiver.recv(65535), expected.encode('ascii'))
            self.assertEqual(errors, [])

    def test_rfc3164_forwards_at_limit_and_skips_oversized_json(self):
        """Include the header in the 1024-octet limit and keep all stdout events."""
        with process_timezone('UTC0'), forwarding('udp', SYSLOG_FORMAT='rfc3164') as (receiver, output, errors):
            header = b'<134>Dec  1 16:45:00 sender-01 msc-web-freshness-probe: '
            empty_body = json.dumps({'data': ''})
            exact = json.dumps({'data': 'x' * (1024 - len(header) - len(empty_body))})
            output.submit(exact, TIMESTAMP, False)
            self.assertEqual(receiver.recv(65535), header + exact.encode('ascii'))
            output.submit(exact + ' ', TIMESTAMP, False)

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout), patch.object(server, 'syslog_output', output):
                server.log(event='test', utc=TIMESTAMP, data='x' * 990)
                server.log(event='sentinel', utc=TIMESTAMP)
            oversized, sentinel = stdout.getvalue().splitlines()
            self.assertEqual(len(json.loads(oversized)['data']), 990)
            self.assertEqual(receiver.recv(65535), header + sentinel.encode('ascii'))
            self.assertEqual(errors, [])

    def test_rfc5424_tcp_frame_length(self):
        """Read the size and exactly that many bytes as an RFC 6587 receiver."""
        with forwarding('tcp', SYSLOG_FORMAT='rfc5424') as (receiver, output, errors):
            output.submit(EVENT, TIMESTAMP, False)
            connection, _ = receiver.accept()
            with connection, connection.makefile('rb') as stream:
                connection.settimeout(3)
                digits = bytearray()
                while (byte := stream.read(1)) not in (b' ', b''):
                    digits.extend(byte)
                self.assertEqual(byte, b' ')
                expected = f'<134>1 {TIMESTAMP} sender-01 msc-web-freshness-probe - - - {EVENT}'.encode('ascii')
                self.assertEqual(int(digits), len(expected))
                self.assertEqual(stream.read(int(digits)), expected)
            self.assertEqual(errors, [])

    def test_rejects_unsupported_formats_protocols_and_bsd_tags(self):
        """Treat invalid active Syslog settings as configuration errors."""
        defaults = {'SYSLOG_ENABLED': 'true', 'SYSLOG_HOST': '127.0.0.1'}
        cases = (
            ({'SYSLOG_FORMAT': 'unknown'}, 'SYSLOG_FORMAT must be'),
            ({'SYSLOG_FORMAT': 'rfc3164', 'SYSLOG_PROTOCOL': 'tcp'}, 'requires SYSLOG_PROTOCOL=udp'),
            ({'SYSLOG_FORMAT': 'rfc3164', 'SYSLOG_TAG': 'bad:tag'}, 'RFC 3164 SYSLOG_TAG'),
            ({'SYSLOG_FORMAT': 'rfc3164', 'SYSLOG_TAG': 'a' * 33}, 'RFC 3164 SYSLOG_TAG'),
        )
        for settings, message in cases:
            with self.subTest(settings=settings), patch.dict(os.environ, defaults | settings, clear=True):
                with self.assertRaisesRegex(ValueError, message):
                    SyslogOutput.from_environment('probe', self.fail)


class OriginTests(unittest.TestCase):
    """Check that V12 preserves the measurements and fixes date-only caching."""

    def test_snapshot_revalidation_with_previous_release_date(self):
        """A V11 date yields the V12 body while a matching current ETag yields 304."""
        boundary = server.published_at(1797004800)
        v11_date = formatdate(boundary, usegmt=True)
        with http_origin() as (port, _), patch.object(server.time, 'time_ns', return_value=(boundary + 1) * 10**9):
            with patch.multiple(server, RELEASE='V11', SITE_REVISION='MSC-CHATGPT-WEB-FRESHNESS-20261211-V11'):
                _, old_headers, old_body = request(port, '/published.html')

            status, headers, body = request(port, '/published.html', **{'If-Modified-Since': v11_date})
            self.assertEqual(status, 200)
            self.assertIn(BUILD.encode(), body)
            self.assertNotEqual(old_body, body)
            self.assertNotEqual(old_headers['ETag'], headers['ETag'])
            self.assertNotIn('Last-Modified', headers)
            self.assertEqual(request(port, '/published.html')[2], body)
            self.assertEqual(request(port, '/published.html', **{
                'If-None-Match': old_headers['ETag'], 'If-Modified-Since': v11_date,
            })[0], 200)
            for method in ('GET', 'HEAD'):
                status, _, content = request(port, '/published.html', method, **{
                    'If-None-Match': 'W/' + headers['ETag'],
                })
                self.assertEqual((status, content), (304, b''))
            status, head, content = request(port, '/published.html', 'HEAD', **{'If-Modified-Since': v11_date})
            self.assertEqual((status, head['ETag'], content), (200, headers['ETag'], b''))

    def test_live_routes_and_snapshot_rollover(self):
        """Exercise every route plus request IDs, stdout and UTC timing."""
        paths = ('/', '/index.html', '/published.html', '/timestamp', '/timestamp.txt',
                 '/timestamp.json', '/robots.txt', '/sitemap.xml', '/healthz', '/msc-logo.png', '/mascot-v6.webp')
        boundary = server.published_at(1797004800)
        with http_origin() as (port, stdout), patch.object(server.time, 'time_ns',
                                                         return_value=(boundary + 1) * 10**9) as clock:
            results = {path: request(port, path) for path in paths}
            for path, (status, headers, _) in results.items():
                self.assertEqual(status, 200, path)
                self.assertEqual(headers['Server'].strip(), 'MSC-Web-Freshness-Probe/12.0')
            _, first_headers, first_body = results['/timestamp.json']
            first = json.loads(first_body)
            self.assertEqual(first['site_revision'], BUILD)
            self.assertEqual(first['release'], 'V12')
            self.assertEqual(first['request_id'], first_headers['X-Probe-Request-Id'])
            clock.return_value += 125_000_000
            _, _, second_body = request(port, '/timestamp.json')
            second = json.loads(second_body)
            self.assertNotEqual(first['request_id'], second['request_id'])
            self.assertEqual(second['sequence'], first['sequence'] + 1)
            self.assertEqual(second['origin_unix_ms'] - first['origin_unix_ms'], 125)

            old_headers = results['/published.html'][1]
            clock.return_value = (boundary + server.PUBLISH_INTERVAL_SECONDS) * 10**9
            status, new_headers, _ = request(port, '/published.html', **{'If-None-Match': old_headers['ETag']})
            self.assertEqual(status, 200)
            self.assertNotEqual(old_headers['ETag'], new_headers['ETag'])
            _, _, sitemap = request(port, '/sitemap.xml')
            lastmod = server.iso_from_seconds(boundary + server.PUBLISH_INTERVAL_SECONDS)
            self.assertIn(f'<lastmod>{lastmod}</lastmod>'.encode(), sitemap)
        events = {event['request_id']: event for event in map(json.loads, stdout.getvalue().splitlines())}
        self.assertEqual(events[second['request_id']]['received_utc'], second['origin_utc'])
        self.assertEqual(events[new_headers['X-Probe-Request-Id']]['published_utc'], lastmod)
