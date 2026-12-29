# API de Onda Hogar (`/onda/v1/`)

Lo que llaman las apps de Onda (Android, LG, Apple) a un servidor Onda Hogar. Todo va por el mismo puerto que
Dispatcharr: el proxy (`Caddyfile`) manda `/onda/v1/*` a este servicio y lo demás a Dispatcharr.

## Cómo se autentica

- Cada petición lleva el usuario y la contraseña **Xtream** de un usuario de Dispatcharr (Users → «API & XC»), en el
  cuerpo JSON (`username`, `password`, y `device`, un id corto del aparato que sale en el log) o en la ruta de las
  URL de reproducción. Este servicio los valida contra `player_api.php` de Dispatcharr y no guarda nada.
- Los extras (diferido, grabaciones, origen, release) necesitan `DISPATCHARR_API_KEY`: sin ella responden
  `503 {"error":"no_configurado"}` (salvo `report` y el mando).
- Las URL de reproducción repiten las credenciales en cada refresco: una vez aceptadas se recuerdan 5 min para
  esa IP (solo su hash).
- Límite por IP (una IPv6 cuenta por su `/64`): 5 intentos de contraseña por minuto (`RATE_MAX`). Cada cuenta
  admite además 10 por minuto entre todas las IP (`RATE_USER_MAX`), sin contar aquellas desde las que ya entró. Cada
  ruta tiene además su cupo. Pasarse da `429 {"error":"demasiados_intentos"}` con `Retry-After`. En `now`, `report` y las de
  administración (y en `cortes`) el cupo se mira antes de leer el cuerpo.
- Como mucho 16 peticiones a la vez por IP (`MAX_CONNECTIONS_PER_IP`) y 64 en total (`MAX_CONNECTIONS`); pasarse da
  `429 {"error":"demasiadas_conexiones"}` con `Retry-After: 5`. Cada petición tiene 15 s en total (`REQUEST_DEADLINE`,
  más la espera del diferido o del mando) y el proxy corta los cuerpos de más de 512 KB.

### La IP del cliente

Los límites y la regla «desde casa» de la administración usan la IP del cliente que pone el proxy del `Caddyfile`: el
último salto de `X-Forwarded-For` (los anteriores los escribiría el cliente y no valen). Caddy manda ahí `{client_ip}`:
la dirección desde la que le llega la conexión o, si esa es de un proxy de `trusted_proxies`, la que ese proxy diga. Así
que:

- Sin nada delante de Caddy (lo normal), es la IP real del aparato.
- Con otro proxy o túnel delante (Nginx Proxy Manager, Traefik, un túnel de Cloudflare…), Caddy ve la de ese proxy,
  que es de casa: todo internet parecería «casa» y cabría en un mismo límite. Pon su dirección en `trusted_proxies` del
  `Caddyfile`, con `trusted_proxies_strict` (hay un ejemplo comentado), y que ese proxy no acepte http desde internet.
- Con Docker Desktop (Mac, Windows) todas las conexiones llegan desde la pasarela de Docker y no hay IP real que
  recuperar: para abrirlo a internet, usa Docker en Linux.
- No publiques el puerto de este servicio (8080) sin Caddy: entonces el cliente podría inventarse la IP.

Este servicio no puede distinguir por sí solo un proxy mal puesto de una casa con todo en red privada, así que no avisa:
revísalo al montar el acceso desde fuera.

## Errores

Siempre `{"error": "<código>"}`:

