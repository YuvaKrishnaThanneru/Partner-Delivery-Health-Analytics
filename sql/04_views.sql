{% from '_macros.sql' import hours %}
-- Reporting layer. Every view runs on Redshift (QuickSight) and DuckDB (local).

-- One row per title delivery: timing, rework and outcome.
CREATE OR REPLACE VIEW {{ schema }}.v_delivery_facts AS
WITH f AS (
    SELECT delivery_id, MIN(event_ts) AS first_submit_ts
    FROM {{ schema }}.events WHERE event_type = 'SUBMITTED' GROUP BY delivery_id
), pub AS (
    SELECT delivery_id, MIN(event_ts) AS published_ts
    FROM {{ schema }}.events WHERE event_type = 'PUBLISHED' GROUP BY delivery_id
), iss AS (
    SELECT delivery_id,
           SUM(CASE WHEN event_type IN ('INGEST_REJECTED', 'DEFECT_FOUND') THEN 1 ELSE 0 END) AS issues,
           SUM(CASE WHEN event_type = 'INGEST_REJECTED' THEN 1 ELSE 0 END) AS ingest_rejections,
           SUM(CASE WHEN event_type = 'DEFECT_FOUND' AND severity = 'Critical' THEN 1 ELSE 0 END) AS critical_defects,
           SUM(CASE WHEN event_type = 'REDELIVERY_REQUESTED' THEN 1 ELSE 0 END) AS redeliveries_requested,
           SUM(CASE WHEN event_type = 'PV_REMEDIATED' THEN 1 ELSE 0 END) AS fixed_by_prime_video
    FROM {{ schema }}.events GROUP BY delivery_id
)
SELECT d.delivery_id, d.partner_id, p.partner_type, d.work_type, d.territory, d.offer_type,
       d.alt_audio_locales, d.subtitle_locales, d.launch_date,
       f.first_submit_ts, pub.published_ts,
       d.launch_date - CAST(f.first_submit_ts AS DATE) AS lead_days,
       {{ hours('f.first_submit_ts', 'pub.published_ts') }} AS cycle_hours,
       iss.issues, iss.ingest_rejections, iss.critical_defects, iss.redeliveries_requested, iss.fixed_by_prime_video,
       CASE WHEN iss.issues = 0 THEN 1 ELSE 0 END AS first_pass_accepted,
       CASE WHEN pub.published_ts IS NOT NULL THEN 'Published'
            WHEN d.launch_date < DATE '{{ as_of }}' THEN 'Missed launch'
            ELSE 'In flight' END AS status,
       CASE WHEN pub.published_ts IS NOT NULL AND pub.published_ts <= CAST(d.launch_date AS TIMESTAMP) THEN 1
            WHEN pub.published_ts IS NOT NULL OR d.launch_date < DATE '{{ as_of }}' THEN 0
       END AS on_time                       -- NULL while still in flight
FROM {{ schema }}.deliveries d
JOIN {{ schema }}.partners p ON p.partner_id = d.partner_id
JOIN f   ON f.delivery_id = d.delivery_id
JOIN iss ON iss.delivery_id = d.delivery_id
LEFT JOIN pub ON pub.delivery_id = d.delivery_id;

-- Time between consecutive events of one component, labelled with the workflow stage it represents.
CREATE OR REPLACE VIEW {{ schema }}.v_stage_intervals AS
WITH ordered AS (
    SELECT e.*,
           LEAD(event_type) OVER (PARTITION BY delivery_id, component_id ORDER BY event_ts, event_id) AS next_type,
           LEAD(event_ts)   OVER (PARTITION BY delivery_id, component_id ORDER BY event_ts, event_id) AS next_ts
    FROM {{ schema }}.events e
    WHERE component <> 'title'
)
SELECT delivery_id, partner_id, component, component_id, attempt, code, severity,
       CASE WHEN event_type = 'SUBMITTED' AND next_type IN ('INGEST_PASSED', 'INGEST_REJECTED') THEN 'Ingest validation'
            WHEN event_type IN ('INGEST_PASSED', 'SUBMITTED') AND next_type IN ('QC_PASSED', 'DEFECT_FOUND') THEN 'Quality check queue'
            WHEN event_type = 'REDELIVERY_REQUESTED' AND next_type = 'SUBMITTED' THEN 'Waiting on partner redelivery'
            WHEN event_type = 'DEFECT_FOUND' AND next_type = 'PV_REMEDIATED' THEN 'Prime Video fix'
       END AS stage,
       event_ts AS start_ts, next_ts AS end_ts,
       {{ hours('event_ts', 'next_ts') }} AS hours
