#!/usr/bin/env python3
"""M7 model: baselines, honest tuning, ONE evaluation on the test days, then the model and its card.

Run from the repository root:  python src/train_model.py [--db PATH] [--run-time ...] [--run-id ID]
It runs inside run_pipeline.py after validate.py, which passes the run_id of the pipeline run that built the training table.
Everything fitted (point means, scaler, ridge, the guard's range) is fitted on TRAINING rows only; every setting (the ridge penalty)
is chosen on the training rows only, with rolling origins inside them; the test days are looked at once, after every choice is fixed.
Writes models/block_share_ridge.joblib and models/block_share_ridge.json (the model card). Every number of docs/model_report.md
comes from the card. The card holds no clock and nothing random (the bootstrap seed is fixed), so a rebuild reproduces it exactly.
"""
import argparse
import json
import os
import sys
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.pipeline import Pipeline

from db import ROOT, connect
from model_defs import FEATURES, RAW_COLUMNS, BaselineAdjusted

NAME = "block_share_ridge"
TEST_DAYS = 6                                  # the final test set: the last 6 local days of the data (fixed before any result)
DEV_FOLDS, DEV_DAYS = 3, 2                     # rolling origins inside the training rows: 3 origins, each checks the next 2 days
MIN_FIT_ROWS = 8                               # an origin needs at least this many rows before it
ALPHAS = (0.01, 0.1, 1.0, 10.0, 100.0, 1000.0)  # the penalty grid, 0.01 is almost ordinary least squares
MIN_TRAIN, MIN_TEST = 20, 5                    # below this the data cannot support a model: say so, do not fail the pipeline
BOOT_N, BOOT_SEED = 10_000, 10
MODELS_DIR = Path(os.environ.get("MODELS_DIR", ROOT / "models"))

SELECT_SQL = ("SELECT point_key, target_date, target_block, target_share, prev_share, prev_wave_mean, prev_n "
              "FROM training_block ORDER BY target_date, target_block, point_key")


def load_rows(con):
    rows = con.execute(SELECT_SQL).fetchall()
    df = pd.DataFrame(rows, columns=["point_key", "target_date", "target_block", "target_share", "prev_share", "prev_wave_mean", "prev_n"])
    df["day"] = pd.to_datetime(df["target_date"])
    return df


def split(df):
    test_start = df["day"].max() - pd.Timedelta(days=TEST_DAYS - 1)
    return df[df["day"] < test_start].copy(), df[df["day"] >= test_start].copy()


def development_folds(train):
    """The last DEV_FOLDS origins of the TRAINING rows, each with the rows before it (the pattern of the Week 11 lab)."""
    end = train["day"].max() + pd.Timedelta(days=1)
    for k in range(DEV_FOLDS, 0, -1):
        start = end - pd.Timedelta(days=DEV_DAYS * k)
        fit, check = train[train["day"] < start], train[(train["day"] >= start) & (train["day"] < start + pd.Timedelta(days=DEV_DAYS))]
        if len(fit) >= MIN_FIT_ROWS and len(check) > 0:
            yield fit, check


def mae(y, pred):
    return float(np.mean(np.abs(np.asarray(y, float) - np.asarray(pred, float))))


def point_mean_baseline(fit, rows):
    level = fit.groupby("point_key")["target_share"].mean()
    return rows["point_key"].map(level).fillna(fit["target_share"].mean()).to_numpy()


def persistence_baseline(rows):
    return rows["prev_share"].to_numpy()


def fit_model(rows, alpha):
    return Pipeline([("model", BaselineAdjusted(alpha=alpha))]).fit(rows[RAW_COLUMNS], rows["target_share"])


def choose_alpha(train):
    """The mean MAE over the development origins, each model fitted only on the rows before its origin. Ties go to the stronger penalty."""
    folds = list(development_folds(train))
    scores = {a: float(np.mean([mae(c["target_share"], fit_model(f, a).predict(c[RAW_COLUMNS])) for f, c in folds])) for a in ALPHAS}
    base = {"point_training_mean": float(np.mean([mae(c["target_share"], point_mean_baseline(f, c)) for f, c in folds])),
            "persistence": float(np.mean([mae(c["target_share"], persistence_baseline(c)) for f, c in folds]))}
    return min(scores, key=lambda a: (round(scores[a], 12), -a)), scores, base, len(folds)


