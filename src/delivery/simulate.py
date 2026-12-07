"""Simulate a year of partner content deliveries to a streaming service, as an event log.

SIMULATED DATA. The *structure* follows what Prime Video publishes for partners on Video Central:
  - every package has five parts: EMA Avails, MEC metadata, MMC manifest, playable assets
    (video, alternate audio, timed text), and artwork
  - packaging checks at ingest (ALID mismatch across Avails/MEC/MMC is the top cause of failures,
    manually-built XML, missing TVOD pricing, missing forced narratives, dub cards as stills)
  - quality defects use the published defect codes and severities (config/defect_catalog.csv)
  - Critical defects block publishing until fixed; Major/Minor defects trigger a redelivery
    request but do not block; Prime Video sometimes fixes the defect itself
The *rates and durations* below are assumptions, kept in one place (ASSUMPTIONS) so they can be
challenged and changed. Nothing here is real Prime Video or partner performance data.

Output (CSV, in --out):
  partners.csv     one row per partner
  deliveries.csv   one row per title delivery (title x territory) with its launch date
  events.csv       one row per event: SUBMITTED, INGEST_PASSED, INGEST_REJECTED, QC_PASSED,
                   DEFECT_FOUND, PV_REMEDIATED, REDELIVERY_REQUESTED, PUBLISH_BLOCKED, PUBLISHED
"""
from __future__ import annotations

import argparse
import datetime as dt
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

CONFIG = Path(__file__).resolve().parents[2] / "config"

ASSUMPTIONS = {
    "year_start": "2026-01-01",
    "as_of": "2026-12-01",            # events after this are not yet observed
    "partner_mix": {"major_studio": 8, "distributor": 14, "independent": 18},
    "titles_per_year": {"major_studio": (400, 900), "distributor": (150, 400), "independent": (30, 150)},
    "manual_xml_share": {"major_studio": 0.0, "distributor": 0.3, "independent": 0.6},
    "lead_days_mean": {"major_studio": 28, "distributor": 16, "independent": 9},   # submit -> launch
    "alt_audio_mean": {"major_studio": 5, "distributor": 2, "independent": 0.5},
    "partner_quality_sigma": 0.35,          # spread of defect propensity between partners
    "turnaround_days_median": {"major_studio": 1.5, "distributor": 3.0, "independent": 5.5},
    "turnaround_component_factor": {"video": 1.6, "audio": 1.2, "timed_text": 1.4, "artwork": 0.7,
                                    "metadata": 0.5, "avails": 0.5, "manifest": 0.5},
    # probability a QC pass finds a defect, per component submission, before the partner multiplier
    "qc_defect_rate": {"video": 0.05, "audio": 0.04, "timed_text": 0.06, "artwork": 0.12,
                       "metadata": 0.09, "avails": 0.04, "manifest": 0.0},
    "retry_defect_factor": 0.3,             # redeliveries are cleaner, not perfect
    "severity_weight": {"Critical": 1.0, "Major": 2.0, "Minor": 2.0},
    "pv_remediation_rate": {"Critical": 0.10, "Major": 0.35, "Minor": 0.0},
    "minor_redelivery_rate": 0.7,
    "qc_queue_hours_median": {"video": 10, "audio": 6, "timed_text": 5, "artwork": 3,
                              "metadata": 2, "avails": 1, "manifest": 1},
    "qc_capacity_per_week": 260,            # deliveries/week before QC queues start to stretch
    "q4_volume_lift": 1.4,                  # Sep-Nov holiday launch surge
}


@dataclass
class Clock:
    rows: list = field(default_factory=list)

    def log(self, **row):
        self.rows.append(row)


def _lognormal(rng, median, sigma=0.6, size=None):
    return rng.lognormal(np.log(median), sigma, size)


def make_partners(rng) -> pd.DataFrame:
    rows, pid = [], 1
    for ptype, n in ASSUMPTIONS["partner_mix"].items():
        for _ in range(n):
            lo, hi = ASSUMPTIONS["titles_per_year"][ptype]
            rows.append({
                "partner_id": f"P{pid:03d}",
                "partner_type": ptype,
                "manual_xml": bool(rng.random() < ASSUMPTIONS["manual_xml_share"][ptype]),
                "quality_multiplier": float(np.round(rng.lognormal(
                    {"major_studio": -0.4, "distributor": 0.0, "independent": 0.35}[ptype],
                    ASSUMPTIONS["partner_quality_sigma"]), 3)),
                "titles_per_year": int(rng.integers(lo, hi)),
            })
            pid += 1
    return pd.DataFrame(rows)


