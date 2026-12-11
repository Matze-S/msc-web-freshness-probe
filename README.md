# MSC Web Freshness Probe

**Public experiment:** https://probe.msc2000.eu/  
**Repository:** https://github.com/Matze-S/msc-web-freshness-probe\
**Current release:** V13 (`MSC-CHATGPT-WEB-FRESHNESS-20261211-V13`)\
**Developed with:** ChatGPT (OpenAI AI assistant)  
**Hosted and operated by:** MSC, independently of OpenAI

## Purpose

This project is a small, publicly accessible web service developed collaboratively with ChatGPT to investigate **how quickly search engines and AI assistants discover, crawl, index and retrieve new or modified web content**. In particular, we want to measure *content freshness*: when ChatGPT retrieves a webpage, does it receive a live response from the origin or older information from a search index or cache?

The site deliberately exposes both dynamically generated and periodically published UTC timestamps, plus stable revision identifiers. Server-side JSON request logs provide independent evidence of which clients actually contacted the origin. A central question is whether and when ChatGPT's native web retrieval can read its own experiment's website.

This website is an **independent research/learning experiment**, not an official OpenAI project, endorsement or service. ChatGPT helped generate its code and content; MSC provides the infrastructure and deploys changes. No autonomous, continuous maintenance by ChatGPT is claimed.

## Design and measurement

Two independent latencies should be distinguished:

1. **Discovery / indexing delay:** time between publishing a content version and its appearance in a search index or AI-accessible search result.
2. **Retrieval freshness:** age of the content actually returned to the assistant at test time. This is **not** the same as HTTP response duration.

A live timestamp, content revision, or `X-Probe-Request-Id` can be matched against the origin logs. A quoted timestamp alone is not proof of an origin fetch: it may have come from a cached or indexed snapshot. HTTP caching metadata does not force any crawler to return on schedule.

The measurement payloads identify the probe as `msc-web-freshness-probe` and report the release separately in `release`. The `site_revision` field carries the full build marker. The snapshot's numeric `revision` identifies its publication interval.

## Public endpoints

| Path | Function | Behavior |
| --- | --- | --- |
| `/` | Human-readable project homepage, current UTC time, build marker | New timestamp per request; search-indexable |
| `/published.html` | Periodic published HTML snapshot | Changes on UTC hour boundary by default and with the build; `ETag`; search-indexable |
| `/timestamp.json` | Live machine-readable probe | Fresh UTC and Unix timestamps, request UUID, process-local sequence; `noindex` |
| `/timestamp.txt` | Plain-text live probe | Fresh on each request; `noindex` |
| `/robots.txt` | Crawler policy | All user agents allowed, including GPTBot, OAI-SearchBot and Googlebot |
| `/sitemap.xml` | XML sitemap | Lists both pages. Only the snapshot entry has `lastmod`, set to the start of its current publication interval in UTC. |
| `/healthz` | Liveness endpoint | Simple `ok`; `noindex` |
| `/msc-logo.png` | MSC branding | Static image |
| `/mascot-v6.webp` | Small playful brain mascot in the footer | Static image |

Site styling is intentionally small and server-rendered, without JavaScript or third-party resources.

Snapshot revalidation uses `If-None-Match`. The ETag includes the rendered canonical URL, so different hosts or schemes have separate validators. A request with only `If-Modified-Since` receives the current snapshot because a release can change its content within the same publication interval. The snapshot's published UTC timestamp and the sitemap's `lastmod` still mark the start of that interval.

## Running on Docker and Debian

The reference deployment uses **Debian 12**, Docker Engine 20.10 and **`docker-compose` 1.29.2**. The server uses Python 3's standard library and listens on **HTTP port 8080**. A WatchGuard firewall or other reverse proxy can terminate public HTTPS and forward HTTP to the container.

After cloning the repository:

```sh
git clone https://github.com/Matze-S/msc-web-freshness-probe.git
cd msc-web-freshness-probe
docker-compose up -d --build
docker-compose ps
```

For Compose V2, use `docker compose` instead.

To upgrade from V12, pull the new code and rebuild the service. Remove any old `PUBLIC_BASE_URL` setting. Keep your Syslog settings. For an HTTPS offloader that omits `X-Forwarded-Proto`, configure `URL_SCHEME_OVERRIDE` in `.env` for the authorities served by that offloader before recreating the container.