def paired_bootstrap(units, err_model, err_baseline):
    """MAE(model) - MAE(baseline), resampling whole days. Negative = the model's error is lower."""
    rng = np.random.default_rng(BOOT_SEED)
    d = pd.DataFrame({"a": np.asarray(err_model), "b": np.asarray(err_baseline), "u": np.asarray(units)})
    sums, counts = d.groupby("u")[["a", "b"]].sum(), d.groupby("u").size()
    idx = np.arange(len(sums))
    diffs = []
    for _ in range(BOOT_N):
        s = rng.choice(idx, len(idx), replace=True)
        diffs.append((sums["a"].to_numpy()[s].sum() - sums["b"].to_numpy()[s].sum()) / counts.to_numpy()[s].sum())
    low, high = np.percentile(diffs, [2.5, 97.5])
    return float(d["a"].mean() - d["b"].mean()), float(low), float(high)


def ceiling(train):
    """phi: how much of a block's deviation from its point's normal carries over to the next block, on the training rows only."""
    level = train.groupby("point_key")["target_share"].mean()
    today = train["target_share"] - train["point_key"].map(level)
    before = train["prev_share"] - train["point_key"].map(level)
    phi = float(np.corrcoef(today, before)[0, 1])
    r_wave = float(np.corrcoef(train["prev_wave_mean"], today)[0, 1])
    return phi, float(np.sqrt(1 - phi ** 2)), r_wave


def coefficient_spread(train, alpha):
    """Leave one training day out, refit: do the coefficients move when a few rows are removed?"""
    fits = [fit_model(train[train["day"] != d], alpha).named_steps["model"].coef_ for d in sorted(train["day"].unique())]
    return {f: [round(min(c[f] for c in fits), 4), round(max(c[f] for c in fits), 4)] for f in FEATURES}


def r4(x):
    return round(float(x), 4)


