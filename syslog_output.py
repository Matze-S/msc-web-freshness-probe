"""Forward the probe's JSON events to an optional Syslog receiver.

server.py writes the local log and submits the serialized event to this module.
A bounded queue hands events to a background thread, which owns the network
socket and sends RFC 5424 over UDP or octet-counted TCP (RFC 6587), or
legacy RFC 3164 over UDP.
"""
import os
import queue
import re
import socket
import threading
import time
from datetime import datetime


# RFC 5424 permits printable ASCII without spaces. Reject rather than rewrite
# values containing field delimiters, line breaks or other control characters.
HOSTNAME_FIELD = re.compile(r'[!-~]{1,255}')
BSD_TAG = re.compile(r'[A-Za-z0-9_.-]{1,32}')
BSD_MESSAGE_LIMIT = 1024
BSD_MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')


def syslog_hostname():
    """Choose the sender field from the environment, local hostname, or NILVALUE.

    An empty or invalid SYSLOG_HOSTNAME uses the process hostname, which can
    identify a container. Return '-' if the local name is unusable too.
    """
    configured = os.getenv('SYSLOG_HOSTNAME', '')
    if HOSTNAME_FIELD.fullmatch(configured):
        return configured
    try:
        hostname = socket.gethostname()
    except OSError:
        return '-'
    return hostname if HOSTNAME_FIELD.fullmatch(hostname) else '-'


