"""La única puerta a Dispatcharr: su API de admin (con la clave) y su player_api.php (con la cuenta del usuario).

Todo fallo sale como UpstreamError; si Dispatcharr contestó, con su `status`. Nunca lleva la URL, que tiene la contraseña."""
import http.client
import json
import math
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from onda.comun.ajustes import Config


class UpstreamError(Exception):
    """Dispatcharr caído, con una respuesta rara o, si trae `status`, con ese código HTTP."""

    def __init__(self, what: str, status: int | None = None) -> None:
        super().__init__(what)
        self.status = status


def player_api(cfg: Config, params: dict, limit: int):
    """JSON de player_api.php. HTTPError tal cual (401/404 hablan de las credenciales); lo demás, UpstreamError."""
    req = urllib.request.Request(
        f"{cfg.dispatcharr_url}/player_api.php?{urllib.parse.urlencode(params)}", headers={"User-Agent": "onda-home"}
    )
    try:
        with urllib.request.urlopen(req, timeout=cfg.upstream_timeout) as resp:
            return json.loads(resp.read(limit))
    except urllib.error.HTTPError:
        raise
    except (OSError, ValueError, http.client.HTTPException) as e:
        # Solo la clase: el texto de la excepción podría arrastrar la URL, que lleva la contraseña.
        raise UpstreamError(type(e).__name__) from None


def check_credentials(cfg: Config, username: str, password: str) -> bool:
    """True/False según Dispatcharr; UpstreamError si no se puede saber."""
    try:
        body = player_api(cfg, {"username": username, "password": password}, 65536)
    except urllib.error.HTTPError as e:
        e.close()
        if e.code in (401, 404):
            return False
        raise UpstreamError(f"http {e.code}", e.code) from None
    info = body.get("user_info") if isinstance(body, dict) else None
    return isinstance(info, dict) and str(info.get("auth")) == "1"


def admin_call(cfg: Config, method: str, path: str, body: dict | None = None):
    """JSON de la API de Dispatcharr con la clave de admin; UpstreamError si falla."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"{cfg.dispatcharr_url}{path}",
        data=data,
        method=method,
        headers={"X-API-Key": cfg.api_key, "Content-Type": "application/json", "User-Agent": "onda-home"},
    )
    try:
        with urllib.request.urlopen(req, timeout=cfg.upstream_timeout) as resp:
            return json.loads(resp.read(4 * 1024 * 1024) or b"null")
    except urllib.error.HTTPError as e:
        e.close()
        raise UpstreamError(f"http {e.code} {path.split('?')[0]}", e.code) from None
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise UpstreamError(type(e).__name__) from None


def parallel(*calls: Callable[[], object]) -> list:
    """Resultados de `calls`, consultas a Dispatcharr que no dependen entre sí, a la vez y en su orden; si alguna falla,
    su excepción. Hilos propios de cada llamada: un pool compartido haría esperar a unas peticiones por otras."""
    with ThreadPoolExecutor(len(calls), thread_name_prefix="dispatcharr") as ex:
        futures = [ex.submit(c) for c in calls]
        return [f.result() for f in futures]


def users(cfg: Config, usernames: set[str]) -> dict[str, dict]:
    """username -> usuario de Dispatcharr de los que existan, en una sola pasada (sigue la paginación si la hay)."""
    found: dict[str, dict] = {}
    path = "/api/accounts/users/"
    for _ in range(50):
        page = admin_call(cfg, "GET", path)
        users = page if isinstance(page, list) else page.get("results") if isinstance(page, dict) else None
        if not isinstance(users, list):
            raise UpstreamError("usuarios inesperados")
        for u in users:
            # Sin id, «None» casaría con los clientes sin user_id.
            if isinstance(u, dict) and u.get("username") in usernames and u.get("id") is not None:
                found[str(u["username"])] = u
        nxt = page.get("next") if isinstance(page, dict) else None
        if len(found) == len(usernames) or not nxt:
            break
        path = urllib.parse.urlsplit(nxt)._replace(scheme="", netloc="").geturl()
    return found


def user_ids(cfg: Config, usernames: set[str]) -> dict[str, str]:
    return {name: str(u["id"]) for name, u in users(cfg, usernames).items()}


def user_id(cfg: Config, username: str) -> str:
    """Id de Dispatcharr del usuario."""
    uid = user_ids(cfg, {username}).get(username)
    if uid is None:
        # Ha pasado player_api, así que existe: no encontrarlo es una respuesta rara de Dispatcharr, no «nada que cortar».
        raise UpstreamError("usuario no encontrado")
    return uid


def num(value: object) -> float | None:
    """Dispatcharr da los números unas veces como número y otras como texto ('25.0'). NaN e infinito no son JSON."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return round(f, 2) if math.isfinite(f) else None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None  # sale como HTTPError: seguirla bajaría el .mkv entero


_NO_REDIRECT = urllib.request.build_opener(NoRedirect)


def admin_bytes(cfg: Config, path: str, limit: int = 64 * 2**20) -> bytes | None:
    """Lista o trozo HLS de una grabación con la clave de admin; None si ya no está (404, o redirige al .mkv)."""
    req = urllib.request.Request(f"{cfg.dispatcharr_url}{path}", headers={"X-API-Key": cfg.api_key, "User-Agent": "onda-home"})
    try:
        with _NO_REDIRECT.open(req, timeout=cfg.upstream_timeout) as resp:
            return resp.read(limit)
    except urllib.error.HTTPError as e:
        e.close()
        if e.code in (302, 404):
            return None
        raise UpstreamError(f"http {e.code} {path}", e.code) from None
    except (OSError, http.client.HTTPException) as e:
        raise UpstreamError(type(e).__name__) from None
