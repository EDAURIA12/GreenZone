import glob
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import geopandas as gpd
from sqlalchemy import create_engine, text

from src.pipeline.data_validation import valida_geodataframe

TARGET_CRS_EPSG = 3035
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _valida_identificatore_sql(nome: str, var_name: str) -> str:
    if not _IDENT_RE.fullmatch(nome):
        raise ValueError(f"Identificatore SQL non valido per {var_name}: {nome!r}")
    return nome


TARGET_TABLE = _valida_identificatore_sql(
    os.getenv("TARGET_TABLE", "lotti_valutati"), "TARGET_TABLE"
)
DEFAULT_DATASET_PATH = os.path.join("data", "raw", "dataset_comune_target.geojson")

# Configurazione DB (usa variabili d'ambiente se presenti, altrimenti default docker-compose)
DB_USER = os.getenv("POSTGRES_USER", "admin")
DB_PASS = os.getenv("POSTGRES_PASSWORD", "segreta")
DB_HOST = os.getenv("POSTGRES_HOST", "localhost")
DB_PORT = os.getenv("POSTGRES_PORT", "5432")
DB_NAME = os.getenv("POSTGRES_DB", "greenzone")

DB_URL = os.getenv(
    "DB_URL",
    f"postgresql://{DB_USER}:{DB_PASS}@{DB_HOST}:{DB_PORT}/{DB_NAME}",
)
if DB_URL.startswith("postgresql://"):
    DB_URL = DB_URL.replace("postgresql://", "postgresql+psycopg://", 1)


def seleziona_dataset():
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
            "Avviso: trovati piu file GeoJSON in data/raw/ senza "
            "dataset_comune_target.geojson; uso il piu recente per mtime."
        )
        return max(lista_file, key=os.path.getmtime)

    return lista_file[0]


def normalizza_crs(gdf, target_epsg=TARGET_CRS_EPSG):
    """Riproietta realmente in EPSG:3035 senza sovrascrivere CRS gia dichiarati."""
    if gdf.crs is not None:
        epsg_attuale = gdf.crs.to_epsg()
        if epsg_attuale == target_epsg:
            print(f"CRS confermato: EPSG:{target_epsg}")
            return gdf
        print(f"Riproiezione da EPSG:{epsg_attuale} a EPSG:{target_epsg}...")
        return gdf.to_crs(epsg=target_epsg)

    # Fallback solo se il file e privo di metadati CRS
    minx, miny, maxx, maxy = gdf.total_bounds
    if minx > -180 and maxx < 180 and miny > -90 and maxy < 90:
        print(
            "Avviso: CRS mancante, coordinate compatibili con WGS84. "
            "Converto in EPSG:3035..."
        )
        return gdf.set_crs(epsg=4326, allow_override=True).to_crs(epsg=target_epsg)

    raise ValueError(
        "Errore: il file GeoJSON non ha un CRS dichiarato e le coordinate non sono WGS84. "
        "Verifica il CRS sorgente (es. EPSG:3035 vs EPSG:32632) prima della migrazione."
    )


def main():
    engine = create_engine(DB_URL)

    file_target = seleziona_dataset()
    print(f"File rilevato per la migrazione: {file_target}")

    gdf = gpd.read_file(file_target)
    gdf = normalizza_crs(gdf, TARGET_CRS_EPSG)

    # Data Validation Gate pre-migrazione (Pandera + topologia)
    gdf, report = valida_geodataframe(
        gdf, target_epsg=TARGET_CRS_EPSG, soglia_area_min=0.0
    )
    print(f"Validazione Pandera superata pre-migrazione: {report}")

    # Rimuove eventuali colonne conflittuali o interamente nulle (es. 'comment' di Urban Atlas)
    if "id_lotto" in gdf.columns:
        gdf = gdf.drop(columns=["id_lotto"])
    if "comment" in gdf.columns and gdf["comment"].isna().all():
        print("Rimossa colonna 'comment' (interamente NULL).")
        gdf = gdf.drop(columns=["comment"])

    gdf = gdf.reset_index(drop=True)

    # Garantisce la presenza di PostGIS senza cancellare lo schema 'public'
    # (preserva eventuali tabelle accessorie come prediction_logs)
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS postgis;"))

    print(f"Trasferimento '{TARGET_TABLE}' in corso ({len(gdf)} lotti)...")
    gdf.to_postgis(
        name=TARGET_TABLE,
        con=engine,
        if_exists="replace",
        index=True,
        index_label="id_lotto",
    )

    # Chiave primaria esplicita e indice spaziale GiST per interrogazione e QGIS
    pk_sql = f"ALTER TABLE {TARGET_TABLE} ADD PRIMARY KEY (id_lotto);"  # nosec B608
    idx_sql = (
        f"CREATE INDEX IF NOT EXISTS idx_{TARGET_TABLE}_geom "  # nosec B608
        f"ON {TARGET_TABLE} USING GIST (geometry);"
    )
    with engine.begin() as conn:
        conn.execute(text(pk_sql))
        conn.execute(text(idx_sql))

    print(
        f"Trasferimento completato: tabella '{TARGET_TABLE}' pronta "
        f"in EPSG:{TARGET_CRS_EPSG}."
    )


if __name__ == "__main__":
    main()