# API de Onda Hogar (`/onda/v1/`)

Lo que llaman las apps de Onda (Android, LG, Apple) a un servidor Onda Hogar. Todo va por el mismo puerto que
Dispatcharr: el proxy (`Caddyfile`) manda `/onda/v1/*` a este servicio y lo demás a Dispatcharr.

## Cómo se autentica

- Cada petición lleva el usuario y la contraseña **Xtream** de un usuario de Dispatcharr (Users → «API & XC»), en el
  cuerpo JSON (`username`, `password`, y `device`, un id corto del aparato que sale en el log) o en la ruta de las
  URL de reproducción. Este servicio los valida contra `player_api.php` de Dispatcharr y no guarda nada.
- Los extras (diferido, grabaciones, origen, release) necesitan `DISPATCHARR_API_KEY`: sin ella responden
  `503 {"error":"no_configurado"}` (salvo `report` y el mando).
- Las URL de reproducción repiten las credenciales en cada refresco: una vez aceptadas se recuerdan 5 min (solo su hash).
- Límite por IP: 5 intentos de contraseña por minuto (`RATE_MAX`); cada ruta tiene además su cupo. Pasarse da
  `429 {"error":"demasiados_intentos"}` con `Retry-After`.

## Errores

Siempre `{"error": "<código>"}`:

| Status | Código | Cuándo |
|---|---|---|
| 400 | `peticion_invalida` | cuerpo o parámetros que no valen |
| 401 | `credenciales_invalidas` | usuario o contraseña mala |
| 403 | `solo_administradores` | la ruta es de admins de Dispatcharr y el usuario no lo es |
| 404 | `no_existe`, `no_lo_estas_viendo`, `tele_no_conectada`, `no_encontrado` | según la ruta |
| 409 | `ocupado`, `origen_no_valido`, `no_esta_grabando`, `otro_canal`, `organizador_apagado`, `recien_ordenado` | según la ruta |
| 429 | `demasiados_intentos` | límite de intentos |
| 500 | `no_se_pudo_guardar` | el organizador no pudo escribir en su carpeta |
| 502 | `dispatcharr_no_disponible` | Dispatcharr caído o con una respuesta rara |
| 503 | `no_configurado`, `sin_sitio` | sin clave de API; sin plazas o disco para el diferido |

## Rutas

### Estado

`GET /onda/v1/health` → `200 {"status":"ok","hogar":1,"version":"<versión>"}`. Sin credenciales. La app lo usa para
reconocer un servidor Onda Hogar (onda-web, `docs/hogar.md`).

### Lo que se está viendo

- `POST /onda/v1/release` `{username,password,device}` → `200 {"released": n}`. Corta las sesiones HLS del usuario
  (emisión a la tele): al cambiar de canal emitiendo, la anterior ocuparía una conexión del proveedor unos segundos más.
  Corta todas las del usuario, no solo la de este aparato.
- `POST /onda/v1/now` `{username,password,device}` → `200 {"channels":[…]}`. Información técnica de lo que ve el
  usuario, para la pantalla de depuración: `channel`, `name`, `provider`, `source`, `source_index`, `source_count`,
  `resolution`, `video_codec`, `fps`, `audio_codec`, `audio_channels`, `bitrate_kbps`, `ffmpeg_speed`, `uptime_s`,
  `state`, `outputs`. Nunca la URL del origen.
- `POST /onda/v1/sources` `+ {channel}` → `200 {"channel","sources":[{id,name,provider,resolution,fps,current,busy,favorite}]}`,
  o `404 no_lo_estas_viendo`. Los orígenes del canal, en su orden de failover.
- `POST /onda/v1/source` `+ {channel,source}` → `200 {"ok":true,"source"}`, `409 ocupado` u `409 origen_no_valido`.
  Cambia el origen del canal **para todos los que lo ven**.
- `POST /onda/v1/source/favorite` `+ {channel,source,favorite}` → `200 {"ok":true,"source","favorite"}` u
  `409 origen_no_valido`. Marca (`true`) o quita (`false`) el origen favorito del canal, uno por canal y para toda la
  casa, guardado en el ajuste `onda_favoritos` de Dispatcharr. Al marcarlo pasa a ser el primero del canal (la carta
  sigue la última); quitarlo no devuelve el orden anterior. No cambia lo que se está viendo. El organizador (abajo) lo
  mantiene primero.

`sources`, `source` y `source/favorite` valen para un canal que ve el usuario o una tele del mando.

### Diferido (pausar y retroceder en directo)

