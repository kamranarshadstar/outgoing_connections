# Outbound Destination ISP-Routing

A vendor-neutral system that collects the internet destinations your hosts and
gateways talk to, and adds country, ASN and organisation data from local GeoIP
databases. It keeps those databases up to date on its own schedule, picks a
preferred ISP for each destination from **Routing Rules**, and exports plain
route lists that any firewall can use. A **Web UI** manages the rules and shows
why each destination goes where it does.

```
 Host Collectors / Edge Collectors
        │  POST /v1/events (destination_ip, domain?, timestamp)
        ▼
 ┌──────────────┐  XADD   ┌──────────────┐ XREADGROUP ┌─────────────────┐
 │ ingest-api   │────────▶│ broker       │───────────▶│ ingest-consumer │
 │ :8080 (only  │         │ Redis Streams│            └────────┬────────┘
 │ public port) │         └──────────────┘                     │ upsert
 └──────────────┘                                              ▼
 ┌───────────────┐  ./data/geoip  ┌─────────────────┐  ┌─────────────────┐
 │ geoip-updater │──── *.mmdb ───▶│ enricher-worker │─▶│ master-db       │
 │ wp-statistics │  (scheduled,   │ pending→active, │  │ master_db       │
 │ /geo + DB-IP  │   verified)    │ re-enrich       │  └──┬───────────▲──┘
 └───────▲───────┘                └─────────────────┘     │ NOTIFY    │ rules,
         │ "check now"                                    ▼           │ category
         │                                       ┌─────────────────┐  │
         │                                       │ route-exporter  │  │
         │                                       └────────┬────────┘  │
         │                ┌─────────────────┐             │           │
         └────────────────│ web-ui          │─────────────┼───────────┘
                          │ :8081 (LAN)     │             ▼
                          └─────────────────┘   ./exports/ routes.json · routes.csv
                                                           status.json · isp/<isp>.txt
```

