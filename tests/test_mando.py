"""Selftest de mando.py: presencia de las teles, órdenes y espera larga.

python tests/test_mando.py        (o pytest tests/test_mando.py)
"""
import pathlib
import sys
import threading
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
from onda.api import mando as m  # noqa: E402

STATS = {"via": "ts", "resolution": "1920x1080", "fps": 25.0, "dropped": 3, "buffer_s": 9.6, "kbps": 6120.0,
         "video": "h264", "audio": "aac"}
STATE = {"channel": 7, "name": "Noticias", "title": None, "paused": False, "behind_s": 0, "stats": STATS}


class Remote(unittest.TestCase):
    def setUp(self):
        self.t = [0.0]
        self.r = m.Remote(clock=lambda: self.t[0])

    def test_acepta_la_apple_tv_y_no_otros_tipos(self):
        self.r.report("ana", "atv-1", "Salón", "appletv", STATE, 0)
        self.assertEqual([t["kind"] for t in self.r.tvs()], ["appletv"])
        with self.assertRaises(m.Invalid):
            self.r.report("ana", "x-1", None, "roku", STATE, 0)

    def test_ve_las_teles_encendidas_de_cualquier_usuario(self):
        self.r.report("ana", "lg-1", "Salón", "lg", STATE, 0)
        self.r.report("bob", "lg-2", None, "lg", STATE, 0)
        self.assertEqual([(x["device"], x["name"]) for x in self.r.tvs()], [("lg-1", "Salón"), ("lg-2", "lg-2")])
        self.assertTrue(self.r.order("lg-2", {"action": "stop"}))  # de otro usuario, también
        self.t[0] = m.ONLINE_S
        self.assertEqual(self.r.tvs(), [])
        self.assertFalse(self.r.order("lg-1", {"action": "stop"}))  # apagada

    def test_una_tele_con_dos_usuarios_sale_una_vez(self):
        self.r.report("ana", "lg-1", "Antes", "lg", STATE, 0)
        self.t[0] = 5.0
        self.r.report("bob", "lg-1", "Ahora", "lg", STATE, 0)  # volvió a entrar con otro usuario
        self.assertEqual([x["name"] for x in self.r.tvs()], ["Ahora"])
        self.r.order("lg-1", {"action": "stop"})
        self.assertEqual(self.r.report("bob", "lg-1", None, "lg", STATE, 0), [{"action": "stop"}])

    def test_la_tele_recoge_sus_ordenes_una_vez(self):
        self.r.report("ana", "lg-1", None, "lg", STATE, 0)
        self.assertTrue(self.r.order("lg-1", {"action": "tune", "channel": 5}))
        self.assertEqual(self.r.report("ana", "lg-1", None, "lg", STATE, 0), [{"action": "tune", "channel": 5}])
        self.assertEqual(self.r.report("ana", "lg-1", None, "lg", STATE, 0), [])

    def test_una_orden_vieja_caduca(self):
        self.r.report("ana", "lg-1", None, "lg", STATE, 0)
        self.r.order("lg-1", {"action": "pause"})
        self.t[0] = m.ORDER_TTL_S
        self.assertEqual(self.r.report("ana", "lg-1", None, "lg", STATE, 0), [])

    def test_tope_de_teles_por_usuario(self):
        for i in range(m.MAX_TVS_PER_USER):
            self.r.report("ana", f"tv-{i}", None, "lg", STATE, 0)
        with self.assertRaises(m.Invalid):
            self.r.report("ana", "una-mas", None, "lg", STATE, 0)
        self.r.report("ana", "tv-0", None, "lg", STATE, 0)  # las suyas siguen
        self.r.report("bob", "tv-0", None, "lg", STATE, 0)  # y los demás también

    def test_validacion(self):
        with self.assertRaises(m.Invalid):
            self.r.report("ana", "lg-1", None, {"x": 1}, STATE, 0)
        with self.assertRaises(m.Invalid):
            m.clean_order({"action": "tune", "channel": True})
        with self.assertRaises(m.Invalid):
            m.clean_order({"action": "borrar"})
        with self.assertRaises(m.Invalid):
            m.clean_state({**STATE, "behind_s": -1})
        self.assertEqual(m.clean_order({"action": "seek", "seconds": -10, "channel": 3}), {"action": "seek", "seconds": -10})
        self.assertEqual(m.clean_state({**STATE, "name": "A\nB", "extra": 1})["name"], "AB")
        self.assertEqual(m.clean_order({"action": "source", "channel": 7, "delta": 1}), {"action": "source", "channel": 7})
        with self.assertRaises(m.Invalid):
            m.clean_order({"action": "source"})
        self.assertEqual(m.clean_order({"action": "reload", "channel": 7}), {"action": "reload"})
        self.assertIsNone(m.clean_state(STATE)["direct"])
        self.assertIs(m.clean_state({**STATE, "direct": True})["direct"], True)
        self.assertIsNone(m.clean_state({**STATE, "direct": 1})["direct"])

    def test_mosaico(self):
        self.assertEqual(m.clean_order({"action": "focus", "delta": -1, "channel": 3}), {"action": "focus", "delta": -1})
        with self.assertRaises(m.Invalid):
            m.clean_order({"action": "focus"})
        self.assertEqual(m.clean_order({"action": "layout", "delta": 1}), {"action": "layout"})
        self.assertIsNone(m.clean_state(STATE)["mosaic"])
        good = {"windows": 2, "focus": 1, "layout": "split", "extra": 1}
        self.assertEqual(m.clean_state({**STATE, "mosaic": good})["mosaic"], {"windows": 2, "focus": 1, "layout": "split"})
        for bad in ({**good, "windows": 4}, {**good, "focus": 2}, {**good, "layout": "grid"}, {**good, "windows": True}, [1]):
            self.assertIsNone(m.clean_state({**STATE, "mosaic": bad})["mosaic"])


