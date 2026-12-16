"""Selftest de reglas.py: qué se borra solo y qué se conserva.

python tests/test_reglas.py        (o pytest tests/test_reglas.py)
"""
import pathlib
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
from onda.video import reglas as r  # noqa: E402
from onda.comun.dispatcharr import UpstreamError  # noqa: E402

NOW = datetime(2026, 11, 22, 18, 0, tzinfo=timezone.utc)
H = timedelta(hours=1)


def rec(channel, title, start_h, hours=2.0, status=None, temp=False, rid=7, ends_h=None):
    """`ends_h`: cuándo acaba de verdad la grabación (con su margen, o alargada), si no es cuando su programa."""
    start = NOW + start_h * H
    window = {"start_time": r.grabaciones.iso(start), "end_time": r.grabaciones.iso(start + hours * H)}
    cp = {"program": {"title": title, **window}}
    if ends_h is not None:
        window = {**window, "end_time": r.grabaciones.iso(NOW + ends_h * H)}
    if status:
        cp["status"] = status
    if temp:
        cp["onda_temp"] = True
    return {"id": rid, "channel": channel, **window, "custom_properties": cp}


class Temporales(unittest.TestCase):
    def test_se_borra_lo_de_avisos_a_las_horas_de_acabar(self):
        keep = timedelta(hours=3)
        recs = [
            rec(1, "De aviso, acabó hace 4 h", -6, status="completed", temp=True, rid=2),
            rec(1, "A mano, acabó hace 4 h", -6, status="completed", rid=3),
            rec(1, "De aviso, acabó hace 1 h", -3, status="completed", temp=True, rid=4),
            rec(1, "De aviso, sigue grabando", -6, status="recording", temp=True, rid=5),
            rec(1, "De aviso, falló", -6, temp=True, rid=6),
            "raro",
        ]
        self.assertEqual(r.expired(recs, NOW, keep), [2, 6])

    def test_lo_conservado_no_se_borra(self):
        old = [rec(1, "De aviso", -6, status="completed", temp=True, rid=2)]
        self.assertEqual((r.expired(old, NOW, 3 * H), r.expired(old, NOW, 3 * H, {2})), ([2], []))
        self.assertFalse(r.temporary(old[0], {2}))

    def test_con_dias_tambien_se_borra_lo_grabado_a_mano_salvo_lo_conservado(self):
        recs = [
            rec(1, "A mano, acabó hace 4 días", -98, status="completed", rid=2),
            rec(1, "A mano, acabó hace 2 días", -50, status="completed", rid=3),
            rec(1, "A mano, conservada", -98, status="completed", rid=4),
            rec(1, "A mano, sigue grabando", -98, status="recording", rid=5),
        ]
        self.assertEqual(r.expired(recs, NOW, 3 * H, {4}, older=timedelta(days=3)), [2])
        self.assertEqual(r.expired(recs, NOW, 3 * H, {4}), [])

    def test_lo_grabado_a_mano_no_es_temporal(self):
        self.assertTrue(r.temporary(rec(1, "De aviso", 1, temp=True)))
        self.assertFalse(r.temporary(rec(1, "A mano", 1)))


class Fake:
    """Un Dispatcharr de mentira para Auto: ajustes y grabaciones."""

    def __init__(self):
        self.settings, self.recs, self.calls = [], [], []

    def __call__(self, method, path, body=None):
        self.calls.append((method, path.split("?")[0]))
        if path == "/api/core/settings/" and method == "GET":
            return self.settings
        if path == "/api/core/settings/" and method == "POST":
            self.settings.append({"id": 19, **body})
            return self.settings[-1]
        if path == "/api/core/settings/19/" and method == "PATCH":
            self.settings[0]["value"] = body["value"]
            return self.settings[0]
        if path == "/api/channels/recordings/" and method == "GET":
            return self.recs
        if path.startswith("/api/channels/recordings/") and method == "DELETE":
            self.recs = [x for x in self.recs if f"/{x['id']}/" not in path]
            return None
        raise AssertionError(f"llamada inesperada: {method} {path}")


