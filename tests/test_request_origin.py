"""Exercise URL generation and logging behind different HTTP entry points."""
import http.client
import json
import os
import socket
import subprocess
import sys
import time
import unittest
import xml.etree.ElementTree as ET
from email.utils import formatdate
from html.parser import HTMLParser
from unittest.mock import patch

import server
from test_v12 import forwarding, http_origin, request


class PageLinks(HTMLParser):
    """Capture rendered canonical URLs without depending on HTML formatting."""

    def __init__(self, body):
        """Parse the response bytes immediately so callers can inspect the links."""
        super().__init__()
        self.canonicals = []
        self.feed(body.decode('utf-8'))

    def handle_starttag(self, tag, attrs):
        """Collect canonical href values from HTML link elements."""
        attributes = dict(attrs)
        if tag == 'link' and attributes.get('rel') == 'canonical':
            self.canonicals.append(attributes['href'])


def raw_request(port, fields, target='/robots.txt', method='GET'):
    """Send fields in order, including duplicates or an absent Host."""
    data = [f'{method} {target} HTTP/1.0'.encode('ascii'), *fields, b'', b'']
    with socket.create_connection(('127.0.0.1', port), timeout=3) as client:
        client.sendall(b'\r\n'.join(data))
        with http.client.HTTPResponse(client, method=method) as response:
            response.begin()
            return response.status, dict(response.getheaders()), response.read()


def request_event(output, headers):
    """Find the origin event written after the response stream is sent."""
    request_id = headers['X-Probe-Request-Id']
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        for event in map(json.loads, output.getvalue().splitlines()):
            if event.get('request_id') == request_id:
                return event
        time.sleep(.01)
    raise AssertionError(f'No request log for {request_id}')


