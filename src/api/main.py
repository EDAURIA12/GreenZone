import html
import json
import logging
import math
import os
import re
from contextlib import asynccontextmanager

import folium
import geopandas as gpd
import joblib
import numpy as np
import pandas as pd
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from src.core.config_loader import load_config

logger = logging.getLogger(__name__)
os.makedirs("maps", exist_ok=True)

CFG = load_config()
TARGET_CRS_EPSG = int(CFG["crs"]["target_epsg"])
PESO_AREA_DEFAULT = float(CFG["mcda"]["peso_area"])
PESO_COMP_DEFAULT = float(CFG["mcda"]["peso_compattezza"])

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _valida_identificatore_sql(nome: str, var_name: str) -> str:
    if not _IDENT_RE.fullmatch(nome):
        raise ValueError(f"Identificatore SQL non valido per {var_name}: {nome!r}")
    return nome


DB_URL = os.getenv("DB_URL", "").strip()
if DB_URL.startswith("postgresql://"):
    DB_URL = DB_URL.replace("postgresql://", "postgresql+psycopg://", 1)
engine = create_engine(DB_URL, pool_pre_ping=True) if DB_URL else None

TARGET_TABLE = _valida_identificatore_sql(
    os.getenv("TARGET_TABLE", "lotti_valutati"), "TARGET_TABLE"
)
LOG_TABLE = _valida_identificatore_sql(
    os.getenv("LOG_TABLE", "prediction_logs"), "LOG_TABLE"
)
CONFIG_FILE = os.path.join("config", "config_modello.json")
MODEL_PATH = os.path.join("models", "kmeans_model.pkl")
SCALER_PATH = os.path.join("models", "scaler.pkl")

DEFAULT_CONFIG = {
    "MODEL_VERSION": "unversioned",
    "AREA_MIN": float(CFG["soglie"]["area_min"]),
    "AREA_MAX": float(CFG["soglie"]["area_max"]),
    "AREA_MAX_ASSOLUTA": float(CFG["soglie"]["area_max"]) * 2.0,
    "SOGLIA_COMPATTEZZA": float(CFG["soglie"]["soglia_compattezza"]),
    "PESO_AREA": PESO_AREA_DEFAULT,
    "PESO_COMPATTEZZA": PESO_COMP_DEFAULT,
    "CLUSTER_LABELS": {},
}

_config_cache = {"mtime": None, "data": DEFAULT_CONFIG.copy()}
_model_cache = {"mtime": None, "kmeans": None, "scaler": None}


def init_prediction_logs() -> bool:
    """Crea la tabella prediction_logs in PostGIS (senza PII ne indirizzi IP)."""
    if engine is None:
        logger.info("DB_URL non configurato; salto inizializzazione %s.", LOG_TABLE)
        return False

    ddl_sql = (
        f"CREATE TABLE IF NOT EXISTS {LOG_TABLE} ("
        " id BIGSERIAL PRIMARY KEY,"
        " created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),"
        " endpoint TEXT NOT NULL,"
        " id_lotto INTEGER,"
        " area_mq DOUBLE PRECISION NOT NULL,"
        " compattezza DOUBLE PRECISION NOT NULL,"
        " peso_area DOUBLE PRECISION NOT NULL,"
        " peso_compattezza DOUBLE PRECISION NOT NULL,"
        " suitability_score DOUBLE PRECISION NOT NULL,"
        " cluster_id INTEGER,"
        " cluster_label TEXT,"
        " distanza_centroide DOUBLE PRECISION,"
        " is_ood BOOLEAN NOT NULL DEFAULT FALSE,"
        " model_version TEXT"
        ");"
    )
    ddl = text(ddl_sql)
    try:
        with engine.begin() as conn:
            conn.execute(ddl)
        return True
    except SQLAlchemyError as e:
        logger.warning("Impossibile inizializzare %s: %s", LOG_TABLE, e)
        return False