| Term | Container | Responsibility |
|---|---|---|
| Host Collectors & Edge Collectors | `host-collector` (optional profile) / `collectors/collector.py` | Observe outbound connections, drop non-public IPs, send minimal events |
| Ingest Endpoint | `ingest-api` | Validate and normalise payloads, publish them to the broker |
| Message Broker | `broker` | Redis Streams buffer for bursts of collector events (AOF persisted) |
| Ingest Consumer | `ingest-consumer` | Batch idempotent upserts into `destination_routes` |
| Target Store | `master-db` | PostgreSQL `master_db`: `destination_routes`, `routing_rules` |
| GeoIP Updater | `geoip-updater` | Downloads the [wp-statistics/geo](https://github.com/wp-statistics/geo) City database and an ASN database on a schedule, verifies them, and swaps them into `./data/geoip` |
| Enricher Worker | `enricher-worker` | `pending` → `active`: country, ASN and org from local `.mmdb`, optional rate-limited external lookup. Re-enriches rows after a database update. **Never sets `category`** |
| Routing Rules | table `routing_rules` | `ip` / `domain` / `asn` / `org` / `category` / `country` / `default` → `target_isp` |
| Route Exporter | `route-exporter` | Marks expired rows `stale`, resolves rules, updates `target_isp`, writes the export files. Runs on its interval and within seconds of any rule change |
| Web UI | `web-ui` | Manage Routing Rules, search destinations, set categories, test rules, see health and GeoIP status, **Apply now** |

## Project layout

```
compose.yaml              # main stack
compose.debug.yaml        # optional: expose master-db/broker on 127.0.0.1
.env.example
config/geoip-sources.json # which .mmdb databases geoip-updater keeps current
db/migrations/            # applied in order by the db-migrate service
  001_schema.sql
  002_seed_rules.sql
  003_geo_country.sql     # country_code, enriched_at, `country` rules
  004_web_ui.sql          # rules.updated_at + NOTIFY triggers for instant export
services/                 # build context for all service images
  common/routing_common/  # shared: config, IP filtering, heartbeat, rule engine, GeoIP lookups
  ingest_api/             # FastAPI Ingest Endpoint
  ingest_consumer/
  geoip_updater/          # scheduled .mmdb downloader
  web_ui/                 # FastAPI + Jinja2 admin UI (templates/, static/)
  enricher_worker/
  route_exporter/
collectors/               # stdlib-only Host/Edge Collector + Dockerfile
data/geoip/               # bind mount: written by geoip-updater, read-only for the enricher
  wp-statistics/geo/
  asn/
exports/                  # bind mount for firewall route exports
tools/make_sample_mmdb.py # sample .mmdb files for an offline test
tests/                    # unit tests (rules, filters, parsing, updater)
```

## Container and security model

* Images are pinned (`postgres:17.2-alpine`, `redis:7.4.1-alpine`,
  `python:3.12.8-slim-bookworm`); none use `:latest`.
* Every service has `restart: unless-stopped`, a `healthcheck` and
  `depends_on` ordering (`condition: service_healthy` on the database and broker).
  * `master-db` uses `pg_isready`.
  * `broker` uses `redis-cli ping`.
  * `ingest-api` uses `GET /healthz`, which also checks that the broker is reachable.
  * The workers use a heartbeat file that their main loop touches. A worker
    whose loop stalls turns unhealthy.
* Networks:
  * `backend` is an `internal: true` bridge. `master-db`, `broker` and all
    workers sit on it, and it has no route to the internet.
  * `edge` is an ordinary bridge with internet access. Three services join it:
    * `ingest-api`, for the single published port
    * `enricher-worker`, for the optional external lookup
    * `geoip-updater`, which is **only** on `edge` and cannot reach the database or broker
    * `web-ui`, published on port **8081** on all interfaces by default
  * A tiny `control` volume lets the UI's "Check for updates now" button signal
    `geoip-updater` without either of them gaining any other access.
  * `master-db` and `broker` are never published unless you add `compose.debug.yaml`.
* The application images use multi-stage builds: dependencies are built into a
  virtualenv and only that virtualenv is copied into the runtime stage.
  Containers run as non-root UID 10001 with a read-only root filesystem,
  `cap_drop: ALL` and `no-new-privileges`.
* Persistent state lives in named volumes: `pgdata` (`master_db`) and
  `brokerdata` (Redis AOF).
* Configuration, the `.mmdb` files and the route exports are bind mounts.

## Step-by-step startup

### 1. Prerequisites
Docker Engine 24+ with the Compose v2 plugin (`docker compose version`).

### 2. Configure

```bash
cp .env.example .env
```

All secrets live in one block at the top of `.env`. Every other variable refers
to them with `${NAME}`, so each secret is set in exactly one place:

```dotenv
# ---- Secrets ----
AUTH_TOKEN=...          # collectors' bearer token
DB_PASSWORD=...
BROKER_PASSWORD=...
UI_ADMIN_PASSWORD=...   # Web UI login (min 8 chars)
UI_SESSION_KEY=...      # Web UI cookie signing key (min 32 chars)
MAXMIND_ID=             # optional
MAXMIND_KEY=            # optional

# ---- referenced below ----
POSTGRES_PASSWORD=${DB_PASSWORD}
REDIS_PASSWORD=${BROKER_PASSWORD}
INGEST_API_TOKEN=${AUTH_TOKEN}
MAXMIND_ACCOUNT_ID=${MAXMIND_ID}
MAXMIND_LICENSE_KEY=${MAXMIND_KEY}
UI_PASSWORD=${UI_ADMIN_PASSWORD}
UI_SESSION_SECRET=${UI_SESSION_KEY}
```

Generate all five secrets in one go:

```bash
sed -i -e "s/^AUTH_TOKEN=.*/AUTH_TOKEN=$(openssl rand -hex 24)/" -e "s/^DB_PASSWORD=.*/DB_PASSWORD=$(openssl rand -hex 24)/" -e "s/^BROKER_PASSWORD=.*/BROKER_PASSWORD=$(openssl rand -hex 24)/" -e "s/^UI_ADMIN_PASSWORD=.*/UI_ADMIN_PASSWORD=$(openssl rand -hex 16)/" -e "s/^UI_SESSION_KEY=.*/UI_SESSION_KEY=$(openssl rand -hex 32)/" .env
```

Your Web UI password is then:

```bash
grep ^UI_ADMIN_PASSWORD= .env
```

```bash
chmod 600 .env
```

Docker Compose expands `${NAME}` inside `.env`, and so does a shell
`set -a; . ./.env; set +a`, which the verification steps below use. Two
rules apply:

* A secret must be defined **above** the line that references it.
* Keep secret values to letters and digits (hex is ideal). A `$` inside a value
  would itself be read as a reference.

To check what Compose resolved, without printing the values:

```bash
docker compose config --format json | jq '.services["ingest-api"].environment.INGEST_API_TOKEN | length'
```

`.env` is in `.gitignore`. Never commit it.

### 3. GeoIP databases (automatic)

You don't need to download anything by hand. On startup, and then every
`GEOIP_UPDATE_INTERVAL_HOURS` (default 12, plus up to 15 minutes of random
jitter), `geoip-updater` checks each enabled source in
`config/geoip-sources.json`.

| Source (default) | Enabled | File | Gives | Upstream update cadence |
|---|---|---|---|---|
| `wp-statistics-geolite2-city`: npm `geolite2-city`, the wp-statistics/geo build of MaxMind GeoLite2-City | yes | `wp-statistics/geo/GeoLite2-City.mmdb` | `country_code` | twice a week |
| `dbip-asn-lite`: `download.db-ip.com/free/dbip-asn-lite-{year}-{month}.mmdb.gz` | yes | `asn/dbip-asn-lite.mmdb` | `asn`, `org_name` | monthly |
| `wp-statistics-dbip-city-lite`: npm `dbip-city-lite` (wp-statistics/geo) | no | `wp-statistics/geo/dbip-city-lite.mmdb` | `country_code` (CC BY alternative) | monthly |
| `ip-location-db-dbip-asn`: npm `@ip-location-db/dbip-asn-mmdb` | no | `asn/dbip-asn-npm.mmdb` | ASN mirror (last published June 2026) | irregular |
| `maxmind-geolite2-asn`: MaxMind download API | no | `asn/GeoLite2-ASN.mmdb` | `asn`, `org_name` | twice a week; needs `MAXMIND_ACCOUNT_ID` / `MAXMIND_LICENSE_KEY` |

The wp-statistics/geo databases contain **country and city data only, with no
ASN or organisation**. That is why an ASN source is enabled alongside them.
jsDelivr's `cdn.jsdelivr.net/npm/geolite2-city/...` URL serves the same npm
package that the updater fetches from the registry.

On each check, the updater does the following for every source:

1. **Detects a new version cheaply.**
   * For npm sources it compares the registry's `latest` version with the version it installed last time.
   * For URL sources it uses `ETag` / `If-Modified-Since`, and fills `{year}-{month}` with this month first, falling back to earlier months while the new file isn't published yet.
   * When nothing changed, nothing is downloaded.
2. **Verifies the download.** npm tarballs must match the registry's sha512
   `integrity` hash. Download size and unpacked size are capped.
3. **Validates the database.** The file must open as an MMDB, a probe lookup
   (`8.8.8.8`) must return the expected field (`country` or
   `autonomous_system_number`), and it must not be an older build than the
   current file. Downgrades are refused.
4. **Installs atomically.** It writes into the same directory, then renames
   over the old file. The Enricher Worker's open reader keeps its old mapping,
   so a half-written file is never visible.
5. **Records status** in `data/geoip/.geoip-state.json`: version or URL, build
   date, age, sha256 and the last error. If a source fails, the existing file
   is kept and the other sources still update.

The Enricher Worker notices changed files on its next loop, reloads them, and
**re-enriches every row that was enriched before the newest file arrived**.
This uses local lookups only and doesn't change row status. The Route Exporter
then re-resolves those rows on its next cycle. Until the first database exists,
new rows stay `pending` (`ENRICH_REQUIRE_DATABASES=true`).

To add or replace a source (another country database, an IPinfo file, a
mirror inside your network), edit `config/geoip-sources.json`. Each source
needs:

* `type`: `npm` (with `package` and optionally `member`) or `url`. A `url`
  source can point at `.mmdb`, `.mmdb.gz` or `.tar.gz`, and can set `auth_env`
  for basic auth.
* `dest`: a relative path ending in `.mmdb`.
* `expect_key`: the field the probe lookup must return.

Set `"npm_registry"` to use an internal npm mirror. The updater honours
`HTTPS_PROXY` / `NO_PROXY`.

Licences: GeoLite2 data is governed by MaxMind's GeoLite EULA (which
incorporates CC BY-SA 4.0). DB-IP Lite data is CC BY 4.0 and requires
attribution to db-ip.com. Check that these fit your use before enabling them.

