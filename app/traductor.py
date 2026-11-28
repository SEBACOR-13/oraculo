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
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from app.config import Settings
from app.esquema import describir

URL = "https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent"

INSTRUCCIONES = """\
Eres un traductor de preguntas en espanol a sentencias CQL de Apache \
Cassandra. No eres un asistente conversacional: tu unica salida es el objeto \
JSON que se te pide.

Trabajas sobre este esquema:

{esquema}

Como respondes:
- "cql": una sola sentencia, sin punto y coma final, con los valores como \
parametros con nombre en formato %(nombre)s.
- "parametros": una lista con un elemento por parametro: su nombre (sin \
signos), su valor escrito como texto y su tipo (texto, numero, booleano).
- "explicacion": una frase corta, en espanol, diciendo que hace la sentencia.
- Si la pregunta no se puede responder con este esquema, o pide algo que CQL \
no sabe hacer, deja "cql" vacio y explica en "explicacion" por que no se \
puede y que habria que preguntar en su lugar.
- Las fechas van en formato ISO 8601. Ahora mismo es {ahora}: usalo cuando
  haya que registrar "cuando se creo" algo, y usa el mismo valor en las dos
  tablas de un BATCH, porque created_at es parte de la clave de links_by_owner.
"""

ESQUEMA_RESPUESTA = {
    "type": "object",
    "properties": {
        "cql": {"type": "string"},
        # Una lista y no un objeto: si el esquema declara un objeto sin
        # propiedades fijas, Gemini lo devuelve vacio. Y los nombres de los
        # parametros cambian con cada sentencia, asi que no se pueden fijar.
        "parametros": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "nombre": {"type": "string"},
                    "valor": {"type": "string"},
                    "tipo": {"type": "string", "enum": ["texto", "numero", "booleano"]},
                },
                "required": ["nombre", "valor", "tipo"],
            },
        },
        "explicacion": {"type": "string"},
    },
    "required": ["cql", "parametros", "explicacion"],
}

#: Respuestas que valen un segundo intento: el plan gratuito devuelve 503 en
#: los picos de demanda y casi siempre el siguiente intento entra.
_REINTENTABLE = {429, 500, 503}


@dataclass(frozen=True)
class Propuesta:
    cql: str
    parametros: dict[str, Any] = field(default_factory=dict)
    explicacion: str = ""


class ErrorDelModelo(Exception):
    """El proveedor no respondio o respondio algo que no se entiende."""


def _ahora() -> str:
    # El modelo no sabe que dia es: sin esto fecha los enlaces nuevos en el
    # pasado de sus datos de entrenamiento.
    return datetime.now(UTC).isoformat(timespec="seconds")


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
            "parts": [{"text": INSTRUCCIONES.format(esquema=describir(), ahora=_ahora())}]
        },
        "contents": contenidos,
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
            "responseSchema": ESQUEMA_RESPUESTA,
        },
    }


def _parametros(lista: list[dict[str, Any]]) -> dict[str, Any]:
    """Convierte la lista que devuelve el modelo en un diccionario con tipos."""
    salida: dict[str, Any] = {}
    for elemento in lista:
        nombre = str(elemento.get("nombre", "")).strip().lstrip("$")
        valor, tipo = elemento.get("valor", ""), elemento.get("tipo", "texto")
        if not nombre:
            continue
        try:
            if tipo == "numero":
                numero = float(valor)
                valor = int(numero) if numero.is_integer() else numero
            elif tipo == "booleano":
                valor = str(valor).strip().lower() in ("true", "si", "1")
            elif tipo == "json":
                valor = json.loads(valor)
        except (TypeError, ValueError) as exc:
            raise ErrorDelModelo(f"el parametro {nombre} no es un {tipo} valido") from exc
        salida[nombre] = valor
    return salida


def _pedir(s: Settings, cuerpo: dict[str, Any]) -> httpx.Response:
    for intento in (1, 2):
        try:
            respuesta = httpx.post(
                URL.format(modelo=s.gemini_model),
                headers={"x-goog-api-key": s.gemini_key},
                json=cuerpo,
                timeout=30,
            )
        except httpx.HTTPError as exc:
            if intento == 2:
                raise ErrorDelModelo(f"no se pudo hablar con el modelo: {exc}") from exc
            continue
        if respuesta.status_code in _REINTENTABLE and intento == 1:
            time.sleep(1.5)
            continue
        return respuesta
    raise ErrorDelModelo("el modelo no respondio")


def traducir(
    s: Settings, pregunta: str, historial: list[dict[str, str]] | None = None
) -> Propuesta:
    if not s.modelo_listo:
        raise ErrorDelModelo("falta GEMINI_API_KEY")

    respuesta = _pedir(s, _cuerpo(pregunta, historial or []))
    if respuesta.status_code != 200:
        raise ErrorDelModelo(
            f"el modelo respondio HTTP {respuesta.status_code}: {respuesta.text[:200]}"
        )

    try:
        crudo = respuesta.json()["candidates"][0]["content"]["parts"][0]["text"]
        objeto = json.loads(crudo)
    except (KeyError, IndexError, ValueError) as exc:
        raise ErrorDelModelo(f"respuesta ilegible del modelo: {exc}") from exc

    return Propuesta(
        cql=(objeto.get("cql") or "").strip(),
        parametros=_parametros(objeto.get("parametros") or []),
        explicacion=(objeto.get("explicacion") or "").strip(),
    )
