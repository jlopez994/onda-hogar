"""Las operaciones de las grabaciones: listar, programar, borrar, parar, conservar y reproducir (docs/api.md).

Su formato y su caché están en grabaciones.py; cuándo se borran solas, en reglas.py."""
import functools
import json
import logging
import re
import threading
import urllib.error
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from onda.comun.acceso import GoodCredentials, PasswordLimiter, RateLimiter, Rejected, as_user, asks_audios, ids_of, is_admin, parse_timeshift, printable, url_credentials
from onda.comun.ajustes import Config
from onda.comun.dispatcharr import UpstreamError, admin_bytes, admin_call, num, player_api
from onda.video import creadores, grabaciones, reglas, timeshift

log = logging.getLogger("onda-home")

PATH_RECORDING = "/onda/v1/recording/"
# El trozo de Dispatcharr (grabación en curso) o el del HLS rehecho de un .mkv.
REC_SEGMENT_RE = re.compile(r"seg_[0-9]{1,10}\.ts")
MAX_RECORDING = 6 * 3600
# Hasta cuándo se puede programar: la guía no llega mucho más lejos y así nadie llena el disco de futuras.
MAX_AHEAD = timedelta(days=7)
MAX_TITLE = 200
_RECORD_LOCK = threading.Lock()


def hls_list(cfg: Config, rid: int) -> bytes | None:
    """La lista HLS de Dispatcharr de una grabación con HLS, con los trozos relativos (seg_N.ts); None si ya no lo tiene."""
    data = admin_bytes(cfg, f"/api/channels/recordings/{rid}/hls/{timeshift.PLAYLIST}", 4 * 2**20)
    if data is None:
        return None
    # Dispatcharr reescribe los trozos como URL absolutas suyas: aquí van por este servicio.
    lines = [x if not x.strip() or x.startswith(b"#") else x.strip().split(b"?")[0].rsplit(b"/", 1)[-1] for x in data.splitlines()]
    return grabaciones.vod(b"\n".join(lines) + b"\n")


def _has_segments(cfg: Config, rid: int) -> bool:
    try:
        data = hls_list(cfg, rid)
    except UpstreamError:
        return False
    return data is not None and b"#EXTINF" in data


def _r(cfg: Config, rec: dict, channel_name: str | None, now: datetime, temp: Callable[[dict], bool]) -> dict | None:
    """R del contrato; si está grabando, playable cuando ya hay algún trozo. `temp`: si se borrará sola (reglas.Auto.temp)."""
    r = grabaciones.to_r(rec, channel_name, now)
    if r is None:
        return None
    # `temp`: se borrará sola; las apps ofrecen conservarla.
    r = {**r, "temp": temp(rec)}
    return {**r, "playable": _has_segments(cfg, r["id"])} if r["status"] == "recording" and r["playable"] else r


def _recordings(cfg: Config) -> list:
    recs = admin_call(cfg, "GET", "/api/channels/recordings/")
    if not isinstance(recs, list):
        raise UpstreamError("grabaciones inesperadas")
    return [x for x in recs if isinstance(x, dict)]


def recordings_list(cfg: Config, cache: "grabaciones.Cache", temp: Callable[[dict], bool]) -> list[dict]:
    chans = admin_call(cfg, "GET", "/api/channels/channels/summary/")
    if not isinstance(chans, list):
        raise UpstreamError("canales inesperados")
    names = {c.get("id"): c.get("name") for c in chans if isinstance(c, dict)}
    now = datetime.now(timezone.utc)
    recs = _recordings(cfg)
    out = [r for rec in recs if (r := _r(cfg, rec, names.get(rec.get("channel")), now, temp)) is not None]
    if recs:  # vacía puede ser Dispatcharr arrancando
        cache.keep({rec.get("id") for rec in recs})
    return grabaciones.ordered(out)


