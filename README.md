# oraculo

Un chatbot que consulta y modifica una base **Apache Cassandra** (DataStax Astra DB)
a partir de preguntas en español. Las preguntas se traducen a CQL con Gemini, pero
ninguna sentencia llega a la base sin pasar antes por un guardia de lista blanca, y
ninguna escritura se ejecuta sin que el usuario la vea y la confirme.

| | |
|---|---|
| **Aplicación** | https://oraculo-ef9k.onrender.com |
| **Artículo** | https://dev.to/sebacor13/un-chatbot-sobre-cassandra-el-modelo-sabe-sql-tu-base-no-1j0p |
| **Base de datos** | Astra DB, keyspace `shortener` (la del acortador de la Actividad 1) |
| **Modelo** | Gemini 3.5 Flash-Lite, salida JSON estructurada |
| **Autor** | Sebastián Alejandro Cortez Apaza |

## Cómo viaja una pregunta

```
"¿qué enlaces tiene sebastian?"
        │
        ▼
  traductor ── Gemini ──▶ { "cql": "SELECT * FROM links_by_owner WHERE owner = %(owner)s",
        │                   "parametros": {"owner": "sebastian"} }
        ▼
  guardia ── lista blanca: ¿verbo permitido? ¿tabla existe? ¿sin ALLOW FILTERING?
        │                  ¿escritura con WHERE? ¿gemelas juntas? ¿contador sumando?
        ▼
  ¿escribe? ── sí ──▶ se le muestra al usuario y espera confirmación
        │                         │
        no                        ▼
        │               /api/ejecutar ── vuelve a pasar por el guardia
        ▼                         │
     Cassandra ◀──────────────────┘
```

## Por qué hace falta un guardia

Un modelo de lenguaje ha visto muchísimo SQL y muy poco CQL, y escribe SQL con la
sintaxis de CQL. En Cassandra eso no es un detalle: un `WHERE` sobre una columna que no
es clave de partición **no se puede ejecutar**. El guardia no busca palabras peligrosas;
acepta solo las formas que el programa sabe manejar y rechaza todo lo demás:

| Regla | Por qué |
|---|---|
| Solo `SELECT`, `INSERT`, `UPDATE`, `DELETE` | Nada de `DROP`, `TRUNCATE`, `ALTER`, `GRANT`. |
| La tabla tiene que existir en el esquema | El modelo a veces inventa tablas plausibles. |
| Sin `ALLOW FILTERING` | Recorre el anillo entero. |
| `UPDATE` y `DELETE` con `WHERE` | Sin él, afectarían a la tabla completa. |
| Contadores: solo `total = total + N` | Cassandra no admite asignarles un valor. |
| Enlaces: las dos tablas a la vez, en `BATCH` | `links_by_code` y `links_by_owner` son copias. Cambiar una sola no da error: deja la base contando dos historias. |
| `SELECT` sin `LIMIT` recibe `LIMIT 50` | Un chat no debería traerse la tabla entera. |
| Una sola sentencia (o un `BATCH`) | Si llegan tres, se ejecutaría la primera y el usuario creería que fueron tres. |

## Correrlo en local

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements-dev.txt
.venv/Scripts/pytest
.venv/Scripts/uvicorn app.main:app --reload
```

Sin variables de entorno arranca igual, con una base en memoria y sin modelo: sirve para
la interfaz y las pruebas. Para hablar con Astra y Gemini:

| Variable | Qué es |
|---|---|
| `ASTRA_DB_TOKEN` | Token de aplicación de Astra (`AstraCS:...`). Secreto. |
| `ASTRA_DB_ID` | Identificador de la base. Con él y el token se descarga el Secure Connect Bundle. |
| `GEMINI_API_KEY` | Clave de Google AI Studio. Secreto. |
| `GEMINI_MODEL` | Opcional, por defecto `gemini-3.5-flash-lite`. |

## Despliegue

`push` a `main` → ruff → 28 pruebas → `docker build` → deploy hook de Render → espera a
que `/health` responda **con `"backend":"astra"` y `"modelo":"gemini"`** → hace una
pregunta real de punta a punta. Si la aplicación arranca pero sin base o sin modelo, el
pipeline falla: un chatbot que conversa sobre datos de mentira se ve perfecto y no sirve.

Render tiene `autoDeploy: false`, así que el único camino a producción es el pipeline.

## Pruebas

Las pruebas no tocan ni Astra ni Gemini. El modelo se sustituye por respuestas fijas y la
base corre en un intérprete en memoria de las formas de CQL que el guardia aprueba. Lo
que se prueba es lo importante: qué se ejecuta, qué pide confirmación y qué se rechaza.

## Licencia

MIT