| Status | Código | Cuándo |
|---|---|---|
| 400 | `peticion_invalida`, `config_no_valida`, `demasiado_lejos` | cuerpo o parámetros que no valen; grabación a más de 7 días |
| 401 | `credenciales_invalidas`, `sin_permiso` | usuario o contraseña mala; permiso de administración que no vale |
| 403 | `solo_en_casa`, `solo_administradores`, `sin_permiso` | administración por http desde fuera de casa; administración con un usuario que no es admin de Dispatcharr; borrar una grabación de otro |
| 404 | `no_existe`, `no_lo_estas_viendo`, `tele_no_conectada`, `no_encontrado` | según la ruta |
| 409 | `ocupado`, `origen_no_valido`, `no_esta_grabando`, `demasiadas_programadas`, `otro_canal`, `organizador_apagado`, `recien_ordenado`, `vista_previa_caducada`, `nada_que_deshacer` | según la ruta |
| 429 | `demasiados_intentos`, `demasiadas_conexiones` | límite de intentos; demasiadas peticiones a la vez desde una IP |
| 500 | `no_se_pudo_guardar` | no se pudo escribir en la carpeta de estado |
| 502 | `dispatcharr_no_disponible` | Dispatcharr caído o con una respuesta rara |
| 503 | `no_configurado`, `sin_sitio`, `sin_carpeta` | sin clave de API; sin plazas o disco para el diferido; carpeta de estado sin escribir |

## Rutas

### Estado

`GET /onda/v1/health` → `200 {"status":"ok","hogar":1,"version":"<versión>"}`. Sin credenciales. La app lo usa para
reconocer un servidor Onda Hogar (onda-web, `docs/hogar.md`).

### Lo que se está viendo

- `POST /onda/v1/release` `{username,password,device}` → `200 {"released": n}`. Corta las sesiones HLS del usuario
  (emisión a la tele): al cambiar de canal emitiendo, la anterior ocuparía una conexión del proveedor unos segundos más.
  Corta todas las del usuario, no solo la de este aparato.
- `POST /onda/v1/now` `{username,password,device}` → `200 {"channels":[…]}`. Información técnica de lo que ve el
  usuario y las teles del mando (de cualquier usuario, como `sources`), para la pantalla de depuración y la señal de
  la tele en el mando: `channel`, `name`, `provider`, `source`, `source_index`, `source_count`,
  `resolution`, `video_codec`, `fps`, `audio_codec`, `audio_channels`, `bitrate_kbps`, `ffmpeg_speed`, `uptime_s`,
  `state`, `outputs`, `fallback`. `fallback`: lo que se ve es la carta del plugin `could_not_dispatch` («Canal no
  disponible»), porque ningún proveedor de ese canal tenía conexión libre. Nunca la URL del origen.
- `POST /onda/v1/sources` `+ {channel}` → `200 {"channel","sources":[{id,name,provider,resolution,fps,current,busy,favorite}]}`,
  o `404 no_lo_estas_viendo`. Los orígenes del canal, en su orden de failover.
- `POST /onda/v1/source` `+ {channel,source}` → `200 {"ok":true,"source"}`, `409 ocupado` u `409 origen_no_valido`.
  Cambia el origen del canal **para todos los que lo ven**, y el elegido pasa a ser el primero del canal: si este se
  para y se reabre, Dispatcharr arranca por él.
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
  La primera vez espera a que acabe la tanda que el proveedor manda de golpe al abrir (hasta 2 s). `HOLD-BACK` dice a
  cuántos segundos del final empezar: AVPlayer lo sigue solo; un reproductor que no (webOS), debe colocarse él.
  Lo que el proveedor repite al reconectar no sale en la lista: en su sitio hay una discontinuidad.
- Con `&audios=1` al abrir, los audios por separado (abajo).
- `DELETE /onda/v1/timeshift/s/{token}`: cierra la sesión. Si no, caduca a los 5 min sin peticiones.
- El disco total del diferido tiene un tope (`TIMESHIFT_MAX_GB`, 4 GiB): al pasarlo se cierra la sesión que más ocupa.

### Ventana reducida (mosaico en teles que van justas)

- `GET /onda/v1/reducido/{usuario}/{contraseña}/{stream_id}.ts`: el directo del canal recodificado a 540p, 25 fps y sin
  audio, mientras el cliente lo lea. Para la ventana pequeña del mosaico en aparatos que solo la pueden decodificar por
  software. `503 sin_sitio` si ya hay `REDUCED_MAX` (2) a la vez: cada una es un ffmpeg recodificando, en torno a un
  núcleo. Ocupa una conexión del proveedor, como ver el canal.