def registra_predizione(
    endpoint: str,
    area_mq: float,
    compattezza: float,
    peso_area: float,
    peso_compattezza: float,
    score: float,
    cluster_id,
    cluster_label,
    distanza_centroide,
    is_ood: bool,
    model_version: str,
    id_lotto=None,
) -> None:
    """Log best-effort delle inferenze per monitoring/drift (non blocca l'API)."""
    if engine is None:
        return

    insert_str = (
        f"INSERT INTO {LOG_TABLE} ("  # nosec B608
        " endpoint, id_lotto, area_mq, compattezza, peso_area, peso_compattezza,"
        " suitability_score, cluster_id, cluster_label, distanza_centroide,"
        " is_ood, model_version"
        ") VALUES ("
        " :endpoint, :id_lotto, :area_mq, :compattezza, :peso_area, :peso_compattezza,"
        " :score, :cluster_id, :cluster_label, :distanza_centroide,"
        " :is_ood, :model_version"
        ");"
    )
    insert_sql = text(insert_str)
    try:
        with engine.begin() as conn:
            conn.execute(
                insert_sql,
                {
                    "endpoint": endpoint,
                    "id_lotto": id_lotto,
                    "area_mq": area_mq,
                    "compattezza": compattezza,
                    "peso_area": peso_area,
                    "peso_compattezza": peso_compattezza,
                    "score": score,
                    "cluster_id": cluster_id,
                    "cluster_label": cluster_label,
                    "distanza_centroide": distanza_centroide,
                    "is_ood": is_ood,
                    "model_version": model_version,
                },
            )
    except SQLAlchemyError as e:
        logger.warning("Impossibile registrare la predizione in %s: %s", LOG_TABLE, e)


def carica_config() -> dict:
    try:
        mtime = os.path.getmtime(CONFIG_FILE)
        if _config_cache["mtime"] != mtime:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                dati = json.load(f)
            merged = DEFAULT_CONFIG.copy()
            merged.update(dati)
            merged["AREA_MIN"] = float(merged["AREA_MIN"])
            merged["AREA_MAX"] = float(merged["AREA_MAX"])
            merged["AREA_MAX_ASSOLUTA"] = float(
                merged.get("AREA_MAX_ASSOLUTA", merged["AREA_MAX"])
            )
            merged["SOGLIA_COMPATTEZZA"] = float(
                merged.get("SOGLIA_COMPATTEZZA", CFG["soglie"]["soglia_compattezza"])
            )
            merged["PESO_AREA"] = float(merged.get("PESO_AREA", PESO_AREA_DEFAULT))
            merged["PESO_COMPATTEZZA"] = float(
                merged.get("PESO_COMPATTEZZA", PESO_COMP_DEFAULT)
            )
            _config_cache["data"] = merged
            _config_cache["mtime"] = mtime
    except FileNotFoundError:
        _config_cache["data"] = DEFAULT_CONFIG.copy()
        _config_cache["mtime"] = None
    return _config_cache["data"]


def carica_modelli():
    """Carica kmeans_model.pkl e scaler.pkl con reload automatico se aggiornati."""
    if not (os.path.exists(MODEL_PATH) and os.path.exists(SCALER_PATH)):
        return None, None
    mtime = (os.path.getmtime(MODEL_PATH), os.path.getmtime(SCALER_PATH))
    if _model_cache["mtime"] != mtime:
        _model_cache["kmeans"] = joblib.load(MODEL_PATH)
        _model_cache["scaler"] = joblib.load(SCALER_PATH)
        _model_cache["mtime"] = mtime
    return _model_cache["kmeans"], _model_cache["scaler"]


def normalizza_area(area_mq: float, area_min: float, area_max: float) -> float:
    if area_max <= area_min:
        return 0.0
    return max(0.0, min((area_mq - area_min) / (area_max - area_min), 1.0))


def calcola_score_e_breakdown(
    area_norm: float,
    compattezza: float,
    peso_area: float,
    peso_compattezza: float,
) -> tuple[float, float, float]:
    somma_pesi = peso_area + peso_compattezza
    if somma_pesi <= 0:
        return 0.0, 0.0, 0.0
    p_area = peso_area / somma_pesi
    p_comp = peso_compattezza / somma_pesi
    contr_area = round(area_norm * p_area * 100.0, 2)
    contr_comp = round(compattezza * p_comp * 100.0, 2)
    score_tot = round(((area_norm * p_area) + (compattezza * p_comp)) * 100.0, 2)
    return score_tot, contr_area, contr_comp


