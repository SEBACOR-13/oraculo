"""El esquema que ve el modelo de lenguaje.

Esto no es documentacion: es una entrada del programa. Lo que este archivo
diga es, literalmente, todo lo que el modelo sabra de la base cuando escriba
una sentencia.

Y aqui aparece el problema central del proyecto. Un modelo de lenguaje ha
leido millones de consultas SQL y casi ninguna de CQL, asi que por defecto
escribe SQL y lo llama CQL. En Cassandra eso no se parece a un error de
estilo: un `WHERE` sobre una columna que no es clave de particion **no se
puede ejecutar**, porque el motor no sabe en que nodo buscar.

Por eso cada tabla declara su clave de particion por separado de las de
agrupamiento, y por eso el esquema viaja con reglas en prosa. No basta con
decirle al modelo que columnas hay; hay que decirle que puede y que no puede
preguntar.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Tabla:
    nombre: str
    #: Columnas que deciden el nodo. Un SELECT sin todas ellas en el WHERE
    #: obliga a un barrido del anillo entero.
    particion: list[str]
    #: Columnas que ordenan dentro de la particion. Se pueden filtrar por
    #: rango, pero solo despues de fijar la particion.
    agrupamiento: list[str] = field(default_factory=list)
    columnas: dict[str, str] = field(default_factory=dict)
    nota: str = ""
    #: Tablas que guardan los mismos datos y hay que escribir a la vez.
    gemelas: list[str] = field(default_factory=list)
    contador: str | None = None


TABLAS: list[Tabla] = [
    Tabla(
        nombre="links_by_code",
        particion=["code"],
        columnas={
            "code": "text",
            "target_url": "text",
            "owner": "text",
            "created_at": "timestamp",
        },
        nota="Tabla principal de enlaces. Buscar por 'code' es inmediato.",
        gemelas=["links_by_owner"],
    ),
    Tabla(
        nombre="links_by_owner",
        particion=["owner"],
        agrupamiento=["created_at", "code"],
        columnas={
            "owner": "text",
            "created_at": "timestamp",
            "code": "text",
            "target_url": "text",
        },
        nota=(
            "Los MISMOS enlaces, copiados y ordenados por dueno. Existe solo "
            "para poder preguntar 'que enlaces tiene fulano'. Si se pregunta "
            "por un dueno, la respuesta sale de aqui, no de links_by_code."
        ),
        gemelas=["links_by_code"],
    ),
    Tabla(
        nombre="clicks_by_code",
        particion=["code"],
        agrupamiento=["clicked_at", "click_id"],
        columnas={
            "code": "text",
            "clicked_at": "timestamp",
            "click_id": "uuid",
            "referrer": "text",
            "user_agent": "text",
        },
        nota="Un registro por visita. Siempre se consulta fijando 'code'.",
    ),
    Tabla(
        nombre="click_counts",
        particion=["code"],
        columnas={"code": "text", "total": "counter"},
        nota=(
            "Tabla de contadores. NO admite INSERT ni UPDATE con un valor "
            "fijo: solo 'UPDATE click_counts SET total = total + N WHERE "
            "code = ...'. Tampoco admite DELETE de la columna contador."
        ),
        contador="total",
    ),
]

POR_NOMBRE = {t.nombre: t for t in TABLAS}


REGLAS = """\
Reglas de CQL que no son opcionales:
- No existen JOIN, ni subconsultas, ni GROUP BY, ni OR en el WHERE.
- Un SELECT solo puede filtrar por la clave de particion completa, y despues
  por las columnas de agrupamiento en orden. Cualquier otro filtro necesita
  ALLOW FILTERING, que recorre todo el anillo: no lo uses.
- Si la pregunta es por una columna que no es clave en una tabla, busca otra
  tabla donde si lo sea. Para eso estan duplicados los datos.
- Un UPDATE o un DELETE deben llevar la clave primaria completa en el WHERE
  (particion y agrupamiento). Cassandra no borra "todo lo que cumpla algo".
- links_by_code y links_by_owner son copias: toda escritura sobre un enlace
  va en las dos a la vez, dentro de
  BEGIN BATCH <sentencia>; <sentencia>; APPLY BATCH
  Para tocar links_by_owner hacen falta owner y created_at. Si no los conoces
  por la conversacion, no los inventes: deja cql vacio y pide primero
  consultar el enlace.
- Las tablas de contadores solo se modifican sumando o restando, y nunca
  dentro de un BATCH con otras tablas.
- Escribe los valores como parametros %(nombre)s, nunca pegados en el texto.
  Usa como nombre de parametro el nombre de la columna; si una columna se usa
  dos veces, anadele un sufijo (_2, _3).
"""


def describir() -> str:
    """Arma el texto del esquema que acompana a cada pregunta."""
    partes: list[str] = []
    for t in TABLAS:
        columnas = ", ".join(f"{c} {tipo}" for c, tipo in t.columnas.items())
        linea = [f"TABLA {t.nombre} ({columnas})"]
        linea.append(f"  clave de particion: {', '.join(t.particion)}")
        if t.agrupamiento:
            linea.append(f"  columnas de agrupamiento: {', '.join(t.agrupamiento)}")
        if t.nota:
            linea.append(f"  nota: {t.nota}")
        partes.append("\n".join(linea))
    return "\n\n".join(partes) + "\n\n" + REGLAS
