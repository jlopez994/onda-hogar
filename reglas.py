"""Mantenimiento de las grabaciones: borra lo grabado con un aviso al poco de acabar.

Lo grabado con un aviso de la app (`onda_temp`) es temporal: se borra solo unas horas después de acabar el evento.
Con `RECORDINGS_KEEP_DAYS` (apagado por defecto) también se borra lo grabado a mano esos días después de acabar.
Lo que alguien pide conservar no se toca nunca: sus ids van en un ajuste propio de Dispatcharr
(`onda_reglas`, clave `keep`), porque este servicio no tiene disco, Dispatcharr no deja cambiar una grabación terminada
y a las demás les vuelve a sumar los márgenes.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable

import grabaciones

log = logging.getLogger("onda-home")

KEY = "onda_reglas"
TEMP_MARK = "onda_temp"
# Tras una pasada fallida (Dispatcharr arrancando) no se espera la pausa entera.
RETRY = 60.0


class Upstream(Exception):
    """Dispatcharr contestó algo inesperado."""


def _props(rec: dict) -> dict:
    return rec.get("custom_properties") if isinstance(rec.get("custom_properties"), dict) else {}


def temporary(rec: dict, kept: frozenset[int] | set[int] = frozenset()) -> bool:
    """La programó un aviso y nadie ha pedido conservarla (`kept`): se borra sola al poco de acabar su evento."""
    return bool(_props(rec).get(TEMP_MARK)) and rec.get("id") not in kept


def expired(recordings: list, now: datetime, keep: timedelta, kept: frozenset[int] | set[int] = frozenset(),
            older: timedelta | None = None) -> list[int]:
    """Las grabaciones que ya toca borrar, si no se están grabando: las temporales `keep` después de acabar y, con
    `older`, cualquiera `older` después. Las conservadas (`kept`) nunca salen aquí."""
    out = []
    for r in recordings:
        if not (isinstance(r, dict) and type(r.get("id")) is int):
            continue
        end = grabaciones.program_times(r)[1]
        if not end or r["id"] in kept or grabaciones.status_of(r, now)[0] == "recording":
            continue
        if temporary(r, kept) and end + keep < now or older is not None and end + older < now:
            out.append(r["id"])
    return out


class Auto:
    """El planificador: borra lo temporal que ya pasó. `api(método, ruta, cuerpo)` habla con Dispatcharr;
    `watching(id)` dice si alguien ha visto esa grabación hace poco (no se borra)."""

    def __init__(self, api: Callable, every: float = 600.0, keep: timedelta = timedelta(hours=3),
                 watching: Callable[[int], bool] = lambda rid: False, older: timedelta | None = None) -> None:
        self._api, self._every, self.keep, self._watching, self.older = api, every, keep, watching, older
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()

    def temp(self, rec: dict, kept: set[int]) -> bool:
        """Se borrará sola si nadie la conserva: la de un aviso y, con borrado por días, cualquiera."""
        return rec.get("id") not in kept and (temporary(rec, kept) or self.older is not None)

    def _setting(self) -> dict | None:
        found = self._api("GET", "/api/core/settings/")
        # Una respuesta rara no es «sin ajuste»: daría por no conservada ninguna.
        if not isinstance(found, list):
            raise Upstream("ajustes inesperados")
        return next((x for x in found if isinstance(x, dict) and x.get("key") == KEY), None)

    @staticmethod
    def _kept_of(setting: dict | None) -> set[int]:
        value = (setting or {}).get("value")
        keep = value.get("keep") if isinstance(value, dict) else None
        return {x for x in keep if type(x) is int} if isinstance(keep, list) else set()

    def _put(self, cur: dict | None, kept: set[int]) -> None:
        value = {"keep": sorted(kept)}
        if cur is None:
            self._api("POST", "/api/core/settings/", {"key": KEY, "name": "Onda: grabaciones conservadas", "value": value})
        else:
            self._api("PATCH", f"/api/core/settings/{cur['id']}/", {"value": value})

    def kept(self) -> set[int]:
        """Los ids de las grabaciones temporales que alguien pidió conservar."""
        return self._kept_of(self._setting())

    def conserve(self, rid: int) -> bool:
        """Esa grabación ya no se borra sola; False si no existe. Con el candado de la pasada: no la borra a medias."""
        with self._lock:
            rec = next((r for r in self._recordings() if r.get("id") == rid), None)
            if rec is None:
                return False
            cur = self._setting()
            kept = self._kept_of(cur)
            if self.temp(rec, kept):
                self._put(cur, self._kept_of(cur) | {rid})
            return True

    def _recordings(self) -> list[dict]:
        recs = self._api("GET", "/api/channels/recordings/")
        # Una respuesta rara no es «no hay ninguna»: daría por borrado todo lo conservado.
        if not isinstance(recs, list):
            raise Upstream("grabaciones inesperadas")
        return [r for r in recs if isinstance(r, dict)]

    def run(self) -> None:
        """Una pasada: borra lo temporal que ya pasó."""
        with self._lock:
            cur = self._setting()
            value = (cur or {}).get("value")
            # Con el ajuste ilegible no se sabe qué se pidió conservar: no se borra nada.
            if cur is None or isinstance(value, dict) and isinstance(value.get("keep", []), list):
                self._sweep(cur)

    def _sweep(self, cur: dict | None) -> None:
        recs, now, kept = self._recordings(), datetime.now(timezone.utc), self._kept_of(cur)
        # Lo conservado que ya se borró (desde la app o desde Dispatcharr) no se apunta para siempre. Una lista vacía
        # puede ser Dispatcharr arrancando: olvidarlo ahora sería borrarlo en la siguiente pasada.
        if recs and (gone := kept - {r.get("id") for r in recs}):
            self._put(cur, kept - gone)
        for rid in expired(recs, now, self.keep, kept, self.older):
            if self._watching(rid):
                continue  # alguien la está viendo: en la siguiente pasada
            try:
                self._api("DELETE", f"/api/channels/recordings/{rid}/")
            except Exception as e:  # una que no se deja borrar no frena las demás; se reintenta en la siguiente pasada
                log.warning("grabaciones: no se pudo borrar la %d (%s)", rid, str(e) or type(e).__name__)
                continue
            log.info("grabaciones: borrada la %d", rid)

    def loop(self) -> None:
        """Al arrancar y cada `every` segundos; tras una pasada fallida, antes."""
        while not self._stop.is_set():
            wait = self._every
            try:
                self.run()
            except Exception as e:  # el hilo no muere por un Dispatcharr caído o una respuesta rara
                log.warning("grabaciones: pasada fallida (%s)", str(e) or type(e).__name__)
                wait = min(wait, RETRY)
            self._wake.wait(wait)
            self._wake.clear()

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