def valuta_ood(area_mq: float, compattezza: float, cfg: dict) -> tuple[bool, list[str]]:
    """Individua input fuori dal dominio visto in addestramento."""
    motivi = []
    if area_mq < cfg["AREA_MIN"]:
        motivi.append("area_sotto_minimo_training")
    if area_mq > cfg["AREA_MAX_ASSOLUTA"]:
        motivi.append("area_oltre_massimo_training")
    if compattezza <= cfg["SOGLIA_COMPATTEZZA"]:
        motivi.append("compattezza_sotto_soglia_sliver")
    return len(motivi) > 0, motivi


def predici_cluster(area_mq: float, compattezza: float, cfg: dict) -> dict:
    """Usa K-Means e StandardScaler salvati per classificare il lotto."""
    kmeans, scaler = carica_modelli()
    if kmeans is None or scaler is None:
        return {"cluster_id": None, "cluster_label": None, "distanza_centroide": None}
    X_df = pd.DataFrame([[area_mq, compattezza]], columns=["area_mq", "compattezza"])
    X_scaled = scaler.transform(X_df)
    cid = int(kmeans.predict(X_scaled)[0])
    centroide = kmeans.cluster_centers_[cid]
    dist = float(np.linalg.norm(X_scaled[0] - centroide))
    label = cfg.get("CLUSTER_LABELS", {}).get(str(cid), f"Cluster {cid}")
    return {
        "cluster_id": cid,
        "cluster_label": label,
        "distanza_centroide": round(dist, 3),
    }


def sanitizza_comune(comune: str) -> str:
    nome = re.sub(r"[^a-z0-9]+", "_", comune.lower().strip()).strip("_")
    return nome or "target"


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_prediction_logs()
    yield


app = FastAPI(
    title="GreenZone AI - SDSS API",
    description="Motore di Inferenza geospaziale (PostGIS + K-Means + MCDA XAI).",
    version="2.2.0",
    lifespan=lifespan,
)


class LottoInput(BaseModel):
    area_mq: float = Field(..., ge=0)
    compattezza: float = Field(..., ge=0, le=1)
    peso_area: float = Field(default=PESO_AREA_DEFAULT, ge=0)
    peso_compattezza: float = Field(default=PESO_COMP_DEFAULT, ge=0)


@app.get("/health")
def health_check():
    cfg = carica_config()
    kmeans, _ = carica_modelli()
    db_ok = False
    if engine is not None:
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
                db_ok = True
        except SQLAlchemyError as e:
            logger.warning("Database non raggiungibile durante /health: %s", e)

    model_ok = kmeans is not None
    healthy = db_ok and model_ok
    payload = {
        "status": "ok" if healthy else "degraded",
        "database_connected": db_ok,
        "model_loaded": model_ok,
        "model_version": cfg["MODEL_VERSION"],
    }
    return JSONResponse(status_code=200 if healthy else 503, content=payload)


@app.get("/qualita_dati")
def qualita_dati():
    """Interroga PostGIS con funzioni SQL spaziali per controllo qualita e metadati."""
    if engine is None:
        raise HTTPException(
            status_code=503,
            detail="Servizio PostGIS non configurato (DB_URL mancante).",
        )

    query_str = (
        f"SELECT COUNT(*) AS n_lotti, "  # nosec B608
        "SUM(CASE WHEN ST_IsValid(geometry) THEN 0 ELSE 1 END) AS geometrie_invalide, "
        "MIN(ST_SRID(geometry)) AS srid_min, "
        "MAX(ST_SRID(geometry)) AS srid_max, "
        "ROUND(MIN(ST_Area(geometry))::numeric, 2)::float8 AS area_min_mq, "
        "ROUND(MAX(ST_Area(geometry))::numeric, 2)::float8 AS area_max_mq, "
        "ST_Extent(geometry)::text AS bbox_extent "
        f"FROM {TARGET_TABLE};"
    )
    query = text(query_str)
    try:
        with engine.connect() as conn:
            row = conn.execute(query).mappings().first()
        return dict(row) if row else {}
    except SQLAlchemyError as e:
        logger.exception("Errore PostGIS durante /qualita_dati")
        raise HTTPException(
            status_code=503,
            detail="Servizio PostGIS temporaneamente non disponibile.",
        ) from e


