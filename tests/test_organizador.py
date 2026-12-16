"""Selftest de organizador.py contra un Dispatcharr de mentira en memoria.

python tests/test_organizador.py        (o pytest tests/test_organizador.py)
"""
import json
import os
import pathlib
import re
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
from onda.canales import organizador as org  # noqa: E402

GROUPS = [{"id": 10, "name": "XX| NACIONALES"}, {"id": 30, "name": "XX| PPV"}]


class FakeApi:
    """Lo justo de la API de Dispatcharr; las listas van paginadas de dos en dos, como la de verdad con `next`."""

    def __init__(self, channels, streams, logos=(), epg=()):
        self.channels = {c["id"]: c for c in channels}
        self.streams, self.logos, self.epg, self.groups = list(streams), list(logos), list(epg), list(GROUPS)
        self.writes, self.status = [], {"channels": []}

    def _page(self, rows, path):
        m = re.search(r"[?&]page=(\d+)", path)
        page = int(m[1]) if m else 1
        nxt = f"http://d/x/?page_size=2&page={page + 1}" if page * 2 < len(rows) else None
        base = path.split("?")[0]
        return {"results": rows[(page - 1) * 2:page * 2], "next": nxt and nxt.replace("/x/", base)}

    def __call__(self, method, path, body=None):
        base = path.split("?")[0]
        if method == "GET":
            lists = {"/api/channels/channels/": list(self.channels.values()), "/api/channels/streams/": self.streams,
                     "/api/channels/logos/": self.logos, "/api/epg/epgdata/": self.epg}
            if base in lists:
                return self._page(lists[base], path)
            if base == "/api/channels/groups/":
                return self.groups
            if base == "/proxy/ts/status":
                return self.status
            if m := re.fullmatch(r"/api/channels/channels/(\d+)/streams/", base):
                ids = self.channels[int(m[1])]["streams"]
                return [s for s in self.streams if s["id"] in ids]
            raise AssertionError(path)
        self.writes.append((method, base, body))
        if base == "/api/channels/channels/by-uuids/":
            return [c for c in self.channels.values() if c["uuid"] in body["uuids"]]
        if method == "POST" and base == "/api/channels/channels/":
            cid = max(self.channels) + 1
            self.channels[cid] = {"id": cid, "uuid": f"nuevo-{cid}", "auto_created": False, "logo_id": None,
                                  "epg_data_id": None, **body}
            return self.channels[cid]
        if method == "POST" and base == "/api/channels/groups/":
            self.groups.append({"id": 99, "name": body["name"]})
            return self.groups[-1]
        if method == "POST" and base == "/api/channels/logos/":
            self.logos.append({"id": 500 + len(self.logos), "url": body["url"], "channel_count": 0})
            return self.logos[-1]
        if m := re.fullmatch(r"/api/channels/channels/(\d+)/", base):
            if method == "DELETE":
                del self.channels[int(m[1])]
            else:
                self.channels[int(m[1])].update(body)
            return self.channels.get(int(m[1]))
        if m := re.fullmatch(r"/api/channels/logos/(\d+)/", base):
            self.logos = [lg for lg in self.logos if lg["id"] != int(m[1])]
        return {}


def ch(cid, name, streams, **extra):
    return {"id": cid, "uuid": f"uuid-{cid}", "name": name, "channel_number": float(cid), "streams": streams,
            "auto_created": False, "logo_id": None, "epg_data_id": None, **extra}


def s(sid, name, account=1, group=10, **extra):
    return {"id": sid, "name": name, "m3u_account": account, "channel_group": group, **extra}


class Base(unittest.TestCase):
    def make(self, api, rules="", favorites=None, clock=None):
        self.dir = tempfile.mkdtemp()
        path = os.path.join(self.dir, "organizador.toml")
        with open(path, "w") as f:
            f.write(rules)
        kwargs = {"clock": clock} if clock else {}
        self._rules_file = lambda: path
        return org.Organizer(api, self.dir, path, 4, lambda: favorites or {}, **kwargs)