def run(db_path=None, run_id=None, out=print):
    con = connect(db_path)
    try:
        df = load_rows(con)
    finally:
        con.close()
    run_id = run_id or "manual (not started by run_pipeline.py)"
    if len(df) == 0 or len(split(df)[0]) < MIN_TRAIN or len(split(df)[1]) < MIN_TEST:
        n_train, n_test = (len(split(df)[0]), len(split(df)[1])) if len(df) else (0, 0)
        out("NOT ENOUGH ROWS: %d training and %d test rows (need %d and %d). No model was trained and the previous card was kept." % (n_train, n_test, MIN_TRAIN, MIN_TEST))
        out("STATUS: SKIPPED (insufficient data; this is a finding, not a pipeline failure)")
        return 0
    train, test = split(df)
    alpha, dev_scores, dev_baselines, n_folds = choose_alpha(train)
    best_baseline = min(dev_baselines, key=dev_baselines.get)
    model = fit_model(train, alpha)                                  # the final fit: all training rows, the chosen setting
    inner = model.named_steps["model"]

    pred_train, pred_test = model.predict(train[RAW_COLUMNS]), model.predict(test[RAW_COLUMNS])
    fell_back = int(inner.fell_back_.sum())                          # of the test rows (the last predict call)
    base_test = {"point_training_mean": point_mean_baseline(train, test), "persistence": persistence_baseline(test)}
    base_train = {"point_training_mean": point_mean_baseline(train, train), "persistence": persistence_baseline(train)}
    y_test, y_train = test["target_share"].to_numpy(), train["target_share"].to_numpy()
    metrics = {"metric": "MAE of the waiting share", "model": r4(mae(y_test, pred_test)),
               **{k: r4(mae(y_test, v)) for k, v in base_test.items()}}
    train_mae = {"model": r4(mae(y_train, pred_train)), **{k: r4(mae(y_train, v)) for k, v in base_train.items()}}

    diffs = {}
    for name, base in base_test.items():
        d, lo, hi = paired_bootstrap(test["target_date"], np.abs(y_test - pred_test), np.abs(y_test - base))
        diffs[name] = {"difference": r4(d), "low": r4(lo), "high": r4(hi)}
    best = diffs[best_baseline]
    phi, ceiling_ratio, r_wave = ceiling(train)
    level_mae = metrics["point_training_mean"]
    n_days = int(test["target_date"].nunique())

    card = {
        "target": "share of waiting positions (sog < 0.5 kn) among the trusted positions within 0.5 degrees of the point whose wave height is known, in one local 6-hour block; only blocks with at least 10 such positions have a target",
        "unit": "one row = one marine point in one local 6-hour block (Europe/Istanbul) whose previous block is also valid",
        "prediction_time": "the end of the previous block; horizon one block (6 hours)",
        "built_from_run_id": run_id,
        "training_window": [train["target_date"].min(), train["target_date"].max()],
        "training_entities": sorted(int(p) for p in train["point_key"].unique()),
        "test_window": [test["target_date"].min(), test["target_date"].max()],
        "test_entities": sorted(int(p) for p in test["point_key"].unique()),
        "rows": {"training": int(len(train)), "test": int(len(test)), "test_days": n_days},
        "features": FEATURES + ["(point_key and prev_share are used to build prev_anom; target_block builds blk_1..blk_3)"],
        "model": "Pipeline[BaselineAdjusted]: the target as an anomaly from the point's training mean, StandardScaler + Ridge on [anomaly of the previous block, wave of the previous block, block of the day], prediction clipped to [0, 1]",
        "settings": {"alpha": alpha},
        "settings_chosen_by": "alpha from %s: the lowest mean MAE over %d rolling origins inside the training rows (each origin checks the next %d days and is fitted on the rows before it; ties go to the larger alpha); the test days were not used" % (list(ALPHAS), n_folds, DEV_DAYS),
        "development_scores": {str(a): r4(s) for a, s in dev_scores.items()},
        "development_baselines": {k: r4(v) for k, v in dev_baselines.items()},
        "baselines": {"point_training_mean": {"definition": "the mean target of each point over the training rows (overall mean for an unseen point)",
                                              "values": {str(int(k)): r4(v) for k, v in sorted(train.groupby("point_key")["target_share"].mean().items())}},
                      "persistence": {"definition": "the waiting share of the previous block (prev_share)"}},
        "best_baseline": best_baseline,
        "best_baseline_chosen_by": "the lower mean MAE over the same development origins (training rows only)",
        "metrics": metrics,
        "training_metrics": train_mae,
        "uncertainty": "model - %s, paired bootstrap over the %d test days, %s resamples: %.4f [%.4f, %.4f]" % (
            best_baseline, n_days, format(BOOT_N, ","), best["difference"], best["low"], best["high"]),
        "differences": diffs,
        "ceiling": {"phi": r4(phi), "sqrt_1_minus_phi2": r4(ceiling_ratio),
                    "best_possible_mae_vs_level_baseline": r4(ceiling_ratio * level_mae),
                    "corr_wave_with_anomaly": r4(r_wave),
                    "note": "phi and the correlation are computed on the training rows only"},
        "coefficients": {k: r4(v) for k, v in inner.coef_.items()},
        "coefficient_range_leave_one_day_out": coefficient_spread(train, alpha),
        "guard": "fall back to the point's training mean when the previous block's wave lies outside its training range or the point was not seen in training; %d of %d test rows fell back (metrics and interval are of the guarded model)" % (fell_back, len(test)),
        "known_limits": "about %d independent days of data and %d test days: intervals are wide; only points %s have enough positions; AIS is collected for about 10 minutes of each hour, so a block is a sample of its vessels; the wave feature is the latest stored value, not the value known at the prediction time; blocks with fewer than 10 positions have no target, so the model says nothing about quiet periods" % (
            df["day"].nunique(), n_days, ", ".join(str(p) for p in sorted(int(x) for x in df["point_key"].unique()))),
        "random_seed": BOOT_SEED,
    }
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    joblib.dump(model, MODELS_DIR / (NAME + ".joblib"))
    (MODELS_DIR / (NAME + ".json")).write_text(json.dumps(card, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    out("model: alpha %s chosen on %d rolling origins of the training rows (%d training rows, %d test rows over %d days)" % (alpha, n_folds, len(train), len(test), n_days))
    out("test MAE: model %.4f | point training mean %.4f | persistence %.4f" % (metrics["model"], metrics["point_training_mean"], metrics["persistence"]))
    out("model - %s: %s" % (best_baseline, card["uncertainty"].split(": ", 1)[1]))
    out("ceiling: phi %.2f, the best possible MAE is about %.0f%% of the level baseline's; guard: %d test rows fell back" % (phi, 100 * ceiling_ratio, fell_back))
    out("wrote %s and %s" % (MODELS_DIR / (NAME + ".joblib"), MODELS_DIR / (NAME + ".json")))
    out("STATUS: COMPLETE")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db")
    ap.add_argument("--run-time", help="the pipeline's clock (accepted; training needs no clock)")
    ap.add_argument("--run-id", help="the run_id of the pipeline run that built the training table (passed in by the runner)")
    args = ap.parse_args()
    return run(args.db, args.run_id)


if __name__ == "__main__":
    sys.exit(main())