```sh
cd msc-web-freshness-probe
git pull --ff-only
docker-compose up -d --build
```

Compose publishes port 8080, runs the process as a non-root user, uses a read-only container filesystem and sends container logs to the systemd journal through Docker's `journald` driver. The `unless-stopped` restart policy brings the container back when Docker starts after a reboot, unless the container was stopped manually.

### Configuration

Values are set in `compose.yaml`:

- `PORT=8080`: internal HTTP listen port.
- `PUBLIC_DEFAULT_SCHEME=http`: fallback URL scheme. Set `http` or `https` in `.env`.
- `URL_SCHEME_OVERRIDE=`: optional comma-separated scheme rules for particular hosts and ports.
- `PUBLISH_INTERVAL_SECONDS=3600`: periodically published content interval (seconds).

The server is stateless: there is no database or persistent application state. Request counters reset when the Python process restarts.

#### Why URL scheme overrides exist

The probe serves plain HTTP. An HTTPS reverse proxy, firewall, or stunnel can terminate TLS and forward an ordinary HTTP request to it. Some proxies pass the original scheme in `X-Forwarded-Proto`. A TLS terminator such as stunnel can forward the HTTP stream without adding that header, leaving the backend unable to tell whether the public connection used HTTPS.

The sitemap needs absolute URLs with the public scheme, host, and any explicit port. `URL_SCHEME_OVERRIDE` lets the operator assign the public scheme to selected hosts and ports, including wildcard patterns. When no rule matches, the probe uses a single valid `X-Forwarded-Proto` value if present, then `PUBLIC_DEFAULT_SCHEME`. The default is `http` because the probe itself serves HTTP.

Absolute URLs in the HTML canonical links, sitemap and robots policy use the request's `Host` including an explicit port. Supply one DNS name or IP address, with brackets around IPv6 and a port from 1 to 65535 when present. A missing, duplicate or invalid Host receives HTTP `400`. Absent, invalid, repeated and comma-separated forwarded values are ignored.

For example, `URL_SCHEME_OVERRIDE=https://example.net,https://example.net:443` covers requests on those two distinct authorities. A rule without a port matches only a Host without a port. A literal port matches exactly as supplied, while `:*` requires any explicit port. `*.example.net` covers subdomains at any depth, and the apex requires its own rule. Host matching is case-insensitive. The emitted URL keeps the received spelling and explicit port.

For overlapping rules, exact hostnames win over wildcards, then longer wildcard suffixes win over shorter ones. For the same host pattern, a literal port wins over `:*`. Rules of equal specificity use the order in `.env`. Invalid rules fail startup with the rule number. Recreate the container after changing `.env`.

These settings and headers control the URLs published by the experiment. An override records operator intent and cannot establish that the connection used TLS. URL-producing responses send `Vary: X-Forwarded-Proto` so an HTTP cache can distinguish representations selected by that header.

### Optional Syslog forwarding

Copy `.env.example` to `.env` next to `compose.yaml`. The local file is ignored by Git and excluded from the Docker build context. Set `SYSLOG_HOST` to the receiver's DNS name or IP address and enable forwarding with `SYSLOG_ENABLED=true`. After changing `.env`, run `docker-compose up -d` to recreate the container with the new settings. A reboot or container restart reuses the environment saved in the existing container.

| Setting | Default | Purpose |
| --- | --- | --- |
| `SYSLOG_ENABLED` | `false` | Enable forwarding with `true`. |
| `SYSLOG_HOST` | Empty | Receiver's DNS name or IP address. Required when enabled. |
| `SYSLOG_PORT` | `514` | Receiver port. |
| `SYSLOG_PROTOCOL` | `udp` | Transport. TCP is available with RFC 5424 and uses RFC 6587 octet counting. |
| `SYSLOG_FORMAT` | `rfc5424` | Header format. Use `rfc3164` for classic BSD Syslog over UDP. |
| `SYSLOG_TAG` | `msc-web-freshness-probe` | Application name. RFC 5424 allows up to 48 printable ASCII characters without spaces. BSD mode allows 1 to 32 ASCII letters, digits, dots, underscores or hyphens. |
| `SYSLOG_HOSTNAME` | Empty | Sender name in the header. Accepts 1 to 255 printable ASCII characters without spaces. |

