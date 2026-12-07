"""One command, end to end on your laptop:  python run_local.py

simulate -> load DuckDB -> data checks -> views -> launch-risk model
Then publish to Redshift (aws/deploy_redshift.py) and build the QuickSight dashboard on the views.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from delivery import risk_model, simulate, warehouse as w  # noqa: E402


def main(seed: int = 7) -> None:
    raw = ROOT / "data/raw"
    raw.mkdir(parents=True, exist_ok=True)
    partners, deliveries, events = simulate.simulate(seed)
    partners.to_csv(raw / "partners.csv", index=False)
    deliveries.to_csv(raw / "deliveries.csv", index=False)
    events.to_csv(raw / "events.csv", index=False)
    print(f"simulated {len(partners)} partners, {len(deliveries):,} deliveries, {len(events):,} events")

    db = ROOT / "data/local.duckdb"
    db.unlink(missing_ok=True)
    e = w.DuckDBEngine(str(db))
    w.run_file(e, "01_ddl.sql")
    e.load_csvs("pv_delivery", raw, w.CONFIG_DIR)
    print("data checks:", w.run_checks(e, "03_checks.sql"))
    w.run_file(e, "04_views.sql")
    metrics = risk_model.train_and_score(e, out_dir=ROOT / "data/out")
    print("model:", metrics["models"]["logistic_regression"], "| rule:", metrics["baseline_rule_lead_le_7d"])
    e.df("SELECT * FROM pv_delivery.launch_risk_scores").to_csv(ROOT / "data/out/launch_risk_scores.csv", index=False)
    print("ready for AWS: data/raw/*.csv and data/out/launch_risk_scores.csv")


if __name__ == "__main__":
    main()
