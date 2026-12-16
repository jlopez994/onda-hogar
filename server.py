#!/usr/bin/env python3
"""Onda Hogar: la API /onda/v1/ de las apps de Onda junto a un Dispatcharr. Rutas y respuestas: docs/api.md.

Solo stdlib. Valida contra player_api.php de Dispatcharr (xc_get_user): usuario inexistente -> 404,
contraseña mala o sin xc_password -> 401, bien -> 200 con user_info.auth == 1.

ponytail: la IP del límite es el último salto de X-Forwarded-For, el que pone el proxy de delante; publicar el puerto
de este servicio sin el proxy deja que el cliente la invente.
"""
import hashlib
from datetime import datetime, timedelta, timezone
import http.client
import ipaddress
import math
import json
import logging
import os
import re
import secrets
import socket
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import MappingProxyType

import admin
import clasificar
import creadores
import grabaciones
import mando
import organizador
import reglas
import reducido
import timeshift

PATH_HEALTH = "/onda/v1/health"
PATH_RELEASE = "/onda/v1/release"
PATH_NOW = "/onda/v1/now"
PATH_REPORT = "/onda/v1/report"
PATH_SOURCES = "/onda/v1/sources"
PATH_SOURCE = "/onda/v1/source"
PATH_SOURCE_FAVORITE = "/onda/v1/source/favorite"
PATH_TIMESHIFT = "/onda/v1/timeshift/"
PATH_REDUCED = "/onda/v1/reducido/"
REDUCED_RE = re.compile(r"([0-9]{1,10})\.ts")
PATH_RECORDINGS = "/onda/v1/recordings"
PATH_RECORD = "/onda/v1/record"
PATH_RECORD_DELETE = "/onda/v1/record/delete"
PATH_RECORD_STOP = "/onda/v1/record/stop"
PATH_RECORD_KEEP = "/onda/v1/record/keep"
PATH_RECORDING = "/onda/v1/recording/"
PATH_REMOTE_TV = "/onda/v1/mando/tele"
PATH_REMOTE_TVS = "/onda/v1/mando/teles"
PATH_REMOTE_ORDER = "/onda/v1/mando/orden"
PATH_ADMIN_LOGIN = "/onda/v1/admin/login"
PATH_ADMIN_ORGANIZER = "/onda/v1/admin/organizador"
PATH_ADMIN_CONFIG = "/onda/v1/admin/config"
REMOTE_PATHS = {PATH_REMOTE_TV: "tv", PATH_REMOTE_TVS: "tvs", PATH_REMOTE_ORDER: "order"}
OWN_PATHS = frozenset((PATH_HEALTH, PATH_RELEASE, PATH_NOW, PATH_REPORT, PATH_SOURCES, PATH_SOURCE, PATH_SOURCE_FAVORITE,
                       PATH_RECORDINGS, PATH_RECORD, PATH_RECORD_DELETE, PATH_RECORD_STOP, PATH_RECORD_KEEP, PATH_ADMIN_LOGIN,
                       PATH_ADMIN_ORGANIZER, PATH_ADMIN_CONFIG, *REMOTE_PATHS))
ADMIN_PATHS = frozenset((PATH_ADMIN_LOGIN, PATH_ADMIN_ORGANIZER, PATH_ADMIN_CONFIG))
# La configuración del organizador con sus excepciones no cabe en MAX_BODY (la de casa son ~3 KB en TOML).
MAX_CONFIG_BODY = 32768
# El trozo de Dispatcharr (grabación en curso) o el del HLS rehecho de un .mkv.
REC_SEGMENT_RE = re.compile(r"seg_[0-9]{1,10}\.ts")
MAX_RECORDING = 6 * 3600
# Hasta cuándo se puede programar: la guía no llega mucho más lejos y así nadie llena el disco de futuras.
MAX_AHEAD = timedelta(days=7)
MAX_TITLE = 200
STREAM_RE = re.compile(r"([0-9]{1,10})\.m3u8")
# El reproductor puede repedir la URL con credenciales en cada refresco de la lista (cada ~2 s).
GOOD_CREDENTIALS_TTL = 300.0
# La app de la tele corre en file://: sin esto su fetch no puede leer las respuestas ni mandar JSON o DELETE.
CORS = (("Access-Control-Allow-Origin", "*"),)
PREFLIGHT = (("Access-Control-Allow-Methods", "GET, POST, DELETE"), ("Access-Control-Allow-Headers", "Content-Type"))
# Un usuario ve uno o dos canales a la vez; más es raro y cada uno es otra consulta a Dispatcharr.
MAX_NOW_CHANNELS = 4
# Va en rutas (diferido, grabaciones) y en el log: sin '/' ni punto inicial.
USER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,149}")
MAX_BODY = 4096
# Un informe lleva los últimos 15 min del log de la app: en un móvil reproduciendo, ~100 KB y ~700 líneas.
MAX_REPORT_BODY = 262144
MAX_REPORT_LINES = 3000
MAX_REPORT_LINE = 2000
MAX_PASSWORD = 256

log = logging.getLogger("onda-home")


@dataclass(frozen=True)
class Config:
    dispatcharr_url: str = "http://dispatcharr:9191"
    # La pone la imagen al construirse; las apps la enseñan en Ajustes.
    version: str = "dev"
    port: int = 8080
    rate_max: int = 5
    rate_window: float = 60.0
    # Los fallos de credenciales tardan al menos esto: iguala usuario inexistente y contraseña mala.
    fail_delay: float = 1.0
    upstream_timeout: float = 5.0
    # Clave de API de un admin de Dispatcharr: la sesión HLS es de quien la abrió y solo un admin puede cortar la de otro.
    api_key: str = ""
    # release se llama en cada cambio de canal emitiendo: límite propio y holgado (los fallos cuentan en el de contraseñas).
    release_max: int = 60
    # now (pantalla de depuración) con su propio contador: si gastara el de release, los cortes al zapear fallarían.
    now_max: int = 60
    report_max: int = 6
    # sources con su cupo, no el de now: la pantalla de depuración consulta now cada pocos segundos.
    sources_max: int = 60
    # Cambiar de origen reconecta el canal para todos los que lo ven: pocos por minuto.
    source_max: int = 10
    # Plazo total de una petición y conexiones simultáneas: el timeout de socket es por lectura y un goteo lo alarga sin fin.
    request_deadline: float = 15.0
    max_connections: int = 64
    # Las de una sola IP (o /64): una casa con varias teles y móviles no llega; un abuso no se lo queda todo.
    max_connections_per_ip: int = 16
    # Diferido: una subcarpeta por sesión, y cada sesión es una conexión al proveedor.
    timeshift_dir: str = "/var/onda/timeshift"
    timeshift_max_sessions: int = 4
    ffmpeg: str = "ffmpeg"
    # Como la app: salir y volver antes de 5 min sigue donde estaba; mientras, la sesión ocupa una conexión del proveedor.
    timeshift_idle: float = 300.0
    # Sin sitio, una sesión que lleva esto sin peticiones (app cerrada a la fuerza, sin red) cede su plaza.
    timeshift_evict_after: float = 45.0
    timeshift_wait: float = 15.0
    timeshift_start_timeout: float = 20.0
    timeshift_restart_delay: float = 2.0
    # Tope de disco del diferido: al pasarlo se cierra la sesión que más ocupa.
    timeshift_max_bytes: int = 4 * 2**30
    # Ventanas pequeñas recodificadas a la vez (reducido.py): cada una es un núcleo de CPU más o menos.
    reduced_max: int = 2
    # Sin leer: el reproductor de la ventana pausada deja de pedir con unos segundos guardados; más que eso, se fue.
    reduced_write_timeout: float = 60.0
    recordings_max: int = 60
    record_max: int = 20
    # Programadas pendientes de empezar por usuario.
    record_pending_max: int = 20
    # Caché del HLS rehecho de las grabaciones terminadas: una de 2 h en 1080p son ~5 GB.
    grabaciones_dir: str = "/var/onda/grabaciones"
    grabaciones_max_bytes: int = 14 * 2**30
    # Cada cuánto se borra lo temporal caducado (reglas.py).
    rules_every: float = 600.0
    # Lo grabado con un aviso se borra solo estas horas después de acabar su evento.
    rules_keep_hours: float = 3.0
    # Lo grabado a mano se borra estos días después de acabar; 0 = nunca.
    recordings_keep_days: float = 0.0
    # La tele llama en bucle (espera de remote_wait s) y además en cada cambio; el móvil lista cada pocos segundos.
    remote_max: int = 240
    remote_wait: float = 10.0
    # Organizador (organizador.py): sin su carpeta escribible no arranca. La hora es UTC.
    organizer: bool = True
    organizer_dir: str = "/var/onda/organizador"
    organizer_config: str = "/etc/onda/organizador.toml"
    organizer_hour: int = 4
    # La app lo consulta al abrir «Servidor» y cada pocos segundos mientras ordena.
    organizer_max: int = 30

    @classmethod
    def from_env(cls) -> "Config":
        env = os.environ
        url = env.get("DISPATCHARR_URL", cls.dispatcharr_url)
        # urllib también abre file:// y otros esquemas: solo http(s) hacia Dispatcharr.
        if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            raise SystemExit(f"DISPATCHARR_URL tiene que empezar por http:// o https:// (es {url!r})")
        return cls(
            dispatcharr_url=url.rstrip("/"),
            version=env.get("ONDA_VERSION") or cls.version,
            port=_int(env, "PORT", cls.port),
            rate_max=_int(env, "RATE_MAX", cls.rate_max),
            rate_window=_float(env, "RATE_WINDOW", cls.rate_window),
            fail_delay=_float(env, "FAIL_DELAY", cls.fail_delay),
            upstream_timeout=_float(env, "UPSTREAM_TIMEOUT", cls.upstream_timeout),
            api_key=env.get("DISPATCHARR_API_KEY", cls.api_key),
            release_max=_int(env, "RELEASE_MAX", cls.release_max),
            now_max=_int(env, "NOW_MAX", cls.now_max),
            report_max=_int(env, "REPORT_MAX", cls.report_max),
            sources_max=_int(env, "SOURCES_MAX", cls.sources_max),
            source_max=_int(env, "SOURCE_MAX", cls.source_max),
            request_deadline=_float(env, "REQUEST_DEADLINE", cls.request_deadline),
            max_connections=_int(env, "MAX_CONNECTIONS", cls.max_connections),
            max_connections_per_ip=_int(env, "MAX_CONNECTIONS_PER_IP", cls.max_connections_per_ip),
            timeshift_dir=env.get("TIMESHIFT_DIR", cls.timeshift_dir),
            timeshift_max_sessions=_int(env, "TIMESHIFT_MAX_SESSIONS", cls.timeshift_max_sessions),
            timeshift_idle=_float(env, "TIMESHIFT_IDLE", cls.timeshift_idle),
            recordings_max=_int(env, "RECORDINGS_MAX", cls.recordings_max),
            record_max=_int(env, "RECORD_MAX", cls.record_max),
            record_pending_max=_int(env, "RECORD_PENDING_MAX", cls.record_pending_max),
            grabaciones_dir=env.get("GRABACIONES_DIR", cls.grabaciones_dir),
            timeshift_max_bytes=_gib(env, "TIMESHIFT_MAX_GB", cls.timeshift_max_bytes),
            reduced_max=_int(env, "REDUCED_MAX", cls.reduced_max),
            grabaciones_max_bytes=_gib(env, "GRABACIONES_MAX_GB", cls.grabaciones_max_bytes),
            rules_every=_float(env, "RULES_EVERY", cls.rules_every),
            rules_keep_hours=_float(env, "RULES_KEEP_HOURS", cls.rules_keep_hours),
            recordings_keep_days=_nonneg(env, "RECORDINGS_KEEP_DAYS", cls.recordings_keep_days),
            remote_max=_int(env, "REMOTE_MAX", cls.remote_max),
            remote_wait=_float(env, "REMOTE_WAIT", cls.remote_wait),
            organizer=env.get("ORGANIZADOR", "1").strip().lower() not in ("0", "no", "false", "off"),
            organizer_dir=env.get("ORGANIZADOR_DIR", cls.organizer_dir),
            organizer_config=env.get("ORGANIZADOR_CONFIG", cls.organizer_config),
            organizer_hour=_hour(env, "ORGANIZADOR_HORA", cls.organizer_hour),
        )


