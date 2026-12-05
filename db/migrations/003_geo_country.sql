-- =====================================================================
-- 003: country enrichment from the wp-statistics/geo City databases,
--      re-enrichment tracking, and `country` Routing Rules.
-- Idempotent; also upgrades databases created by 001/002.
-- =====================================================================

-- ISO-3166 alpha-2 country of the destination IP (Enricher Worker).
ALTER TABLE destination_routes ADD COLUMN IF NOT EXISTS country_code TEXT;
-- When the Enricher Worker last looked the row up; rows older than the newest
-- installed .mmdb file are re-enriched after a geoip-updater update.
ALTER TABLE destination_routes ADD COLUMN IF NOT EXISTS enriched_at TIMESTAMPTZ;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'destination_routes_country_code_chk') THEN
        ALTER TABLE destination_routes ADD CONSTRAINT destination_routes_country_code_chk
            CHECK (country_code IS NULL OR country_code ~ '^[A-Z]{2}$');
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS destination_routes_country_code_idx ON destination_routes (country_code);
CREATE INDEX IF NOT EXISTS destination_routes_enriched_at_idx
    ON destination_routes (enriched_at) WHERE status IN ('active', 'stale');

-- Allow match_type 'country'. Precedence (Route Exporter):
--   ip > domain > asn > org > category > country > default
ALTER TABLE routing_rules DROP CONSTRAINT IF EXISTS routing_rules_match_type_chk;
ALTER TABLE routing_rules ADD CONSTRAINT routing_rules_match_type_chk
    CHECK (match_type IN ('ip', 'domain', 'asn', 'org', 'category', 'country', 'default'));

-- Example country rule (disabled): send traffic to destinations in Germany via isp2.
INSERT INTO routing_rules (match_type, match_value, target_isp, priority, enabled) VALUES
    ('country', 'DE', 'isp2', 100, FALSE)
ON CONFLICT (match_type, lower(match_value)) DO NOTHING;
