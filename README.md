# MSC Web Freshness Probe

**Public experiment:** https://probe.msc2000.eu/  
**Current release:** V9 (`MSC-CHATGPT-WEB-FRESHNESS-20261210-V9`)\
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

Site styling is intentionally small and server-rendered, without JavaScript or third-party resources. The current visible revision marker is `MSC-CHATGPT-WEB-FRESHNESS-20261210-V9`.

## Running on Docker / Debian i386

The reference deployment is a **Debian 12 i386** virtual machine using Docker Engine 20.10 and legacy **`docker-compose` 1.29.2**. The lightweight server uses Python's standard library and listens on **HTTP port 8080**. The public HTTPS connection is terminated by the operator's reverse proxy / WatchGuard, which routes requests to the container.

After cloning the repository:

```sh
git clone https://github.com/Matze-S/msc-web-freshness-probe.git
cd msc-web-freshness-probe
docker-compose up -d --build
docker-compose ps
```

For Compose V2, use `docker compose` instead.

To update after a new commit:

```sh
cd msc-web-freshness-probe
git pull --ff-only
docker-compose up -d --build
```

The Compose configuration publishes port 8080, runs the process as a non-root user, uses a read-only container filesystem and rotates Docker JSON logs. For internet use, configure DNS, TLS offloading and firewall/routing on your own infrastructure.

### Configuration

Values are set in `compose.yaml`:

- `PORT=8080`: internal HTTP listen port.
- `PUBLIC_BASE_URL=https://probe.msc2000.eu`: canonical URL used in sitemap and links.
- `PUBLISH_INTERVAL_SECONDS=3600`: periodically published content interval (seconds).

The server is stateless: there is no database or persistent application state. Request counters reset when the Python process restarts.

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

Each origin request is logged as a JSON event including UTC receipt time, URL path, status, request ID, process-local sequence (when applicable), client address and User-Agent. For accurate attribution of crawlers, compare source addresses with official provider-published ranges; the User-Agent field alone can be spoofed. Forwarded-IP headers should only be trusted if set by a trusted proxy.

## Searching and indexing

The canonical public URL is https://probe.msc2000.eu/. Possible search terms include **MSC Web Freshness Probe**, **ChatGPT Web Retrieval Freshness Benchmark**, and **probe.msc2000.eu**. The sitemap is available at https://probe.msc2000.eu/sitemap.xml. Both homepage and `/published.html` are intended for indexing, although crawler activity and search index inclusion are not guaranteed and may occur at different times.

The robots policy explicitly allows all crawlers. It does not compel crawling or guarantee that ChatGPT can fetch the site live.

## Repository and authorship

The code originated in an interactive collaboration between the operator and ChatGPT. Public project hosting and operations remain under MSC's control. Proposed changes can be handled via Git commits and pull requests once a suitable GitHub write-capable integration is available; merely connecting a read-only GitHub source to ChatGPT does not grant commit permissions.

The MSC logo is provided by its owner. The playful brain mascot is original generated artwork; it is not the official OpenAI logo. No license for reusing the MSC brand assets is granted by their inclusion in this repository. A software license may be added explicitly by the repository owner if public reuse is desired.
