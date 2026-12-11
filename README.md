# MSC Web Freshness Probe

**Public experiment:** https://probe.msc2000.eu/  
**Repository:** https://github.com/Matze-S/msc-web-freshness-probe\
**Current release:** V11 (`MSC-CHATGPT-WEB-FRESHNESS-20261211-V11`)\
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
| `/published.html` | Periodic published HTML snapshot | Changes on UTC hour boundary by default; `ETag` / `Last-Modified`; search-indexable |
| `/timestamp.json` | Live machine-readable probe | Fresh UTC and Unix timestamps, request UUID, process-local sequence; `noindex` |
| `/timestamp.txt` | Plain-text live probe | Fresh on each request; `noindex` |
| `/robots.txt` | Crawler policy | All user agents allowed, including GPTBot, OAI-SearchBot and Googlebot |
| `/sitemap.xml` | XML sitemap | Lists both pages. Only the snapshot entry has `lastmod`, set to the start of its current publication interval in UTC. |
| `/healthz` | Liveness endpoint | Simple `ok`; `noindex` |
| `/msc-logo.png` | MSC branding | Static image |
| `/mascot-v6.webp` | Small playful brain mascot in the footer | Static image |

Site styling is intentionally small and server-rendered, without JavaScript or third-party resources.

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

To upgrade from V10, pull the new code and rebuild the service. Keep your existing `.env` settings. If Syslog is enabled and you want its messages grouped with the Docker host's logs, add `SYSLOG_HOSTNAME` before running `up`.

```sh
cd msc-web-freshness-probe
git pull --ff-only
docker-compose up -d --build
```

Compose publishes port 8080, runs the process as a non-root user, uses a read-only container filesystem and rotates Docker JSON logs. The `unless-stopped` restart policy brings the container back when Docker starts after a reboot, unless the container was stopped manually.

### Configuration

Values are set in `compose.yaml`:

- `PORT=8080`: internal HTTP listen port.
- `PUBLIC_BASE_URL=https://probe.msc2000.eu`: canonical URL used in sitemap and links.
- `PUBLISH_INTERVAL_SECONDS=3600`: periodically published content interval (seconds).

The server is stateless: there is no database or persistent application state. Request counters reset when the Python process restarts.

### Optional Syslog forwarding

Copy `.env.example` to `.env` next to `compose.yaml`. The local file is ignored by Git and excluded from the Docker build context. Set `SYSLOG_HOST` to the receiver's DNS name or IP address and enable forwarding with `SYSLOG_ENABLED=true`. Compose reads the file when creating the container. Run `docker-compose up -d` after changing it. A reboot or container restart reuses the environment saved in the existing container.

| Setting | Default | Purpose |
| --- | --- | --- |
| `SYSLOG_ENABLED` | `false` | Enable forwarding with `true`. |
| `SYSLOG_HOST` | Empty | Receiver's DNS name or IP address. Required when enabled. |
| `SYSLOG_PORT` | `514` | Receiver port. |
| `SYSLOG_PROTOCOL` | `udp` | UDP or TCP. TCP uses octet-counted framing (RFC 6587). |
| `SYSLOG_TAG` | `msc-web-freshness-probe` | Syslog application name, up to 48 printable ASCII characters without spaces. |
| `SYSLOG_HOSTNAME` | Empty | Sender name in the RFC 5424 header. Accepts 1 to 255 printable ASCII characters without spaces. |

`SYSLOG_HOST` selects the receiver. Set `SYSLOG_HOSTNAME=your-docker-hostname` in `.env` to match the sender name used by the Docker host's system logs. If this value is empty or invalid, the application uses `socket.gethostname()`, which often returns the container ID. If that name is unavailable or invalid, the header uses the RFC 5424 NILVALUE (`-`).

An application worker forwards the same JSON events as RFC 5424 messages under the configured tag. Docker keeps its rotating `json-file` driver, so `docker-compose logs` remains available. The Docker Syslog driver can prevent startup when a TCP receiver is unreachable, even in non-blocking mode.

Forwarding is best effort over plain UDP or TCP. HTTP requests and stdout logging continue during an outage. Invalid settings and detected forwarding errors appear in local logs. The worker skips forwarding for five seconds after a transport error, then retries on a new event. A full queue or JSON record above 65,000 bytes also skips forwarding while leaving stdout intact. UDP has no delivery acknowledgement, so a missing receiver may go undetected.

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

Each origin request is logged as a JSON event including UTC receipt time, URL path, status, request ID, process-local sequence (when applicable), client address and User-Agent. The `http_host` field contains the received HTTP `Host` header, including a port when present. It is `null` if missing. Logging clips the value to 512 characters and replaces control characters. Forwarded-IP headers should only be trusted if set by a trusted proxy. For crawler attribution, compare source addresses with official provider-published ranges.

Startup, orderly shutdown and errors produce structured events with the release and build marker. TCP resets, aborted connections, broken pipes and socket timeouts produce a `connection_error` event with the peer address and error details. Unexpected handler failures produce a `handler_error` event and a Python traceback in the local container logs.

## Searching and indexing

The canonical public URL is https://probe.msc2000.eu/. Possible search terms include **MSC Web Freshness Probe**, **ChatGPT Web Retrieval Freshness Benchmark**, and **probe.msc2000.eu**. The sitemap is available at https://probe.msc2000.eu/sitemap.xml. Both homepage and `/published.html` are intended for indexing, although crawler activity and search index inclusion are not guaranteed and may occur at different times.

The robots policy explicitly allows all crawlers. It does not compel crawling or guarantee that ChatGPT can fetch the site live.

## Repository and authorship

The code originated in an interactive collaboration between the operator and ChatGPT. Public project hosting and operations remain under MSC's control. Proposed changes can be handled via Git commits and pull requests once a suitable GitHub write-capable integration is available; merely connecting a read-only GitHub source to ChatGPT does not grant commit permissions.

The MSC logo is provided by its owner. The playful brain mascot is original generated artwork; it is not the official OpenAI logo. No license for reusing the MSC brand assets is granted by their inclusion in this repository. A software license may be added explicitly by the repository owner if public reuse is desired.