class Noche(Base):
    def test_completa_ordena_y_la_segunda_noche_no_escribe(self):
        api = FakeApi([ch(1, "Uno", [1, 9]), ch(2, "Dos", [3], auto_created=True)],
                      [s(1, "XX: UNO"), s(2, "XX: UNO HD", account=2, stream_stats={"resolution": "1920x1080"}),
                       s(3, "XX: DOS"), s(9, "Carta", account=0, is_custom=True)])
        o = self.make(api, 'grupos = "^XX"\n')
        self.assertEqual(o.nightly()["ordenados"], 1)
        self.assertEqual(api.channels[1]["streams"], [1, 2, 9])
        api.writes.clear()
        o.nightly()
        self.assertEqual(api.writes, [])

    def test_favorito_primero(self):
        api = FakeApi([ch(1, "Uno", [1, 2])], [s(1, "XX: UNO"), s(2, "XX: UNO", account=2)])
        self.make(api, favorites={1: 2}).nightly()
        self.assertEqual(api.channels[1]["streams"], [2, 1])

    def test_crea_con_epg_e_icono_y_borra_el_suyo_cuando_se_vacia(self):
        api = FakeApi([ch(1, "Viejo", [])], [s(1, "XX: NUEVO", tvg_id="nuevo.xx", logo_url="http://i/n.png")],
                      epg=[{"id": 70, "tvg_id": "nuevo.xx"}])
        o = self.make(api, 'grupos = "^XX"\ncrear = true\n')
        self.assertEqual(o.nightly()["creados"], 1)
        new = api.channels[2]
        self.assertEqual((new["name"], new["channel_number"], new["streams"]), ("NUEVO", 2, [1]))
        self.assertIn(("POST", "/api/channels/channels/batch-set-epg/", {"associations": [{"channel_id": 2, "epg_data_id": 70}]}),
                      api.writes)
        self.assertEqual(new["logo_id"], 500)
        api.streams.clear()  # el proveedor lo quitó y Dispatcharr borró el stream
        new["streams"] = []
        o.nightly()
        self.assertNotIn(2, api.channels)
        self.assertIn(1, api.channels)  # el hecho a mano sigue aunque esté vacío
        self.assertEqual(api.logos, [])  # su icono ya no lo usa nadie
        self.assertEqual(o.state["iconos"], [])

    def test_caducado_fuera_salvo_si_es_el_unico(self):
        api = FakeApi([ch(1, "Uno", [1, 2]), ch(3, "Tres", [3])],
                      [s(1, "XX: UNO", is_stale=True), s(2, "XX: UNO", account=2), s(3, "XX: TRES", is_stale=True)])
        self.make(api).nightly()
        self.assertEqual(api.channels[1]["streams"], [2])
        self.assertEqual(api.channels[3]["streams"], [3])

    def test_icono_de_los_origenes_sin_pisar_el_puesto(self):
        api = FakeApi([ch(1, "Uno", [1]), ch(2, "Dos", [2], logo_id=7), ch(3, "Tres", [3], epg_data_id=4)],
                      [s(1, "UNO", logo_url="http://i/u.png"), s(2, "DOS", logo_url="http://i/d.png"), s(3, "TRES")],
                      logos=[{"id": 7, "url": "http://i/mio.png", "channel_count": 1}])
        self.make(api).nightly()
        self.assertEqual(api.channels[1]["logo_id"], 501)  # nuevo: el 7 es de otro
        self.assertEqual(api.channels[2]["logo_id"], 7)
        self.assertIn(("POST", "/api/channels/channels/set-logos-from-epg/", {"channel_ids": [3]}), api.writes)

    def test_ignorados_no_se_tocan(self):
        api = FakeApi([ch(150, "Evento", [2, 1])], [s(1, "UNO", stream_stats={"resolution": "1920x1080"}),
                                                    s(2, "UNO", logo_url="http://i/u.png", stream_stats={"resolution": "1280x720"})])
        self.make(api, 'ignorar = ["100-199"]\n').nightly()
        self.assertEqual(api.writes, [])

    def test_configuracion_rota_no_clasifica_pero_ordena(self):
        api = FakeApi([ch(1, "Uno", [1])], [s(1, "XX: UNO"), s(2, "XX: UNO", account=2)])
        with self.assertLogs("onda-home", "ERROR"):
            self.make(api, 'grupos = "("\n').nightly()
        self.assertEqual(api.channels[1]["streams"], [1])

    def test_lo_quitado_a_mano_se_recuerda_aunque_una_noche_falle_la_configuracion(self):
        api = FakeApi([ch(1, "Uno", [1])], [s(1, "XX: UNO"), s(2, "XX: UNO", account=2)])
        o = self.make(api, 'grupos = "^XX"\n')
        o.state["canales"]["1"] = {"uuid": "uuid-1", "propio": False, "vistos": [1, 2], "quitados": []}
        with open(self._rules_file(), "w") as f:
            f.write('grupos = "("\n')
        with self.assertLogs("onda-home", "ERROR"):
            o.nightly()
        with open(self._rules_file(), "w") as f:
            f.write('grupos = "^XX"\n')
        o.nightly()
        self.assertEqual(api.channels[1]["streams"], [1])

    def test_lista_de_streams_a_medias_no_toca_nada(self):
        api = FakeApi([ch(1, "Uno", [1, 2]), ch(2, "Dos", [3])], [s(3, "DOS")])
        o = self.make(api)
        o.state["canales"]["2"] = {"uuid": "uuid-2", "propio": True}
        with self.assertRaises(ValueError):
            o.nightly()
        self.assertEqual(api.writes, [])

    def test_estado_roto_se_aparta(self):
        self.dir = tempfile.mkdtemp()
        path = os.path.join(self.dir, org.STATE_FILE)
        with open(path, "w") as f:
            f.write("{roto")
        with self.assertLogs("onda-home", "ERROR"):
            self.assertEqual(org.load_state(path)["canales"], {})
        self.assertTrue(os.path.exists(path + ".roto"))

    def test_estado_en_disco_y_se_recupera(self):
        api = FakeApi([ch(1, "Uno", [1])], [s(1, "XX: UNO")])
        o = self.make(api, 'grupos = "^XX"\n')
        o.nightly()
        with open(os.path.join(self.dir, org.STATE_FILE)) as f:
            saved = json.load(f)
        self.assertEqual(saved["canales"]["1"]["vistos"], [1])
        self.assertEqual(org.load_state(os.path.join(self.dir, org.STATE_FILE))["canales"], saved["canales"])
        self.assertFalse(os.path.exists(os.path.join(self.dir, org.STATE_FILE + ".tmp")))

    def test_sin_carpeta_escribible_no_arranca(self):
        with self.assertRaises(OSError):
            org.Organizer(FakeApi([], []), "/no/existe/organizador", "/no/existe/x.toml", 4, dict)


