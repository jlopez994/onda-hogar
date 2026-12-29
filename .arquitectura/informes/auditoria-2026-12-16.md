# Auditoría de onda-hogar (2026-12-16)

Flujo `auditar` del plugin `arquitecto`, con la ficha provisional (sin confirmar). El detalle está en los JSON de esta carpeta. `[V]` = comprobado también a mano en el código.

## Veredicto

Hexágono, no. Vertical slice: partir `server.py` (1.890 líneas) por temas, con un único cliente de Dispatcharr. Las reglas difíciles (`origenes.py`, `reglas.py`, `numeracion.py`) ya son puras.

## Lo que más riesgo tiene

1. **Se puede perder lo que pediste conservar** `[V]`. Si Dispatcharr contesta una lista de grabaciones vacía, `_sweep` (`reglas.py:123-126`) vacía la lista de conservadas, y en pasadas siguientes se borran las caducadas. `server.py:1148` ya prevé esa lista vacía al arrancar; `_sweep`, no. No se ha comprobado que Dispatcharr llegue a contestarla. En casa, `RECORDINGS_KEEP_DAYS=7` lo agrava.
2. **Deshacer la numeración se pierde al reintentar** `[V]`. Si numerar falla a medias y se repite, `organizador.py:322` pisa los números originales de los canales ya movidos.
3. **Errores distinguidos por su texto** `[V]`. `startswith("http 404 ")` y similares en seis sitios de `server.py`. Cambiar el mensaje los rompe sin avisar.
4. **Grabación sin dueño.** Si se pierde la respuesta al crearla, el reintento no apunta quién la programó y su autor no puede borrarla.
5. **Intentos de contraseña limitados solo por IP**, no por usuario, en una ruta pública.

## Reglas repetidas `[V]`

`favorite_first` (`server.py:617`) copia `origenes.promoted`; «quién puede borrar» está en `server.py:1076` y `:1190`.

## Tests

292 en verde en 28 s. Van por HTTP contra un Dispatcharr falso, así que sirven de red para partir el fichero. Faltan los fallos de Dispatcharr al grabar, borrar y parar.

## Conservar

Reglas puras con el reloj como parámetro, `_as_user` como entrada única, idempotencia al grabar, plazos en todas las llamadas y lista cerrada de rutas públicas.

## Plan

1. Corregir 1 y 2, cada uno con su test.
2. `dispatcharr.py`: cliente único y error con su código de estado.
3. Sacar límites, favoritos, grabaciones y administración, un PR por tema y sin cambiar lógica.
4. `server.py` debe seguir exponiendo `_as_user`, `_num` y `_admin`: los usa `onda-provision`. Cada módulo nuevo va también al `Dockerfile`.

Descartado: parar y conservar grabaciones ajenas es a propósito (`docs/api.md:105`).
