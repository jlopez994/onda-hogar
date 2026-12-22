"""La caja negra de cortes: quién tiene la culpa (lógica pura) y la ruta que los recibe.

python tests/test_cortes.py        (o pytest tests/test_cortes.py)
"""
import json
import pathlib
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
from onda.api import cortes  # noqa: E402
from onda.canales import culpable as c  # noqa: E402
from onda.comun import acceso  # noqa: E402
from onda.comun.dispatcharr import UpstreamError  # noqa: E402
import server as s  # noqa: E402

T = 1_800_000_000.0
A, B = "uuid-a", "uuid-b"


def ev(at: float, kind: str, uuid: str = A, **details: object) -> dict:
    """Como los da /api/core/system-events/ 0.35, con lo que nunca puede salir: nombres, URL e IP."""
    return {"id": 1, "event_type": kind, "channel_id": uuid, "channel_name": "Título secreto · 22/12 21:00",
            "timestamp": datetime.fromtimestamp(T + at, timezone.utc).isoformat(),
            "details": {"url": "http://proveedor/live/usuario/clave/1.ts", "client_ip": "10.0.0.9", **details}}


def cut(**over: object) -> c.Cut:
    return c.Cut(**{"channel": 1, "start": T, "duration": 12.0, "type": "carga", "end": "reabierto", "device": "tele-1", "user": "alice", **over})


def judge(k: c.Cut, *raw: dict, status: dict | None = None, others: list[c.Cut] | None = None, now: float = T + 60) -> c.Verdict:
    return c.classify(k, A, c.read_events({"events": [ev(-900, "channel_start", stream_id=10), *raw][::-1]}), status or {}, others or [], now)


