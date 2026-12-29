"""Los orígenes de un canal: cuáles hay, cambiar el que se ve y el favorito de cada canal (/sources, /source)."""
import json
import logging
import threading
import time
import unicodedata
import urllib.parse
from collections.abc import Callable

from onda.api.directo import watched_uuid
from onda.canales import origenes
from onda.comun.acceso import PasswordLimiter, RateLimiter, Rejected, as_user, ids_of
from onda.comun.ajustes import Config
from onda.comun.dispatcharr import UpstreamError, admin_call, num, parallel

log = logging.getLogger("onda-home")


def _has_room(account: dict) -> bool:
    """Algún perfil activo de la cuenta con conexiones libres (max_streams 0 = sin límite)."""
    return bool(account.get("is_active", True)) and any(
        isinstance(p, dict) and p.get("is_active", True)
        and (not (limit := num(p.get("max_streams"))) or (num(p.get("current_viewers")) or 0) < limit)
        for p in account.get("profiles") or []
    )


# Ajuste propio de Dispatcharr con el origen favorito de cada canal: va con los canales, y el organizador lo deja primero
# cada noche.
FAVORITES_KEY = "onda_favoritos"
_favorites_lock = threading.Lock()


def favorites_of(cfg: Config) -> tuple[dict | None, dict[int, int]]:
    """El ajuste de los favoritos y su contenido, {canal: origen}."""
    found = admin_call(cfg, "GET", "/api/core/settings/")
    if not isinstance(found, list):
        raise UpstreamError("ajustes inesperados")
    cur = next((x for x in found if isinstance(x, dict) and x.get("key") == FAVORITES_KEY), None)
    value = (cur or {}).get("value")
    chans = value.get("canales") if isinstance(value, dict) else None
    if not isinstance(chans, dict):
        return cur, {}
    return cur, {int(k): v for k, v in chans.items() if str(k).isdigit() and type(v) is int}


def _put_favorites(cfg: Config, cur: dict | None, favs: dict[int, int]) -> None:
    value = {"canales": {str(k): v for k, v in sorted(favs.items())}}
    if cur is None:
        admin_call(cfg, "POST", "/api/core/settings/", {"key": FAVORITES_KEY, "name": "Onda: origen favorito de cada canal", "value": value})
    else:
        admin_call(cfg, "PATCH", f"/api/core/settings/{cur['id']}/", {"value": value})


def channel_sources(cfg: Config, uuid: str, channel: int, favorite: int | None = None,
                    measured: Callable[[dict], dict] = lambda stats: stats) -> list[dict]:
    """Orígenes del canal en su orden de failover, sin la carta ni los caducados. Nunca la URL (lleva credenciales).
    `measured`: Extension.measured."""
    detail, streams, accounts = parallel(
        lambda: admin_call(cfg, "GET", f"/proxy/ts/status/{urllib.parse.quote(uuid, safe='')}"),
        lambda: admin_call(cfg, "GET", f"/api/channels/channels/{channel}/streams/"),
        lambda: admin_call(cfg, "GET", "/api/m3u/accounts/"),
    )
    if not (isinstance(detail, dict) and isinstance(streams, list) and isinstance(accounts, list)):
        raise UpstreamError("orígenes inesperados")
    streams = [x for x in streams if isinstance(x, dict)]
    by_id = {str(a.get("id")): a for a in accounts if isinstance(a, dict)}
    current = str(detail.get("stream_id"))
    # Cambiar dentro del proveedor que ya usa el canal reaprovecha su conexión: ese nunca está ocupado.
    in_use = next((str(x.get("m3u_account")) for x in streams if str(x.get("id")) == current), None)
    out = []
    for x in streams:
        # Un stream custom (una carta de «no disponible», por ejemplo) no es un origen de proveedor que elegir.
        if x.get("is_stale") or x.get("is_custom"):
            continue
        acc_id = str(x.get("m3u_account"))
        account = by_id.get(acc_id)
        stats = measured(x.get("stream_stats") if isinstance(x.get("stream_stats"), dict) else {})
        out.append({
            "id": x.get("id"),
            # Los nombres traen superíndices (ᴿᴬᵂ, ᴴᴰ) y espacios dobles.
            "name": " ".join(unicodedata.normalize("NFKC", str(x.get("name") or "")).split()),
            "provider": account.get("name") if account else None,
            "resolution": stats.get("resolution") or None,
            "fps": num(stats.get("source_fps")),
            "current": str(x.get("id")) == current,
            "busy": account is not None and acc_id != in_use and not _has_room(account),
            "favorite": str(x.get("id")) == str(favorite),
        })
    return out


def sources(
    cfg: Config, limiter: PasswordLimiter, sources_limiter: RateLimiter, ip: str, raw: bytes, tv_users: Callable[[], set[str]] = set,
    measured: Callable[[dict], dict] = lambda stats: stats,
) -> tuple[int, dict, str, str, str]:
    """Orígenes de un canal que ve el usuario o una tele del mando (de cualquier usuario: el móvil la maneja)."""
    (channel,) = ids_of(raw, "channel")

    def act(c: Config, user: str) -> tuple[dict, str]:
        if channel is None:
            raise Rejected(400, "peticion_invalida")
        def favorites() -> dict[int, int]:
            try:
                return favorites_of(c)[1]
            except UpstreamError as e:  # sin la marca, la lista sigue valiendo para cambiar de origen
                log.warning("sources: favoritos ilegibles (%s)", e)
                return {}
        uuid, favs = parallel(lambda: watched_uuid(c, user, channel, sorted(tv_users())), favorites)
        favorite = favs.get(channel)
        found = channel_sources(c, uuid, channel, favorite, measured)
        return {"channel": channel, "sources": found}, f"ok({len(found)})"
    status, payload, result, user, device = as_user(cfg, limiter, sources_limiter, ip, raw, act)
    return status, payload, f"{result} canal={channel or '-'}", user, device


