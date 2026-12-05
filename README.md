# Outbound Destination ISP-Routing

A vendor-neutral system that collects the internet destinations your hosts and
gateways talk to, adds ASN and organisation data from local GeoIP databases,
picks a preferred ISP for each destination from **Routing Rules**, and exports
plain route lists that any firewall can use.

```
 Host Collectors / Edge Collectors
            │  POST /v1/events  (destination_ip, domain?, timestamp)
            ▼
 ┌──────────────────┐   XADD    ┌──────────────┐  XREADGROUP  ┌──────────────────┐
 │ ingest-api       │──────────▶│ broker       │─────────────▶│ ingest-consumer  │
 │ Ingest Endpoint  │           │ Message      │              │ Ingest Consumer  │
 │ (only exposed    │           │ Broker       │              └────────┬─────────┘
 │  port :8080)     │           │ Redis Streams│                       │ upsert
 └──────────────────┘           └──────────────┘                       ▼
                                                              ┌──────────────────┐
           ./data/geoip/*.mmdb ──ro──▶ enricher-worker ──────▶│ master-db        │
           (+ optional ip-api.com    Enricher Worker          │ Target Store     │
              fallback)              pending → active         │ (master_db)      │
                                                              └────────┬─────────┘
                                                                       │
                                     route-exporter ◀──────────────────┘
                                     Route Exporter: stale expiry, rule resolution
                                            │
                                            ▼
                                     ./exports/  routes.json · routes.csv · isp/<isp>.txt
```

| Term | Container | Responsibility |
|---|---|---|
| Host Collectors & Edge Collectors | `host-collector` (optional profile) / `collectors/collector.py` | Observe outbound connections, drop non-public IPs, send minimal events |
| Ingest Endpoint | `ingest-api` | Validate and normalise payloads, publish them to the broker |
| Message Broker | `broker` | Redis Streams buffer for bursts of collector events (AOF persisted) |
| Ingest Consumer | `ingest-consumer` | Batch idempotent upserts into `destination_routes` |
| Target Store | `master-db` | PostgreSQL `master_db`: `destination_routes`, `routing_rules` |
| Enricher Worker | `enricher-worker` | `pending` → `active`: ASN/org from local `.mmdb`, optional rate-limited external lookup. **Never sets `category`** |
| Routing Rules | table `routing_rules` | `ip` / `domain` / `asn` / `org` / `category` / `default` → `target_isp` |
| Route Exporter | `route-exporter` | Marks expired rows `stale`, resolves rules, updates `target_isp`, writes the export files |

## Project layout

```
compose.yaml              # main stack
compose.debug.yaml        # optional: expose master-db/broker on 127.0.0.1
.env.example
db/migrations/            # mounted into /docker-entrypoint-initdb.d
  001_schema.sql
  002_seed_rules.sql
services/                 # build context for all service images
  common/routing_common/  # shared helpers (config, IP filtering, heartbeat)
  ingest_api/             # FastAPI Ingest Endpoint
  ingest_consumer/
  enricher_worker/
  route_exporter/         # exporter.py + resolver.py (pure rule engine)
collectors/               # stdlib-only Host/Edge Collector + Dockerfile
data/geoip/               # bind mount (read-only) for *.mmdb
  wp-statistics/geo/
  asn/
exports/                  # bind mount for firewall route exports
tools/make_sample_mmdb.py # sample .mmdb files for a licence-free test
tests/                    # unit tests (rule precedence, filters, parsing)
```

## Container and security model

* Images are pinned (`postgres:17.2-alpine`, `redis:7.4.1-alpine`,
  `python:3.12.8-slim-bookworm`); none use `:latest`.
* Every service has `restart: unless-stopped`, a `healthcheck` and
  `depends_on: condition: service_healthy`.
  * `master-db` uses `pg_isready`.
  * `broker` uses `redis-cli ping`.
  * `ingest-api` uses `GET /healthz`, which also checks that the broker is reachable.
  * The workers use a heartbeat file that their main loop touches. A worker
    whose loop stalls turns unhealthy.
* Networks:
  * `backend` is an `internal: true` bridge. `master-db`, `broker` and all
    workers sit on it, and it has no route to the internet.
  * `edge` is an ordinary bridge. Only `ingest-api` (the single published
    port) and `enricher-worker` (outbound access for the optional external
    lookup) join it.
  * `master-db` and `broker` are never published unless you add `compose.debug.yaml`.
* The application images use multi-stage builds: dependencies are built into a
  virtualenv and only that virtualenv is copied into the runtime stage.
  Containers run as non-root UID 10001 with a read-only root filesystem,
  `cap_drop: ALL` and `no-new-privileges`.
* Persistent state lives in named volumes: `pgdata` (`master_db`) and
  `brokerdata` (Redis AOF).
* Configuration, the `.mmdb` files (read-only) and the route exports are bind mounts.

## Step-by-step startup

### 1. Prerequisites
Docker Engine 24+ with the Compose v2 plugin (`docker compose version`).

### 2. Configure

```bash
cp .env.example .env
```

Edit `.env` and replace `POSTGRES_PASSWORD`, `REDIS_PASSWORD` and
`INGEST_API_TOKEN`. You can generate a strong value with `openssl rand -hex 24`.

### 3. Place the `.mmdb` databases

The Enricher Worker recursively loads **every** `*.mmdb` under `./data/geoip`
(mounted read-only at `/data/geoip`). It reloads them automatically when a file
changes, so `geoipupdate` cron jobs need no container restart. ASN/ISP-type
databases are consulted first.

