import json
import os
import re

with open("mappa_interattiva_salerno.html", "r", encoding="utf-8") as f:
    html = f.read()

# Estrae tutti i blocchi GeoJSON aggiunti alla mappa Folium; il primo è il dataset completo
matches = re.findall(r"geo_json_[a-f0-9]+_add\((\{.*?\})\);", html)
geojson_completo = json.loads(matches[0])

# Rimuove i campi calcolati in seguito da train.py per riavere il puro output QGIS
colonne_ml = {
    "Area_Clean", "Area_Norm", "Comp_Norm", "Compattezza",
    "Cluster_ID", "Fascia_Idoneità", "Categoria", "Suitability_Score"
}

for feature in geojson_completo["features"]:
    props = feature["properties"]
    feature["properties"] = {k: v for k, v in props.items() if k not in colonne_ml}

os.makedirs("data/raw", exist_ok=True)
with open("data/raw/dataset_comune_target.geojson", "w", encoding="utf-8") as out:
    json.dump(geojson_completo, out, ensure_ascii=False, indent=2)

print(f"Estratti {len(geojson_completo['features'])} lotti in data/raw/dataset_comune_target.geojson")