@app.post("/valuta_lotto_simulazione")
def valuta_lotto_simulazione(lotto: LottoInput):
    if lotto.peso_area + lotto.peso_compattezza <= 0:
        raise HTTPException(
            status_code=422,
            detail="Almeno uno tra peso_area e peso_compattezza deve essere > 0.",
        )

    cfg = carica_config()
    area_norm = normalizza_area(lotto.area_mq, cfg["AREA_MIN"], cfg["AREA_MAX"])
    score, contr_area, contr_comp = calcola_score_e_breakdown(
        area_norm, lotto.compattezza, lotto.peso_area, lotto.peso_compattezza
    )
    cluster_info = predici_cluster(lotto.area_mq, lotto.compattezza, cfg)
    is_ood, ood_reasons = valuta_ood(lotto.area_mq, lotto.compattezza, cfg)

    registra_predizione(
        endpoint="/valuta_lotto_simulazione",
        area_mq=lotto.area_mq,
        compattezza=lotto.compattezza,
        peso_area=lotto.peso_area,
        peso_compattezza=lotto.peso_compattezza,
        score=score,
        cluster_id=cluster_info["cluster_id"],
        cluster_label=cluster_info["cluster_label"],
        distanza_centroide=cluster_info["distanza_centroide"],
        is_ood=is_ood,
        model_version=cfg["MODEL_VERSION"],
    )

    return {
        "suitability_score_calcolato": score,
        "model_version": cfg["MODEL_VERSION"],
        "cluster": cluster_info,
        "explainability": {
            "contributo_area_pt": contr_area,
            "contributo_compattezza_pt": contr_comp,
            "area_normalizzata": round(area_norm, 3),
            "compattezza": round(lotto.compattezza, 3),
        },
        "monitoring": {
            "is_ood": is_ood,
            "ood_reasons": ood_reasons,
        },
        "dettagli": {
            "area_normalizzata": round(area_norm, 3),
            "compattezza": round(lotto.compattezza, 3),
            "area_min_config": cfg["AREA_MIN"],
            "area_max_config": cfg["AREA_MAX"],
        },
    }


