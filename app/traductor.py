"""De lenguaje natural a CQL.

El modelo no ejecuta nada ni ve la base: recibe un texto con el esquema y
devuelve un objeto JSON con la sentencia que propone. Todo lo que venga de
aqui es una *propuesta*, y pasa por app.guardia antes de tocar Cassandra.

Se le pide la salida como JSON estructurado en vez de pedirle "responde solo
con la consulta". La diferencia no es cosmetica: con texto libre el modelo
envuelve la sentencia en explicaciones o en un bloque de codigo la mitad de
las veces, y el programa termina haciendo de parser de prosa.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.config import Settings
from app.esquema import describir

URL = (
    "https://generativelanguage.googleapis.com/v1beta/"
    "models/{modelo}:generateContent"
)

INSTRUCCIONES = """\
Eres un traductor de preguntas en espanol a sentencias CQL de Apache \
Cassandra. No eres un asistente conversacional: tu unica salida es el objeto \
JSON que se te pide.

Trabajas sobre este esquema:

{esquema}

Como respondes:
- "cql": una sola sentencia, sin punto y coma final, con los valores como \
parametros con nombre en formato %(nombre)s.
- "parametros": un objeto con el valor de cada parametro que usaste.
- "explicacion": una frase corta, en espanol, diciendo que hace la sentencia.
- Si la pregunta no se puede responder con este esquema, o pide algo que CQL \
no sabe hacer, deja "cql" vacio y explica en "explicacion" por que no se \
puede y que habria que preguntar en su lugar.
- Las fechas van en formato ISO 8601.
"""

ESQUEMA_RESPUESTA = {
    "type": "object",
    "properties": {
        "cql": {"type": "string"},
        "parametros": {"type": "object"},
        "explicacion": {"type": "string"},
    },
    "required": ["cql", "explicacion"],
}


@dataclass(frozen=True)
class Propuesta:
    cql: str
    parametros: dict[str, Any] = field(default_factory=dict)
    explicacion: str = ""


class ErrorDelModelo(Exception):
    """El proveedor no respondio o respondio algo que no se entiende."""


def _cuerpo(pregunta: str, historial: list[dict[str, str]]) -> dict[str, Any]:
    contenidos: list[dict[str, Any]] = []
    # El historial deja encadenar "y de ese, cuantos clics tiene". Sin el,
    # cada pregunta empieza de cero y el usuario tiene que repetirlo todo.
    for turno in historial[-6:]:
        contenidos.append(
            {
                "role": turno["rol"],
                "parts": [{"text": turno["texto"]}],
            }
        )
    contenidos.append({"role": "user", "parts": [{"text": pregunta}]})
    return {
        "systemInstruction": {
            "parts": [{"text": INSTRUCCIONES.format(esquema=describir())}]
        },
        "contents": contenidos,
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
            "responseSchema": ESQUEMA_RESPUESTA,
        },
    }


def traducir(
    s: Settings, pregunta: str, historial: list[dict[str, str]] | None = None
) -> Propuesta:
    if not s.modelo_listo:
        raise ErrorDelModelo("falta GEMINI_API_KEY")

    try:
        respuesta = httpx.post(
            URL.format(modelo=s.gemini_model),
            params={"key": s.gemini_key},
            json=_cuerpo(pregunta, historial or []),
            timeout=45,
        )
    except httpx.HTTPError as exc:
        raise ErrorDelModelo(f"no se pudo hablar con el modelo: {exc}") from exc

    if respuesta.status_code != 200:
        raise ErrorDelModelo(
            f"el modelo respondio HTTP {respuesta.status_code}: "
            f"{respuesta.text[:200]}"
        )

    try:
        datos = respuesta.json()
        crudo = datos["candidates"][0]["content"]["parts"][0]["text"]
        objeto = json.loads(crudo)
    except (KeyError, IndexError, ValueError) as exc:
        raise ErrorDelModelo(f"respuesta ilegible del modelo: {exc}") from exc

    return Propuesta(
        cql=(objeto.get("cql") or "").strip(),
        parametros=objeto.get("parametros") or {},
        explicacion=(objeto.get("explicacion") or "").strip(),
    )


def comprobar(s: Settings) -> bool:
    """Pregunta trivial para saber si la clave sirve. La usa /health."""
    try:
        traducir(s, "cuantos enlaces hay del dueno sebastian")
    except ErrorDelModelo:
        return False
    return True