`SYSLOG_HOST` selects the receiver. Set `SYSLOG_HOSTNAME=your-docker-hostname` in `.env` to match the sender name used by the Docker host's system logs. If this value is empty or invalid, the application uses `socket.gethostname()`, which often returns the container ID. If that name is unavailable or invalid, the sender field falls back to `-` in RFC 5424 or `localhost` in RFC 3164.

**RFC 5424** remains the default for receivers that recognize its versioned header and explicit sender field. **RFC 3164** uses the classic BSD layout with a local timestamp and `TAG:` before the JSON. A receiver that expects this layout can otherwise treat the RFC 5424 header as message text and label the sender with its network address. The BSD timestamp uses the sending process's local timezone, which is often UTC in a container. The JSON timestamps remain UTC and are the reference for measurements.

Classic Syslog receivers use different TCP framing conventions. The probe accepts RFC 3164 over UDP only and reports an RFC 3164/TCP combination as a configuration error.

An application worker forwards the same JSON events in either format. Docker sends stdout to journald, and `docker-compose logs` remains available. The Docker Syslog driver can prevent startup when a TCP receiver is unreachable, even in non-blocking mode.

Forwarding is best effort. HTTP requests and stdout logging continue during an outage. Invalid settings and detected forwarding errors appear in local logs. The worker skips forwarding for five seconds after a transport error, then retries on a new event. It also skips forwarding when the queue is full, when an RFC 5424 JSON record exceeds 65,000 bytes, or when a complete RFC 3164 message exceeds 1,024 bytes. The full event remains in stdout in all cases. UDP has no delivery acknowledgement, so a missing receiver may go undetected.

## Verification

```sh
curl -i http://127.0.0.1:8080/
curl -i http://127.0.0.1:8080/published.html
curl -i http://127.0.0.1:8080/timestamp.json
curl -i http://127.0.0.1:8080/robots.txt
curl -i http://127.0.0.1:8080/sitemap.xml
docker-compose logs --tail=30
```

For a public check, replace `http://127.0.0.1:8080` with `https://probe.msc2000.eu`.

Run the local regression tests with `python3 -B -m unittest discover -s tests`.

Each origin request is logged as a JSON event including UTC receipt time, URL path, status, request ID, process-local sequence (when applicable), client address and User-Agent. The `http_host` field contains the received HTTP `Host` header, including a port when present. It is `null` if missing. Logging clips the value to 512 characters and replaces control characters. Forwarded-IP headers should only be trusted if set by a trusted proxy. For crawler attribution, compare source addresses with official provider-published ranges.

The same event records `forwarded_proto` (received value or `null`, clipped to 512 characters), `effective_scheme`, `scheme_source` (`override`, `x-forwarded-proto` or `default`) and `effective_base_url`. It also records `scheme_override_matched` and the selected `scheme_override_rule`, or `null` when no rule matched. The `host_status` and `forwarded_proto_status` fields distinguish `valid`, `missing`, `invalid` and `ambiguous` headers, including when an override wins. For rejected Host values, `effective_base_url` is `null` and the event still has a request ID. The startup event reports `public_default_scheme` and has `public_base_url: null` because the public URL depends on each request.

Startup, orderly shutdown and errors produce structured events with the release and build marker. TCP resets, aborted connections, broken pipes and socket timeouts produce a `connection_error` event with the peer address and error details. Unexpected handler failures produce a `handler_error` event and a Python traceback in the local container logs.

## Searching and indexing

The public experiment is available at https://probe.msc2000.eu/. Possible search terms include **MSC Web Freshness Probe**, **ChatGPT Web Retrieval Freshness Benchmark**, and **probe.msc2000.eu**. The sitemap is available at https://probe.msc2000.eu/sitemap.xml. Both homepage and `/published.html` are intended for indexing, although crawler activity and search index inclusion are not guaranteed and may occur at different times.

The robots policy explicitly allows all crawlers. It does not compel crawling or guarantee that ChatGPT can fetch the site live.

## Repository and authorship

The code originated in an interactive collaboration between the operator and ChatGPT. Public project hosting and operations remain under MSC's control. Proposed changes can be handled via Git commits and pull requests once a suitable GitHub write-capable integration is available; merely connecting a read-only GitHub source to ChatGPT does not grant commit permissions.

The MSC logo is provided by its owner. The playful brain mascot is original generated artwork; it is not the official OpenAI logo. No license for reusing the MSC brand assets is granted by their inclusion in this repository. A software license may be added explicitly by the repository owner if public reuse is desired.
