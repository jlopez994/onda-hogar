"""Administración del servidor desde la app: PIN, permisos temporales y límite de intentos.

Cómo se pone, se cambia y se recupera el PIN: README («Tu servidor») y docs/api.md («Administración»). El PIN solo se
guarda como hash, en `admin.json` de la carpeta de estado, y nunca va al log salvo el generado, una vez.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable

log = logging.getLogger("onda-home")
FILE = "admin.json"
MIN_DIGITS, MAX_DIGITS = 6, 32
ITERATIONS = 200_000
TOKEN_TTL = 12 * 3600.0
MAX_TOKENS = 256
MAX_FAILS = 5
BLOCK = 900.0
# Casa o VPN, como los extras por http en las apps (onda-web docs/hogar.md); con el propio equipo.
HOME = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "127.0.0.0/8", "::1/128", "fc00::/7"))


def valid_pin(pin: object) -> bool:
    return isinstance(pin, str) and MIN_DIGITS <= len(pin) <= MAX_DIGITS and pin.isascii() and pin.isdigit()


def hash_pin(pin: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${salt.hex()}${digest.hex()}"


def check_pin(pin: str, stored: str) -> bool:
    try:
        algo, rounds, salt, digest = stored.split("$")
        got = hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), int(rounds))
    except ValueError:
        return False
    return algo == "pbkdf2_sha256" and hmac.compare_digest(got.hex(), digest)


def home(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    a = getattr(a, "ipv4_mapped", None) or a
    return any(a in n for n in HOME)


def resolve(stored: dict | None, env_pin: str) -> tuple[dict, str | None]:
    """El registro que manda y, si hay que generarlo, el PIN nuevo (para escribirlo una vez en el log).

    Un `ADMIN_PIN` nuevo o distinto del que se vio la última vez manda; si no ha cambiado, manda lo guardado (que pudo
    cambiarse desde la app). Sin nada, se genera uno."""
    if env_pin and not (stored and stored.get("variable") and check_pin(env_pin, stored["variable"])):
        return {"pin": hash_pin(env_pin), "origen": "variable", "variable": hash_pin(env_pin)}, None
    if stored and isinstance(stored.get("pin"), str):
        return stored, None
    pin = f"{secrets.randbelow(10 ** 8):08d}"
    return {"pin": hash_pin(pin), "origen": "generado", "variable": None}, pin


class Lockout:
    """Tras MAX_FAILS fallos seguidos de una misma clave (aparato, IP o usuario), BLOCK s sin probar. El intento se
    reserva antes de comparar: en paralelo tampoco pasan más."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._keys: dict[str, dict] = {}
        self._lock = threading.Lock()

    def attempt(self, keys: tuple[str, ...]) -> float:
        """0 si se puede probar (y queda reservado); si no, los segundos que faltan."""
        now = self._clock()
        with self._lock:
            if len(self._keys) > 4096:
                self._keys = {k: e for k, e in self._keys.items() if e["until"] > now or now - e["last"] < BLOCK}
            entries = [self._keys.setdefault(k, {"count": 0, "last": now, "until": 0.0}) for k in keys]
            for e in entries:
                if now - e["last"] >= BLOCK and e["until"] <= now:
                    e["count"] = 0
            if (wait := max(e["until"] for e in entries) - now) > 0:
                return wait
            if any(e["count"] >= MAX_FAILS for e in entries):
                return BLOCK  # los que faltan por contestar ya llenan el cupo
            for e in entries:
                e["count"] += 1
                e["last"] = now
            return 0.0

    def done(self, keys: tuple[str, ...], ok: bool) -> None:
        now = self._clock()
        with self._lock:
            for k in keys:
                e = self._keys[k]
                if ok:
                    e["count"] = 0
                elif e["count"] >= MAX_FAILS:
                    e.update(count=0, until=now + BLOCK)


class Tokens:
    """Permisos temporales en memoria, solo su hash, ligados a usuario y aparato: un reinicio los anula."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._by_hash: dict[bytes, tuple[str, str, float]] = {}
        self._lock = threading.Lock()

    def issue(self, user: str, device: str) -> str:
        token = secrets.token_urlsafe(32)
        now = self._clock()
        with self._lock:
            self._by_hash = {h: v for h, v in self._by_hash.items() if v[2] > now}
            while len(self._by_hash) >= MAX_TOKENS:
                del self._by_hash[min(self._by_hash, key=lambda h: self._by_hash[h][2])]
            self._by_hash[hashlib.sha256(token.encode()).digest()] = (user, device, now + TOKEN_TTL)
        return token

    def valid(self, token: object, user: str, device: str) -> bool:
        if not isinstance(token, str) or len(token) > 128:
            return False
        with self._lock:
            found = self._by_hash.get(hashlib.sha256(token.encode()).digest())
        return found is not None and found[0] == user and found[1] == device and found[2] > self._clock()

    def revoke_all(self) -> None:
        with self._lock:
            self._by_hash.clear()


class Admin:
    """El PIN de la carpeta de estado, sus permisos y su límite de intentos. OSError si la carpeta no se puede escribir."""

    def __init__(self, folder: str, env_pin: str = "", clock: Callable[[], float] = time.monotonic) -> None:
        self._path = os.path.join(folder, FILE)
        self.lockout, self.tokens = Lockout(clock), Tokens(clock)
        self._lock = threading.Lock()
        try:
            with open(self._path, encoding="utf-8") as f:
                stored = json.load(f)
        except FileNotFoundError:
            stored = None
        except ValueError:
            log.error("admin: %s ilegible: se vuelve a poner el PIN", self._path)
            stored = None
        self._record, generated = resolve(stored if isinstance(stored, dict) else None, env_pin)
        if self._record is not stored:
            self._save(self._record)
        if generated:
            log.warning("admin: PIN de administración generado: %s (cámbialo en la app, Ajustes → «Tu servidor»)", generated)

    def _save(self, record: dict) -> None:
        tmp = f"{self._path}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(record, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self._path)

    def check(self, pin: str) -> bool:
        with self._lock:
            stored = self._record["pin"]
        return check_pin(pin, stored)

    def change(self, pin: str) -> None:
        """Guarda el PIN nuevo (manda sobre ADMIN_PIN mientras esta no cambie) y anula los permisos. OSError si no se puede."""
        with self._lock:
            record = {**self._record, "pin": hash_pin(pin), "origen": "app"}
            self._save(record)
            self._record = record
        self.tokens.revoke_all()
