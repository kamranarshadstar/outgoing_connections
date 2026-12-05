-- =====================================================================
-- Seed Routing Rules (idempotent). Adjust ISP names to match your
-- firewall's gateway / WAN names (isp1, isp2, ...).
-- =====================================================================
INSERT INTO routing_rules (match_type, match_value, target_isp, priority, enabled) VALUES
    -- Default ISP: used when no other rule matches.
    ('default',  '*',              'isp1', 1000, TRUE),
    -- Organisation match (case-insensitive substring of org_name).
    ('org',      'Google',         'isp2',  100, TRUE),
    -- ASN match: Cloudflare.
    ('asn',      '13335',          'isp2',  100, TRUE),
    -- Domain match (includes sub-domains).
    ('domain',   'microsoft.com',  'isp1',  100, TRUE),
    -- Category match (category is set by an operator / future WebUI).
    ('category', 'streaming',      'isp2',  100, TRUE),
    -- Example IP/CIDR pin, disabled by default.
    ('ip',       '203.0.113.0/24', 'isp1',  100, FALSE)
ON CONFLICT (match_type, lower(match_value)) DO NOTHING;
