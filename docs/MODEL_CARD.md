# Model Card — GreenZone AI (K-Means + MCDA)

## Scopo e contesto
- **Obiettivo:** supportare la prioritarizzazione preliminare di lotti urbani/industriali candidati alla riconversione in aree verdi mediante clustering spaziale non supervisionato (`K-Means`) abbinato a un punteggio pesato trasparente (`MCDA`: area normalizzata + indice di compattezza isoperimetrico).
- **Modello in produzione (Salerno):** versione `19ed35b4` (`MLflow`, experiment `greenzone-spatial-clustering`, backend `sqlite:///mlflow.db`).
- **Usi fuori perimetro:** non sostituisce verifiche catastali, indagini ambientali/bonifiche, piani regolatori vigenti né perizie di fattibilità economico-strutturale.

## Dati e feature
- **Dataset baseline:** `data/raw/dataset_comune_target.geojson` (SHA-256 prefisso `e700a0114f21`, `EPSG:3035`, `233` lotti, `0` invalide, `0` vuote, `0` duplicate).
- **Feature:** `area_mq` (m²) e `compattezza = (4 * pi * area) / perimetro^2` in `(0, 1]`, standardizzate con `StandardScaler`.
- **Filtro topologico:** rimozione sliver polygons con `compattezza <= 0.05` (`0` scartati su Salerno).
- **Normalizzazione MCDA:** `AREA_MIN = 1000.36` m², `AREA_MAX = 87644.18` m² (95° percentile), `AREA_MAX_ASSOLUTA = 215512.26` m².

## Metriche di valutazione (Salerno)
| Metrica | Valore | Soglia Quality Gate |
| :--- | :---: | :---: |
| Silhouette Score | `0.5565` | `>= 0.40` (CI) |
| Davies-Bouldin Index | `0.6171` | Informativa (più basso = meglio) |
| Inertia | `118.99` | Informativa |
| Distribuzione cluster | `0` (`Priorita Alta`): `17`; `1` (`Priorita Media`): `130`; `2` (`Priorita Bassa`): `86` | `>= 3` lotti per cluster |

## Explainability (XAI)
- Ogni risposta API (`POST /valuta_lotto_simulazione`, `GET /valuta_lotto/{id_lotto}`) e ogni tooltip Leaflet espone: `cluster_label` (etichetta ordinata per suitability media per evitare inversioni al cambio seed), `distanza_centroide`, `contributo_area_pt` e `contributo_compattezza_pt`.
- Esempio verificato (`id_lotto = 0`, `4416.39 m²`, `compattezza = 0.698`): score `30.27` = `2.37` pt area + `27.90` pt compattezza (`Priorita Media`, `distanza_centroide = 0.246`).

## Bias, limiti e rischi
- **Right-skew / Size Bias:** la scala lineare di `area_mq` separa i 17 lotti più grandi (`~70k–215k m²`) nel cluster `Priorita Alta`. Testare `log1p(area_mq)` prima di `StandardScaler` è previsto come esperimento MLflow di confronto.
- **Shape Bias nei pesi default:** con peso `0.60` sull'area, lotti molto estesi ma stretti possono entrare nella Top 10 (es. striscia costiera a Salerno). I pesi sono modificabili dinamicamente lato UI e la soglia di compattezza è configurabile via `SOGLIA_COMPATTEZZA`.
- **Coverage Bias (estensione multi-comune):** Urban Atlas 2021 copre le FUA (>50.000 abitanti); eventuali comuni minori campani richiederebbero fallback OpenStreetMap con completezza eterogenea.
- **Bias socio-ambientale:** non sono ancora inclusi densità abitativa nell'intorno o distanza dal verde pubblico esistente.

## Monitoraggio e privacy
- **Monitoring:** tabella `prediction_logs` in PostGIS con flag `is_ood` (aree fuori `[AREA_MIN, AREA_MAX_ASSOLUTA]` o `compattezza < SOGLIA_COMPATTEZZA`) e quantili baseline salvati in `config_modello.json`.
- **Privacy / GDPR:** nessun dato personale identificabile (PII) né indirizzi IP vengono memorizzati.