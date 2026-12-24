import glob
import json
import os
from datetime import UTC, datetime

import geopandas as gpd
import joblib
import matplotlib.pyplot as plt
import numpy as np
from sklearn.cluster import KMeans
from sklearn.metrics import davies_bouldin_score, silhouette_score
from sklearn.preprocessing import StandardScaler

from config_loader import load_config
from data_validation import calcola_sha256_file, valida_geodataframe

CFG = load_config()
TARGET_CRS_EPSG = int(CFG["crs"]["target_epsg"])
DEFAULT_DATASET_PATH = CFG["paths"]["default_dataset"]

PESO_AREA = float(CFG["mcda"]["peso_area"])
PESO_COMPATTEZZA = float(CFG["mcda"]["peso_compattezza"])

AREA_MIN_CFG = float(CFG["soglie"]["area_min"])
AREA_MAX_CFG = float(CFG["soglie"]["area_max"])
SOGLIA_COMPATTEZZA = float(CFG["soglie"]["soglia_compattezza"])

MIN_SILHOUETTE = float(os.getenv("MIN_SILHOUETTE", CFG["training"]["min_silhouette"]))
N_CLUSTERS = int(CFG["training"]["n_clusters"])
MIN_CLUSTER_SIZE = int(CFG["training"]["min_cluster_size"])
PERCENTILE_AREA_MAX = float(CFG["training"]["percentile_area_max"])
RANDOM_STATE = int(CFG["training"]["random_state"])

MLFLOW_TRACKING_URI = os.getenv(
    "MLFLOW_TRACKING_URI", CFG["mlflow"]["tracking_uri"]
)
MLFLOW_EXPERIMENT = os.getenv(
    "MLFLOW_EXPERIMENT", CFG["mlflow"]["experiment_name"]
)


def seleziona_dataset() -> str:
    """Preferisce data/raw/dataset_comune_target.geojson per coerenza in CI/CD."""
    if os.path.exists(DEFAULT_DATASET_PATH):
        return DEFAULT_DATASET_PATH

    lista_file = sorted(glob.glob(os.path.join("data", "raw", "*.geojson")))
    if not lista_file:
        raise FileNotFoundError(
            "Errore: nessun file GeoJSON trovato nella cartella data/raw/"
        )
    if len(lista_file) > 1:
        print(
            "Avviso: trovati piu file GeoJSON senza dataset_comune_target.geojson; "
            "uso il piu recente per mtime."
        )
        return max(lista_file, key=os.path.getmtime)
    return lista_file[0]


def armonizza_crs(gdf: gpd.GeoDataFrame, target_epsg: int = TARGET_CRS_EPSG):
    """Riproietta in EPSG:3035 solo se il CRS sorgente e dichiarato e diverso."""
    if gdf.crs is None:
        raise ValueError(
            "Il file GeoJSON non dichiara un CRS. "
            "Esportalo da QGIS in EPSG:3035 con opzione RFC7946=NO."
        )
    epsg_attuale = gdf.crs.to_epsg()
    if epsg_attuale != target_epsg:
        print(f"Riproiezione da EPSG:{epsg_attuale} a EPSG:{target_epsg}...")
        return gdf.to_crs(epsg=target_epsg)
    print(f"CRS confermato: EPSG:{target_epsg}")
    return gdf


def assegna_etichette_semantiche(
    labels: np.ndarray,
    area_series: np.ndarray,
    comp_series: np.ndarray,
    area_min: float,
    area_max: float,
    peso_area: float = PESO_AREA,
    peso_compattezza: float = PESO_COMPATTEZZA,
) -> dict:
    """Ordina i cluster per suitability media MCDA (evita label flip al cambio seed)."""
    somma_pesi = peso_area + peso_compattezza
    p_area = peso_area / somma_pesi if somma_pesi > 0 else 0.5
    p_comp = peso_compattezza / somma_pesi if somma_pesi > 0 else 0.5

    denom = area_max - area_min
    area_norm = (
        np.clip((area_series - area_min) / denom, 0.0, 1.0)
        if denom > 0
        else np.zeros(len(area_series))
    )
    score_proxy = (p_area * area_norm + p_comp * comp_series) * 100.0

    medie = []
    for cid in sorted({int(x) for x in labels}):
        mask = labels == cid
        medie.append((cid, float(score_proxy[mask].mean())))

    medie_ordinate = sorted(medie, key=lambda x: x[1])
    nomi_base = (
        ["Priorita Bassa", "Priorita Media", "Priorita Alta"]
        if len(medie_ordinate) == 3
        else [f"Priorita Livello {i + 1}" for i in range(len(medie_ordinate))]
    )
    return {str(cid): nomi_base[idx] for idx, (cid, _) in enumerate(medie_ordinate)}


