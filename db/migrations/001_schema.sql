-- =====================================================================
-- master_db :: Target Store schema
-- Idempotent: safe to re-run (psql -f) on an existing database.
-- Runs automatically on first start via /docker-entrypoint-initdb.d.
-- =====================================================================

-- ---------------------------------------------------------------------
-- destination_routes: one row per public destination IP observed by the
-- Host Collectors / Edge Collectors.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS destination_routes (
    id             BIGSERIAL    PRIMARY KEY,
    destination_ip INET         UNIQUE NOT NULL,
    domain         TEXT,
    asn            INTEGER,
    org_name       TEXT,
    -- Operator / future WebUI / external classifier owned. NEVER written by
    -- the Enricher Worker. Consumed by `category` Routing Rules.
    category       TEXT,
    target_isp     TEXT,
    status         TEXT         NOT NULL DEFAULT 'pending',
    hit_count      BIGINT       NOT NULL DEFAULT 1,
    first_seen     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    last_seen      TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    CONSTRAINT destination_routes_status_chk
        CHECK (status IN ('pending', 'active', 'stale')),
    CONSTRAINT destination_routes_hit_count_chk
        CHECK (hit_count >= 1)
);

CREATE INDEX IF NOT EXISTS destination_routes_status_idx    ON destination_routes (status);
CREATE INDEX IF NOT EXISTS destination_routes_last_seen_idx ON destination_routes (last_seen);
CREATE INDEX IF NOT EXISTS destination_routes_asn_idx       ON destination_routes (asn);
CREATE INDEX IF NOT EXISTS destination_routes_org_name_idx  ON destination_routes (org_name);
CREATE INDEX IF NOT EXISTS destination_routes_domain_idx    ON destination_routes (domain);
CREATE INDEX IF NOT EXISTS destination_routes_category_idx  ON destination_routes (category);

-- ---------------------------------------------------------------------
-- routing_rules: Routing Rules (prepared for a future WebUI).
--
-- Resolution (Route Exporter):
--   1. match_type precedence: ip > domain > asn > org > category > default
--   2. within a match_type: lowest `priority` value wins, then the most
--      specific match (longest CIDR prefix / longest domain suffix),
--      then lowest id.
--
-- match_value semantics:
--   ip       : single address or CIDR (e.g. 203.0.113.7, 198.51.100.0/24)
--   domain   : exact domain, also matches its sub-domains (example.com
--              matches api.example.com)
--   asn      : AS number, with or without "AS" prefix (15169 / AS15169)
--   org      : case-insensitive substring of org_name ("Google")
--   category : exact (case-insensitive) value of destination_routes.category
--   default  : match_value '*'; the ISP used when nothing else matches
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS routing_rules (
    id          BIGSERIAL    PRIMARY KEY,
    match_type  TEXT         NOT NULL,
    match_value TEXT         NOT NULL,
    target_isp  TEXT         NOT NULL,
    priority    INTEGER      NOT NULL DEFAULT 100,
    enabled     BOOLEAN      NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    CONSTRAINT routing_rules_match_type_chk
        CHECK (match_type IN ('ip', 'domain', 'asn', 'org', 'category', 'default')),  -- 003 adds 'country'
    CONSTRAINT routing_rules_match_value_chk
        CHECK (length(btrim(match_value)) > 0),
    CONSTRAINT routing_rules_target_isp_chk
        CHECK (length(btrim(target_isp)) > 0)
);

-- One rule per (match_type, match_value): avoids ambiguous duplicates
-- and makes seeding idempotent.
CREATE UNIQUE INDEX IF NOT EXISTS routing_rules_match_uidx
    ON routing_rules (match_type, lower(match_value));
CREATE INDEX IF NOT EXISTS routing_rules_enabled_idx
    ON routing_rules (enabled, match_type, priority);