class Muestras(Base):
    def test_el_elegido_a_mano_pasa_ya_a_primero_y_apagado_no_toca_nada(self):
        api = FakeApi([ch(1, "Uno", [1, 2, 3, 9])], [s(1, "UNO"), s(2, "UNO", account=2), s(3, "UNO", account=3), s(9, "Carta", is_custom=True)])
        o = self.make(api)
        api.status = {"channels": []}
        o.promote("uuid-1", 2)
        self.assertTrue(o._wake.is_set())  # la muestra se despierta ya
        with self.assertLogs("onda-home", "INFO"):
            o.sample()
        self.assertEqual(api.channels[1]["streams"], [2, 1, 3, 9])
        o.promote("uuid-1", 9)  # la carta no
        o.drain()
        self.assertEqual(api.channels[1]["streams"], [2, 1, 3, 9])
        o.promote("uuid-1", 1)  # dos seguidos, en su orden: queda primero el último
        o.promote("uuid-1", 3)
        with self.assertLogs("onda-home", "INFO"):
            o.drain()  # sin muestra (si /proxy/ts/status falla, igual)
        self.assertEqual(api.channels[1]["streams"], [3, 1, 2, 9])
        o.promote("uuid-1", 2)
        o.state["encendido"] = False  # apagado antes de subirlo: se tira, no se aplica al encender
        o.drain()
        o.state["encendido"] = True
        o.drain()
        self.assertEqual(api.channels[1]["streams"], [3, 1, 2, 9])

    def test_tras_un_cambio_por_fallo_el_nuevo_va_primero(self):
        api = FakeApi([ch(1, "Uno", [1, 2, 9])], [s(1, "UNO"), s(2, "UNO", account=2), s(9, "Carta", is_custom=True)])
        t = [1000.0]
        o = self.make(api, clock=lambda: t[0])
        api.status = {"channels": [{"channel_id": "uuid-1", "stream_id": 1, "state": "active", "started_at": 990.0}]}
        o.sample()
        t[0] += 15
        api.status["channels"][0]["stream_id"] = 2
        o.sample()
        self.assertEqual(api.channels[1]["streams"], [2, 1, 9])
        self.assertEqual(o.state["origenes"]["1"]["fallos"], 1)

    def test_pedido_a_mano_no_es_fallo_y_la_carta_no_sube(self):
        api = FakeApi([ch(1, "Uno", [1, 2, 9])], [s(1, "UNO"), s(2, "UNO", account=2), s(9, "Carta", is_custom=True)])
        t = [1000.0]
        o = self.make(api, clock=lambda: t[0])
        api.status = {"channels": [{"channel_id": "uuid-1", "stream_id": 1, "state": "active", "started_at": 990.0}]}
        o.sample()
        o.chosen("uuid-1", 9)
        t[0] += 15
        api.status["channels"][0]["stream_id"] = 9
        o.sample()
        self.assertEqual(api.channels[1]["streams"], [1, 2, 9])
        self.assertNotIn("fallos", o.state["origenes"].get("1", {}))

    def test_no_sube_nada_en_canales_automaticos_ni_ignorados(self):
        api = FakeApi([ch(1, "Auto", [1, 2], auto_created=True), ch(150, "Evento", [1, 2])],
                      [s(1, "UNO"), s(2, "UNO", account=2)])
        t = [1000.0]
        o = self.make(api, 'ignorar = ["100-199"]\n', clock=lambda: t[0])
        api.status = {"channels": [{"channel_id": f"uuid-{c}", "stream_id": 1, "state": "active", "started_at": 990.0}
                                   for c in (1, 150)]}
        o.sample()
        t[0] += 15
        for c in api.status["channels"]:
            c["stream_id"] = 2
        o.sample()
        self.assertEqual([w for w in api.writes if w[0] == "PATCH"], [])
        self.assertEqual(o.state["origenes"]["1"]["fallos"], 2)  # los cambios sí se vieron

    def test_toca_la_noche_una_vez_a_su_hora(self):
        at = datetime(2026, 12, 6, 4, 30, tzinfo=timezone.utc).timestamp()
        o = self.make(FakeApi([], []), clock=lambda: at)
        self.assertTrue(o.due())
        o.state["noche"] = "2026-12-06"
        self.assertFalse(o.due())
        o2 = self.make(FakeApi([], []), clock=lambda: at - 3600)
        self.assertFalse(o2.due())

    def test_la_noche_perdida_se_hace_al_volver_ese_dia(self):
        at = datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc).timestamp()  # a las 4 estaba apagado
        o = self.make(FakeApi([], []), clock=lambda: at)
        o.state["noche"] = "2026-12-05"
        self.assertTrue(o.due())
        o.state["noche"] = "2026-12-06"
        self.assertFalse(o.due())
        o.state["noche"] = "2026-12-01"  # apagado varias noches (o cada noche): también
        self.assertTrue(o.due())
        o.state["noche"] = ""  # estado nuevo: a su hora
        self.assertFalse(o.due())

    def test_al_encenderlo_no_recupera_las_noches_de_cuando_estaba_apagado(self):
        at = datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc).timestamp()
        o = self.make(FakeApi([], []), clock=lambda: at)
        o.state["noche"] = "2026-12-01"
        o.set_enabled(False)
        o.set_enabled(True)
        self.assertFalse(o.due())
        self.assertEqual(org.next_night(at, 4, o.state["noche"]), datetime(2026, 12, 7, 4, tzinfo=timezone.utc).timestamp())
        o.state["noche"] = "2026-12-06"  # ya hecha hoy: se queda
        o.set_enabled(False)
        o.set_enabled(True)
        self.assertEqual(o.state["noche"], "2026-12-06")


