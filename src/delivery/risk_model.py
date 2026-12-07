"""Launch-risk model: 24 hours after a partner starts a delivery, how likely is the title to miss launch?

Features use only what is known by first_submit + 24h (or the as-of date, if sooner):
  - the delivery itself: lead time to launch, work type, offer type, territory, number of components
  - early workflow signals: share of components received, ingest rejections, blocking defects so far
  - the partner's track record from titles that *finished before* this one started (trailing 90 days)
  - recent intake volume (QC load proxy)
Time-based split: train on titles started before 2026-08-01, test on titles started Aug-Oct.
Scores every in-flight title and writes launch_risk_scores with a plain-language top driver.
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, roc_auc_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from . import warehouse as w

TRAIN_END, TEST_END = pd.Timestamp("2026-08-01"), pd.Timestamp("2026-11-01")
NUMERIC = ["lead_days", "n_components", "alt_audio_locales", "subtitle_locales", "share_received_24h",
           "ingest_rejections_24h", "blocking_defects_24h", "partner_on_time_90d", "partner_first_pass_90d",
           "partner_redeliveries_per_title_90d", "partner_history_titles", "intake_last_7d"]
CATEGORICAL = ["partner_type", "work_type", "offer_type", "territory", "manual_xml"]
DRIVER_TEXT = {
    "lead_days": "Short lead time to launch",
    "share_received_24h": "Components still missing after 24h",
    "ingest_rejections_24h": "Package rejected at ingest",
    "blocking_defects_24h": "Blocking defect found early",
    "partner_on_time_90d": "Partner's recent on-time rate is low",
    "partner_first_pass_90d": "Partner's recent first-pass rate is low",
    "partner_redeliveries_per_title_90d": "Partner needs many redeliveries",
    "n_components": "Many components to clear",
    "subtitle_locales": "Many subtitle locales",
    "alt_audio_locales": "Many dub locales",
    "intake_last_7d": "High intake volume (QC queues)",
    "manual_xml": "Partner builds XML manually",
    "partner_type": "Partner segment with a higher late rate",
    "partner_history_titles": "Little recent history with this partner",
}


def build_features(e: w.DuckDBEngine, schema: str = "pv_delivery", as_of: str = "2026-12-01") -> pd.DataFrame:
    facts = e.df(f"SELECT * FROM {schema}.v_delivery_facts")
    partners = e.df(f"SELECT partner_id, manual_xml FROM {schema}.partners")
    ev = e.df(f"SELECT delivery_id, component_id, event_type, severity, event_ts FROM {schema}.events WHERE component <> 'title'")
    as_of_ts = pd.Timestamp(as_of)

    f = facts.merge(partners, on="partner_id")
    f["manual_xml"] = f["manual_xml"].astype(str)
    f["cutoff"] = np.minimum(f["first_submit_ts"] + pd.Timedelta(hours=24), as_of_ts)
    f["n_components"] = 5 + f["alt_audio_locales"] + f["subtitle_locales"]

    ev = ev.merge(f[["delivery_id", "cutoff"]], on="delivery_id")
    early = ev[ev["event_ts"] <= ev["cutoff"]]
    agg = early.groupby("delivery_id").agg(
        received_24h=("component_id", lambda s: s[early.loc[s.index, "event_type"] == "SUBMITTED"].nunique()),
        ingest_rejections_24h=("event_type", lambda s: (s == "INGEST_REJECTED").sum()),
        blocking_defects_24h=("event_type", lambda s: ((s == "DEFECT_FOUND")
                                                       & (early.loc[s.index, "severity"] == "Critical")).sum()),
    )
    f = f.merge(agg, on="delivery_id", how="left").fillna({"received_24h": 0, "ingest_rejections_24h": 0,
                                                           "blocking_defects_24h": 0})
    f["share_received_24h"] = f["received_24h"] / f["n_components"]

    # partner track record from titles whose outcome was known before this title started
    f["outcome_known_ts"] = f["published_ts"].fillna(pd.to_datetime(f["launch_date"]))
    hist_cols = ["partner_on_time_90d", "partner_first_pass_90d", "partner_redeliveries_per_title_90d",
                 "partner_history_titles"]
    out = []
    for pid, g in f.groupby("partner_id"):
        done = g[g["on_time"].notna()].sort_values("outcome_known_ts")
        known_ts = done["outcome_known_ts"].to_numpy()
        for row in g.itertuples():
            lo = np.searchsorted(known_ts, np.datetime64(row.first_submit_ts - pd.Timedelta(days=90)))
            hi = np.searchsorted(known_ts, np.datetime64(row.first_submit_ts))
            h = done.iloc[lo:hi]
            out.append((row.delivery_id, h["on_time"].mean() if len(h) else np.nan,
                        h["first_pass_accepted"].mean() if len(h) else np.nan,
                        h["redeliveries_requested"].mean() if len(h) else np.nan, len(h)))
    hist = pd.DataFrame(out, columns=["delivery_id"] + hist_cols)
    f = f.merge(hist, on="delivery_id")

    starts = f["first_submit_ts"].sort_values().to_numpy()
    f["intake_last_7d"] = (np.searchsorted(starts, f["first_submit_ts"].to_numpy())
                           - np.searchsorted(starts, (f["first_submit_ts"] - pd.Timedelta(days=7)).to_numpy()))
    f["late"] = 1 - f["on_time"]
    return f


def make_pipeline(model) -> Pipeline:
    from sklearn.impute import SimpleImputer
    pre = ColumnTransformer([
        ("num", Pipeline([("imp", SimpleImputer(strategy="median")), ("sc", StandardScaler())]), NUMERIC),
        ("cat", OneHotEncoder(handle_unknown="ignore"), CATEGORICAL),
    ])
    return Pipeline([("pre", pre), ("model", model)])


def precision_recall_at(y, score, frac):
    k = max(1, int(len(score) * frac))
    top = np.argsort(-score)[:k]
    return float(y[top].mean()), float(y[top].sum() / max(1, y.sum()))


def train_and_score(e: w.DuckDBEngine, schema: str = "pv_delivery", as_of: str = "2026-12-01",
                    out_dir: Path | None = None) -> dict:
    f = build_features(e, schema, as_of)
    decided = f[f["on_time"].notna()]
    train = decided[decided["first_submit_ts"] < TRAIN_END]
    test = decided[(decided["first_submit_ts"] >= TRAIN_END) & (decided["first_submit_ts"] < TEST_END)]
    X_cols = NUMERIC + CATEGORICAL

    models = {
        "logistic_regression": make_pipeline(LogisticRegression(max_iter=2000, class_weight="balanced")),
        "gradient_boosting": make_pipeline(HistGradientBoostingClassifier(max_iter=300, learning_rate=0.05,
                                                                          random_state=7)),
    }
    metrics = {"train_titles": int(len(train)), "test_titles": int(len(test)),
               "test_late_rate": round(float(test["late"].mean()), 3), "models": {}}
    y_test = test["late"].to_numpy().astype(int)
    for name, m in models.items():
        m.fit(train[X_cols], train["late"].astype(int))
        s = m.predict_proba(test[X_cols])[:, 1]
        p10, r10 = precision_recall_at(y_test, s, 0.10)
        metrics["models"][name] = {"roc_auc": round(roc_auc_score(y_test, s), 3),
                                   "pr_auc": round(average_precision_score(y_test, s), 3),
                                   "precision_top10pct": round(p10, 3), "recall_top10pct": round(r10, 3)}
    # simple rule a team might use today: flag anything with <= 7 days of lead time
    rule = (test["lead_days"] <= 7).astype(int).to_numpy()
    metrics["baseline_rule_lead_le_7d"] = {
        "flagged_share": round(float(rule.mean()), 3),
        "precision": round(float(y_test[rule == 1].mean()), 3),
        "recall": round(float(y_test[rule == 1].sum() / y_test.sum()), 3)}

    # score in-flight titles with the logistic model (explainable drivers), refit on all decided titles
    lr = models["logistic_regression"]
    lr.fit(decided[X_cols], decided["late"].astype(int))
    live = f[f["status"] == "In flight"].copy()
    scores = pd.DataFrame(columns=["delivery_id", "scored_at", "risk_score", "risk_band", "top_driver"])
    if len(live):
        live["risk_score"] = lr.predict_proba(live[X_cols])[:, 1]
        cutoffs = np.quantile(lr.predict_proba(decided[X_cols])[:, 1], [0.75, 0.9])
        live["risk_band"] = np.select([live["risk_score"] >= cutoffs[1], live["risk_score"] >= cutoffs[0]],
                                      ["High", "Medium"], "Low")
        live["top_driver"] = top_drivers(lr, live[X_cols])
        live["scored_at"] = pd.Timestamp(as_of).date()
        scores = live[["delivery_id", "scored_at", "risk_score", "risk_band", "top_driver"]]
    e.write_df(schema, "launch_risk_scores", scores)
    metrics["scored_in_flight"] = int(len(scores))
    metrics["in_flight_high_risk"] = int((scores["risk_band"] == "High").sum()) if len(scores) else 0

    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "model_metrics.json").write_text(json.dumps(metrics, indent=2))
    return metrics


def driver_text(raw: str) -> str:
    """Plain-language reason for one model feature (numeric or one-hot)."""
    for cat, phrase in (("territory_", "Territory {} runs late more often"),
                        ("work_type_", "{} deliveries run late more often"),
                        ("offer_type_", "{} offers run late more often"),
                        ("partner_type_", "{} partners run late more often")):
        if raw.startswith(cat):
            value = raw[len(cat):].replace("_", " ")
            if cat in ("territory_", "offer_type_"):
                return phrase.format(value)
            return phrase.format(value.capitalize())
    if raw.startswith("manual_xml_"):
        return "Partner builds XML manually" if raw.endswith("True") else None
    base = next((k for k in DRIVER_TEXT if raw == k or raw.startswith(k + "_")), raw)
    return DRIVER_TEXT.get(base, raw)


def top_drivers(pipe: Pipeline, X: pd.DataFrame) -> list[str]:
    """Largest positive (risk-raising) contribution per row, for a logistic model."""
    pre, model = pipe.named_steps["pre"], pipe.named_steps["model"]
    Z = pre.transform(X)
    Z = Z.toarray() if hasattr(Z, "toarray") else Z
    contrib = Z * model.coef_[0]
    names = pre.get_feature_names_out()
    texts = []
    for row in contrib:
        picked = []
        for i in np.argsort(-row):
            if row[i] <= 0 or len(picked) == 2:
                break
            text = driver_text(names[i].split("__", 1)[1])
            if text and text not in picked:
                picked.append(text)
        texts.append("; ".join(picked) or "No strong risk signal")
    return texts