def _can_delete(creators: "creadores.Creators", user: str, rid: int, is_admin: Callable[[], bool]) -> bool:
    """La borra quien la programó o un admin de Dispatcharr (que solo se pregunta si hace falta)."""
    return creators.of(rid) == user or is_admin()


def _with_can_delete(cfg: Config, user: str, creators: "creadores.Creators", found: list[dict]) -> list[dict]:
    """`canDelete` en cada R."""
    @functools.cache
    def admin_() -> bool:
        try:
            return is_admin(cfg, user)
        except UpstreamError as e:  # sin saberlo, la lista sigue valiendo: solo sus grabaciones se pueden borrar
            log.warning("grabaciones: no se sabe si %s es admin (%s)", user, e)
            return False
    return [{**r, "canDelete": _can_delete(creators, user, r["id"], admin_)} for r in found]


def recordings(cfg: Config, limiter: PasswordLimiter, recordings_limiter: RateLimiter, ip: str, raw: bytes, cache: "grabaciones.Cache",
               auto: "reglas.Auto", creators: "creadores.Creators"):
    def act(c: Config, user: str) -> tuple[dict, str]:
        kept = auto.kept()
        found = _with_can_delete(c, user, creators, recordings_list(c, cache, lambda rec: auto.temp(rec, kept)))
        return {"recordings": found}, f"ok({len(found)})"
    return as_user(cfg, limiter, recordings_limiter, ip, raw, act)


def _parse_record(raw: bytes) -> tuple[int, datetime, datetime, str] | None:
    """(canal, inicio, fin, título) del cuerpo de record, o None."""
    (channel,) = ids_of(raw, "channel")
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if channel is None or not isinstance(data, dict) or not isinstance(data.get("title"), str):
        return None
    start, end = grabaciones.parse_time(data.get("start")), grabaciones.parse_time(data.get("end"))
    # El título acaba de nombre de carpeta en Dispatcharr y en el log: sin caracteres de control.
    title = printable(data["title"]).strip()
    if start is None or end is None or not 0 < len(title) <= MAX_TITLE:
        return None
    return channel, start, end, title


def _live_name(cfg: Config, username: str, password: str, channel: int) -> str | None:
    """Nombre del canal si está en la lista Xtream del usuario; None si no existe o no le toca."""
    try:
        streams = player_api(cfg, {"username": username, "password": password, "action": "get_live_streams"}, 16 * 2**20)
    except urllib.error.HTTPError as e:
        e.close()
        raise UpstreamError(f"http {e.code} get_live_streams", e.code) from None
    if not isinstance(streams, list):
        raise UpstreamError("canales xtream inesperados")
    return next((str(x.get("name") or "") for x in streams if isinstance(x, dict) and str(x.get("stream_id")) == str(channel)), None)


