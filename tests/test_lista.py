"""La lista del diferido sin lo que el proveedor repite: con trozos inventados y, si hay ffmpeg, con los suyos.

python tests/test_lista.py
"""
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
from onda.video import lista, pistas  # noqa: E402


def raw(names: list[str], sequence: int = 0, breaks: tuple[str, ...] = ()) -> bytes:
    out = ["#EXTM3U", "#EXT-X-VERSION:6", "#EXT-X-TARGETDURATION:2", f"#EXT-X-MEDIA-SEQUENCE:{sequence}", "#EXT-X-INDEPENDENT-SEGMENTS"]
    for n in names:
        out += [*(["#EXT-X-DISCONTINUITY"] if n in breaks else []), "#EXTINF:2.000000,", n]
    return "\n".join([*out, ""]).encode()


class Case:
    """Trozos con su contenido (letras: fotogramas clave) y su hora de llegada."""

    def __init__(self, *segments: tuple[str, float]) -> None:
        self.frames = {f"{i}.ts": tuple(c.encode() for c in frames) for i, (frames, _) in enumerate(segments)}
        self.at = {f"{i}.ts": at for i, (_, at) in enumerate(segments)}
        self.list = lista.Playlist(self.frames.__getitem__, self.at.__getitem__)

    def serve(self, now: float, sequence: int = 0, breaks: tuple[str, ...] = ()) -> bytes:
        names = [n for n, at in self.at.items() if at <= now and int(n[:-3]) >= sequence]
        return self.list.serve(raw(names, sequence, breaks), now)[0]


def names(data: bytes) -> list[str]:
    return [x.decode() for x in data.splitlines() if x and not x.startswith(b"#")]