# El mismo ejemplo está en los tests de las apps (Android, LG y Apple): si cambia, cambia en todas.
# Ejemplo común: los tests de las apps leen este mismo JSON (docs/api.md).
VECTOR = {"enabled": True, "reason": None, "running": False, "task": None,
          "preview": {"id": "9f1c2b7a40d3e815", "sources": 5, "channels": 2, "failed": False, "at": "2026-12-07T21:30:00Z",
                      "create": [{"name": "Canal Dos", "number": 1001, "sources": 2}], "delete": ["Canal Viejo"],
                      "manual": [{"channel": "Canal Uno", "source": "YY: UNO"}]},
          "numbering": {"id": "4b2e9d0c71a5f366", "at": "2026-12-07T21:31:00Z", "failed": False, "template": "Movistar Plus+",
                        "date": "2026-12-07", "matched": 56,
                        "moves": [{"channel": "M+ Vamos", "from": 50, "to": 11, "dial": True},
                                  {"channel": "M+ Ellas V", "from": 66, "to": 67, "dial": False}]},
          "undo": {"at": "2026-12-06T20:00:00Z", "template": "Movistar Plus+", "channels": 2, "failed": False},
          "last": {"at": "2026-12-07T04:00:05Z", "manual": False, "failed": False, "reordered": 12, "icons": 3, "cleaned": 1},
          "next": "2026-12-08T04:00:00Z",
          "changes": [{"at": "2026-12-07T21:14:30Z", "channel": "Canal Uno", "source": "XX: UNO HD"}]}


def ts(*args):
    return datetime(*args, tzinfo=timezone.utc).timestamp()


