"""Selftest de la ventana reducida con un ffmpeg falso (escribe a stdout) y el Dispatcharr falso de test_server.

python tests/test_reducido.py
"""
import http.client
import pathlib
import socket
import sys
import tempfile
import time
import unittest
import urllib.parse
from http.server import ThreadingHTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
from onda.video import reducido  # noqa: E402
import server as s  # noqa: E402
import test_server as ts  # noqa: E402

PASSWORD = ts.XC_USERS["alice"]
# El canal 1 manda 3 trozos y acaba; el 9 no abre (acaba sin mandar nada); cualquier otro no para de mandar.
FAKE_FFMPEG = r'''#!{python}
import sys, time
args = sys.argv[1:]
with open({calls!r}, "a") as f:
    f.write("\t".join(args) + "\n")
src = args[args.index("-i") + 1]
if src.endswith("/9.ts"):
    sys.exit(1)
n = 0
while not (src.endswith("/1.ts") and n >= 3):
    sys.stdout.buffer.write(b"G" * 188)
    sys.stdout.buffer.flush()
    n += 1
    time.sleep(0.02)
'''


class ReducedTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = ThreadingHTTPServer(("127.0.0.1", 0), ts.FakeDispatcharr)
        self.fake.mode, self.fake.requests, self.fake.stopped = "ok", [], []
        self.fake.fail_stop, self.fake.paginated = set(), False
        ts.serve(self.fake)
        self.tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self.tmp.name)
        self.calls = root / "calls"
        ffmpeg = root / "ffmpeg"
        ffmpeg.write_text(FAKE_FFMPEG.format(python=sys.executable, calls=str(self.calls)))
        ffmpeg.chmod(0o755)
        cfg = s.Config(
            dispatcharr_url=f"http://127.0.0.1:{self.fake.server_address[1]}", port=0, fail_delay=0.0,
            ffmpeg=str(ffmpeg), reduced_max=1, timeshift_dir=str(root / "timeshift"),
        )
        self.app = s.make_server(cfg, host="127.0.0.1")
        ts.serve(self.app)

    def tearDown(self) -> None:
        for srv in (self.app, self.fake):
            srv.shutdown()
            srv.server_close()
        self.tmp.cleanup()

    def path(self, channel: str, password: str = PASSWORD) -> str:
        return f"{s.PATH_REDUCED}alice/{urllib.parse.quote(password, safe='')}/{channel}"

    def get(self, path: str) -> tuple[int, http.client.HTTPMessage, bytes]:
        conn = http.client.HTTPConnection(*self.app.server_address, timeout=10)
        try:
            conn.request("GET", path)
            r = conn.getresponse()
            return r.status, r.headers, r.read()
        finally:
            conn.close()

    def test_manda_lo_que_sale_de_ffmpeg_y_lo_pide_al_canal(self) -> None:
        status, headers, body = self.get(self.path("1.ts"))
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "video/mp2t")
        self.assertEqual(body, b"G" * 188 * 3)
        args = self.calls.read_text().splitlines()[0].split("\t")
        self.assertTrue(args[args.index("-i") + 1].endswith(f"/live/alice/{PASSWORD}/1.ts"))
        self.assertIn("-an", args)
        self.assertTrue(args[args.index("-user_agent") + 1].startswith("onda-reducido/"))

    def test_canal_que_no_abre_502_sin_200_vacio(self) -> None:
        self.assertEqual(self.get(self.path("9.ts"))[0], 502)

    def test_apagada_con_cero(self) -> None:
        slots = reducido.Slots(0)
        self.assertFalse(slots.take())
        slots.give()

    def test_credenciales_malas_401(self) -> None:
        self.assertEqual(self.get(self.path("1.ts", "mala"))[0], 401)

    def test_ruta_rara_400(self) -> None:
        for bad in ("1.m3u8", "x.ts"):
            self.assertEqual(self.get(self.path(bad))[0], 400)
        self.assertEqual(self.get(f"{s.PATH_REDUCED}alice/1.ts")[0], 400)

    def test_sin_sitio_503_y_al_irse_el_cliente_la_plaza_vuelve(self) -> None:
        sock = socket.create_connection(self.app.server_address, timeout=10)
        sock.sendall(f"GET {self.path('2.ts')} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        self.assertIn(b"200", sock.recv(64))
        self.assertEqual(self.get(self.path("1.ts"))[0], 503)
        sock.close()
        # Se entera al siguiente write del ffmpeg falso, a los 20 ms.
        deadline = time.monotonic() + 5
        while (status := self.get(self.path("1.ts"))[0]) == 503 and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(status, 200)

    def test_args_reduce_sin_audio(self) -> None:
        args = reducido.args("ffmpeg", "http://d/live/u/p/1.ts", "ua")
        self.assertEqual(args[-2:], ["mpegts", "pipe:1"])
        self.assertIn(f"scale=-2:{reducido.HEIGHT}", args[args.index("-vf") + 1])
        self.assertEqual(args[args.index("-c:v") + 1], "libx264")


if __name__ == "__main__":
    unittest.main()
