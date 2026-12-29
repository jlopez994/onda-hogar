# Auditoría de onda-hogar (2026-12-16)

Hecha con el flujo `auditar` del plugin `arquitecto`, antes de partir `server.py` en el paquete `onda/`. El estado de
cada punto se revisó el 2026-12-29.

## Veredicto

Hexágono, no. Vertical slice con un único cliente de Dispatcharr, que es la estructura que tiene hoy `onda/`.

## Riesgos

| Punto | Estado |
|---|---|
| Una lista de grabaciones vacía hacía olvidar las conservadas | Corregido (`onda/video/reglas.py`) |
| Repetir una numeración a medias perdía los números originales | Corregido (`onda/canales/organizador.py`) |
| Errores de Dispatcharr distinguidos por su texto | Corregido |
| Intentos de contraseña limitados solo por IP | Corregido: también por cuenta (#37) |
| Si se pierde la respuesta al crear una grabación, el reintento no apunta quién la programó | Corregido en parte (`onda/api/grabar.py`): se relee y se apunta; si también falla la relectura, queda sin autor |

## Conservar

Reglas puras con el reloj como parámetro, `as_user` como entrada única, idempotencia al grabar, plazos en todas las
llamadas y lista cerrada de rutas públicas.

Descartado: parar y conservar grabaciones ajenas es a propósito (`docs/api.md`).