**Offline or air-gapped hosts.** Disable the sources (`"enabled": false`) and
copy `.mmdb` files into `data/geoip/` yourself. The enricher loads any `*.mmdb`
under that directory. To test with a few prefixes only:

```bash
pip install mmdb-writer==0.2.7 netaddr==1.3.0
```

```bash
python tools/make_sample_mmdb.py ./data/geoip
```

### 4. Writable folders (automatic)

`geoip-updater` writes `./data/geoip` as `GEOIP_UID:GEOIP_GID`, and the Route
Exporter writes `./exports` as `EXPORT_UID:EXPORT_GID` (both `10001:10001` by
default). You don't need to prepare anything: the one-shot `init-dirs` service
creates both folders if needed and gives them to those IDs on every
`docker compose up`, then exits (`Exited (0)` is normal). It has no network and
only the capabilities needed to change ownership.

To keep the files owned by your own user instead, set the four variables in
`.env` to the output of `id -u` and `id -g`.

### 5. Start

```bash
docker compose up -d --build
```

```bash
docker compose ps
```

All eight long-running services should report `(healthy)` within about
30–60 s. The one-shot `db-migrate` service runs first and then exits with
`Exited (0)`; that is expected. It applies every `db/migrations/*.sql` file the
database hasn't seen yet and records it in `schema_migrations`, on a fresh
volume and on every later `docker compose up`. **Upgrading is therefore just
`git pull`, then `docker compose up -d --build`**: new migrations are applied
before the other services start. Seed rules are inserted only once, so rules
you delete or change stay that way.