class Planificador(unittest.TestCase):
    def setUp(self):
        self._real = r.datetime
        r.datetime = type("Reloj", (datetime,), {"now": classmethod(lambda cls, tz=None: NOW)})

    def tearDown(self):
        r.datetime = self._real

    def test_un_listado_raro_no_da_por_borrado_lo_conservado(self):
        api = Fake()
        api.recs = [rec(5, "Concierto", -2.2, status="recording", temp=True, rid=1, ends_h=0.3)]
        auto = r.Auto(api)
        auto.conserve(1)
        real = api.__call__
        weird = lambda m, p, b=None: {"results": []} if p == "/api/channels/recordings/" and m == "GET" else real(m, p, b)
        with self.assertRaises(UpstreamError):
            r.Auto(weird).run()
        self.assertEqual(auto.kept(), {1})

    def test_una_pasada_fallida_se_repite_pronto(self):
        waits = []
        auto = r.Auto(lambda *a: (_ for _ in ()).throw(OSError("caído")))
        auto._wake = type("W", (), {"wait": lambda self, t: (waits.append(t), auto._stop.set()), "clear": lambda self: None, "set": lambda self: None})()
        with self.assertLogs("onda-home", "WARNING"):
            auto.loop()
        self.assertEqual(waits, [r.RETRY])

    def test_conservar_se_apunta_en_un_ajuste_propio_y_se_olvida_al_borrarse(self):
        api = Fake()
        api.recs = [rec(1, "De aviso", -6, status="completed", temp=True, rid=1), rec(1, "Otra", -6, status="completed", temp=True, rid=2)]
        auto = r.Auto(api)
        api.recs.append(rec(1, "A mano", -6, status="completed", rid=3))
        self.assertTrue(auto.conserve(1))  # sin ajuste aún: lo crea
        self.assertTrue(auto.conserve(3))  # la que no era temporal ni se apunta
        self.assertFalse(auto.conserve(99))
        self.assertEqual(api.settings, [{"id": 19, "key": "onda_reglas", "name": "Onda: grabaciones conservadas", "value": {"keep": [1]}}])
        auto.run()
        self.assertEqual([x["id"] for x in api.recs], [1, 3])  # la otra temporal, caducada, se borra
        api.recs = []  # vacía puede ser Dispatcharr arrancando: no se olvida qué se conservaba
        auto.run()
        self.assertEqual(api.settings[0]["value"], {"keep": [1]})
        api.recs = [rec(1, "A mano", -6, status="completed", rid=3)]
        auto.run()
        self.assertEqual(api.settings[0]["value"], {"keep": []})

    def test_con_dias_lo_grabado_a_mano_se_ofrece_conservar_y_se_conserva(self):
        api = Fake()
        api.recs = [rec(1, "A mano", -98, status="completed", rid=1), rec(1, "Otra a mano", -98, status="completed", rid=2)]
        auto = r.Auto(api, older=timedelta(days=3))
        self.assertTrue(auto.temp(api.recs[0], set()))
        self.assertTrue(auto.conserve(1))
        self.assertFalse(auto.temp(api.recs[0], auto.kept()))
        auto.run()
        self.assertEqual([x["id"] for x in api.recs], [1])

    def test_un_ajuste_ilegible_no_borra_nada(self):
        api = Fake()
        api.recs = [rec(1, "Conservada", -6, status="completed", temp=True, rid=1)]
        api.settings = [{"id": 19, "key": "onda_reglas", "value": "roto"}]
        r.Auto(api).run()
        self.assertEqual(len(api.recs), 1)
        api.settings = {"results": []}
        with self.assertRaises(UpstreamError):
            r.Auto(api).run()
        self.assertEqual(len(api.recs), 1)

    def test_cada_pasada_borra_lo_temporal_caducado_salvo_lo_que_se_esta_viendo(self):
        api = Fake()
        api.recs = [rec(1, "De aviso", -6, status="completed", temp=True, rid=1), rec(1, "Viéndose", -6, status="completed", temp=True, rid=2),
                    rec(1, "A mano", -6, status="completed", rid=3)]
        r.Auto(api, watching=lambda rid: rid == 2).run()
        self.assertEqual(sorted(x["id"] for x in api.recs), [2, 3])

    def test_un_borrado_que_falla_no_frena_los_demas(self):
        api = Fake()
        api.recs = [rec(1, "Rebelde", -6, status="completed", temp=True, rid=1), rec(1, "De aviso", -6, status="completed", temp=True, rid=2)]
        real = api.__call__
        def flaky(m, p, b=None):
            if m == "DELETE" and p == "/api/channels/recordings/1/":
                raise OSError("http 500")
            return real(m, p, b)
        with self.assertLogs("onda-home", "WARNING") as logs:
            r.Auto(flaky).run()
        self.assertEqual([x["id"] for x in api.recs], [1])
        self.assertIn("no se pudo borrar la 1", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
