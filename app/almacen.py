"""Ejecucion de la sentencia aprobada.

Hay dos implementaciones detras de la misma interfaz:

- `Astra`, que habla con la base real por el driver de Cassandra.
- `Memoria`, que guarda las filas en diccionarios y entiende las pocas formas
  de sentencia que el guardia deja pasar.

La segunda existe para que las pruebas corran en CI sin credenciales y para
que la aplicacion arranque aunque la base no este configurada. Eso trae un
riesgo que hay que nombrar: un despliegue mal configurado se veria perfecto,
respondiendo preguntas sobre datos de mentira. Por eso /health dice siempre
con cual de las dos esta hablando, y el pipeline falla si no es la real.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from typing import Any, Protocol

from app.config import Settings
from app.esquema import POR_NOMBRE


class Almacen(Protocol):
    nombre: str

    def ejecutar(self, cql: str, parametros: dict[str, Any]) -> list[dict[str, Any]]: ...


# --------------------------------------------------------- tipos de valores


def _partir(texto: str) -> list[str]:
    """Separa por comas que no esten dentro de parentesis."""
    trozos, actual, nivel = [], [], 0
    for c in texto:
        if c == "(":
            nivel += 1
        elif c == ")":
            nivel -= 1
        if c == "," and nivel == 0:
            trozos.append("".join(actual).strip())
            actual = []
        else:
            actual.append(c)
    if "".join(actual).strip():
        trozos.append("".join(actual).strip())
    return trozos


def _insercion(cql: str) -> tuple[list[str], list[str]]:
    """Columnas y expresiones de un INSERT INTO t (a, b) VALUES (x, y)."""
    hallazgo = re.search(r"\(([^)]*)\)\s*VALUES\s*\((.*)\)", cql, re.I | re.S)
    if not hallazgo:
        raise ValueError("INSERT sin lista de columnas y valores")
    columnas = [c.strip().lower() for c in hallazgo.group(1).split(",")]
    return columnas, _partir(hallazgo.group(2))


def _tipos(cql: str) -> dict[str, str]:
    """Que tipo de columna recibe cada parametro de la sentencia.

    El modelo solo sabe emitir JSON, asi que una fecha le llega al programa
    como texto y un uuid tambien. El driver no adivina: si se le pasa una
    cadena donde la columna es timestamp, Cassandra la rechaza. Hay que mirar
    a que columna esta atado cada parametro y convertir segun el esquema.
    """
    columnas: dict[str, str] = {}
    for t in POR_NOMBRE.values():
        if re.search(rf"\b{t.nombre}\b", cql, re.I):
            columnas.update(t.columnas)

    tipos: dict[str, str] = {}
    for col, marcador in re.findall(r"(\w+)\s*(?:<=|>=|=|<|>)\s*%\((\w+)\)s", cql):
        if col.lower() in columnas:
            tipos[marcador] = columnas[col.lower()]

    for sentencia in re.split(r";", cql):
        if re.search(r"\bINSERT\b", sentencia, re.I):
            nombres, valores = _insercion(sentencia)
            for nombre, valor in zip(nombres, valores, strict=False):
                marca = re.fullmatch(r"%\((\w+)\)s", valor)
                if marca and nombre in columnas:
                    tipos[marca.group(1)] = columnas[nombre]
    return tipos


def convertir(cql: str, parametros: dict[str, Any]) -> dict[str, Any]:
    tipos = _tipos(cql)
    salida: dict[str, Any] = {}
    for clave, valor in parametros.items():
        tipo = tipos.get(clave)
        if isinstance(valor, str) and tipo == "timestamp":
            valor = datetime.fromisoformat(valor.replace("Z", "+00:00"))
        elif isinstance(valor, str) and tipo == "uuid":
            valor = uuid.UUID(valor)
        elif tipo == "counter" and not isinstance(valor, int):
            valor = int(valor)
        salida[clave] = valor
    return salida


# ------------------------------------------------------------------- Astra


def _ruta_bundle(s: Settings) -> str:
    """Deja el Secure Connect Bundle en disco y devuelve su ruta.

    Se puede llegar a el por tres caminos, en orden de preferencia: un
    archivo ya presente, la API de Astra (que siempre entrega el vigente) o
    un base64 en una variable de entorno.
    """
    import base64
    import os
    import tempfile

    if s.scb_path and os.path.exists(s.scb_path):
        return s.scb_path

    if s.db_id:
        import httpx

        respuesta = httpx.post(
            f"https://api.astra.datastax.com/v2/databases/{s.db_id}/secureBundleURL",
            headers={"Authorization": f"Bearer {s.token}"},
            json={},
            timeout=60,
        )
        respuesta.raise_for_status()
        url = respuesta.json()["downloadURL"]
        contenido = httpx.get(url, timeout=120, follow_redirects=True).content
        h = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        h.write(contenido)
        h.close()
        return h.name

    if s.scb_b64:
        h = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        h.write(base64.b64decode(s.scb_b64, validate=True))
        h.close()
        return h.name

    raise FileNotFoundError("falta ASTRA_DB_ID, ASTRA_SCB_PATH o ASTRA_SCB_B64")


class Astra:
    nombre = "astra"

    def __init__(self, s: Settings) -> None:
        from cassandra.auth import PlainTextAuthProvider
        from cassandra.cluster import Cluster

        cluster = Cluster(
            cloud={"secure_connect_bundle": _ruta_bundle(s)},
            auth_provider=PlainTextAuthProvider("token", s.token),
        )
        self._sesion = cluster.connect(s.keyspace)
        self._sesion.default_timeout = 30

    def ejecutar(self, cql: str, parametros: dict[str, Any]) -> list[dict[str, Any]]:
        filas = self._sesion.execute(cql, convertir(cql, parametros))
        return [dict(f._asdict()) for f in filas]


# ----------------------------------------------------------------- memoria


class Memoria:
    """Interprete minimo de las formas de CQL que el guardia aprueba.

    No es un Cassandra de juguete y no intenta serlo: entiende igualdad sobre
    la clave, LIMIT, inserciones, actualizaciones, borrados, sumas a un
    contador y lotes. Cualquier otra cosa no deberia haber llegado hasta aqui.
    """

    nombre = "memoria"

    def __init__(self, motivo: str = "") -> None:
        #: Por que no se esta usando la base real, si es que deberia.
        self.motivo = motivo
        self.datos: dict[str, list[dict[str, Any]]] = {t: [] for t in POR_NOMBRE}
        self._sembrar()

    def _sembrar(self) -> None:
        creado = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
        self.datos["links_by_code"] = [
            {
                "code": "upt",
                "target_url": "https://www.upt.edu.pe",
                "owner": "sebastian",
                "created_at": creado,
            },
            {
                "code": "bd2",
                "target_url": "https://cassandra.apache.org",
                "owner": "sebastian",
                "created_at": creado,
            },
            {
                "code": "luis",
                "target_url": "https://www.couchbase.com",
                "owner": "luis",
                "created_at": creado,
            },
        ]
        self.datos["links_by_owner"] = [dict(f) for f in self.datos["links_by_code"]]
        self.datos["click_counts"] = [
            {"code": "upt", "total": 12},
            {"code": "bd2", "total": 3},
        ]

    # -- analisis ---------------------------------------------------------

    @staticmethod
    def _tabla(cql: str) -> str:
        hallazgo = re.search(r"\b(?:FROM|INTO|UPDATE)\s+(\w+)", cql, re.I)
        if not hallazgo:
            raise ValueError("sentencia sin tabla")
        return hallazgo.group(1).lower()

    @staticmethod
    def _valor(expresion: str, parametros: dict[str, Any]) -> Any:
        marca = re.fullmatch(r"%\((\w+)\)s", expresion.strip())
        if marca:
            return parametros.get(marca.group(1))
        if "now()" in expresion.lower():
            return datetime.now(UTC)
        if expresion.lower().strip() == "uuid()":
            return uuid.uuid4()
        return expresion.strip().strip("'")

    def _condiciones(self, cql: str, parametros: dict[str, Any]) -> dict[str, Any]:
        trozo = re.split(r"\bWHERE\b", cql, flags=re.I)
        if len(trozo) < 2:
            return {}
        cuerpo = re.split(r"\bLIMIT\b", trozo[1], flags=re.I)[0]
        return {
            col.lower(): self._valor(expr, parametros)
            for col, expr in re.findall(r"(\w+)\s*=\s*(%\(\w+\)s|'[^']*'|\w+)", cuerpo)
        }

    @staticmethod
    def _coincide(fila: dict[str, Any], condiciones: dict[str, Any]) -> bool:
        return all(str(fila.get(c)) == str(v) for c, v in condiciones.items())

    # -- ejecucion ----------------------------------------------------------

    def ejecutar(self, cql: str, parametros: dict[str, Any]) -> list[dict[str, Any]]:
        parametros = convertir(cql, parametros)
        lote = re.match(
            r"^\s*BEGIN\s+BATCH\s+(.*?)\s*APPLY\s+BATCH\s*$", cql, re.I | re.S
        )
        if lote:
            for sentencia in (s for s in lote.group(1).split(";") if s.strip()):
                self._una(sentencia.strip(), parametros)
            return []
        return self._una(cql, parametros)

    def _una(self, cql: str, parametros: dict[str, Any]) -> list[dict[str, Any]]:
        verbo = cql.split(None, 1)[0].upper()
        tabla = self._tabla(cql)
        filas = self.datos.setdefault(tabla, [])

        if verbo == "INSERT":
            columnas, valores = _insercion(cql)
            pares = zip(columnas, valores, strict=True)
            nueva = {c: self._valor(v, parametros) for c, v in pares}
            clave = POR_NOMBRE[tabla].particion + POR_NOMBRE[tabla].agrupamiento
            # En Cassandra un INSERT con una clave existente sobrescribe.
            self.datos[tabla] = [
                f for f in filas if any(f.get(k) != nueva.get(k) for k in clave)
            ] + [nueva]
            return []

        condiciones = self._condiciones(cql, parametros)

        if verbo == "SELECT":
            elegidas = [dict(f) for f in filas if self._coincide(f, condiciones)]
            tope = re.search(r"\bLIMIT\s+(\d+)", cql, re.I)
            return elegidas[: int(tope.group(1))] if tope else elegidas

        if verbo == "DELETE":
            self.datos[tabla] = [f for f in filas if not self._coincide(f, condiciones)]
            return []

        if verbo == "UPDATE":
            objetivo = [f for f in filas if self._coincide(f, condiciones)]
            antes = re.split(r"\bWHERE\b", cql, flags=re.I)[0]
            suma = re.search(r"(\w+)\s*=\s*\1\s*([-+])\s*(%\(\w+\)s|\d+)", antes, re.I)
            if suma:
                columna, signo, expr = suma.group(1).lower(), suma.group(2), suma.group(3)
                cantidad = int(self._valor(expr, parametros))
                cantidad = cantidad if signo == "+" else -cantidad
                if not objetivo:
                    # Un contador que no existe se crea al sumarle, como en Cassandra.
                    filas.append({**condiciones, columna: cantidad})
                for f in objetivo:
                    f[columna] = f.get(columna, 0) + cantidad
                return []
            asignaciones = re.findall(r"(\w+)\s*=\s*(%\(\w+\)s|'[^']*')", antes)
            if not objetivo:
                # UPDATE en Cassandra tambien es upsert.
                objetivo = [dict(condiciones)]
                filas.append(objetivo[0])
            for f in objetivo:
                for columna, expr in asignaciones:
                    f[columna.lower()] = self._valor(expr, parametros)
            return []

        raise ValueError(f"verbo no soportado en memoria: {verbo}")


# ----------------------------------------------------------------- fabrica


def abrir(s: Settings) -> Almacen:
    """Devuelve la base real si se puede; si no, la de memoria."""
    if s.base_lista:
        try:
            return Astra(s)
        except Exception as exc:  # noqa: BLE001 - el motivo lo reporta /health
            return Memoria(motivo=f"{type(exc).__name__}: {exc}"[:300])
    return Memoria(motivo="no hay credenciales de Astra")