class Culpable(unittest.TestCase):
    def test_el_origen_cambia_solo_y_la_culpa_es_del_de_antes(self):
        v = judge(cut(), ev(6, "stream_switch", reason="health_monitor", stream_id=20, previous_stream_id=10, previous_provider_name="prov"))
        self.assertEqual(v, c.Verdict("proveedor", "origen_caido", 10))

    def test_el_origen_reconecta_o_falla(self):
        for kind in ("channel_reconnect", "channel_error", "channel_buffering"):
            self.assertEqual(judge(cut(), ev(-8, kind, stream_id=10)), c.Verdict("proveedor", "origen_caido", 10), kind)

    def test_un_fallo_del_origen_de_hace_rato_no_cuenta(self):
        self.assertEqual(judge(cut(), ev(-300, "channel_reconnect", stream_id=10)).culprit, "sin_determinar")
        # Ni el de la vez anterior que se vio el canal, aunque sea reciente.
        v = judge(cut(), ev(-25, "channel_error", stream_id=9), ev(-20, "channel_stop"), ev(-18, "channel_start", stream_id=10))
        self.assertEqual((v.culprit, v.stream), ("sin_determinar", 10))

    def test_cambiar_de_origen_a_mano_no_es_culpa_de_nadie_salvo_que_el_nuevo_falle(self):
        manual = ev(-2, "stream_switch", reason="manual", stream_id=20, previous_stream_id=10)
        self.assertEqual(judge(cut(), manual).culprit, "cambio_manual")
        self.assertEqual(judge(cut(), manual, ev(1, "channel_error", stream_id=20)), c.Verdict("proveedor", "origen_caido", 20))

    def test_dos_proveedores_a_la_vez_es_la_salida_a_internet(self):
        mine = ev(3, "stream_switch", reason="health_monitor", previous_stream_id=10, previous_provider_name="uno")
        other = ev(5, "stream_switch", B, reason="health_monitor", previous_stream_id=30, previous_provider_name="dos")
        self.assertEqual(judge(cut(), mine, other).reason, "varios_proveedores_a_la_vez")
        # El mismo canal pasando por sus dos proveedores no lo demuestra.
        again = ev(9, "stream_switch", reason="health_monitor", previous_stream_id=20, previous_provider_name="dos")
        self.assertEqual(judge(cut(), mine, again).culprit, "proveedor")

    def test_arrancar_sin_haberse_parado_es_un_reinicio_de_dispatcharr(self):
        self.assertEqual(judge(cut(), ev(8, "channel_start", stream_id=10)), c.Verdict("dispatcharr", "reinicio", 10))
        # Parado y arrancado es la app reabriendo.
        self.assertNotEqual(judge(cut(), ev(7, "channel_stop"), ev(8, "channel_start", stream_id=10)).culprit, "dispatcharr")

    def test_lo_que_falla_al_reabrir_puede_ser_consecuencia(self):
        v = judge(cut(), ev(5, "channel_stop"), ev(6, "channel_start", stream_id=10), ev(9, "channel_reconnect", stream_id=10))
        self.assertEqual((v.culprit, v.reason), ("sin_determinar", "origen_falla_al_reabrir"))

    def test_con_el_canal_ya_cerrado_no_se_culpa_a_la_app(self):
        frozen = cut(type="congelado", buffer_s=9.0)
        self.assertEqual(judge(frozen, ev(-300, "channel_stop")), c.Verdict("sin_determinar", "canal_ya_cerrado"))
        # Salvo que se cerrara por fallar el origen.
        self.assertEqual(judge(frozen, ev(-9, "channel_error", stream_id=10), ev(-8, "channel_stop")).culprit, "proveedor")

    def test_dispatcharr_no_contesta(self):
        self.assertEqual(c.classify(cut(), A, None, None, [], T + 60).culprit, "dispatcharr")
        self.assertEqual(c.classify(cut(), A, None, None, [], T + 9000).culprit, "sin_determinar")  # ahora, no entonces
        self.assertEqual(c.classify(cut(), A, None, {}, [], T + 60).culprit, "sin_determinar")

    def test_origen_mas_lento_que_el_tiempo_real(self):
        slow = {"state": "active", "ffmpeg_speed": "0.91", "uptime": 900, "started_at": T - 840, "stream_id": 10}
        self.assertEqual(judge(cut(), status=slow), c.Verdict("proveedor", "origen_lento", 10))
        self.assertEqual(judge(cut(), status={**slow, "ffmpeg_speed": 1.01}).culprit, "sin_determinar")
        self.assertEqual(judge(cut(), status={**slow, "uptime": 40}).culprit, "sin_determinar")  # otra conexión, recién abierta
        self.assertEqual(judge(cut(), status=slow, now=T + 4000).culprit, "sin_determinar")

    def test_varios_aparatos_a_la_vez_descarta_la_app_y_la_wifi_de_uno(self):
        alone = cut(type="congelado", buffer_s=9.0)
        other = cut(device="tele-2", start=T + 4)
        self.assertEqual(judge(alone).culprit, "app")
        self.assertEqual(judge(alone, others=[other]), c.Verdict("sin_determinar", "varios_aparatos_a_la_vez", 10))
        self.assertEqual(judge(cut(failure="flujo"), others=[other]).reason, "flujo_roto_para_varios")
        self.assertEqual(judge(cut(failure="flujo"), others=[cut(device="tele-2", channel=2)]).culprit, "sin_determinar")

    def test_solo_un_aparato_y_el_origen_bien(self):
        self.assertEqual(judge(cut(failure="decodificador")).culprit, "app")
        self.assertEqual(judge(cut(failure="red")).reason, "conexion_perdida")
        self.assertEqual(judge(cut(failure="cerrado", duration=40)), c.Verdict("sin_determinar", "conexion_cerrada", 10))
        self.assertEqual(judge(cut(duration=40)).reason, "sin_datos_con_el_origen_bien")
        # Corto, o parado sin saber si tenía datos: no hay con qué decidir.
        self.assertEqual(judge(cut(duration=4)).culprit, "sin_determinar")
        self.assertEqual(judge(cut(type="congelado", duration=40)).culprit, "sin_determinar")

    def test_sin_eventos_que_lleguen_hasta_el_corte_no_se_decide(self):
        late = c.read_events({"events": [ev(20, "client_connect")]})
        for events in ([], late):
            self.assertEqual(c.classify(cut(failure="red"), A, events, {}, [], T + 60), c.Verdict("sin_determinar", "sin_eventos"))
        self.assertEqual(c.classify(cut(failure="red"), None, c.read_events({"events": [ev(-900, "channel_start")]}), {}, [], T).reason, "sin_eventos")

    def test_los_que_coinciden_uno_por_aparato(self):
        cuts = [cut(), cut(device="b", start=T + 15), cut(device="b", start=T + 5), cut(device="d", start=T + 60), cut(device="e", start=T - 100)]
        self.assertEqual([k.device for k in c.together(cuts[0], cuts)], ["b"])


