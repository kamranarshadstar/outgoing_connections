-- =====================================================================
-- 004: Web UI support.
--   * routing_rules.updated_at (shown in the UI, maintained by trigger)
--   * NOTIFY route_export whenever Routing Rules or a destination's
--     category change, so the Route Exporter re-resolves and re-exports
--     within seconds instead of waiting for its next interval. This works
--     for changes from the Web UI and from psql alike.
-- Idempotent.
-- =====================================================================

ALTER TABLE routing_rules ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

CREATE OR REPLACE FUNCTION routing_rules_touch() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at := NOW();
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS routing_rules_touch_trg ON routing_rules;
CREATE TRIGGER routing_rules_touch_trg
    BEFORE UPDATE ON routing_rules
    FOR EACH ROW EXECUTE FUNCTION routing_rules_touch();

CREATE OR REPLACE FUNCTION notify_route_export() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('route_export', TG_TABLE_NAME);
    RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS routing_rules_notify_trg ON routing_rules;
CREATE TRIGGER routing_rules_notify_trg
    AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON routing_rules
    FOR EACH STATEMENT EXECUTE FUNCTION notify_route_export();

DROP TRIGGER IF EXISTS destination_routes_category_notify_trg ON destination_routes;
CREATE TRIGGER destination_routes_category_notify_trg
    AFTER UPDATE OF category ON destination_routes
    FOR EACH STATEMENT EXECUTE FUNCTION notify_route_export();
