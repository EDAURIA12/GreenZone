import json
import os
import sys

import numpy as np
import pandas as pd
from scipy.stats import ks_2samp
from sqlalchemy import create_engine, text

PSI_WARN = 0.10
PSI_ALERT = 0.25
KS_ALPHA = 0.05
MIN_SAMPLES = int(os.getenv("DRIFT_MIN_SAMPLES", "30"))


def compute_psi(
    expected_props: np.ndarray, actual_values: np.ndarray, bin_edges: np.ndarray
) -> float:
    """Calcola il Population Stability Index (PSI) con smoothing anti-zero."""
    actual_counts, _ = np.histogram(actual_values, bins=bin_edges)
    actual_props = actual_counts / max(actual_counts.sum(), 1)

    eps = 1e-6
    exp_s = np.clip(expected_props, eps, None)
    act_s = np.clip(actual_props, eps, None)
    exp_s /= exp_s.sum()
    act_s /= act_s.sum()

    return float(np.sum((act_s - exp_s) * np.log(act_s / exp_s)))


def main() -> int:
    db_url = os.getenv(
        "DB_URL",
        os.getenv(
            "DATABASE_URL",
            "postgresql://admin:segreta@localhost:5432/greenzone",
        ),
    )
    if db_url.startswith("postgresql://"):
        db_url = db_url.replace("postgresql://", "postgresql+psycopg://", 1)

    log_table = os.getenv("LOG_TABLE", "prediction_logs")
    config_path = os.getenv("MODEL_CONFIG_PATH", "config/config_modello.json")
    window_days = int(os.getenv("DRIFT_WINDOW_DAYS", "30"))

    with open(config_path, "r", encoding="utf-8") as f:
        model_cfg = json.load(f)

    baseline = model_cfg.get("BASELINE", {})
    if not baseline:
        print("Nessuna chiave BASELINE trovata in config_modello.json.", file=sys.stderr)
        return 1

    engine = create_engine(db_url, pool_pre_ping=True)
    query = text(
        f"SELECT area_mq, compattezza FROM {log_table} "  # nosec B608
        "WHERE created_at >= NOW() - (:days || ' days')::interval"
    )
    with engine.connect() as conn:
        df_prod = pd.read_sql(query, conn, params={"days": window_days})

    if len(df_prod) < MIN_SAMPLES:
        print(
            f"Campione insufficiente per drift check "
            f"({len(df_prod)} righe, min {MIN_SAMPLES})."
        )
        return 0

    drift_detected = False
    for feature, ref in baseline.items():
        if feature not in df_prod.columns:
            continue

        prod_vals = df_prod[feature].dropna().to_numpy(dtype=float)
        if len(prod_vals) < MIN_SAMPLES:
            continue

        ref_sample = np.asarray(ref["sample"], dtype=float)
        bin_edges = np.asarray(ref["bin_edges"], dtype=float)
        bin_props = np.asarray(ref["bin_proportions"], dtype=float)

        ks_stat, ks_pval = ks_2samp(ref_sample, prod_vals)
        psi = compute_psi(bin_props, prod_vals, bin_edges)

        status = "OK"
        if psi >= PSI_ALERT or ks_pval < KS_ALPHA:
            status = "DRIFT"
            drift_detected = True
        elif psi >= PSI_WARN:
            status = "WARN"

        print(
            f"[{status}] {feature:12s} | PSI={psi:.4f} | "
            f"KS={ks_stat:.4f} (p={ks_pval:.4g}) | n={len(prod_vals)}"
        )

    return 2 if drift_detected else 0


if __name__ == "__main__":
    raise SystemExit(main())