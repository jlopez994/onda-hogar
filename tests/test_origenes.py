"""Selftest de origenes.py: qué se mide de lo que se ve y en qué orden quedan los orígenes.

python tests/test_origenes.py        (o pytest tests/test_origenes.py)
"""
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
from onda.canales import origenes as o  # noqa: E402


def st(sid, state="active", started=1000.0, speed=1.02, resolution="1920x1080", fps=25.0, uuid="u1"):
    return {"channel_id": uuid, "stream_id": sid, "state": state, "started_at": started, "ffmpeg_speed": speed,
            "resolution": resolution, "source_fps": fps, "url": "http://no-se-guarda"}


def run(samples, chosen=frozenset(), measured=lambda s: s):
    """Muestras [(t, [estado de canal…])] seguidas; devuelve (medidas, cambios)."""
    origins, runs, switched = {}, {}, []
    for t, status in samples:
        origins, runs, sw = o.observe(origins, runs, status, t, set(chosen), measured)
        switched += sw
    return origins, switched


def stream(sid, account=1, resolution=None, fps=None, **extra):
    stats = {"resolution": resolution, "source_fps": fps} if resolution else {}
    return {"id": sid, "m3u_account": account, "stream_stats": stats, **extra}


class Medir(unittest.TestCase):
    def test_cuenta_tiempo_visto_y_lento_tras_el_arranque(self):
        origins, _ = run([(1000, [st(5, "connecting")]), (1004, [st(5)]), (1019, [st(5, speed=0.7)]),
                          (1034, [st(5, speed=0.7)]), (1049, [st(5)])])
        self.assertEqual(origins["5"]["s"], 45)
        self.assertEqual(origins["5"]["lento"], 15)  # el de 1019 aún va a ráfaga
        self.assertEqual((origins["5"]["arranques"], origins["5"]["lentos"]), (1, 0))
        self.assertEqual((origins["5"]["alto"], origins["5"]["fps"]), (1080, 25.0))
        self.assertNotIn("url", str(origins))

    def test_arranque_lento_y_arranque_sin_ver(self):
        slow, _ = run([(1000, [st(5, "initializing")]), (1015, [st(5)])])
        self.assertEqual((slow["5"]["arranques"], slow["5"]["lentos"]), (1, 1))
        unseen, _ = run([(1030, [st(5)])])  # ya activo y con 30 s: no se sabe cuánto tardó
        self.assertNotIn("arranques", unseen.get("5", {}))

    def test_cambio_de_origen_es_fallo_del_anterior_salvo_si_se_pidio(self):
        samples = [(1000, [st(5)]), (1015, [st(7)])]
        origins, switched = run(samples)
        self.assertEqual(origins["5"]["fallos"], 1)
        self.assertEqual(switched, [("u1", 7)])
        origins, switched = run(samples, chosen={("u1", 7)})
        self.assertNotIn("fallos", origins.get("5", {}))
        self.assertEqual(switched, [("u1", 7)])

    def test_un_canal_que_vuelve_a_arrancar_no_es_un_cambio(self):
        origins, switched = run([(1000, [st(5)]), (1015, [st(7, started=1012.0)])])
        self.assertEqual(switched, [])
        self.assertNotIn("fallos", origins.get("5", {}))

    def test_error_cuenta_una_vez(self):
        origins, _ = run([(1000, [st(5, "error")]), (1015, [st(5, "error")])])
        self.assertEqual(origins["5"]["fallos"], 1)

    def test_lo_que_no_se_entiende_no_cuenta(self):
        origins, _ = run([(1000, ["x", {"channel_id": 3}, st("abc"), {**st(5), "started_at": None}])])
        self.assertEqual(origins, {})

    def test_las_medidas_pasan_por_el_filtro(self):
        origins, _ = run([(1000, [st(5)])], measured=lambda s: {})
        self.assertNotIn("alto", origins.get("5", {}))