- `GET /onda/v1/timeshift/{usuario}/{contraseña}/{stream_id}.m3u8?device={id}` → `302` a
  `s/{token}/index.m3u8`. Abre (o reutiliza) una sesión: un HLS en vivo con 1 h de ventana, grabado en el disco de
  este servicio mientras alguien lo ve. `503 sin_sitio` si no quedan plazas (`TIMESHIFT_MAX_SESSIONS`, 4); `409
  otro_canal` si el aparato abrió otro canal después.
- `GET /onda/v1/timeshift/s/{token}/index.m3u8` y `…/{n}.ts`: la lista y sus trozos.
- `DELETE /onda/v1/timeshift/s/{token}`: cierra la sesión. Si no, caduca a los 5 min sin peticiones.
- El disco total del diferido tiene un tope (`TIMESHIFT_MAX_GB`, 4 GiB): al pasarlo se cierra la sesión que más ocupa.

### Grabaciones

Son las del DVR de Dispatcharr y son de toda la casa: cualquier usuario ve, programa, reproduce y borra todas.

Cada grabación (R): `{id, channel, channel_name, title, start, end, status, playable, temp}`. `status` es
`scheduled`, `recording`, `completed` o `failed`; `playable`, si ya se puede ver; `temp`, si se borrará sola (y la app
ofrece conservarla).

- `POST /onda/v1/recordings` `{username,password,device}` → `200 {"recordings":[R…]}`: grabando primero, luego las
  programadas (la más próxima antes) y luego el resto (la más nueva antes).
- `POST /onda/v1/record` `+ {channel,start,end,title,temp?}` → `201 {"recording":R}`, o `200` si ya existía una de ese
  canal y esa hora de inicio. `start`/`end` en ISO 8601, como mucho 6 h; `channel` es el `stream_id` de la lista
  Xtream del usuario. `temp: true` la marca como de un aviso: se borra sola unas horas después de acabar
  (`RULES_KEEP_HOURS`, 3).
- `POST /onda/v1/record/delete` `+ {id}` → `200 {"deleted":true}` o `404 no_existe`. Si está grabando, la para antes.
- `POST /onda/v1/record/stop` `+ {id}` → `200 {"stopped":true}`, `404 no_existe` o `409 no_esta_grabando`. Para una en
  curso y se queda con lo grabado.
- `POST /onda/v1/record/keep` `+ {id}` → `200 {"kept":true}` o `404 no_existe`. Ya no se borra sola.
- `GET /onda/v1/recording/{usuario}/{contraseña}/{id}.m3u8` → `302` a `s/{token}/index.m3u8`; luego
  `…/s/{token}/index.m3u8`, `…/seg_{n}.ts` (grabando) o `…/{n}.ts` (terminada). Siempre HLS: una terminada se trocea
  otra vez en una caché local (`GRABACIONES_MAX_GB`, 14 GiB) que suelta lo que lleva más sin verse.

Con `RECORDINGS_KEEP_DAYS` (apagado por defecto), también lo grabado a mano se borra esos días después de acabar, salvo
lo que se haya conservado.

### Mando a distancia

El móvil maneja una tele con Onda abierta, sea cual sea el usuario de cada uno. Todo en memoria.

- `POST /onda/v1/mando/tele` `{username,password,device,name?,kind,state,wait?}` → `200 {"orders":[…]}`. La tele cuenta
  lo que tiene puesto y se lleva las órdenes pendientes; con `wait: true` espera hasta 10 s a que llegue alguna.
  `kind`: `lg`, `androidtv` o `appletv` (la Apple TV ignora `volume`). `state`: `{channel, name, title, paused, behind_s, direct}`.
- `POST /onda/v1/mando/teles` `{username,password,device}` → `200 {"teles":[{device,name,kind,state,seen_s}]}`: las
  teles que han llamado en los últimos 30 s.
- `POST /onda/v1/mando/orden` `+ {tele, action, …}` → `200 {"ok":true}` o `404 tele_no_conectada`. `action`: `tune` y
  `source` (con `channel`), `zap` y `volume` (con `delta`, de -10 a 10), `seek` (con `seconds`, de -3600 a 3600),
  `toggle`, `play`, `pause`, `live`, `stop`, `reload`, `direct`, `timeshift`. Una orden que la tele no recoge en 15 s
  se descarta.

### Informe de la app

`POST /onda/v1/report` `+ {version?, summary?, crash?, log?}` → `200 {"ref":"<id>"}`. Lo deja en el log del servicio,
una línea por línea y sin contraseñas, para buscarlo por `ref`. No necesita la clave de API.

### Lo que no hay

`/onda/v1/eventos` da `404 no_encontrado`: las apps lo tratan como «no hay canales de eventos». Las cuentas se crean en
Dispatcharr.

## Organizador

Un hilo del servicio (`organizador.py`) que necesita la clave de API y su carpeta escribible
(`ORGANIZADOR_DIR`, `/var/onda/organizador`); `ORGANIZADOR=0` lo apaga del todo.

