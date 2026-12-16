"""Quién programó cada grabación desde Onda: solo esa persona o un admin de Dispatcharr la pueden borrar.

Dispatcharr no guarda quién la programa, así que se apunta aquí, en un JSON de la carpeta de estado ({id: usuario}).
Lo programado desde Dispatcharr o antes de existir esto no tiene creador: solo lo borra un admin.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Iterable

from onda.canales.organizador import save_state

FILE = "grabaciones.json"

log = logging.getLogger("onda-home")


def load(path: str) -> dict[int, str]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log.error("grabaciones: %s ilegible (%s): sin creadores, solo los admins podrán borrar", path, e)
        return {}
    if not isinstance(data, dict):
        return {}
    return {int(k): v for k, v in data.items() if isinstance(k, str) and k.isascii() and k.isdigit() and isinstance(v, str)}


class Creators:
    """Creador de cada grabación, en memoria y en disco. Si no se puede guardar, se sigue en memoria y se avisa."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._by_id = load(path)

    def of(self, rid: object) -> str | None:
        with self._lock:
            return self._by_id.get(rid) if type(rid) is int else None

    def add(self, rid: int, user: str) -> None:
        with self._lock:
            self._by_id = {**self._by_id, rid: user}
            self._save()

    def drop(self, rid: int) -> None:
        with self._lock:
            if rid in self._by_id:
                self._by_id = {k: v for k, v in self._by_id.items() if k != rid}
                self._save()

    def keep(self, existing: Iterable[object]) -> None:
        """Olvida las que ya no existen (borradas desde la app, por la limpieza o desde Dispatcharr)."""
        alive = set(existing)
        with self._lock:
            if alive >= self._by_id.keys():
                return
            self._by_id = {k: v for k, v in self._by_id.items() if k in alive}
            self._save()

    def _save(self) -> None:
        try:
            save_state(self._path, {str(k): v for k, v in self._by_id.items()})
        except OSError as e:
            log.error("grabaciones: no se pudo guardar %s (%s)", os.path.basename(self._path), e)