The first GeoIP download (about 25 MB for the City database) finishes a few
seconds after `geoip-updater` starts. To watch it:

```bash
docker compose logs -f geoip-updater
```

To see what the migration step did:

```bash
docker compose logs db-migrate
```

### 6. Open the Web UI

Browse to **http://<docker-host>:8081** from any machine on your network
(or `http://127.0.0.1:8081` on the host itself) and sign in as
`UI_USERNAME` (default `admin`) with `UI_ADMIN_PASSWORD` from `.env`.

| Page | What you can do |
|---|---|
| **Dashboard** | See health (ingest, enricher backlog, exporter, GeoIP), routes per ISP with download links, the last export, and every GeoIP source's version, build date and errors. Use **Apply now** and **Check for updates now**. The GeoIP card shows the update's progress live: each source's step (checking, downloading with MB and %, verifying, installing) and the result (updated, up to date, or the error) |
| **Routing Rules** | Add, edit, enable or disable, and delete rules. Values are validated and normalised (`de` → `DE`, `AS15169` → `15169`, `*.Example.com.` → `example.com`), and duplicates are refused. Each rule shows how many routes it decided in the last export |
| **Destinations** | Search by IP, CIDR, domain, org, AS number, country or category, and filter by status or ISP. A row whose ISP changes with the current rules shows a `→ ispN` badge until the next export |
| **Destination detail** | See all metadata, a **"Why this ISP?"** trace across every precedence level, and set the destination's `category` |
| **Rule tester** | Enter any IP (plus optional domain, ASN, org, category, country) to see which ISP it would get and why. **Look up & test** fills empty fields from the stored row, or from the local GeoIP databases for an IP not seen yet. Nothing is saved |

Rule changes take effect **within seconds**. Database triggers send
`NOTIFY route_export` on any change to `routing_rules`, or to a destination's
category, whether it came from the UI or from `psql`. The Route Exporter
listens, waits about a second to group a burst of edits into one export, then
re-resolves and rewrites the files. **Apply now** sends the same notification
by hand.

**Pages update live.** The dashboard, Routing Rules, Destinations and a
destination's detail page check every 3 seconds whether routing changed (a new
export with different routes, or a rule added, edited or removed, also from
`psql` or another browser) and reload by themselves. Set a category on a
destination and its **Exported ISP** switches about 2–3 seconds later, without
refreshing. If you are typing in a form at that moment, a banner offers
**Refresh** instead, so nothing you entered is lost. A routine 60-second export
that changes nothing does not reload the page.

**Network access.** The UI listens on all interfaces (`UI_BIND=0.0.0.0`), so
anyone who can reach the host on port 8081 sees the login page. Use a strong
`UI_ADMIN_PASSWORD`, and limit the port to trusted subnets with the host
firewall. Traffic is plain HTTP, so on an untrusted network put the UI behind
an HTTPS reverse proxy (Caddy, nginx, Traefik) and set `UI_COOKIE_SECURE=true`.
To allow the Docker host only, set `UI_BIND=127.0.0.1` (then use an SSH tunnel:
`ssh -L 8081:127.0.0.1:8081 user@docker-host`).