```
data/geoip/
├── wp-statistics/geo/GeoLite2-City.mmdb   # e.g. the WP Statistics geo database
└── asn/GeoLite2-ASN.mmdb                  # REQUIRED for asn/org
```

Supported layouts:

* MaxMind GeoLite2/GeoIP2 **ASN**, **ISP**, and **Enterprise** (`traits`)
* DB-IP **ip-to-asn-lite** (`.mmdb`)
* IPinfo **lite** / **asn** / **country_asn**

A City/Country database by itself carries no ASN or organisation data, so you
also need one of the ASN sources above. Rows that no database resolves still
become `active`: they route by `ip`, `domain` or `category` rules, or by the
default ISP.

```bash
mkdir -p data/geoip/asn data/geoip/wp-statistics/geo
cp /path/to/GeoLite2-ASN.mmdb  data/geoip/asn/
cp /path/to/wp-content/uploads/wp-statistics/GeoLite2-City.mmdb data/geoip/wp-statistics/geo/   # optional
```

To test without a licence, generate tiny sample databases instead. They cover
Google, Cloudflare and Microsoft prefixes only.

```bash
pip install mmdb-writer==0.2.7 netaddr==1.3.0
```

```bash
python tools/make_sample_mmdb.py ./data/geoip
```

### 4. Prepare the export directory

The Route Exporter runs as `EXPORT_UID:EXPORT_GID` (default `10001:10001`) and
must be able to write `./exports`. Either give the directory to UID 10001:

```bash
sudo chown 10001:10001 exports
```

Or keep the files owned by you by setting `EXPORT_UID` and `EXPORT_GID` in
`.env` to the output of `id -u` and `id -g`.

### 5. Start

```bash
docker compose up -d --build
```

```bash
docker compose ps
```

All six services should report `(healthy)` within about 30–60 s. The schema and
seed rules are applied automatically the first time `pgdata` is initialised.

To re-apply the migrations to an existing volume (they are idempotent), run:

```bash
docker compose exec -T master-db sh -c 'for f in /docker-entrypoint-initdb.d/*.sql; do psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f "$f"; done'
```

### 6. Run collectors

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

**4. Ingest Consumer → Target Store.** 8.8.8.8 should have `hit_count = 2`.

```bash
docker compose exec -T master-db psql -U "$POSTGRES_USER" -d master_db -c "SELECT destination_ip, domain, status, hit_count FROM destination_routes ORDER BY 1;"
```

**5. Enricher Worker.** After a few seconds, `status` should be `active` and
`asn`/`org_name` filled where a `.mmdb` file knows the IP.

```bash
docker compose exec -T master-db psql -U "$POSTGRES_USER" -d master_db -c "SELECT destination_ip, asn, org_name, category, status FROM destination_routes ORDER BY 1;"
```

**6. Route Exporter.** After one `EXPORT_INTERVAL_SECONDS` cycle, check `target_isp`:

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

**7. Rule precedence.** Pin an IP, which beats the org rule. 8.8.8.8 moves to
`isp3` with `match_type: "ip"`.

```bash
docker compose exec -T master-db psql -U "$POSTGRES_USER" -d master_db -c "INSERT INTO routing_rules (match_type, match_value, target_isp) VALUES ('ip','8.8.8.8','isp3');"
```

```bash
sleep "${EXPORT_INTERVAL_SECONDS:-60}"; grep -r 8.8.8.8 exports/isp/
```

**8. Broker buffering.** Stop the consumer, send events, and confirm they wait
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

**9. Logs.**

```bash
docker compose logs -f ingest-consumer enricher-worker route-exporter
```

**Unit tests** (no Docker needed):

```bash
pip install pytest httpx==0.28.1 maxminddb==2.6.2 redis==5.2.1
```

```bash
python -m pytest -q tests
```

## Data model

`destination_routes` follows the requested schema. It adds one nullable column,
`category`. A `category` rule needs a value to match against, and the Enricher
Worker must never assign one, so the column is filled by an operator, the future
WebUI or an external classifier:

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
| `default` | `*` | everything: the default ISP |

How the Route Exporter picks a rule:

1. **Strict type precedence:** `ip` > `domain` > `asn` > `org` > `category` > `default`.
2. Within one type, the lowest `priority` wins. Ties go to the most specific
   match (longest prefix, longest domain suffix, longest org string), then to
   the lowest `id`.
3. If no enabled `default` rule exists, `DEFAULT_ISP` from `.env` is used.

Only `enabled = TRUE` rules take part. `(match_type, lower(match_value))` is
unique, so the WebUI cannot create ambiguous duplicates.

The seed rules (`002_seed_rules.sql`) are:

* `org` `Google` → `isp2`
* `asn` `13335` → `isp2`
* `domain` `microsoft.com` → `isp1`
* `category` `streaming` → `isp2`
* a disabled sample `ip` rule
* `default` `*` → `isp1`

### Export files (`./exports`)

All files are written atomically (temporary file, then rename), so a firewall
never reads a half-written file. Only `active` rows are exported.

| File | Content |
|---|---|
| `routes.json` | `generated_at`, per-ISP counts, and every route with the rule that matched it (`match_type`, `match_value`, `matched_rule_id`) |
| `routes.csv` | the same data as a flat table |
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
| Scale consumers | `docker compose up -d --scale ingest-consumer=3` |
| Back up `master_db` | `docker compose exec -T master-db pg_dump -U "$POSTGRES_USER" -Fc master_db > master_db.dump` |
| Stop (keeps data) | `docker compose down` |
| Wipe all state | `docker compose down -v` |

Run a single `enricher-worker` replica. Extra replicas are safe (updates check
`status = 'pending'`) but can duplicate external lookups.
