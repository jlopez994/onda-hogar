"""«Tu servidor» en la app: entrar como admin, el organizador y su configuración."""
import json
import logging
from collections.abc import Callable

from onda.canales import clasificar, organizador
from onda.comun import admin
from onda.comun.acceso import PasswordLimiter, RateLimiter, Rejected, as_user, parse_request
from onda.comun.ajustes import Config
from onda.comun.dispatcharr import UpstreamError, admin_call, users

log = logging.getLogger("onda-home")


def _body(raw: bytes) -> dict:
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _as_admin(cfg: Config, limiter: PasswordLimiter, admin_limiter: RateLimiter | None, ip: str, raw: bytes, secure: bool,
              adm: "admin.Tokens | None", act: Callable[[Config, str, str, dict], tuple], login: bool = False):
    """Las rutas de administración: solo por https o desde casa, con el usuario y contraseña XC de un admin de
    Dispatcharr y, salvo al entrar, un permiso de admin/login de ese usuario y aparato. `act(cfg, usuario, aparato, cuerpo)`."""
    parsed, data = parse_request(raw), _body(raw)
    if not secure:
        username, device = (parsed[0], parsed[2]) if parsed else ("-", "-")
        return 403, {"error": "solo_en_casa"}, "not_secure", username, device

    def wrapped(c: Config, user: str) -> tuple:
        if adm is None:
            raise Rejected(503, "sin_carpeta")
        if not login and not adm.valid(data.get("token"), user, parsed[2]):
            raise Rejected(401, "sin_permiso")
        # En cada petición: quitarle el admin en Dispatcharr corta ya, sin esperar a que caduque el permiso.
        found = users(c, {user}).get(user)
        if found is None:
            raise UpstreamError("usuario no encontrado")
        if not admin.is_admin(found):
            raise Rejected(403, "solo_administradores")
        return act(c, user, parsed[2], data)
    return as_user(cfg, limiter, admin_limiter, ip, raw, wrapped)


def admin_login(cfg: Config, limiter: PasswordLimiter, admin_limiter: RateLimiter | None, ip: str, raw: bytes, secure: bool,
                adm: "admin.Tokens | None") -> tuple[int, dict, str, str, str]:
    """Un permiso temporal para este aparato. El `pin` de las apps de antes se ignora."""
    def act(c: Config, user: str, device: str, data: dict) -> tuple[dict, str]:
        return {"token": adm.issue(user, device), "expires_in": int(admin.TOKEN_TTL)}, "ok"
    return _as_admin(cfg, limiter, admin_limiter, ip, raw, secure, adm, act, login=True)


def admin_organizer(cfg: Config, limiter: PasswordLimiter, admin_limiter: RateLimiter | None, ip: str, raw: bytes, secure: bool,
                    adm: "admin.Tokens | None", org: "organizador.Organizer | None", off: str) -> tuple[int, dict, str, str, str]:
    """Estado del organizador y sus acciones: `run`, `enabled`, `preview`, `regroup`, `number_preview`, `number` y
    `number_undo` (docs/api.md)."""
    def act(c: Config, user: str, device: str, data: dict) -> tuple[dict, str]:
        action = data.get("action")
        if action not in (None, "run", "enabled", "preview", "regroup", "number_preview", "number", "number_undo") \
                or (action == "enabled" and type(data.get("value")) is not bool) \
                or (action in ("regroup", "number") and not isinstance(data.get("id"), str)):
            raise Rejected(400, "peticion_invalida")
        if org is None:
            if action is not None:
                raise Rejected(409, "organizador_apagado")
            return {"enabled": False, "reason": off, "running": False, "task": None, "preview": None, "numbering": None,
                    "undo": None, "last": None, "next": None, "changes": []}, f"off({off})"
        if action in ("run", "preview", "regroup", "number_preview", "number", "number_undo"):
            try:
                org.start(action, data.get("id"))
            except organizador.Busy:
                raise Rejected(409, "ocupado") from None
            except organizador.TooSoon:
                raise Rejected(409, "recien_ordenado") from None
            except organizador.Stale:
                raise Rejected(409, "vista_previa_caducada") from None
            except organizador.NothingToUndo:
                raise Rejected(409, "nada_que_deshacer") from None
        elif action == "enabled":
            try:
                org.set_enabled(data["value"])
            except OSError as e:
                log.error("organizador: no se pudo guardar el interruptor: %s", e)
                raise Rejected(500, "no_se_pudo_guardar") from None
        return org.summary(), "ok" if action is None else f"ok({action})"
    return _as_admin(cfg, limiter, admin_limiter, ip, raw, secure, adm, act)


def admin_config(cfg: Config, limiter: PasswordLimiter, admin_limiter: RateLimiter | None, ip: str, raw: bytes, secure: bool,
                 adm: "admin.Tokens | None") -> tuple[int, dict, str, str, str]:
    """Lee o guarda (`config`) la configuración del organizador, con los grupos de los proveedores para elegir."""
    def act(c: Config, user: str, device: str, data: dict) -> tuple[dict, str]:
        try:  # antes de guardar: un fallo aquí no puede dejar guardada una configuración que la app cree que no
            groups = organizador.provider_groups(lambda m, p, b=None: admin_call(c, m, p, b))
        except ValueError as e:
            raise UpstreamError(str(e)) from None
        if "config" in data:
            try:
                organizador.write_config(c.organizer_dir, data["config"])
            except ValueError as e:
                raise Rejected(400, "config_no_valida", detail=str(e)) from None
            except OSError as e:
                log.error("admin: no se pudo guardar la configuración: %s", e)
                raise Rejected(500, "no_se_pudo_guardar") from None
        try:
            conf, origin = organizador.read_config(c.organizer_dir, c.organizer_config)
            error = None
        except (OSError, ValueError) as e:  # la que manda no vale: la app la ve vacía y puede guardar otra
            conf, origin, error = clasificar.config_from({}), "rota", str(e)
        return {"config": conf, "origin": origin, "error": error, "groups": groups}, \
            "ok(guardada)" if "config" in data else f"ok({origin})"
    return _as_admin(cfg, limiter, admin_limiter, ip, raw, secure, adm, act)