class SyslogOutput:
    """Own the bounded queue, worker thread and receiver settings for Syslog.

    The worker opens and closes the socket. Producers can queue messages
    without waiting for DNS, connection setup or transmission. close() asks
    the daemon thread to drain pending events before process exit.
    """

    @classmethod
    def from_environment(cls, default_tag, report_error):
        """Start a worker from SYSLOG_* settings, or return None if disabled.

        Use default_tag when no tag is configured. Pass transport exceptions
        to report_error for local logging. Raise ValueError for invalid
        forwarding settings so the caller can report them and keep serving.
        """
        enabled = os.getenv('SYSLOG_ENABLED', 'false').strip().lower()
        if enabled not in ('true', 'false'):
            raise ValueError('SYSLOG_ENABLED must be true or false')
        if enabled == 'false':
            return None

        host = os.getenv('SYSLOG_HOST', '').strip()
        port = int(os.getenv('SYSLOG_PORT', '514'))
        protocol = os.getenv('SYSLOG_PROTOCOL', 'udp').strip().lower()
        message_format = os.getenv('SYSLOG_FORMAT', 'rfc5424').strip().lower()
        tag = os.getenv('SYSLOG_TAG', default_tag)
        host = host.encode('idna').decode('ascii')
        if not re.fullmatch(r'[A-Za-z0-9_.:%-]{1,253}', host):
            raise ValueError('SYSLOG_HOST must be a DNS name or IP address')
        if not 1 <= port <= 65535:
            raise ValueError('SYSLOG_PORT must be between 1 and 65535')
        if protocol not in ('udp', 'tcp'):
            raise ValueError('SYSLOG_PROTOCOL must be udp or tcp')
        if message_format not in ('rfc5424', 'rfc3164'):
            raise ValueError('SYSLOG_FORMAT must be rfc5424 or rfc3164')
        if not re.fullmatch(r'[!-~]{1,48}', tag):
            raise ValueError('SYSLOG_TAG must contain 1 to 48 printable ASCII characters without spaces')
        if message_format == 'rfc3164':
            if protocol != 'udp':
                raise ValueError('SYSLOG_FORMAT=rfc3164 requires SYSLOG_PROTOCOL=udp')
            if not BSD_TAG.fullmatch(tag):
                raise ValueError('RFC 3164 SYSLOG_TAG must contain 1 to 32 letters, digits, dots, underscores or hyphens')
        return cls(host, port, protocol, tag, report_error, hostname=syslog_hostname(),
                   message_format=message_format)

    def __init__(self, host, port, protocol, tag, report_error, *, hostname, message_format='rfc5424'):
        """Start forwarding with a receiver address and a sender identity."""
        self.address = host, port
        self.tcp = protocol == 'tcp'
        self.tag = tag
        self.hostname = hostname
        self.message_format = message_format
        self.report_error = report_error
        # Bound memory even if a receiver is slow or DNS resolution stalls.
        self.pending = queue.Queue(maxsize=256)
        self.stopping = threading.Event()
        self.worker = threading.Thread(target=self.forward, name='syslog', daemon=True)
        self.worker.start()

    def submit(self, line, timestamp, is_error):
        """Queue a serialized JSON event for the worker without waiting.

        Use timestamp in the header and is_error to choose the priority.
        Omit oversized events or events that arrive while the queue is full.
        """
        # JSON is ASCII escaped. Oversized payloads never enter the queue.
        payload_limit = BSD_MESSAGE_LIMIT if self.message_format == 'rfc3164' else 65000
        if len(line) <= payload_limit:
            try:
                self.pending.put_nowait((line, timestamp, is_error))
            except queue.Full:
                pass

    def close(self):
        """Request a bounded drain at shutdown so a stalled receiver cannot delay exit."""
        self.stopping.set()
        self.worker.join(timeout=2)

    def connect(self):
        """Return a connected socket or raise OSError for the worker to handle.

        Connected UDP sets the destination for send() without a handshake.
        Try resolved addresses in order and give each socket an I/O timeout.
        """
        if self.tcp:
            return socket.create_connection(self.address, timeout=1)
        last_error = OSError('No usable address for the syslog server')
        for family, kind, protocol, _, address in socket.getaddrinfo(*self.address, type=socket.SOCK_DGRAM):
            try:
                with socket.socket(family, kind, protocol) as sock:
                    sock.settimeout(1)
                    sock.connect(address)
                    # Preserve an open socket when the context manager exits.
                    return sock.dup()
            except OSError as exc:
                last_error = exc
        raise last_error

    def format_message(self, line, timestamp, is_error):
        """Encode the chosen header and original JSON for the wire.

        Return None for an RFC 3164 datagram over the 1024-octet limit.
        Dropping it from Syslog keeps the full JSON event valid in stdout.
        """
        priority = 131 if is_error else 134  # local0.error or local0.info
        if self.message_format == 'rfc3164':
            local = datetime.fromisoformat(timestamp.replace('Z', '+00:00')).astimezone()
            # Use English month abbreviations even when the process locale differs.
            stamp = f'{BSD_MONTHS[local.month - 1]} {local.day:2d} {local:%H:%M:%S}'
            # BSD headers have no NILVALUE. Use a local name when none is available.
            hostname = 'localhost' if self.hostname == '-' else self.hostname
            message = f'<{priority}>{stamp} {hostname} {self.tag}: {line}'.encode('ascii')
            return message if len(message) <= BSD_MESSAGE_LIMIT else None

        # Use NILVALUE for PROCID, MSGID and structured data. JSON is the message body.
        return f'<{priority}>1 {timestamp} {self.hostname} {self.tag} - - - {line}'.encode('ascii')

    def forward(self):
        """Send queued events and re-open the socket after a transport error.

        A short cooldown avoids repeatedly dialing or logging diagnostics
        during an outage. Events skipped during the cooldown remain in stdout.
        """
        connection = None
        retry_at = 0
        try:
            while not self.stopping.is_set() or not self.pending.empty():
                try:
                    line, timestamp, is_error = self.pending.get(timeout=0.2)
                except queue.Empty:
                    continue
                if time.monotonic() < retry_at:
                    continue

                message = self.format_message(line, timestamp, is_error)
                if message is None:
                    continue
                try:
                    if connection is None:
                        connection = self.connect()
                    if self.tcp:
                        # RFC 6587 octet counting for stream transports.
                        connection.sendall(str(len(message)).encode('ascii') + b' ' + message)
                    else:
                        connection.send(message)
                except OSError as exc:
                    if connection is not None:
                        connection.close()
                        connection = None
                    retry_at = time.monotonic() + 5
                    self.report_error(exc)
        finally:
            if connection is not None:
                connection.close()
