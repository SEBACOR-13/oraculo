"""La conversion de lo que devuelve el modelo, que es donde estaba el bug.

El esquema de respuesta pedia "parametros" como un objeto libre y Gemini lo
devolvia siempre vacio: la sentencia llegaba con %(owner)s pero sin valor.
Ahora los pide como lista de {nombre, valor, tipo}, y esto los convierte.
"""

import pytest

from app.traductor import ErrorDelModelo, _parametros


def test_convierte_cada_tipo():
    salida = _parametros(
        [
            {"nombre": "owner", "valor": "sebastian", "tipo": "texto"},
            {"nombre": "total", "valor": "5", "tipo": "numero"},
            {"nombre": "precio", "valor": "19.9", "tipo": "numero"},
            {"nombre": "activo", "valor": "true", "tipo": "booleano"},
        ]
    )
    assert salida == {"owner": "sebastian", "total": 5, "precio": 19.9, "activo": True}


def test_quita_el_signo_del_nombre():
    assert _parametros([{"nombre": "$min", "valor": "3", "tipo": "numero"}]) == {"min": 3}


def test_un_numero_que_no_es_numero_se_rechaza():
    with pytest.raises(ErrorDelModelo, match="total"):
        _parametros([{"nombre": "total", "valor": "cinco", "tipo": "numero"}])