### Grabaciones

Son las del DVR de Dispatcharr y son de toda la casa: cualquier usuario ve, programa, reproduce, para y conserva
todas. Borrar, solo quien la programó desde Onda o un admin de Dispatcharr (`user_level` 10 o más). Dispatcharr no
guarda quién la programa: Onda Hogar lo apunta en `grabaciones.json` de su carpeta de estado (`ORGANIZADOR_DIR`); lo
programado desde Dispatcharr, o antes de que existiera, solo lo borra un admin.

Cada grabación (R): `{id, channel, channel_name, title, start, end, status, playable, temp, canDelete}`. `status` es
`scheduled`, `recording`, `completed` o `failed`; `playable`, si ya se puede ver; `temp`, si se borrará sola (y la app
ofrece conservarla); `canDelete`, si quien pregunta la puede borrar. Un servidor anterior no manda `canDelete`: las
apps lo toman como `true`.

- `POST /onda/v1/recordings` `{username,password,device}` → `200 {"recordings":[R…]}`: grabando primero, luego las
  programadas (la más próxima antes) y luego el resto (la más nueva antes).
- `POST /onda/v1/record` `+ {channel,start,end,title,temp?}` → `201 {"recording":R}`, o `200` si ya existía una de ese
  canal y esa hora de inicio. `start`/`end` en ISO 8601, como mucho 6 h y empezando en los próximos 7 días (si no,
  `400 {"error":"demasiado_lejos","max_days":7}`); `channel` es el `stream_id` de la lista Xtream del usuario. Cada
  usuario tiene como mucho 20 programadas sin empezar (`RECORD_PENDING_MAX`); con más,
  `409 {"error":"demasiadas_programadas","max":20}`. `temp: true` la marca como de un aviso: se borra sola unas horas
  después de acabar (`RULES_KEEP_HOURS`, 3).
- `POST /onda/v1/record/delete` `+ {id}` → `200 {"deleted":true}`, `403 sin_permiso` (no la programó él ni es admin)
  o `404 no_existe`. Si está grabando, la para antes. A quien no es admin, un id que no es suyo da 403 exista o no.
- `POST /onda/v1/record/stop` `+ {id}` → `200 {"stopped":true}`, `404 no_existe` o `409 no_esta_grabando`. Para una en
  curso y se queda con lo grabado.
- `POST /onda/v1/record/keep` `+ {id}` → `200 {"kept":true}` o `404 no_existe`. Ya no se borra sola.
- `GET /onda/v1/recording/{usuario}/{contraseña}/{id}.m3u8` → `302` a `s/{token}/index.m3u8`; luego
  `…/s/{token}/index.m3u8`, `…/seg_{n}.ts` (grabando) o `…/{n}.ts` (terminada). Siempre HLS: una terminada se trocea
  otra vez en una caché local (`GRABACIONES_MAX_GB`, 14 GiB) que suelta lo que lleva más sin verse. Con `?audios=1` al
  abrir, los audios por separado (abajo).

Con `RECORDINGS_KEEP_DAYS` (apagado por defecto), también lo grabado a mano se borra esos días después de acabar, salvo
lo que se haya conservado.

### Elegir el audio en el diferido y las grabaciones

Los trozos llevan todos los audios del canal mezclados, y un reproductor solo saca uno. Con `audios=1` en la URL que abre
el diferido o la grabación, el `302` va a `s/{token}/index.m3u8?audios=1` y, si hay más de un audio, ahí contesta una lista
maestra: cada audio en un `EXT-X-MEDIA TYPE=AUDIO`, con su `NAME` y su `LANGUAGE` (si el canal lo dice), y el primero con
`DEFAULT=YES`. Con un solo audio contesta la lista de siempre. Lo que contesta la primera vez vale para toda la sesión.

- La maestra usa `index.m3u8?audio=0` (el vídeo con el primer audio) e `index.m3u8?audio=N` (solo ese audio), que son la
  lista de siempre con `?audio=N` en cada trozo: mismos trozos, mismos tiempos y misma ventana. Un trozo que no traiga ese
  audio (el canal cambió de origen) va con el primero.