class Wait(unittest.TestCase):
    def test_la_espera_vuelve_en_cuanto_llega_una_orden(self):
        r = m.Remote()
        r.report("ana", "lg-1", None, "lg", STATE, 0)
        got = []
        th = threading.Thread(target=lambda: got.append(r.report("ana", "lg-1", None, "lg", STATE, 5)))
        th.start()
        time.sleep(0.1)
        started = time.monotonic()
        r.order("lg-1", {"action": "live"})
        th.join(2)
        self.assertEqual(got, [[{"action": "live"}]])
        self.assertLess(time.monotonic() - started, 1)

    def test_una_espera_nueva_suelta_la_anterior(self):
        r = m.Remote()
        got = []
        th = threading.Thread(target=lambda: got.append(r.report("ana", "lg-1", None, "lg", STATE, 5)))
        th.start()
        time.sleep(0.1)
        r.order("lg-1", {"action": "stop"})  # puede recogerla cualquiera de las dos, nunca las dos
        second = r.report("ana", "lg-1", None, "lg", STATE, 0.2)
        th.join(2)
        self.assertFalse(th.is_alive())
        self.assertEqual(sorted(map(len, got + [second])), [0, 1])

    def test_contar_el_estado_sin_esperar_no_suelta_la_espera(self):
        r = m.Remote()
        got = []
        th = threading.Thread(target=lambda: got.append(r.report("ana", "lg-1", None, "lg", STATE, 5)))
        th.start()
        time.sleep(0.1)
        self.assertEqual(r.report("ana", "lg-1", None, "lg", {**STATE, "channel": 8}, 0), [])
        time.sleep(0.1)
        self.assertTrue(th.is_alive())
        r.order("lg-1", {"action": "volume", "delta": -1})
        th.join(1)
        self.assertEqual(got, [[{"action": "volume", "delta": -1}]])
        self.assertEqual(r.tvs()[0]["state"]["channel"], 8)


class Estadisticas(unittest.TestCase):
    def test_se_guardan_redondeadas_y_lo_que_aun_no_se_sabe_va_a_none(self):
        self.assertEqual(m.clean_state(STATE)["stats"], STATS)
        blank = {"via": "diferido"}
        self.assertEqual(m.clean_stats(blank), {"via": "diferido", "resolution": None, "fps": None, "dropped": None,
                                               "buffer_s": None, "kbps": None, "video": None, "audio": None})
        self.assertEqual(m.clean_stats({**STATS, "fps": 24.976})["fps"], 25.0)

    def test_sin_stats_o_sin_via_no_vale(self):
        for bad in ({k: v for k, v in STATE.items() if k != "stats"}, {**STATE, "stats": None}, {**STATE, "stats": {**STATS, "via": "vhs"}},
                    {**STATE, "stats": {**STATS, "via": ["ts"]}}, {**STATE, "stats": {**STATS, "via": {"ts": 1}}}):
            with self.assertRaises(m.Invalid):
                m.clean_state(bad)

    def test_una_cifra_rara_va_a_none_y_no_tumba_el_aviso(self):
        for k, v in (("resolution", "1080p"), ("fps", -1), ("fps", True), ("dropped", 1.5), ("dropped", -2),
                     ("buffer_s", 99999), ("kbps", "6000"), ("video", 264), ("audio", {"codec": "aac"})):
            with self.subTest(k=k):
                self.assertIsNone(m.clean_stats({**STATS, k: v})[k])


if __name__ == "__main__":
    unittest.main()

