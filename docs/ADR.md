# Architecture Decision Records (ADR)

## ADR-01 — Adozione di EPSG:3035 e GeoJSON RFC7946=NO
- **Decisione:** usare `EPSG:3035` (proiezione equivalente europea) per tutte le elaborazioni metriche e disattivare `RFC7946` in export.
- **Motivazione:** `ST_Area` e `ST_Perimeter` in PostGIS risultano metrici e coerenti con Urban Atlas; la convenzione RFC 7946 forza WGS84 (`EPSG:4326`) e rimuove il campo CRS dichiarato, bloccando la validazione automatica.

## ADR-02 — Normalizzazione areale al 95° percentile (p95)
- **Decisione:** calcolare `AREA_MAX` al 95° percentile (`87644.18 m²`) anziché sul massimo assoluto (`215512.26 m²`).
- **Motivazione:** evita che pochi outlier molto grandi comprimano lo score della stragrande maggioranza dei lotti in un intervallo stretto.

## ADR-03 — PostGIS rispetto a Spatial Neo4j
- **Decisione:** usare PostgreSQL/PostGIS (`postgis/postgis:15-3.3`) con indice spaziale GiST.
- **Motivazione:** il dominio è basato su geometrie poligonali, overlay e calcoli metrici (`ST_Area`, `ST_Perimeter`, `ST_IsValid`, `ST_Extent`). Spatial Neo4j sarebbe preferibile solo per analisi di rete o routing su grafo (es. connettività ecologica).

## ADR-04 — GitHub Actions + Docker Compose + MLflow SQLite rispetto a Kubeflow / FileStore
- **Decisione:** orchestrare CI/CT tramite GitHub Actions, serving tramite Docker Compose e tracking tramite MLflow (`>= 3.18.0`) con backend SQLite (`sqlite:///mlflow.db`).
- **Motivazione:** proporzionato al carico mononodo (~233 poligoni per comune, ~30 ore di progetto) senza l'overhead di Kubernetes/Kubeflow. L'uso di SQLite evita il backend legacy `FileStore`, deprecato e soggetto a vulnerabilità di path traversal (`CVE-2026-53995`) nelle versioni precedenti alla `3.18.0`.

## ADR-05 — Inferenza combinata K-Means + MCDA esplicabile
- **Decisione:** caricare effettivamente `kmeans_model.pkl` e `scaler.pkl` in `main.py` insieme al punteggio lineare MCDA, con etichette ordinate per suitability media.
- **Motivazione:** rende il modello addestrato parte attiva del serving (non un solo artefatto esplorativo) preservando trasparenza decisionale per il pianificatore urbano.