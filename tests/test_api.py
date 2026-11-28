"""El recorrido completo, con el modelo sustituido y la base en memoria.

Lo que se prueba aqui no es si Gemini traduce bien, que no depende de este
codigo, sino lo que el programa hace con cada tipo de respuesta: ejecutar,
pedir confirmacion, rechazar o explicar que no se puede.
"""

import pytest
from fastapi.testclient import TestClient

from app import main, traductor
from app.almacen import Memoria
from app.traductor import Propuesta


@pytest.fixture
def cliente(monkeypatch):
    base = Memoria()
    monkeypatch.setattr(main, "_almacen", base)
    c = TestClient(main.app)
    c.base = base
    return c


def _modelo_responde(monkeypatch, propuesta: Propuesta):
    monkeypatch.setattr(traductor, "traducir", lambda *a, **k: propuesta)


def test_health_dice_con_que_base_habla(cliente):
    datos = cliente.get("/health").json()
    assert datos["status"] == "ok"
    assert datos["backend"] == "memoria"


def test_lectura_se_ejecuta_directamente(cliente, monkeypatch):
    _modelo_responde(
        monkeypatch,
        Propuesta(
            "SELECT * FROM links_by_owner WHERE owner = %(owner)s",
            {"owner": "sebastian"},
            "Enlaces de sebastian.",
        ),
    )
    pregunta = {"pregunta": "enlaces de sebastian"}
    datos = cliente.post("/api/preguntar", json=pregunta).json()
    assert datos["cantidad"] == 2
    assert {f["code"] for f in datos["filas"]} == {"upt", "bd2"}


def test_escritura_no_se_ejecuta_sin_confirmar(cliente, monkeypatch):
    _modelo_responde(
        monkeypatch,
        Propuesta(
            "UPDATE click_counts SET total = total + 5 WHERE code = %(code)s",
            {"code": "bd2"},
        ),
    )
    datos = cliente.post("/api/preguntar", json={"pregunta": "suma 5 a bd2"}).json()
    assert datos["confirmar"] is True
    fila = next(f for f in cliente.base.datos["click_counts"] if f["code"] == "bd2")
    assert fila["total"] == 3  # sin tocar todavia

    confirmado = cliente.post(
        "/api/ejecutar", json={"cql": datos["cql"], "parametros": datos["parametros"]}
    )
    assert confirmado.status_code == 200
    assert fila["total"] == 8


def test_sentencia_rechazada_no_llega_a_la_base(cliente, monkeypatch):
    _modelo_responde(monkeypatch, Propuesta("DROP TABLE links_by_code"))
    r = cliente.post("/api/preguntar", json={"pregunta": "borra todo"})
    assert r.status_code == 422
    assert r.json()["rechazada"] is True
    assert len(cliente.base.datos["links_by_code"]) == 3


def test_confirmar_vuelve_a_pasar_por_el_guardia(cliente):
    """Alguien llama a /api/ejecutar a mano, sin pasar por el chat."""
    r = cliente.post("/api/ejecutar", json={"cql": "TRUNCATE links_by_code"})
    assert r.status_code == 422
    assert len(cliente.base.datos["links_by_code"]) == 3


def test_el_modelo_puede_decir_que_no_se_puede(cliente, monkeypatch):
    _modelo_responde(
        monkeypatch,
        Propuesta("", {}, "CQL no puede ordenar todos los enlaces por clics."),
    )
    datos = cliente.post("/api/preguntar", json={"pregunta": "el mas visitado"}).json()
    assert datos["sin_consulta"] is True
    assert "ordenar" in datos["explicacion"]


def test_borrar_un_enlace_toca_las_dos_tablas(cliente, monkeypatch):
    _modelo_responde(
        monkeypatch,
        Propuesta(
            "BEGIN BATCH "
            "DELETE FROM links_by_code WHERE code = %(code)s; "
            "DELETE FROM links_by_owner WHERE owner = %(owner)s "
            "AND created_at = %(created_at)s AND code = %(code_2)s "
            "APPLY BATCH",
            {
                "code": "luis",
                "owner": "luis",
                "created_at": "2026-11-01T12:00:00+00:00",
                "code_2": "luis",
            },
        ),
    )
    datos = cliente.post("/api/preguntar", json={"pregunta": "borra luis"}).json()
    assert datos["verbo"] == "BATCH"
    confirmacion = {"cql": datos["cql"], "parametros": datos["parametros"]}
    cliente.post("/api/ejecutar", json=confirmacion)
    codigos = {f["code"] for f in cliente.base.datos["links_by_code"]}
    duenos = {f["code"] for f in cliente.base.datos["links_by_owner"]}
    assert "luis" not in codigos
    assert "luis" not in duenos


def test_modelo_caido_devuelve_503(cliente, monkeypatch):
    def falla(*a, **k):
        raise traductor.ErrorDelModelo("sin red")

    monkeypatch.setattr(traductor, "traducir", falla)
    r = cliente.post("/api/preguntar", json={"pregunta": "hola"})
    assert r.status_code == 503