def _int(env, name: str, default: int) -> int:
    try:
        return int(env.get(name, default))
    except ValueError:
        raise SystemExit(f"{name} tiene que ser un número entero (es {env.get(name)!r})") from None


def _float(env, name: str, default: float) -> float:
    try:
        return float(env.get(name, default))
    except ValueError:
        raise SystemExit(f"{name} tiene que ser un número (es {env.get(name)!r})") from None


def _nonneg(env, name: str, default: float) -> float:
    value = _float(env, name, default)
    if not value >= 0:  # también NaN
        raise SystemExit(f"{name} no puede ser negativo (es {env.get(name)!r})")
    return value


def _hour(env, name: str, default: int) -> int:
    value = env.get(name, str(default)).strip()
    if not (value.isdigit() and int(value) < 24):
        raise SystemExit(f"{name} tiene que ser una hora de 0 a 23 (es {value!r})")
    return int(value)


def _gib(env, name: str, default: int) -> int:
    """Un tope de disco en GiB (admite decimales); sin la variable, `default` en bytes."""
    if name not in env:
        return default
    value = _nonneg(env, name, 0)
    if value <= 0:
        raise SystemExit(f"{name} tiene que ser mayor que 0")
    return int(value * 2**30)


class UpstreamError(Exception):
    """No se pudo saber si las credenciales son buenas (Dispatcharr caído o respuesta rara)."""


class Rejected(Exception):
    """Negativa de un endpoint con el usuario ya validado: sale como {"error": error, **extra} con ese status."""

    def __init__(self, status: int, error: str, **extra: object) -> None:
        super().__init__(error)
        self.status, self.error, self.extra = status, error, extra


def rate_key(key: str) -> str:
    """Clave de los límites: una IPv6 cuenta por su /64, que es lo que suele tener una sola casa o un solo atacante.
    También vale con `ip|algo`."""
    head, sep, rest = key.partition("|")
    try:
        addr = ipaddress.ip_address(head)
    except ValueError:
        return key
    if addr.version == 6 and addr.ipv4_mapped is None:
        head = str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return head + sep + rest