FROM ordered
WHERE next_ts IS NOT NULL;

-- When each component stopped blocking the title (passed QC, was fixed, or had only a non-blocking defect).
CREATE OR REPLACE VIEW {{ schema }}.v_component_clearance AS
SELECT delivery_id, component, component_id,
       MIN(CASE WHEN event_type = 'SUBMITTED' THEN event_ts END) AS first_submit_ts,
       MIN(CASE WHEN event_type IN ('QC_PASSED', 'PV_REMEDIATED')
                  OR (event_type = 'DEFECT_FOUND' AND severity <> 'Critical') THEN event_ts END) AS clear_ts
FROM {{ schema }}.events
WHERE component <> 'title'
GROUP BY delivery_id, component, component_id;

-- The critical path of each title: the last component to clear.
CREATE OR REPLACE VIEW {{ schema }}.v_critical_component AS
WITH ranked AS (
    SELECT c.*, ROW_NUMBER() OVER (PARTITION BY delivery_id ORDER BY clear_ts DESC, component_id) AS rn
    FROM {{ schema }}.v_component_clearance c
    WHERE clear_ts IS NOT NULL
)
SELECT delivery_id, component, component_id, first_submit_ts, clear_ts FROM ranked WHERE rn = 1;

-- Where each published title's cycle time went, along its critical path.
CREATE OR REPLACE VIEW {{ schema }}.v_critical_path_stages AS
WITH cp AS (
    SELECT * FROM {{ schema }}.v_critical_component
), facts AS (
    SELECT * FROM {{ schema }}.v_delivery_facts WHERE status = 'Published'
)
SELECT f.delivery_id, f.on_time, cp.component AS critical_component,
       'Waiting for partner to send component' AS stage,
       {{ hours('f.first_submit_ts', 'cp.first_submit_ts') }} AS hours
FROM facts f JOIN cp ON cp.delivery_id = f.delivery_id
UNION ALL
SELECT f.delivery_id, f.on_time, cp.component, i.stage, SUM(i.hours)
FROM facts f
JOIN cp ON cp.delivery_id = f.delivery_id
JOIN {{ schema }}.v_stage_intervals i
  ON i.delivery_id = cp.delivery_id AND i.component_id = cp.component_id
 AND i.end_ts <= cp.clear_ts AND i.stage IS NOT NULL
GROUP BY f.delivery_id, f.on_time, cp.component, i.stage
UNION ALL
SELECT f.delivery_id, f.on_time, cp.component, 'Publishing',
       {{ hours('cp.clear_ts', 'f.published_ts') }}
FROM facts f JOIN cp ON cp.delivery_id = f.delivery_id;

-- Bottlenecks: share of critical-path hours by stage, for on-time vs late titles.
CREATE OR REPLACE VIEW {{ schema }}.v_bottleneck_summary AS
WITH s AS (
    SELECT CASE WHEN on_time = 1 THEN 'On time' ELSE 'Late' END AS outcome, stage,
           SUM(hours) AS total_hours, COUNT(DISTINCT delivery_id) AS titles
    FROM {{ schema }}.v_critical_path_stages
    GROUP BY 1, 2
), t AS (
    SELECT outcome, SUM(total_hours) AS outcome_hours FROM s GROUP BY outcome
), n AS (
    SELECT CASE WHEN on_time = 1 THEN 'On time' ELSE 'Late' END AS outcome, COUNT(*) AS outcome_titles
    FROM {{ schema }}.v_delivery_facts WHERE status = 'Published' GROUP BY 1
)
SELECT s.outcome, s.stage,
       ROUND(100.0 * s.total_hours / t.outcome_hours, 1) AS pct_of_cycle_time,
       ROUND(s.total_hours / n.outcome_titles, 1)          AS avg_hours_per_title,
       s.titles                                              AS titles_with_stage
