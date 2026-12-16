"""El organizador: mide los orígenes que se ven y cada noche ordena, completa y limpia los canales de Dispatcharr.

Qué hace y cómo se apaga: README y docs/api.md («Organizador»). La lógica está en origenes.py y clasificar.py; aquí
solo se lee Dispatcharr, se llama a esa lógica y se escribe. Lo aprendido va a `estado.json` de su carpeta.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.parse
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from onda.canales import clasificar, numeracion, origenes

log = logging.getLogger("onda-home")
STATE_FILE = "estado.json"
# La configuración guardada desde la app; manda sobre organizador.toml.
CONFIG_FILE = "organizador.json"
# /proxy/ts/status es barato (Redis): cada 15 s se ve un cambio de origen antes de que la app salga y vuelva a entrar.
POLL = 15.0
SAVE_EVERY = 300.0
PAGE = 500
# Un cambio pedido desde /source se ve en la siguiente muestra, o tras la noche si coincide con ella.
CHOSEN_TTL = 900.0
# «Ordenar ahora» como mucho cada 15 min: una pasada pagina todos los canales y streams de Dispatcharr.
RUN_EVERY = 900.0
CHANGES_KEPT = 20
# Reagrupar aplica la vista previa que vio la app, si es de hace menos de esto.
PREVIEW_TTL = 600.0


class Busy(Exception):
    """Ya hay una pasada en marcha."""


class TooSoon(Exception):
    """La última pasada empezó hace menos de RUN_EVERY."""


class Stale(Exception):
    """Reagrupar o numerar sin una vista previa vigente con ese id."""


class NothingToUndo(Exception):
    """Deshacer la numeración sin una que deshacer."""


def read_config(folder: str, toml_path: str) -> tuple[dict, str]:
    """La configuración que manda y de dónde sale: `app` (la guardada desde la app), `fichero` (organizador.toml) o
    `ninguna`. ValueError si la que manda no vale."""
    try:
        with open(os.path.join(folder, CONFIG_FILE), encoding="utf-8") as f:
            return clasificar.config_from(json.load(f)), "app"
    except FileNotFoundError:
        pass
    try:
        with open(toml_path, encoding="utf-8") as f:
            return clasificar.read_toml(f.read()), "fichero"
    except FileNotFoundError:
        return clasificar.config_from({}), "ninguna"


def write_config(folder: str, data: object) -> dict:
    """Valida y guarda la configuración de la app. ValueError si no vale; OSError si no se puede guardar."""
    conf = clasificar.config_from(data)
    save_state(os.path.join(folder, CONFIG_FILE), conf)
    return conf


def provider_groups(api: Callable) -> list[str]:
    """Los grupos de Dispatcharr con streams de algún proveedor: los que la app ofrece para juntar."""
    groups = listing(api, "/api/channels/groups/")
    return sorted({g["name"] for g in groups if isinstance(g.get("name"), str) and g["name"].strip() and sum(
        a.get("stream_count") or 0 for a in g.get("m3u_accounts") or [] if isinstance(a, dict)) > 0}, key=str.casefold)


def listing(api: Callable, path: str) -> list:
    """Una lista de la API de Dispatcharr, página a página (la de streams no cabe de una vez en lo que lee _admin)."""
    out, sep = [], "&" if "?" in path else "?"
    path = f"{path}{sep}page_size={PAGE}"
    for _ in range(1000):
        page = api("GET", path)
        if isinstance(page, list):
            return out + page
        rows = page.get("results") if isinstance(page, dict) else None
        if not isinstance(rows, list):
            raise ValueError(f"lista inesperada en {path.split('?')[0]}")
        out += [x for x in rows if isinstance(x, dict)]
        if not page.get("next"):
            return out
        path = urllib.parse.urlsplit(page["next"])._replace(scheme="", netloc="").geturl()
    raise ValueError(f"demasiadas páginas en {path.split('?')[0]}")


def load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError) as e:
        log.error("organizador: %s ilegible (%s): se aparta como .roto y se empieza de cero", path, e)
        try:
            os.replace(path, f"{path}.roto")
        except OSError:
            pass
        data = {}
    data = data if isinstance(data, dict) else {}
    def dicts(v: object) -> dict:
        return {k: x for k, x in v.items() if isinstance(x, dict)} if isinstance(v, dict) else {}
    return {"origenes": dicts(data.get("origenes")), "canales": dicts(data.get("canales")),
            "iconos": [x for x in data.get("iconos") or [] if type(x) is int],
            "iconos_epg": [x for x in data.get("iconos_epg") or [] if type(x) is int],
            "noche": data.get("noche") if isinstance(data.get("noche"), str) else "",
            # Sin `rebaja` (estado de antes), la última noche ya rebajó.
            "rebaja": next((x for x in (data.get("rebaja"), data.get("noche")) if isinstance(x, str)), ""),
            "encendido": data.get("encendido") is not False,
            # Los números de antes de la última numeración, para deshacerla: {id: {uuid, numero}}.
            "numeracion": n if isinstance(n := data.get("numeracion"), dict) and _num(n.get("at"))
            and isinstance(n.get("plantilla"), str) and isinstance(n.get("antes"), dict)
            and all(isinstance(x, dict) and type(x.get("a")) is int for x in n["antes"].values()) else None,
            "ultima": data.get("ultima") if isinstance(data.get("ultima"), dict) and _num(data["ultima"].get("at")) else None,
            "cambios": [x for x in data.get("cambios") or [] if isinstance(x, dict) and _num(x.get("at"))][:CHANGES_KEPT]}


def _num(v: object) -> float | None:
    return float(v) if type(v) in (int, float) else None


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def next_night(now: float, hour: int, done: str) -> float:
    """Cuándo toca la próxima noche, como la ve due(): hoy (UTC) a su hora, o ya si hoy se perdió; si no, mañana."""
    at = datetime.fromtimestamp(now, timezone.utc)
    today = at.replace(hour=hour, minute=0, second=0, microsecond=0)
    if at.hour <= hour and done != at.date().isoformat() or missed(at, hour, done):
        return today.timestamp()
    return (today + timedelta(days=1)).timestamp()


def missed(at: datetime, hour: int, done: str) -> bool:
    """La de hoy se perdió (servidor apagado a su hora): se recupera al volver. Con el estado nuevo (ninguna noche aún)
    se espera a su hora, para no ordenar en plena tarde nada más instalarlo."""
    return at.hour > hour and bool(done) and done < at.date().isoformat()


def _moved(channel: dict | None, old: dict) -> bool:
    """Ese canal sigue siendo el mismo y está en el número que le puso la numeración."""
    return channel is not None and channel.get("uuid") == old.get("uuid") and numeracion.exact(channel) == old.get("a")


def can_run(last: dict | None, now: float) -> bool:
    return last is None or now - last["at"] >= RUN_EVERY


def summary(state: dict, now: float, hour: int, task: str | None, preview: dict | None = None,
            numbering: dict | None = None) -> dict:
    """Lo que ve la app en «Tu servidor» (docs/api.md, «Organizador»)."""
    last, undo = state["ultima"], state["numeracion"]
    return {
        "enabled": state["encendido"], "reason": None, "running": task is not None, "task": task,
        "preview": preview and {**preview, "at": _iso(preview["at"])},
        "numbering": numbering and {**numbering, "at": _iso(numbering["at"])},
        "undo": undo and {"at": _iso(undo["at"]), "template": undo["plantilla"], "channels": len(undo["antes"]),
                          "failed": bool(undo.get("fallo"))},
        "last": last and {"at": _iso(last["at"]), "manual": bool(last.get("a_mano")), "failed": bool(last.get("fallo")),
                          **{k: int(last.get(v) or 0) for k, v in (("reordered", "ordenados"), ("icons", "iconos"),
                                                                    ("cleaned", "limpiados"))}},
        "next": _iso(next_night(now, hour, state["noche"])) if state["encendido"] else None,
        "changes": [{"at": _iso(c["at"]), "channel": str(c.get("canal") or ""), "source": str(c.get("origen") or "")}
                    for c in state["cambios"]],
    }


def save_state(path: str, state: dict) -> None:
    """Atómico: un corte a mitad no deja el fichero roto."""
    tmp = f"{path}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, separators=(",", ":"))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class Organizer:
    """`api(método, ruta, cuerpo)` habla con Dispatcharr; `favorites()` da {canal: origen favorito}; `measured`, el
    filtro de medidas de la extensión. OSError al crearlo si su carpeta no se puede escribir."""

    def __init__(self, api: Callable, folder: str, rules_path: str, hour: int, favorites: Callable[[], dict],
                 measured: Callable[[dict], dict] = lambda stats: stats, clock: Callable[[], float] = time.time) -> None:
        self._api, self._folder, self._rules_path, self.hour = api, folder, rules_path, hour
        self._path = os.path.join(folder, STATE_FILE)
        self._favorites, self._measured, self._clock = favorites, measured, clock
        self._lock = threading.Lock()
        self._pass = threading.Lock()
        self._stop = threading.Event()
        self._chosen: dict[tuple[str, int], float] = {}
        self._runs: dict = {}
        self._waiting: list[tuple[str, int]] = []
        self._wake = threading.Event()
        self._task: str | None = None
        self.preview: dict | None = None
        self.numbering: dict | None = None
        self.state = load_state(self._path)
        self.save()

    def save(self) -> None:
        with self._lock:
            snapshot = json.loads(json.dumps(self.state))
        save_state(self._path, snapshot)

    def chosen(self, uuid: str, sid: int) -> None:
        """Origen elegido a mano desde /source: el cambio no cuenta como fallo del anterior."""
        with self._lock:
            self._chosen[(uuid, sid)] = self._clock() + CHOSEN_TTL

    def set_enabled(self, on: bool) -> None:
        """Apagado no escribe en Dispatcharr (ni la noche ni la subida tras un fallo) pero sigue midiendo. OSError si no
        se puede guardar, y entonces no cambia."""
        with self._lock:
            was, night = self.state["encendido"], self.state["noche"]
            today = datetime.fromtimestamp(self._clock(), timezone.utc).date().isoformat()
            # Las noches de cuando estaba apagado no se recuperan: al encenderlo espera a su hora, como recién instalado.
            new = night if was or not on or night == today else ""
            self.state = {**self.state, "encendido": on, "noche": new}
        try:
            self.save()
        except OSError:
            with self._lock:  # una noche hecha mientras tanto se queda
                self.state = {**self.state, "encendido": was, "noche": night if self.state["noche"] == new else self.state["noche"]}
            raise

    def summary(self) -> dict:
        with self._lock:
            return summary(self.state, self._clock(), self.hour, self._task, self.preview, self.numbering)

    def start(self, kind: str = "run", confirm: str | None = None) -> None:
        """En otro hilo: «ordenar ahora» (`run`), la vista previa de reagrupar (`preview`), reagrupar lo que enseñó
        (`regroup`, con su id en `confirm`), la vista previa de numerar como la plantilla (`number_preview`), numerar
        (`number`, con su id) o deshacerlo (`number_undo`). Busy, TooSoon, Stale o NothingToUndo si no toca."""
        if not self._pass.acquire(blocking=False):
            raise Busy
        try:
            with self._lock:
                now = self._clock()
                p = self.numbering if kind == "number" else self.preview
                if kind == "run" and not can_run(self.state["ultima"], now):
                    raise TooSoon
                if kind in ("regroup", "number") and not (p and not p["failed"] and p["id"] == confirm
                                                          and now - p["at"] < PREVIEW_TTL):
                    raise Stale
                if kind == "number_undo" and not self.state["numeracion"]:
                    raise NothingToUndo
                self._task = kind
            target = {"preview": self._preview, "number_preview": self._number_preview,
                      "number": lambda: self._number(confirm), "number_undo": self._number_undo}.get(
                kind, lambda: self._run(True, confirm))
            threading.Thread(target=target, daemon=True).start()
        except BaseException:
            self._task = None
            self._pass.release()
            raise

    def _preview(self) -> None:
        """La vista previa de reagrupar, con `_pass` ya cogido: lo que haría sin escribir nada."""
        try:
            try:
                rules = self._rules()
                channels, streams, groups, by_id = self._read()
                with self._lock:
                    known = self.state["canales"]
                plan = clasificar.classify(channels, streams, groups, rules, known, regroup=True)
                p = {**clasificar.preview(plan, channels, by_id), "failed": False}
            except Exception as e:
                log.error("organizador: la vista previa ha fallado: %s", e)
                p = {"id": "", "failed": True}
            with self._lock:
                self.preview = {**p, "at": self._clock()}
        finally:
            self._task = None
            self._pass.release()

    def _numbering_plan(self) -> tuple[list[dict], dict]:
        rules = self._rules()
        channels = self._list("/api/channels/channels/")
        moves = numeracion.plan(channels, numeracion.PLANTILLA.CANALES, rules)
        return moves, numeracion.preview(moves, numeracion.matched(channels, numeracion.PLANTILLA.CANALES, rules))

    def _number_preview(self) -> None:
        """La vista previa de numerar como la plantilla, con `_pass` ya cogido: lo que movería sin escribir nada."""
        try:
            try:
                p = {**self._numbering_plan()[1], "failed": False}
            except Exception as e:
                log.error("organizador: la vista previa de numerar ha fallado: %s", e)
                p = {"id": "", "failed": True}
            with self._lock:
                self.numbering = {**p, "at": self._clock()}
        finally:
            self._task = None
            self._pass.release()

    def _number(self, confirm: str | None) -> None:
        """Numera como la vista previa `confirm`; si el plan ya no es ese, no toca nada y deja el nuevo. Antes de
        escribir guarda los números de antes: si falla a medias, deshacer lo devuelve todo."""
        try:
            try:
                moves, p = self._numbering_plan()
                if p["id"] != confirm:
                    log.info("organizador: numerar no se aplica: ha cambiado algo desde la vista previa")
                    with self._lock:
                        self.numbering = {**p, "failed": False, "at": self._clock()}
                    return
                if not moves:  # nada que mover: el deshacer de la anterior sigue valiendo
                    with self._lock:
                        self.numbering = None
                    return
                channels = {str(c["id"]): c for c in self._list("/api/channels/channels/")}
                before = {str(m["id"]): {"uuid": channels[str(m["id"])].get("uuid"), "a": m["to"],
                                         "numero": channels[str(m["id"])].get("channel_number")} for m in moves}
                with self._lock:
                    prev = self.state["numeracion"]
                    if prev and prev.get("a_medias"):
                        # Acabar una que falló a medias: los que ya movió conservan su número de antes de la primera.
                        before |= {cid: {**old, "a": before.get(cid, old)["a"]} for cid, old in prev["antes"].items()
                                   if _moved(channels.get(cid), old)}
                    self.state["numeracion"] = {"at": self._clock(), "plantilla": numeracion.PLANTILLA.NOMBRE,
                                                "antes": before, "a_medias": True}
                self.save()
                for m in moves:
                    self._api("PATCH", f"/api/channels/channels/{m['id']}/", {"channel_number": m["to"]})
                log.info("organizador: numerados %d canales como %s", len(moves), numeracion.PLANTILLA.NOMBRE)
                with self._lock:
                    self.state["numeracion"] = {k: v for k, v in self.state["numeracion"].items() if k != "a_medias"}
                    self.numbering = None
                self.save()
            except Exception as e:
                log.error("organizador: numerar ha fallado: %s", e)
                with self._lock:
                    self.numbering = {"id": "", "failed": True, "at": self._clock()}
        finally:
            self._task = None
            self._pass.release()

    def _number_undo(self) -> None:
        """Devuelve a su número de antes los canales que movió la última numeración, si siguen siendo los mismos y en el
        número que les puso (uno cambiado después, a mano o de noche, se queda como está). Si falla, `undo.failed`."""
        try:
            with self._lock:
                undo = self.state["numeracion"]
            try:
                now = {str(c["id"]): c for c in self._list("/api/channels/channels/")}
                back = [(cid, old) for cid, old in undo["antes"].items() if _moved(now.get(cid), old)]
                for cid, old in back:
                    self._api("PATCH", f"/api/channels/channels/{cid}/", {"channel_number": old.get("numero")})
                log.info("organizador: deshecha la numeración de %d canales", len(back))
                with self._lock:
                    self.state["numeracion"] = None
                self.save()
            except Exception as e:
                log.error("organizador: deshacer la numeración ha fallado: %s", e)
                with self._lock:
                    if self.state["numeracion"]:
                        self.state["numeracion"] = {**self.state["numeracion"], "fallo": True}
                self.save()
        finally:
            self._task = None
            self._pass.release()

    def _run(self, manual: bool, regroup: str | None = None) -> None:
        """Una pasada con `_pass` ya cogido; deja su resultado en `ultima`. La de la noche cuenta como hecha aunque falle
        (no se reintenta en bucle); una a mano que falla no se la quita. Reagrupar que ya no casa con su vista previa
        no hace nada y deja la nueva."""
        at = self._clock()
        try:
            try:
                counts = self.nightly(regroup)
                last = counts and {"at": at, "a_mano": manual, "ordenados": counts["ordenados"], "iconos": counts["iconos"],
                                   "limpiados": counts["borrados"] + counts["iconos_borrados"]}
            except Exception as e:
                log.error("organizador: la pasada ha fallado: %s", e)
                last = {"at": at, "a_mano": manual, "fallo": True}
            with self._lock:
                if last:
                    self.state["ultima"] = last
                    if regroup is not None:
                        self.preview = None
                if not manual:
                    self.state["noche"] = datetime.fromtimestamp(at, timezone.utc).date().isoformat()
        finally:
            self._task = None
            self._pass.release()
            self._wake.set()  # lo elegido durante la pasada sube ya, sin esperar a la siguiente vuelta
        try:
            self.save()
        except OSError as e:
            log.error("organizador: no se pudo guardar: %s", e)

    def _list(self, path: str) -> list:
        return listing(self._api, path)

    def sample(self) -> None:
        """Una muestra de lo que se ve; tras un cambio de origen, el nuevo pasa a ser el primero del canal."""
        status = self._api("GET", "/proxy/ts/status")
        channels = status.get("channels") if isinstance(status, dict) else None
        if not isinstance(channels, list):
            raise ValueError("estado inesperado")
        now = self._clock()
        with self._lock:
            self._chosen = {k: t for k, t in self._chosen.items() if t > now}
            self.state["origenes"], self._runs, switched = origenes.observe(
                self.state["origenes"], self._runs, channels, now, set(self._chosen), self._measured)
        with self._lock:
            self._waiting += switched
        self.drain()

    def drain(self) -> None:
        """Sube a primero los orígenes de la cola (cambios vistos en la muestra y elegidos en /source), en su orden.
        Durante una pasada esperan: la escribiría encima con el orden que leyó al empezar. Apagado, se tiran."""
        with self._lock:
            if not self.state["encendido"]:
                self._waiting = []
                return
            if self._pass.locked():
                return
            switched, self._waiting = self._waiting, []
        for uuid, sid in switched:
            try:
                self._promote(uuid, sid)
            except Exception as e:  # uno que falla no deja sin subir a los demás
                log.warning("organizador: no se pudo subir el origen %s: %s", sid, e)

    def promote(self, uuid: str, sid: int) -> None:
        """El origen elegido a mano desde /source pasa a primero: a la cola de la muestra, que se despierta ya. Si el canal
        se para y se reabre, Dispatcharr arranca por el primero y sin esto volvería al de antes. Solo escribe el hilo
        de la muestra, en el orden en que se eligieron."""
        if not self.state["encendido"]:
            return
        with self._lock:
            self._waiting.append((uuid, sid))
        self._wake.set()

    def _promote(self, uuid: str, sid: int) -> None:
        found = self._api("POST", "/api/channels/channels/by-uuids/", {"uuids": [uuid]})
        ch = next((c for c in found if isinstance(c, dict)), None) if isinstance(found, list) else None
        if not ch or not isinstance(ch.get("streams"), list) or ch.get("auto_created") or self._rules().ignored(ch):
            return
        streams = self._api("GET", f"/api/channels/channels/{ch['id']}/streams/")
        if any(isinstance(x, dict) and x.get("id") == sid and x.get("is_custom") for x in streams if isinstance(streams, list)):
            return  # la carta de «no disponible» no es un origen que funcione
        if (new := origenes.promoted(ch["streams"], sid)) is not None:
            self._api("PATCH", f"/api/channels/channels/{ch['id']}/", {"streams": new})
            log.info("organizador: canal %s, el origen %s pasa a primero tras el cambio", ch["id"], sid)
            name = next((x.get("name") for x in streams if isinstance(x, dict) and x.get("id") == sid), None) \
                if isinstance(streams, list) else None
            change = {"at": self._clock(), "canal": ch.get("name"), "origen": name}
            with self._lock:
                self.state["cambios"] = [change, *self.state["cambios"]][:CHANGES_KEPT]

    def _rules(self) -> clasificar.Rules:
        try:
            return clasificar.rules_from(read_config(self._folder, self._rules_path)[0])
        except (OSError, ValueError) as e:
            log.error("organizador: la configuración no vale (%s): esta noche no junta ni crea canales", e)
            return clasificar.Rules()

    def _read(self) -> tuple[list, list, dict, dict]:
        """Canales, streams, grupos (id -> nombre) y streams por id de Dispatcharr."""
        channels = self._list("/api/channels/channels/")
        streams = self._list("/api/channels/streams/")
        groups = {g["id"]: g.get("name") or "" for g in self._list("/api/channels/groups/")}
        by_id = {s["id"]: s for s in streams if type(s.get("id")) is int}
        # Dispatcharr quita del canal un stream que borra: si falta alguno, la lista ha llegado a medias y se vaciarían canales.
        if missing := {x for c in channels for x in c.get("streams") or [] if x not in by_id}:
            raise ValueError(f"la lista de streams no trae {len(missing)} que usan los canales: hoy no se toca nada")
        return channels, streams, groups, by_id

    def nightly(self, regroup: str | None = None) -> dict | None:
        """La pasada de la noche: junta, crea y borra (clasificar.py), ordena (origenes.py) e iconos. Devuelve cuántos.
        Con `regroup` (id de la vista previa) también vuelve lo quitado a mano; si el plan ya no es ese, None."""
        rules = self._rules()
        channels, streams, groups, by_id = self._read()
        with self._lock:
            known = self.state["canales"]
        plan = clasificar.classify(channels, streams, groups, rules, known, regroup=regroup is not None)
        if regroup is not None and (p := clasificar.preview(plan, channels, by_id))["id"] != regroup:
            with self._lock:
                self.preview = {**p, "failed": False, "at": self._clock()}
            log.info("organizador: reagrupar no se aplica: ha cambiado algo desde la vista previa")
            return None
        if plan["undone"]:
            log.info("organizador: reagrupar devuelve %d orígenes quitados a mano", len(plan["undone"]))
        favorites = self._favorites()
        night = datetime.fromtimestamp(self._clock(), timezone.utc).date().isoformat()
        with self._lock:
            # Lo medido se rebaja una vez al día, aunque haya más pasadas o una falle después.
            self.state["origenes"] = origenes.nightly(self.state["origenes"], set(by_id), self.state["rebaja"] != night)
            self.state["rebaja"] = night
            origins = self.state["origenes"]
        if plan["ambiguous"]:
            log.warning("organizador: %d claves son de más de un canal y sus orígenes nuevos no van a ninguno: %s",
                        len(plan["ambiguous"]), ", ".join(plan["ambiguous"][:10]))
        counts = {"borrados": 0, "creados": 0, "ordenados": 0, "iconos": 0, "iconos_borrados": 0}
        # Lo de un canal que hoy no se completa (configuración rota, fuera de ámbito) se guarda: si no, mañana volvería
        # a poner lo que se quitó a mano.
        alive = {str(c["id"]): c.get("uuid") for c in channels if c["id"] not in plan["delete"]}
        canales = {k: v for k, v in known.items() if k in alive and alive[k] == v.get("uuid")} | plan["state"]
        group_ids = {name: gid for gid, name in groups.items()}
        epg = None

        def epg_of(tvg: str | None) -> dict | None:
            nonlocal epg
            if not tvg:
                return None
            epg = epg or clasificar.epg_index(self._list("/api/epg/epgdata/"))
            return clasificar.find_epg(tvg, epg)

        def group_id(name: str) -> int:
            if name not in group_ids:
                group_ids[name] = self._api("POST", "/api/channels/groups/", {"name": name})["id"]
            return group_ids[name]

        for cid in plan["delete"]:
            self._api("DELETE", f"/api/channels/channels/{cid}/")
            log.info("organizador: borrado el canal %s, que creó y se quedó sin orígenes", cid)
            counts["borrados"] += 1
        links, icons = [], {}
        for new in plan["create"]:
            members = origenes.order([by_id[x] for x in new["streams"]], origins, measured=self._measured)
            ch = self._api("POST", "/api/channels/channels/", {
                "name": new["name"], "channel_number": new["number"], "channel_group_id": group_id(new["group"]),
                "streams": members})
            canales[str(ch["id"])] = {"uuid": ch.get("uuid"), "propio": True, "vistos": members, "quitados": []}
            with self._lock:  # si la noche falla después, el canal sigue siendo suyo
                self.state["canales"][str(ch["id"])] = canales[str(ch["id"])]
            self.save()
            if e := epg_of(new["epg"]):
                links.append({"channel_id": ch["id"], "epg_data_id": e["id"]})
            if new["icon"]:
                icons[ch["id"]] = new["icon"]
            log.info("organizador: creado %s (%s) con %d orígenes", new["name"], new["number"], len(members))
            counts["creados"] += 1

        gone = set(plan["delete"])
        for ch in channels:
            if ch.get("auto_created") or ch["id"] in gone or rules.ignored(ch):
                continue
            cur = ch.get("streams") or []
            members = [by_id[x] for x in plan["members"].get(ch["id"], cur) if x in by_id]
            # Un caducado ya no viene en la lista del proveedor; si es el único, se queda (puede volver mañana).
            if any(not x.get("is_stale") and not x.get("is_custom") for x in members):
                members = [x for x in members if not x.get("is_stale")]
            new = origenes.order(members, origins, favorites.get(ch["id"]), self._measured)
            if new != cur:
                self._api("PATCH", f"/api/channels/channels/{ch['id']}/", {"streams": new})
                counts["ordenados"] += 1
            if (k := str(ch["id"])) in plan["state"]:
                canales[k] = {**canales[k], "vistos": new}
            elif k in canales:  # los guardados esperan a volver para ver qué se quitó a mano; lo que quita él no cuenta
                canales[k] = {**canales[k], "vistos": [x for x in canales[k].get("vistos") or [] if x in new or x not in cur]}
            if not ch.get("logo_id") and (url := clasificar.icon_for({"streams": new}, by_id)):
                icons[ch["id"]] = url

        for cid, change in clasificar.fixed_changes(channels, rules).items():
            ch = next(c for c in channels if c["id"] == cid)
            body = {}
            if "number" in change:
                body["channel_number"] = change["number"]
            if "group" in change and group_ids.get(change["group"]) != ch.get("channel_group_id"):
                body["channel_group_id"] = group_id(change["group"])
            if body:
                self._api("PATCH", f"/api/channels/channels/{cid}/", body)
            if (e := epg_of(change.get("epg"))) and e["id"] != ch.get("epg_data_id"):
                links.append({"channel_id": cid, "epg_data_id": e["id"]})
            if "icon" in change:
                icons[cid] = change["icon"]
        if links:
            self._api("POST", "/api/channels/channels/batch-set-epg/", {"associations": links})
        counts["iconos"], counts["iconos_borrados"] = self._icons(
            [c for c in channels if not rules.ignored(c) and c["id"] not in gone], icons)
        with self._lock:
            self.state["canales"] = canales
            self.state["noche"] = night
        self.save()
        log.info("organizador: noche hecha %s", json.dumps(counts))
        return counts

    def _icons(self, channels: list[dict], wanted: dict[int, str]) -> tuple[int, int]:
        """Pone los iconos (`wanted`: canal -> URL); los canales sin ninguno y con EPG, el del EPG. Borra los que creó
        él y ya no usa nadie. Devuelve cuántos puso y cuántos borró."""
        logos = self._list("/api/channels/logos/")
        by_url = {lg.get("url"): lg for lg in logos}
        mine = set(self.state["iconos"])
        current = {c["id"]: c.get("logo_id") for c in channels}
        done = 0
        for cid, url in wanted.items():
            lg = by_url.get(url)
            if lg is None:
                name = urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1][:100] or "icono"
                lg = by_url[url] = self._api("POST", "/api/channels/logos/", {"name": name, "url": url})
                mine.add(lg["id"])
            if current.get(cid) != lg["id"]:
                self._api("PATCH", f"/api/channels/channels/{cid}/", {"logo_id": lg["id"]})
                done += 1
        # Una vez por canal: si su EPG no trae icono, se quedaría pidiéndolo cada noche.
        tried = set(self.state["iconos_epg"])
        from_epg = [c["id"] for c in channels if not c.get("auto_created") and not c.get("logo_id") and c.get("epg_data_id")
                    and c["id"] not in wanted and c["id"] not in tried]
        if from_epg:
            self._api("POST", "/api/channels/channels/set-logos-from-epg/", {"channel_ids": from_epg})
            done += len(from_epg)
        used = {lg.get("id") for lg in logos if lg.get("channel_count")} | set(current.values()) | {
            by_url[u]["id"] for u in wanted.values()}
        removed = 0
        for lid in sorted(mine - used):
            if any(lg.get("id") == lid for lg in logos):
                self._api("DELETE", f"/api/channels/logos/{lid}/")
                removed += 1
            mine.discard(lid)
        with self._lock:
            self.state["iconos"] = sorted(mine)
            self.state["iconos_epg"] = sorted((tried | set(from_epg)) & set(current))
        return done, removed

    def due(self) -> bool:
        now = datetime.fromtimestamp(self._clock(), timezone.utc)
        noche = self.state["noche"]
        return now.hour == self.hour and noche != now.date().isoformat() or missed(now, self.hour, noche)

    def loop(self, poll: float = POLL) -> None:
        saved, failing = self._clock(), False
        while not self._stop.is_set():
            try:
                self.sample()
                failing = False
            except Exception as e:  # un fallo de Dispatcharr no puede parar el hilo; se avisa una vez por racha
                if not failing:
                    log.warning("organizador: muestra fallida: %s", e)
                failing = True
                self.drain()  # lo elegido en /source no depende de leer el estado
            if self.state["encendido"] and self.due() and self._pass.acquire(blocking=False):
                self._task = "night"
                self._run(False)
            if self._clock() - saved > SAVE_EVERY:
                try:
                    self.save()
                except OSError as e:
                    log.error("organizador: no se pudo guardar: %s", e)
                saved = self._clock()
            self._wake.wait(poll)  # o antes, si /source dejó un elegido por subir
            self._wake.clear()

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        try:
            self.save()
        except OSError as e:
            log.error("organizador: no se pudo guardar al cerrar: %s", e)
