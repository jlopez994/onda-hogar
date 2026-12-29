"""Lo que ve ahora cada usuario (/now), soltar sus conexiones (/release) y abrir el diferido de un canal."""
import logging
import time
import urllib.parse
from collections.abc import Callable, Sequence

from onda.comun.acceso import GoodCredentials, PasswordLimiter, RateLimiter, Rejected, as_user, asks_audios, parse_timeshift, url_credentials
from onda.comun.ajustes import Config
from onda.comun.dispatcharr import UpstreamError, admin_call, num, parallel, user_id, user_ids
from onda.video import timeshift

log = logging.getLogger("onda-home")

PATH_TIMESHIFT = "/onda/v1/timeshift/"
# Un usuario ve uno o dos canales a la vez; más es raro y cada uno es otra consulta a Dispatcharr.
MAX_NOW_CHANNELS = 4


def release_hls(cfg: Config, username: str) -> int:
    """Corta las sesiones HLS del usuario y devuelve cuántas. Credenciales ya validadas.

    shortcut: corta todas las del usuario, no solo la de este móvil (el estado de Dispatcharr no expone el token
    de cada sesión). Con una cuenta por persona es lo mismo; si alguien emitiera a dos teles a la vez, se cortaría la otra.
    """
    uid = user_id(cfg, username)
    status = admin_call(cfg, "GET", "/proxy/ts/status")
    channels = status.get("channels") if isinstance(status, dict) else None
    if not isinstance(channels, list):
        raise UpstreamError("estado inesperado")
    released = 0
    for channel in channels:
        if not isinstance(channel, dict) or not channel.get("channel_id"):
            continue
        cid = urllib.parse.quote(str(channel["channel_id"]), safe="")
        for client in channel.get("clients") or []:
            if not (isinstance(client, dict) and str(client.get("user_id")) == uid and client.get("output_format") == "hls"):
                continue
            # Una sesión puede cerrarse sola entre leer el estado y cortarla: se sigue con las demás.
            try:
                admin_call(cfg, "POST", f"/proxy/ts/stop_client/{cid}", {"client_id": client.get("client_id")})
                released += 1
            except UpstreamError as e:
                log.warning("release user=%s stop_client falló: %s", username, e)
    return released


def still_held(status: object, agents: list[str]) -> bool:
    """¿Dispatcharr cuenta aún esos ffmpeg? El hueco del perfil se libera al parar el canal, un poco después de que el
    cliente deje de salir: un canal sin clientes también cuenta. Uno que sigue con otros no parará: no se espera."""
    channels = status.get("channels") if isinstance(status, dict) else None
    for ch in channels if isinstance(channels, list) else []:
        if not isinstance(ch, dict) or not ch.get("channel_id"):
            continue
        uas = [str(c.get("user_agent")) for c in ch.get("clients") or [] if isinstance(c, dict)]
        if not uas or any(ua in agents for ua in uas):
            return True
    return False