@app.get("/genera_mappa_top10")
def genera_mappa_top10(comune: str = "Target"):
    """Genera la mappa Top 10 sul dataset attivo in PostGIS (comune etichetta titolo/file)."""
    if engine is None:
        raise HTTPException(
            status_code=503,
            detail="Servizio PostGIS non configurato (DB_URL mancante).",
        )

    try:
        cfg = carica_config()
        query = (
            f"SELECT id_lotto, geometry, "  # nosec B608
            "ST_Area(geometry) AS area_mq, "
            "ST_Perimeter(geometry) AS perimetro_m "
            f"FROM {TARGET_TABLE}"
        )
        with engine.connect() as conn:
            gdf = gpd.read_postgis(query, con=conn, geom_col="geometry")

        if gdf.empty:
            raise HTTPException(
                status_code=404,
                detail="Nessun lotto trovato nel database PostGIS.",
            )

        gdf["compattezza"] = gdf.apply(
            lambda row: min(
                (4.0 * math.pi * row["area_mq"]) / (row["perimetro_m"] ** 2), 1.0
            )
            if row["perimetro_m"] > 0
            else 0.0,
            axis=1,
        )
        gdf["area_norm"] = gdf["area_mq"].apply(
            lambda x: normalizza_area(x, cfg["AREA_MIN"], cfg["AREA_MAX"])
        )
        breakdown = gdf.apply(
            lambda row: calcola_score_e_breakdown(
                row["area_norm"],
                row["compattezza"],
                cfg["PESO_AREA"],
                cfg["PESO_COMPATTEZZA"],
            ),
            axis=1,
        )
        gdf["suitability_score"] = [b[0] for b in breakdown]
        gdf["contr_area"] = [b[1] for b in breakdown]
        gdf["contr_comp"] = [b[2] for b in breakdown]

        cluster_preds = gdf.apply(
            lambda row: predici_cluster(row["area_mq"], row["compattezza"], cfg), axis=1
        )
        gdf["cluster_label"] = [c["cluster_label"] or "N/D" for c in cluster_preds]
        gdf["compattezza"] = gdf["compattezza"].round(3)
        gdf["area_mq"] = gdf["area_mq"].round(2)

        top_10_gdf = gdf.sort_values(by="suitability_score", ascending=False).head(10)
        scartati_gdf = gdf.drop(top_10_gdf.index)

        top_10_proj = (
            top_10_gdf.to_crs(epsg=TARGET_CRS_EPSG)
            if top_10_gdf.crs and top_10_gdf.crs.to_epsg() != TARGET_CRS_EPSG
            else top_10_gdf
        )
        centroidi_4326 = gpd.GeoSeries(
            top_10_proj.geometry.centroid, crs=top_10_proj.crs
        ).to_crs(epsg=4326)
        centro_y = float(centroidi_4326.y.mean())
        centro_x = float(centroidi_4326.x.mean())

        if top_10_gdf.crs and top_10_gdf.crs.to_epsg() != 4326:
            top_10_gdf = top_10_gdf.to_crs(epsg=4326)
            if not scartati_gdf.empty:
                scartati_gdf = scartati_gdf.to_crs(epsg=4326)

        mappa = folium.Map(
            location=[centro_y, centro_x],
            zoom_start=13,
            tiles="OpenTopoMap",
            control_scale=True,
        )

        comune_label = html.escape(comune.strip().capitalize())
        titolo_html = (
            '<h3 align="center" style="font-size:19px; font-weight:bold; '
            "font-family:Arial; margin-top:12px; background-color:rgba(255,255,255,0.88); "
            'border-radius:6px; padding:6px; z-index:9999; position:relative;">'
            f"Top 10 Aree Riconvertibili - {comune_label} ({html.escape(cfg['MODEL_VERSION'])})"
            "</h3>"
        )
        mappa.get_root().html.add_child(folium.Element(titolo_html))

        colori_cluster = {
            "Priorita Alta": "#2ca02c",
            "Priorita Media": "#ffbf00",
            "Priorita Bassa": "#7f7f7f",
        }

        if not scartati_gdf.empty:
            folium.GeoJson(
                scartati_gdf,
                name="Altri Lotti (per Cluster K-Means)",
                tooltip=folium.GeoJsonTooltip(
                    fields=["id_lotto", "cluster_label", "suitability_score"],
                    aliases=["ID Lotto:", "Cluster:", "Score MCDA:"],
                    localize=True,
                ),
                style_function=lambda feat: {
                    "fillColor": colori_cluster.get(
                        feat["properties"].get("cluster_label"), "#808080"
                    ),
                    "color": "#444444",
                    "weight": 1,
                    "fillOpacity": 0.35,
                },
            ).add_to(mappa)

        folium.GeoJson(
            top_10_gdf,
            name=f"Top 10 {comune_label}",
            tooltip=folium.GeoJsonTooltip(
                fields=[
                    "id_lotto",
                    "suitability_score",
                    "cluster_label",
                    "area_mq",
                    "compattezza",
                    "contr_area",
                    "contr_comp",
                ],
                aliases=[
                    "ID Lotto:",
                    "Score MCDA:",
                    "Cluster:",
                    "Area (mq):",
                    "Compattezza:",
                    "Contributo Area (pt):",
                    "Contributo Compattezza (pt):",
                ],
                localize=True,
            ),
            style_function=lambda feat: {
                "fillColor": "#1b7837",
                "color": "#000000",
                "weight": 2.2,
                "fillOpacity": 0.78,
            },
        ).add_to(mappa)

        legenda_html = """
        <div style="position: fixed; bottom: 25px; left: 25px; z-index:9999;
                    background: rgba(255,255,255,0.92); padding: 10px 12px;
                    border: 1px solid #999; border-radius: 6px; font-family: Arial; font-size: 12px;">
          <b>Legenda</b><br>
          <span style="color:#1b7837;">&#9632;</span> Top 10 Idoneita<br>
          <span style="color:#2ca02c;">&#9632;</span> Cluster Priorita Alta<br>
          <span style="color:#ffbf00;">&#9632;</span> Cluster Priorita Media<br>
          <span style="color:#7f7f7f;">&#9632;</span> Cluster Priorita Bassa
        </div>
        """
        mappa.get_root().html.add_child(folium.Element(legenda_html))
        folium.LayerControl(position="topright").add_to(mappa)

        comune_clean = sanitizza_comune(comune)
        output_file = os.path.join("maps", f"top10_map_{comune_clean}.html")
        mappa.save(output_file)

        return {
            "status": "success",
            "message": f"Mappa generata per {comune}",
            "file_url": f"/download_mappa?comune={comune_clean}",
        }
    except HTTPException:
        raise
    except (SQLAlchemyError, ValueError, KeyError, RuntimeError, OSError) as e:
        logger.exception("Errore durante la generazione della mappa Top 10")
        raise HTTPException(
            status_code=500,
            detail="Errore interno nella generazione della mappa.",
        ) from e