def make_deliveries(rng, partners: pd.DataFrame) -> pd.DataFrame:
    start = pd.Timestamp(ASSUMPTIONS["year_start"])
    days = pd.date_range(start, pd.Timestamp(ASSUMPTIONS["as_of"]) + pd.Timedelta(days=20), freq="D")
    weight = np.where(days.month.isin([9, 10, 11]), ASSUMPTIONS["q4_volume_lift"], 1.0)
    weight = weight / weight.sum()
    territories, t_w = ["US", "GB", "DE", "JP", "IN", "BR", "FR"], [0.35, 0.12, 0.1, 0.1, 0.13, 0.1, 0.1]

    rows, did = [], 1
    for p in partners.itertuples():
        n = int(p.titles_per_year * len(days) / 365)
        submit_days = rng.choice(days, size=n, p=weight)
        for d in submit_days:
            submit = pd.Timestamp(d) + pd.Timedelta(hours=float(rng.uniform(7, 20)))
            lead = max(1.0, rng.gamma(2.2, ASSUMPTIONS["lead_days_mean"][p.partner_type] / 2.2))
            n_alt = int(rng.poisson(ASSUMPTIONS["alt_audio_mean"][p.partner_type]))
            rows.append({
                "delivery_id": f"D{did:06d}",
                "partner_id": p.partner_id,
                "work_type": "Movie" if rng.random() < 0.55 else "Episode",
                "territory": rng.choice(territories, p=t_w),
                "offer_type": "TVOD" if rng.random() < 0.25 else "SVOD",
                "alt_audio_locales": n_alt,
                "subtitle_locales": n_alt + int(rng.poisson(2)),
                "first_submit_planned": submit,
                "launch_date": (submit + pd.Timedelta(days=float(lead))).normalize(),
            })
            did += 1
    return pd.DataFrame(rows).sort_values("first_submit_planned").reset_index(drop=True)


