"""Quién pide y cuánto puede pedir: las credenciales de cada petición y los límites por IP y por cuenta."""
import hashlib
import ipaddress
import json
import logging
import re
import threading
import time
import urllib.parse
from collections import deque
from collections.abc import Callable

from onda.comun import admin
from onda.comun.ajustes import Config
from onda.comun.dispatcharr import UpstreamError, check_credentials, users

log = logging.getLogger("onda-home")

REDUCED_RE = re.compile(r"([0-9]{1,10})\.ts")
STREAM_RE = re.compile(r"([0-9]{1,10})\.m3u8")
# El reproductor puede repedir la URL con credenciales en cada refresco de la lista (cada ~2 s).
GOOD_CREDENTIALS_TTL = 300.0
# Cuánto se recuerda que una cuenta entró desde una IP: un ataque a la cuenta no echa a los aparatos de siempre.
KNOWN_IP_TTL = 30 * 86400.0
# Va en rutas (diferido, grabaciones) y en el log: sin '/' ni punto inicial.
USER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,149}")
DEVICE_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
MAX_PASSWORD = 256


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


class PasswordLimiter:
    """Intentos de contraseña: por IP y, sumando todas las IP, por cuenta. La IP desde la que esa cuenta ya entró
    solo tiene el límite por IP; se exime la IP y no la contraseña, que delataría cuál es la buena."""

    def __init__(self, ip_max: int, user_max: int, window: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._ips, self._users = RateLimiter(ip_max, window, clock), RateLimiter(user_max, window, clock)
        self._clock = clock
        self._known: dict[tuple[str, str], float] = {}
        self._lock = threading.Lock()

    def _is_known(self, ip: str, username: str) -> bool:
        with self._lock:
            return self._known.get((rate_key(ip), username), 0.0) > self._clock()

    def take(self, ip: str, username: str) -> list[tuple[RateLimiter, str]] | None:
        """Reserva un intento, o None si no quedan. Lo reservado se devuelve con undo o accepted."""
        if not self._ips.allow(ip):
            return None
        if self._is_known(ip, username):
            return [(self._ips, ip)]
        if not self._users.allow(username):
            self._ips.undo(ip)  # no llegó a probar nada: que no gaste el cupo de los demás de su casa
            return None
        return [(self._ips, ip), (self._users, username)]

    def undo(self, taken: list[tuple[RateLimiter, str]]) -> None:
        for limiter, key in taken:
            limiter.undo(key)

    def accepted(self, ip: str, username: str, taken: list[tuple[RateLimiter, str]]) -> None:
        self.undo(taken)
        now = self._clock()
        with self._lock:
            if len(self._known) > 1024:
                self._known = {k: t for k, t in self._known.items() if t > now}
            self._known[(rate_key(ip), username)] = now + KNOWN_IP_TTL


class GoodCredentials:
    """Credenciales que ya aceptó Dispatcharr, durante `ttl` s. Guarda un hash, no la contraseña.
    Van con su IP: valen sin pasar por el límite, y desde otra servirían para probar contraseñas sin tope."""

    def __init__(self, ttl: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl, self._clock = ttl, clock
        self._until: dict[tuple[str, str, bytes], float] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(ip: str, username: str, password: str) -> tuple[str, str, bytes]:
        return rate_key(ip), username, hashlib.sha256(password.encode()).digest()

    def ok(self, ip: str, username: str, password: str) -> bool:
        with self._lock:
            return self._until.get(self._key(ip, username, password), 0.0) > self._clock()

    def add(self, ip: str, username: str, password: str) -> None:
        now = self._clock()
        with self._lock:
            if len(self._until) > 1024:
                self._until = {k: t for k, t in self._until.items() if t > now}
            self._until[self._key(ip, username, password)] = now + self._ttl


def ids_of(raw: bytes, *keys: str) -> list[int | None]:
    """Enteros positivos del cuerpo, o None si faltan o no lo son; lo demás lo valida parse_request."""
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    values = [data.get(k) if isinstance(data, dict) else None for k in keys]
    return [v if type(v) is int and 0 < v < 2**31 else None for v in values]  # type(): fuera los bool


def as_user(
    cfg: Config, limiter: PasswordLimiter, side_limiter: RateLimiter | None, ip: str, raw: bytes,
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
    if (taken := limiter.take(ip, username)) is None:
        return 429, {"error": "demasiados_intentos"}, "rate_limited", username, device
    try:
        valid = check_credentials(cfg, username, parsed[1])
    except UpstreamError as e:
        limiter.undo(taken)
        return 502, {"error": "dispatcharr_no_disponible"}, f"upstream_error({e})", username, device
    if not valid:
        return 401, {"error": "credenciales_invalidas"}, "bad_credentials", username, device
    limiter.accepted(ip, username, taken)
    try:
        payload, result, *status = act(cfg, username)
    except UpstreamError as e:
        return 502, {"error": "dispatcharr_no_disponible"}, f"upstream_error({e})", username, device
    except Rejected as e:
        return e.status, {"error": e.error, **e.extra}, e.error, username, device
    return (status[0] if status else 200), payload, result, username, device


def is_admin(cfg: Config, user: str) -> bool:
    found = users(cfg, {user}).get(user)
    return found is not None and admin.is_admin(found)


def printable(text: str) -> str:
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
    device = printable(device)[:64] or "-"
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
    if not (USER_RE.fullmatch(username) and 0 < len(password) <= MAX_PASSWORD and DEVICE_RE.fullmatch(device)):
        return None
    return username, password, device, int(m.group(1))


def asks_audios(query: str) -> bool:
    """¿El cliente pide los audios por separado? Solo quien lo sabe: las apps de antes leen index.m3u8 ellas mismas."""
    return urllib.parse.parse_qs(query).get("audios") == ["1"]


def audio_asked(query: str) -> int | None:
    """El audio pedido en ?audio=N (0 a 99), o None."""
    n = urllib.parse.parse_qs(query).get("audio", [""])[0]
    return int(n) if n.isascii() and n.isdigit() and len(n) <= 2 else None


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


def url_credentials(
    cfg: Config, limiter: PasswordLimiter, good: GoodCredentials, ip: str, username: str, password: str,
) -> tuple[int, dict, str] | None:
    """Credenciales de una URL de reproducción: None si son buenas; si no, (status, payload, resultado)."""
    if good.ok(ip, username, password):
        return None
    # Como release: se reserva el intento y se devuelve si no era un fallo de contraseña.
    if (taken := limiter.take(ip, username)) is None:
        return 429, {"error": "demasiados_intentos"}, "rate_limited"
    try:
        valid = check_credentials(cfg, username, password)
    except UpstreamError as e:
        limiter.undo(taken)
        return 502, {"error": "dispatcharr_no_disponible"}, f"upstream_error({e})"
    if not valid:
        return 401, {"error": "credenciales_invalidas"}, "bad_credentials"
    limiter.accepted(ip, username, taken)
    good.add(ip, username, password)
    return None
