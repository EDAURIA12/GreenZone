import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient

from src.api import main as api_main
from src.pipeline import data_validation


def test_compattezza_cerchio_e_casi_limite():
    area = 100.0
    perimetro_cerchio = 2.0 * math.sqrt(math.pi * area)
    assert math.isclose(
        data_validation.calcola_compattezza(area, perimetro_cerchio), 1.0, rel_tol=1e-6
    )
    assert data_validation.calcola_compattezza(area, 0.0) == 0.0
    assert data_validation.calcola_compattezza(-5.0, 20.0) == 0.0


def test_normalizza_area_edge_cases():
    assert api_main.normalizza_area(500.0, 1000.0, 10000.0) == 0.0
    assert api_main.normalizza_area(50000.0, 1000.0, 10000.0) == 1.0
    assert api_main.normalizza_area(5000.0, 1000.0, 1000.0) == 0.0


def test_invarianza_di_scala_sui_pesi():
    s1, a1, c1 = api_main.calcola_score_e_breakdown(0.5, 0.8, 0.6, 0.4)
    s2, a2, c2 = api_main.calcola_score_e_breakdown(0.5, 0.8, 6.0, 4.0)
    assert s1 == s2
    assert a1 == a2
    assert c1 == c2


def test_monotonicita_score():
    basso, _, _ = api_main.calcola_score_e_breakdown(0.4, 0.2, 0.6, 0.4)
    alto, _, _ = api_main.calcola_score_e_breakdown(0.4, 0.9, 0.6, 0.4)
    assert alto > basso

    area_piccola, _, _ = api_main.calcola_score_e_breakdown(0.1, 0.5, 0.6, 0.4)
    area_grande, _, _ = api_main.calcola_score_e_breakdown(0.9, 0.5, 0.6, 0.4)
    assert area_grande > area_piccola


def test_sanitizza_comune_path_traversal():
    assert api_main.sanitizza_comune("../../Salerno Test!") == "salerno_test"
    assert api_main.sanitizza_comune("   ") == "target"


def test_ood_detection():
    cfg = {
        "AREA_MIN": 1000.0,
        "AREA_MAX_ASSOLUTA": 50000.0,
        "SOGLIA_COMPATTEZZA": 0.05,
    }
    ok, motivi_ok = api_main.valuta_ood(10000.0, 0.5, cfg)
    assert not ok and motivi_ok == []

    ood, motivi_ood = api_main.valuta_ood(90000.0, 0.02, cfg)
    assert ood
    assert "area_oltre_massimo_training" in motivi_ood
    assert "compattezza_sotto_soglia_sliver" in motivi_ood


def test_endpoint_simulazione_e_validazione_422(monkeypatch):
    monkeypatch.setattr(api_main, "registra_predizione", lambda **kwargs: None)
    client = TestClient(api_main.app)

    resp = client.post(
        "/valuta_lotto_simulazione",
        json={"area_mq": 5000.0, "compattezza": 0.7, "peso_area": 0.6, "peso_compattezza": 0.4},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "suitability_score_calcolato" in body
    assert "explainability" in body
    assert "monitoring" in body

    bad = client.post(
        "/valuta_lotto_simulazione",
        json={"area_mq": 5000.0, "compattezza": 1.8},
    )
    assert bad.status_code == 422