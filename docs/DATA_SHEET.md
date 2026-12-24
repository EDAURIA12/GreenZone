# Datasheet del Dataset — GreenZone (Salerno)

## Composizione e provenienza
- **Lotti industriali/urbani:** Copernicus Urban Atlas 2021 (EEA / Copernicus Land Monitoring Service).
- **Infrastrutture e idrografia:** OpenStreetMap (`railway`, `waterway`), licenza ODbL.
- **Morfologia:** DTM 10 m TINITALY v1.1 (INGV), licenza CC BY 4.0.
- **Confine amministrativo:** limite comunale di Salerno.

## Pre-elaborazione e CRS
- **SR di destinazione:** `EPSG:3035` (ETRS89-extended / LAEA Europe), esportato in GeoJSON con opzione `RFC7946=NO` per preservare il CRS dichiarato.
- **Trasformazione geodetica:** per `railway` (`EPSG:4326` -> `EPSG:3035`) adottata `Inverse of ETRS89 to WGS 84 (1) + Europe Equal Area 2001` (`INVERSE(EPSG):1149, EPSG:19986`, accuratezza 1 m) anziché l'offset `Ballpark`.
- **Vincoli di esclusione:** buffer ferroviario (30 m), buffer corsi d'acqua, aree con pendenza elevata derivate dal DTM 10 m, conversione *multipart-to-singleparts* e filtro `area_mq >= 1000`.
- **Lineage & integrità:** file `data/raw/dataset_comune_target.geojson`, `233` poligoni, SHA-256 prefisso `e700a0114f21`, validato con Pandera (`data_validation.py`) e PostGIS (`ST_IsValid`).

## Limiti noti
- La risoluzione 10 m del DTM non coglie micro-dislivelli locali (muri di contenimento, rampe, scarpate).
- Non è garantito che la destinazione d'uso Urban Atlas 2021 rifletta variazioni edilizie successive o vincoli urbanistici comunali puntuali.