def build_feature_baseline(
    df: gpd.GeoDataFrame, feature_cols: list[str], n_bins: int = 10
) -> dict:
    """Costruisce bin (PSI) e campione (KS-test) di riferimento per drift monitoring."""
    baseline = {}
    for col in feature_cols:
        values = df[col].dropna().to_numpy(dtype=float)
        quantiles = np.linspace(0, 1, n_bins + 1)
        edges = np.unique(np.quantile(values, quantiles))
        if len(edges) < 2:
            edges = np.array([values.min(), values.max() + 1e-6])
        counts, _ = np.histogram(values, bins=edges)
        props = counts / max(counts.sum(), 1)
        baseline[col] = {
            "bin_edges": [round(float(x), 6) for x in edges],
            "bin_proportions": [round(float(x), 6) for x in props],
            "sample": [round(float(x), 4) for x in values[: min(len(values), 500)]],
            "mean": round(float(values.mean()), 4),
            "std": round(float(values.std()), 4),
        }
    return baseline


def main():
    file_target = seleziona_dataset()
    dataset_sha256 = calcola_sha256_file(file_target)
    print(f"File rilevato: {file_target} (sha256: {dataset_sha256[:12]}...)")

    gdf = gpd.read_file(file_target)
    gdf = armonizza_crs(gdf, TARGET_CRS_EPSG)

    # Data Validation Gate (Pandera + topologia)
    gdf_validato, report_dati = valida_geodataframe(
        gdf, target_epsg=TARGET_CRS_EPSG, soglia_area_min=0.0
    )
    print(f"Validazione Pandera superata: {report_dati}")

    # Bonifica sliver polygons
    gdf_valido = gdf_validato[gdf_validato["compattezza"] > SOGLIA_COMPATTEZZA].copy()
    n_scartati = len(gdf_validato) - len(gdf_valido)
    print(
        f"Lotti totali: {len(gdf_validato)} | Validi (compattezza > {SOGLIA_COMPATTEZZA}): "
        f"{len(gdf_valido)} | Scartati: {n_scartati}"
    )
    if len(gdf_valido) < N_CLUSTERS * MIN_CLUSTER_SIZE:
        raise ValueError(
            f"Dati insufficienti ({len(gdf_valido)}) per {N_CLUSTERS} cluster."
        )

    area_min = float(gdf_valido["area_mq"].min())
    area_max = float(gdf_valido["area_mq"].quantile(PERCENTILE_AREA_MAX))
    area_max_assoluta = float(gdf_valido["area_mq"].max())
    if area_max <= area_min:
        area_max = area_max_assoluta

    X = gdf_valido[["area_mq", "compattezza"]].copy()
    scaler = StandardScaler()
    X_scaled = scaler.fit_transform(X)

    kmeans = KMeans(n_clusters=N_CLUSTERS, random_state=RANDOM_STATE, n_init=10)
    labels = kmeans.fit_predict(X_scaled)
    gdf_valido["cluster"] = labels

    sil_score = float(silhouette_score(X_scaled, labels))
    db_score = float(davies_bouldin_score(X_scaled, labels))
    cluster_counts = {
        str(k): int((labels == k).sum()) for k in sorted({int(x) for x in labels})
    }
    cluster_labels = assegna_etichette_semantiche(
        labels,
        gdf_valido["area_mq"].to_numpy(),
        gdf_valido["compattezza"].to_numpy(),
        area_min,
        area_max,
        peso_area=PESO_AREA,
        peso_compattezza=PESO_COMPATTEZZA,
    )

    print(
        f"Metriche clustering -> silhouette: {sil_score:.4f} | "
        f"davies_bouldin: {db_score:.4f} | inertia: {kmeans.inertia_:.2f} | "
        f"counts: {cluster_counts}"
    )

    min_count = min(cluster_counts.values())
    gate_ok = sil_score >= MIN_SILHOUETTE and min_count >= MIN_CLUSTER_SIZE
    model_version = datetime.now(UTC).strftime("v%Y%m%dT%H%M%SZ")

    # Salva configurazione e baseline solo se il gate passa (prima di loggarli)
    mlflow_run_id = None
    try:
        import mlflow
        import mlflow.sklearn

        mlflow.set_tracking_uri(MLFLOW_TRACKING_URI)
        mlflow.set_experiment(MLFLOW_EXPERIMENT)
        with mlflow.start_run(run_name=f"kmeans_{model_version}") as run:
            mlflow_run_id = run.info.run_id
            mlflow.log_params(
                {
                    "n_clusters": N_CLUSTERS,
                    "random_state": RANDOM_STATE,
                    "n_init": 10,
                    "peso_area": PESO_AREA,
                    "peso_compattezza": PESO_COMPATTEZZA,
                    "soglia_compattezza": SOGLIA_COMPATTEZZA,
                    "percentile_area_max": PERCENTILE_AREA_MAX,
                    "crs": f"EPSG:{TARGET_CRS_EPSG}",
                    "dataset_file": os.path.basename(file_target),
                    "dataset_sha256": dataset_sha256,
                }
            )
            mlflow.log_metrics(
                {
                    "silhouette_score": sil_score,
                    "davies_bouldin_score": db_score,
                    "inertia": float(kmeans.inertia_),
                    "n_lotti_validi": float(len(gdf_valido)),
                    "n_lotti_scartati": float(n_scartati),
                    "geometrie_duplicate": float(report_dati["geometrie_duplicate"]),
                }
            )
            mlflow.set_tag("quality_gate_passed", str(gate_ok))
            if not gate_ok:
                raise RuntimeError(
                    f"Quality Gate fallito: silhouette={sil_score:.4f} (min {MIN_SILHOUETTE}), "
                    f"min_cluster_size={min_count} (min {MIN_CLUSTER_SIZE})."
                )
            kmeans_info = mlflow.sklearn.log_model(kmeans, artifact_path="kmeans_model")
            scaler_info = mlflow.sklearn.log_model(scaler, artifact_path="scaler")
            mlflow.set_tag("model_uri", kmeans_info.model_uri)
            mlflow.set_tag("scaler_uri", scaler_info.model_uri)
            mlflow.log_artifact("config.yaml")
    except ImportError:
        print("Avviso: MLflow non installato; salto il tracking esperimenti.")
        if not gate_ok:
            raise RuntimeError(
                f"Quality Gate fallito: silhouette={sil_score:.4f} (min {MIN_SILHOUETTE}), "
                f"min_cluster_size={min_count} (min {MIN_CLUSTER_SIZE})."
            )

    # Salvataggio artefatti solo dopo il superamento del Quality Gate
    os.makedirs("models", exist_ok=True)
    joblib.dump(kmeans, "models/kmeans_model.pkl")
    joblib.dump(scaler, "models/scaler.pkl")

    config = {
        "MODEL_VERSION": mlflow_run_id[:8] if mlflow_run_id else model_version,
        "MLFLOW_RUN_ID": mlflow_run_id,
        "DATASET_SHA256": dataset_sha256,
        "COMUNE_TARGET": os.path.basename(file_target),
        "CRS": f"EPSG:{TARGET_CRS_EPSG}",
        "PESO_AREA": PESO_AREA,
        "PESO_COMPATTEZZA": PESO_COMPATTEZZA,
        "AREA_MIN": round(area_min, 2),
        "AREA_MAX": round(area_max, 2),
        "AREA_MAX_ASSOLUTA": round(area_max_assoluta, 2),
        "PERCENTILE_AREA_MAX": PERCENTILE_AREA_MAX,
        "SOGLIA_COMPATTEZZA": SOGLIA_COMPATTEZZA,
        "NUM_LOTTI_VALIDI": len(gdf_valido),
        "NUM_LOTTI_SCARTATI": int(n_scartati),
        "SILHOUETTE_SCORE": round(sil_score, 4),
        "DAVIES_BOULDIN_SCORE": round(db_score, 4),
        "CLUSTER_LABELS": cluster_labels,
        "CLUSTER_COUNTS": cluster_counts,
        "BASELINE_QUANTILES": {
            "area_mq": {
                "p25": round(float(gdf_valido["area_mq"].quantile(0.25)), 2),
                "p50": round(float(gdf_valido["area_mq"].quantile(0.50)), 2),
                "p75": round(float(gdf_valido["area_mq"].quantile(0.75)), 2),
                "p95": round(area_max, 2),
            },
            "compattezza": {
                "p25": round(float(gdf_valido["compattezza"].quantile(0.25)), 4),
                "p50": round(float(gdf_valido["compattezza"].quantile(0.50)), 4),
                "p75": round(float(gdf_valido["compattezza"].quantile(0.75)), 4),
            },
        },
        "BASELINE": build_feature_baseline(gdf_valido, ["area_mq", "compattezza"]),
    }
    with open("config_modello.json", "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)

    plt.figure(figsize=(10, 6))
    for cid_str, label_name in cluster_labels.items():
        cid = int(cid_str)
        subset = gdf_valido[gdf_valido["cluster"] == cid]
        plt.scatter(
            subset["area_mq"],
            subset["compattezza"],
            label=f"{label_name} (n={len(subset)})",
            s=50,
            alpha=0.75,
        )
    plt.title(
        f"ESDA Clustering (Silhouette={sil_score:.3f}, DB={db_score:.3f})",
        fontsize=13,
    )
    plt.xlabel("Estensione (Area mq)", fontsize=11)
    plt.ylabel("Indice di Compattezza", fontsize=11)
    plt.legend()
    plt.grid(True, linestyle="--", alpha=0.6)
    plt.tight_layout()
    plt.savefig("scatter_plot_esda.png")
    plt.close()

    print(
        f"Promozione completata ({config['MODEL_VERSION']}). "
        f"Etichette cluster: {cluster_labels}"
    )


if __name__ == "__main__":
    main()