class Mando(Base):
    """Lo que ve y cambia la app en «Tu servidor»."""

    def test_resumen_del_ejemplo_comun(self):
        state = org.load_state("/no/existe")
        state.update(noche="2026-12-07", ultima={"at": ts(2026, 12, 7, 4, 0, 5), "ordenados": 12, "iconos": 3, "limpiados": 1},
                     cambios=[{"at": ts(2026, 12, 7, 21, 14, 30), "canal": "Canal Uno", "origen": "XX: UNO HD"}])
        state["numeracion"] = {"at": ts(2026, 12, 6, 20), "plantilla": "Movistar Plus+",
                               "antes": {"1": {"uuid": "u1", "numero": 50.0}, "2": {"uuid": "u2", "numero": 66.0}}}
        preview = {**VECTOR["preview"], "at": ts(2026, 12, 7, 21, 30)}
        numbering = {**VECTOR["numbering"], "at": ts(2026, 12, 7, 21, 31)}
        self.assertEqual(org.summary(state, ts(2026, 12, 7, 22), 4, None, preview, numbering), VECTOR)
        state["encendido"] = False
        self.assertIsNone(org.summary(state, ts(2026, 12, 7, 22), 4, None)["next"])

    def test_proxima_noche_como_due(self):
        today, tomorrow = ts(2026, 12, 7, 4), ts(2026, 12, 8, 4)
        self.assertEqual(org.next_night(ts(2026, 12, 7, 1), 4, "2026-12-06"), today)
        self.assertEqual(org.next_night(ts(2026, 12, 7, 4, 30), 4, "2026-12-06"), today)  # toca ya
        self.assertEqual(org.next_night(ts(2026, 12, 7, 4, 30), 4, "2026-12-07"), tomorrow)
        self.assertEqual(org.next_night(ts(2026, 12, 7, 1), 4, "2026-12-07"), tomorrow)  # ya se ordenó a mano
        self.assertEqual(org.next_night(ts(2026, 12, 7, 5), 4, "2026-12-06"), today)  # se perdió: toca ya
        self.assertEqual(org.next_night(ts(2026, 12, 7, 5), 4, ""), tomorrow)  # estado nuevo: a su hora

    def test_estado_nuevo_ida_y_vuelta(self):
        o = self.make(FakeApi([], []))
        o.state.update(encendido=False, ultima={"at": 5.0, "fallo": True}, cambios=[{"at": 1.0, "canal": "A", "origen": "B"}])
        o.save()
        back = org.load_state(os.path.join(self.dir, org.STATE_FILE))
        self.assertEqual((back["encendido"], back["ultima"], back["cambios"]), (False, {"at": 5.0, "fallo": True}, o.state["cambios"]))
        self.assertTrue(org.load_state("/no/existe")["encendido"])  # por defecto, encendido

    def test_ordenar_ahora_en_otro_hilo_y_con_limite(self):
        api = FakeApi([ch(1, "Uno", [1, 2])], [s(1, "UNO"), s(2, "UNO", account=2)])
        t = [ts(2026, 12, 7, 12)]
        o = self.make(api, clock=lambda: t[0])
        o.start()
        for _ in range(100):
            if o.state["ultima"]:
                break
            time.sleep(0.02)
        self.assertEqual(o.summary()["last"], {"at": "2026-12-07T12:00:00Z", "manual": True, "failed": False,
                                               "reordered": 0, "icons": 0, "cleaned": 0})
        self.assertEqual(o.state["noche"], "2026-12-07")
        with self.assertRaises(org.TooSoon):
            o.start()
        t[0] += org.RUN_EVERY
        o._pass.acquire()  # una pasada en marcha
        o._task = "night"
        with self.assertRaises(org.Busy):
            o.start()
        self.assertEqual((o.summary()["running"], o.summary()["task"]), (True, "night"))

    def test_pasada_fallida_se_apunta(self):
        api = FakeApi([ch(1, "Uno", [77])], [s(1, "UNO")])  # el 77 no viene en la lista: no se toca nada
        o = self.make(api, clock=lambda: ts(2026, 12, 7, 4, 1))
        o._pass.acquire()
        with self.assertLogs("onda-home", "ERROR"):
            o._run(False)
        self.assertTrue(o.summary()["last"]["failed"])
        self.assertFalse(o._pass.locked())
        self.assertFalse(o.due())  # no se reintenta en bucle
        o.state["noche"] = ""
        o._pass.acquire()
        with self.assertLogs("onda-home", "ERROR"):
            o._run(True)
        self.assertTrue(o.due())  # una a mano que falla no quita la noche

    def test_a_mano_el_mismo_dia_no_rebaja_otra_vez(self):
        api = FakeApi([ch(1, "Uno", [1])], [s(1, "UNO")])
        o = self.make(api, clock=lambda: ts(2026, 12, 7, 12))
        o.state["origenes"] = {"1": {"s": 100.0}}
        real = api.__call__

        def logos_down(_, method, path, body=None):
            if path.startswith("/api/channels/logos/"):
                raise OSError("caído")
            return real(method, path, body)
        with mock.patch.object(FakeApi, "__call__", logos_down):
            o._pass.acquire()
            with self.assertLogs("onda-home", "ERROR"):
                o._run(True)  # falla después de rebajar
        self.assertTrue(o.summary()["last"]["failed"])
        o.nightly()
        self.assertEqual(o.state["origenes"]["1"]["s"], 90.0)
        self.assertEqual(org.load_state("/no/existe")["rebaja"], "")

    def test_apagado_mide_pero_no_sube_y_se_guarda(self):
        api = FakeApi([ch(1, "Uno", [1, 2])], [s(1, "UNO"), s(2, "UNO", account=2)])
        t = [1000.0]
        o = self.make(api, clock=lambda: t[0])
        o.set_enabled(False)
        self.assertFalse(org.load_state(os.path.join(self.dir, org.STATE_FILE))["encendido"])
        api.status = {"channels": [{"channel_id": "uuid-1", "stream_id": 1, "state": "active", "started_at": 990.0}]}
        o.sample()
        t[0] += 15
        api.status["channels"][0]["stream_id"] = 2
        o.sample()
        self.assertEqual(api.channels[1]["streams"], [1, 2])
        self.assertEqual(o.state["origenes"]["1"]["fallos"], 1)

    def test_durante_una_pasada_no_sube_origenes(self):
        api = FakeApi([ch(1, "Uno", [1, 2])], [s(1, "UNO"), s(2, "UNO", account=2)])
        t = [1000.0]
        o = self.make(api, clock=lambda: t[0])
        api.status = {"channels": [{"channel_id": "uuid-1", "stream_id": 1, "state": "active", "started_at": 990.0}]}
        o.sample()
        o._pass.acquire()
        t[0] += 15
        api.status["channels"][0]["stream_id"] = 2
        o.sample()
        self.assertEqual((api.channels[1]["streams"], o.state["cambios"]), ([1, 2], []))
        o._pass.release()
        t[0] += 15
        o.sample()  # al acabar la pasada, sube
        self.assertEqual(api.channels[1]["streams"], [2, 1])

    def test_interruptor_que_no_se_puede_guardar_no_cambia(self):
        o = self.make(FakeApi([], []))
        with mock.patch.object(org, "save_state", side_effect=OSError("lleno")), self.assertRaises(OSError):
            o.set_enabled(False)
        self.assertTrue(o.state["encendido"])

    def test_cambio_por_fallo_queda_apuntado(self):
        api = FakeApi([ch(1, "Canal Uno", [1, 2])], [s(1, "XX: UNO"), s(2, "XX: UNO HD", account=2)])
        t = [ts(2026, 12, 7, 21, 14, 15)]
        o = self.make(api, clock=lambda: t[0])
        api.status = {"channels": [{"channel_id": "uuid-1", "stream_id": 1, "state": "active", "started_at": t[0] - 10}]}
        o.sample()
        t[0] += 15
        api.status["channels"][0]["stream_id"] = 2
        o.sample()
        self.assertEqual(o.summary()["changes"], VECTOR["changes"])


