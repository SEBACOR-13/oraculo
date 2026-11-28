---
title: "Un chatbot sobre Cassandra: el modelo sabe SQL, tu base no"
published: false
description: "Construí un chatbot que consulta y modifica Apache Cassandra en lenguaje natural. Lo difícil no fue conectar el modelo, sino todo lo que hay que poner entre lo que el modelo escribe y lo que la base ejecuta."
tags: cassandra, ai, nosql, devops
cover_image: ""
---

La demo de "pregúntale a tu base de datos en español" se hace en una tarde. Le
pasas el esquema a un modelo de lenguaje, le pides una consulta, la ejecutas y
pintas una tabla. Funciona a la primera y da un poco de vértigo.

El vértigo está justificado. Lo que acabas de construir es un programa que
ejecuta contra tu base de datos **texto que nadie escribió**. Y si la base es
Apache Cassandra, el problema tiene una capa extra: el modelo ha leído
muchísimo SQL y casi nada de CQL, así que escribe SQL con la sintaxis de CQL.

Este artículo cuenta lo que hubo que poner en medio para que el chatbot fuera
útil y no peligroso. La aplicación está desplegada y conversa con una base
real de DataStax Astra DB.

- **Repositorio:** https://github.com/SEBACOR-13/oraculo
- **Aplicación:** https://oraculo-ef9k.onrender.com
- **Base:** Astra DB, keyspace `shortener` (el acortador de enlaces de una actividad anterior)

---

## El recorrido de una pregunta

```
"¿qué enlaces tiene sebastian?"
        │
        ▼
  traductor ── Gemini ──▶ { "cql": "SELECT ... FROM links_by_owner WHERE owner = %(owner)s",
        │                   "parametros": [{"nombre": "owner", "valor": "sebastian", ...}] }
        ▼
  guardia ── lista blanca
        │
        ▼
  ¿escribe? ── sí ──▶ se muestra al usuario y espera confirmación
        │
        no
        ▼
     Cassandra
```

Tres piezas, y el modelo es la menos interesante.

## Primer problema: el modelo piensa en SQL

En una base relacional puedes filtrar por cualquier columna. En Cassandra no.
Los datos se reparten entre nodos según la **clave de partición**, y una
consulta que no la fija no sabe a qué nodo preguntar. Lo medí contra la base
real con la consulta que escribiría cualquiera que venga de SQL:

```sql
SELECT * FROM links_by_code WHERE owner = 'sebastian'
```

```
InvalidRequest: code=2200 [Invalid query]
message="Cannot execute this query as it might involve data filtering and thus
may have unpredictable performance. If you want to execute this query despite
the performance unpredictability, use ALLOW FILTERING"
```

Fíjate en el final del mensaje. El propio error **sugiere el arreglo
equivocado**. `ALLOW FILTERING` hace que la consulta funcione recorriendo todo
el clúster, y es exactamente lo que añadiría un modelo al que le devuelves el
error y le pides que lo corrija.

La respuesta correcta es otra: en Cassandra los datos se duplican a propósito,
una tabla por cada forma de preguntar. Los enlaces viven en `links_by_code`
(para buscar por código) y también en `links_by_owner` (para buscar por
dueño). Preguntar por el dueño es preguntarle a la segunda tabla.

Por eso el esquema que recibe el modelo no es una lista de columnas. Cada tabla
declara su clave de partición por separado de las de agrupamiento, y el texto
lleva reglas en prosa:

```
TABLA links_by_owner (owner text, created_at timestamp, code text, target_url text)
  clave de particion: owner
  columnas de agrupamiento: created_at, code
  nota: Los MISMOS enlaces, copiados y ordenados por dueno. ...

Reglas de CQL que no son opcionales:
- No existen JOIN, ni subconsultas, ni GROUP BY, ni OR en el WHERE.
- Un SELECT solo puede filtrar por la clave de particion completa ...
- Si la pregunta es por una columna que no es clave en una tabla, busca otra
  tabla donde si lo sea. Para eso estan duplicados los datos.
```

