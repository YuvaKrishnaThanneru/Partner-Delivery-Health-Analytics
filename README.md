# Partner Delivery Health

**Where content deliveries from partners slow down, which partner workflows need fixing, and which launches are at risk before they slip.**

A streaming service's content supply chain runs on partners delivering a complete, correct package for every title: rights, metadata, a manifest, video, dubbed audio, subtitles and artwork. When any piece is missing or defective, the title waits. This project is my take on the analytics a partner-experience team would want for that workflow:

1. **Bottlenecks:** where cycle time goes, stage by stage, for titles that launched late vs on time.
2. **Partner workflows:** first-pass acceptance, rework and turnaround per partner, and the issue codes behind them.
3. **Predict and prevent:** a launch-risk score 24 hours after a delivery starts, while there is still time to act.
4. **Self-serve:** a partner scorecard and an at-risk list that an operations or partner manager can open daily.

> **About the data.** The workflow is modelled on what Prime Video publishes for its partners on Video Central:
> the five required package parts (EMA Avails, MEC metadata, MMC manifest, playable assets, artwork), the
> packaging checks (mismatched ALIDs across Avails/MEC/MMC is documented as the top cause of ingestion failures),
> the published defect codes and severities, and the rule that Critical defects block publishing while Major/Minor
> ones trigger a redelivery request. **Partners, volumes, rates and timings are simulated**: the numbers show how
> the analysis works, not real Prime Video performance. Every assumption is in one dictionary
> (`ASSUMPTIONS` in `src/delivery/simulate.py`) so it can be challenged.

## What it found (on the simulated year)

| Question | Answer |
|---|---|
| Where do late titles lose time? | ~50% of their critical-path time is waiting on a partner to redeliver a rejected or defective file; ~38% is waiting for components that haven't been sent. Ingest, QC and publishing are small. |
| Which issues cause late launches? | Three packaging errors a pre-submission check could catch (missing forced narratives, mismatched IDs across Avails/MEC/MMC, dub cards sent as stills) cause ~31% of the redelivery wait behind late launches. |
| Is anything building up? | Median QC queue rose from ~4.4h to ~7.1h in Sep–Nov as intake grew, before it showed up in the on-time rate. |
| Can we see misses coming? | On held-out titles (Aug–Oct), reviewing the top 10% of risk scores catches ~75% of late launches at ~61% precision. A "launch within 7 days" rule must flag ~18% of titles and is right ~41% of the time. Simulated data is cleaner than real data, so expect lower numbers in practice. |

## Dashboard (Amazon QuickSight)

Built on the Redshift views as a weekly business review, with filters for partner type, territory, work type and launch month.

**Weekly review:** the week's headline numbers; a metrics table that separates output metrics (on-time launch, launch-days late, cycle time) from the input metrics that drive them (first-pass acceptance, files received within 48 hours, packaging rejections, partner fix time, QC wait), each with week-over-week change, the last 4 weeks against the 4 before, and status against goal; 6-12 charts (last 6 weeks, then by month); and callouts with owners, including what fixing packaging errors at upload would have been worth.

![Weekly review](docs/images/dashboard-overview.png)

**Partners:** scorecard sorted by on-time rate, with an 8-week trend, redeliveries, partner fix time and each partner's most common issue.

![Partners](docs/images/dashboard-partners.png)

**Launch risk:** in-progress launches by risk, what each is waiting on, and how the score compares with a simple lead-time rule.

![Launch risk](docs/images/dashboard-launch-risk.png)

**Definitions:** how to read the dashboard, what each metric measures, how it is calculated, its goal and why it matters.

![Definitions](docs/images/dashboard-definitions.png)

## How it works

```
simulate.py ──► partners.csv / deliveries.csv / events.csv   (one row per workflow event, ~478K events)
                     │
                     ▼
   DuckDB (local) or Amazon Redshift (AWS) ── same SQL ──► data checks ──► reporting views
                     │                                                     ├─ v_delivery_facts
                     │                                                     ├─ v_stage_intervals / v_critical_path_stages
                     │                                                     ├─ v_bottleneck_summary
                     │                                                     ├─ v_issue_pareto
                     │                                                     ├─ v_partner_scorecard
                     │                                                     ├─ v_monthly_kpis
                     ▼                                                     └─ v_at_risk_launches
             risk_model.py (scikit-learn) ──► launch_risk_scores ──► Amazon QuickSight dashboard
```

