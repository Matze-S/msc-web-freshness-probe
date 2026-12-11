#!/usr/bin/env python3
"""Serve the MSC public web freshness probe over HTTP.

Python's http.server handles requests for live origin timestamps, periodic
snapshots and the associated pages and assets. Request IDs link live responses
to structured stdout logs. syslog_output can forward the same events off-host.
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
from email.utils import formatdate, parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
from xml.sax.saxutils import escape as xml_escape

from syslog_output import SyslogOutput

PORT = int(os.getenv('PORT', '8080'))
PUBLIC_BASE_URL = os.getenv('PUBLIC_BASE_URL', 'https://probe.msc2000.eu').rstrip('/')
PUBLISH_INTERVAL_SECONDS = int(os.getenv('PUBLISH_INTERVAL_SECONDS', '3600'))
PROBE_ID = 'msc-web-freshness-probe'
RELEASE_NUMBER = 11
RELEASE = f'V{RELEASE_NUMBER}'
SITE_REVISION = f'MSC-CHATGPT-WEB-FRESHNESS-20261211-{RELEASE}'
ENTITY_TAG = re.compile(r'(?:^|,)[ \t]*(?:W/)?("[\x21\x23-\x7e\x80-\xff]*")[ \t]*(?=,|$)')
if not (60 <= PUBLISH_INTERVAL_SECONDS <= 86400):
    raise ValueError('PUBLISH_INTERVAL_SECONDS must be between 60 and 86400')
if not PUBLIC_BASE_URL.startswith('https://'):
    raise ValueError('PUBLIC_BASE_URL must use https')
LOGO_BYTES = Path(__file__).with_name('msc-logo.png').read_bytes()
MASCOT_BYTES = Path(__file__).with_name('mascot-v6.webp').read_bytes()
lock = threading.Lock()
log_lock = threading.Lock()
sequence = 0
syslog_output = None
CONNECTION_ERRORS = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError)
HOST_CONTROL_CHARS = re.compile(r'[\x00-\x1f\x7f-\x9f]')


def iso_from_seconds(sec):
    """Format epoch seconds as UTC with second precision and a Z suffix."""
    return datetime.fromtimestamp(sec, timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def iso_from_ns(ns):
    """Format epoch nanoseconds as UTC with microsecond precision."""
    return datetime.fromtimestamp(ns / 1e9, timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def log(*, forward=True, **fields):
    """Write one JSON event to stdout and optionally queue it for Syslog.

    Events provide an event name and a UTC timestamp in received_utc or utc.
    Use forward=False for Syslog's own diagnostics to avoid a feedback loop.
    """
    fields.update(probe_id=PROBE_ID, release=RELEASE, site_revision=SITE_REVISION)
    line = json.dumps(fields, sort_keys=True, separators=(',', ':'))
    # Keep each JSON line intact when request threads log at the same time.
    with log_lock:
        print(line, flush=True)
    if forward and syslog_output is not None:
        timestamp = fields.get('received_utc') or fields['utc']
        syslog_output.submit(line, timestamp, fields['event'].endswith('_error'))


def log_error(event, error, *, forward=True, **fields):
    """Log an exception's type, message and errno when available."""
    log(event=event, utc=iso_from_ns(time.time_ns()), forward=forward,
        error_type=type(error).__name__, errno=getattr(error, 'errno', None),
        message=getattr(error, 'strerror', None) or str(error), **fields)