FROM s JOIN t ON t.outcome = s.outcome JOIN n ON n.outcome = s.outcome;

-- Every issue code: how often, how many titles, and how much partner-redelivery wait it caused.
CREATE OR REPLACE VIEW {{ schema }}.v_issue_pareto AS
WITH ref AS (
    SELECT code, category, name, severity FROM {{ schema }}.defect_catalog
    UNION ALL
    SELECT code, 'Packaging', name, 'Critical' FROM {{ schema }}.packaging_checks
), occ AS (
    SELECT code, COUNT(*) AS occurrences, COUNT(DISTINCT delivery_id) AS titles_affected
    FROM {{ schema }}.events
    WHERE event_type IN ('INGEST_REJECTED', 'DEFECT_FOUND')
    GROUP BY code
), wait AS (
    SELECT code, SUM(hours) AS redelivery_wait_hours
    FROM {{ schema }}.v_stage_intervals
    WHERE stage = 'Waiting on partner redelivery'
    GROUP BY code
), late_wait AS (
    -- partner-redelivery wait that sat on the critical path of a title that launched late
    SELECT i.code, SUM(i.hours) AS late_launch_wait_hours, COUNT(DISTINCT i.delivery_id) AS late_titles
    FROM {{ schema }}.v_stage_intervals i
    JOIN {{ schema }}.v_critical_component cp
      ON cp.delivery_id = i.delivery_id AND cp.component_id = i.component_id AND i.end_ts <= cp.clear_ts
    JOIN {{ schema }}.v_delivery_facts f ON f.delivery_id = i.delivery_id AND f.on_time = 0
    WHERE i.stage = 'Waiting on partner redelivery'
    GROUP BY i.code
)
SELECT r.code, r.category, r.name, r.severity,
       CASE WHEN r.category = 'Packaging' THEN 'Ingest rejection'
            WHEN r.severity = 'Critical' THEN 'Blocks publishing' ELSE 'Redelivery, not blocking' END AS impact,
       o.occurrences, o.titles_affected,
       ROUND(COALESCE(w.redelivery_wait_hours, 0), 1) AS redelivery_wait_hours,
       ROUND(100.0 * COALESCE(w.redelivery_wait_hours, 0)
             / (SELECT SUM(redelivery_wait_hours) FROM wait), 1) AS pct_of_all_redelivery_wait,
       COALESCE(l.late_titles, 0) AS late_titles_delayed,
       ROUND(COALESCE(l.late_launch_wait_hours, 0), 1) AS late_launch_wait_hours,
       ROUND(100.0 * COALESCE(l.late_launch_wait_hours, 0)
             / (SELECT SUM(late_launch_wait_hours) FROM late_wait), 1) AS pct_of_late_launch_wait
FROM ref r
JOIN occ o ON o.code = r.code
LEFT JOIN wait w ON w.code = r.code
LEFT JOIN late_wait l ON l.code = r.code;