Con eso, la misma pregunta termina en la tabla correcta:

```sql
SELECT owner, created_at, code, target_url FROM links_by_owner
WHERE owner = %(owner)s LIMIT 50
```

Y lo que de verdad no se puede hacer, el modelo aprende a decirlo. Ante "dime
el enlace más visitado" no inventa nada:

> No es posible consultar el enlace más visitado con este esquema, ya que
> requeriría ordenar los contadores de mayor a menor y una búsqueda global.

Es la respuesta correcta. Cassandra no ordena globalmente, y un chatbot que
lo admite vale más que uno que devuelve una consulta que no corre.

## Segundo problema: no puedes confiar en lo que escribe

Las reglas en el prompt mejoran mucho el resultado, pero son una petición, no
una garantía. Entre el modelo y la base hay un guardia, y su regla de diseño es
**lista blanca**: no busca palabras peligrosas, acepta solo las formas que el
programa sabe manejar.

| Regla | Por qué |
|---|---|
| Solo `SELECT`, `INSERT`, `UPDATE`, `DELETE` | Nada de `DROP`, `TRUNCATE`, `ALTER`, `GRANT`. |
| La tabla tiene que existir | El modelo a veces inventa tablas plausibles. |
| Sin `keyspace.tabla` | La sesión ya está atada a un keyspace; no se sale de él. |
| Sin `ALLOW FILTERING` | Lo que sugiere el propio error, y lo que no debe pasar. |
| `UPDATE`/`DELETE` con `WHERE` | Sin él afectarían a la tabla completa. |
| Contadores: solo `total = total + N` | Cassandra no admite asignarles un valor fijo. |
| `SELECT` sin `LIMIT` recibe `LIMIT 50` | Un chat no debería traerse la tabla entera. |

Y las escrituras no se ejecutan al vuelo: se le muestra al usuario la
sentencia exacta y se espera su confirmación. El endpoint de confirmación
**vuelve a pasar por el guardia**. El navegador acaba de recibir esa sentencia
del mismo servidor, pero lo que llega de vuelta es una petición HTTP como
cualquier otra, y puede traer cualquier texto. Hay una prueba que lo
comprueba llamando al endpoint a mano con un `TRUNCATE`.

## Tercer problema: las tablas gemelas

Este es el que más me gustó, porque no tiene nada que ver con seguridad y sí
mucho con Cassandra.

`links_by_code` y `links_by_owner` guardan los mismos enlaces. Si el chatbot
borra un enlace de una sola, Cassandra no protesta: la sentencia es válida. La
base queda contando dos historias distintas, y nadie se entera hasta que
alguien pregunta por el dueño y aparece un enlace que ya no existe.

Así que el guardia tiene una regla que no es de seguridad sino de modelo de
datos: **toda escritura sobre una tabla duplicada tiene que tocar también a su
gemela, dentro de un `BATCH`**.

```python
def _gemelas_completas(tablas: set[str]) -> None:
    for nombre in tablas:
        faltan = [g for g in POR_NOMBRE[nombre].gemelas if g not in tablas]
        if faltan:
            raise Rechazo(
                f"'{nombre}' y '{faltan[0]}' guardan los mismos enlaces. "
                f"Cambiar solo '{nombre}' las dejaria contando cosas distintas. ..."
            )
```

Con esa regla en el prompt, "crea un enlace corto prueba que apunte a
https://upt.edu.pe para sebastian" produjo esto sin más indicaciones:

```sql
BEGIN BATCH
  INSERT INTO links_by_code (code, target_url, owner, created_at) VALUES (...);
  INSERT INTO links_by_owner (owner, created_at, code, target_url) VALUES (...);
APPLY BATCH
```

Lo probé de punta a punta contra Astra: el `BATCH` inserta en las dos tablas,
el `BATCH` de borrado las vacía a la vez y la base queda como estaba.