def record(cfg: Config, limiter: PasswordLimiter, record_limiter: RateLimiter, ip: str, raw: bytes, auto: "reglas.Auto",
           creators: "creadores.Creators"):
    """Programa (o empieza ya) la grabación de un programa; idempotente por canal y hora de inicio. Apunta quién la
    programó, con un tope de pendientes por usuario."""
    parsed = _parse_record(raw)

    def act(c: Config, user: str) -> tuple:
        if parsed is None:
            raise Rejected(400, "peticion_invalida")
        channel, start, end, title = parsed
        now = datetime.now(timezone.utc)
        if end <= start or end <= now or (end - start).total_seconds() > MAX_RECORDING:
            raise Rejected(400, "peticion_invalida")
        if start - now > MAX_AHEAD:
            raise Rejected(400, "demasiado_lejos", max_days=MAX_AHEAD.days)
        name = _live_name(c, user, json.loads(raw)["password"], channel)
        if name is None:
            raise Rejected(400, "peticion_invalida")
        # Dos «grabar» seguidos (doble pulsación, dos teles) no pueden crear dos grabaciones.
        # `temp` (la programa un aviso, no un «Grabar»): se borra sola al poco de acabar el evento.
        temp = {reglas.TEMP_MARK: True} if json.loads(raw).get("temp") is True else {}
        with _RECORD_LOCK:
            recs = _recordings(c)
            if recs:  # una lista vacía puede ser Dispatcharr arrancando: no borra a todos los creadores
                creators.keep(x.get("id") for x in recs)

            def scheduled(recs: list) -> dict | None:
                return next((x for x in recs if x.get("channel") == channel and grabaciones.program_times(x)[0] == start), None)
            same = scheduled(recs)
            if same is not None and not temp and reglas.temporary(same):
                # Un «Grabar» sobre lo que ya grababa un aviso es querer conservarlo: deja de ser temporal.
                auto.conserve(same["id"])
            if same is None:
                pending = sum(1 for x in recs if creators.of(x.get("id")) == user and grabaciones.status_of(x, now)[0] == "scheduled")
                if pending >= c.record_pending_max:
                    raise Rejected(409, "demasiadas_programadas", max=c.record_pending_max)
                window = {"start_time": grabaciones.iso(start), "end_time": grabaciones.iso(end)}
                # Con `program` Dispatcharr añade sus márgenes y el listado conserva las horas del programa.
                body = {"channel": channel, **window, "custom_properties": {"program": {"title": title, **window}, **temp}}
                try:
                    created = admin_call(c, "POST", "/api/channels/recordings/", body)
                except UpstreamError as e:
                    if e.status == 400:
                        raise Rejected(400, "peticion_invalida") from None
                    # Pudo crearla y perderse la respuesta: sin apuntarla, quien la programó no podría borrarla.
                    # Con su mismo título: otra de esa hora puede haberla puesto Dispatcharr, y no es suya.
                    created = scheduled([x for x in _recordings(c) if grabaciones.program_title(x) == title])
                    if created is None:
                        raise
                if isinstance(created, dict) and type(created.get("id")) is int:
                    creators.add(created["id"], user)
                else:
                    log.warning("grabaciones: Dispatcharr creó una sin id: no se apunta quién la programó")
        rec = same if same is not None else created
        kept = auto.kept()
        r = _r(c, rec, name, now, lambda x: auto.temp(x, kept)) if isinstance(rec, dict) else None
        if r is None:
            raise UpstreamError("grabación inesperada")
        (r,) = _with_can_delete(c, user, creators, [r])
        return ({"recording": r}, f"ok(ya_existia id={r['id']})") if same is not None else ({"recording": r}, f"ok(id={r['id']})", 201)
    status, payload, result, user, device = as_user(cfg, limiter, record_limiter, ip, raw, act)
    return status, payload, f"{result} canal={parsed[0] if parsed else '-'}", user, device


def record_delete(cfg: Config, limiter: PasswordLimiter, record_limiter: RateLimiter, ip: str, raw: bytes, cache: "grabaciones.Cache",
                  creators: "creadores.Creators"):
    """Borra registro y fichero; si está grabando, Dispatcharr la para antes. Solo quien la programó o un admin."""
    (rid,) = ids_of(raw, "id")

    def act(c: Config, user: str) -> tuple[dict, str]:
        if rid is None:
            raise Rejected(400, "peticion_invalida")
        if not _can_delete(creators, user, rid, lambda: is_admin(c, user)):
            raise Rejected(403, "sin_permiso")
        gone = False
        try:
            admin_call(c, "DELETE", f"/api/channels/recordings/{rid}/")
        except UpstreamError as e:
            if e.status != 404:
                raise
            gone = True
        cache.drop(rid)
        creators.drop(rid)
        if gone:
            raise Rejected(404, "no_existe")
        return {"deleted": True}, "ok"
    status, payload, result, user, device = as_user(cfg, limiter, record_limiter, ip, raw, act)
    return status, payload, f"{result} id={rid or '-'}", user, device


