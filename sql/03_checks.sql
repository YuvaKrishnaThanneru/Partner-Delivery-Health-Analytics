-- Data checks on the event log. Each returns the number of violations.

-- check: every_delivery_has_events
SELECT COUNT(*) FROM {{ schema }}.deliveries d
WHERE NOT EXISTS (SELECT 1 FROM {{ schema }}.events e WHERE e.delivery_id = d.delivery_id);

-- check: no_orphan_events
SELECT COUNT(*) FROM {{ schema }}.events e
WHERE NOT EXISTS (SELECT 1 FROM {{ schema }}.deliveries d WHERE d.delivery_id = e.delivery_id);

-- check: issue_codes_are_known
SELECT COUNT(*) FROM {{ schema }}.events e
WHERE e.event_type IN ('INGEST_REJECTED', 'DEFECT_FOUND')
  AND NOT EXISTS (SELECT 1 FROM {{ schema }}.defect_catalog c WHERE c.code = e.code)
  AND NOT EXISTS (SELECT 1 FROM {{ schema }}.packaging_checks k WHERE k.code = e.code);

-- check: published_at_most_once
SELECT COUNT(*) FROM (
    SELECT delivery_id FROM {{ schema }}.events WHERE event_type = 'PUBLISHED'
    GROUP BY delivery_id HAVING COUNT(*) > 1) x;

-- check: nothing_after_as_of
SELECT COUNT(*) FROM {{ schema }}.events WHERE event_ts >= TIMESTAMP '{{ as_of }} 00:00:00';