UI security:

* Single admin account. The password is compared in constant time.
* After 5 failed logins from one address, that address is locked out for 5 minutes.
* The session cookie is signed, `HttpOnly` and `SameSite=Strict`, expires after
  `UI_SESSION_HOURS`, and is replaced on every login.
* Every form carries a CSRF token.
* Strict Content-Security-Policy: no inline scripts and no third-party assets.
  The page also cannot be framed.
* Export downloads are restricted to `routes.json`, `routes.csv`, `status.json`
  and `isp/*.txt`.
* The container runs non-root with a read-only filesystem. It mounts exports
  and GeoIP files read-only. It has **no Docker socket** and no access to the broker.

### 7. Run collectors

**Host Collector** on a Linux host. It needs only Python 3.9+ and no packages:

```bash
python3 collectors/collector.py --endpoint http://<ingest-host>:8080 --token "$INGEST_API_TOKEN" --source proc --interval 30
```

**Edge Collector** on a Linux router or gateway. It reads the conntrack table,
so it needs root or CAP_NET_ADMIN:

```bash
sudo python3 collectors/collector.py --endpoint http://<ingest-host>:8080 --token "$INGEST_API_TOKEN" --source conntrack
```

**BSD / pfSense / OPNsense / macOS** use netstat:

```bash
python3 collectors/collector.py --endpoint http://<ingest-host>:8080 --token "$INGEST_API_TOKEN" --source netstat
```

**Log or DNS pipelines** can pipe lines of the form `<ip> [domain]`, or JSON
lines, to stdin:

```bash
your-dns-log-parser | python3 collectors/collector.py --endpoint http://<ingest-host>:8080 --token "$INGEST_API_TOKEN" --source stdin
```

**Containerised Host Collector** for the Docker host itself (uses `network_mode: host`):

```bash
docker compose --profile collector up -d host-collector
```

Add `--dry-run --once` to any of these to print the filtered events without
sending them. Private, loopback, link-local, multicast, broadcast, CGNAT,
documentation and reserved ranges are dropped by the collector **and**
rejected again by the Ingest Endpoint.

## End-to-end verification

```bash
set -a; . ./.env; set +a
```

**1. Health.** Expect `{"status":"ok","broker":"ok"}`.

```bash
curl -s localhost:${INGEST_PORT:-8080}/healthz
```

**2. Authentication.** Expect `401`.

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST localhost:8080/v1/events -H 'Content-Type: application/json' -d '{"destination_ip":"8.8.8.8"}'
```

**3. Send events.** Expect `accepted: 4` and `rejected: 2` (10.0.0.1 and 255.255.255.255).

```bash
curl -s -X POST localhost:8080/v1/events \
  -H "Authorization: Bearer $INGEST_API_TOKEN" -H 'Content-Type: application/json' \
  -d '{"collector_id":"manual-test","events":[
        {"destination_ip":"8.8.8.8","domain":"dns.google"},
        {"destination_ip":"8.8.8.8"},
        {"destination_ip":"20.1.2.3","domain":"login.microsoft.com"},
        {"destination_ip":"9.9.9.9"},
        {"destination_ip":"10.0.0.1"},
        {"destination_ip":"255.255.255.255"}]}'