def source(
    cfg: Config, limiter: PasswordLimiter, source_limiter: RateLimiter, ip: str, raw: bytes, tv_users: Callable[[], set[str]] = set,
    chosen: Callable[[str, int], None] = lambda uuid, sid: None, promote: Callable[[str, int], object] = lambda uuid, sid: None,
) -> tuple[int, dict, str, str, str]:
    """Cambia en caliente el origen del canal, para todos los que lo ven. `chosen`: Organizer.chosen."""
    channel, wanted = ids_of(raw, "channel", "source")
    deadline = time.monotonic() + cfg.request_deadline - 1

    def act(c: Config, user: str) -> tuple[dict, str]:
        if channel is None or wanted is None:
            raise Rejected(400, "peticion_invalida")
        uuid = watched_uuid(c, user, channel, sorted(tv_users()))
        pick = next((x for x in channel_sources(c, uuid, channel) if str(x["id"]) == str(wanted)), None)
        if pick is None:
            raise Rejected(409, "origen_no_valido")
        if pick["busy"]:
            raise Rejected(409, "ocupado")
        if pick["current"]:  # volver a pedirlo reconectaría el canal para nada
            return {"ok": True, "source": wanted}, "ok(ya_era_el_actual)"
        # Cambiar sin tiempo para contestar dejaría a la app sin saber si se hizo.
        if time.monotonic() + c.upstream_timeout > deadline:
            raise UpstreamError("sin tiempo")
        chosen(uuid, wanted)
        try:
            admin_call(c, "POST", f"/proxy/ts/change_stream/{urllib.parse.quote(uuid, safe='')}", {"stream_id": wanted})
        except UpstreamError as e:
            # Dispatcharr da 404 si al ir a cambiar ya no queda perfil libre: el hueco se ocupó tras mirarlo.
            if e.status == 404:
                raise Rejected(409, "ocupado") from None
            raise
        promote(uuid, wanted)
        return {"ok": True, "source": wanted}, "ok"
    status, payload, result, user, device = as_user(cfg, limiter, source_limiter, ip, raw, act)
    return status, payload, f"{result} canal={channel or '-'} origen={wanted or '-'}", user, device


def _flag(raw: bytes, key: str) -> bool | None:
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    value = data.get(key) if isinstance(data, dict) else None
    return value if type(value) is bool else None


def source_favorite(
    cfg: Config, limiter: PasswordLimiter, source_limiter: RateLimiter, ip: str, raw: bytes, tv_users: Callable[[], set[str]] = set,
) -> tuple[int, dict, str, str, str]:
    """Marca o quita el origen favorito del canal, para toda la casa; al marcarlo pasa a ser el primero de su orden."""
    channel, wanted = ids_of(raw, "channel", "source")
    mark = _flag(raw, "favorite")

    def act(c: Config, user: str) -> tuple[dict, str]:
        if channel is None or wanted is None or mark is None:
            raise Rejected(400, "peticion_invalida")
        watched_uuid(c, user, channel, sorted(tv_users()))
        streams = admin_call(c, "GET", f"/api/channels/channels/{channel}/streams/")
        if not isinstance(streams, list):
            raise UpstreamError("orígenes inesperados")
        if not any(isinstance(x, dict) and str(x.get("id")) == str(wanted) and not x.get("is_stale") and not x.get("is_custom")
                   for x in streams):
            raise Rejected(409, "origen_no_valido")
        with _favorites_lock:
            # Un ajuste ilegible falla antes de tocar el canal; si falla al guardarlo, el canal vuelve a su orden.
            cur, favs = favorites_of(c)
            if mark:
                new = {**favs, channel: wanted}
            else:  # quitar otro que no es el favorito no toca el que hay
                new = {k: v for k, v in favs.items() if not (k == channel and v == wanted)}
            first = order = None
            if mark:
                ch = admin_call(c, "GET", f"/api/channels/channels/{channel}/")
                order = ch.get("streams") if isinstance(ch, dict) else None
                if not isinstance(order, list) or any(type(x) is not int for x in order):
                    raise UpstreamError("canal inesperado")
                if (first := origenes.promoted(order, wanted)) is not None:
                    admin_call(c, "PATCH", f"/api/channels/channels/{channel}/", {"streams": first})
            if new != favs:
                try:
                    _put_favorites(c, cur, new)
                except UpstreamError:
                    if first is not None:
                        try:
                            admin_call(c, "PATCH", f"/api/channels/channels/{channel}/", {"streams": order})
                        except UpstreamError as e:
                            log.warning("source_favorite: canal %s sin su orden anterior (%s)", channel, e)
                    raise
        return {"ok": True, "source": wanted, "favorite": mark}, "ok"
    status, payload, result, user, device = as_user(cfg, limiter, source_limiter, ip, raw, act)
    return status, payload, f"{result} canal={channel or '-'} origen={wanted or '-'} favorito={mark}", user, device
