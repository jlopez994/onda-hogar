"""Selftest del diferido con un ffmpeg falso (escribe trozos y lista como el de verdad) y el Dispatcharr falso de test_server.

python tests/test_timeshift.py
"""
import dataclasses
import http.client
import os
import pathlib
import re
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
import server as s  # noqa: E402
import test_pistas as tp  # noqa: E402
import test_server as ts  # noqa: E402
from onda.video import timeshift  # noqa: E402

PASSWORD = ts.XC_USERS["alice"]
TWO = tp.segment(tp.audio(0, "spa"), tp.audio(1, "eng"))
# Según el canal: 888 trae dos audios, 555 se cae tras 4 trozos, 666 no conecta (y suelta la URL por stderr), 777 nunca da trozos.
FAKE_FFMPEG = r'''#!{python}
import os, sys, time
args = sys.argv[1:]
with open({calls!r}, "a") as f:
    f.write("\t".join(args) + "\n")
with open({env!r}, "w") as f:
    f.write(os.environ.get("DISPATCHARR_API_KEY", ""))
src = args[args.index("-i") + 1]
seg, out = args[args.index("-hls_segment_filename") + 1], args[-1]
canal = src.rsplit("/", 1)[1]
if canal == "666.ts":
    sys.stderr.write(src + ": Server returned 403 Forbidden\n")
    sys.exit(1)
if canal == "777.ts":
    time.sleep(60)
n = 0
if "append_list" in args[args.index("-hls_flags") + 1] and os.path.exists(out):
    n = sum(1 for line in open(out) if line.startswith("#EXTINF"))
first = n
while True:
    with open(seg % n, "wb") as f:
        f.write({two!r} if canal == "888.ts" else b"G" * 188)
    with open(out + ".tmp", "w") as f:
        f.write("#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:0\n")
        f.write("".join(f"#EXTINF:2.000000,\n{{i}}.ts\n" for i in range(n + 1)))
    os.replace(out + ".tmp", out)
    n += 1
    if canal == "555.ts" and n - first >= 4:
        sys.exit(1)
    time.sleep(0.05 if n - first < 6 else 1)  # como el proveedor: una tanda de golpe y luego a su ritmo
'''


class TimeshiftTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = ThreadingHTTPServer(("127.0.0.1", 0), ts.FakeDispatcharr)
        self.fake.mode, self.fake.requests, self.fake.stopped = "ok", [], []
        self.fake.fail_stop, self.fake.paginated = set(), False
        ts.serve(self.fake)
        self.tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self.tmp.name)
        self.calls = root / "calls"
        ffmpeg = root / "ffmpeg"
        self.env = root / "env"
        ffmpeg.write_text(FAKE_FFMPEG.format(python=sys.executable, calls=str(self.calls), env=str(self.env), two=TWO))
        ffmpeg.chmod(0o755)
        self.dir = root / "timeshift"
        self.cfg = s.Config(
            dispatcharr_url=f"http://127.0.0.1:{self.fake.server_address[1]}", port=0, fail_delay=0.0,
            timeshift_dir=str(self.dir), ffmpeg=str(ffmpeg), timeshift_idle=2.0, timeshift_wait=2.0,
            timeshift_start_timeout=1.5, timeshift_restart_delay=0.05,
        )
        self.start_app(self.cfg)

    def start_app(self, cfg: s.Config) -> None:
        if hasattr(self, "app"):
            self.app.shutdown()
            self.app.server_close()
        self.app = s.make_server(cfg, host="127.0.0.1")
        ts.serve(self.app)

    def tearDown(self) -> None:
        for srv in (self.app, self.fake):
            srv.shutdown()
            srv.server_close()
        self.tmp.cleanup()

    def req(self, method: str, path: str) -> tuple[int, http.client.HTTPMessage, bytes]:
        conn = http.client.HTTPConnection(*self.app.server_address, timeout=10)
        try:
            conn.request(method, path)
            r = conn.getresponse()
            return r.status, r.headers, r.read()
        finally:
            conn.close()

    def open(self, stream: int = 1, device: str | None = "tv", user: str = "alice", password: str = PASSWORD):
        query = f"?device={device}" if device is not None else ""
        return self.req("GET", f"/onda/v1/timeshift/{user}/{password}/{stream}.m3u8{query}")

    def token(self, **kw: object) -> str:
        status, hdrs, body = self.open(**kw)
        self.assertEqual(status, 302, body)
        m = re.fullmatch(r"/onda/v1/timeshift/s/([0-9a-f]{32})/index\.m3u8", hdrs["Location"])
        self.assertIsNotNone(m, hdrs["Location"])
        return m.group(1)

    def playlist(self, token: str):
        return self.req("GET", f"/onda/v1/timeshift/s/{token}/index.m3u8")

    def ffmpeg_calls(self) -> list[list[str]]:
        return [line.split("\t") for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def calls_when(self, n: int, limit: float = 5.0) -> list[list[str]]:
        """Las llamadas a ffmpeg cuando haya n: el falso las apunta al arrancar, un poco después de lanzarlo."""
        deadline = time.monotonic() + limit
        while len(self.ffmpeg_calls()) < n and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.2)  # y ninguna de más
        return self.ffmpeg_calls()

    def wait_closed(self, token: str, limit: float = 5.0) -> None:
        deadline = time.monotonic() + limit
        while (self.dir / token).exists():
            self.assertLess(time.monotonic(), deadline, "la sesión no se cerró")
            time.sleep(0.05)

    # --- camino feliz ---

    def test_302_lista_en_vivo_y_trozos(self) -> None:
        token = self.token()
        status, hdrs, body = self.playlist(token)
        self.assertEqual(status, 200)
        self.assertEqual(hdrs["Content-Type"], "application/vnd.apple.mpegurl")
        self.assertEqual(hdrs["Cache-Control"], "no-cache")
        self.assertEqual(hdrs["Access-Control-Allow-Origin"], "*")
        self.assertGreaterEqual(body.count(b"#EXTINF"), timeshift.MIN_SEGMENTS)
        self.assertIn(b"\n0.ts\n", body)  # rutas relativas
        status, hdrs, seg = self.req("GET", f"/onda/v1/timeshift/s/{token}/0.ts")
        self.assertEqual((status, hdrs["Content-Type"], seg), (200, "video/mp2t", b"G" * 188))
        [args] = self.ffmpeg_calls()
        line = " ".join(args)
        for want in ("-rw_timeout 25000000", "-map 0:v:0 -map 0:a? -c copy", "-f hls -hls_time 2 -hls_list_size 1800",
                     f"-i {self.cfg.dispatcharr_url}/live/alice/{PASSWORD}/1.ts"):
            self.assertIn(want, line)
        self.assertNotIn("append_list", line)
        self.assertNotIn("EVENT", line)  # lista en vivo deslizante

    def test_la_lista_espera_a_la_primera_tanda_y_dice_donde_empezar(self) -> None:
        # Con 3 trozos de 6 la tele empezaría por el principio y luego tendría que saltar al directo.
        body = self.playlist(self.token())[2]
        self.assertGreaterEqual(body.count(b"#EXTINF"), 6)
        self.assertIn(b"\n#EXT-X-SERVER-CONTROL:HOLD-BACK=16.0\n", body)

    def test_una_lectura_fallida_no_da_una_lista_vacia(self) -> None:
        token = self.token()
        self.assertEqual(self.playlist(token)[0], 200)
        (self.dir / token / timeshift.PLAYLIST).write_bytes(b"")  # el falso la reescribe en menos de 1 s
        status, _, body = self.playlist(token)
        self.assertEqual(status, 200)
        self.assertIn(b"#EXTINF", body)

    def test_una_tanda_sin_fin_no_retiene_la_lista(self) -> None:
        with mock.patch.object(timeshift, "BURST_GAP", 60), mock.patch.object(timeshift, "BURST_MAX", 0.5):
            token = self.token()
            t0 = time.monotonic()
            self.assertEqual(self.playlist(token)[0], 200)
            self.assertLess(time.monotonic() - t0, 1.5)
            t0 = time.monotonic()
            self.assertEqual(self.playlist(token)[0], 200)  # ya dada, no se vuelve a esperar
            self.assertLess(time.monotonic() - t0, timeshift.BURST_MAX)

    def test_con_audios_una_lista_maestra_y_cada_audio_aparte(self) -> None:
        status, hdrs, _ = self.req("GET", f"/onda/v1/timeshift/alice/{PASSWORD}/888.m3u8?device=tv&audios=1")
        self.assertEqual(status, 302)
        self.assertRegex(hdrs["Location"], r"^/onda/v1/timeshift/s/[0-9a-f]{32}/index\.m3u8\?audios=1$")
        status, hdrs, master = self.req("GET", hdrs["Location"])
        self.assertEqual((status, hdrs["Content-Type"]), (200, "application/vnd.apple.mpegurl"))
        self.assertIn(b'LANGUAGE="en",DEFAULT=NO,AUTOSELECT=YES,URI="index.m3u8?audio=1"', master)
        self.assertTrue(master.endswith(b"\nindex.m3u8?audio=0\n"))
        token = self.token(stream=888)  # las de antes, en la misma sesión: la lista y los trozos de siempre
        self.assertIn(b"\n0.ts\n", self.playlist(token)[2])
        base = f"/onda/v1/timeshift/s/{token}"
        self.assertEqual(self.req("GET", f"{base}/0.ts")[2], TWO)
        for track in (0, 1):
            self.assertIn(b"\n0.ts?audio=%d\n" % track, self.req("GET", f"{base}/index.m3u8?audio={track}")[2])
            status, hdrs, seg = self.req("GET", f"{base}/0.ts?audio={track}")
            self.assertEqual((status, hdrs["Content-Type"], seg), (200, "video/mp2t", tp.pistas.only(TWO, track)))
        self.assertEqual(self.req("GET", f"{base}/999999.ts?audio=1")[0], 404)
        self.assertEqual(len(self.ffmpeg_calls()), 1)  # ni otra conexión al proveedor

    def test_con_un_audio_pedir_audios_da_la_lista_de_siempre_y_no_cambia_a_mitad(self) -> None:
        token = self.token()
        for _ in range(2):
            body = self.req("GET", f"/onda/v1/timeshift/s/{token}/index.m3u8?audios=1")[2]
            self.assertIn(b"\n0.ts\n", body)
            self.assertNotIn(b"EXT-X-MEDIA:", body)
            # El origen cambia y ahora trae dos: el reproductor que ya refresca esta lista no admitiría una maestra.
            mock.patch.object(timeshift, "segment", lambda sess, name: TWO).start()
        mock.patch.stopall()

    def test_device_es_opcional(self) -> None:
        self.token(device=None)
        self.assertIn(("alice", "default"), self.app.sessions._by_owner)

    def test_mismo_canal_reutiliza_la_sesion_sin_volver_a_dispatcharr(self) -> None:
        first = self.token()
        for _ in range(8):  # el reproductor repidiendo la URL original: más que el límite de contraseñas
            self.assertEqual(self.token(), first)
        self.assertEqual(self.playlist(first)[0], 200)
        self.assertEqual(len(self.fake.requests), 1)
        self.assertEqual(len(self.ffmpeg_calls()), 1)

    def test_otro_canal_mata_la_anterior_y_otro_device_no(self) -> None:
        first = self.token(stream=1)
        sala = self.token(stream=1, device="sala")
        second = self.token(stream=2)
        self.assertNotEqual(first, second)
        self.assertFalse((self.dir / first).exists())
        self.assertEqual(self.playlist(first)[0], 404)
        self.assertEqual(self.playlist(second)[0], 200)
        self.assertEqual(self.playlist(sala)[0], 200)

    def test_al_cambiar_de_canal_espera_a_que_dispatcharr_suelte_la_anterior(self) -> None:
        seen = []
        self.app.sessions._released = lambda agents: seen.append((list(agents), len(self.app.sessions._by_token)))
        first = self.token(stream=1)
        self.assertEqual(seen, [])  # sin sesión anterior no se espera
        second = self.token(stream=2)
        # Con Dispatcharr aún contando la conexión vieja (perfil de 1), el canal nuevo caería en la carta.
        self.assertEqual(seen, [([f"onda-diferido/{first[:12]}"], 0)])  # el viejo ya parado y el nuevo aún sin abrir
        # El falso apunta al arrancar: el primero, matado enseguida, puede no llegar a hacerlo.
        [b] = [c for c in self.calls_when(1) if c[c.index("-i") + 1].endswith("/2.ts")]
        self.assertEqual(b[b.index("-user_agent") + 1], f"onda-diferido/{second[:12]}")
        self.assertLess(b.index("-user_agent"), b.index("-i"))  # opción de entrada: va antes de -i

    def test_un_cambio_que_llega_mientras_espera_gana(self) -> None:
        first = self.token(stream=1)
        go, waiting, seen = threading.Event(), threading.Event(), []

        def released(agents: list[str]) -> None:
            seen.append(list(agents))
            if len(seen) == 1:
                waiting.set()
                go.wait(5)
        self.app.sessions._released = released
        result = {}
        t = threading.Thread(target=lambda: result.setdefault("r", self.open(stream=2)))
        t.start()
        self.assertTrue(waiting.wait(5))
        third = self.token(stream=3)
        go.set()
        t.join(5)
        self.assertEqual(result["r"][0], 409)  # la tele ya pidió otro: este no abre el proveedor
        # El segundo también espera a la conexión vieja, que aún no se ha confirmado suelta.
        self.assertEqual(seen, [[f"onda-diferido/{first[:12]}"]] * 2)
        opened = [c[c.index("-i") + 1].rsplit("/", 1)[1] for c in self.calls_when(1)]
        self.assertIn("3.ts", opened)
        self.assertNotIn("2.ts", opened)
        self.assertEqual(self.playlist(third)[0], 200)

    def test_el_turno_no_se_reutiliza_tras_abrir(self) -> None:
        sessions = self.app.sessions
        self.token(stream=1)
        go_a, a_waiting = threading.Event(), threading.Event()
        calls = []

        def released(agents: list[str]) -> None:
            calls.append(1)
            if len(calls) == 1:  # A se queda esperando; B y C pasan
                a_waiting.set()
                go_a.wait(5)
        sessions._released = released
        result = {}
        t = threading.Thread(target=lambda: result.setdefault("a", self.open(stream=2)))
        t.start()
        self.assertTrue(a_waiting.wait(5))
        self.token(stream=3)  # B abre
        c = self.token(stream=4)  # C para a B y abre
        go_a.set()
        t.join(5)
        self.assertEqual(result["a"][0], 409)
        self.assertEqual(sessions._by_owner[("alice", "tv")].token, c)

    def test_maximo_de_sesiones(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, timeshift_max_sessions=2))
        a = self.token(device="a")
        self.token(device="b")
        status, hdrs, body = self.open(device="c")
        self.assertEqual((status, body), (503, b'{"error": "sin_sitio"}'))
        self.assertEqual(hdrs["Access-Control-Allow-Origin"], "*")
        self.token(device="a", stream=2)  # cambiar de canal no necesita sitio libre
        self.assertEqual(self.req("DELETE", f"/onda/v1/timeshift/s/{self.token(device='a', stream=2)}")[0], 204)
        self.token(device="c")
        self.assertFalse((self.dir / a).exists())

    def test_sin_sitio_cede_la_plaza_una_sesion_abandonada(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, timeshift_max_sessions=1, timeshift_evict_after=0.3))
        a = self.token(device="a")
        self.assertEqual(self.open(device="b")[0], 503)  # recién usada: no se toca
        time.sleep(0.5)
        b = self.token(device="b")
        self.wait_closed(a)
        self.assertEqual(self.playlist(b)[0], 200)

    def test_delete_y_options(self) -> None:
        token = self.token()
        status, hdrs, _ = self.req("DELETE", f"/onda/v1/timeshift/s/{token}")
        self.assertEqual((status, hdrs["Access-Control-Allow-Origin"]), (204, "*"))
        self.assertFalse((self.dir / token).exists())
        self.assertEqual(self.playlist(token)[0], 404)
        self.assertEqual(self.req("DELETE", f"/onda/v1/timeshift/s/{token}")[0], 404)
        status, hdrs, _ = self.req("OPTIONS", f"/onda/v1/timeshift/s/{token}")
        self.assertEqual((status, hdrs["Access-Control-Allow-Methods"], hdrs["Access-Control-Allow-Origin"]), (204, "GET, POST, DELETE", "*"))

    def test_sin_peticiones_caduca_y_las_peticiones_la_renuevan(self) -> None:
        token = self.token()
        for _ in range(6):  # 3 s pidiendo la lista: más que timeshift_idle
            self.assertEqual(self.playlist(token)[0], 200)
            time.sleep(0.5)
        with self.assertLogs("onda-home", level="INFO") as logs:
            self.wait_closed(token, limit=4)
        self.assertIn("motivo=inactiva", "\n".join(logs.output))
        self.assertEqual(self.playlist(token)[0], 404)

    def test_si_se_pasan_del_disco_se_cierra_la_mas_grande(self) -> None:
        small = self.token(device="a")
        self.assertEqual(self.playlist(small)[0], 200)
        big = self.token(device="b")
        self.assertEqual(self.playlist(big)[0], 200)
        (self.dir / big / "relleno").write_bytes(b"x" * 100_000)
        self.app.sessions.check_disk()
        self.assertEqual(self.playlist(big)[0], 200)  # aún cabe en 14 GiB
        self.app.sessions._cfg = dataclasses.replace(self.cfg, timeshift_max_bytes=50_000)
        with self.assertLogs("onda-home", level="INFO") as logs:
            self.app.sessions.check_disk()
        self.assertIn("motivo=disco", "\n".join(logs.output))
        self.assertEqual(self.playlist(big)[0], 404)
        self.assertEqual(self.playlist(small)[0], 200)

    def test_ffmpeg_no_hereda_la_clave_de_admin(self) -> None:
        with mock.patch.dict(os.environ, {"DISPATCHARR_API_KEY": "clave-admin"}):
            self.assertEqual(self.playlist(self.token())[0], 200)
        [args] = self.ffmpeg_calls()
        self.assertIn("-protocol_whitelist http,https,tcp,tls -f mpegts -i", " ".join(args))
        self.assertEqual(self.env.read_text(), "")

    # --- caídas de ffmpeg ---

    def test_ffmpeg_caido_se_relanza_conservando_la_lista_y_tiene_limite(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, timeshift_idle=30))
        with self.assertLogs("onda-home", level="INFO") as logs:
            token = self.token(stream=555)
            self.wait_closed(token, limit=10)
        calls = self.ffmpeg_calls()
        self.assertEqual(len(calls), 1 + timeshift.RESTARTS_MAX)
        self.assertTrue(all("append_list+discont_start" in " ".join(c) for c in calls[1:]))
        self.assertNotIn("-ss", calls[0])
        self.assertTrue(all("-ss" in c and float(c[c.index("-ss") + 1]) > 0 for c in calls[1:]))
        out = "\n".join(logs.output)
        self.assertEqual(out.count("timeshift reinicio"), timeshift.RESTARTS_MAX)
        self.assertIn("motivo=ffmpeg_caido", out)

    def test_al_relanzar_salta_lo_ya_escrito(self) -> None:
        d = pathlib.Path(self.tmp.name) / "salto"
        d.mkdir()
        self.assertEqual(timeshift.rejoin_skip(str(d), 1000.0), 0.0)
        for name, mtime in (("7.ts", 997.0), ("8.ts", 998.0), ("ffmpeg.log", 999.9), ("9.ts.tmp", 999.9)):
            (d / name).write_bytes(b"")
            os.utime(d / name, (mtime, mtime))
        self.assertEqual(timeshift.rejoin_skip(str(d), 1000.0), timeshift.REJOIN_BEHIND - 2.0)
        self.assertEqual(timeshift.rejoin_skip(str(d), 1020.0), 0.0)

    def test_canal_que_no_conecta_no_deja_la_contrasena_en_el_log(self) -> None:
        with self.assertLogs("onda-home", level="INFO") as logs:
            token = self.token(stream=666)
            self.wait_closed(token)
        out = "\n".join(logs.output)
        self.assertIn("error=http://", out)
        self.assertIn("/live/alice/***/666.ts: Server returned 403", out)
        self.assertNotIn(PASSWORD, out)
        self.assertNotIn(token, out)  # solo un trozo del token

    def test_canal_sin_trozos_es_504_y_se_cierra(self) -> None:
        with self.assertLogs("onda-home", level="INFO") as logs:
            token = self.token(stream=777)
            t0 = time.monotonic()
            status, hdrs, body = self.playlist(token)
            self.assertEqual((status, body), (504, b'{"error": "canal_no_disponible"}'))
            # Aquí se cierra antes (timeshift_start_timeout < timeshift_wait) y la espera acaba con ella.
            self.assertGreaterEqual(time.monotonic() - t0, self.cfg.timeshift_start_timeout - 0.3)
            self.wait_closed(token)
        self.assertIn("motivo=sin_trozos", "\n".join(logs.output))

    # --- entrada, credenciales y rutas ---

    def test_credenciales_malas_401_sin_sesion(self) -> None:
        status, hdrs, body = self.open(password="mala")
        self.assertEqual((status, body, hdrs["Access-Control-Allow-Origin"]), (401, b'{"error": "credenciales_invalidas"}', "*"))
        self.assertEqual(self.ffmpeg_calls(), [])

    def test_las_buenas_cacheadas_no_dejan_pasar_otra_contrasena(self) -> None:
        self.token()
        self.assertEqual(self.open(password="mala")[0], 401)
        self.assertEqual(self.open(user="bob")[0], 401)

    def test_comparte_el_limite_de_contrasenas(self) -> None:
        for _ in range(5):
            self.assertEqual(self.open(password="mala")[0], 401)
        status, hdrs, _ = self.open()
        self.assertEqual((status, hdrs["Retry-After"], hdrs["Access-Control-Allow-Origin"]), (429, "60", "*"))

    def test_dispatcharr_caido_es_502(self) -> None:
        self.fake.mode = "error"
        self.assertEqual(self.open()[0], 502)

    def test_solo_los_fallos_de_contrasena_gastan_el_limite(self) -> None:
        self.fake.mode = "error"
        for _ in range(6):
            self.assertEqual(self.open()[0], 502)
        self.fake.mode = "ok"
        for user in ts.XC_USERS:
            self.assertEqual(self.open(user=user, password=ts.XC_USERS[user], device=user)[0], 302)
        self.assertEqual([self.open(password="mala")[0] for _ in range(6)], [401] * 5 + [429])

    def test_entrada_invalida_es_400(self) -> None:
        for path in (
            f"/onda/v1/timeshift/alice/{PASSWORD}/abc.m3u8",
            f"/onda/v1/timeshift/alice/{PASSWORD}/12345678901.m3u8",
            f"/onda/v1/timeshift/alice/{PASSWORD}/1.m3u8?device=con%20espacio",
            f"/onda/v1/timeshift/alice/{PASSWORD}/1.m3u8?device={'x' * 65}",
            f"/onda/v1/timeshift/..%2Fsecreto/{PASSWORD}/1.m3u8",
            f"/onda/v1/timeshift/alice/{'p' * 300}/1.m3u8",
            "/onda/v1/timeshift/alice/%ff/1.m3u8",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.req("GET", path)[0], 400)
        self.assertEqual(self.fake.requests, [])

    def test_usuario_y_contrasena_van_codificados(self) -> None:
        ts.XC_USERS["dave"] = "a/b c"
        try:
            self.assertEqual(self.playlist(self.token(user="dave", password="a%2Fb%20c"))[0], 200)
        finally:
            del ts.XC_USERS["dave"]
        self.assertIn("/live/dave/a%2Fb%20c/1.ts", " ".join(self.ffmpeg_calls()[0]))

    def test_tokens_y_rutas_de_trozos_seguras(self) -> None:
        token = self.token()
        self.assertEqual(self.playlist(token)[0], 200)
        (self.dir / "fuera.ts").write_bytes(b"secreto")
        base = f"/onda/v1/timeshift/s/{token}"
        for path in (
            "/onda/v1/timeshift/s/no-es-un-token/index.m3u8",
            f"/onda/v1/timeshift/s/{'0' * 32}/index.m3u8",
            f"/onda/v1/timeshift/s/{token.upper()}/index.m3u8",
            f"{base}/ffmpeg.log",
            f"{base}/../fuera.ts",
            f"{base}/..%2Ffuera.ts",
            f"{base}/999999.ts",
            f"{base}/-1.ts",
            f"{base}/0.ts/x",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.req("GET", path)[0], 404)
        self.assertEqual(self.req("GET", f"{base}/00.ts")[2], b"G" * 188)

    def test_logs_de_inicio_y_fin_sin_contrasena(self) -> None:
        with self.assertLogs("onda-home", level="INFO") as logs:
            token = self.token()
            for _ in range(3):
                self.token()
            self.req("DELETE", f"/onda/v1/timeshift/s/{token}")
        out = "\n".join(logs.output)
        self.assertIn(f"timeshift inicio user=alice canal=1 device=tv sesion={token[:8]}", out)
        self.assertIn("motivo=cliente", out)
        self.assertEqual(out.count("result=ok(nueva)"), 1)
        self.assertNotIn("reutilizada", out)
        self.assertNotIn(PASSWORD, out)

    def test_el_resto_de_la_api_sigue_igual(self) -> None:
        self.assertEqual(self.req("GET", s.PATH_HEALTH)[0], 200)
        self.assertEqual(self.req("DELETE", s.PATH_NOW)[0], 405)
        self.assertEqual(self.req("OPTIONS", "/otra")[0], 404)

    def test_al_arrancar_se_vacia_la_carpeta(self) -> None:
        (self.dir / "vieja").mkdir(parents=True)
        (self.dir / "vieja" / "0.ts").write_bytes(b"x")
        timeshift.clean_dir(str(self.dir))
        self.assertEqual(list(self.dir.iterdir()), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