class RateLimiter:
    """Ventana deslizante por clave (rate_key), en memoria: se pierde al reiniciar."""

    def __init__(self, maximum: int, window: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._max, self._window, self._clock = maximum, window, clock
        self._hits: dict[str, deque[float]] = {}
        self._swept = clock()
        self._lock = threading.Lock()

    def undo(self, key: str) -> None:
        """Devuelve el último intento apuntado con allow (release solo cuenta los fallos)."""
        key = rate_key(key)
        with self._lock:
            hits = self._hits.get(key)
            if hits:
                hits.pop()

    def allow(self, key: str) -> bool:
        key = rate_key(key)
        now = self._clock()
        cutoff = now - self._window
        with self._lock:
            # Como mucho una limpieza por ventana: con muchas claves vivas, rehacer el dict en cada llamada sería O(n).
            if len(self._hits) > 1024 and now - self._swept >= self._window:
                self._hits = {k: q for k, q in self._hits.items() if q and q[-1] > cutoff}
                self._swept = now
            hits = self._hits.setdefault(key, deque())
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= self._max:
                return False
            hits.append(now)
            return True


class GoodCredentials:
    """Credenciales que ya aceptó Dispatcharr, durante `ttl` s. Guarda un hash, no la contraseña."""

    def __init__(self, ttl: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl, self._clock = ttl, clock
        self._until: dict[tuple[str, bytes], float] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(username: str, password: str) -> tuple[str, bytes]:
        return username, hashlib.sha256(password.encode()).digest()

    def ok(self, username: str, password: str) -> bool:
        with self._lock:
            return self._until.get(self._key(username, password), 0.0) > self._clock()

    def add(self, username: str, password: str) -> None:
        now = self._clock()
        with self._lock:
            if len(self._until) > 1024:
                self._until = {k: t for k, t in self._until.items() if t > now}
            self._until[self._key(username, password)] = now + self._ttl


def _player_api(cfg: Config, params: dict, limit: int):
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
        body = _player_api(cfg, {"username": username, "password": password}, 65536)
    except urllib.error.HTTPError as e:
        e.close()
        if e.code in (401, 404):
            return False
        raise UpstreamError(f"http {e.code}") from None
    info = body.get("user_info") if isinstance(body, dict) else None
    return isinstance(info, dict) and str(info.get("auth")) == "1"


def _admin(cfg: Config, method: str, path: str, body: dict | None = None):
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
        raise UpstreamError(f"http {e.code} {path.split('?')[0]}") from None
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise UpstreamError(type(e).__name__) from None


def _parallel(*calls: Callable[[], object]) -> list:
    """Resultados de `calls`, consultas a Dispatcharr que no dependen entre sí, a la vez y en su orden; si alguna falla,
    su excepción. Hilos propios de cada llamada: un pool compartido haría esperar a unas peticiones por otras."""
    with ThreadPoolExecutor(len(calls), thread_name_prefix="dispatcharr") as ex:
        futures = [ex.submit(c) for c in calls]
        return [f.result() for f in futures]


def _users(cfg: Config, usernames: set[str]) -> dict[str, dict]:
    """username -> usuario de Dispatcharr de los que existan, en una sola pasada (sigue la paginación si la hay)."""
    found: dict[str, dict] = {}
    path = "/api/accounts/users/"
    for _ in range(50):
        page = _admin(cfg, "GET", path)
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


def _user_ids(cfg: Config, usernames: set[str]) -> dict[str, str]:
    return {name: str(u["id"]) for name, u in _users(cfg, usernames).items()}


def _user_id(cfg: Config, username: str) -> str:
    """Id de Dispatcharr del usuario."""
    uid = _user_ids(cfg, {username}).get(username)
    if uid is None:
        # Ha pasado player_api, así que existe: no encontrarlo es una respuesta rara de Dispatcharr, no «nada que cortar».
        raise UpstreamError("usuario no encontrado")
    return uid


def release_hls(cfg: Config, username: str) -> int:
    """Corta las sesiones HLS del usuario y devuelve cuántas. Credenciales ya validadas.

    shortcut: corta todas las del usuario, no solo la de este móvil (el estado de Dispatcharr no expone el token
    de cada sesión). Con una cuenta por persona es lo mismo; si alguien emitiera a dos teles a la vez, se cortaría la otra.
    """
    uid = _user_id(cfg, username)
    status = _admin(cfg, "GET", "/proxy/ts/status")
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
                _admin(cfg, "POST", f"/proxy/ts/stop_client/{cid}", {"client_id": client.get("client_id")})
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
            if not still_held(_admin(cfg, "GET", "/proxy/ts/status"), agents):
                return
        except UpstreamError as e:
            log.warning("timeshift espera conexión: %s", e)
            return
        if time.monotonic() + poll > deadline:
            log.warning("timeshift espera conexión: Dispatcharr aún la cuenta tras %.1fs", timeout)
            return
        time.sleep(poll)


def _num(value: object) -> float | None:
    """Dispatcharr da los números unas veces como número y otras como texto ('25.0'). NaN e infinito no son JSON."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return round(f, 2) if math.isfinite(f) else None


def _my_channels(cfg: Config, username: str, others: Sequence[str] = ()) -> dict[str, list[str]]:
    """uuid -> formatos de salida de los canales donde el usuario (o alguno de `others`) tiene un cliente (también el
    ffmpeg del diferido). Un `others` que ya no exista en Dispatcharr no aporta canales."""
    ids, status = _parallel(lambda: _user_ids(cfg, {username, *others}), lambda: _admin(cfg, "GET", "/proxy/ts/status"))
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
    mine = _my_channels(cfg, username, others)
    if not mine:
        return []
    found = _admin(cfg, "POST", "/api/channels/channels/by-uuids/", {"uuids": list(mine)})
    by_uuid = {str(c.get("uuid")): c for c in (found if isinstance(found, list) else []) if isinstance(c, dict)}
    out = []
    for uuid, outputs in list(mine.items())[:MAX_NOW_CHANNELS]:
        if deadline is not None and time.monotonic() + cfg.upstream_timeout > deadline:
            log.warning("now user=%s sin tiempo para más canales", username)
            break
        try:
            d = _admin(cfg, "GET", f"/proxy/ts/status/{urllib.parse.quote(uuid, safe='')}")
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
            "fps": fps if (fps := _num(d.get("actual_fps"))) is not None else _num(d.get("source_fps")),
            "audio_codec": d.get("audio_codec"),
            "audio_channels": d.get("audio_channels"),
            "bitrate_kbps": _num(d.get("avg_bitrate_kbps")),
            "ffmpeg_speed": _num(d.get("ffmpeg_speed")),
            "uptime_s": _num(d.get("uptime")),
            "state": d.get("state"),
            "outputs": outputs,
        })
    return out


def _watched_uuid(cfg: Config, username: str, channel: int, others: Sequence[str] = ()) -> str:
    """uuid del canal si el usuario (o alguno de `others`) lo está viendo ahora; si no, Rejected 404."""
    mine = _my_channels(cfg, username, others)
    found = _admin(cfg, "POST", "/api/channels/channels/by-uuids/", {"uuids": list(mine)}) if mine else []
    if not isinstance(found, list):
        raise UpstreamError("canales inesperados")
    for c in found:
        if isinstance(c, dict) and str(c.get("id")) == str(channel) and str(c.get("uuid")) in mine:
            return str(c["uuid"])
    raise Rejected(404, "no_lo_estas_viendo")


def _has_room(account: dict) -> bool:
    """Algún perfil activo de la cuenta con conexiones libres (max_streams 0 = sin límite)."""
    return bool(account.get("is_active", True)) and any(
        isinstance(p, dict) and p.get("is_active", True)
        and (not (limit := _num(p.get("max_streams"))) or (_num(p.get("current_viewers")) or 0) < limit)
        for p in account.get("profiles") or []
    )


# Ajuste propio de Dispatcharr con el origen favorito de cada canal: va con los canales, y el organizador lo deja primero
# cada noche.
FAVORITES_KEY = "onda_favoritos"
_favorites_lock = threading.Lock()


def _favorites(cfg: Config) -> tuple[dict | None, dict[int, int]]:
    """El ajuste de los favoritos y su contenido, {canal: origen}."""
    found = _admin(cfg, "GET", "/api/core/settings/")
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
        _admin(cfg, "POST", "/api/core/settings/", {"key": FAVORITES_KEY, "name": "Onda: origen favorito de cada canal", "value": value})
    else:
        _admin(cfg, "PATCH", f"/api/core/settings/{cur['id']}/", {"value": value})


def favorite_first(streams: list, favorite: int) -> list[int] | None:
    """Orden del canal con `favorite` primero (la carta y lo demás, tal cual); None si ya lo está o no es del canal."""
    if any(type(x) is not int for x in streams):
        raise UpstreamError("canal inesperado")
    if favorite not in streams or streams[0] == favorite:
        return None
    return [favorite] + [x for x in streams if x != favorite]


def channel_sources(cfg: Config, uuid: str, channel: int, favorite: int | None = None,
                    measured: Callable[[dict], dict] = lambda stats: stats) -> list[dict]:
    """Orígenes del canal en su orden de failover, sin la carta ni los caducados. Nunca la URL (lleva credenciales).
    `measured`: Extension.measured."""
    detail, streams, accounts = _parallel(
        lambda: _admin(cfg, "GET", f"/proxy/ts/status/{urllib.parse.quote(uuid, safe='')}"),
        lambda: _admin(cfg, "GET", f"/api/channels/channels/{channel}/streams/"),
        lambda: _admin(cfg, "GET", "/api/m3u/accounts/"),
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
            "fps": _num(stats.get("source_fps")),
            "current": str(x.get("id")) == current,
            "busy": account is not None and acc_id != in_use and not _has_room(account),
            "favorite": str(x.get("id")) == str(favorite),
        })
    return out


def _ids(raw: bytes, *keys: str) -> list[int | None]:
    """Enteros positivos del cuerpo, o None si faltan o no lo son; lo demás lo valida parse_request."""
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    values = [data.get(k) if isinstance(data, dict) else None for k in keys]
    return [v if type(v) is int and 0 < v < 2**31 else None for v in values]  # type(): fuera los bool


def _as_user(
    cfg: Config, limiter: RateLimiter, side_limiter: RateLimiter | None, ip: str, raw: bytes,
    act: Callable[[Config, str], tuple], admin: bool = True,
) -> tuple[int, dict, str, str, str]:
    """Valida usuario y contraseña XC y ejecuta `act` como ese usuario: (payload, resultado) o con un status distinto de 200.
    `side_limiter` None: el cupo de la ruta ya se miró antes de leer el cuerpo (Handler._answer, `gate`)."""
    parsed = parse_request(raw)
    username, device = (parsed[0], parsed[2]) if parsed else ("-", "-")
    if side_limiter is not None and not side_limiter.allow(ip):
        return 429, {"error": "demasiados_intentos"}, "rate_limited", username, device
    if parsed is None:
        return 400, {"error": "peticion_invalida"}, "bad_request", username, device
    if admin and not cfg.api_key:
        return 503, {"error": "no_configurado"}, "no_api_key", username, device
    # El intento se reserva en el límite de contraseñas antes de validar (atómico, bajo su lock) y se devuelve si la
    # contraseña es buena: en paralelo tampoco pasan más de rate_max contraseñas por ventana.
    if not limiter.allow(ip):
        return 429, {"error": "demasiados_intentos"}, "rate_limited", username, device
    try:
        valid = check_credentials(cfg, username, parsed[1])
    except UpstreamError as e:
        limiter.undo(ip)
        return 502, {"error": "dispatcharr_no_disponible"}, f"upstream_error({e})", username, device
    if not valid:
        return 401, {"error": "credenciales_invalidas"}, "bad_credentials", username, device
    limiter.undo(ip)
    try:
        payload, result, *status = act(cfg, username)
    except (UpstreamError, reglas.Upstream) as e:  # reglas.py tiene el suyo: es el mismo Dispatcharr
        return 502, {"error": "dispatcharr_no_disponible"}, f"upstream_error({e})", username, device
    except Rejected as e:
        return e.status, {"error": e.error, **e.extra}, e.error, username, device
    return (status[0] if status else 200), payload, result, username, device


def now(
    cfg: Config, limiter: RateLimiter, side_limiter: RateLimiter | None, ip: str, raw: bytes, tv_users: Callable[[], set[str]] = set,
) -> tuple[int, dict, str, str, str]:
    deadline = time.monotonic() + cfg.request_deadline - 1

    def act(c: Config, user: str) -> tuple[dict, str]:
        # Con las teles del mando de otro usuario: el mando enseña su señal, como deja cambiarles el origen.
        chans = now_info(c, user, deadline, sorted(tv_users()))
        return {"channels": chans}, f"ok({len(chans)})"
    return _as_user(cfg, limiter, side_limiter, ip, raw, act)


def sources(
    cfg: Config, limiter: RateLimiter, sources_limiter: RateLimiter, ip: str, raw: bytes, tv_users: Callable[[], set[str]] = set,
    measured: Callable[[dict], dict] = lambda stats: stats,
) -> tuple[int, dict, str, str, str]:
    """Orígenes de un canal que ve el usuario o una tele del mando (de cualquier usuario: el móvil la maneja)."""
    (channel,) = _ids(raw, "channel")

    def act(c: Config, user: str) -> tuple[dict, str]:
        if channel is None:
            raise Rejected(400, "peticion_invalida")
        def favorites() -> dict[int, int]:
            try:
                return _favorites(c)[1]
            except UpstreamError as e:  # sin la marca, la lista sigue valiendo para cambiar de origen
                log.warning("sources: favoritos ilegibles (%s)", e)
                return {}
        uuid, favs = _parallel(lambda: _watched_uuid(c, user, channel, sorted(tv_users())), favorites)
        favorite = favs.get(channel)
        found = channel_sources(c, uuid, channel, favorite, measured)
        return {"channel": channel, "sources": found}, f"ok({len(found)})"
    status, payload, result, user, device = _as_user(cfg, limiter, sources_limiter, ip, raw, act)
    return status, payload, f"{result} canal={channel or '-'}", user, device


def source(
    cfg: Config, limiter: RateLimiter, source_limiter: RateLimiter, ip: str, raw: bytes, tv_users: Callable[[], set[str]] = set,
    chosen: Callable[[str, int], None] = lambda uuid, sid: None, promote: Callable[[str, int], object] = lambda uuid, sid: None,
) -> tuple[int, dict, str, str, str]:
    """Cambia en caliente el origen del canal, para todos los que lo ven. `chosen`: Organizer.chosen."""
    channel, wanted = _ids(raw, "channel", "source")
    deadline = time.monotonic() + cfg.request_deadline - 1

    def act(c: Config, user: str) -> tuple[dict, str]:
        if channel is None or wanted is None:
            raise Rejected(400, "peticion_invalida")
        uuid = _watched_uuid(c, user, channel, sorted(tv_users()))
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
            _admin(c, "POST", f"/proxy/ts/change_stream/{urllib.parse.quote(uuid, safe='')}", {"stream_id": wanted})
        except UpstreamError as e:
            # Dispatcharr da 404 si al ir a cambiar ya no queda perfil libre: el hueco se ocupó tras mirarlo.
            if str(e).startswith("http 404 "):
                raise Rejected(409, "ocupado") from None
            raise
        promote(uuid, wanted)
        return {"ok": True, "source": wanted}, "ok"
    status, payload, result, user, device = _as_user(cfg, limiter, source_limiter, ip, raw, act)
    return status, payload, f"{result} canal={channel or '-'} origen={wanted or '-'}", user, device


def _flag(raw: bytes, key: str) -> bool | None:
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    value = data.get(key) if isinstance(data, dict) else None
    return value if type(value) is bool else None


def source_favorite(
    cfg: Config, limiter: RateLimiter, source_limiter: RateLimiter, ip: str, raw: bytes, tv_users: Callable[[], set[str]] = set,
) -> tuple[int, dict, str, str, str]:
    """Marca o quita el origen favorito del canal, para toda la casa; al marcarlo pasa a ser el primero de su orden."""
    channel, wanted = _ids(raw, "channel", "source")
    mark = _flag(raw, "favorite")

    def act(c: Config, user: str) -> tuple[dict, str]:
        if channel is None or wanted is None or mark is None:
            raise Rejected(400, "peticion_invalida")
        _watched_uuid(c, user, channel, sorted(tv_users()))
        streams = _admin(c, "GET", f"/api/channels/channels/{channel}/streams/")
        if not isinstance(streams, list):
            raise UpstreamError("orígenes inesperados")
        if not any(isinstance(x, dict) and str(x.get("id")) == str(wanted) and not x.get("is_stale") and not x.get("is_custom")
                   for x in streams):
            raise Rejected(409, "origen_no_valido")
        with _favorites_lock:
            # Un ajuste ilegible falla antes de tocar el canal; si falla al guardarlo, el canal vuelve a su orden.
            cur, favs = _favorites(c)
            if mark:
                new = {**favs, channel: wanted}
            else:  # quitar otro que no es el favorito no toca el que hay
                new = {k: v for k, v in favs.items() if not (k == channel and v == wanted)}
            first = order = None
            if mark:
                ch = _admin(c, "GET", f"/api/channels/channels/{channel}/")
                order = ch.get("streams") if isinstance(ch, dict) else None
                if not isinstance(order, list):
                    raise UpstreamError("canal inesperado")
                if (first := favorite_first(order, wanted)) is not None:
                    _admin(c, "PATCH", f"/api/channels/channels/{channel}/", {"streams": first})
            if new != favs:
                try:
                    _put_favorites(c, cur, new)
                except UpstreamError:
                    if first is not None:
                        try:
                            _admin(c, "PATCH", f"/api/channels/channels/{channel}/", {"streams": order})
                        except UpstreamError as e:
                            log.warning("source_favorite: canal %s sin su orden anterior (%s)", channel, e)
                    raise
        return {"ok": True, "source": wanted, "favorite": mark}, "ok"
    status, payload, result, user, device = _as_user(cfg, limiter, source_limiter, ip, raw, act)
    return status, payload, f"{result} canal={channel or '-'} origen={wanted or '-'} favorito={mark}", user, device


def _body(raw: bytes) -> dict:
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _as_admin(cfg: Config, limiter: RateLimiter, admin_limiter: RateLimiter | None, ip: str, raw: bytes, secure: bool,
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
        found = _users(c, {user}).get(user)
        if found is None:
            raise UpstreamError("usuario no encontrado")
        if not admin.is_admin(found):
            raise Rejected(403, "solo_administradores")
        return act(c, user, parsed[2], data)
    return _as_user(cfg, limiter, admin_limiter, ip, raw, wrapped)


def admin_login(cfg: Config, limiter: RateLimiter, admin_limiter: RateLimiter | None, ip: str, raw: bytes, secure: bool,
                adm: "admin.Tokens | None") -> tuple[int, dict, str, str, str]:
    """Un permiso temporal para este aparato. El `pin` de las apps de antes se ignora."""
    def act(c: Config, user: str, device: str, data: dict) -> tuple[dict, str]:
        return {"token": adm.issue(user, device), "expires_in": int(admin.TOKEN_TTL)}, "ok"
    return _as_admin(cfg, limiter, admin_limiter, ip, raw, secure, adm, act, login=True)


def admin_organizer(cfg: Config, limiter: RateLimiter, admin_limiter: RateLimiter | None, ip: str, raw: bytes, secure: bool,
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


def admin_config(cfg: Config, limiter: RateLimiter, admin_limiter: RateLimiter | None, ip: str, raw: bytes, secure: bool,
                 adm: "admin.Tokens | None") -> tuple[int, dict, str, str, str]:
    """Lee o guarda (`config`) la configuración del organizador, con los grupos de los proveedores para elegir."""
    def act(c: Config, user: str, device: str, data: dict) -> tuple[dict, str]:
        try:  # antes de guardar: un fallo aquí no puede dejar guardada una configuración que la app cree que no
            groups = organizador.provider_groups(lambda m, p, b=None: _admin(c, m, p, b))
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


def release(cfg: Config, limiter: RateLimiter, release_limiter: RateLimiter, ip: str, raw: bytes) -> tuple[int, dict, str, str, str]:
    """Un fallo de contraseña cuenta en el límite de contraseñas: release no abre otra vía para adivinarla."""
    def act(c: Config, user: str) -> tuple[dict, str]:
        n = release_hls(c, user)
        return {"released": n}, f"ok({n})"
    return _as_user(cfg, limiter, release_limiter, ip, raw, act)


def report(cfg: Config, limiter: RateLimiter, report_limiter: RateLimiter | None, ip: str, raw: bytes) -> tuple[int, dict, str, str, str]:
    """Informe de la app (resumen, último cierre y su log) al log del servicio, una línea por línea: se busca por la ref."""
    def act(c: Config, user: str) -> tuple[dict, str]:
        data = json.loads(raw)  # ya validado por parse_request
        password = data["password"]
        ref = secrets.token_hex(4)
        log.info("report ref=%s user=%s version=%s", ref, user, json.dumps(_printable(str(data.get("version", "-")))[:32]))
        for part in ("summary", "crash", "log"):
            text = data.get(part)
            if isinstance(text, str):
                for line in text.splitlines()[-MAX_REPORT_LINES:]:
                    log.info("report ref=%s %s| %s", ref, part, _redact(_printable(line), password)[:MAX_REPORT_LINE])
        return {"ref": ref}, f"ok(ref={ref})"
    return _as_user(cfg, limiter, report_limiter, ip, raw, act, admin=False)


def remote(
    cfg: Config, limiter: RateLimiter, remote_limiter: RateLimiter, good: GoodCredentials, ip: str, raw: bytes,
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
    denied = _url_credentials(cfg, limiter, good, ip, parsed[0], parsed[1])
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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None  # sale como HTTPError: seguirla bajaría el .mkv entero


_NO_REDIRECT = urllib.request.build_opener(_NoRedirect)
_RECORD_LOCK = threading.Lock()


def _admin_bytes(cfg: Config, path: str, limit: int = 64 * 2**20) -> bytes | None:
    """Lista o trozo HLS de una grabación con la clave de admin; None si ya no está (404, o redirige al .mkv)."""
    req = urllib.request.Request(f"{cfg.dispatcharr_url}{path}", headers={"X-API-Key": cfg.api_key, "User-Agent": "onda-home"})
    try:
        with _NO_REDIRECT.open(req, timeout=cfg.upstream_timeout) as resp:
            return resp.read(limit)
    except urllib.error.HTTPError as e:
        e.close()
        if e.code in (302, 404):
            return None
        raise UpstreamError(f"http {e.code} {path}") from None
    except (OSError, http.client.HTTPException) as e:
        raise UpstreamError(type(e).__name__) from None


def hls_list(cfg: Config, rid: int) -> bytes | None:
    """La lista HLS de Dispatcharr de una grabación con HLS, con los trozos relativos (seg_N.ts); None si ya no lo tiene."""
    data = _admin_bytes(cfg, f"/api/channels/recordings/{rid}/hls/{timeshift.PLAYLIST}", 4 * 2**20)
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
    recs = _admin(cfg, "GET", "/api/channels/recordings/")
    if not isinstance(recs, list):
        raise UpstreamError("grabaciones inesperadas")
    return [x for x in recs if isinstance(x, dict)]


def recordings_list(cfg: Config, cache: "grabaciones.Cache", temp: Callable[[dict], bool]) -> list[dict]:
    chans = _admin(cfg, "GET", "/api/channels/channels/summary/")
    if not isinstance(chans, list):
        raise UpstreamError("canales inesperados")
    names = {c.get("id"): c.get("name") for c in chans if isinstance(c, dict)}
    now = datetime.now(timezone.utc)
    recs = _recordings(cfg)
    out = [r for rec in recs if (r := _r(cfg, rec, names.get(rec.get("channel")), now, temp)) is not None]
    if recs:  # vacía puede ser Dispatcharr arrancando
        cache.keep({rec.get("id") for rec in recs})
    return grabaciones.ordered(out)


def _is_admin(cfg: Config, user: str) -> bool:
    found = _users(cfg, {user}).get(user)
    return found is not None and admin.is_admin(found)


def _with_can_delete(cfg: Config, user: str, creators: "creadores.Creators", found: list[dict]) -> list[dict]:
    """`canDelete` en cada R: la borra quien la programó o un admin de Dispatcharr (solo se pregunta si hace falta)."""
    mine = [creators.of(r["id"]) == user for r in found]
    try:
        anyone = not all(mine) and _is_admin(cfg, user)
    except UpstreamError as e:  # sin saber si es admin, la lista sigue valiendo: solo sus grabaciones se pueden borrar
        log.warning("grabaciones: no se sabe si %s es admin (%s)", user, e)
        anyone = False
    return [{**r, "canDelete": anyone or m} for r, m in zip(found, mine)]


def recordings(cfg: Config, limiter: RateLimiter, recordings_limiter: RateLimiter, ip: str, raw: bytes, cache: "grabaciones.Cache",
               auto: "reglas.Auto", creators: "creadores.Creators"):
    def act(c: Config, user: str) -> tuple[dict, str]:
        kept = auto.kept()
        found = _with_can_delete(c, user, creators, recordings_list(c, cache, lambda rec: auto.temp(rec, kept)))
        return {"recordings": found}, f"ok({len(found)})"
    return _as_user(cfg, limiter, recordings_limiter, ip, raw, act)


def _parse_record(raw: bytes) -> tuple[int, datetime, datetime, str] | None:
    """(canal, inicio, fin, título) del cuerpo de record, o None."""
    (channel,) = _ids(raw, "channel")
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if channel is None or not isinstance(data, dict) or not isinstance(data.get("title"), str):
        return None
    start, end = grabaciones.parse_time(data.get("start")), grabaciones.parse_time(data.get("end"))
    # El título acaba de nombre de carpeta en Dispatcharr y en el log: sin caracteres de control.
    title = _printable(data["title"]).strip()
    if start is None or end is None or not 0 < len(title) <= MAX_TITLE:
        return None
    return channel, start, end, title


def _live_name(cfg: Config, username: str, password: str, channel: int) -> str | None:
    """Nombre del canal si está en la lista Xtream del usuario; None si no existe o no le toca."""
    try:
        streams = _player_api(cfg, {"username": username, "password": password, "action": "get_live_streams"}, 16 * 2**20)
    except urllib.error.HTTPError as e:
        e.close()
        raise UpstreamError(f"http {e.code} get_live_streams") from None
    if not isinstance(streams, list):
        raise UpstreamError("canales xtream inesperados")
    return next((str(x.get("name") or "") for x in streams if isinstance(x, dict) and str(x.get("stream_id")) == str(channel)), None)


def record(cfg: Config, limiter: RateLimiter, record_limiter: RateLimiter, ip: str, raw: bytes, auto: "reglas.Auto",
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
                    created = _admin(c, "POST", "/api/channels/recordings/", body)
                except UpstreamError as e:
                    if str(e).startswith("http 400 "):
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
    status, payload, result, user, device = _as_user(cfg, limiter, record_limiter, ip, raw, act)
    return status, payload, f"{result} canal={parsed[0] if parsed else '-'}", user, device


def record_delete(cfg: Config, limiter: RateLimiter, record_limiter: RateLimiter, ip: str, raw: bytes, cache: "grabaciones.Cache",
                  creators: "creadores.Creators"):
    """Borra registro y fichero; si está grabando, Dispatcharr la para antes. Solo quien la programó o un admin."""
    (rid,) = _ids(raw, "id")

    def act(c: Config, user: str) -> tuple[dict, str]:
        if rid is None:
            raise Rejected(400, "peticion_invalida")
        if creators.of(rid) != user and not _is_admin(c, user):
            raise Rejected(403, "sin_permiso")
        gone = False
        try:
            _admin(c, "DELETE", f"/api/channels/recordings/{rid}/")
        except UpstreamError as e:
            if not str(e).startswith("http 404 "):
                raise
            gone = True
        cache.drop(rid)
        creators.drop(rid)
        if gone:
            raise Rejected(404, "no_existe")
        return {"deleted": True}, "ok"
    status, payload, result, user, device = _as_user(cfg, limiter, record_limiter, ip, raw, act)
    return status, payload, f"{result} id={rid or '-'}", user, device


def record_stop(cfg: Config, limiter: RateLimiter, record_limiter: RateLimiter, ip: str, raw: bytes):
    """Para una grabación en curso y se queda con lo grabado (Dispatcharr lo pasa a .mkv)."""
    (rid,) = _ids(raw, "id")

    def act(c: Config, user: str) -> tuple[dict, str]:
        if rid is None:
            raise Rejected(400, "peticion_invalida")
        try:
            rec = _admin(c, "GET", f"/api/channels/recordings/{rid}/")
            # Una programada no se «para»: no hay nada que guardar y quedaría como fallida; para eso está delete.
            if not isinstance(rec, dict) or grabaciones.status_of(rec, datetime.now(timezone.utc))[0] != "recording":
                raise Rejected(409, "no_esta_grabando")
            _admin(c, "POST", f"/api/channels/recordings/{rid}/stop/", {})
        except UpstreamError as e:
            if str(e).startswith("http 404 "):
                raise Rejected(404, "no_existe") from None
            if str(e).startswith("http 409 "):
                raise Rejected(409, "no_esta_grabando") from None
            raise
        return {"stopped": True}, "ok"
    status, payload, result, user, device = _as_user(cfg, limiter, record_limiter, ip, raw, act)
    return status, payload, f"{result} id={rid or '-'}", user, device


def record_keep(cfg: Config, limiter: RateLimiter, record_limiter: RateLimiter, ip: str, raw: bytes, auto: "reglas.Auto"):
    """Conserva una grabación que se iba a borrar sola (reglas.Auto.temp). En cualquier estado."""
    (rid,) = _ids(raw, "id")

    def act(c: Config, user: str) -> tuple[dict, str]:
        if rid is None:
            raise Rejected(400, "peticion_invalida")
        if not auto.conserve(rid):
            raise Rejected(404, "no_existe")
        return {"kept": True}, "ok"
    status, payload, result, user, device = _as_user(cfg, limiter, record_limiter, ip, raw, act)
    return status, payload, f"{result} id={rid or '-'}", user, device


# Las URL de Xtream llevan la contraseña: /live/<usuario>/<contraseña>/… o ?password=…
_XC_SECRET = re.compile(r"(/(?:live|movie|series|timeshift)/[^/\s]+/)[^/\s]+(?=/)|(password=)[^&\s]+")


def _redact(text: str, password: str) -> str:
    """El log lo lee más gente que el usuario: fuera su contraseña y la de cualquier URL de Xtream."""
    # Una contraseña muy corta taparía medio log; la de las URL la quita el patrón igualmente.
    plain = text.replace(password, "***") if len(password) >= 4 else text
    return _XC_SECRET.sub(lambda m: (m.group(1) or m.group(2)) + "***", plain)


def _printable(text: str) -> str:
    """Fuera saltos de línea y caracteres de control: cada línea del informe es una línea del log."""
    return "".join(ch for ch in text.replace("\t", "  ") if ch.isprintable())


def parse_request(raw: bytes) -> tuple[str, str, str] | None:
    """(username, password, device) o None si el cuerpo no es válido."""
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    username, password, device = data.get("username"), data.get("password"), data.get("device", "-")
    if not (isinstance(username, str) and USER_RE.fullmatch(username)):
        return None
    if not (isinstance(password, str) and 0 < len(password) <= MAX_PASSWORD):
        return None
    try:
        password.encode()  # un sustituto UTF-16 suelto ("\ud800") es str válido en JSON pero no se puede enviar
    except UnicodeEncodeError:
        return None
    if not isinstance(device, str):
        return None
    # El device va al log: fuera saltos de línea y demás caracteres de control.
    device = _printable(device)[:64] or "-"
    return username, password, device


def parse_timeshift(parts: list[str], query: str) -> tuple[str, str, str, int] | None:
    """(usuario, contraseña, device, stream_id) de {usuario}/{contraseña}/{stream_id}.m3u8?device=…, o None."""
    m = STREAM_RE.fullmatch(parts[-1]) if len(parts) == 3 else None
    if m is None:
        return None
    try:
        username, password = (urllib.parse.unquote(x, errors="strict") for x in parts[:2])
        password.encode()
    except UnicodeError:
        return None
    device = urllib.parse.parse_qs(query).get("device", ["default"])[0]
    if not (USER_RE.fullmatch(username) and 0 < len(password) <= MAX_PASSWORD and timeshift.DEVICE_RE.fullmatch(device)):
        return None
    return username, password, device, int(m.group(1))


def parse_reduced(parts: list[str]) -> tuple[str, str, int] | None:
    """(usuario, contraseña, stream_id) de {usuario}/{contraseña}/{stream_id}.ts, o None."""
    m = REDUCED_RE.fullmatch(parts[-1]) if len(parts) == 3 else None
    if m is None:
        return None
    try:
        username, password = (urllib.parse.unquote(x, errors="strict") for x in parts[:2])
        password.encode()
    except UnicodeError:
        return None
    if not (USER_RE.fullmatch(username) and 0 < len(password) <= MAX_PASSWORD):
        return None
    return username, password, int(m.group(1))


def timeshift_open(
    cfg: Config, limiter: RateLimiter, good: GoodCredentials, sessions: "timeshift.Sessions", ip: str, parts: list[str], query: str,
) -> tuple[int, dict, str, str, str]:
    """Abre o reutiliza la sesión de diferido; un 302 lleva la lista en payload["location"]."""
    parsed = parse_timeshift(parts, query)
    if parsed is None:
        return 400, {"error": "peticion_invalida"}, "bad_request", "-", "-"
    username, password, device, stream_id = parsed
    if (denied := _url_credentials(cfg, limiter, good, ip, username, password)) is not None:
        return (*denied, username, device)
    try:
        token, new = sessions.open(username, password, device, stream_id)
    except timeshift.Full:
        return 503, {"error": "sin_sitio"}, "sin_sitio", username, device
    except timeshift.Superseded:
        return 409, {"error": "otro_canal"}, "otro_canal", username, device
    location = f"{PATH_TIMESHIFT}s/{token}/{timeshift.PLAYLIST}"
    return 302, {"location": location}, "ok(nueva)" if new else "ok(reutilizada)", username, device


def _url_credentials(
    cfg: Config, limiter: RateLimiter, good: GoodCredentials, ip: str, username: str, password: str,
) -> tuple[int, dict, str] | None:
    """Credenciales de una URL de reproducción: None si son buenas; si no, (status, payload, resultado)."""
    if good.ok(username, password):
        return None
    # Como release: se reserva el intento y se devuelve si no era un fallo de contraseña.
    if not limiter.allow(ip):
        return 429, {"error": "demasiados_intentos"}, "rate_limited"
    try:
        valid = check_credentials(cfg, username, password)
    except UpstreamError as e:
        limiter.undo(ip)
        return 502, {"error": "dispatcharr_no_disponible"}, f"upstream_error({e})"
    if not valid:
        return 401, {"error": "credenciales_invalidas"}, "bad_credentials"
    limiter.undo(ip)
    good.add(username, password)
    return None


def recording_open(
    cfg: Config, limiter: RateLimiter, good: GoodCredentials, cache: "grabaciones.Cache", ip: str, parts: list[str], query: str,
) -> tuple[int, dict, str, str, str]:
    """Token para ver una grabación; un 302 lleva la lista en payload["location"]. Las terminadas se empiezan a trocear ya."""
    parsed = parse_timeshift(parts, query)
    if parsed is None:
        return 400, {"error": "peticion_invalida"}, "bad_request", "-", "-"
    username, password, _, rid = parsed
    if not cfg.api_key:
        return 503, {"error": "no_configurado"}, "no_api_key", username, "-"
    if (denied := _url_credentials(cfg, limiter, good, ip, username, password)) is not None:
        return (*denied, username, "-")
    try:
        try:
            rec = _admin(cfg, "GET", f"/api/channels/recordings/{rid}/")
        except UpstreamError as e:
            if str(e).startswith("http 404 "):
                raise Rejected(404, "no_existe") from None
            raise
        r = _r(cfg, rec, None, datetime.now(timezone.utc), lambda x: False) if isinstance(rec, dict) else None  # aquí no importa si es temporal
        if r is None:
            raise UpstreamError("grabación inesperada")
        if not r["playable"]:
            raise Rejected(404, "no_existe")
        cp = rec.get("custom_properties") or {}
        if not cp.get("_hls_dir"):
            cache.prepare(rid, int(_num(cp.get("bytes_written")) or 0))
    except UpstreamError as e:
        return 502, {"error": "dispatcharr_no_disponible"}, f"upstream_error({e})", username, "-"
    except Rejected as e:
        return e.status, {"error": e.error}, e.error, username, "-"
    except grabaciones.Full:
        return 503, {"error": "sin_sitio"}, "sin_sitio", username, "-"
    location = f"{PATH_RECORDING}s/{cache.open(rid)}/{timeshift.PLAYLIST}"
    return 302, {"location": location}, f"ok(id={rid} {r['status']})", username, "-"


class Handler(BaseHTTPRequestHandler):
    server_version = "onda-home"
    sys_version = ""
    timeout = 10

    def handle(self) -> None:
        self._timer = None
        self._arm(self.server.cfg.request_deadline)
        try:
            super().handle()
        finally:
            self._timer.cancel()

    def _arm(self, seconds: float) -> None:
        """(Re)inicia el plazo total de la petición."""
        if self._timer is not None:
            self._timer.cancel()
        self._timer = threading.Timer(seconds, self._abort)
        self._timer.daemon = True
        self._timer.start()

    def _abort(self) -> None:
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def log_message(self, *args: object) -> None:
        """Sin log de acceso: los healthchecks lo llenarían y cada endpoint ya escribe el suyo."""

    def _send(self, status: int, payload: dict, headers: Sequence[tuple[str, str]] = ()) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for name, value in (*CORS, *headers):
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # el cliente se fue (o venció request_deadline) antes de leer la respuesta

    def _reply(self, status: int, body: bytes, ctype: str, headers: Sequence[tuple[str, str]] = ()) -> None:
        """Respuesta que no es JSON (lista, trozo, 204)."""
        try:
            self.send_response(status)
            for name, value in (*CORS, *headers):
                self.send_header(name, value)
            if ctype:
                self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _timeshift(self, method: str, parts: list[str], query: str) -> None:
        srv, cfg = self.server, self.server.cfg
        name = parts[2] if len(parts) == 3 else None
        # Un usuario que se llame «s» sigue pudiendo pedir s/{contraseña}/{stream_id}.m3u8.
        is_session = len(parts) in (2, 3) and parts[0] == "s" and not STREAM_RE.fullmatch(parts[-1])
        if not is_session and name is not None and name.endswith(".m3u8"):
            if method != "GET":
                return self._send(405, {"error": "metodo_no_permitido"})
            return self._play_open("timeshift", parts, query)
        sess = srv.sessions.get(parts[1]) if is_session and timeshift.TOKEN_RE.fullmatch(parts[1]) else None
        if sess is None:
            pass
        elif name is None and method == "DELETE":
            srv.sessions.close(sess.token, "cliente")
            return self._reply(204, b"", "")
        elif name == timeshift.PLAYLIST and method == "GET":
            self._arm(cfg.timeshift_wait + 5)
            data = srv.sessions.playlist(sess, cfg.timeshift_wait)
            if data is None:
                return self._send(504, {"error": "canal_no_disponible"})
            return self._reply(200, data, "application/vnd.apple.mpegurl", [("Cache-Control", "no-cache")])
        elif name is not None and timeshift.SEGMENT_RE.fullmatch(name) and method == "GET":
            # int(): sin ceros delante ni nada que no sea el número del trozo en la ruta.
            try:
                with open(os.path.join(sess.dir, f"{int(name[:-3])}.ts"), "rb") as f:
                    data = f.read()
            except OSError:
                pass
            else:
                return self._reply(200, data, "video/mp2t")
        self._send(404, {"error": "no_encontrado"})

    def _recording(self, method: str, parts: list[str], query: str) -> None:
        srv, cfg = self.server, self.server.cfg
        name = parts[-1]
        is_session = len(parts) == 3 and parts[0] == "s" and not STREAM_RE.fullmatch(name)
        if not is_session and len(parts) == 3 and name.endswith(".m3u8"):
            if method != "GET":
                return self._send(405, {"error": "metodo_no_permitido"})
            return self._play_open("recording", parts, query)
        rid = srv.recordings.rec_of(parts[1]) if is_session and method == "GET" and timeshift.TOKEN_RE.fullmatch(parts[1]) else None
        data = None
        try:
            if rid is not None and name == timeshift.PLAYLIST:
                self._arm(cfg.timeshift_wait + 5)
                # Mientras Dispatcharr tenga el HLS (grabando, o acabando con alguien viéndolo) se sirve el suyo.
                data = hls_list(cfg, rid) or srv.recordings.playlist(rid, cfg.timeshift_wait)
                if data is None:
                    return self._send(504, {"error": "grabacion_no_disponible"})
                return self._reply(200, data, "application/vnd.apple.mpegurl", [("Cache-Control", "no-cache")])
            if rid is not None and REC_SEGMENT_RE.fullmatch(name):
                data = _admin_bytes(cfg, f"/api/channels/recordings/{rid}/hls/{name}")
            elif rid is not None and timeshift.SEGMENT_RE.fullmatch(name):
                data = srv.recordings.segment(rid, name)
        except UpstreamError as e:
            log.warning("recording id=%s %s: %s", rid, name, e)
            return self._send(502, {"error": "dispatcharr_no_disponible"})
        except UnicodeEncodeError as e:  # algo no ASCII camino de la URL de Dispatcharr: no existe
            log.warning("recording id=%s: %s", rid, type(e).__name__)
            return self._send(404, {"error": "no_encontrado"})
        except grabaciones.Full:
            return self._send(503, {"error": "sin_sitio"})
        if data is not None:
            return self._reply(200, data, "video/mp2t")
        self._send(404, {"error": "no_encontrado"})

    def _play_open(self, kind: str, parts: list[str], query: str) -> None:
        started = time.monotonic()
        srv = self.server
        ip = self._client_ip()
        try:
            if kind == "timeshift":
                status, payload, result, username, device = timeshift_open(srv.cfg, srv.limiter, srv.good, srv.sessions, ip, parts, query)
            else:
                status, payload, result, username, device = recording_open(srv.cfg, srv.limiter, srv.good, srv.recordings, ip, parts, query)
        except Exception as e:  # noqa: BLE001 - como en _answer
            status, payload, result = 500, {"error": "error_interno"}, f"internal_error({type(e).__name__})"
            username, device = "-", "-"
        # Una sesión reutilizada es el reproductor refrescando la lista: una línea cada 2 s no dice nada.
        if result != "ok(reutilizada)":
            log.info("%s ip=%s user=%s device=%s result=%s", kind, ip, username, json.dumps(device), result)
        if status == 401:
            time.sleep(max(0.0, srv.cfg.fail_delay - (time.monotonic() - started)))
        headers = [("Location", payload["location"])] if status == 302 else []
        if status == 429:
            headers.append(("Retry-After", str(int(srv.cfg.rate_window))))
        self._send(status, payload, headers)

    def _reduced(self, method: str, parts: list[str]) -> None:
        """El directo de un canal en pequeño (reducido.py), mientras el cliente lo lea."""
        if self.server.cfg.reduced_max <= 0:  # apagada: 404, como un Hogar sin ella, y la app abre el canal normal
            return self._send(404, {"error": "no_encontrado"})
        if method != "GET":
            return self._send(405, {"error": "metodo_no_permitido"})
        started = time.monotonic()
        srv, cfg, ip = self.server, self.server.cfg, self._client_ip()
        parsed = parse_reduced(parts)
        if parsed is None:
            log.info("reducido ip=%s user=- result=bad_request", ip)
            return self._send(400, {"error": "peticion_invalida"})
        username, password, stream_id = parsed
        if (denied := _url_credentials(cfg, srv.limiter, srv.good, ip, username, password)) is not None:
            status, payload, result = denied
            log.info("reducido ip=%s user=%s canal=%d result=%s", ip, username, stream_id, result)
            if status == 401:
                time.sleep(max(0.0, cfg.fail_delay - (time.monotonic() - started)))
            return self._send(status, payload, [("Retry-After", str(int(cfg.rate_window)))] if status == 429 else [])
        if not srv.reduced.take():
            log.info("reducido ip=%s user=%s canal=%d result=sin_sitio", ip, username, stream_id)
            return self._send(503, {"error": "sin_sitio"})
        agent, proc = f"onda-reducido/{secrets.token_hex(6)}", None
        try:
            u, p = urllib.parse.quote(username, safe=""), urllib.parse.quote(password, safe="")
            proc = reducido.start(reducido.args(cfg.ffmpeg, f"{cfg.dispatcharr_url}/live/{u}/{p}/{stream_id}.ts", agent))
            # El 200 solo con imagen: un canal que no abre es un error, no un directo vacío que el reproductor reintenta.
            self._arm(cfg.timeshift_start_timeout + 5)
            head = reducido.first(proc, cfg.timeshift_start_timeout)
            if not head:
                log.info("reducido ip=%s user=%s canal=%d result=sin_imagen", ip, username, stream_id)
                return self._send(502, {"error": "dispatcharr_no_disponible"})
            # Un directo no tiene plazo total; sí lo tiene un cliente que deja de leer.
            self._timer.cancel()
            self.connection.settimeout(cfg.reduced_write_timeout)
            self.close_connection = True
            self.send_response(200)
            for name, value in (*CORS, ("Content-Type", "video/mp2t"), ("Cache-Control", "no-store"), ("Connection", "close")):
                self.send_header(name, value)
            self.end_headers()
            log.info("reducido ip=%s user=%s canal=%d result=ok", ip, username, stream_id)
            why = reducido.pump(proc, head, self.wfile.write)
            log.info("reducido ip=%s user=%s canal=%d fin=%s dur=%.0fs", ip, username, stream_id, why, time.monotonic() - started)
        except OSError as e:  # no se pudo lanzar ffmpeg, o el cliente se fue antes de las cabeceras
            log.warning("reducido ip=%s user=%s canal=%d error=%s", ip, username, stream_id, type(e).__name__)
        finally:
            if proc is not None:
                reducido.stop(proc)
                # Como el diferido: la plaza no está libre hasta que Dispatcharr deja de contar su conexión al proveedor.
                wait_released(cfg, [agent])
            srv.reduced.give()

    def _route(self, method: str) -> None:
        key = rate_key(self._client_ip())
        if not self.server.enter(key):
            log.info("demasiadas conexiones a la vez desde %s", key)
            self.close_connection = True
            return self._send(429, {"error": "demasiadas_conexiones"}, [("Retry-After", "5")])
        try:
            self._dispatch(method)
        finally:
            self.server.leave(key)

    def _dispatch(self, method: str) -> None:
        url = urllib.parse.urlsplit(self.path)
        path = url.path
        if method == "OPTIONS" and path.startswith("/onda/v1/"):
            self._reply(204, b"", "", PREFLIGHT)
        elif path.startswith(PATH_TIMESHIFT):
            self._timeshift(method, path[len(PATH_TIMESHIFT):].split("/"), url.query)
        elif path.startswith(PATH_REDUCED):
            self._reduced(method, path[len(PATH_REDUCED):].split("/"))
        elif path.startswith(PATH_RECORDING):
            self._recording(method, path[len(PATH_RECORDING):].split("/"), url.query)
        elif path == PATH_HEALTH and method == "GET":
            # `hogar`: versión del contrato con las apps; solo sube con un cambio que las rompa.
            self._send(200, {"status": "ok", "hogar": 1, "version": self.server.cfg.version})
        elif path == PATH_RELEASE and method == "POST":
            self._release()
        elif path == PATH_NOW and method == "POST":
            srv = self.server
            self._answer("now", lambda ip, raw: now(srv.cfg, srv.limiter, None, ip, raw, srv.remote.users), gate=srv.now_limiter)
        elif path == PATH_REPORT and method == "POST":
            srv = self.server
            self._answer("report", lambda ip, raw: report(srv.cfg, srv.limiter, None, ip, raw), MAX_REPORT_BODY, gate=srv.report_limiter)
        elif path == PATH_SOURCES and method == "POST":
            srv = self.server
            self._answer("sources", lambda ip, raw: sources(srv.cfg, srv.limiter, srv.sources_limiter, ip, raw, srv.remote.users, srv.extension.measured))
        elif path == PATH_SOURCE and method == "POST":
            srv = self.server
            chosen = srv.organizer.chosen if srv.organizer else (lambda uuid, sid: None)
            self._answer("source", lambda ip, raw: source(srv.cfg, srv.limiter, srv.source_limiter, ip, raw, srv.remote.users, chosen,
                                                                    srv.organizer.promote if srv.organizer else (lambda uuid, sid: None)))
        elif path == PATH_SOURCE_FAVORITE and method == "POST":
            srv = self.server
            self._answer("source_favorite", lambda ip, raw: source_favorite(srv.cfg, srv.limiter, srv.source_limiter, ip, raw, srv.remote.users))
        elif path == PATH_RECORDINGS and method == "POST":
            srv = self.server
            self._answer("recordings", lambda ip, raw: recordings(srv.cfg, srv.limiter, srv.recordings_limiter, ip, raw, srv.recordings, srv.rules, srv.creators))
        elif path == PATH_RECORD and method == "POST":
            srv = self.server
            self._answer("record", lambda ip, raw: record(srv.cfg, srv.limiter, srv.record_limiter, ip, raw, srv.rules, srv.creators))
        elif path == PATH_RECORD_DELETE and method == "POST":
            srv = self.server
            self._answer("record_delete", lambda ip, raw: record_delete(srv.cfg, srv.limiter, srv.record_limiter, ip, raw, srv.recordings, srv.creators))
        elif path == PATH_RECORD_STOP and method == "POST":
            srv = self.server
            self._answer("record_stop", lambda ip, raw: record_stop(srv.cfg, srv.limiter, srv.record_limiter, ip, raw))
        elif path == PATH_RECORD_KEEP and method == "POST":
            srv = self.server
            self._answer("record_keep", lambda ip, raw: record_keep(srv.cfg, srv.limiter, srv.record_limiter, ip, raw, srv.rules))
        elif path in ADMIN_PATHS and method == "POST":
            srv = self.server
            # Lo pone el proxy de delante (Caddyfile): por https o desde casa, nunca por internet sin cifrar.
            secure = self.headers.get("X-Forwarded-Proto", "").split(",")[-1].strip().lower() == "https" \
                or admin.home(self._client_ip())
            # Por http desde fuera el 403 sale sin gastar cupo ni mirar contraseñas.
            args, gate = (srv.cfg, srv.limiter, None), (srv.organizer_limiter if secure else None)
            if path == PATH_ADMIN_LOGIN:
                self._answer("admin_login", lambda ip, raw: admin_login(*args, ip, raw, secure, srv.admin), gate=gate)
            elif path == PATH_ADMIN_ORGANIZER:
                self._answer("admin_organizador", lambda ip, raw: admin_organizer(
                    *args, ip, raw, secure, srv.admin, srv.organizer, srv.organizer_off), gate=gate)
            else:
                self._answer("admin_config", lambda ip, raw: admin_config(*args, ip, raw, secure, srv.admin), MAX_CONFIG_BODY, gate=gate)
        elif path in REMOTE_PATHS and method == "POST":
            srv = self.server
            what = REMOTE_PATHS[path]
            if what == "tv":  # su espera cuenta en el plazo de la petición: se amplía para que quepa
                self._arm(srv.cfg.request_deadline + srv.cfg.remote_wait)
            self._answer(f"mando_{what}", lambda ip, raw: remote(srv.cfg, srv.limiter, srv.remote_limiter, srv.good, ip, raw, srv.remote, what),
                         log_ok=what != "tv")
        elif (decide := self.server.extension.routes.get(path)) is not None and method == "POST":
            srv = self.server
            self._answer(path.removeprefix("/onda/v1/"), lambda ip, raw: decide(srv, ip, raw))
        elif path in OWN_PATHS or path in self.server.extension.routes:
            self._send(405, {"error": "metodo_no_permitido"})
        else:
            self._send(404, {"error": "no_encontrado"})

    def do_GET(self) -> None:
        self._route("GET")

    def do_POST(self) -> None:
        self._route("POST")

    def do_DELETE(self) -> None:
        self._route("DELETE")

    def do_OPTIONS(self) -> None:
        self._route("OPTIONS")

    def _client_ip(self) -> str:
        """La IP que vio el proxy: el último salto de X-Forwarded-For (los anteriores los pone el cliente)."""
        last = self.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
        try:
            # Sin scope id (fe80::1%eth0): es texto libre del cliente y acabaría tal cual en el log.
            return str(ipaddress.ip_address(last.partition("%")[0]))
        except ValueError:
            return self.client_address[0]

    def _read_body(self, limit: int = MAX_BODY) -> bytes:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return b""
        if length <= 0:
            return b""
        # Se lee aunque sobre (hasta el límite, y al menos 64 KB): cerrar con el cuerpo sin leer manda un RST y el
        # cliente pierde el 400.
        body = self.rfile.read(min(length, max(limit, 65536)))
        return body if length <= limit else b""

    def _release(self) -> None:
        self._answer("release", lambda ip, raw: release(self.server.cfg, self.server.limiter, self.server.release_limiter, ip, raw))

    def _answer(self, name: str, decide: Callable[[str, bytes], tuple[int, dict, str, str, str]], limit: int = MAX_BODY,
                log_ok: bool = True, gate: RateLimiter | None = None) -> None:
        """`gate`: el cupo de la ruta, mirado antes de leer el cuerpo (entonces `decide` no lo vuelve a mirar)."""
        started = time.monotonic()
        cfg = self.server.cfg
        ip = self._client_ip()
        if gate is not None and not gate.allow(ip):
            log.info("%s ip=%s user=- device=\"-\" result=rate_limited", name, ip)
            # Se lee si cabe en la ruta, para que el 429 llegue (cerrar con datos sin leer manda un RST); si no, no.
            length = self.headers.get("Content-Length", "")
            if length.isascii() and length.isdigit() and int(length) <= limit:
                self.rfile.read(int(length))
            self.close_connection = True
            return self._send(429, {"error": "demasiados_intentos"}, [("Retry-After", str(int(cfg.rate_window)))])
        try:
            status, payload, result, username, device = decide(ip, self._read_body(limit))
        except Exception as e:  # noqa: BLE001 - toda petición acaba con respuesta y con su línea de log
            status, payload, result = 500, {"error": "error_interno"}, f"internal_error({type(e).__name__})"
            username, device = "-", "-"
        # La tele del mando llama cada 10 s: sus vueltas sin novedad llenarían el log.
        if log_ok or status != 200 or result != "ok(0)":
            log.info("%s ip=%s user=%s device=%s result=%s", name, ip, username, json.dumps(device, ensure_ascii=False), result)
        if status == 401:
            time.sleep(max(0.0, cfg.fail_delay - (time.monotonic() - started)))
        headers = [("Retry-After", str(payload.get("retry_after") or int(cfg.rate_window)))] if status == 429 else []
        self._send(status, payload, headers)


@dataclass(frozen=True)
class Extension:
    """Lo que añade una capa propia que arranca con main(Extension(...)); por defecto, nada (docs/api.md, «Ampliarlo»)."""
    # Rutas POST de /onda/v1/ que no son de aquí: ruta -> decide(server, ip, cuerpo), como un decide de Handler._answer.
    # No pueden coincidir con las propias. Credenciales y límite los pone cada decide, p. ej. con _as_user.
    routes: Mapping[str, Callable[["Server", str, bytes], tuple[int, dict, str, str, str]]] = field(default_factory=dict)
    # Al final de make_server: su estado, o cambiar server.rules antes de que main arranque su hilo.
    setup: Callable[["Server"], None] = lambda server: None
    # Las medidas de Dispatcharr de un origen (stream_stats) antes de enseñarlas en sources.
    measured: Callable[[dict], dict] = lambda stats: stats

    def __post_init__(self) -> None:
        object.__setattr__(self, "routes", MappingProxyType(dict(self.routes)))  # lo validado no cambia después
        # Fuera de /onda/v1/ no tendrían CORS, y bajo el diferido, las grabaciones o una propia nunca se alcanzarían.
        if bad := [p for p in self.routes
                   if not p.startswith("/onda/v1/") or p.startswith((PATH_TIMESHIFT, PATH_RECORDING, PATH_REDUCED)) or p in OWN_PATHS]:
            raise ValueError(f"rutas de la extensión no válidas: {bad}")


class Server(ThreadingHTTPServer):
    """ThreadingHTTPServer con tope de conexiones simultáneas: las que sobran se cierran sin atender."""

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler], max_connections: int,
                 max_per_ip: int = 16) -> None:
        super().__init__(address, handler)
        self._slots = threading.BoundedSemaphore(max_connections)
        # Por IP de cliente (la de X-Forwarded-For: aquí todas las conexiones vienen del proxy), para que una sola no
        # ocupe todas las plazas.
        self._max_per_ip, self._per_ip, self._per_ip_lock = max_per_ip, {}, threading.Lock()

    def enter(self, key: str) -> bool:
        with self._per_ip_lock:
            n = self._per_ip.get(key, 0)
            if n >= self._max_per_ip:
                return False
            self._per_ip = {**self._per_ip, key: n + 1}
            return True

    def leave(self, key: str) -> None:
        with self._per_ip_lock:
            n = self._per_ip.get(key, 0) - 1
            self._per_ip = {k: v for k, v in self._per_ip.items() if k != key} if n <= 0 else {**self._per_ip, key: n}

    def process_request(self, request: socket.socket, client_address: tuple) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request: socket.socket, client_address: tuple) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def server_close(self) -> None:
        # Si falla el bind, TCPServer llama aquí antes de que make_server ponga las sesiones.
        if sessions := getattr(self, "sessions", None):
            sessions.close_all("apagado")
        if cache := getattr(self, "recordings", None):
            cache.close_all()
        if auto := getattr(self, "rules", None):
            auto.close()
        if org := getattr(self, "organizer", None):
            org.close()
        super().server_close()


def make_server(cfg: Config, host: str = "0.0.0.0", limiter: RateLimiter | None = None,
                extension: Extension | None = None) -> Server:
    server = Server((host, cfg.port), Handler, cfg.max_connections, cfg.max_connections_per_ip)
    server.cfg = cfg
    server.limiter = limiter or RateLimiter(cfg.rate_max, cfg.rate_window)
    server.release_limiter = RateLimiter(cfg.release_max, cfg.rate_window)
    server.now_limiter = RateLimiter(cfg.now_max, cfg.rate_window)
    server.report_limiter = RateLimiter(cfg.report_max, cfg.rate_window)
    server.sources_limiter = RateLimiter(cfg.sources_max, cfg.rate_window)
    server.source_limiter = RateLimiter(cfg.source_max, cfg.rate_window)
    server.good = GoodCredentials(GOOD_CREDENTIALS_TTL)
    server.sessions = timeshift.Sessions(cfg, released=lambda agents: wait_released(cfg, agents))
    server.reduced = reducido.Slots(cfg.reduced_max)
    server.recordings_limiter = RateLimiter(cfg.recordings_max, cfg.rate_window)
    server.record_limiter = RateLimiter(cfg.record_max, cfg.rate_window)
    server.recordings = grabaciones.Cache(cfg)
    server.creators = creadores.Creators(os.path.join(cfg.organizer_dir, creadores.FILE))
    server.remote_limiter = RateLimiter(cfg.remote_max, cfg.rate_window)
    server.remote = mando.Remote()
    server.rules = reglas.Auto(
        lambda m, p, b=None: _admin(cfg, m, p, b), cfg.rules_every,
        keep=timedelta(hours=cfg.rules_keep_hours), watching=server.recordings.watching,
        older=timedelta(days=cfg.recordings_keep_days) if cfg.recordings_keep_days > 0 else None,
    )
    server.organizer = None  # lo pone main: escribe en disco y habla con Dispatcharr en segundo plano
    server.organizer_off = "apagado_en_servidor"
    server.organizer_limiter = RateLimiter(cfg.organizer_max, cfg.rate_window)
    server.admin = None  # lo pone main, si hay carpeta de estado
    server.extension = extension or Extension()
    server.extension.setup(server)
    return server


def start_organizer(server: Server) -> None:
    cfg = server.cfg
    if not (cfg.api_key and cfg.organizer):
        log.info("organizador apagado%s", "" if cfg.api_key else " (sin DISPATCHARR_API_KEY)")
        return
    try:
        server.organizer = organizador.Organizer(
            lambda m, p, b=None: _admin(cfg, m, p, b), cfg.organizer_dir, cfg.organizer_config, cfg.organizer_hour,
            favorites=lambda: _favorites(cfg)[1], measured=server.extension.measured)
    except OSError as e:  # sin disco no hay histéresis: mejor no ordenar que ordenar a ciegas
        log.error("organizador apagado: su carpeta %s no se puede escribir (%s)", cfg.organizer_dir, e)
        server.organizer_off = "sin_carpeta"
        return
    threading.Thread(target=server.organizer.loop, daemon=True).start()
    log.info("organizador encendido: noche a las %02d:00 UTC", cfg.organizer_hour)


def start_admin(server: Server) -> None:
    cfg = server.cfg
    try:
        os.makedirs(cfg.organizer_dir, exist_ok=True)
        server.admin = admin.Tokens()
    except OSError as e:  # lo que se administra se guarda ahí
        log.error("admin apagado: su carpeta %s no se puede escribir (%s)", cfg.organizer_dir, e)


def main(extension: Extension | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", stream=sys.stdout)
    cfg = Config.from_env()
    log.info("onda-home %s escuchando en :%d, dispatcharr=%s", cfg.version, cfg.port, cfg.dispatcharr_url)
    try:
        timeshift.clean_dir(cfg.timeshift_dir)
    except OSError as e:  # sin su carpeta el diferido da 500, pero lo demás sigue
        log.error("timeshift sin carpeta %s: %s", cfg.timeshift_dir, e)
    try:
        timeshift.clean_dir(cfg.grabaciones_dir)  # troceos de antes del reinicio, quizá a medias
    except OSError as e:
        log.error("grabaciones sin carpeta %s: %s", cfg.grabaciones_dir, e)
    server = make_server(cfg, extension=extension)
    if cfg.api_key:  # sin la clave de admin no hay grabaciones que borrar
        threading.Thread(target=server.rules.loop, daemon=True).start()
    start_admin(server)
    start_organizer(server)
    server.serve_forever()


if __name__ == "__main__":
    main()