def record_stop(cfg: Config, limiter: PasswordLimiter, record_limiter: RateLimiter, ip: str, raw: bytes):
    """Para una grabación en curso y se queda con lo grabado (Dispatcharr lo pasa a .mkv)."""
    (rid,) = ids_of(raw, "id")

    def act(c: Config, user: str) -> tuple[dict, str]:
        if rid is None:
            raise Rejected(400, "peticion_invalida")
        try:
            rec = admin_call(c, "GET", f"/api/channels/recordings/{rid}/")
            # Una programada no se «para»: no hay nada que guardar y quedaría como fallida; para eso está delete.
            if not isinstance(rec, dict) or grabaciones.status_of(rec, datetime.now(timezone.utc))[0] != "recording":
                raise Rejected(409, "no_esta_grabando")
            admin_call(c, "POST", f"/api/channels/recordings/{rid}/stop/", {})
        except UpstreamError as e:
            if e.status == 404:
                raise Rejected(404, "no_existe") from None
            if e.status == 409:
                raise Rejected(409, "no_esta_grabando") from None
            raise
        return {"stopped": True}, "ok"
    status, payload, result, user, device = as_user(cfg, limiter, record_limiter, ip, raw, act)
    return status, payload, f"{result} id={rid or '-'}", user, device


def record_keep(cfg: Config, limiter: PasswordLimiter, record_limiter: RateLimiter, ip: str, raw: bytes, auto: "reglas.Auto"):
    """Conserva una grabación que se iba a borrar sola (reglas.Auto.temp). En cualquier estado."""
    (rid,) = ids_of(raw, "id")

    def act(c: Config, user: str) -> tuple[dict, str]:
        if rid is None:
            raise Rejected(400, "peticion_invalida")
        if not auto.conserve(rid):
            raise Rejected(404, "no_existe")
        return {"kept": True}, "ok"
    status, payload, result, user, device = as_user(cfg, limiter, record_limiter, ip, raw, act)
    return status, payload, f"{result} id={rid or '-'}", user, device


def recording_open(
    cfg: Config, limiter: PasswordLimiter, good: GoodCredentials, cache: "grabaciones.Cache", ip: str, parts: list[str], query: str,
) -> tuple[int, dict, str, str, str]:
    """Token para ver una grabación; un 302 lleva la lista en payload["location"]. Las terminadas se empiezan a trocear ya."""
    parsed = parse_timeshift(parts, query)
    if parsed is None:
        return 400, {"error": "peticion_invalida"}, "bad_request", "-", "-"
    username, password, _, rid = parsed
    if not cfg.api_key:
        return 503, {"error": "no_configurado"}, "no_api_key", username, "-"
    if (denied := url_credentials(cfg, limiter, good, ip, username, password)) is not None:
        return (*denied, username, "-")
    try:
        try:
            rec = admin_call(cfg, "GET", f"/api/channels/recordings/{rid}/")
        except UpstreamError as e:
            if e.status == 404:
                raise Rejected(404, "no_existe") from None
            raise
        r = _r(cfg, rec, None, datetime.now(timezone.utc), lambda x: False) if isinstance(rec, dict) else None  # aquí no importa si es temporal
        if r is None:
            raise UpstreamError("grabación inesperada")
        if not r["playable"]:
            raise Rejected(404, "no_existe")
        cp = rec.get("custom_properties") or {}
        if not cp.get("_hls_dir"):
            cache.prepare(rid, int(num(cp.get("bytes_written")) or 0))
    except UpstreamError as e:
        return 502, {"error": "dispatcharr_no_disponible"}, f"upstream_error({e})", username, "-"
    except Rejected as e:
        return e.status, {"error": e.error}, e.error, username, "-"
    except grabaciones.Full:
        return 503, {"error": "sin_sitio"}, "sin_sitio", username, "-"
    location = f"{PATH_RECORDING}s/{cache.open(rid)}/{timeshift.PLAYLIST}" + ("?audios=1" if asks_audios(query) else "")
    return 302, {"location": location}, f"ok(id={rid} {r['status']})", username, "-"