- El servidor separa el audio al servir cada trozo (`onda/video/pistas.py`): no recodifica, no guarda nada más en disco ni
  abre otra conexión al proveedor.
- Es opcional porque una app puede leer `index.m3u8` ella misma para saber cuánto hay guardado: sin `audios=1` ni
  `audio=N`, la lista y los trozos no cambian. Quien lea la duración lo hace de esa lista, no de la maestra.
- Un servidor anterior ignora `audios=1` y da la lista de siempre. Una app que reconstruya la URL del `302` tiene que
  conservar el `?audios=1`.
- Solo audios: los subtítulos DVB y el teletexto no caben en HLS sin convertirlos.

### Mando a distancia

El móvil maneja una tele con Onda abierta, sea cual sea el usuario de cada uno. Todo en memoria.

- `POST /onda/v1/mando/tele` `{username,password,device,name?,kind,state,wait?}` → `200 {"orders":[…]}`. La tele cuenta
  lo que tiene puesto y se lleva las órdenes pendientes; con `wait: true` espera hasta 10 s a que llegue alguna.
  `kind`: `lg`, `androidtv` o `appletv` (la Apple TV ignora `volume`). `state`: `{channel, name, title, paused, behind_s, direct,
  stats, mosaic}`. `mosaic`, con varios canales a la vez: `{windows, focus, layout}` (`windows` 2-3, `focus` la ventana con
  foco desde 0, `layout` `pip` o `split`); sin mosaico o si no vale, `null`. Con mosaico, `channel`, `name`, `title` y `stats`
  son los de la ventana con foco, y `tune`, `zap`, `reload` y `source` van a ella. `stats` es obligatorio (con `via`): lo que mide su reproductor, como en su pantalla Señal, `{via, resolution, fps, dropped,
  buffer_s, kbps, video, audio}`. `via`: `ts`, `diferido` o `grabacion`; `resolution` como `1920x1080`; `dropped`, imágenes
  perdidas; `buffer_s`, segundos recibidos por delante; `kbps`, lo que baja; `video`/`audio`, los códecs. Una cifra que la
  tele aún no sabe, o que no vale, va a `null`. Sin `stats` o sin `via`, `400 peticion_invalida`.
- `POST /onda/v1/mando/teles` `{username,password,device}` → `200 {"teles":[{device,name,kind,state,seen_s}]}`: las
  teles que han llamado en los últimos 30 s.
- `POST /onda/v1/mando/orden` `+ {tele, action, …}` → `200 {"ok":true}` o `404 tele_no_conectada`. `action`: `tune` y
  `source` (con `channel`), `zap`, `volume` y `focus` (con `delta`, de -10 a 10), `seek` (con `seconds`, de -3600 a 3600),
  `toggle`, `play`, `pause`, `live`, `stop`, `reload`, `direct`, `timeshift` y `layout`. `focus` pasa el foco del mosaico a
  la ventana siguiente (o anterior, con `delta` negativo) y `layout` cambia entre una entera con otra flotando y mitad y
  mitad; sin mosaico, la tele las ignora. Una orden que la tele no recoge en 15 s
  se descarta.

### Informe de la app

`POST /onda/v1/report` `+ {version?, summary?, crash?, log?}` → `200 {"ref":"<id>"}`. Lo deja en el log del servicio,
una línea por línea y sin contraseñas, para buscarlo por `ref`. No necesita la clave de API.

### La caja negra: por qué se cortó un canal

`POST /onda/v1/cortes` `{username,password,device,name?,kind?,version?,cuts:[…]}` → `200 {"accepted":n}`. La app manda
los cortes cuando ya han pasado, de 1 a 10 por petición (como mucho 20 peticiones por minuto e IP, `CORTES_MAX`, y 20
cortes cada 10 min por aparato; lo que sobra no se apunta y no cuenta en `accepted`). `kind`: `android`, `androidtv`,
`ios`, `appletv` o `lg`. Cada corte:

| Campo | |
|---|---|
| `channel` | el `stream_id` de la lista Xtream |
| `ago_s` | hace cuántos segundos empezó (hasta 86400); no una hora, que el reloj de una tele puede ir mal |
| `duration_s` | cuánto duró, o cuánto llevaba al rendirse |
| `type` | `carga` (se quedó cargando), `congelado` (la imagen quieta sin cargar) o `fallo` (el reproductor falló) |
| `end` | `solo` (siguió sin hacer nada), `reabierto` (la app volvió a pedir el canal), `diferido` (siguió por la lista de detrás), `rendido` (acabó en un mensaje) o `abandonado` (el usuario cambió, paró o recargó) |
| `via` | `ts`, `diferido` o `grabacion`, como en el mando |
| `failure` | lo primero que dijo el reproductor: `red`, `ocupado`, `flujo` (llega roto), `decodificador`, `rechazado`, `cerrado` (el servidor cerró la conexión sin más) u `otro` |
| `buffer_s` | los segundos que tenía guardados al pararse |

Solo `channel`, `ago_s` y `duration_s` son obligatorios: un valor que el servidor no conoce queda sin decir, y un corte
sin ellos se salta (`400` si no vale ninguno). Un servidor sin esta ruta da `404`, y sin clave de API `503
no_configurado`: la app deja de mandarlos hasta que vuelva a arrancar.

A los 45 s cada corte es una línea del log del servicio, en logfmt y con `-` en lo que no se sabe:

```
corte culpable=proveedor motivo=origen_caido inicio=2026-01-15T21:04:10Z dur=14 canal=7 numero=11 origen=20 proveedor=uno tipo=carga fin=reabierto via=ts fallo=- bufer=0.1 otros=0 usuario=ana aparato=android-1 nombre=Salón app=androidtv version=1.2.3
```

`canal` es su id en Dispatcharr y `numero` el que se ve en la lista; `origen`, el id del stream que se veía. No lleva el
nombre del canal ni el del origen (en un canal de eventos son el título del programa), ni URL, contraseñas o IP. `otros`,
cuántos aparatos más se cortaron a la vez.

El culpable sale de cruzar el corte con los eventos de Dispatcharr (`/api/core/system-events/`), el estado del canal y los
cortes de los demás aparatos (`onda/canales/culpable.py`); no abre ninguna conexión al proveedor:

| `culpable` | `motivo` |
|---|---|
| `proveedor` | `origen_caido` (Dispatcharr reconectó, falló o cambió de origen), `origen_lento` (por debajo de tiempo real), `flujo_roto_para_varios` |
| `red` | `conexion_perdida` y `sin_datos_con_el_origen_bien` (entre el servidor y ese aparato), `varios_proveedores_a_la_vez` (la salida a internet del servidor) |
| `dispatcharr` | `reinicio`, `no_contesta` |
| `app` | `congelado_con_datos`, `decodificador` |
| `cambio_manual` | `cambio_de_origen_pedido`: alguien cambió el origen, y el canal se reconecta para todos |
| `sin_determinar` | `varios_aparatos_a_la_vez`, `origen_falla_al_reabrir`, `canal_ya_cerrado`, `conexion_cerrada` (el servidor colgó sin apuntar por qué), `sin_eventos` (Dispatcharr solo guarda los últimos: `max_system_events`, 100 por defecto), `sin_pistas` (corto y sin nada apuntado) |

Para saber por qué se cortó anoche:

- Con Docker: `docker compose logs --since 24h onda-home | grep 'corte culpable='`
- Con Loki: `{container="onda-home"} |= "corte culpable=" | logfmt`, y para contarlos
  `sum by (culpable, motivo) (count_over_time({container="onda-home"} |= "corte culpable=" | logfmt [24h]))`

En memoria solo queda la última hora, para casar los de varios aparatos. Lo demás dura lo que dure el log: con los
`docker-compose` de aquí, 3 ficheros de 10 MB.

### Lo que no hay

`/onda/v1/eventos` da `404 no_encontrado`: las apps lo tratan como «no hay canales de eventos». Las cuentas se crean en
Dispatcharr.