class Entrada(unittest.TestCase):
    OK = {"channel": 7, "ago_s": 30, "duration_s": 12.5, "type": "carga", "end": "solo", "via": "ts", "failure": None, "buffer_s": 0.2}

    def test_vale_y_lo_que_no_conoce_queda_sin_decir(self):
        k = c.clean(self.OK, T)
        self.assertEqual((k.channel, k.start, k.duration, k.type, k.end, k.via, k.failure, k.buffer_s), (7, T - 30, 12.5, "carga", "solo", "ts", None, 0.2))
        new = c.clean({**self.OK, "type": "de-otra-version", "end": ["x"], "buffer_s": "mucho", "nuevo": 1}, T)
        self.assertEqual((new.type, new.end, new.buffer_s), (None, None, None))
        self.assertEqual(c.clean({**self.OK, "duration_s": 500}, T).duration, 30)  # no puede acabar en el futuro

    def test_no_vale(self):
        for bad in ({"channel": 0}, {"channel": True}, {"channel": "7"}, {"channel": 2**40}, {"ago_s": -1}, {"ago_s": 90_000},
                    {"ago_s": float("nan")}, {"duration_s": None}):
            self.assertIsNone(c.clean({**self.OK, **bad}, T), bad)
        self.assertIsNone(c.clean([1], T))

    def test_eventos_con_respuestas_raras(self):
        self.assertIsNone(c.read_events({"detail": "no"}))
        self.assertIsNone(c.read_events(None))
        self.assertEqual(c.read_events({"events": [None, {"channel_id": A, "timestamp": "ayer"}, {"channel_id": None}]}), [])


