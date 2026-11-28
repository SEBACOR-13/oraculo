"""El filtro que decide si una sentencia generada se ejecuta o no.

Un modelo de lenguaje produce texto plausible, no texto correcto, y aqui el
texto se ejecuta contra una base de datos real. Entre "el modelo escribio
algo" y "la base lo ejecuto" tiene que haber una capa que no confie en el
modelo en absoluto.

Esa capa es esta, y su regla de diseno es una sola: **lista blanca**. No se
trata de buscar palabras peligrosas y rechazarlas, porque esa lista nunca
esta completa. Se trata de aceptar unicamente la forma exacta que el programa
sabe manejar y rechazar todo lo demas, incluido lo que parece inofensivo.

Hay ademas una regla que no tiene que ver con seguridad sino con Cassandra:
los enlaces viven duplicados en dos tablas. Escribir en una sola no da error;
deja la base contando dos historias distintas sin que nadie se entere. Por
eso esas escrituras solo se aceptan dentro de un BATCH que toque las dos.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.esquema import POR_NOMBRE

VERBOS = ("SELECT", "INSERT", "UPDATE", "DELETE")
ESCRITURAS = ("INSERT", "UPDATE", "DELETE")

#: Limite que se le pone a cualquier SELECT que venga sin uno.
TOPE = 50

_LOTE = re.compile(
    r"^BEGIN\s+BATCH\s+(?P<cuerpo>.*?)\s*;?\s*APPLY\s+BATCH$",
    re.IGNORECASE | re.DOTALL,
)


class Rechazo(Exception):
    """La sentencia no pasa el filtro. El mensaje se le muestra al usuario."""


@dataclass(frozen=True)
class Veredicto:
    cql: str
    verbo: str
    tabla: str
    #: True si la sentencia cambia datos y hay que pedir confirmacion.
    escribe: bool


# ------------------------------------------------------------- una sentencia


def _verbo(cql: str) -> str:
    primera = cql.split(None, 1)[0].upper()
    if primera not in VERBOS:
        raise Rechazo(f"Solo se permiten {', '.join(VERBOS)}; se intento '{primera}'.")
    return primera


def _tabla(cql: str, verbo: str) -> str:
    patrones = {
        "SELECT": r"\bFROM\s+([A-Za-z_][A-Za-z0-9_.]*)",
        "DELETE": r"\bFROM\s+([A-Za-z_][A-Za-z0-9_.]*)",
        "INSERT": r"\bINTO\s+([A-Za-z_][A-Za-z0-9_.]*)",
        "UPDATE": r"\bUPDATE\s+([A-Za-z_][A-Za-z0-9_.]*)",
    }
    hallazgo = re.search(patrones[verbo], cql, re.IGNORECASE)
    if not hallazgo:
        raise Rechazo("No se reconoce sobre que tabla actua la sentencia.")
    nombre = hallazgo.group(1).lower()
    if "." in nombre:
        # keyspace.tabla: la sesion ya esta atada a un keyspace, y dejar que
        # el modelo elija otro es dejarle salir del esquema que se le dio.
        raise Rechazo("La sentencia nombra un keyspace; solo se trabaja en el propio.")
    if nombre not in POR_NOMBRE:
        raise Rechazo(
            f"La tabla '{nombre}' no existe en este esquema. El modelo se la invento."
        )
    return nombre


def _sin_filtrado_total(cql: str) -> None:
    if re.search(r"\bALLOW\s+FILTERING\b", cql, re.IGNORECASE):
        raise Rechazo(
            "La consulta pide ALLOW FILTERING, que recorre toda la base. "
            "Hay que preguntar por la clave de particion."
        )


def _con_condicion(cql: str, verbo: str) -> None:
    """UPDATE y DELETE sin WHERE afectarian a la tabla entera."""
    if verbo in ("UPDATE", "DELETE") and not re.search(r"\bWHERE\b", cql, re.IGNORECASE):
        raise Rechazo(f"Un {verbo} sin WHERE afectaria a toda la tabla. No se ejecuta.")


def _contador(cql: str, tabla: str, verbo: str) -> None:
    """Las tablas de contadores solo aceptan incrementos."""
    t = POR_NOMBRE[tabla]
    if not t.contador:
        return
    if verbo == "INSERT":
        raise Rechazo(
            f"'{tabla}' es una tabla de contadores: no admite INSERT. "
            f"Se crea sumando: UPDATE {tabla} SET {t.contador} = {t.contador} + N."
        )
    if verbo == "UPDATE" and not re.search(
        rf"\b{t.contador}\s*=\s*{t.contador}\s*[-+]", cql, re.IGNORECASE
    ):
        raise Rechazo(
            f"A '{t.contador}' no se le puede asignar un valor fijo; "
            f"solo '{t.contador} = {t.contador} + N'."
        )


def _poner_tope(cql: str) -> str:
    """Un SELECT sin LIMIT puede traerse la tabla entera a la memoria."""
    if re.search(r"\bLIMIT\s+\d+", cql, re.IGNORECASE):
        return cql
    return f"{cql} LIMIT {TOPE}"


def _simple(cql: str) -> tuple[str, str]:
    """Valida una sentencia suelta y devuelve (verbo, tabla)."""
    verbo = _verbo(cql)
    tabla = _tabla(cql, verbo)
    _sin_filtrado_total(cql)
    _con_condicion(cql, verbo)
    _contador(cql, tabla, verbo)
    return verbo, tabla


# ------------------------------------------------------------------ gemelas


def _gemelas_completas(tablas: set[str]) -> None:
    """Toda tabla duplicada que se escribe tiene que ir con su gemela."""
    for nombre in tablas:
        faltan = [g for g in POR_NOMBRE[nombre].gemelas if g not in tablas]
        if faltan:
            raise Rechazo(
                f"'{nombre}' y '{faltan[0]}' guardan los mismos enlaces. "
                f"Cambiar solo '{nombre}' las dejaria contando cosas distintas. "
                "Hay que escribir en las dos dentro de un BEGIN BATCH ... APPLY BATCH."
            )


def _lote(cuerpo: str) -> Veredicto:
    sentencias = [s.strip() for s in cuerpo.split(";") if s.strip()]
    if not sentencias:
        raise Rechazo("El BATCH llego vacio.")
    tablas: set[str] = set()
    for s in sentencias:
        verbo, tabla = _simple(s)
        if verbo not in ESCRITURAS:
            raise Rechazo("Dentro de un BATCH solo van escrituras.")
        if POR_NOMBRE[tabla].contador:
            # Cassandra no mezcla contadores con filas normales en un mismo
            # lote: es una regla del motor, no una preferencia de estilo.
            raise Rechazo("Los contadores no pueden ir en un BATCH con otras tablas.")
        tablas.add(tabla)
    _gemelas_completas(tablas)
    texto = "BEGIN BATCH\n  " + ";\n  ".join(sentencias) + ";\nAPPLY BATCH"
    return Veredicto(
        cql=texto, verbo="BATCH", tabla=", ".join(sorted(tablas)), escribe=True
    )


# ------------------------------------------------------------------ entrada


def revisar(cql: str) -> Veredicto:
    """Aprueba la sentencia o levanta Rechazo explicando por que no."""
    limpio = cql.strip().rstrip(";").strip()
    if not limpio:
        raise Rechazo("No se genero ninguna sentencia.")

    lote = _LOTE.match(limpio)
    if lote:
        return _lote(lote.group("cuerpo"))

    # Varias sentencias sueltas: el driver solo ejecutaria la primera y el
    # usuario creeria que se hicieron todas.
    if ";" in limpio:
        raise Rechazo(
            "La respuesta trae varias sentencias sueltas. "
            "Si deben ir juntas, tienen que estar en un BATCH."
        )

    verbo, tabla = _simple(limpio)
    if verbo in ESCRITURAS:
        _gemelas_completas({tabla})
    final = _poner_tope(limpio) if verbo == "SELECT" else limpio
    return Veredicto(cql=final, verbo=verbo, tabla=tabla, escribe=verbo in ESCRITURAS)