def wait(o):
    for _ in range(200):
        if not o._pass.locked():
            return
        time.sleep(0.01)
    raise AssertionError("la pasada no acaba")


class Reagrupar(Base):
    def setUp(self):
        # Al canal 1 le quitaron a mano el 2; el 3 es su favorito.
        self.api = FakeApi([ch(1, "Uno", [3, 1])], [s(1, "XX: UNO"), s(2, "XX: UNO", account=2), s(3, "XX: UNO", account=3)])
        self.t = [ts(2026, 12, 7, 12)]
        self.o = self.make(self.api, 'grupos = "^XX"\n', favorites={1: 3}, clock=lambda: self.t[0])
        self.o.state["canales"]["1"] = {"uuid": "uuid-1", "propio": False, "vistos": [3, 1, 2], "quitados": []}

    def preview(self):
        self.o.start("preview")
        wait(self.o)
        return self.o.summary()["preview"]

    def test_vista_previa_sin_escribir_y_reagrupar_lo_aplica_sin_tocar_el_favorito(self):
        p = self.preview()
        self.assertEqual((p["sources"], p["channels"], p["manual"], p["failed"]),
                         (1, 1, [{"channel": "Uno", "source": "XX: UNO"}], False))
        self.assertEqual(self.api.writes, [])
        with self.assertLogs("onda-home", "INFO"):
            self.o.start("regroup", p["id"])
            wait(self.o)
        self.assertEqual(self.api.channels[1]["streams"][0], 3)  # la estrella sigue primera
        self.assertEqual(sorted(self.api.channels[1]["streams"]), [1, 2, 3])
        self.assertFalse([w for w in self.api.writes if "settings" in w[1]])  # onda_favoritos no se toca
        self.assertIsNone(self.o.preview)
        self.assertTrue(self.o.summary()["last"]["manual"])
        self.o.nightly()  # y de noche ya no cuenta como quitado
        self.assertEqual(sorted(self.api.channels[1]["streams"]), [1, 2, 3])

    def test_sin_vista_previa_vigente_no_reagrupa(self):
        with self.assertRaises(org.Stale):
            self.o.start("regroup", "x")
        p = self.preview()
        for bad, dt in (("otro", 0), (p["id"], org.PREVIEW_TTL)):
            self.t[0] += dt
            with self.subTest(bad=bad), self.assertRaises(org.Stale):
                self.o.start("regroup", bad)
        self.assertFalse(self.o._pass.locked())
        self.assertIsNone(self.o.summary()["task"])

    def test_si_algo_cambia_no_aplica_y_deja_la_vista_previa_nueva(self):
        p = self.preview()
        self.api.streams.append(s(4, "XX: UNO", account=4))
        with self.assertLogs("onda-home", "INFO"):
            self.o.start("regroup", p["id"])
            wait(self.o)
        self.assertEqual(self.api.channels[1]["streams"], [3, 1])
        self.assertEqual(self.o.summary()["preview"]["sources"], 2)
        self.assertNotEqual(self.o.summary()["preview"]["id"], p["id"])
        self.assertIsNone(self.o.summary()["last"])

    def test_vista_previa_fallida(self):
        self.api.channels[1]["streams"] = [77]  # lista a medias
        with self.assertLogs("onda-home", "ERROR"):
            p = self.preview()
        self.assertTrue(p["failed"])
        with self.assertRaises(org.Stale):
            self.o.start("regroup", p["id"])


