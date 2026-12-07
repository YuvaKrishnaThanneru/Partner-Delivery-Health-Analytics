"""Publish the local results to AWS: S3 -> Redshift Serverless views -> QuickSight.

Run `python run_local.py` first (it writes data/raw/*.csv and data/out/launch_risk_scores.csv), then:

    python aws/deploy_redshift.py --bucket my-bucket --workgroup my-workgroup \
        --iam-role arn:aws:iam::123456789012:role/RedshiftS3Read --database dev

Uses your normal AWS credentials (aws configure / SSO). Idempotent: rerunning replaces the tables.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from delivery import warehouse as w  # noqa: E402

FILES = {
    "partners": ROOT / "data/raw/partners.csv",
    "deliveries": ROOT / "data/raw/deliveries.csv",
    "events": ROOT / "data/raw/events.csv",
    "defect_catalog": ROOT / "config/defect_catalog.csv",
    "packaging_checks": ROOT / "config/packaging_checks.csv",
    "launch_risk_scores": ROOT / "data/out/launch_risk_scores.csv",
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bucket", required=True)
    ap.add_argument("--prefix", default="pv-partner-delivery-health")
    ap.add_argument("--workgroup", required=True)
    ap.add_argument("--database", default="dev")
    ap.add_argument("--iam-role", required=True, help="IAM role attached to the workgroup that can read the bucket")
    ap.add_argument("--region", default=None)
    a = ap.parse_args()

    s3 = boto3.client("s3", region_name=a.region)
    for name, path in FILES.items():
        if not path.exists():
            sys.exit(f"missing {path}; run `python run_local.py` first")
        s3.upload_file(str(path), a.bucket, f"{a.prefix}/{name}.csv")
        print(f"uploaded s3://{a.bucket}/{a.prefix}/{name}.csv")

    e = w.RedshiftDataEngine(database=a.database, workgroup_name=a.workgroup, region=a.region)
    params = {"s3_prefix": f"s3://{a.bucket}/{a.prefix}", "iam_role": a.iam_role}
    w.run_file(e, "01_ddl.sql")
    w.run_file(e, "02_load_redshift.sql", **params)
    print("checks:", w.run_checks(e, "03_checks.sql"))
    w.run_file(e, "04_views.sql")
    print("views ready in schema pv_delivery: v_delivery_facts, v_bottleneck_summary, v_issue_pareto, "
          "v_partner_scorecard, v_monthly_kpis, v_at_risk_launches")


if __name__ == "__main__":
    main()
