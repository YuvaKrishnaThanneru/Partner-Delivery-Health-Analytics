"""Tests run the full local pipeline once (about 20 seconds) and check the logic, not the numbers."""
import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from delivery import risk_model, simulate, warehouse as w  # noqa: E402

S = "pv_delivery"


@pytest.fixture(scope="module")
def engine(tmp_path_factory):
    raw = tmp_path_factory.mktemp("raw")
    partners, deliveries, events = simulate.simulate(seed=11)
    partners.to_csv(raw / "partners.csv", index=False)
    deliveries.to_csv(raw / "deliveries.csv", index=False)
    events.to_csv(raw / "events.csv", index=False)
    e = w.DuckDBEngine()
    w.run_file(e, "01_ddl.sql")
    e.load_csvs(S, raw, w.CONFIG_DIR)
    w.run_file(e, "04_views.sql")
    e.metrics = risk_model.train_and_score(e)
    return e


def test_data_checks_pass(engine):
    assert all(v == 0 for v in w.run_checks(engine, "03_checks.sql").values())


def test_issue_codes_come_from_published_catalog():
    catalog = pd.read_csv(ROOT / "config/defect_catalog.csv")
    assert set(catalog["severity"]) == {"Critical", "Major", "Minor"}
    assert catalog["code"].is_unique


def test_critical_path_stages_add_up_to_cycle_time(engine):
    gap = engine.scalar(f"""
        SELECT MAX(ABS(f.cycle_hours - s.h)) FROM {S}.v_delivery_facts f
        JOIN (SELECT delivery_id, SUM(hours) AS h FROM {S}.v_critical_path_stages GROUP BY 1) s USING (delivery_id)""")
    assert gap < 1e-6


def test_titles_with_blocking_issues_publish_only_after_the_fix(engine):
    bad = engine.scalar(f"""
        WITH blocked AS (
            SELECT delivery_id, component_id, MAX(event_ts) AS last_block
            FROM {S}.events
            WHERE event_type = 'INGEST_REJECTED' OR (event_type = 'DEFECT_FOUND' AND severity = 'Critical')
            GROUP BY 1, 2
        ), fixed AS (
            SELECT b.delivery_id, b.component_id,
                   MIN(CASE WHEN e.event_ts > b.last_block
                             AND (e.event_type IN ('QC_PASSED', 'PV_REMEDIATED')
                                  OR (e.event_type = 'DEFECT_FOUND' AND e.severity <> 'Critical'))  -- non-blocking
                            THEN e.event_ts END) AS fixed_ts
            FROM blocked b JOIN {S}.events e ON e.delivery_id = b.delivery_id AND e.component_id = b.component_id
            GROUP BY 1, 2
        )
        SELECT COUNT(*) FROM fixed x
        JOIN {S}.v_delivery_facts f ON f.delivery_id = x.delivery_id
        WHERE f.published_ts IS NOT NULL AND (x.fixed_ts IS NULL OR f.published_ts < x.fixed_ts)""")
    assert bad == 0


def test_partner_history_uses_only_finished_titles(engine):
    f = risk_model.build_features(engine)
    row = f[f["partner_history_titles"] > 0].iloc[100]
    same = f[(f["partner_id"] == row["partner_id"]) & f["on_time"].notna()]
    window = same[(same["outcome_known_ts"] < row["first_submit_ts"])
                  & (same["outcome_known_ts"] >= row["first_submit_ts"] - pd.Timedelta(days=90))]
    assert len(window) == row["partner_history_titles"]


def test_model_beats_the_lead_time_rule(engine):
    m = engine.metrics
    assert m["models"]["logistic_regression"]["precision_top10pct"] > m["baseline_rule_lead_le_7d"]["precision"]
    assert engine.scalar(f"SELECT COUNT(*) FROM {S}.launch_risk_scores") == m["scored_in_flight"] > 0


def test_bottleneck_shares_sum_to_100(engine):
    df = engine.df(f"SELECT outcome, SUM(pct_of_cycle_time) AS s FROM {S}.v_bottleneck_summary GROUP BY 1")
    assert ((df["s"] - 100).abs() < 0.5).all()