class Numerar(Base):
    def setUp(self):
        # «M+ Vamos» va del 50 al 11, donde está «Otro», que sube al 12 (libre); el 1100 es de otra herramienta.
        self.api = FakeApi([ch(1, "M+ Vamos", [1]), ch(2, "Otro", [2]), ch(3, "LA 1", [3])], [s(1, "A"), s(2, "B"), s(3, "C")])
        self.api.channels[1]["channel_number"], self.api.channels[2]["channel_number"] = 50.0, 11.0
        self.api.channels[3]["channel_number"] = 1.0
        self.t = [ts(2026, 12, 7, 12)]
        self.o = self.make(self.api, 'ignorar = ["1100-1199"]\n', clock=lambda: self.t[0])

    def preview(self):
        self.o.start("number_preview")
        wait(self.o)
        return self.o.summary()["numbering"]

    def numbers(self):
        return {c["name"]: c["channel_number"] for c in self.api.channels.values()}

    def test_vista_previa_numerar_y_deshacer(self):
        p = self.preview()
        self.assertEqual((p["template"], p["matched"], p["failed"]), ("Movistar Plus+", 2, False))
        self.assertEqual(p["moves"], [{"channel": "M+ Vamos", "from": 50, "to": 11, "dial": True},
                                      {"channel": "Otro", "from": 11, "to": 12, "dial": False}])
        self.assertEqual(self.api.writes, [])
        with self.assertLogs("onda-home", "INFO"):
            self.o.start("number", p["id"])
            wait(self.o)
        self.assertEqual(self.numbers(), {"M+ Vamos": 11, "Otro": 12, "LA 1": 1.0})
        self.assertIsNone(self.o.summary()["numbering"])
        self.assertEqual(self.o.summary()["undo"]["channels"], 2)
        self.assertEqual(org.load_state(self.o._path)["numeracion"]["antes"]["1"], {"uuid": "uuid-1", "a": 11, "numero": 50.0})
        p2 = self.preview()  # ya numerado: sin movimientos, confirmarlo no pierde el deshacer
        self.assertEqual(p2["moves"], [])
        self.o.start("number", p2["id"])
        wait(self.o)
        self.assertEqual(self.o.summary()["undo"]["channels"], 2)
        with self.assertLogs("onda-home", "INFO"):
            self.o.start("number_undo")
            wait(self.o)
        self.assertEqual(self.numbers(), {"M+ Vamos": 50.0, "Otro": 11.0, "LA 1": 1.0})
        self.assertIsNone(self.o.summary()["undo"])
        with self.assertRaises(org.NothingToUndo):
            self.o.start("number_undo")

    def test_sin_vista_previa_vigente_o_si_algo_cambia_no_numera(self):
        with self.assertRaises(org.Stale):
            self.o.start("number", "x")
        p = self.preview()
        self.api.channels[2]["channel_number"] = 30.0  # «Otro» ya no estorba
        with self.assertLogs("onda-home", "INFO"):
            self.o.start("number", p["id"])
            wait(self.o)
        self.assertEqual(self.numbers()["M+ Vamos"], 50.0)
        self.assertEqual([m["channel"] for m in self.o.summary()["numbering"]["moves"]], ["M+ Vamos"])
        self.assertIsNone(self.o.summary()["undo"])

    def test_deshacer_no_toca_un_canal_que_ya_no_es_el_mismo_ni_uno_cambiado_despues(self):
        p = self.preview()
        with self.assertLogs("onda-home", "INFO"):
            self.o.start("number", p["id"])
            wait(self.o)
        self.api.channels[2]["uuid"] = "otro-uuid"  # se borró y su id es ahora de otro canal
        self.api.channels[1]["channel_number"] = 11.5  # lo movieron a mano después
        with self.assertLogs("onda-home", "INFO"):
            self.o.start("number_undo")
            wait(self.o)
        self.assertEqual(self.numbers(), {"M+ Vamos": 11.5, "Otro": 12, "LA 1": 1.0})

    def test_deshacer_que_falla_lo_ve_la_app(self):
        p = self.preview()
        with self.assertLogs("onda-home", "INFO"):
            self.o.start("number", p["id"])
            wait(self.o)
        real = self.api.__call__
        self.o._api = lambda m, path, body=None: (_ for _ in ()).throw(OSError("caído")) if m == "PATCH" else real(m, path, body)
        with self.assertLogs("onda-home", "ERROR"):
            self.o.start("number_undo")
            wait(self.o)
        self.assertEqual((self.o.summary()["undo"]["failed"], self.o.summary()["undo"]["channels"]), (True, 2))

    def test_numerar_en_dos_intentos_se_deshace_entero(self):
        real, api = self.o._api, self.api
        self.o._api = lambda m, path, body=None: (_ for _ in ()).throw(OSError("caído")) if (m, path) == ("PATCH", "/api/channels/channels/2/") \
            else real(m, path, body)
        p = self.preview()
        with self.assertLogs("onda-home", "ERROR"):
            self.o.start("number", p["id"])
            wait(self.o)
        self.assertEqual(self.numbers()["M+ Vamos"], 11)  # el primero ya se movió
        self.o._api = real
        p = self.preview()
        with self.assertLogs("onda-home", "INFO"):
            self.o.start("number", p["id"])
            wait(self.o)
        self.assertEqual(self.o.summary()["undo"]["channels"], 2)
        with self.assertLogs("onda-home", "INFO"):
            self.o.start("number_undo")
            wait(self.o)
        self.assertEqual({c["name"]: c["channel_number"] for c in api.channels.values()}, {"M+ Vamos": 50.0, "Otro": 11.0, "LA 1": 1.0})

    def test_un_canal_fijado_con_numero_no_se_mueve(self):
        o = self.make(self.api, '[[canal]]\nnombre = "Otro"\nnumero = 11\n', clock=lambda: self.t[0])
        o.start("number_preview")
        wait(o)
        self.assertEqual(o.summary()["numbering"]["moves"], [])  # el 11 es de «Otro»: «M+ Vamos» no va