def published_at(ts):
    """Return the start of the publication interval containing ts, in epoch seconds."""
    return (ts // PUBLISH_INTERVAL_SECONDS) * PUBLISH_INTERVAL_SECONDS


def published_payload(ts):
    """Build snapshot data that stays stable during one interval of a release.

    The numeric revision counts intervals since the Unix epoch. The release
    and site_revision fields identify the code serving that interval.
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
    """Return a quoted HTTP entity tag derived from the response bytes."""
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

    Escape the text metadata here. The caller supplies the body as HTML.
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
    """Run each connection in its own thread and report handler failures.

    The server tracks the active connection and peer address for error handling.
    Keeping network errors local lets other connection threads continue.
    """

    def handle_error(self, request, client_address):
        """Log the active exception passed to this hook by socketserver.

        Expected disconnects get a JSON event. The parent hook also prints a
        traceback for unexpected failures so they can be diagnosed in Docker.
        """
        error = sys.exc_info()[1]
        if isinstance(error, CONNECTION_ERRORS):
            log_error('connection_error', error, peer_ip=client_address[0])
        else:
            log_error('handler_error', error, peer_ip=client_address[0])
            super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    """Serve GET and HEAD using http.server's parsed path and headers.

    Each handler works on its own connection. A shared lock protects the
    process-local sequence used by live measurement endpoints.
    """

    server_version = f'MSC-Web-Freshness-Probe/{RELEASE_NUMBER}.0'
    sys_version = ''

    def log_message(self, fmt, *args):
        """Suppress default text logs in favor of the probe's JSON events."""
        pass

    def log_error(self, fmt, *args):
        """Record timeouts that http.server catches before the server hook."""
        # handle_one_request reports socket timeouts through this logging hook.
        if fmt == 'Request timed out: %r' and isinstance(args[0], TimeoutError):
            log_error('connection_error', args[0], peer_ip=self.client_address[0])
        else:
            super().log_error(fmt, *args)

    def do_GET(self):
        """Send the selected representation with its body."""
        self.handle_probe(True)

    def do_HEAD(self):
        """Run the same response logic and send only the headers."""
        self.handle_probe(False)

    def handle_probe(self, with_body):
        """Route a GET or HEAD request, emit its response and log the origin event.

        Set with_body for GET. Both methods compute the same representation
        metadata. Connection write errors propagate to the HTTP error hooks.
        """
        global sequence
        # Use one clock reading for the response and its matching log record.
        now_ns = time.time_ns()
        now_sec = now_ns // 1_000_000_000
        path = urlsplit(self.path).path
        # A UUID still identifies the request after the sequence resets on restart.
        rid = uuid.uuid4().hex
        status = 200
        ctype = 'text/plain; charset=utf-8'
        # The live measurement should be regenerated on each origin request.
        cache_control = 'no-store, no-cache, max-age=0, must-revalidate'
        last_modified = None
        etag = None
        noindex = False
        seq = None
        boundary = published_at(now_sec)
        lastmod_iso = iso_from_seconds(boundary)
        root_url = PUBLIC_BASE_URL + '/'
        pub_url = PUBLIC_BASE_URL + '/published.html'

        if path == '/mascot-v6.webp':
            body = MASCOT_BYTES
            ctype = 'image/webp'
            cache_control = 'public, max-age=86400'
        elif path == '/msc-logo.png':
            body = LOGO_BYTES
            ctype = 'image/png'
            cache_control = 'public, max-age=86400'
        elif path in ('/', '/index.html'):
            # Number live measurements without races between connection threads.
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
<p>Unique search terms: <strong>MSC Web Freshness Probe</strong>, <strong>ChatGPT Web Retrieval Freshness Benchmark</strong>, <strong>probe.msc2000.eu</strong>.</p>
<h2>Current origin-generated UTC timestamp</h2>
<p>The following data is generated anew on each server request, not by JavaScript in the browser.</p>
<pre id="origin-measurement">{html.escape(json.dumps(data, indent=2, sort_keys=True))}</pre>
<h2>Benchmark endpoints</h2>
<p><a href="/published.html">Periodically published HTML snapshot</a> (default: every 60 minutes), <a href="/timestamp.json">live JSON timestamp</a>, <a href="/timestamp.txt">live plain-text timestamp</a>, <a href="/sitemap.xml">XML sitemap</a> and <a href="/robots.txt">crawler policy</a>.</p>
<h2>How to interpret this page</h2>
<p>An old timestamp seen in a search result may reflect the age of an index or cache. It does not by itself prove a direct request to this server. Each fresh request has its own request ID, which can be compared with the origin logs.</p>
<p class="muted">The canonical public hostname is probe.msc2000.eu. Research purpose: web retrieval freshness and indexing latency. Static version marker: {SITE_REVISION}.</p>'''
            body = html_shell('MSC Web Freshness Probe | probe.msc2000.eu',
                              'MSC Web Freshness Probe, developed with ChatGPT: public benchmark for search indexing, crawler discovery and AI web retrieval latency with verifiable UTC timestamps.',
                              root_url, body_html)
            ctype = 'text/html; charset=utf-8'
            # Timestamp in the HTML genuinely changes every time, so Last-Modified is now.
            last_modified = now_sec
        elif path == '/published.html':
            # Keep snapshot content stable within an interval to measure indexing lag.
            snapshot = published_payload(now_sec)
            body_html = f'''<p>This page publishes a deterministic UTC snapshot at a fixed interval. It is intended for measuring search-index update delays, not network response times.</p>
<h2>Published snapshot</h2><pre id="published-measurement">{html.escape(json.dumps(snapshot, indent=2, sort_keys=True))}</pre>
<p>Next scheduled snapshot UTC: <strong>{html.escape(iso_from_seconds(boundary + PUBLISH_INTERVAL_SECONDS))}</strong>.</p>
<p><a href="/">Homepage and live origin timestamp</a> · <a href="/timestamp.json">Live JSON measurement</a></p>'''
            body = html_shell('MSC Web Freshness Probe – Published Snapshot',
                              'MSC Web Freshness Probe: periodically updated UTC snapshot for search engine indexing and ChatGPT web retrieval freshness measurements.',
                              pub_url, body_html)
            ctype = 'text/html; charset=utf-8'
            last_modified = boundary
            etag = etag_for(body)
            # Allow a stored snapshot to be reused only after validation.
            cache_control = 'no-cache, must-revalidate'
            # ETags take precedence over If-Modified-Since when both are supplied.
            inm = self.headers.get_all('If-None-Match')
            ims = self.headers.get('If-Modified-Since')
            if inm is not None:
                # If-None-Match uses weak comparison, so compare only the quoted tags.
                entity_tags = ','.join(inm)
                if entity_tags.strip() == '*' or etag in ENTITY_TAG.findall(entity_tags):
                    status = 304
            elif ims:
                # Date-only requests compare against the interval boundary.
                try:
                    since = parsedate_to_datetime(ims)
                    if since.tzinfo is None:
                        since = since.replace(tzinfo=timezone.utc)
                    if since.timestamp() >= boundary:
                        status = 304
                except (ValueError, TypeError, OverflowError):
                    pass
        elif path in ('/timestamp', '/timestamp.txt', '/timestamp.json'):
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

Sitemap: {PUBLIC_BASE_URL}/sitemap.xml
'''.encode('utf-8')
            # All crawlers, including GPTBot, OAI-SearchBot and Googlebot, are allowed.
            cache_control = 'public, max-age=300'
        elif path == '/sitemap.xml':
            ctype = 'application/xml; charset=utf-8'
            u1, u2 = xml_escape(root_url), xml_escape(pub_url)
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

        # Clip and sanitize the logged value while leaving the request untouched.
        http_host = self.headers.get('Host')
        if http_host is not None:
            http_host = HOST_CONTROL_CHARS.sub('\ufffd', http_host[:512])
        try:
            self.send_response(status)
            self.send_header('Content-Type', ctype)
            self.send_header('Cache-Control', cache_control)
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Probe-Request-Id', rid)
            if last_modified is not None:
                self.send_header('Last-Modified', formatdate(last_modified, usegmt=True))
            if etag is not None:
                self.send_header('ETag', etag)
            if noindex:
                self.send_header('X-Robots-Tag', 'noindex')
            if status != 304:
                self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            if status != 304 and with_body:
                self.wfile.write(body)
        finally:
            # Keep the request ID available for correlation even if a write fails.
            log(event='request', received_utc=iso_from_ns(now_ns), method=self.command,
                path=path, status=status, request_id=rid, sequence=seq,
                published_utc=lastmod_iso if path == '/published.html' else None,
                peer_ip=self.client_address[0], http_host=http_host,
                forwarded_for=self.headers.get('X-Forwarded-For'),
                user_agent=self.headers.get('User-Agent'))


def stop_on_sigterm(signum, frame):
    """Give a container stop the same cleanup path as Ctrl+C."""
    raise KeyboardInterrupt


def main():
    """Configure logging, run the HTTP server and release resources on exit.

    Invalid Syslog settings leave stdout available. HTTP startup failures
    propagate after logging so the container still reports a failed startup.
    """
    global syslog_output
    signal.signal(signal.SIGTERM, stop_on_sigterm)
    try:
        syslog_output = SyslogOutput.from_environment(
            PROBE_ID, lambda error: log_error('syslog_forward_error', error, forward=False))
    except ValueError as error:
        log_error('syslog_config_error', error, forward=False)
    try:
        with ProbeServer(('0.0.0.0', PORT), Handler) as server:
            log(event='startup', utc=iso_from_ns(time.time_ns()), port=PORT,
                public_base_url=PUBLIC_BASE_URL, publish_interval_seconds=PUBLISH_INTERVAL_SECONDS)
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