Design choices worth calling out:

- **Event log, not a summary table.** Every submission, rejection, defect, redelivery request, fix and publish is an event, so any stage can be measured and new questions don't need new data.
- **Critical-path attribution.** A title publishes when its *last* component clears, so bottleneck time is measured on that component only. Stage hours add up exactly to each title's cycle time (tested).
- **Delay, not frequency.** Issues are ranked by the wait they put on late titles' critical path. Ranking by count would put non-blocking subtitle style fixes at the top.
- **No leakage in the model.** Features use only what is known 24h after first submission. A partner's track record counts only titles that *finished* before this one started. Train/test split is by time.
- **Explainable scores.** Each at-risk title shows its top two drivers and the open redelivery request to chase.
- **One SQL layer, two engines.** The same Jinja-templated SQL runs on DuckDB locally and Redshift in AWS.

## Run it locally (no AWS needed)

```bash
pip install -r requirements.txt
python run_local.py          # simulate -> DuckDB -> checks -> views -> model
python -m pytest -q          # 7 tests, ~25s
```

## Deploy to AWS (Redshift Serverless + QuickSight)

1. **Redshift Serverless:** create a namespace + workgroup (the free trial credit covers this project). Attach an IAM role that can `s3:GetObject` on your bucket.
2. **S3:** create a bucket, e.g. `yourname-pv-delivery`.
3. **Load:**
   ```bash
   python run_local.py
   python aws/deploy_redshift.py --bucket yourname-pv-delivery --workgroup <workgroup> \
       --iam-role arn:aws:iam::<account>:role/<role> --database dev
   ```
4. **QuickSight:** add Redshift as a data source, create datasets from the `pv_delivery` views, and build three sheets with shared controls (partner type, territory, work type, launch month):
   - **Weekly review:** KPI visuals and a table from `v_delivery_facts` grouped by launch week (weeks ending Saturday), using period-over-period calculations for WoW and last-4-weeks vs prior-4; goals as calculated fields; 6-12 charts as a weekly and a monthly line visual side by side; clustered bar from `v_bottleneck_summary`; horizontal bar from `v_issue_pareto` (top 10 by `late_launch_wait_hours`); callouts as narrative (Insight) visuals
   - **Partners:** table from `v_partner_scorecard`, sorted by on-time %, with conditional formatting
   - **Launch risk:** table from `v_at_risk_launches` (High/Medium), plus model results from `data/out/model_metrics.json`
5. **Pause the workgroup** (or set a low base RPU) when you're done to stop charges.

## Repo layout

```
config/defect_catalog.csv     published defect codes, categories, severities (Video Central)
config/packaging_checks.csv   documented packaging/ingest failure causes
src/delivery/simulate.py      event-log simulator (all assumptions at the top)
src/delivery/warehouse.py     runs the SQL on DuckDB or Redshift (Data API)
src/delivery/risk_model.py    launch-risk features, time-split evaluation, scoring with drivers
sql/                          DDL, Redshift load, data checks, reporting views
aws/deploy_redshift.py        S3 upload + Redshift load + views
tests/                        pipeline logic tests
docs/images/                  QuickSight dashboard screenshots
```

**Tech stack:** Python (pandas, NumPy, scikit-learn) · SQL · DuckDB · Amazon S3 · Amazon Redshift Serverless · Amazon QuickSight

## What I'd do next with real data

- Replace the simulator with the real delivery-event feed. The views only need the `events` columns.
- Add a partner-facing view of each partner's own scorecard and top issue (self-serve, no ticket needed).
- Test whether a pre-submission check for the top packaging errors moves first-pass acceptance, with a before/after readout by partner.
- Re-fit the risk model monthly and track precision on the titles it flags.

*Sources for the workflow structure: Prime Video Video Central partner documentation (packaging requirements, quality measurement and feedback, content rights). All performance data here is simulated.*