class Configuracion(Base):
    def test_la_de_la_app_manda_sobre_el_fichero(self):
        o = self.make(FakeApi([], []), 'grupos = "^XX"\n')
        conf, origin = org.read_config(self.dir, self._rules_file())
        self.assertEqual((conf["grupos"], origin), ("^XX", "fichero"))
        saved = org.write_config(self.dir, {"grupos_lista": ["XX| NACIONALES"]})
        self.assertEqual(org.read_config(self.dir, self._rules_file()), (saved, "app"))
        self.assertEqual(o._rules().group_names, frozenset({"xx| nacionales"}))
        self.assertEqual(org.read_config(self.dir, "/no/existe")[1], "app")
        self.assertEqual(org.read_config(tempfile.mkdtemp(), "/no/existe"), (org.clasificar.config_from({}), "ninguna"))
        with self.assertRaises(ValueError):
            org.write_config(self.dir, {"crear": "si"})
        self.assertEqual(org.read_config(self.dir, self._rules_file()), (saved, "app"))  # la mala no se guarda

    def test_grupos_con_streams_de_proveedor(self):
        api = FakeApi([], [])
        api.groups = [{"id": 1, "name": "b", "m3u_accounts": [{"stream_count": 3}]}, {"id": 2, "name": "Vacío", "m3u_accounts": [{"stream_count": 0}]},
                      {"id": 3, "name": "Mío"}, {"id": 4, "name": "A", "m3u_accounts": [{"stream_count": 1}, {"stream_count": 0}]}]
        self.assertEqual(org.provider_groups(api), ["A", "b"])


if __name__ == "__main__":
    unittest.main()