class ListaTest(unittest.TestCase):
    def test_sin_repeticiones_es_la_de_ffmpeg_con_el_punto_de_inicio(self) -> None:
        data = Case(("a", 0), ("b", 2), ("c", 4)).serve(4)
        self.assertEqual(names(data), ["0.ts", "1.ts", "2.ts"])
        self.assertIn(b"#EXT-X-SERVER-CONTROL:HOLD-BACK=16.0\n#EXT-X-MEDIA-SEQUENCE:0\n", data)
        self.assertNotIn(b"#EXT-X-DISCONTINUITY\n", data)

    # Lo medido en La 1: el trozo del corte (3) trae el final de lo nuevo (d) y el principio de lo repetido (a).
    CUT = (("a", 0), ("b", 2), ("c", 4), ("da", 6), ("b", 6.1), ("c", 6.2), ("d", 6.3), ("e", 6.4), ("f", 8.4), ("g", 10.4))

    def test_lo_repetido_tras_un_corte_no_sale_y_no_se_pierde_nada(self) -> None:
        c = Case(*self.CUT)
        self.assertEqual(names(c.serve(6)), ["0.ts", "1.ts", "2.ts"])  # el 3 empieza algo ya visto: se espera a saber qué es
        data = c.serve(9)
        self.assertEqual(names(data), ["0.ts", "1.ts", "2.ts", "6.ts", "7.ts", "8.ts"])
        self.assertEqual(data.count(b"#EXT-X-DISCONTINUITY\n"), 1)
        self.assertIn(b"#EXT-X-DISCONTINUITY\n#EXTINF:2.000000,\n6.ts", data)

    def test_no_cambia_lo_ya_publicado_y_la_numeracion_sigue(self) -> None:
        c = Case(*self.CUT)
        c.serve(4)
        c.serve(7)
        data = c.serve(10.4, sequence=6)  # ffmpeg ya ha borrado los seis primeros, tres de ellos sin publicar
        self.assertEqual(names(data), ["6.ts", "7.ts", "8.ts", "9.ts"])
        self.assertIn(b"#EXT-X-MEDIA-SEQUENCE:3\n#EXT-X-DISCONTINUITY-SEQUENCE:0\n", data)
        data = c.serve(10.4, sequence=7)  # y con él se fue la discontinuidad
        self.assertIn(b"#EXT-X-MEDIA-SEQUENCE:4\n#EXT-X-DISCONTINUITY-SEQUENCE:1\n", data)

    def test_una_lectura_fallida_no_deshace_lo_publicado(self) -> None:
        c = Case(("a", 0), ("b", 2), ("c", 4))
        before = c.serve(4)
        self.assertEqual(c.list.serve(b"", 4)[1], 0)
        self.assertEqual(c.serve(4), before)

    def test_con_trozos_largos_el_inicio_se_aleja(self) -> None:
        data = lista.Playlist(lambda n: (), lambda n: 0.0).serve(raw(["0.ts"]).replace(b"DURATION:2", b"DURATION:8"), 1)[0]
        self.assertIn(b"HOLD-BACK=24.0\n", data)

    def test_una_carta_fija_se_publica_aunque_llegue_de_golpe(self) -> None:
        c = Case(*[("x", i / 10) for i in range(12)])
        self.assertEqual(len(names(c.serve(5))), 12)

    def test_un_trozo_suelto_parecido_no_se_pierde(self) -> None:
        self.assertEqual(len(names(Case(("abc", 0), ("d", 2), ("abc", 4), ("e", 6)).serve(8))), 4)

    def test_unos_fotogramas_iguales_entre_otros_nuevos_no_son_una_repeticion(self) -> None:
        self.assertEqual(len(names(Case(("x", 0), ("a", 2), ("xbc", 2.1), ("xde", 2.2), ("f", 2.3)).serve(8))), 5)

    def test_una_carta_en_bucle_se_publica(self) -> None:
        # Se repite, pero a su ritmo: es lo que emite el canal.
        c = Case(*[("abcd"[i % 4], i * 2) for i in range(20)])
        for now in range(0, 40, 2):
            self.assertGreaterEqual(len(names(c.serve(now))), min(now // 2, 19) - 1)
        self.assertEqual(len(names(c.serve(60))), 20)

    def test_cada_trozo_se_lee_una_vez_aunque_espere(self) -> None:
        c = Case(("a", 0), ("b", 2), ("ca", 4), ("b", 4.1), ("c", 4.2))
        read: list[str] = []
        c.list._keys = lambda name: read.append(name) or c.frames[name]
        for now in (4, 4.15, 4.3, 4.5, 6):
            c.serve(now)
        self.assertEqual(read, sorted(set(read)))

    def test_trozos_sin_fotogramas_clave_conocidos_se_publican(self) -> None:
        self.assertEqual(len(names(Case(("", 0), ("", 0.1), ("", 0.2)).serve(5))), 3)

    def test_conserva_las_discontinuidades_de_ffmpeg(self) -> None:
        data = Case(("a", 0), ("b", 2)).serve(2, breaks=("1.ts",))
        self.assertEqual(data.count(b"#EXT-X-DISCONTINUITY\n"), 1)


@unittest.skipUnless(shutil.which("ffmpeg"), "sin ffmpeg")
class ConFfmpegTest(unittest.TestCase):
    def test_una_reconexion_de_verdad(self) -> None:
        """30 s de canal, corte, y el proveedor vuelve 20 s atrás: sale cada fotograma clave una vez y en orden."""
        with tempfile.TemporaryDirectory() as tmp:
            def ffmpeg(*args: str) -> None:
                subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", *args], cwd=tmp, check=True, timeout=120)
            ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=50", "-f", "lavfi", "-i", "sine=d=50", "-c:v", "libx264", "-preset", "ultrafast",
                   "-g", "50", "-sc_threshold", "0", "-c:a", "aac", "-f", "mpegts", "canal.ts")
            ffmpeg("-i", "canal.ts", "-t", "30.6", "-c", "copy", "-f", "mpegts", "antes.ts")
            ffmpeg("-ss", "10", "-i", "canal.ts", "-c", "copy", "-f", "mpegts", "despues.ts")
            d = pathlib.Path(tmp)
            (d / "todo.ts").write_bytes((d / "antes.ts").read_bytes() + (d / "despues.ts").read_bytes())
            ffmpeg("-f", "mpegts", "-i", "todo.ts", "-map", "0", "-c", "copy", "-f", "hls", "-hls_time", "2", "-hls_list_size", "0",
                   "-hls_flags", "independent_segments+omit_endlist", "-hls_segment_filename", "%d.ts", "index.m3u8")
            ffmpeg("-i", "canal.ts", "-c", "copy", "-f", "mpegts", "limpio.ts")
            keys = {n: pistas.keyframes((d / n).read_bytes()) for n in os.listdir(tmp) if n.endswith(".ts")}
            got = lista.Playlist(keys.__getitem__, lambda name: 0.0).serve((d / "index.m3u8").read_bytes(), 100.0)[0]
            seen = [k for n in names(got) for k in keys[n]]
            self.assertEqual(len(keys["limpio.ts"]), 25)
            self.assertEqual(seen, list(keys["limpio.ts"]))
            self.assertEqual(got.count(b"#EXT-X-DISCONTINUITY\n"), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
