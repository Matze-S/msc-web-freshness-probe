#!/usr/bin/env python3
"""Serve live measurements and interval snapshots for the web freshness probe.

The live routes record when a request reached the origin. The snapshot route
publishes one representation per interval and release so crawlers can discover
it and later return a measurable version. http.server provides the HTTP
connection handling. This module chooses the representation and records its
origin event. syslog_output can forward a copy of that event off-host.
"""
import hashlib
import html
import json
import os
from pathlib import Path
import re
import signal
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address, IPv6Address
from typing import NamedTuple, Optional
from urllib.parse import urlsplit
from xml.sax.saxutils import escape as xml_escape

from syslog_output import SyslogOutput

PORT = int(os.getenv('PORT', '8080'))
# A direct connection speaks HTTP. TLS termination upstream is only visible
# through a forwarded header or an explicit operator setting.
PUBLIC_DEFAULT_SCHEME = os.getenv('PUBLIC_DEFAULT_SCHEME', 'http').strip().lower()
PUBLISH_INTERVAL_SECONDS = int(os.getenv('PUBLISH_INTERVAL_SECONDS', '3600'))
PROBE_ID = 'msc-web-freshness-probe'
RELEASE_NUMBER = 13
RELEASE = f'V{RELEASE_NUMBER}'
SITE_REVISION = f'MSC-CHATGPT-WEB-FRESHNESS-20261211-{RELEASE}'
# Capture the quoted opaque tag without its optional weak prefix. A comma may
# occur inside a quoted tag, so splitting the header on every comma is unsafe.
ENTITY_TAG = re.compile(r'(?:^|,)[ \t]*(?:W/)?("[\x21\x23-\x7e\x80-\xff]*")[ \t]*(?=,|$)')
# Reject invalid publication settings before accepting any HTTP requests.
if not (60 <= PUBLISH_INTERVAL_SECONDS <= 86400):
    raise ValueError('PUBLISH_INTERVAL_SECONDS must be between 60 and 86400')
if PUBLIC_DEFAULT_SCHEME not in ('http', 'https'):
    raise ValueError('PUBLIC_DEFAULT_SCHEME must be http or https')
# Read the bundled assets once. Every handler can reuse the immutable bytes
# without hitting the filesystem, and missing package files fail at startup.
LOGO_BYTES = Path(__file__).with_name('msc-logo.png').read_bytes()
MASCOT_BYTES = Path(__file__).with_name('mascot-v6.webp').read_bytes()
lock = threading.Lock()
log_lock = threading.Lock()
sequence = 0
syslog_output = None
CONNECTION_ERRORS = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError)
HOST_CONTROL_CHARS = re.compile(r'[\x00-\x1f\x7f-\x9f]')
HOST_AUTHORITY = re.compile(r'([A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::([0-9]{1,5}))?')
DNS_LABEL = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?')
ORIGIN_URL_PATHS = ('/', '/index.html', '/published.html', '/robots.txt', '/sitemap.xml')


