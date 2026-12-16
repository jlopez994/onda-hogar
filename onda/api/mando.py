"""Mando a distancia: el móvil manda órdenes a una tele con Onda abierta, sea cual sea el usuario de cada uno.

La tele llama a `report` en bucle (con espera larga) contando lo que tiene puesto, y se lleva las órdenes pendientes. El
móvil lista las teles vistas hace poco y les deja órdenes. Todo en memoria: un reinicio solo pierde órdenes de segundos.
"""
from __future__ import annotations

import re
import threading
import time
import unicodedata
from collections import deque
from dataclasses import dataclass, field
from typing import Callable

KINDS = {"lg", "androidtv", "appletv"}
ACTIONS = {"tune", "zap", "toggle", "play", "pause", "seek", "live", "stop", "volume", "reload", "direct", "timeshift", "source", "focus", "layout"}
# Una tele que no ha llamado en este rato está apagada o con Onda cerrada.
ONLINE_S = 30.0
# Una orden que la tele no recoge en este rato ya no tiene sentido («pausa» de hace un minuto).
ORDER_TTL_S = 15.0
MAX_ORDERS = 20
MAX_TVS = 256
MAX_TVS_PER_USER = 8


class Invalid(Exception):
    pass


def _text(v: object, limit: int) -> str | None:
    if v is None:
        return None
    if not isinstance(v, str):
        raise Invalid("texto")
    clean = "".join(c for c in v if unicodedata.category(c)[0] != "C").strip()
    return clean[:limit] or None


def _int(v: object, lo: int, hi: int) -> int:
    if type(v) is not int or not lo <= v <= hi:  # type(): fuera los bool
        raise Invalid("número")
    return v


VIAS = {"ts", "diferido", "grabacion"}
LAYOUTS = {"pip", "split"}
MAX_WINDOWS = 3
RESOLUTION_RE = re.compile(r"[1-9][0-9]{1,4}x[1-9][0-9]{1,4}")


def _num(v: object, hi: float) -> float | None:
    """Un número entre 0 y `hi`; lo demás (lo que aún no sabe, o una lectura rara del reproductor), None: es solo para
    enseñarlo y no puede dejar a la tele fuera del mando."""
    if type(v) not in (int, float) or not 0 <= v <= hi:  # type(): fuera los bool
        return None
    return round(float(v), 1)


def clean_stats(raw: object) -> dict:
    """Lo que el reproductor de la tele mide, como en su pantalla Señal. `via` es obligatorio; una cifra que aún no tiene
    o que no vale, None. Los textos van saneados y recortados como los del estado."""
    if not isinstance(raw, dict):
        raise Invalid("stats")
    if not isinstance(raw.get("via"), str) or raw["via"] not in VIAS:  # una lista u objeto no es hashable
        raise Invalid("via")
    res = raw.get("resolution")
    dropped = raw.get("dropped")
    return {
        "via": raw["via"],
        "resolution": res if isinstance(res, str) and RESOLUTION_RE.fullmatch(res) else None,
        "fps": _num(raw.get("fps"), 240),
        "dropped": dropped if type(dropped) is int and 0 <= dropped <= 10**9 else None,
        "buffer_s": _num(raw.get("buffer_s"), 7200),
        "kbps": _num(raw.get("kbps"), 1_000_000),
        "video": _text(v, 40) if isinstance(v := raw.get("video"), str) else None,
        "audio": _text(a, 40) if isinstance(a := raw.get("audio"), str) else None,
    }


def clean_mosaic(raw: object) -> dict | None:
    """Varios canales a la vez en la tele: cuántas ventanas, cuál tiene el foco y cómo se ven. Sin mosaico, o con algo que
    no vale, None: es solo para enseñarlo y no puede dejar a la tele fuera del mando."""
    if not isinstance(raw, dict):
        return None
    windows, focus, layout = raw.get("windows"), raw.get("focus"), raw.get("layout")
    if type(windows) is not int or not 2 <= windows <= MAX_WINDOWS or type(focus) is not int or not 0 <= focus < windows:
        return None
    if not isinstance(layout, str) or layout not in LAYOUTS:
        return None
    return {"windows": windows, "focus": focus, "layout": layout}