def wait_released(cfg: Config, agents: list[str], timeout: float = 2.0, poll: float = 0.1) -> None:
    """Hasta que Dispatcharr suelte los ffmpeg del diferido ya parados, como mucho `timeout` s; si falla, sigue."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            if not still_held(admin_call(cfg, "GET", "/proxy/ts/status"), agents):
                return
        except UpstreamError as e:
            log.warning("timeshift espera conexión: %s", e)
            return
        if time.monotonic() + poll > deadline:
            log.warning("timeshift espera conexión: Dispatcharr aún la cuenta tras %.1fs", timeout)
            return
        time.sleep(poll)


def my_channels(cfg: Config, username: str, others: Sequence[str] = ()) -> dict[str, list[str]]:
    """uuid -> formatos de salida de los canales donde el usuario (o alguno de `others`) tiene un cliente (también el
    ffmpeg del diferido). Un `others` que ya no exista en Dispatcharr no aporta canales."""
    ids, status = parallel(lambda: user_ids(cfg, {username, *others}), lambda: admin_call(cfg, "GET", "/proxy/ts/status"))
    if username not in ids:
        raise UpstreamError("usuario no encontrado")
    uids = {str(v) for v in ids.values()}
    own = str(ids[username])
    channels = status.get("channels") if isinstance(status, dict) else None
    if not isinstance(channels, list):
        raise UpstreamError("estado inesperado")
    mine, theirs = {}, {}
    for ch in channels:
        if not isinstance(ch, dict) or not ch.get("channel_id"):
            continue
        clients = [c for c in ch.get("clients") or [] if isinstance(c, dict) and str(c.get("user_id")) in uids]
        if clients:
            # Los del propio usuario primero: quien corta la lista (MAX_NOW_CHANNELS) no debe dejarlos fuera.
            into = mine if any(str(c.get("user_id")) == own for c in clients) else theirs
            into[str(ch["channel_id"])] = sorted({str(c.get("output_format")) for c in clients})
    return {**mine, **theirs}


# El stream que pone el plugin could_not_dispatch de Dispatcharr cuando ningún proveedor tiene conexión libre.
FALLBACK_STREAM = "Could Not Dispatch"


def now_info(cfg: Config, username: str, deadline: float | None = None, others: Sequence[str] = ()) -> list[dict]:
    """Canales que está viendo el usuario (o una tele del mando, `others`), con lo que sirve para depurar. Nunca la URL
    del origen (lleva credenciales).

    `deadline` (time.monotonic): antes de cada consulta por canal se mira si cabe otra; si no, se devuelve lo que haya
    en vez de dejar que el plazo de la petición corte el socket sin respuesta.
    """
    mine = my_channels(cfg, username, others)
    if not mine:
        return []
    found = admin_call(cfg, "POST", "/api/channels/channels/by-uuids/", {"uuids": list(mine)})
    by_uuid = {str(c.get("uuid")): c for c in (found if isinstance(found, list) else []) if isinstance(c, dict)}
    out = []
    for uuid, outputs in list(mine.items())[:MAX_NOW_CHANNELS]:
        if deadline is not None and time.monotonic() + cfg.upstream_timeout > deadline:
            log.warning("now user=%s sin tiempo para más canales", username)
            break
        try:
            d = admin_call(cfg, "GET", f"/proxy/ts/status/{urllib.parse.quote(uuid, safe='')}")
        except UpstreamError as e:  # el canal pudo pararse entre las dos lecturas
            log.warning("now user=%s estado de canal: %s", username, e)
            continue
        if not isinstance(d, dict):
            continue
        meta = by_uuid.get(uuid, {})
        # Como texto: Dispatcharr puede dar el id como número en un sitio y como texto en otro.
        streams = [str(x) for x in meta.get("streams")] if isinstance(meta.get("streams"), list) else []
        sid = str(d.get("stream_id"))
        profile = str(d.get("m3u_profile_name") or "")
        out.append({
            "channel": meta.get("id"),
            "name": d.get("channel_name") or meta.get("name"),
            "provider": profile.removesuffix(" Default") or None,
            "source": d.get("stream_name"),
            "fallback": d.get("stream_name") == FALLBACK_STREAM,
            "source_index": streams.index(sid) + 1 if sid in streams else None,
            "source_count": len(streams) or None,
            "resolution": d.get("resolution"),
            "video_codec": d.get("video_codec"),
            # 0 fps reales (imagen congelada) es justo lo que hay que ver: solo se cae al nominal si falta el real.
            "fps": fps if (fps := num(d.get("actual_fps"))) is not None else num(d.get("source_fps")),
            "audio_codec": d.get("audio_codec"),
            "audio_channels": d.get("audio_channels"),
            "bitrate_kbps": num(d.get("avg_bitrate_kbps")),
            "ffmpeg_speed": num(d.get("ffmpeg_speed")),
            "uptime_s": num(d.get("uptime")),
            "state": d.get("state"),
            "outputs": outputs,
        })
    return out


def watched_uuid(cfg: Config, username: str, channel: int, others: Sequence[str] = ()) -> str:
    """uuid del canal si el usuario (o alguno de `others`) lo está viendo ahora; si no, Rejected 404."""
    mine = my_channels(cfg, username, others)
    found = admin_call(cfg, "POST", "/api/channels/channels/by-uuids/", {"uuids": list(mine)}) if mine else []
    if not isinstance(found, list):
        raise UpstreamError("canales inesperados")
    for c in found:
        if isinstance(c, dict) and str(c.get("id")) == str(channel) and str(c.get("uuid")) in mine:
            return str(c["uuid"])
    raise Rejected(404, "no_lo_estas_viendo")


def now(
    cfg: Config, limiter: PasswordLimiter, side_limiter: RateLimiter | None, ip: str, raw: bytes, tv_users: Callable[[], set[str]] = set,
) -> tuple[int, dict, str, str, str]:
    deadline = time.monotonic() + cfg.request_deadline - 1

    def act(c: Config, user: str) -> tuple[dict, str]:
        # Con las teles del mando de otro usuario: el mando enseña su señal, como deja cambiarles el origen.
        chans = now_info(c, user, deadline, sorted(tv_users()))
        return {"channels": chans}, f"ok({len(chans)})"
    return as_user(cfg, limiter, side_limiter, ip, raw, act)


def release(cfg: Config, limiter: PasswordLimiter, release_limiter: RateLimiter, ip: str, raw: bytes) -> tuple[int, dict, str, str, str]:
    """Un fallo de contraseña cuenta en el límite de contraseñas: release no abre otra vía para adivinarla."""
    def act(c: Config, user: str) -> tuple[dict, str]:
        n = release_hls(c, user)
        return {"released": n}, f"ok({n})"
    return as_user(cfg, limiter, release_limiter, ip, raw, act)


def timeshift_open(
    cfg: Config, limiter: PasswordLimiter, good: GoodCredentials, sessions: "timeshift.Sessions", ip: str, parts: list[str], query: str,
) -> tuple[int, dict, str, str, str]:
    """Abre o reutiliza la sesión de diferido; un 302 lleva la lista en payload["location"]."""
    parsed = parse_timeshift(parts, query)
    if parsed is None:
        return 400, {"error": "peticion_invalida"}, "bad_request", "-", "-"
    username, password, device, stream_id = parsed
    if (denied := url_credentials(cfg, limiter, good, ip, username, password)) is not None:
        return (*denied, username, device)
    try:
        token, new = sessions.open(username, password, device, stream_id)
    except timeshift.Full:
        return 503, {"error": "sin_sitio"}, "sin_sitio", username, device
    except timeshift.Superseded:
        return 409, {"error": "otro_canal"}, "otro_canal", username, device
    location = f"{PATH_TIMESHIFT}s/{token}/{timeshift.PLAYLIST}" + ("?audios=1" if asks_audios(query) else "")
    return 302, {"location": location}, "ok(nueva)" if new else "ok(reutilizada)", username, device
