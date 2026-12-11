"""Forward copies of the probe's structured origin events to Syslog.

server.py owns the local JSON stream. It hands this module already serialized
events through a queue, so DNS and socket I/O stay off the HTTP request
threads. The worker adds a header for the receiver's chosen format. RFC 5424
supports UDP and octet-counted TCP. Older BSD receivers can use RFC 3164 over
UDP.
"""
import os
import queue
import re
import socket
import threading
import time
from datetime import datetime


# Both emitted formats separate header fields with spaces. Restrict the
# sender to one printable ASCII token so it cannot add fields or line breaks.
HOSTNAME_FIELD = re.compile(r'[!-~]{1,255}')
# The BSD tag precedes a colon and the JSON body. Restrict it to a short
# token so older receivers can reliably separate it from the message.
BSD_TAG = re.compile(r'[A-Za-z0-9_.-]{1,32}')
BSD_MESSAGE_LIMIT = 1024
BSD_MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')


def syslog_hostname():
    """Return the sender identity, independently of the receiver address.

    An explicit valid SYSLOG_HOSTNAME lets a collector group these records
    with the operator's system logs. Otherwise use socket.gethostname(),
    which can return a container ID. A failed lookup or unusable name produces
    '-' for the formatter to handle according to the selected wire format.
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
    """Own the receiver settings, bounded queue and forwarding thread.

    Request threads and the main server thread submit events. The thread-safe
    queue handles their handoff to a single consumer. Only that worker uses
    the socket, so request threads need no socket lock and never wait for a
    network write. The stop event coordinates best-effort shutdown. A daemon
    worker that is still waiting on a receiver cannot keep the process alive.
    """

    @classmethod
    def from_environment(cls, default_tag, report_error):
        """Start a worker from SYSLOG_* settings, or return None if disabled.

        default_tag supplies the application name when SYSLOG_TAG is absent.
        report_error runs on the worker for transport failures. The server
        supplies a callback that logs to stdout without forwarding. Invalid
        enabled settings raise ValueError so the server can report the problem
        and continue without a worker.
        """
        enabled = os.getenv('SYSLOG_ENABLED', 'false').strip().lower()
        if enabled not in ('true', 'false'):
            raise ValueError('SYSLOG_ENABLED must be true or false')
        if enabled == 'false':
            # Allow an empty receiver in the default disabled configuration.
            return None

        host = os.getenv('SYSLOG_HOST', '').strip()
        port = int(os.getenv('SYSLOG_PORT', '514'))
        protocol = os.getenv('SYSLOG_PROTOCOL', 'udp').strip().lower()
        message_format = os.getenv('SYSLOG_FORMAT', 'rfc5424').strip().lower()
        tag = os.getenv('SYSLOG_TAG', default_tag)
        # Convert internationalized destination names to their ASCII form.
        # Address resolution happens later in the worker, away from startup.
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
            # Legacy TCP receivers vary in how they delimit records. Use one
            # datagram per message rather than guessing a stream framing mode.
            if protocol != 'udp':
                raise ValueError('SYSLOG_FORMAT=rfc3164 requires SYSLOG_PROTOCOL=udp')
            if not BSD_TAG.fullmatch(tag):
                raise ValueError('RFC 3164 SYSLOG_TAG must contain 1 to 32 letters, digits, dots, underscores or hyphens')
        return cls(host, port, protocol, tag, report_error, hostname=syslog_hostname(),
                   message_format=message_format)

    def __init__(self, host, port, protocol, tag, report_error, *, hostname, message_format='rfc5424'):
        """Initialize validated settings, then start the network worker.

        host and port identify the receiver. hostname and tag identify the
        sender and application in the message header. message_format selects
        the header layout independently of the transport.
        """
        self.address = host, port
        self.tcp = protocol == 'tcp'
        self.tag = tag
        self.hostname = hostname
        self.message_format = message_format
        self.report_error = report_error
        # A stopped consumer must not let pending events grow with HTTP
        # traffic. Limit the record count as well as the per-record payload.
        self.pending = queue.Queue(maxsize=256)
        self.stopping = threading.Event()
        self.worker = threading.Thread(target=self.forward, name='syslog', daemon=True)
        self.worker.start()

    def submit(self, line, timestamp, is_error):
        """Queue a serialized JSON event for the worker without waiting.

        line is an ASCII-escaped JSON record from the logger and timestamp
        is the event's ISO UTC string. is_error chooses the Syslog severity.
        The caller has already written stdout, so this handoff may drop the
        Syslog copy when the queue is full without losing the local event.
        """
        # Limit memory before enqueueing. BSD's final check also counts the
        # variable-length header, which is attached by the worker.
        payload_limit = BSD_MESSAGE_LIMIT if self.message_format == 'rfc3164' else 65000
        if len(line) <= payload_limit:
            try:
                self.pending.put_nowait((line, timestamp, is_error))
            except queue.Full:
                pass

    def close(self):
        """Signal the worker and wait up to two seconds for it to drain.

        Pending delivery is best effort. A thread blocked in DNS or socket
        I/O may outlive this call, so shutdown does not depend on its success.
        """
        self.stopping.set()
        self.worker.join(timeout=2)

    def connect(self):
        """Return a connected socket or raise OSError for the worker to handle.

        Called by the worker when it has a message and no usable socket.
        Try resolved addresses with a socket timeout. UDP connect sets the
        destination for send() without a handshake or proof of delivery.
        TCP establishes a stream before the worker can send any records.
        """
        if self.tcp:
            return socket.create_connection(self.address, timeout=1)
        last_error = OSError('No usable address for the syslog server')
        for family, kind, protocol, _, address in socket.getaddrinfo(*self.address, type=socket.SOCK_DGRAM):
            try:
                with socket.socket(family, kind, protocol) as sock:
                    sock.settimeout(1)
                    sock.connect(address)
                    # The with block closes this socket, including on failure.
                    # Return a duplicate for the worker to own on success.
                    return sock.dup()
            except OSError as exc:
                last_error = exc
        raise last_error

    def format_message(self, line, timestamp, is_error):
        """Encode the chosen header and original JSON for the wire.

        timestamp sets the receiver-facing header time and line supplies the
        original JSON. is_error selects error or info within the same facility.
        Return bytes for a sendable record or None if a complete BSD message
        exceeds the limit. Truncating the record could leave invalid JSON.
        """
        # Keep the local0 facility fixed and select severity 3 (error)
        # or 6 (info) so collectors can filter without parsing the JSON.
        priority = 131 if is_error else 134
        if self.message_format == 'rfc3164':
            # The BSD header uses the process's local time to match older
            # receiver parsers. The event's UTC time remains in the JSON.
            local = datetime.fromisoformat(timestamp.replace('Z', '+00:00')).astimezone()
            # Use English month names and a space-padded day, including on
            # systems whose locale would format the timestamp differently.
            stamp = f'{BSD_MONTHS[local.month - 1]} {local.day:2d} {local:%H:%M:%S}'
            # BSD headers have no NILVALUE. Use a local name when none is available.
            hostname = 'localhost' if self.hostname == '-' else self.hostname
            message = f'<{priority}>{stamp} {hostname} {self.tag}: {line}'.encode('ascii')
            return message if len(message) <= BSD_MESSAGE_LIMIT else None

        # The versioned header keeps the full UTC event time. PROCID, MSGID and
        # structured data use NILVALUE because the details live in the JSON body.
        return f'<{priority}>1 {timestamp} {self.hostname} {self.tag} - - - {line}'.encode('ascii')

    def forward(self):
        """Send queued events and re-open the socket after a transport error.

        Reuse a socket across events. On a detected transport failure, close
        it and defer the next connection attempt. Each event has already gone
        to stdout, so there is no need to replay the failed event or build up
        a remote backlog while the receiver is unavailable.
        """
        connection = None
        retry_at = 0
        try:
            # After close(), process what is already queued for as long as
            # the main process allows. The timeout lets an idle worker notice
            # the stop event even when no new item arrives to wake it.
            while not self.stopping.is_set() or not self.pending.empty():
                try:
                    line, timestamp, is_error = self.pending.get(timeout=0.2)
                except queue.Empty:
                    continue
                # Use monotonic time so a wall-clock correction cannot extend
                # or shorten the pause between connection attempts.
                if time.monotonic() < retry_at:
                    continue

                message = self.format_message(line, timestamp, is_error)
                if message is None:
                    continue
                try:
                    if connection is None:
                        connection = self.connect()
                    if self.tcp:
                        # TCP has no message boundaries. RFC 6587 prefixes a
                        # byte count so the receiver can read exactly one
                        # record even when network reads split or join writes.
                        connection.sendall(str(len(message)).encode('ascii') + b' ' + message)
                    else:
                        # UDP carries one record per datagram. A successful
                        # send does not tell us whether the remote received it.
                        connection.send(message)
                except OSError as exc:
                    if connection is not None:
                        connection.close()
                        connection = None
                    # Skip queued copies during the pause to avoid repeated
                    # DNS, connection attempts and diagnostics during an outage.
                    retry_at = time.monotonic() + 5
                    self.report_error(exc)
        finally:
            if connection is not None:
                connection.close()