def clean_state(raw: object) -> dict:
    """Lo que la tele cuenta de sí misma, recortado a lo que el móvil enseña."""
    if not isinstance(raw, dict):
        raise Invalid("estado")
    channel = raw.get("channel")
    behind = raw.get("behind_s", 0)
    if not isinstance(behind, (int, float)) or isinstance(behind, bool) or not 0 <= behind <= 86400:
        raise Invalid("behind_s")
    return {
        "channel": None if channel is None else _int(channel, 1, 99999),
        "name": _text(raw.get("name"), 120),
        "title": _text(raw.get("title"), 200),
        "paused": raw.get("paused") is True,
        "behind_s": round(float(behind)),
        # None: tele que no lo cuenta, y el móvil no ofrece cambiarlo.
        "direct": raw["direct"] if isinstance(raw.get("direct"), bool) else None,
        "stats": clean_stats(raw.get("stats")),
        "mosaic": clean_mosaic(raw.get("mosaic")),
    }


def clean_order(raw: dict) -> dict:
    """La orden del móvil, solo con los campos de su acción."""
    action = raw.get("action")
    if action not in ACTIONS:
        raise Invalid("action")
    order: dict = {"action": action}
    if action in ("tune", "source"):  # source: el móvil ya cambió el origen de ese canal y la tele lo reabre si hace falta
        order["channel"] = _int(raw.get("channel"), 1, 99999)
    elif action in ("zap", "volume", "focus"):
        order["delta"] = _int(raw.get("delta"), -10, 10)
    elif action == "seek":
        order["seconds"] = _int(raw.get("seconds"), -3600, 3600)
    return order


@dataclass
class _Tv:
    name: str
    kind: str
    state: dict
    seen: float
    orders: deque = field(default_factory=lambda: deque(maxlen=MAX_ORDERS))
    waiter: int = 0  # la espera más reciente: una anterior que siga colgada vuelve sin órdenes


class Remote:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._cv = threading.Condition()
        self._tvs: dict[tuple[str, str], _Tv] = {}
        self._seq = 0

    def report(self, user: str, device: str, name: str | None, kind: str, state: dict, wait: float) -> list[dict]:
        """La tele cuenta lo que tiene puesto y se lleva sus órdenes; sin ninguna, espera hasta `wait` s a que llegue."""
        if not isinstance(kind, str) or kind not in KINDS:
            raise Invalid("kind")
        key = (user, device)
        with self._cv:
            now = self._clock()
            if key not in self._tvs:
                self._tvs = {k: t for k, t in self._tvs.items() if now - t.seen < ONLINE_S}
                # Por usuario: uno solo no debe poder llenar el tope de todos.
                if len(self._tvs) >= MAX_TVS or sum(u == user for u, _ in self._tvs) >= MAX_TVS_PER_USER:
                    raise Invalid("demasiadas teles")
            tv = self._tvs.get(key)
            if tv is None:
                tv = self._tvs[key] = _Tv(name or device, kind, state, now)
            tv.name, tv.kind, tv.state, tv.seen = name or device, kind, state, now
            if wait > 0:  # solo contar el estado no suelta la espera: la tele tardaría 2 s en volver a escuchar
                self._seq += 1
                tv.waiter = self._seq
                self._cv.notify_all()  # la espera anterior de esta tele, si sigue colgada, se suelta
            me = tv.waiter
            deadline = now + wait
            while True:
                fresh = [o for t, o in tv.orders if self._clock() - t < ORDER_TTL_S]
                if fresh or tv.waiter != me:
                    if tv.waiter == me:
                        tv.orders.clear()
                    return fresh if tv.waiter == me else []
                left = deadline - self._clock()
                if left <= 0:
                    return []
                self._cv.wait(left)
                tv.seen = self._clock()  # esperando también cuenta como encendida

    def _online(self, now: float) -> dict[str, _Tv]:
        """Cada tele encendida una vez aunque haya entrado con dos usuarios: vale la que llamó la última."""
        out: dict[str, _Tv] = {}
        for (_, dev), t in self._tvs.items():
            if now - t.seen < ONLINE_S and (dev not in out or t.seen > out[dev].seen):
                out[dev] = t
        return out

    def users(self) -> set[str]:
        """Usuarios con alguna tele encendida: el mando deja tocar el origen de lo que ven."""
        now = self._clock()
        with self._cv:
            return {u for (u, _), t in self._tvs.items() if now - t.seen < ONLINE_S}

    def tvs(self) -> list[dict]:
        """Todas las teles encendidas, de cualquier usuario: en casa cualquiera maneja cualquier tele."""
        now = self._clock()
        with self._cv:
            return [
                {"device": dev, "name": t.name, "kind": t.kind, "state": t.state, "seen_s": round(now - t.seen)}
                for dev, t in sorted(self._online(now).items(), key=lambda kv: kv[1].name)
            ]

    def order(self, device: str, order: dict) -> bool:
        """Deja la orden a esa tele; False si no está encendida."""
        with self._cv:
            tv = self._online(self._clock()).get(device)
            if tv is None:
                return False
            tv.orders.append((self._clock(), order))
            self._cv.notify_all()
            return True