class Ruta(unittest.TestCase):
    CHANNEL = {"id": 7, "uuid": A, "channel_number": 11.0, "name": "Título secreto"}

    def setUp(self) -> None:
        self.answers = {
            "/api/channels/channels/7/": self.CHANNEL,
            "/api/channels/channels/7/streams/": [{"id": 10, "name": "Título secreto", "url": "http://p/live/u/clave/1.ts", "m3u_account": 3}],
            "/api/m3u/accounts/": [{"id": 3, "name": "Mi proveedor"}],
            "/proxy/ts/status": {"channels": []},
        }
        self.asked = []
        for target, fake in ((cortes, self.admin), (acceso, None)):
            p = mock.patch.object(target, "admin_call", fake) if fake else \
                mock.patch.object(target, "check_credentials", lambda cfg, u, p: (u, p) == ("alice", "xc-secreta"))
            p.start()
            self.addCleanup(p.stop)
        self.start()

    def admin(self, cfg, method: str, path: str):
        self.asked.append((method, path))
        if (path := path.split("?")[0]) not in self.answers:
            raise UpstreamError("http 500")
        return self.answers[path]

    def start(self, **over: object) -> None:
        app = s.make_server(s.Config(**{"port": 0, "fail_delay": 0.0, "api_key": "k", "cuts_wait": 60, **over}), host="127.0.0.1")
        threading.Thread(target=app.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(app.server_close)
        self.addCleanup(app.shutdown)
        self.app, self.url = app, f"http://127.0.0.1:{app.server_address[1]}{s.PATH_CUTS}"

    def post(self, cuts: object, password: str = "xc-secreta", **extra: object) -> tuple[int, dict]:
        body = json.dumps({"username": "alice", "password": password, "device": "android-1", "cuts": cuts, **extra}).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(self.url, data=body, method="POST"), timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def settle(self) -> None:
        """Da ya los veredictos que esperan: con esperas cortas, los de una prueba salían en la siguiente en una máquina lenta."""
        for t in self.app.cuts._timers:
            if not t.finished.is_set():
                t.cancel()
                t.function(*t.args)

    def logged(self, cuts: list, **extra: object) -> str:
        with self.assertLogs("onda-home", "INFO") as logs:
            self.assertEqual(self.post(cuts, **extra)[0], 200)
            self.settle()
        return "\n".join(m for m in (r.getMessage() for r in logs.records) if m.startswith("corte culpable="))

    def one(self, **over: object) -> dict:
        return {**Entrada.OK, **over}

    def test_deja_una_linea_por_corte_sin_nada_que_no_deba(self):
        now = datetime.now(timezone.utc).timestamp() - T
        self.answers["/api/core/system-events/"] = {"events": [
            ev(now - 25, "stream_switch", reason="health_monitor", stream_id=20, previous_stream_id=10, previous_stream_name="Título secreto"),
            ev(now - 900, "channel_start", stream_id=10, stream_name="Título secreto")]}
        out = self.logged([self.one()], name="Salón\n2026 corte culpable=falso", kind="androidtv", version="1.2.3")
        self.assertEqual(len(out.splitlines()), 1)
        self.assertRegex(out, r'^corte culpable=proveedor motivo=origen_caido inicio=\S+Z dur=12\.5 canal=7 numero=11 origen=10 proveedor="Mi proveedor" '
                              r'tipo=carga fin=solo via=ts fallo=- bufer=0\.2 otros=0 usuario=alice aparato=android-1 nombre="Salón2026 corte culpable=falso" app=androidtv version=1\.2\.3$')
        for secret in ("secreto", "xc-secreta", "clave", "http", "10.0.0.9"):
            self.assertNotIn(secret, out)
        # Una regla de alerta típica cuenta estas palabras en cualquier línea: un corte no es un fallo del servicio.
        self.assertNotRegex(out.lower(), "error|exception|panic|fatal|traceback")

    def test_solo_lee_la_api_de_dispatcharr(self):
        self.logged([self.one()])
        self.assertEqual({m for m, _ in self.asked}, {"GET"})
        self.assertFalse([p for _, p in self.asked if "/stream/" in p or "/live/" in p])

    def test_dos_aparatos_a_la_vez_se_cuentan(self):
        self.answers["/api/core/system-events/"] = {"events": [ev(-9e5, "channel_start", stream_id=10)]}
        out = self.logged([self.one()], device="a").splitlines() + self.logged([self.one()], device="b").splitlines()
        self.assertIn("otros=0", out[0])
        self.assertIn("motivo=varios_aparatos_a_la_vez", out[1])

    def test_dispatcharr_sin_contestar_no_pierde_el_corte(self):
        self.answers = {}
        self.assertIn("culpable=dispatcharr motivo=no_contesta", self.logged([self.one()]))
        self.assertEqual(len(self.asked), 3)  # sin preguntar además por el canal

    def test_la_cola_de_una_caida_no_hace_viejo_el_corte(self):
        clock, looked = [T + 60], threading.Event()
        box = cortes.Box(s.Config(), lambda: (clock[0], looked.set())[0])
        self.answers = {}
        waiting = threading.Thread(target=box._settle, args=([cut()],))
        with self.assertLogs("onda-home", "INFO") as logs:
            with box._turn:
                waiting.start()
                self.assertTrue(looked.wait(5))  # ya ha mirado la hora: ahora espera turno
                clock[0] += 600
            waiting.join(5)
        self.assertIn("motivo=no_contesta", logs.output[-1])

    def test_repetido_y_tope_por_aparato(self):
        self.assertEqual(self.post([self.one(), self.one(ago_s=29)]), (200, {"accepted": 1}))
        many = [self.one(ago_s=1000 + 60 * i) for i in range(10)]
        self.assertEqual(self.post(many)[1], {"accepted": 10})
        self.assertEqual(self.post([{**x, "ago_s": x["ago_s"] + 5000} for x in many])[1], {"accepted": cortes.MAX_PER_DEVICE - 11})

    def test_el_veredicto_sale_solo_al_pasar_la_espera(self):
        box = cortes.Box(s.Config(cuts_wait=0))
        with self.assertLogs("onda-home", "INFO") as logs:
            self.assertEqual(box.add([cut(start=time.time())]), 1)
            box._timers[0].join(5)
        self.assertIn("corte culpable=", logs.output[-1])

    def test_lleno_se_vacia_al_dar_los_veredictos(self):
        with mock.patch.object(cortes, "MAX_WAITING", 3):
            self.assertEqual(self.post([self.one(ago_s=1000 + 60 * i) for i in range(5)])[1], {"accepted": 3})
            self.assertEqual(self.post([self.one(ago_s=5000)], device="otro")[1], {"accepted": 0})
            self.settle()
            self.assertEqual(self.post([self.one(ago_s=5000)], device="otro")[1], {"accepted": 1})

    def test_una_tanda_lee_lo_comun_una_vez(self):
        out = self.logged([self.one(ago_s=1000 + 60 * i) for i in range(10)])
        self.assertEqual(len(out.splitlines()), 10)
        self.assertEqual(len(self.asked), 5)

    def test_un_veredicto_que_revienta_no_ocupa_sitio(self):
        with mock.patch.object(cortes, "lines", side_effect=ValueError), self.assertLogs("onda-home", "WARNING"):
            self.post([self.one()])
            self.settle()
        self.assertEqual(self.app.cuts._waiting, 0)

    def test_lo_viejo_se_borra(self):
        clock = [T]
        box = cortes.Box(s.Config(cuts_wait=60), lambda: clock[0])
        self.addCleanup(box.close)
        self.assertEqual(box.add([cut()]), 1)
        clock[0] += cortes.KEPT + 1
        box.add([cut(start=clock[0])])
        self.assertEqual(len(box._recent), 1)

    def test_lo_que_no_vale(self):
        self.assertEqual(self.post([self.one()], password="mala")[0], 401)
        for bad in (None, {}, [], [self.one(channel=0)], [self.one()] * 11):
            self.assertEqual(self.post(bad), (400, {"error": "peticion_invalida"}), bad)
        self.assertEqual(self.post([self.one(relleno="x" * 5000)])[0], 400)
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(self.url, timeout=5)
        self.assertEqual(e.exception.code, 405)
        e.exception.close()

    def test_cupo_y_sin_clave(self):
        self.start(cuts_max=1)
        self.assertEqual([self.post([self.one()])[0] for _ in range(2)], [200, 429])
        self.start(api_key="")
        self.assertEqual(self.post([self.one()]), (503, {"error": "no_configurado"}))


if __name__ == "__main__":
    unittest.main()