- Cada 15 s lee `/proxy/ts/status` y apunta por origen, en `estado.json` y sin nada de quién lo ve, el tiempo visto, el
  tiempo por debajo de tiempo real (`ffmpeg_speed < 1`, pasados los primeros 20 s) o en búfer, los cambios de origen que
  no pidió nadie desde `source`, los errores, los arranques de más de 10 s y la altura y fps medidos. Cuando el canal
  cambia de origen, el nuevo pasa a ser el primero (salvo la carta, un stream propio).
- Cada noche a `ORGANIZADOR_HORA` (UTC, 4): baja un 10 % lo medido, pone a cada origen un nivel (bueno por debajo de 1
  fallo por hora, malo desde 3, con histéresis y al menos 30 min vistos) y reordena cada canal: favorito, nivel, y entre
  los medidos por Dispatcharr, altura, H.264 antes que HEVC y 50 fps antes que 25, alternando proveedores a igualdad. Es
  estable: lo que empata no se mueve. Los caducados salen del canal si quedan otros.
- Rellena los iconos que faltan (el más repetido entre sus orígenes, si no el del EPG) y borra los que puso él y ya no
  usa nadie.
- Con `/etc/onda/organizador.toml` (`ORGANIZADOR_CONFIG`; ejemplo en `config/organizador.example.toml`): completa los
  canales cuyos orígenes salen todos de `grupos` con los de otros proveedores del mismo nombre normalizado, con
  `crear = true` crea los que faltan, y aplica las excepciones por canal. No vuelve a poner un origen que se quitó a
  mano, solo borra los canales que creó él cuando se quedan sin orígenes y no toca los automáticos de Dispatcharr ni los
  números de `ignorar`.

### Desde la app

`POST /onda/v1/organizador` `{username,password,device,action?,value?}`, solo para usuarios con `user_level` de admin
(10) en Dispatcharr; los demás reciben `403 solo_administradores`. Sin `action` da el estado:

```json
{"enabled": true, "reason": null, "running": false,
 "last": {"at": "2026-12-07T04:00:05Z", "manual": false, "failed": false, "reordered": 12, "icons": 3, "cleaned": 1},
 "next": "2026-12-08T04:00:00Z",
 "changes": [{"at": "2026-12-07T21:14:30Z", "channel": "Canal Uno", "source": "XX: UNO HD"}]}
```

Horas en UTC. `last` es la última pasada (`null` si aún no hubo): canales reordenados, iconos puestos y lo limpiado
(canales suyos sin orígenes e iconos suyos sin usar), o `failed`. `next`, la próxima noche (`null` si está apagado).
`changes`, los últimos 20 orígenes que subieron tras un fallo, el más nuevo primero.

- `{"action":"run"}` lanza ya la pasada de la noche en segundo plano y devuelve el estado con `running: true`. Si sale
  bien cuenta como la de hoy (UTC): antes de su hora, esa noche ya no se repite, y una segunda el mismo día no vuelve a
  rebajar lo medido. Mientras dura, un cambio por fallo no sube el origen: la pasada ya lo cuenta. `409 ocupado` si hay una en marcha; `409 recien_ordenado` si la última empezó hace menos de 15 min.
- `{"action":"enabled","value":false|true}` lo apaga o enciende (en `estado.json`, sobrevive a reinicios). Apagado
  sigue midiendo pero no escribe en Dispatcharr: ni la noche ni la subida tras un fallo. Sin noches tampoco se rebaja lo
  medido. «Ordenar ahora» funciona igual.

Sin organizador en el servidor contesta `200` con `enabled: false`, `reason` (`apagado_en_servidor` con `ORGANIZADOR=0`,
`sin_carpeta` si su carpeta no se puede escribir) y lo demás vacío; las acciones dan `409 organizador_apagado`. Sin clave
de API, `503 no_configurado` como los demás extras: sin ella no se sabe quién es admin. Un servidor sin esta ruta da 404:
las apps lo leen como «este servidor no lo tiene».

## Ampliarlo

Una capa propia puede añadir rutas sin tocar este repo: una imagen `FROM ghcr.io/jlopez994/onda-hogar:<versión>` con sus
módulos y un `CMD` que arranca `server.main(server.Extension(...))`. `Extension` trae `routes` (rutas POST de más bajo
`/onda/v1/`, que no pueden ser de las de aquí; tienen el retardo del 401 y la línea de log, pero las credenciales y el límite los
pone cada una, p. ej. con `_as_user`), `setup(server)` (su estado al arrancar) y `measured`
(ajustar las medidas de un origen antes de enseñarlas en `sources`). Sin capa, nada cambia: lo que no existe da 404.