```

**4. GeoIP Updater.** Each enabled source should show `last_result` as
`updated` or `unchanged`, with a recent `build_epoch`.

```bash
ls -l data/geoip/wp-statistics/geo data/geoip/asn
```

```bash
jq 'map_values({last_result, version, age_days, last_error})' data/geoip/.geoip-state.json
```

To force an immediate check instead of waiting for the schedule:

```bash
docker compose run --rm geoip-updater --once
```

**5. Ingest Consumer → Target Store.** 8.8.8.8 should have `hit_count = 2`.

```bash
docker compose exec -T master-db psql -U "$POSTGRES_USER" -d master_db -c "SELECT destination_ip, domain, status, hit_count FROM destination_routes ORDER BY 1;"
```

**6. Enricher Worker.** After a few seconds, `status` should be `active`, with
`country_code` filled from the wp-statistics City database and `asn`/`org_name`
filled from the ASN database.

```bash
docker compose exec -T master-db psql -U "$POSTGRES_USER" -d master_db -c "SELECT destination_ip, country_code, asn, org_name, category, enriched_at, status FROM destination_routes ORDER BY 1;"
```

**7. Route Exporter.** After one `EXPORT_INTERVAL_SECONDS` cycle, check `target_isp`:

```bash
docker compose exec -T master-db psql -U "$POSTGRES_USER" -d master_db -c "SELECT destination_ip, org_name, target_isp FROM destination_routes WHERE status='active' ORDER BY 1;"
```

```bash
ls -l exports exports/isp
```

```bash
cat exports/isp/isp2.txt
```

```bash
jq '.isps, (.routes[] | {destination_ip, target_isp, match_type, match_value})' exports/routes.json
```

**8. Country rule.** Enable the seeded (disabled) `country DE → isp2` rule.
Any German destination without an ip, domain, asn, org or category match
moves to `isp2` with `match_type: "country"`.

```bash
docker compose exec -T master-db psql -U "$POSTGRES_USER" -d master_db -c "UPDATE routing_rules SET enabled = TRUE WHERE match_type = 'country' AND match_value = 'DE';"
```

**9. Rule precedence.** Pin an IP, which beats the org rule. 8.8.8.8 moves to
`isp3` with `match_type: "ip"`.

```bash
docker compose exec -T master-db psql -U "$POSTGRES_USER" -d master_db -c "INSERT INTO routing_rules (match_type, match_value, target_isp) VALUES ('ip','8.8.8.8','isp3');"
```

```bash
sleep "${EXPORT_INTERVAL_SECONDS:-60}"; grep -r 8.8.8.8 exports/isp/
```

**10. Broker buffering.** Stop the consumer, send events, and confirm they wait
in the stream. Then start the consumer and check that the stream drains to 0.

```bash
docker compose stop ingest-consumer
```

```bash
curl -s -X POST localhost:8080/v1/events -H "Authorization: Bearer $INGEST_API_TOKEN" -H 'Content-Type: application/json' -d '{"destination_ip":"1.1.1.1"}'
```

```bash
docker compose exec -T broker redis-cli XLEN routing:events
```

```bash
docker compose start ingest-consumer; sleep 5; docker compose exec -T broker redis-cli XLEN routing:events
```

**11. Logs.**

```bash
docker compose logs -f geoip-updater ingest-consumer enricher-worker route-exporter
```

**Unit tests** (no Docker needed):

```bash
pip install pytest httpx==0.28.1 maxminddb==2.6.2 redis==5.2.1 mmdb-writer==0.2.7 netaddr==1.3.0
```

```bash
python -m pytest -q tests
```

## Data model

`destination_routes` follows the requested schema, with three added nullable
columns:

| Column | Written by | Purpose |
|---|---|---|
| `category` | an operator, the future WebUI or an external classifier, **never** the Enricher Worker | input for `category` rules |
| `country_code` | Enricher Worker, from the wp-statistics/geo City database | ISO-3166 alpha-2 code, input for `country` rules |
| `enriched_at` | Enricher Worker | rows enriched before the newest `.mmdb` file are re-enriched automatically |

Example of setting a category:

```sql
UPDATE destination_routes SET category = 'streaming' WHERE domain LIKE '%.nflxvideo.net';
```

Status lifecycle:

* The Ingest Consumer inserts a new destination as `pending`.
* The Enricher Worker moves it to `active`.
* The Route Exporter marks it `stale` once `last_seen` is older than `ROUTE_TTL_HOURS`.
* A stale destination that is seen again becomes `active` again.

The Ingest Consumer's upsert does the following:

* inserts `pending` / `hit_count = 1`, or adds to `hit_count`
* sets `last_seen = GREATEST(...)` and `first_seen = LEAST(...)`
* keeps the newest non-null `domain`

Each broker batch is first aggregated per IP, sorted (so lock order is stable),
and written in one transaction. It is acknowledged on the broker only after the
commit, which gives at-least-once delivery. Messages left unacknowledged by a
crashed consumer are reclaimed with `XAUTOCLAIM`.

### Routing Rules and precedence

| match_type | match_value | Matches |
|---|---|---|
| `ip` | `203.0.113.7` or `198.51.100.0/24` (IPv4/IPv6) | address within the CIDR |
| `domain` | `example.com` | the domain and its sub-domains, matched on label boundaries |
| `asn` | `15169` or `AS15169` | `asn` |
| `org` | `Google` | case-insensitive substring of `org_name` |
| `category` | `streaming` | case-insensitive equality with `category` |
| `country` | `DE` (ISO-3166 alpha-2) | equality with `country_code` |
| `default` | `*` | everything: the default ISP |

How the Route Exporter picks a rule:

1. **Strict type precedence:** `ip` > `domain` > `asn` > `org` > `category` > `country` > `default`.
   Country is the broadest signal, so it sits just above the default. An
   operator-assigned category is more specific than where a server happens to
   be located.
2. Within one type, the lowest `priority` wins. Ties go to the most specific
   match (longest prefix, longest domain suffix, longest org string), then to
   the lowest `id`.
3. If no enabled `default` rule exists, `DEFAULT_ISP` from `.env` is used.

Only `enabled = TRUE` rules take part. `(match_type, lower(match_value))` is
unique, so the WebUI cannot create ambiguous duplicates.

The seed rules (`002_seed_rules.sql`, plus `003_geo_country.sql` for the
country example) are:

* `org` `Google` → `isp2`
* `asn` `13335` → `isp2`
* `domain` `microsoft.com` → `isp1`
* `category` `streaming` → `isp2`
* a disabled sample `ip` rule
* a disabled sample `country` `DE` → `isp2` rule
* `default` `*` → `isp1`

### Export files (`./exports`)

All files are written atomically (temporary file, then rename), so a firewall
never reads a half-written file. Only `active` rows are exported.

| File | Content |
|---|---|
| `routes.json` | `generated_at`, per-ISP counts, and every route with its metadata (including `country_code`) and the rule that matched it (`match_type`, `match_value`, `matched_rule_id`) |
| `routes.csv` | the same data as a flat table |
| `status.json` | summary of the last cycle (time, trigger, counts, routes per rule), used by the Web UI |
| `isp/<isp>.txt` | one prefix per line (`/32` or `/128`) with a `#` header. An ISP whose routes all disappear gets an empty list rather than a stale one |

