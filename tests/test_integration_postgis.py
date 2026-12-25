import os

import httpx
from sqlalchemy import create_engine, text

API_BASE = "http://127.0.0.1:8000"
DB_URL = os.environ["DB_URL"]


def _get_sample_lotto_id() -> int:
    engine = create_engine(DB_URL)
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT id_lotto FROM lotti_valutati ORDER BY id_lotto LIMIT 1")
        ).fetchone()
    assert row is not None, "Nessun lotto trovato in lotti_valutati"
    return int(row[0])


def _count_prediction_logs() -> int:
    engine = create_engine(DB_URL)
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT COUNT(*) FROM prediction_logs")
        ).scalar_one()


def test_health_with_postgis():
    response = httpx.get(f"{API_BASE}/health", timeout=10)
    assert response.status_code == 200
    body = response.json()
    assert body["model_loaded"] is True
    assert body["database_connected"] is True


def test_qualita_dati():
    response = httpx.get(f"{API_BASE}/qualita_dati", timeout=15)
    assert response.status_code == 200


def test_valuta_lotto_and_logs_prediction():
    before = _count_prediction_logs()
    id_lotto = _get_sample_lotto_id()

    response = httpx.get(f"{API_BASE}/valuta_lotto/{id_lotto}", timeout=15)
    assert response.status_code == 200

    after = _count_prediction_logs()
    assert after == before + 1


def test_genera_mappa_top10():
    response = httpx.get(f"{API_BASE}/genera_mappa_top10", timeout=30)
    assert response.status_code == 200
    assert len(response.text) > 0