class RequestOriginTests(unittest.TestCase):
    """Check the generated public URLs against the received headers."""

    def test_url_outputs_and_request_logs_per_entry_point(self):
        """Cover public aliases, direct HTTP, ports and the scheme override."""
        cases = (
            ('probe.msc2000.eu', 'https', 'http', 'https'),
            ('probeplus.msc2000.eu', 'https', 'http', 'https'),
            ('192.168.240.251:8080', None, 'http', 'http'),
            ('probe.msc2000.eu:8443', 'https', 'http', 'https'),
            ('Probe.Example.:443', 'http', 'https', 'http'),
            ('probeplus.msc2000.eu:443', None, 'http', 'http'),
            ('[2001:db8::3]:8080', None, 'https', 'https'),
            ('localhost', 'HTTPS', 'http', 'https'),
        )
        with http_origin() as (port, logs):
            for host, forwarded, fallback, scheme in cases:
                with self.subTest(host=host, forwarded=forwarded, fallback=fallback):
                    headers = {'Host': host}
                    if forwarded is not None:
                        headers['X-Forwarded-Proto'] = forwarded
                    base = f'{scheme}://{host}'
                    with patch.object(server, 'PUBLIC_DEFAULT_SCHEME', fallback):
                        for path in ('/', '/index.html', '/published.html', '/robots.txt', '/sitemap.xml'):
                            status, response, body = request(port, path, **headers)
                            self.assertEqual(status, 200)
                            self.assertEqual(response['Vary'], 'X-Forwarded-Proto')
                            if path == '/robots.txt':
                                self.assertIn(f'Sitemap: {base}/sitemap.xml\n'.encode(), body)
                            elif path == '/sitemap.xml':
                                root = ET.fromstring(body)
                                self.assertEqual([loc.text for loc in root.findall('.//{*}loc')],
                                                 [base + '/', base + '/published.html'])
                            else:
                                canonical = base + (path if path == '/published.html' else '/')
                                self.assertEqual(PageLinks(body).canonicals, [canonical])
                                if path in ('/', '/index.html'):
                                    self.assertIn(f'<title>MSC Web Freshness Probe | {host}</title>'.encode(), body)
                                    self.assertIn(f'Request host: {host}.'.encode(), body)
                            self.assertEqual(response['Server'].strip(), 'MSC-Web-Freshness-Probe/13.0')
                            event = request_event(logs, response)
                            self.assertEqual(event['http_host'], host)
                            self.assertEqual(event['host_status'], 'valid')
                            self.assertEqual(event['forwarded_proto'], forwarded)
                            self.assertEqual(event['forwarded_proto_status'], 'missing' if forwarded is None else 'valid')
                            self.assertEqual(event['effective_scheme'], scheme)
                            self.assertEqual(event['scheme_source'], 'default' if forwarded is None else 'x-forwarded-proto')
                            self.assertEqual(event['effective_base_url'], base)
                            self.assertEqual(event['site_revision'], 'MSC-CHATGPT-WEB-FRESHNESS-20261211-V13')
                            if 'msc2000.eu' not in host:
                                self.assertNotIn(b'msc2000.eu', body)

    def test_forwarded_proto_rejections_keep_the_fallback_and_log_reason(self):
        """Keep the operator default while preserving rejected header evidence."""
        cases = (
            ([], None, 'missing'),
            ([b'X-Forwarded-Proto: gopher'], 'gopher', 'invalid'),
            ([b'X-Forwarded-Proto:'], '', 'invalid'),
            ([b'X-Forwarded-Proto: http, https'], 'http, https', 'ambiguous'),
            ([b'X-Forwarded-Proto: https', b'X-Forwarded-Proto: https'], 'https, https', 'ambiguous'),
            ([b'X-Forwarded-Proto: http', b'X-Forwarded-Proto: https'], 'http, https', 'ambiguous'),
            ([b'X-Forwarded-Proto: https\r\n http'], 'https\r\n http', 'invalid'),
        )
        with http_origin() as (port, logs), patch.object(server, 'PUBLIC_DEFAULT_SCHEME', 'https'):
            for fields, observed, reason in cases:
                with self.subTest(fields=fields):
                    status, headers, body = raw_request(port, [b'Host: test.example:8080', *fields])
                    self.assertEqual(status, 200)
                    self.assertIn(b'Sitemap: https://test.example:8080/sitemap.xml', body)
                    event = request_event(logs, headers)
                    self.assertEqual(event['forwarded_proto'], observed)
                    self.assertEqual(event['forwarded_proto_status'], reason)
                    self.assertEqual(event['effective_scheme'], 'https')
                    self.assertEqual(event['scheme_source'], 'default')

    def test_bad_host_and_target_have_controlled_errors_and_request_logs(self):
        """Reject malformed or ambiguous authorities with a logged HTTP 400."""
        cases = (
            ([], 'missing'),
            ([b'Host: a.example', b'Host: b.example'], 'ambiguous'),
            ([b'Host:'], 'invalid'),
            ([b'Host: user@site.example'], 'invalid'),
            ([b'Host: example.invalid/path'], 'invalid'),
            ([b'Host: example.invalid:65536'], 'invalid'),
            ([b'Host: example.invalid:'], 'invalid'),
            ([b'Host: 2001:db8::1'], 'invalid'),
            ([b'Host: [12345::1]'], 'invalid'),
            ([b'Host: 192.168.800.1'], 'invalid'),
            ([b'Host: -bad.example'], 'invalid'),
            ([b'Host: html<test.example'], 'invalid'),
            ([b'Host: example.invalid\x00'], 'invalid'),
            ([b'Host: example.invalid\r\n additional'], 'invalid'),
            ([b'Host: ' + b'x' * 512], 'invalid'),
        )
        with http_origin() as (port, logs):
            for hosts, host_status in cases:
                with self.subTest(hosts=hosts):
                    status, headers, body = raw_request(port, [*hosts, b'X-Forwarded-Proto: https'])
                    self.assertEqual(status, 400)
                    self.assertEqual(body, b'missing or invalid Host header\n')
                    self.assertIn('no-store', headers['Cache-Control'])
                    event = request_event(logs, headers)
                    self.assertEqual(event['status'], 400)
                    self.assertEqual(event['host_status'], host_status)
                    self.assertEqual(event['forwarded_proto'], 'https')
                    self.assertEqual(event['scheme_source'], 'x-forwarded-proto')
                    self.assertIsNone(event['effective_base_url'])
                    self.assertIsNone(event['sequence'])
            status, headers, body = raw_request(port, [b'Host: valid.example'], method='HEAD',
                                                 target='http://[malformed/')
            self.assertEqual((status, body), (400, b''))
            self.assertIsNone(request_event(logs, headers)['path'])
            self.assertEqual(request(port, '/healthz')[0], 200)

    def test_snapshot_validators_follow_the_rendered_url(self):
        """Reuse validators only for the same representation of a snapshot."""
        boundary = server.published_at(1797004800)
        with http_origin() as (port, _), patch.object(server.time, 'time_ns', return_value=(boundary + 5) * 10**9):
            first = {'Host': 'probe.msc2000.eu', 'X-Forwarded-Proto': 'https'}
            _, headers, body = request(port, '/published.html', **first)
            etag = headers['ETag']
            self.assertEqual(request(port, '/published.html', **first)[2], body)
            for method in ('GET', 'HEAD'):
                status, cached, content = request(port, '/published.html', method, **first, **{'If-None-Match': 'W/' + etag})
                self.assertEqual((status, cached['ETag'], cached['Vary'], content),
                                 (304, etag, 'X-Forwarded-Proto', b''))
            for different in ({'Host': 'probeplus.msc2000.eu', 'X-Forwarded-Proto': 'https'},
                              {'Host': 'probe.msc2000.eu', 'X-Forwarded-Proto': 'http'}):
                status, changed, other_body = request(port, '/published.html', **different, **{'If-None-Match': etag})
                self.assertEqual(status, 200)
                self.assertNotEqual(changed['ETag'], etag)
                self.assertNotEqual(other_body, body)
            date_only = {'If-Modified-Since': formatdate(boundary, usegmt=True)}
            self.assertEqual(request(port, '/published.html', **first, **date_only)[0], 200)

    def test_standard_default_and_environment_override(self):
        """Check actual environment parsing in a fresh Python process."""
        env = dict(os.environ)
        env.pop('PUBLIC_DEFAULT_SCHEME', None)
        command = [sys.executable, '-B', '-c', 'import server; print(server.PUBLIC_DEFAULT_SCHEME)']
        self.assertEqual(subprocess.check_output(command, env=env, text=True).strip(), 'http')
        env['PUBLIC_DEFAULT_SCHEME'] = 'https'
        self.assertEqual(subprocess.check_output(command, env=env, text=True).strip(), 'https')
        env['PUBLIC_DEFAULT_SCHEME'] = 'ftp'
        result = subprocess.run(command, env=env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('PUBLIC_DEFAULT_SCHEME must be http or https', result.stderr)

    def test_syslog_forwards_the_same_event_as_stdout(self):
        """Verify new request fields survive both transport formats verbatim."""
        for format_name in ('rfc3164', 'rfc5424'):
            with self.subTest(format=format_name), forwarding('udp', SYSLOG_FORMAT=format_name) as (sink, worker, errors):
                with http_origin() as (port, logs), patch.object(server, 'syslog_output', worker):
                    status, headers, body = request(port, '/timestamp.json',
                                                    Host='probeplus.msc2000.eu', **{'X-Forwarded-Proto': 'https'})
                    event = request_event(logs, headers)
                    wire = sink.recv(2048).decode('ascii')
                    self.assertEqual(json.loads(wire[wire.index('{'):]), event)
                    measurement = json.loads(body)
                    self.assertEqual(status, 200)
                    self.assertEqual(measurement['release'], 'V13')
                    self.assertEqual(measurement['probe_id'], 'msc-web-freshness-probe')
                    self.assertEqual(measurement['request_id'], event['request_id'])
                    self.assertEqual(measurement['origin_utc'], event['received_utc'])
                    self.assertEqual(measurement['sequence'], event['sequence'])
                    self.assertEqual(event['effective_base_url'], 'https://probeplus.msc2000.eu')
                    self.assertEqual(errors, [])