## Organizador

Un hilo del servicio (`onda/canales/organizador.py`) que necesita la clave de API y su carpeta escribible
(`ORGANIZADOR_DIR`, `/var/onda/organizador`); `ORGANIZADOR=0` lo apaga del todo.

- Cada 15 s lee `/proxy/ts/status` y apunta por origen, en `estado.json` y sin nada de quién lo ve, el tiempo visto, el
  tiempo por debajo de tiempo real (`ffmpeg_speed < 1`, pasados los primeros 20 s) o en búfer, los cambios de origen que
  no pidió nadie desde `source`, los errores, los arranques de más de 10 s y la altura y fps medidos. Cuando el canal
  cambia de origen, el nuevo pasa a ser el primero (salvo la carta, un stream propio).
- Cada noche a `ORGANIZADOR_HORA` (UTC, 4; si a esa hora estaba apagado, al volver ese mismo día, salvo recién instalado): baja un 10 % lo medido, pone a cada origen un nivel (bueno por debajo de 1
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

Lo que manda es la configuración guardada desde la app (`organizador.json` en la carpeta de estado); sin ella,
`organizador.toml`, que queda como valor inicial. Se lee en cada pasada.

## Administración desde la app

En el móvil y la tableta, Ajustes → «Tu servidor» maneja el organizador y su configuración. Solo pueden los usuarios
**admin de Dispatcharr** (`user_level` 10 o más): las rutas lo miran en cada petición, así que quitarle el admin en
Dispatcharr le corta al momento, y los demás reciben `403 solo_administradores`. Lo que cambian vale para todos los
usuarios del servidor: los canales de Dispatcharr son comunes.

- **Dónde vale.** Solo por https o desde una dirección de casa o VPN (IPv4 privadas, `100.64.0.0/10`, `fc00::/7`, el
  propio equipo), la misma regla que los extras por http (onda-web `docs/hogar.md`); si no, `403 solo_en_casa`. La
  dirección y el esquema son los que ve el proxy del `Caddyfile` (`X-Forwarded-For`, `X-Forwarded-Proto`), que escucha
  por http: con https delante (otro proxy o un túnel en tu red), este servicio ve la dirección de ese proxy, de casa,
  así que ese proxy no debe aceptar http desde internet.
- Todas las rutas llevan las credenciales Xtream de siempre y necesitan la clave de API (`503 no_configurado`) y la
  carpeta de estado escribible (`503 sin_carpeta`). Un servidor sin ellas da 404: las apps lo leen como «este servidor
  no lo tiene».

### Entrar

`POST /onda/v1/admin/login` `{username,password,device}` → `200 {"token":"…","expires_in":43200}`. El permiso vale 12 h,
solo para ese usuario y ese `device`; se guarda en memoria (solo su hash), así que un reinicio lo anula. Un `pin` o
`new_pin` de las apps de antes se ignora; un servidor de antes contesta `400 peticion_invalida` a un login sin `pin`, y
la app pide actualizarlo.

Las demás llevan además `token`; sin uno válido de ese usuario y aparato, `401 sin_permiso`.

### Organizador

`POST /onda/v1/admin/organizador` `+ {token, action?, value?, id?}`. Sin `action` da el estado (ejemplo común con los
tests de las apps):

```json
{"enabled": true, "reason": null, "running": false, "task": null,
 "preview": {"id": "9f1c2b7a40d3e815", "at": "2026-12-07T21:30:00Z", "failed": false, "sources": 5, "channels": 2,
             "create": [{"name": "Canal Dos", "number": 1001, "sources": 2}], "delete": ["Canal Viejo"],
             "manual": [{"channel": "Canal Uno", "source": "YY: UNO"}]},
 "numbering": {"id": "4b2e9d0c71a5f366", "at": "2026-12-07T21:31:00Z", "failed": false, "template": "Movistar Plus+",
               "date": "2026-12-07", "matched": 56,
               "moves": [{"channel": "M+ Vamos", "from": 50, "to": 11, "dial": true},
                         {"channel": "M+ Ellas V", "from": 66, "to": 67, "dial": false}]},
 "undo": {"at": "2026-12-06T20:00:00Z", "template": "Movistar Plus+", "channels": 2, "failed": false},
 "last": {"at": "2026-12-07T04:00:05Z", "manual": false, "failed": false, "reordered": 12, "icons": 3, "cleaned": 1},
 "next": "2026-12-08T04:00:00Z",
 "changes": [{"at": "2026-12-07T21:14:30Z", "channel": "Canal Uno", "source": "XX: UNO HD"}]}
```

Horas en UTC. `task` es lo que está haciendo (`night`, `run`, `preview`, `regroup`, `number_preview`, `number`,
`number_undo` o `null`; `running` si hay algo).
`last` es la última pasada (`null` si aún no hubo): canales reordenados, iconos puestos y lo limpiado (canales suyos
sin orígenes e iconos suyos sin usar), o `failed`. `next`, la próxima noche (`null` si está apagado; en el pasado si toca ya). `changes`, los
últimos 20 orígenes que subieron tras un fallo, el más nuevo primero. `preview`, la última vista previa de reagrupar
(abajo), o `null`.

- `{"action":"run"}` lanza ya la pasada de la noche en segundo plano y devuelve el estado con `running: true`. Si sale
  bien cuenta como la de hoy (UTC): antes de su hora, esa noche ya no se repite, y una segunda el mismo día no vuelve a
  rebajar lo medido. Mientras dura, un cambio por fallo no sube el origen: la pasada ya lo cuenta. `409 ocupado` si hay
  una en marcha; `409 recien_ordenado` si la última empezó hace menos de 15 min.
- `{"action":"enabled","value":false|true}` apaga o enciende la pasada de cada noche (en `estado.json`, sobrevive a
  reinicios). Apagado sigue midiendo pero no escribe en Dispatcharr: ni la noche ni la subida tras un fallo. Sin noches
  tampoco se rebaja lo medido. «Ordenar ahora» y reagrupar funcionan igual.
- **Reagrupar**, en dos pasos. `{"action":"preview"}` calcula en segundo plano, sin escribir nada, lo que haría
  reagrupar con la configuración que manda; queda en `preview` del estado: `sources`, orígenes que se juntarían, y
  `channels`, en cuántos canales; `create`, los canales que crearía; `delete`, los suyos que borraría por quedarse sin
  orígenes; y `manual`, lo hecho a mano que desharía. `failed: true` si no se pudo. Después
  `{"action":"regroup","id":"<preview.id>"}` lo aplica con una pasada entera en segundo plano (sin el límite de 15 min).
  `409 vista_previa_caducada` sin una vista previa con ese id de hace menos de 10 min. Si al aplicar el plan ya no es el
  de la vista previa (cambió la lista o la configuración), no hace nada y deja la nueva en `preview` con otro `id`: la
  app la enseña otra vez.
- **Numerar como Movistar Plus+**, también en dos pasos. `{"action":"number_preview"}` calcula, sin escribir nada, qué
  números cambiarían para dejar los canales con el dial de Movistar Plus+ (`onda/canales/plantilla_movistar.py`, que saca
  `tools/movistar.py` de su web; `date` es de cuándo). Queda en `numbering` del estado: `matched`, cuántos canales tienen
  dial, y `moves`, cada canal que cambia de número (`from` → `to`). Con `dial: true` va a su dial; con `false` es uno que
  ocupaba un dial que se queda otro, y sube al primer número libre por encima del suyo. Un canal casa por su nombre
  normalizado, con los alias de la plantilla o con un «1» de más; si dos casan con el mismo dial, ninguno va. El dial 9
  es la autonómica: va la única que haya. Nunca toca los canales automáticos, los de `ignorar` ni los que fija un
  `[[canal]]` con `numero`, ni usa sus números. Sin nada que mover, confirmarla no escribe nada.
  Después `{"action":"number","id":"<numbering.id>"}` lo aplica en segundo plano, con las mismas reglas de caducidad y de
  plan cambiado que reagrupar (`409 vista_previa_caducada`).
- Antes de numerar guarda los números de antes; `undo` dice de cuándo y cuántos canales (`null` si no hay nada que
  deshacer). `{"action":"number_undo"}` los devuelve, salvo los canales que ya no son los mismos o que ya no están en el
  número que les puso (los cambiados después se quedan); si falla, `undo.failed` y se puede reintentar.
  `409 nada_que_deshacer` si no hay ninguna numeración guardada.

De noche lo hecho a mano manda: nunca repone un origen que se quitó a mano de un canal ni cambia el nombre, el número o
el grupo de un canal tuyo. Reagrupar, confirmado, sí devuelve a sus canales los orígenes quitados a mano (eso es
`manual`), y ya no cuentan como quitados. Nunca toca el origen favorito (`onda_favoritos`), que sigue el primero, ni el
nombre, el número o el grupo de los canales (salvo lo que diga la configuración, como cada noche).

Sin organizador en el servidor el estado es `enabled: false`, `reason` (`apagado_en_servidor` con `ORGANIZADOR=0`,
`sin_carpeta` si su carpeta no se puede escribir) y lo demás vacío; las acciones dan `409 organizador_apagado`.

### Configuración

`POST /onda/v1/admin/config` `+ {token, config?}` → `200 {"config":{…},"origin":"app|fichero|ninguna|rota","error":null,
"groups":["…"]}`. `groups` son los grupos de Dispatcharr con streams de algún proveedor, para elegir. `origin` dice qué
configuración manda; `rota` (con el motivo en `error`) si la que manda no vale, y entonces `config` va vacía. Con
`config` la valida y la guarda en `organizador.json` de la carpeta de estado, que desde entonces manda sobre
`organizador.toml`; `400 {"error":"config_no_valida","detail":"<qué está mal>"}` si no vale, y no se guarda nada.

Formato, el mismo que el TOML (`config/organizador.example.toml`) en JSON, siempre completo al leerlo:

```json
{"grupos_lista": ["ES| GENERALISTAS"], "grupos": null, "excluir": "PPV|ADULT", "crear": false, "primer_numero": 1000,
 "ignorar": ["1100-1199"],
 "canal": [{"nombre": "La 1", "coincide": "LA1|LA1HD", "numero": 1, "grupo": "Generalistas", "epg": "La1.es",
            "icono": "https://example.com/la1.png"}]}
```

`grupos_lista`, los grupos del proveedor por su nombre exacto (sin distinguir mayúsculas), lo que se elige en la app;
`grupos`, además, los que casen con esa regex; `excluir`, regex de grupos que nunca entran. `ignorar`, números o
rangos que no se tocan. `canal`, las excepciones por nombre exacto; `coincide` es una regex sobre el nombre normalizado.
Textos de hasta 200 caracteres, regex de hasta 500, listas de hasta 500; `icono`, solo `http(s)://`; una clave que no
existe no vale.

## Ampliarlo

Una capa propia puede añadir rutas sin tocar este repo: una imagen `FROM ghcr.io/jlopez994/onda-hogar:<versión>` con sus
módulos y un `CMD` que arranca `server.main(server.Extension(...))`. `Extension` trae `routes` (rutas POST de más bajo
`/onda/v1/`, que no pueden ser de las de aquí; tienen el retardo del 401 y la línea de log, pero las credenciales y el límite los
pone cada una, p. ej. con `onda.comun.acceso.as_user`), `setup(server)` (su estado al arrancar) y `measured`
(ajustar las medidas de un origen antes de enseñarlas en `sources`). Sin capa, nada cambia: lo que no existe da 404.

Los módulos están en el paquete `onda`: `api/` (un tema de la API cada uno), `canales/` (organizador, numeración y
orígenes), `video/` (diferido, grabaciones, sus audios y ventana reducida) y `comun/` (ajustes, credenciales y Dispatcharr). Hasta la
1.9 estaban sueltos en `/app`: una capa que hacía `import reglas` pasa a `from onda.video import reglas`.