def iso_from_seconds(sec):
    """Format Unix seconds as a UTC timestamp for publication boundaries.

    These boundaries have whole-second precision regardless of the server's
    local timezone. The Z suffix preserves that reference in logs and feeds.
    """
    return datetime.fromtimestamp(sec, timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def iso_from_ns(ns):
    """Render a Unix nanosecond clock sample as UTC with microsecond precision.

    Use the same sample for the HTTP payload and the origin log. The live
    payload also carries integer Unix milliseconds for numerical comparisons.
    """
    return datetime.fromtimestamp(ns / 1e9, timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def log(*, forward=True, **fields):
    """Write one JSON event to stdout and optionally queue it for Syslog.

    The caller supplies an event name and either received_utc for requests
    or utc for lifecycle and error events. The probe ID and release metadata
    identify which build produced an event, even when one collector holds
    logs from multiple releases. forward=False keeps a transport diagnostic
    local so reporting a Syslog failure cannot enqueue another Syslog event.
    """
    fields.update(probe_id=PROBE_ID, release=RELEASE, site_revision=SITE_REVISION)
    line = json.dumps(fields, sort_keys=True, separators=(',', ':'))
    # Hold the log lock across both the line write and flush so concurrent
    # request threads cannot mix parts of their JSON records on stdout.
    with log_lock:
        print(line, flush=True)
    # Publish the local evidence first. The network worker can skip a copy
    # during backpressure, and queue submission does not need the stdout lock.
    if forward and syslog_output is not None:
        timestamp = fields.get('received_utc') or fields['utc']
        syslog_output.submit(line, timestamp, fields['event'].endswith('_error'))


def log_error(event, error, *, forward=True, **fields):
    """Record an error in the common JSON event format.

    Prefer a system exception's plain strerror when present. errno may be
    absent for Python-level errors, so keep the exception class independently.
    The caller decides whether a traceback is useful for this error.
    """
    log(event=event, utc=iso_from_ns(time.time_ns()), forward=forward,
        error_type=type(error).__name__, errno=getattr(error, 'errno', None),
        message=getattr(error, 'strerror', None) or str(error), **fields)


def host_parts(authority):
    """Return the original host and optional port, or None for invalid syntax.

    Accept an optional port and require brackets around IPv6. The result will
    appear in links, so reject URL delimiters, credentials and control
    characters before rendering. This is a syntax check without DNS lookups.
    """
    # A 253-character DNS name can add a root dot, colon and five port digits.
    match = HOST_AUTHORITY.fullmatch(authority) if len(authority) <= 260 else None
    if match is None:
        return None
    name, port = match.groups()
    if port is not None and not 1 <= int(port) <= 65535:
        return None
    if name.startswith('['):
        try:
            IPv6Address(name[1:-1])
        except ValueError:
            return None
        return match.groups()
    # A trailing root dot is valid in a DNS name and remains in the URL.
    name = name.removesuffix('.')
    labels = name.split('.')
    if len(labels) == 4 and all(label.isdigit() for label in labels):
        try:
            IPv4Address(name)
        except ValueError:
            return None
        return match.groups()
    if len(name) <= 253 and all(DNS_LABEL.fullmatch(label) for label in labels):
        return match.groups()
    return None


class SchemeOverride(NamedTuple):
    """A URL-only policy for one host pattern and an explicit port condition.

    Keep the original rule text for the origin log and the lowercased host
    pattern for matching. A rule supplies no evidence about transport TLS.
    """

    scheme: str
    host: str
    port: Optional[str]
    text: str

    def matches(self, host, port):
        """Match the authority without treating missing or default ports as equal."""
        if self.port == '*':
            if port is None:
                return False
        elif self.port != port:
            return False
        if self.host.startswith('*.'):
            # Keep the dot in the suffix so a wildcard covers subdomains,
            # including nested ones, but cannot match the apex or a lookalike.
            return host.endswith(self.host[1:])
        return host == self.host


def parse_scheme_overrides(value):
    """Validate the configured rules once and return them in matching order.

    Prefer an exact hostname, then the longest matching wildcard suffix,
    then a literal port over :* for the same host pattern. Equal matches use
    the first configured rule. Invalid nonempty settings fail at startup so
    the operator can correct them before the service advertises URLs.
    """
    if not value.strip():
        return ()

    rules = []
    for index, entry in enumerate(value.split(','), start=1):
        rule = entry.strip()
        scheme, _, pattern = rule.partition('://')
        wildcard_host = pattern.startswith('*.')
        wildcard_port = pattern.endswith(':*')
        parts = host_parts(pattern.removeprefix('*.').removesuffix(':*'))
        if scheme.lower() not in ('http', 'https') or parts is None:
            raise ValueError(f'Invalid URL_SCHEME_OVERRIDE rule {index}: expected http(s)://host[:port]')
        host, port = parts
        if wildcard_host and (host.startswith('[') or host.replace('.', '').isdigit()):
            raise ValueError(f'Invalid URL_SCHEME_OVERRIDE rule {index}: *. requires a DNS suffix')
        if wildcard_port and port is not None:
            raise ValueError(f'Invalid URL_SCHEME_OVERRIDE rule {index}: specify only one port pattern')
        rules.append(SchemeOverride(scheme.lower(), ('*.' if wildcard_host else '') + host.lower(),
                                    '*' if wildcard_port else port, rule))

    # Sort once at startup. Python's stable sort preserves the configured
    # order for equally specific rules, even with reverse ordering.
    return tuple(sorted(rules, key=lambda rule: (not rule.host.startswith('*.'),
                                                 len(rule.host), rule.port != '*'), reverse=True))


SCHEME_OVERRIDES = parse_scheme_overrides(os.getenv('URL_SCHEME_OVERRIDE', ''))


def request_origin(headers):
    """Resolve the origin URL and capture the header decisions for request logs.

    Keep the complete validated authority including any explicit port, since
    multiple entry points can reach the same process. Use a single recognized
    X-Forwarded-Proto value when present because a TLS-terminating proxy may
    speak plain HTTP to this server. An operator rule takes priority for
    offloaders that cannot supply a header. Parse the header even then so the
    log shows what actually arrived. Ports alone do not identify a scheme.
    These client-influenceable headers only control generated URL metadata.
    """
    hosts = headers.get_all('Host', ())
    http_host = HOST_CONTROL_CHARS.sub('\ufffd', hosts[0][:512]) if hosts else None
    authority = hosts[0].strip(' \t') if len(hosts) == 1 else ''
    parts = host_parts(authority)
    if not hosts:
        host_status = 'missing'
    elif len(hosts) > 1:
        host_status = 'ambiguous'
    else:
        host_status = 'valid' if parts is not None else 'invalid'

    forwarded = headers.get_all('X-Forwarded-Proto', ())
    # Preserve observed values in JSON up to a log size limit. Validate the
    # original values before any clipping so malformed chains cannot pass.
    forwarded_proto = ', '.join(value[:512] for value in forwarded)[:512] if forwarded else None
    scheme = PUBLIC_DEFAULT_SCHEME
    scheme_source = 'default'
    if not forwarded:
        proto_status = 'missing'
    elif len(forwarded) > 1 or ',' in forwarded[0]:
        proto_status = 'ambiguous'
    else:
        candidate = forwarded[0].strip(' \t').lower()
        if candidate in ('http', 'https'):
            scheme = candidate
            scheme_source = 'x-forwarded-proto'
            proto_status = 'valid'
        else:
            proto_status = 'invalid'

    override = None
    if parts is not None:
        host, port = parts
        host = host.lower()
        override = next((rule for rule in SCHEME_OVERRIDES if rule.matches(host, port)), None)
        if override is not None:
            scheme = override.scheme
            scheme_source = 'override'

    return {
        'http_host': http_host,
        'host_status': host_status,
        'forwarded_proto': forwarded_proto,
        'forwarded_proto_status': proto_status,
        'effective_scheme': scheme,
        'scheme_source': scheme_source,
        'scheme_override_matched': override is not None,
        'scheme_override_rule': override.text if override is not None else None,
        'effective_base_url': f'{scheme}://{authority}' if host_status == 'valid' else None,
    }


def published_at(ts):
    """Round Unix seconds down to the start of the configured interval.

    The Unix epoch anchors the interval grid, so its boundaries are independent
    of process restarts, timezones and the arrival of individual requests.
    """
    return (ts // PUBLISH_INTERVAL_SECONDS) * PUBLISH_INTERVAL_SECONDS


def published_payload(ts):
    """Build snapshot data that stays stable during one interval of a release.

    The publication time is the boundary containing ts, even if the first
    request arrives later. Keep that time in ISO UTC for reading and in Unix
    seconds for comparisons. The interval index and the build identify two
    separate reasons the returned snapshot can change.
    """
    boundary = published_at(ts)
    return {
        'probe_id': PROBE_ID,
        'release': RELEASE,
        'site_revision': SITE_REVISION,
        'published_utc': iso_from_seconds(boundary),
        'published_unix': boundary,
        'revision': boundary // PUBLISH_INTERVAL_SECONDS,
        'publish_interval_seconds': PUBLISH_INTERVAL_SECONDS,
    }


def etag_for(data):
    """Derive a quoted ETag from the full rendered response bytes.

    Hashing the representation detects both an interval rollover and a
    release or template change within the interval. The truncated digest is
    a compact cache validator.
    """
    return '"' + hashlib.sha256(data).hexdigest()[:24] + '"'


def attribution():
    """Render the shared project credit and its inline artwork."""
    # Original, generic neural-network symbol: no official OpenAI/ChatGPT branding.
    neural_icon = '''<svg class="brain-icon" viewBox="0 0 64 64" role="img" aria-label="Stylized neural-network brain icon" xmlns="http://www.w3.org/2000/svg">
      <path d="M31 12C23 5 11 11 12 22c-8 5-7 16 1 20-1 10 10 16 18 10V12Zm2 0c8-7 20-1 19 10 8 5 7 16-1 20 1 10-10 16-18 10V12Z" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linejoin="round"/>
      <path d="M15 23l10-4 6 8-8 10-10 4m38-18-11-4-7 8 9 10 9 4M31 12v40" fill="none" stroke="currentColor" stroke-width="1.7"/>
      <g fill="currentColor"><circle cx="15" cy="23" r="3"/><circle cx="25" cy="19" r="3"/><circle cx="31" cy="27" r="3"/><circle cx="23" cy="37" r="3"/><circle cx="13" cy="41" r="3"/><circle cx="51" cy="23" r="3"/><circle cx="40" cy="19" r="3"/><circle cx="33" cy="27" r="3"/><circle cx="42" cy="37" r="3"/><circle cx="51" cy="41" r="3"/></g>
    </svg>'''
    return f'''<aside class="ai-credit" aria-label="Project origin and authorship">
      {neural_icon}
      <div><strong>Primarily developed with ChatGPT, an AI assistant by OpenAI.</strong><br>
      This experimental website explores how search engines and AI assistants discover and refresh information, including the limits of ChatGPT's own web retrieval.<br>
      <span class="muted">Code and content generated in collaboration with ChatGPT; deployed and operated by MSC. This is an independent experiment, not an official OpenAI website.</span></div>
    </aside>'''


def html_shell(title, description, canonical, body):
    """Build UTF-8 page bytes with shared styling, metadata and attribution.

    Escape the three metadata values before inserting them into HTML text or
    attributes. The body is already markup, so the caller must escape any
    data embedded in it. Return bytes so lengths and cache validators refer
    to the same representation the server writes to the connection.
    """
    title, description, canonical = map(lambda v: html.escape(v, quote=True), (title, description, canonical))
    return f'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<meta name="description" content="{description}">
<meta name="robots" content="index,follow,max-snippet:-1">
<link rel="canonical" href="{canonical}">
<style>
:root{{color-scheme:light dark;font-family:system-ui,-apple-system,Segoe UI,Arial,sans-serif}}
body{{max-width:820px;margin:0 auto;padding:2rem 1.25rem;line-height:1.55}}
header{{border-bottom:1px solid #8886;margin-bottom:1.5rem}}
h1{{font-size:clamp(2rem,4vw,2.7rem);line-height:1.12}}
a{{text-underline-offset:3px}}pre{{white-space:pre-wrap;overflow-wrap:anywhere;padding:1rem;border:1px solid #8887;border-radius:8px}}
small,.muted{{opacity:.8}}.tag{{display:inline-block;padding:.2rem .55rem;border:1px solid #8886;border-radius:1rem}}
.ai-credit{{display:flex;align-items:flex-start;gap:1rem;margin:2.5rem 0 1.1rem;padding:1rem 1.2rem;border:1px solid #8887;border-radius:12px;background:rgba(127,127,127,.065);font-size:.92rem}}
.brain-icon{{width:55px;min-width:55px;height:55px;color:#0c9d81}}
 .ai-credit strong{{font-size:1rem}}
.header-top{{display:flex;align-items:center;justify-content:space-between;gap:1rem}}
.msc-logo{{display:block;width:150px;max-width:35vw;height:auto;object-fit:contain;flex:0 0 auto}}
.footer-line{{display:flex;align-items:center;gap:.65rem;flex-wrap:wrap;margin-top:.35rem}}
.footer-mascot{{display:block;width:64px;height:60px;object-fit:contain;flex:0 0 64px;border:0;border-radius:6px;mask-image:radial-gradient(ellipse 75% 75% at 48% 58%,black 62%,transparent 100%);-webkit-mask-image:radial-gradient(ellipse 75% 75% at 48% 58%,black 62%,transparent 100%)}}

@media (max-width:460px){{.ai-credit{{gap:.7rem;padding:.8rem}}.brain-icon{{width:40px;min-width:40px;height:40px}}}}
</style>
</head>
<body><header><div class="header-top"><p class="tag">MSC · Internet retrieval experiment</p><img class="msc-logo" src="/msc-logo.png" width="150" height="50" alt="MSC logo" loading="eager"></div><h1>{title}</h1></header>
{body}
{attribution()}
<footer><hr><div class="footer-line"><img class="footer-mascot" src="/mascot-v6.webp" width="64" height="60" alt="Relaxed MSC brain mascot" loading="lazy"><small>Public experimental timestamp service · Build: {SITE_REVISION} · <a href="/robots.txt">robots.txt</a> · <a href="/sitemap.xml">sitemap.xml</a></small></div></footer>
</body></html>\n'''.encode('utf-8')


class ProbeServer(ThreadingHTTPServer):
    """Accept connections independently of the work done by each handler.

    ThreadingHTTPServer starts a handler thread per accepted connection so a
    client that reads slowly or leaves a request incomplete does not occupy
    the accept loop. The server owns the listening socket and receives
    exceptions that escape a connection's handler.
    """

    def handle_error(self, request, client_address):
        """Classify a handler exception while socketserver is handling it.

        The hook receives the accepted socket and peer address. socketserver
        calls it inside the exception handler, so sys.exc_info() supplies the
        exception even when no complete HTTP request could be parsed.
        """
        error = sys.exc_info()[1]
        if isinstance(error, CONNECTION_ERRORS):
            # A peer can disconnect while the server reads or writes. One JSON
            # event records that outcome without filling stderr with tracebacks.
            log_error('connection_error', error, peer_ip=client_address[0])
        else:
            # Keep the exception type in JSON and the traceback on stderr so a
            # programming error can be diagnosed from the failing code path.
            log_error('handler_error', error, peer_ip=client_address[0])
            super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    """Use http.server's request parser and implement the probe's GET and HEAD.

    The base class reads the request line and headers, dispatches supported
    methods and handles protocol errors before dispatch. The handler owns
    the parsed request and response stream for its connection. Live routes
    share a counter with other handlers in the process. Read-only asset
    bytes and configuration are initialized before those threads start.
    """

    server_version = f'MSC-Web-Freshness-Probe/{RELEASE_NUMBER}.0'
    sys_version = ''

    def log_message(self, fmt, *args):
        """Prevent default text output from duplicating application logs.

        This also suppresses the base class's text for parser-generated errors.
        Its HTTP error responses still go through the base implementation.
        """
        pass

    def log_error(self, fmt, *args):
        """Record timeouts that http.server catches before the server hook.

        The base implementation reports a socket timeout through this hook
        and closes the connection. It can time out before a path or request ID
        exists, so the event uses the socket's peer address.
        """
        # Match the timeout callback specifically. Other base-class errors
        # keep their normal HTTP handling and use the suppressed text logger.
        if fmt == 'Request timed out: %r' and isinstance(args[0], TimeoutError):
            log_error('connection_error', args[0], peer_ip=self.client_address[0])
        else:
            super().log_error(fmt, *args)

    def do_GET(self):
        """Send the selected representation with its body."""
        self.handle_probe(True)

    def do_HEAD(self):
        """Run the GET representation logic, then send only the headers.

        Reusing that path keeps validators and representation length correct.
        HEAD on a live route still counts as an origin measurement.
        """
        self.handle_probe(False)

    def handle_probe(self, with_body):
        """Route a GET or HEAD request, emit its response and log the origin event.

        The base handler supplies the parsed target and headers. with_body
        permits a response body for GET. The route and status still decide
        whether bytes are sent. The log records the intended response status
        if a write fails, and an error hook records the failure separately.
        """
        global sequence
        # Take one UTC clock sample after parsing. Reuse it for the live
        # payload, publication window and receipt log, even across a rollover.
        now_ns = time.time_ns()
        now_sec = now_ns // 1_000_000_000
        # Route by path so query parameters do not change the selected endpoint.
        try:
            path = urlsplit(self.path).path
        except ValueError:
            # A malformed absolute target can reach this handler after HTTP parsing.
            path = None
        origin = request_origin(self.headers)
        base_url = origin['effective_base_url']
        # All responses from this handler get a UUID, including HEAD, 304 and
        # controlled errors. The header and origin log can be joined after restart.
        rid = uuid.uuid4().hex
        status = 200
        ctype = 'text/plain; charset=utf-8'
        # Discourage caches from storing responses by default. The live
        # routes use this policy so a reused sample does not look newly fetched.
        cache_control = 'no-store, no-cache, max-age=0, must-revalidate'
        last_modified = None
        etag = None
        noindex = False
        # Only live routes count observations. Control routes and snapshots
        # keep a request ID but leave the sequence field null.
        seq = None
        boundary = published_at(now_sec)
        lastmod_iso = iso_from_seconds(boundary)

        if path is None or base_url is None:
            status = 400
            body = b'invalid request target\n' if path is None else b'missing or invalid Host header\n'
            noindex = True
        elif path == '/mascot-v6.webp':
            # Asset caching avoids repeat image transfers without caching a measurement.
            body = MASCOT_BYTES
            ctype = 'image/webp'
            cache_control = 'public, max-age=86400'
        elif path == '/msc-logo.png':
            body = LOGO_BYTES
            ctype = 'image/png'
            cache_control = 'public, max-age=86400'
        elif path in ('/', '/index.html'):
            authority = base_url.partition('://')[2]
            # Protect the increment and capture together. Otherwise two
            # handlers could assign a request the same counter value. This
            # counter does not order response delivery or survive a restart.
            with lock:
                sequence += 1
                seq = sequence
            data = {
                'probe_id': PROBE_ID,
                'release': RELEASE,
                'site_revision': SITE_REVISION,
                'origin_utc': iso_from_ns(now_ns),
                'origin_unix_ms': now_ns // 1_000_000,
                'sequence': seq,
                'request_id': rid,
            }
            body_html = f'''<p><strong>MSC Web Freshness Probe</strong> is a public, independently operated benchmark for search engine discovery, search indexing, and AI-assisted web retrieval. The project is primarily developed with ChatGPT to investigate what ChatGPT can and cannot retrieve from the public web, and how fresh that retrieved information is.</p>
<p>Unique search terms: <strong>MSC Web Freshness Probe</strong>, <strong>ChatGPT Web Retrieval Freshness Benchmark</strong>, <strong>{html.escape(authority)}</strong>.</p>
<h2>Current origin-generated UTC timestamp</h2>
<p>The following data is generated anew on each server request, not by JavaScript in the browser.</p>
<pre id="origin-measurement">{html.escape(json.dumps(data, indent=2, sort_keys=True))}</pre>
<h2>Benchmark endpoints</h2>
<p><a href="/published.html">Periodically published HTML snapshot</a> (default: every 60 minutes), <a href="/timestamp.json">live JSON timestamp</a>, <a href="/timestamp.txt">live plain-text timestamp</a>, <a href="/sitemap.xml">XML sitemap</a> and <a href="/robots.txt">crawler policy</a>.</p>
<h2>How to interpret this page</h2>
<p>An old timestamp seen in a search result may reflect the age of an index or cache. It does not by itself prove a direct request to this server. Each fresh request has its own request ID, which can be compared with the origin logs.</p>
<p class="muted">Request host: {html.escape(authority)}. Research purpose: web retrieval freshness and indexing latency. Static version marker: {SITE_REVISION}.</p>'''
            body = html_shell(f'MSC Web Freshness Probe | {authority}',
                              'MSC Web Freshness Probe, developed with ChatGPT: public benchmark for search indexing, crawler discovery and AI web retrieval latency with verifiable UTC timestamps.',
                              f'{base_url}/', body_html)
            ctype = 'text/html; charset=utf-8'
            # The live HTML describes this request. Use its time at HTTP-date
            # precision while keeping the precise value in the payload.
            last_modified = now_sec
        elif path == '/published.html':
            # The snapshot omits the request's own time and ID from its body.
            # That lets repeated fetches within one interval and release
            # measure discovery of the same published representation.
            snapshot = published_payload(now_sec)
            body_html = f'''<p>This page publishes a deterministic UTC snapshot at a fixed interval. It is intended for measuring search-index update delays, not network response times.</p>
<h2>Published snapshot</h2><pre id="published-measurement">{html.escape(json.dumps(snapshot, indent=2, sort_keys=True))}</pre>
<p>Next scheduled snapshot UTC: <strong>{html.escape(iso_from_seconds(boundary + PUBLISH_INTERVAL_SECONDS))}</strong>.</p>
<p><a href="/">Homepage and live origin timestamp</a> · <a href="/timestamp.json">Live JSON measurement</a></p>'''
            body = html_shell('MSC Web Freshness Probe – Published Snapshot',
                              'MSC Web Freshness Probe: periodically updated UTC snapshot for search engine indexing and ChatGPT web retrieval freshness measurements.',
                              f'{base_url}/published.html', body_html)
            ctype = 'text/html; charset=utf-8'
            etag = etag_for(body)
            # Caches may store the snapshot, but they must revalidate it
            # before reuse so a new interval or release can become visible.
            cache_control = 'no-cache, must-revalidate'
            # A release can change the rendered snapshot within the same UTC
            # interval. Its measurement timestamp then remains the same, but
            # its bytes differ. The snapshot omits Last-Modified and ignores
            # If-Modified-Since so a date from an older release gets 200 and
            # the current representation. The publication time remains in
            # the payload and sitemap, where it serves as measurement data.
            inm = self.headers.get_all('If-None-Match')
            if inm is not None:
                # Combine repeated fields into one list. A wildcard matches an
                # existing snapshot. For a weak comparison the quoted value
                # must match, with or without W/. A nonmatch leaves status 200.
                entity_tags = ','.join(inm)
                if entity_tags.strip() == '*' or etag in ENTITY_TAG.findall(entity_tags):
                    status = 304
        elif path in ('/timestamp', '/timestamp.txt', '/timestamp.json'):
            # All live formats share the homepage counter so their log
            # records can be compared within one origin process.
            with lock:
                sequence += 1
                seq = sequence
            data = {
                'probe_id': PROBE_ID,
                'release': RELEASE,
                'site_revision': SITE_REVISION,
                'origin_utc': iso_from_ns(now_ns),
                'origin_unix_ms': now_ns // 1_000_000,
                'sequence': seq,
                'request_id': rid,
            }
            if path == '/timestamp.json':
                body = (json.dumps(data, indent=2, sort_keys=True) + '\n').encode('utf-8')
                ctype = 'application/json; charset=utf-8'
            else:
                body = ('\n'.join(f'{key}={value}' for key, value in data.items()) + '\n').encode('utf-8')
            last_modified = now_sec
            noindex = True  # Avoid index duplication; the HTML endpoints are the intended search targets.
        elif path == '/robots.txt':
            body = f'''User-agent: *
Allow: /

Sitemap: {base_url}/sitemap.xml
'''.encode('utf-8')
            # All crawlers, including GPTBot, OAI-SearchBot and Googlebot, are allowed.
            cache_control = 'public, max-age=300'
        elif path == '/sitemap.xml':
            ctype = 'application/xml; charset=utf-8'
            u1, u2 = xml_escape(f'{base_url}/'), xml_escape(f'{base_url}/published.html')
            body = (f'''<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>{u1}</loc></url>
  <url><loc>{u2}</loc><lastmod>{lastmod_iso}</lastmod></url>
</urlset>\n''').encode('utf-8')
            # Revalidate so crawlers can see the current snapshot's lastmod.
            cache_control = 'no-cache, must-revalidate'
        elif path == '/healthz':
            body = b'ok\n'
            noindex = True
        else:
            status = 404
            body = b'not found\n'
            noindex = True

        try:
            self.send_response(status)
            self.send_header('Content-Type', ctype)
            self.send_header('Cache-Control', cache_control)
            # The URI already keys caches by authority. The forwarded scheme
            # can independently change canonical links and must vary as well.
            if base_url is not None and path in ORIGIN_URL_PATHS:
                self.send_header('Vary', 'X-Forwarded-Proto')
            # Tell user agents to use the declared media type.
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Probe-Request-Id', rid)
            if last_modified is not None:
                self.send_header('Last-Modified', formatdate(last_modified, usegmt=True))
            if etag is not None:
                self.send_header('ETag', etag)
            if noindex:
                self.send_header('X-Robots-Tag', 'noindex')
            # A HEAD response describes the corresponding GET body length.
            # A 304 carries validators and omits body bytes and length here.
            if status != 304:
                self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            if status != 304 and with_body:
                self.wfile.write(body)
        finally:
            # Keep origin evidence if the client disconnects during the write.
            # The peer is the direct TCP endpoint. X-Forwarded-For and User-Agent
            # are recorded as received and do not establish client identity.
            log(event='request', received_utc=iso_from_ns(now_ns), method=self.command,
                path=path, status=status, request_id=rid, sequence=seq,
                published_utc=lastmod_iso if path == '/published.html' and status != 400 else None,
                peer_ip=self.client_address[0],
                forwarded_for=self.headers.get('X-Forwarded-For'),
                user_agent=self.headers.get('User-Agent'), **origin)


def stop_on_sigterm(signum, frame):
    """Give a container stop the same cleanup path as Ctrl+C."""
    raise KeyboardInterrupt


def main():
    """Configure logging, run the HTTP server and release resources on exit.

    Initialize the optional worker before starting the HTTP threads. The
    server context owns the listening socket. On exit, publish the shutdown
    event before giving the worker its final bounded chance to forward it.
    HTTP startup failures propagate after logging so the container reports
    a failed startup.
    """
    global syslog_output
    signal.signal(signal.SIGTERM, stop_on_sigterm)
    try:
        syslog_output = SyslogOutput.from_environment(
            PROBE_ID, lambda error: log_error('syslog_forward_error', error, forward=False))
    except ValueError as error:
        # Invalid optional forwarding settings must not prevent HTTP startup.
        log_error('syslog_config_error', error, forward=False)
    try:
        with ProbeServer(('0.0.0.0', PORT), Handler) as server:
            # Retain the startup log key for consumers. The URL itself is
            # request-scoped, so only the fallback scheme is known at startup.
            log(event='startup', utc=iso_from_ns(time.time_ns()), port=PORT,
                public_base_url=None, public_default_scheme=PUBLIC_DEFAULT_SCHEME,
                publish_interval_seconds=PUBLISH_INTERVAL_SECONDS)
            try:
                server.serve_forever(poll_interval=0.2)
            finally:
                log(event='shutdown', utc=iso_from_ns(time.time_ns()))
    except KeyboardInterrupt:
        pass
    except Exception as error:
        log_error('server_error', error)
        raise
    finally:
        if syslog_output is not None:
            syslog_output.close()


if __name__ == '__main__':
    main()
