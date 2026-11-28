"""La aplicacion web: un chat que termina en sentencias CQL.

El recorrido de una pregunta es siempre el mismo:

    texto -> traductor -> guardia -> almacen -> tabla de resultados

Con una bifurcacion: si la sentencia escribe, no se ejecuta de inmediato. Se
le devuelve al usuario para que la vea y la confirme. Un chat que borra filas
sin ensenar lo que va a borrar es una herramienta peligrosa, por bien que
funcione.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from uuid import UUID

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from app import almacen as mod_almacen
from app import traductor
from app.config import get_settings
from app.esquema import TABLAS
from app.guardia import Rechazo, revisar

app = FastAPI(title="oraculo", docs_url="/api/docs")
app.mount("/static", StaticFiles(directory="app/static"), name="static")
plantillas = Jinja2Templates(directory="app/templates")

_ajustes = get_settings()
_almacen = mod_almacen.abrir(_ajustes)


class Turno(BaseModel):
    rol: str
    texto: str


class Pregunta(BaseModel):
    pregunta: str = Field(min_length=1, max_length=500)
    historial: list[Turno] = Field(default_factory=list)


class Confirmacion(BaseModel):
    cql: str = Field(min_length=1, max_length=2000)
    parametros: dict[str, Any] = Field(default_factory=dict)


def _legible(valor: Any) -> Any:
    """Deja las filas en algo que JSON sepa escribir."""
    if isinstance(valor, datetime | date):
        return valor.isoformat()
    if isinstance(valor, UUID):
        return str(valor)
    return valor


def _filas(crudas: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{c: _legible(v) for c, v in fila.items()} for fila in crudas]


def _correr(cql: str, parametros: dict[str, Any]) -> dict[str, Any]:
    filas = _almacen.ejecutar(cql, parametros)
    return {"filas": _filas(filas), "cantidad": len(filas)}


@app.get("/", response_class=HTMLResponse)
def panel(request: Request) -> HTMLResponse:
    return plantillas.TemplateResponse(
        "chat.html",
        {
            "request": request,
            "tablas": TABLAS,
            "backend": _almacen.nombre,
            "modelo": _ajustes.gemini_model if _ajustes.modelo_listo else "sin clave",
        },
    )


@app.post("/api/preguntar")
def preguntar(cuerpo: Pregunta) -> JSONResponse:
    try:
        propuesta = traductor.traducir(
            _ajustes,
            cuerpo.pregunta,
            [{"rol": t.rol, "texto": t.texto} for t in cuerpo.historial],
        )
    except traductor.ErrorDelModelo as exc:
        return JSONResponse({"error": f"El modelo no respondio: {exc}"}, 503)

    # El modelo puede decidir que la pregunta no tiene traduccion posible.
    # Eso no es un fallo: es la respuesta correcta y se muestra tal cual.
    if not propuesta.cql:
        return JSONResponse(
            {"sin_consulta": True, "explicacion": propuesta.explicacion}
        )

    try:
        veredicto = revisar(propuesta.cql)
    except Rechazo as exc:
        return JSONResponse(
            {"rechazada": True, "cql": propuesta.cql, "motivo": str(exc)}, 422
        )

    base = {
        "cql": veredicto.cql,
        "parametros": propuesta.parametros,
        "explicacion": propuesta.explicacion,
        "tabla": veredicto.tabla,
        "verbo": veredicto.verbo,
    }

    if veredicto.escribe:
        return JSONResponse({**base, "confirmar": True})

    try:
        return JSONResponse({**base, **_correr(veredicto.cql, propuesta.parametros)})
    except Exception as exc:  # noqa: BLE001 - el error de la base se muestra
        return JSONResponse({**base, "error": f"La base rechazo la consulta: {exc}"}, 400)


@app.post("/api/ejecutar")
def ejecutar(cuerpo: Confirmacion) -> JSONResponse:
    """Ejecuta una sentencia que el usuario confirmo.

    Vuelve a pasar por el guardia. El navegador acaba de recibir la sentencia
    de este mismo servidor, pero eso no la convierte en confiable: lo que
    llega aqui es una peticion HTTP como cualquier otra y puede traer
    cualquier texto.
    """
    try:
        veredicto = revisar(cuerpo.cql)
    except Rechazo as exc:
        return JSONResponse({"rechazada": True, "motivo": str(exc)}, 422)

    try:
        resultado = _correr(veredicto.cql, cuerpo.parametros)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": f"La base rechazo la sentencia: {exc}"}, 400)

    return JSONResponse(
        {"ejecutada": True, "cql": veredicto.cql, "verbo": veredicto.verbo, **resultado}
    )


@app.get("/health")
def health() -> dict[str, Any]:
    """Estado real de las dos dependencias.

    Responder 200 no significa nada por si solo: la aplicacion arranca igual
    sin base y sin modelo. Lo que importa es 'backend' y 'modelo'.
    """
    return {
        "status": "ok",
        "backend": _almacen.nombre,
        "modelo": "gemini" if _ajustes.modelo_listo else "sin clave",
        "motivo": getattr(_almacen, "motivo", ""),
        "keyspace": _ajustes.keyspace,
        "tablas": [t.nombre for t in TABLAS],
    }