-- Partner scorecard: the self-serve view a partner manager would open first.
CREATE OR REPLACE VIEW {{ schema }}.v_partner_scorecard AS
WITH f AS (
    SELECT partner_id, partner_type,
           COUNT(*) AS titles,
           ROUND(100.0 * AVG(CAST(on_time AS DOUBLE PRECISION)), 1) AS on_time_pct,
           ROUND(100.0 * AVG(CAST(first_pass_accepted AS DOUBLE PRECISION)), 1) AS first_pass_pct,
           ROUND(100.0 * SUM(redeliveries_requested) / COUNT(*), 1) AS redeliveries_per_100_titles,
           ROUND(100.0 * SUM(critical_defects + ingest_rejections) / COUNT(*), 1) AS blocking_issues_per_100_titles,
           MEDIAN(lead_days) AS median_lead_days,
           ROUND(MEDIAN(cycle_hours), 1) AS median_cycle_hours
    FROM {{ schema }}.v_delivery_facts
    GROUP BY partner_id, partner_type
), turn AS (
    SELECT partner_id, ROUND(MEDIAN(hours), 1) AS median_redelivery_turnaround_hours
    FROM {{ schema }}.v_stage_intervals WHERE stage = 'Waiting on partner redelivery'
    GROUP BY partner_id
), codes AS (
    SELECT partner_id, code, COUNT(*) AS n,
           ROW_NUMBER() OVER (PARTITION BY partner_id ORDER BY COUNT(*) DESC, code) AS rn
    FROM {{ schema }}.events
    WHERE event_type IN ('INGEST_REJECTED', 'DEFECT_FOUND')
    GROUP BY partner_id, code
), tot AS (
    SELECT partner_id, SUM(n) AS all_issues FROM codes GROUP BY partner_id
)
SELECT f.*, t.median_redelivery_turnaround_hours,
       c.code AS top_issue_code,
       ROUND(100.0 * c.n / tot.all_issues, 1) AS top_issue_pct_of_partner_issues
FROM f
LEFT JOIN turn t   ON t.partner_id = f.partner_id
LEFT JOIN codes c  ON c.partner_id = f.partner_id AND c.rn = 1
LEFT JOIN tot      ON tot.partner_id = f.partner_id;

-- Monthly trend by launch month.
CREATE OR REPLACE VIEW {{ schema }}.v_monthly_kpis AS
WITH qc AS (
    SELECT CAST(DATE_TRUNC('month', start_ts) AS DATE) AS month_start, MEDIAN(hours) AS median_qc_queue_hours
    FROM {{ schema }}.v_stage_intervals WHERE stage = 'Quality check queue'
    GROUP BY 1
), m AS (
    SELECT CAST(DATE_TRUNC('month', launch_date) AS DATE) AS month_start,
           COUNT(*) AS titles,
           ROUND(100.0 * AVG(CAST(on_time AS DOUBLE PRECISION)), 1) AS on_time_pct,
           ROUND(100.0 * AVG(CAST(first_pass_accepted AS DOUBLE PRECISION)), 1) AS first_pass_pct,
           ROUND(MEDIAN(cycle_hours), 1) AS median_cycle_hours
    FROM {{ schema }}.v_delivery_facts
    WHERE on_time IS NOT NULL
      AND launch_date >= DATE '{{ trend_start }}'   -- skip the ramp-up month (no December submissions in the log)
      AND launch_date <  DATE '{{ as_of }}'         -- future launches are only partly decided
    GROUP BY 1
)
SELECT m.*, ROUND(qc.median_qc_queue_hours, 1) AS median_qc_queue_hours
FROM m LEFT JOIN qc ON qc.month_start = m.month_start;

-- In-flight titles with their launch-risk score and what they are waiting on.
CREATE OR REPLACE VIEW {{ schema }}.v_at_risk_launches AS
WITH last_evt AS (
    SELECT delivery_id, component_id, event_type, code,
           ROW_NUMBER() OVER (PARTITION BY delivery_id, component_id ORDER BY event_ts DESC, event_id DESC) AS rn
    FROM {{ schema }}.events WHERE component <> 'title'
), waiting AS (
    SELECT delivery_id, COUNT(*) AS open_redelivery_requests, MAX(code) AS waiting_on_code
    FROM last_evt WHERE rn = 1 AND event_type = 'REDELIVERY_REQUESTED'
    GROUP BY delivery_id
)
SELECT f.delivery_id, f.partner_id, f.partner_type, f.work_type, f.territory, f.launch_date,
       f.launch_date - DATE '{{ as_of }}' AS days_to_launch,
       COALESCE(w.open_redelivery_requests, 0) AS open_redelivery_requests, w.waiting_on_code,
       s.risk_score, s.risk_band, s.top_driver
FROM {{ schema }}.v_delivery_facts f
LEFT JOIN waiting w ON w.delivery_id = f.delivery_id
LEFT JOIN {{ schema }}.launch_risk_scores s ON s.delivery_id = f.delivery_id
WHERE f.status = 'In flight';