El mismo caso destapó un error sutil. El modelo puso `created_at` en **2023**.
No sabe qué día es, así que fechaba los enlaces nuevos en el pasado de sus
datos de entrenamiento. Y `created_at` es parte de la clave de
`links_by_owner`: una fecha distinta en cada tabla rompería el borrado
posterior. Ahora el prompt lleva la hora actual y la instrucción de usar el
mismo valor en las dos sentencias del lote.

## Cuarto problema: los parámetros llegaban vacíos

Al modelo se le pide la respuesta como JSON estructurado, con un esquema. La
primera versión declaraba los parámetros como un objeto libre:

```python
"parametros": {"type": "object"}
```

Todas las respuestas llegaban así:

```
cql: SELECT * FROM links_by_owner WHERE owner = %(owner)s
par: {}
```

La sentencia estaba bien, pero sin valores. Gemini vacía un objeto que no
declara sus propiedades, y no se pueden declarar porque los nombres cambian
con cada sentencia. La solución fue pedir una lista de elementos fijos:

```python
"parametros": {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "nombre": {"type": "string"},
            "valor": {"type": "string"},
            "tipo": {"type": "string", "enum": ["texto", "numero", "booleano"]},
        },
    },
},
```

El programa convierte cada valor según su tipo, y además según la columna a
la que está atado. Una fecha llega como texto, y el driver de Cassandra no
la acepta en una columna `timestamp` sin convertirla.

Ninguna prueba con el modelo sustituido habría encontrado esto. Solo apareció
al hablar con el modelo real, y por eso el pipeline termina con una pregunta
de verdad.

## Elegir el modelo también fue empírico

El plan era usar `gemini-2.5-flash`. Al desplegar respondió `404`: ya no se
ofrece a cuentas nuevas. Los Flash más grandes devolvían `503` ("high demand")
o se quedaban colgados sin responder. Probé la misma batería de preguntas con
varios y me quedé con `gemini-3.5-flash-lite`: unos 2 segundos por respuesta,
CQL correcto, y se niega bien cuando debe. Para traducir a un lenguaje de
consulta con un esquema delante, un modelo pequeño y rápido sobra.

El traductor reintenta una vez ante `429`, `500` o `503`, porque en el plan
gratuito los picos de demanda son normales y el segundo intento casi siempre
entra.

## El despliegue no se conforma con un 200

La aplicación tiene una base en memoria, que entiende las pocas formas de CQL
que el guardia aprueba, para que las 31 pruebas corran en CI sin credenciales.
Eso tiene un riesgo: un despliegue sin secretos arranca, responde `200` y
conversa sobre datos de mentira.

Por eso `/health` dice con quién habla, y el pipeline exige las dos cosas:

```bash
echo "$respuesta" | grep -q '"backend":"astra"' \
  || { echo "ERROR: no esta conectada a Astra."; fallo=1; }
echo "$respuesta" | grep -q '"modelo":"gemini"' \
  || { echo "ERROR: no tiene clave del modelo."; fallo=1; }
```

Y después hace una pregunta real de punta a punta y exige que termine en un
`SELECT`. El recorrido completo es: `push` a `main` → ruff → pruebas →
`docker build` → deploy hook de Render → `/health` con base y modelo reales →
pregunta de humo. Render tiene `autoDeploy: false`, así que el único camino a
producción es ese.

## Lo que me llevo

- El modelo es la pieza fácil. Lo que hace útil al chatbot es el esquema que
  recibe, y lo que lo hace seguro es lo que viene después.
- En Cassandra, el esquema para el modelo no es la lista de columnas. Son las
  claves de partición y las reglas de lo que no se puede preguntar.
- La desnormalización es un problema del chatbot, no solo del diseño: una
  escritura válida puede dejar la base inconsistente.
- Los fallos que importan solo aparecen hablando con el modelo real: parámetros
  vacíos, fechas en el pasado, modelos que ya no existen.

---

*Actividad Grupal — Base de Datos II · Universidad Privada de Tacna ·
Ing. Patrick Jose Cuadros Quiroga · Sebastián Alejandro Cortez Apaza*
