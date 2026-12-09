"""Administración del servidor desde la app: quién puede (los admins de Dispatcharr) y sus permisos temporales.

Detalle en docs/api.md («Administración desde la app»).
"""
from __future__ import annotations

import hashlib
import ipaddress
import secrets
import threading
import time
from collections.abc import Callable

# user_level de Dispatcharr desde el que es admin (su permiso IsAdmin).
ADMIN_LEVEL = 10
TOKEN_TTL = 12 * 3600.0
MAX_TOKENS = 256
# Casa o VPN, como los extras por http en las apps (onda-web docs/hogar.md); con el propio equipo.
HOME = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "127.0.0.0/8", "::1/128", "fc00::/7"))


def is_admin(user: dict) -> bool:
    level = user.get("user_level")
    return type(level) is int and level >= ADMIN_LEVEL


def home(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    a = getattr(a, "ipv4_mapped", None) or a
    return any(a in n for n in HOME)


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
