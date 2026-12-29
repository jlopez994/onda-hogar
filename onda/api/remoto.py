"""El mando del móvil: las teles anuncian su estado y esperan órdenes (mando.py guarda unas y otras)."""
import json

from onda.api import mando
from onda.comun.acceso import GoodCredentials, PasswordLimiter, RateLimiter, parse_request, url_credentials
from onda.comun.ajustes import Config


def remote(
    cfg: Config, limiter: PasswordLimiter, remote_limiter: RateLimiter, good: GoodCredentials, ip: str, raw: bytes,
    remote_: "mando.Remote", what: str,
) -> tuple[int, dict, str, str, str]:
    """Mando: la tele cuenta lo que tiene puesto y recoge órdenes (`tv`), el móvil lista teles (`tvs`) o manda una (`order`).

    Llama en bucle: las credenciales se comprueban una vez cada GOOD_CREDENTIALS_TTL, como las URL de reproducción."""
    parsed = parse_request(raw)
    username, device = (parsed[0], parsed[2]) if parsed else ("-", "-")
    # Por usuario además de por IP: detrás de un NAT todas las teles y móviles llegan con la misma.
    if not remote_limiter.allow(f"{ip}|{username}"):
        return 429, {"error": "demasiados_intentos"}, "rate_limited", username, device
    if parsed is None:
        return 400, {"error": "peticion_invalida"}, "bad_request", username, device
    denied = url_credentials(cfg, limiter, good, ip, parsed[0], parsed[1])
    if denied:
        return (*denied, username, device)
    data = json.loads(raw)
    try:
        if what == "tv":
            wait = cfg.remote_wait if data.get("wait") is True else 0.0
            orders = remote_.report(username, device, mando._text(data.get("name"), 60), data.get("kind"), mando.clean_state(data.get("state")), wait)
            return 200, {"orders": orders}, f"ok({len(orders)})", username, device
        if what == "tvs":
            tvs = remote_.tvs()
            return 200, {"teles": tvs}, f"ok({len(tvs)})", username, device
        target = data.get("tele")
        if not isinstance(target, str) or not target:
            raise mando.Invalid("tele")
        order = mando.clean_order(data)
        if not remote_.order(target, order):
            return 404, {"error": "tele_no_conectada"}, "tv_offline", username, device
        return 200, {"ok": True}, f"ok({order['action']})", username, device
    except mando.Invalid as e:
        return 400, {"error": "peticion_invalida"}, f"bad_request({e})", username, device
