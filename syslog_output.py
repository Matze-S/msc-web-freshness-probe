"""Best-effort RFC 5424 forwarding, independent of HTTP request threads."""
import os
import queue
import re
import socket
import threading
import time


HOSTNAME_FIELD = re.compile(r'[!-~]{1,255}')


def syslog_hostname():
    """Choose a valid RFC 5424 sender hostname, or the NILVALUE."""
    configured = os.getenv('SYSLOG_HOSTNAME', '')
    if HOSTNAME_FIELD.fullmatch(configured):
        return configured
    try:
        hostname = socket.gethostname()
    except OSError:
        return '-'
    return hostname if HOSTNAME_FIELD.fullmatch(hostname) else '-'


class SyslogOutput:
    @classmethod
    def from_environment(cls, default_tag, report_error):
        enabled = os.getenv('SYSLOG_ENABLED', 'false').strip().lower()
        if enabled not in ('true', 'false'):
            raise ValueError('SYSLOG_ENABLED must be true or false')
        if enabled == 'false':
            return None

        host = os.getenv('SYSLOG_HOST', '').strip()
        port = int(os.getenv('SYSLOG_PORT', '514'))
        protocol = os.getenv('SYSLOG_PROTOCOL', 'udp').strip().lower()
        tag = os.getenv('SYSLOG_TAG', default_tag)
        host = host.encode('idna').decode('ascii')
        if not re.fullmatch(r'[A-Za-z0-9_.:%-]{1,253}', host):
            raise ValueError('SYSLOG_HOST must be a DNS name or IP address')
        if not 1 <= port <= 65535:
            raise ValueError('SYSLOG_PORT must be between 1 and 65535')
        if protocol not in ('udp', 'tcp'):
            raise ValueError('SYSLOG_PROTOCOL must be udp or tcp')
        if not re.fullmatch(r'[!-~]{1,48}', tag):
            raise ValueError('SYSLOG_TAG must contain 1 to 48 printable ASCII characters without spaces')
        return cls(host, port, protocol, tag, report_error, hostname=syslog_hostname())

    def __init__(self, host, port, protocol, tag, report_error, *, hostname):
        self.address = host, port
        self.tcp = protocol == 'tcp'
        self.tag = tag
        self.hostname = hostname
        self.report_error = report_error
        self.pending = queue.Queue(maxsize=256)
        self.stopping = threading.Event()
        self.worker = threading.Thread(target=self.forward, name='syslog', daemon=True)
        self.worker.start()

    def submit(self, line, timestamp, is_error):
        # JSON is ASCII escaped. Bound queue memory and leave room for the RFC 5424 header.
        if len(line) <= 65000:
            try:
                self.pending.put_nowait((line, timestamp, is_error))
            except queue.Full:
                pass

    def close(self):
        self.stopping.set()
        self.worker.join(timeout=2)

    def connect(self):
        if self.tcp:
            return socket.create_connection(self.address, timeout=1)
        last_error = OSError('No usable address for the syslog server')
        for family, kind, protocol, _, address in socket.getaddrinfo(*self.address, type=socket.SOCK_DGRAM):
            try:
                with socket.socket(family, kind, protocol) as sock:
                    sock.settimeout(1)
                    sock.connect(address)
                    return sock.dup()
            except OSError as exc:
                last_error = exc
        raise last_error

    def forward(self):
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

                priority = 131 if is_error else 134  # local0.error or local0.info
                message = f'<{priority}>1 {timestamp} {self.hostname} {self.tag} - - - {line}'.encode('ascii')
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