@app.get("/download_mappa")
def download_mappa(comune: str = "target"):
    comune_clean = sanitizza_comune(comune)
    file_path = os.path.join("maps", f"top10_map_{comune_clean}.html")
    if os.path.exists(file_path):
        return FileResponse(
            file_path,
            media_type="text/html",
            filename=f"top10_map_{comune_clean}.html",
        )
    raise HTTPException(status_code=404, detail="Mappa non trovata.")


@app.get("/valuta_lotto/{id_lotto}")
def valuta_lotto_db(id_lotto: int):
    if engine is None:
        raise HTTPException(
            status_code=503,
            detail="Servizio PostGIS non configurato (DB_URL mancante).",
        )

    cfg = carica_config()
    query_str = (
        f"SELECT id_lotto, "  # nosec B608
        "ST_Area(geometry) AS area_mq, "
        "ST_Perimeter(geometry) AS perimetro_m "
        f"FROM {TARGET_TABLE} "
        "WHERE id_lotto = :id_lotto"
    )
    query = text(query_str)
    try:
        with engine.connect() as conn:
            df = pd.read_sql(query, con=conn, params={"id_lotto": id_lotto})
    except SQLAlchemyError as e:
        logger.exception("Errore PostGIS durante /valuta_lotto/%s", id_lotto)
        raise HTTPException(
            status_code=503,
            detail="Servizio PostGIS temporaneamente non disponibile.",
        ) from e

    if df.empty:
        raise HTTPException(status_code=404, detail="Lotto non trovato in PostGIS.")

    lotto = df.iloc[0]
    area = float(lotto["area_mq"])
    perimetro = float(lotto["perimetro_m"])
    compattezza = (
        min((4.0 * math.pi * area) / (perimetro**2), 1.0) if perimetro > 0 else 0.0
    )
    area_norm = normalizza_area(area, cfg["AREA_MIN"], cfg["AREA_MAX"])
    score, contr_area, contr_comp = calcola_score_e_breakdown(
        area_norm, compattezza, cfg["PESO_AREA"], cfg["PESO_COMPATTEZZA"]
    )
    cluster_info = predici_cluster(area, compattezza, cfg)
    is_ood, ood_reasons = valuta_ood(area, compattezza, cfg)

    registra_predizione(
        endpoint="/valuta_lotto/{id_lotto}",
        id_lotto=int(lotto["id_lotto"]),
        area_mq=area,
        compattezza=compattezza,
        peso_area=cfg["PESO_AREA"],
        peso_compattezza=cfg["PESO_COMPATTEZZA"],
        score=score,
        cluster_id=cluster_info["cluster_id"],
        cluster_label=cluster_info["cluster_label"],
        distanza_centroide=cluster_info["distanza_centroide"],
        is_ood=is_ood,
        model_version=cfg["MODEL_VERSION"],
    )

    return {
        "id_lotto": int(lotto["id_lotto"]),
        "model_version": cfg["MODEL_VERSION"],
        "estrazione_postgis": {
            "area_mq_reale": round(area, 2),
            "perimetro_m_reale": round(perimetro, 2),
            "compattezza": round(compattezza, 3),
        },
        "suitability_score": score,
        "cluster": cluster_info,
        "explainability": {
            "contributo_area_pt": contr_area,
            "contributo_compattezza_pt": contr_comp,
        },
        "monitoring": {
            "is_ood": is_ood,
            "ood_reasons": ood_reasons,
        },
    }