def simulate(seed: int = 7) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    A = ASSUMPTIONS
    defects = pd.read_csv(CONFIG / "defect_catalog.csv")
    by_component = {c: g.reset_index(drop=True) for c, g in defects.groupby("component")}
    partners = make_partners(rng)
    deliveries = make_deliveries(rng, partners)
    pinfo = partners.set_index("partner_id").to_dict("index")

    # QC queues stretch when weekly volume passes capacity
    week = deliveries["first_submit_planned"].dt.to_period("W")
    load = week.map(week.value_counts()) / A["qc_capacity_per_week"]
    deliveries["qc_load_factor"] = np.round(1 + np.clip(load - 0.85, 0, None) * 2.5, 3)

    clock = Clock()
    for d in deliveries.itertuples():
        p = pinfo[d.partner_id]
        q = p["quality_multiplier"]
        ptype = p["partner_type"]

        components = ([("avails", 1), ("metadata", 1), ("manifest", 1), ("video", 1), ("artwork", 1)]
                      + [("audio", i + 1) for i in range(d.alt_audio_locales)]
                      + [("timed_text", i + 1) for i in range(d.subtitle_locales)])
        cleared_blocking, any_block = [], False

        for comp, idx in components:
            comp_id = f"{comp}" if idx == 1 and comp not in ("audio", "timed_text") else f"{comp}_{idx}"
            # components trickle in; artwork and dubs from independents often arrive late
            offset_h = rng.exponential(4 if comp in ("avails", "metadata", "manifest", "video") else 18)
            if ptype == "independent" and comp in ("artwork", "audio", "timed_text"):
                offset_h += rng.exponential(30)
            t = d.first_submit_planned + pd.Timedelta(hours=float(offset_h))
            attempt, blocking_open = 1, False

            while True:
                def log(event, ts, code=None, severity=None):
                    clock.log(delivery_id=d.delivery_id, partner_id=d.partner_id, component=comp,
                              component_id=comp_id, attempt=attempt, event_type=event, event_ts=ts,
                              code=code, severity=severity)

                log("SUBMITTED", t)
                retry = A["retry_defect_factor"] if attempt > 1 else 1.0

                # ---- ingest / packaging validation ----------------------------------------------
                t = t + pd.Timedelta(hours=float(_lognormal(rng, 1.2, 0.5)))
                reject = None
                if comp == "manifest" and rng.random() < (0.16 if p["manual_xml"] else 0.03) * q * retry:
                    reject = "ALID_MISMATCH"
                elif comp == "metadata" and p["manual_xml"] and rng.random() < 0.08 * retry:
                    reject = "MANUAL_XML"
                elif comp == "avails" and d.offer_type == "TVOD" and rng.random() < 0.07 * q * retry:
                    reject = "MISSING_TVOD_PRICING"
                elif comp == "audio" and rng.random() < 0.025 * q * retry:
                    reject = "MISSING_FORCED_NARRATIVE"
                elif comp == "video" and d.alt_audio_locales and rng.random() < 0.012 * q * retry:
                    reject = "DUBCARD_STILL_IMAGE"
                if reject:
                    log("INGEST_REJECTED", t, reject, "Critical")
                    if not blocking_open:
                        log("PUBLISH_BLOCKED", t, reject, "Critical")
                        blocking_open = any_block = True
                    log("REDELIVERY_REQUESTED", t, reject, "Critical")
                    turnaround = _lognormal(rng, A["turnaround_days_median"][ptype]
                                            * A["turnaround_component_factor"][comp], 0.7)
                    t = t + pd.Timedelta(days=float(turnaround))
                    attempt += 1
                    continue
                log("INGEST_PASSED", t)

                # ---- quality measurement ---------------------------------------------------------
                qc_h = _lognormal(rng, A["qc_queue_hours_median"][comp] * d.qc_load_factor, 0.6)
                t = t + pd.Timedelta(hours=float(qc_h))
                if rng.random() < A["qc_defect_rate"][comp] * q * retry:
                    cat = by_component[comp]
                    w = cat["severity"].map(A["severity_weight"]).to_numpy()
                    defect = cat.iloc[rng.choice(len(cat), p=w / w.sum())]
                    sev = defect["severity"]
                    log("DEFECT_FOUND", t, defect["code"], sev)
                    if rng.random() < A["pv_remediation_rate"][sev]:
                        t = t + pd.Timedelta(hours=float(_lognormal(rng, 6, 0.5)))
                        log("PV_REMEDIATED", t, defect["code"], sev)
                        break
                    if sev == "Critical":
                        if not blocking_open:
                            log("PUBLISH_BLOCKED", t, defect["code"], sev)
                            blocking_open = any_block = True
                        log("REDELIVERY_REQUESTED", t, defect["code"], sev)
                        t = t + pd.Timedelta(days=float(_lognormal(
                            rng, A["turnaround_days_median"][ptype] * A["turnaround_component_factor"][comp], 0.7)))
                        attempt += 1
                        continue
                    # Major / Minor: redelivery requested, publishing not blocked
                    log("REDELIVERY_REQUESTED", t, defect["code"], sev)
                    if sev == "Major" or rng.random() < A["minor_redelivery_rate"]:
                        later = t + pd.Timedelta(days=float(_lognormal(rng, A["turnaround_days_median"][ptype] * 1.5, 0.7)))
                        clock.log(delivery_id=d.delivery_id, partner_id=d.partner_id, component=comp,
                                  component_id=comp_id, attempt=attempt + 1, event_type="SUBMITTED",
                                  event_ts=later, code=None, severity=None)
                        clock.log(delivery_id=d.delivery_id, partner_id=d.partner_id, component=comp,
                                  component_id=comp_id, attempt=attempt + 1, event_type="QC_PASSED",
                                  event_ts=later + pd.Timedelta(hours=float(qc_h)), code=None, severity=None)
                    break
                log("QC_PASSED", t)
                break
            cleared_blocking.append(t)

        ready = max(cleared_blocking)
        published = ready + pd.Timedelta(hours=float(rng.uniform(2, 10)))
        clock.log(delivery_id=d.delivery_id, partner_id=d.partner_id, component="title", component_id="title",
                  attempt=1, event_type="PUBLISHED", event_ts=published, code=None, severity=None)

    events = pd.DataFrame(clock.rows)
    as_of = pd.Timestamp(A["as_of"])
    events = events[events["event_ts"] < as_of].copy()
    deliveries = deliveries[deliveries["delivery_id"].isin(events["delivery_id"])].copy()
    events["event_ts"] = events["event_ts"].dt.round("s")
    events = events.sort_values(["delivery_id", "event_ts", "component_id"], kind="stable").reset_index(drop=True)
    events.insert(0, "event_id", np.arange(1, len(events) + 1))
    deliveries = deliveries.drop(columns=["first_submit_planned"])
    return partners, deliveries, events


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data/raw")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    out = Path(args.out); out.mkdir(parents=True, exist_ok=True)
    partners, deliveries, events = simulate(args.seed)
    partners.to_csv(out / "partners.csv", index=False)
    deliveries.to_csv(out / "deliveries.csv", index=False)
    events.to_csv(out / "events.csv", index=False)
    print(f"{len(partners)} partners, {len(deliveries):,} deliveries, {len(events):,} events -> {out}")


if __name__ == "__main__":
    main()