Example uses of `isp/<isp>.txt`:

* Linux `ipset` / `nftables`:

  ```bash
  grep -v '^#' exports/isp/isp2.txt | sed 's/^/add element inet fw isp2_dst { /; s/$/ }/' | nft -f -
  ```

  Then mark traffic matching that set and route it with `ip rule fwmark`.
* pfSense / OPNsense: serve `./exports` over HTTP (or sync the files) and use a
  **URL Table (IPs)** alias in a gateway policy rule.
* MikroTik `/ip firewall address-list`, Fortinet / Palo Alto external dynamic
  lists, VyOS firewall groups, and so on.

## Optional external lookup fallback

`EXTERNAL_LOOKUP_ENABLED=true` turns on the fallback. It is queried **only** for
IPs the local databases cannot fully resolve:

* The default service is `ip-api.com`, configurable with `EXTERNAL_LOOKUP_URL`.
* Requests are rate-limited (`EXTERNAL_LOOKUP_RATE_PER_MIN`, default 40,
  below the free tier's 45/min) and honour the `X-Rl` / `X-Ttl` quota headers.
* Errors are retried with exponential backoff.
* An IP still unresolved after `ENRICH_MAX_ATTEMPTS` passes is activated without
  ASN or org data.

Check the provider's licence terms before enabling it. The ip-api.com free tier
is for non-commercial use only.

## Operations

| Task | Command |
|---|---|
| Expose db/broker on localhost for debugging | `docker compose -f compose.yaml -f compose.debug.yaml up -d` |
| psql shell | `docker compose exec master-db psql -U "$POSTGRES_USER" -d master_db` |
| Force a GeoIP update now | Web UI **Check for updates now**, or `docker compose run --rm geoip-updater --once` |
| Force an export now | Web UI **Apply now**, or `docker compose exec -T master-db psql -U "$POSTGRES_USER" -d master_db -c "NOTIFY route_export"` |
| Change the Web UI password | edit `UI_ADMIN_PASSWORD` in `.env`, then `docker compose up -d web-ui` |
| Change the GeoIP sources | edit `config/geoip-sources.json`, then `docker compose restart geoip-updater` |
| Scale consumers | `docker compose up -d --scale ingest-consumer=3` |
| Back up `master_db` | `docker compose exec -T master-db pg_dump -U "$POSTGRES_USER" -Fc master_db > master_db.dump` |
| Stop (keeps data) | `docker compose down` |
| Wipe all state | `docker compose down -v` |

Run a single `enricher-worker` replica. Extra replicas are safe (updates check
`status = 'pending'`) but can duplicate external lookups.
