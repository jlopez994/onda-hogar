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
from datetime import datetime, timezone

import clasificar
import origenes

log = logging.getLogger("onda-home")
STATE_FILE = "estado.json"
# /proxy/ts/status es barato (Redis): cada 15 s se ve un cambio de origen antes de que la app salga y vuelva a entrar.
POLL = 15.0
SAVE_EVERY = 300.0
PAGE = 500
# Un cambio pedido desde /source se ve en la siguiente muestra, o tras la noche si coincide con ella.
CHOSEN_TTL = 900.0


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
            "noche": data.get("noche") if isinstance(data.get("noche"), str) else ""}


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
        self._api, self._path, self._rules_path, self.hour = api, os.path.join(folder, STATE_FILE), rules_path, hour
        self._favorites, self._measured, self._clock = favorites, measured, clock
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._chosen: dict[tuple[str, int], float] = {}
        self._runs: dict = {}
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
        for uuid, sid in switched:
            try:
                self._promote(uuid, sid)
            except Exception as e:  # uno que falla no deja sin subir a los demás
                log.warning("organizador: no se pudo subir el origen %s: %s", sid, e)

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

    def _rules(self) -> clasificar.Rules:
        try:
            with open(self._rules_path, encoding="utf-8") as f:
                return clasificar.load_rules(f.read())
        except FileNotFoundError:
            return clasificar.Rules()
        except (OSError, ValueError) as e:
            log.error("organizador: configuración %s no vale (%s): esta noche no junta ni crea canales", self._rules_path, e)
            return clasificar.Rules()

    def nightly(self) -> dict:
        """La pasada de la noche: junta, crea y borra (clasificar.py), ordena (origenes.py) e iconos. Devuelve cuántos."""
        rules = self._rules()
        channels = self._list("/api/channels/channels/")
        streams = self._list("/api/channels/streams/")
        groups = {g["id"]: g.get("name") or "" for g in self._list("/api/channels/groups/")}
        favorites = self._favorites()
        by_id = {s["id"]: s for s in streams if type(s.get("id")) is int}
        # Dispatcharr quita del canal un stream que borra: si falta alguno, la lista ha llegado a medias y se vaciarían canales.
        if missing := {x for c in channels for x in c.get("streams") or [] if x not in by_id}:
            raise ValueError(f"la lista de streams no trae {len(missing)} que usan los canales: hoy no se toca nada")
        night = datetime.fromtimestamp(self._clock(), timezone.utc).date().isoformat()
        with self._lock:
            self.state["origenes"] = origenes.nightly(self.state["origenes"], set(by_id))
            origins, known = self.state["origenes"], self.state["canales"]
        plan = clasificar.classify(channels, streams, groups, rules, known)
        if plan["ambiguous"]:
            log.warning("organizador: %d claves son de más de un canal y sus orígenes nuevos no van a ninguno: %s",
                        len(plan["ambiguous"]), ", ".join(plan["ambiguous"][:10]))
        counts = {"borrados": 0, "creados": 0, "ordenados": 0, "iconos": 0}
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
        counts["iconos"] = self._icons([c for c in channels if not rules.ignored(c) and c["id"] not in gone], icons)
        with self._lock:
            self.state["canales"] = canales
            self.state["noche"] = night
        self.save()
        log.info("organizador: noche hecha %s", json.dumps(counts))
        return counts

    def _icons(self, channels: list[dict], wanted: dict[int, str]) -> int:
        """Pone los iconos (`wanted`: canal -> URL); los canales sin ninguno y con EPG, el del EPG. Borra los que creó
        él y ya no usa nadie."""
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
        for lid in sorted(mine - used):
            if any(lg.get("id") == lid for lg in logos):
                self._api("DELETE", f"/api/channels/logos/{lid}/")
            mine.discard(lid)
        with self._lock:
            self.state["iconos"] = sorted(mine)
            self.state["iconos_epg"] = sorted((tried | set(from_epg)) & set(current))
        return done

    def due(self) -> bool:
        now = datetime.fromtimestamp(self._clock(), timezone.utc)
        return now.hour == self.hour and self.state["noche"] != now.date().isoformat()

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
            if self.due():
                try:
                    self.nightly()
                except Exception as e:
                    log.error("organizador: la noche ha fallado: %s", e)
                    with self._lock:  # no se reintenta en bucle: mañana otra vez
                        self.state["noche"] = datetime.fromtimestamp(self._clock(), timezone.utc).date().isoformat()
            if self._clock() - saved > SAVE_EVERY:
                try:
                    self.save()
                except OSError as e:
                    log.error("organizador: no se pudo guardar: %s", e)
                saved = self._clock()
            self._stop.wait(poll)

    def close(self) -> None:
        self._stop.set()
        try:
            self.save()
        except OSError as e:
            log.error("organizador: no se pudo guardar al cerrar: %s", e)