class Nivel(unittest.TestCase):
    def test_sin_datos_es_neutro(self):
        self.assertEqual(o.level({"s": 600, "fallos": 9}), o.NEUTRAL)

    def test_umbrales_con_histeresis(self):
        hour = {"s": 3600.0}
        self.assertEqual(o.level({**hour, "fallos": 0}), o.GOOD)
        self.assertEqual(o.level({**hour, "fallos": 1.2}), o.NEUTRAL)
        self.assertEqual(o.level({**hour, "fallos": 1.2, "nivel": o.GOOD}), o.GOOD)
        self.assertEqual(o.level({**hour, "fallos": 2.5}), o.NEUTRAL)
        self.assertEqual(o.level({**hour, "fallos": 2.5, "nivel": o.BAD}), o.BAD)
        self.assertEqual(o.level({**hour, "fallos": 3}), o.BAD)
        self.assertEqual(o.level({**hour, "lento": 180}), o.GOOD)  # 5 % lento: medio fallo por hora
        self.assertEqual(o.level({**hour, "lento": 360}), o.NEUTRAL)
        self.assertEqual(o.level({**hour, "lento": 1080}), o.BAD)  # 30 % del tiempo lento

    def test_la_noche_rebaja_y_olvida_lo_que_ya_no_existe(self):
        out = o.nightly({"5": {"s": 3600.0, "fallos": 10}, "6": {"s": 100.0}, "x": {}}, alive={5})
        self.assertEqual(out, {"5": {"s": 3240.0, "fallos": 9.0, "nivel": o.BAD}})


class Orden(unittest.TestCase):
    def test_sin_datos_no_se_mueve_nada(self):
        streams = [stream(3, 1), stream(1, 1), stream(2, 2)]
        self.assertEqual(o.order(streams, {}), [3, 1, 2])

    def test_favorito_primero_y_carta_al_final(self):
        streams = [stream(9, 0, is_custom=True), stream(1), stream(2)]
        self.assertEqual(o.order(streams, {}, favorite=2), [2, 1, 9])

    def test_fiabilidad_antes_que_calidad(self):
        origins = {"1": {"nivel": o.BAD}, "3": {"nivel": o.GOOD}}
        streams = [stream(1, resolution="3840x2160"), stream(2), stream(3, resolution="1280x720")]
        self.assertEqual(o.order(streams, origins), [3, 2, 1])

    def test_calidad_solo_entre_medidos_y_sin_mover_los_demas(self):
        streams = [stream(1, resolution="1280x720"), stream(2), stream(3, resolution="1920x1080", fps=50.0),
                   stream(4, resolution="1920x1080", fps=25.0)]
        self.assertEqual(o.order(streams, {}), [3, 2, 4, 1])

    def test_hevc_detras_a_igual_altura(self):
        streams = [{**stream(1, resolution="1920x1080"), "stream_stats": {"resolution": "1920x1080", "video_codec": "hevc"}},
                   stream(2, resolution="1920x1080")]
        self.assertEqual(o.order(streams, {}), [2, 1])

    def test_caducados_detras(self):
        self.assertEqual(o.order([stream(1, is_stale=True), stream(2)], {}), [2, 1])

    def test_alterna_proveedores_a_igualdad_y_es_estable(self):
        streams = [stream(i, acc, resolution="1920x1080") for i, acc in [(1, 1), (2, 1), (3, 1), (4, 2)]]
        first = o.order(streams, {})
        self.assertEqual(first, [1, 4, 2, 3])
        by_id = {x["id"]: x for x in streams}
        self.assertEqual(o.order([by_id[i] for i in first], {}), first)

    def test_el_filtro_de_medidas_manda(self):
        streams = [stream(1, resolution="1280x720"), stream(2, resolution="1920x1080")]
        self.assertEqual(o.order(streams, {}, measured=lambda s: {}), [1, 2])

    def test_promoted(self):
        self.assertEqual(o.promoted([4, 5, 6], 6), [6, 4, 5])
        self.assertIsNone(o.promoted([6, 4], 6))
        self.assertIsNone(o.promoted([4, 5], 7))


if __name__ == "__main__":
    unittest.main()
