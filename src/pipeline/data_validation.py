import hashlib
import logging
import math

import geopandas as gpd
import numpy as np
import pandera.pandas as pa
from pandera.typing import Series

from src.core.config_loader import load_config

logger = logging.getLogger(__name__)

CFG = load_config()
ALLOWED_GEOM_TYPES = {"Polygon", "MultiPolygon"}


class LottiSchema(pa.DataFrameModel):
    area_mq: Series[float] = pa.Field(gt=0)
    compattezza: Series[float] = pa.Field(ge=0, le=1)

    class Config:
        coerce = True


def calcola_compattezza(area: float, perimetro: float) -> float:
    """Calcola l'indice di compattezza isoperimetrico (4 * pi * area / perimetro^2), limitato a [0, 1]."""
    if area <= 0 or perimetro <= 0:
        return 0.0
    return min((4.0 * math.pi * area) / (perimetro**2), 1.0)


def calcola_sha256_file(file_path: str) -> str:
    """Calcola l'hash SHA-256 di un file per tracciabilita e riproducibilita."""
    sha256 = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            sha256.update(chunk)
    return sha256.hexdigest()


def valida_geodataframe(
    gdf: gpd.GeoDataFrame,
    target_epsg: int | None = None,
    soglia_area_min: float = 0.0,
    tol_rel: float | None = None,
    drop_duplicates: bool | None = None,
) -> tuple[gpd.GeoDataFrame, dict]:
    """
    Valida schema, CRS, tipologia geometrica, duplicati e coerenza area/perimetro.
    Restituisce (gdf_validato, report_dati).
    """
    if target_epsg is None:
        target_epsg = int(CFG["crs"]["target_epsg"])
    if tol_rel is None:
        tol_rel = float(CFG["soglie"]["geom_tolerance_rel"])
    if drop_duplicates is None:
        drop_duplicates = bool(CFG["training"]["drop_duplicate_geoms"])

    if gdf.empty:
        raise ValueError("Il GeoDataFrame di input e vuoto.")

    # 1. CRS
    if gdf.crs is None or gdf.crs.to_epsg() != target_epsg:
        raise ValueError(
            f"CRS non valido: atteso EPSG:{target_epsg}, trovato {gdf.crs}"
        )

    # 2. Geometrie nulle, vuote o non valide
    if gdf.geometry.isna().any() or gdf.geometry.is_empty.any():
        raise ValueError("Presenza di geometrie nulle o vuote.")
    n_invalide = int((~gdf.geometry.is_valid).sum())
    if n_invalide > 0:
        raise ValueError(f"Trovate {n_invalide} geometrie topologicamente invalide.")

    # 3. Tipo geometrico (solo Polygon / MultiPolygon)
    geom_types = set(gdf.geometry.geom_type.unique())
    invalid_types = geom_types - ALLOWED_GEOM_TYPES
    if invalid_types:
        raise ValueError(
            f"Tipi geometrici non ammessi: {invalid_types}. "
            f"Consentiti: {ALLOWED_GEOM_TYPES}"
        )

    # 4. Geometrie duplicate (su WKB normalizzato)
    wkb_norm = gdf.geometry.normalize().to_wkb()
    dup_mask = wkb_norm.duplicated(keep="first")
    n_dups = int(dup_mask.sum())
    if n_dups > 0:
        if drop_duplicates:
            logger.warning("Rimosse %d geometrie duplicate dal dataset.", n_dups)
            gdf = gdf.loc[~dup_mask].copy()
        else:
            raise ValueError(f"Trovate {n_dups} geometrie duplicate nel dataset.")
    else:
        gdf = gdf.copy()

    # 5. Calcola/verifica colonne area_mq e compattezza (EPSG:3035 e metrico)
    calc_area = gdf.geometry.area
    calc_perim = gdf.geometry.length

    if "area_mq" in gdf.columns:
        area_rel_err = np.abs(gdf["area_mq"] - calc_area) / np.maximum(calc_area, 1e-9)
        bad_area = int((area_rel_err > tol_rel).sum())
        if bad_area > 0:
            raise ValueError(
                f"Incoerenza su 'area_mq' oltre tolleranza {tol_rel:.0%}: "
                f"{bad_area} lotti."
            )
    elif "area" in gdf.columns:
        area_rel_err = np.abs(gdf["area"] - calc_area) / np.maximum(calc_area, 1e-9)
        bad_area = int((area_rel_err > tol_rel).sum())
        if bad_area > 0:
            raise ValueError(
                f"Incoerenza su 'area' oltre tolleranza {tol_rel:.0%}: "
                f"{bad_area} lotti."
            )
        gdf["area_mq"] = gdf["area"].astype(float)
    else:
        gdf["area_mq"] = calc_area.astype(float)

    for perim_col in ("perimetro_m", "perimeter"):
        if perim_col in gdf.columns:
            perim_rel_err = np.abs(gdf[perim_col] - calc_perim) / np.maximum(
                calc_perim, 1e-9
            )
            bad_perim = int((perim_rel_err > tol_rel).sum())
            if bad_perim > 0:
                raise ValueError(
                    f"Incoerenza su '{perim_col}' oltre tolleranza {tol_rel:.0%}: "
                    f"{bad_perim} lotti."
                )
            break

    if "compattezza" not in gdf.columns:
        gdf["compattezza"] = [
            calcola_compattezza(float(a), float(p))
            for a, p in zip(calc_area, calc_perim, strict=False)
        ]

    # 6. Filtro opzionale area minima
    if soglia_area_min > 0:
        gdf = gdf[gdf["area_mq"] >= soglia_area_min].copy()

    # 7. Validazione tabellare Pandera
    LottiSchema.validate(gdf[["area_mq", "compattezza"]])

    report = {
        "n_lotti_validi": len(gdf),
        "geometrie_invalide": n_invalide,
        "geometrie_duplicate": n_dups,
        "crs_epsg": target_epsg,
        "tipi_geometrici": sorted(geom_types),
    }
    return gdf, report