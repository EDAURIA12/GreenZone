import hashlib
import math

import geopandas as gpd
import pandas as pd

TARGET_CRS_EPSG = 3035


def calcola_sha256_file(path: str) -> str:
    """Calcola l'hash SHA-256 del dataset per garantire tracciabilita (data lineage)."""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def calcola_compattezza(area, perimetro) -> float:
    """Indice di compattezza isoperimetrico: (4 * pi * A) / P^2 in [0, 1]."""
    if pd.isna(area) or pd.isna(perimetro) or float(perimetro) <= 0 or float(area) < 0:
        return 0.0
    val = (4.0 * math.pi * float(area)) / (float(perimetro) ** 2)
    return min(val, 1.0)


def costruisci_schema_pandera(soglia_area_min: float = 0.0):
    """Definisce lo schema di validazione geospaziale con Pandera (extra geopandas)."""
    import pandera.geopandas as pg

    return pg.GeoDataFrameSchema(
        {
            "geometry": pg.Column(
                "geometry",
                nullable=False,
                checks=[
                    pg.Check(
                        lambda s: (~s.is_empty).all(),
                        error="Presenza di geometrie vuote.",
                    ),
                    pg.Check(
                        lambda s: s.is_valid.all(),
                        error="Presenza di geometrie topologicamente invalide (esegui Fix Geometries).",
                    ),
                ],
            ),
            "area_mq": pg.Column(
                float,
                nullable=False,
                checks=pg.Check.gt(soglia_area_min),
            ),
            "perim_m": pg.Column(
                float,
                nullable=False,
                checks=pg.Check.gt(0.0),
            ),
            "compattezza": pg.Column(
                float,
                nullable=False,
                checks=[
                    pg.Check.gt(0.0),
                    pg.Check.le(1.0),
                ],
            ),
        },
        strict=False,
        coerce=False,
    )


def valida_geodataframe(
    gdf: gpd.GeoDataFrame,
    target_epsg: int = TARGET_CRS_EPSG,
    soglia_area_min: float = 0.0,
) -> tuple[gpd.GeoDataFrame, dict]:
    """Valida CRS, colonne attese, topologia e range numerici prima del training."""
    if gdf.empty:
        raise ValueError("Dataset vuoto: impossibile procedere con la validazione.")

    if gdf.crs is None:
        raise ValueError(
            "Il file GeoJSON non dichiara un CRS. Esportalo in EPSG:3035 con RFC7946=NO."
        )

    epsg = gdf.crs.to_epsg()
    if epsg != target_epsg:
        raise ValueError(f"CRS atteso EPSG:{target_epsg}, trovato EPSG:{epsg}.")

    col_area = next((c for c in gdf.columns if c.lower() in ["area_mq", "area"]), None)
    col_perim = next(
        (c for c in gdf.columns if c.lower() in ["perim_m", "perimeter"]), None
    )
    if col_area is None or col_perim is None:
        raise ValueError("Colonne area/perimetro mancanti nel GeoDataFrame.")

    gdf_norm = gdf.copy()
    gdf_norm["area_mq"] = pd.to_numeric(gdf_norm[col_area], errors="coerce").astype(float)
    gdf_norm["perim_m"] = pd.to_numeric(gdf_norm[col_perim], errors="coerce").astype(float)
    gdf_norm["compattezza"] = gdf_norm.apply(
        lambda row: calcola_compattezza(row["area_mq"], row["perim_m"]), axis=1
    ).astype(float)

    duplicati_geom = int(gdf_norm.geometry.normalize().duplicated().sum())
    invalidi_geom = int((~gdf_norm.geometry.is_valid).sum())
    vuoti_geom = int(gdf_norm.geometry.is_empty.sum())

    schema = costruisci_schema_pandera(soglia_area_min=soglia_area_min)
    gdf_validato = schema.validate(gdf_norm, lazy=True)

    report = {
        "n_righe": len(gdf_validato),
        "crs": f"EPSG:{epsg}",
        "geometrie_invalide": invalidi_geom,
        "geometrie_vuote": vuoti_geom,
        "geometrie_duplicate": duplicati_geom,
        "area_min_osservata": round(float(gdf_validato["area_mq"].min()), 2),
        "area_max_osservata": round(float(gdf_validato["area_mq"].max()), 2),
    }
    return gdf_validato, report