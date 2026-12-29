"""Selftest de server.py contra un Dispatcharr falso, todo en 127.0.0.1.

python tests/test_server.py        (o pytest tests/test_server.py)
"""
import dataclasses
import io
import http.client
import json
import os
import pathlib
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
from onda.comun import acceso  # noqa: E402
from onda.api import directo  # noqa: E402
from onda.comun import dispatcharr  # noqa: E402
from onda.api import fuentes  # noqa: E402
from onda.api import informe  # noqa: E402
import server as s  # noqa: E402

XC_USERS = {"alice": "xc-alice-1234", "bob": "xc-bob-5678", "carol": "xc-carol-9999"}  # carol no ve nada


ADMIN_KEY = "clave-admin"
# Lo que devuelve la API de admin de 0.32.0: usuarios y estado del proxy (alice emite a la tele en dos canales).
ADMIN_GET = {
    "/api/accounts/users/": [{"id": 1, "username": "alice", "user_level": 1}, {"id": 2, "username": "bob", "user_level": 10},
                             {"id": 3, "username": "carol", "user_level": 0}],
    "/api/channels/groups/": [{"id": 10, "name": "XX| NACIONALES", "m3u_accounts": [{"stream_count": 40}]},
                              {"id": 11, "name": "Mis canales", "m3u_accounts": []}],
    "/proxy/ts/status": {
        "count": 2,
        "channels": [
            {
                "channel_id": "canal-a",
                "url": "http://proveedor/live/usuario/clave/1.ts",
                "clients": [
                    {"client_id": "c1", "user_id": "1", "output_format": "hls"},
                    {"client_id": "c2", "user_id": "1", "output_format": "mpegts"},
                    {"client_id": "c3", "user_id": "2", "output_format": "hls"},
                ],
            },
            {"channel_id": "canal-b", "clients": [{"client_id": "c4", "user_id": "1", "output_format": "hls"}]},
        ],
    },
    # proveedor-a está lleno, pero con La 1 (canal-a), que es suyo; proveedor-b tiene hueco; lleno no.
    "/api/m3u/accounts/": [
        {"id": 1, "name": "custom", "is_active": True, "profiles": [{"id": 1, "max_streams": 0, "current_viewers": 5, "is_active": True}]},
        {"id": 2, "name": "proveedor-a", "is_active": True, "profiles": [{"id": 2, "max_streams": 1, "current_viewers": 1, "is_active": True}]},
        {"id": 3, "name": "proveedor-b", "is_active": True, "profiles": [{"id": 3, "max_streams": "2", "current_viewers": "1", "is_active": True}]},
        {"id": 4, "name": "lleno", "is_active": True, "profiles": [
            {"id": 4, "max_streams": 1, "current_viewers": 1, "is_active": True},
            {"id": 5, "max_streams": 3, "current_viewers": 0, "is_active": False},
        ]},
        {"id": 5, "name": "sin-limite", "is_active": True, "profiles": [{"id": 6, "max_streams": 0, "current_viewers": 7, "is_active": True}]},
        {"id": 6, "name": "apagado", "is_active": False, "profiles": [{"id": 7, "max_streams": 2, "current_viewers": 0, "is_active": True}]},
    ],
}


# Detalle de /proxy/ts/status/<uuid> (0.33): números a veces como texto y la URL del origen con credenciales.
ADMIN_DETAIL = {
    "canal-a": {
        "channel_id": "canal-a", "channel_name": "La 1", "stream_id": 20, "stream_name": "AV: LA1 RAW",
        "m3u_profile_name": "proveedor-a Default", "url": "http://proveedor/live/usuario/clave/1.ts",
        "resolution": "1920x1080", "video_codec": "h264", "actual_fps": "25.0", "source_fps": "25.0",
        "audio_codec": "aac", "audio_channels": "stereo", "avg_bitrate_kbps": 6512.4, "ffmpeg_speed": "1.02",
        "uptime": 61.5, "state": "active",
    },
    "canal-b": {
        "channel_id": "canal-b", "channel_name": "La 2", "stream_id": 99, "stream_name": "Could Not Dispatch",
        "m3u_profile_name": "custom Default", "resolution": "1920x1080", "actual_fps": "", "source_fps": 30,
        "state": "active",
    },
}
# /api/channels/channels/<id>/streams/: orígenes de La 1 en su orden, con la URL (que nunca debe salir).
ADMIN_STREAMS = {
    "1": [
        {"id": 10, "name": "HD: LA 1 ᴿᴬᵂ", "m3u_account": 3, "is_stale": False, "is_custom": False,
         "url": "http://proveedor/live/usuario/clave/10.ts", "stream_stats": {"resolution": "1920x1080", "source_fps": 50.0}},
        {"id": 20, "name": "AV: LA1 ᴿᴬᵂ", "m3u_account": 2, "is_stale": False, "is_custom": False,
         "url": "http://proveedor/live/usuario/clave/20.ts", "stream_stats": {"resolution": "1920x1080", "source_fps": "25.0"}},
        {"id": 25, "name": "ES: LA 1 VIEJO", "m3u_account": 3, "is_stale": True, "is_custom": False, "stream_stats": None},
        {"id": 15, "name": "FHD: LA 1 ᴴᴰ", "m3u_account": 2, "is_stale": False, "is_custom": False,
         "stream_stats": {"resolution": "1920x1080", "source_fps": 30.0, "sample_rate": 44100}},
        {"id": 30, "name": "ES: LA 1  ʰᵈ ", "m3u_account": 4, "is_stale": False, "is_custom": False, "stream_stats": None},
        {"id": 31, "name": "LA 1 SIN LIMITE", "m3u_account": 5, "is_stale": False, "is_custom": False},
        {"id": 32, "name": "LA 1 APAGADO", "m3u_account": 6, "is_stale": False, "is_custom": False},
        {"id": 99, "name": "Could Not Dispatch", "m3u_account": 1, "is_stale": False, "is_custom": True, "stream_stats": None},
    ],
    "2": [{"id": 40, "name": "LA 2", "m3u_account": 3, "is_stale": False, "is_custom": False}],
}
ADMIN_CHANNELS = [
    {"uuid": "canal-a", "id": 1, "name": "La 1", "streams": [10, 20, 30]},
    {"uuid": "canal-b", "id": 2, "name": "La 2", "streams": [40, 50]},
]


class FakeDispatcharr(BaseHTTPRequestHandler):
    """xc_get_user de 0.32.0: usuario inexistente -> 404 (get_object_or_404), contraseña mala -> 401."""

    def do_GET(self) -> None:
        url = urllib.parse.urlsplit(self.path)
        if url.path in ADMIN_GET:
            return self._admin_get(url.path)
        if url.path == "/api/core/settings/":
            if self._admin_ok():
                self._send(200, json.dumps(self.server.settings).encode(), "application/json")
            return
        if url.path.startswith("/api/channels/channels/") and url.path.count("/") == 5:
            if self._admin_ok():
                ch = next((c for c in ADMIN_CHANNELS if str(c["id"]) == url.path.split("/")[4]), None)
                self._send(200 if ch else 404, json.dumps(ch or {}).encode(), "application/json")
            return
        if url.path.startswith("/api/channels/channels/") and url.path.endswith("/streams/"):
            if self._admin_ok():
                self._send(200, json.dumps(ADMIN_STREAMS.get(url.path.split("/")[4], [])).encode(), "application/json")
            return
        if url.path.startswith("/proxy/ts/status/"):
            uuid = url.path.rsplit("/", 1)[1]
            if self._admin_ok():
                if uuid in ADMIN_DETAIL:
                    self._send(200, json.dumps(ADMIN_DETAIL[uuid]).encode(), "application/json")
                else:
                    self._send(404, b'{"error": "Channel not found"}', "application/json")
            return
        q = dict(urllib.parse.parse_qsl(url.query))
        self.server.requests.append(q)
        if url.path != "/player_api.php":
            return self._send(404, b"<html>index</html>", "text/html")
        if self.server.mode == "error":
            return self._send(500, b"boom", "text/plain")
        if self.server.mode == "garbage":
            return self._send(200, b"<html>no json</html>", "text/html")
        user, password = q.get("username"), q.get("password")
        if user not in XC_USERS:
            return self._send(404, b"<html>Not Found</html>", "text/html")
        if XC_USERS[user] != password:
            return self._send(401, b'{"error": "Unauthorized"}', "application/json")
        body = {"user_info": {"username": user, "password": password, "auth": 1, "status": "Active"}, "server_info": {}}
        self._send(200, json.dumps(body).encode(), "application/json")

    def _admin_ok(self) -> bool:
        if self.headers.get("X-API-Key") != ADMIN_KEY:
            self._send(403, b'{"detail": "forbidden"}', "application/json")
            return False
        if self.server.mode == "admin_error":
            self._send(500, b"boom", "text/plain")
            return False
        return True

    def _admin_get(self, path: str) -> None:
        if not self._admin_ok():
            return
        body = ADMIN_GET[path]
        if path == "/api/accounts/users/" and self.server.paginated:  # alice en la segunda página
            page = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("page", ["1"])[0]
            port = self.server.server_address[1]
            body = (
                {"results": [body[1]], "next": f"http://127.0.0.1:{port}/api/accounts/users/?page=2"}
                if page == "1" else {"results": [body[0], body[2]], "next": None}
            )
        self._send(200, json.dumps(body).encode(), "application/json")

    def do_PATCH(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        if not self._admin_ok():
            return
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        if path.startswith("/api/core/settings/"):
            cur = next(x for x in self.server.settings if str(x["id"]) == path.split("/")[4])
            cur.update(body)
        else:
            self.server.patched.append((path, body))
        self._send(200, b"{}", "application/json")

    def do_POST(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        if path == "/api/core/settings/":
            if self._admin_ok():
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                self.server.settings.append({"id": 40 + len(self.server.settings), **body})
                self._send(201, b"{}", "application/json")
            return
        if path == "/api/channels/channels/by-uuids/":
            if self._admin_ok():
                uuids = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))["uuids"]
                body = [c for c in ADMIN_CHANNELS if c["uuid"] in uuids]
                self._send(200, json.dumps(body).encode(), "application/json")
            return
        if path.startswith("/proxy/ts/change_stream/"):
            if self._admin_ok():
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                if body["stream_id"] in self.server.fail_change:  # como Dispatcharr sin perfil libre
                    return self._send(404, b'{"error": "No available profiles"}', "application/json")
                self.server.changed.append((path.rsplit("/", 1)[1], body))
                self._send(200, b'{"message": "Stream changed"}', "application/json")
            return
        if not path.startswith("/proxy/ts/stop_client/"):
            return self._send(404, b"{}", "application/json")
        if self._admin_ok():
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if body["client_id"] in self.server.fail_stop:
                return self._send(404, b'{"error": "Client not found"}', "application/json")
            self.server.stopped.append((path.rsplit("/", 1)[1], body["client_id"]))
            self._send(200, b'{"message": "Client stop request processed"}', "application/json")

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


def serve(server: ThreadingHTTPServer) -> None:
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()



class EsperaConexionTest(unittest.TestCase):
    """Al cambiar de canal el diferido espera a que Dispatcharr deje de contar el ffmpeg viejo."""

    def status(self, *channels):
        return {"channels": [{"channel_id": cid, "clients": [{"user_agent": ua} for ua in uas]} for cid, uas in channels]}

    def test_mientras_su_cliente_o_un_canal_parandose_sigan_cuenta(self):
        self.assertTrue(directo.still_held(self.status(("a", ["onda-diferido/x"])), ["onda-diferido/x"]))
        # El cliente ya no sale pero el canal aún no ha parado (aunque no se le viera antes): el hueco sigue ocupado.
        self.assertTrue(directo.still_held(self.status(("a", [])), ["onda-diferido/x"]))
        self.assertFalse(directo.still_held(self.status(("b", ["otra"])), ["onda-diferido/x"]))
        self.assertFalse(directo.still_held({"channels": []}, ["onda-diferido/x"]))

    def test_canal_que_sigue_por_otro_no_se_espera(self):
        # Otro lo sigue viendo: el canal no parará y esperar no libera nada.
        self.assertFalse(directo.still_held(self.status(("a", ["TiviMate"])), ["onda-diferido/x"]))

    def test_espera_acotada(self):
        cfg = s.Config(dispatcharr_url="http://127.0.0.1:9", port=0)
        calls = []
        with mock.patch.object(directo, "admin_call", side_effect=lambda *a: calls.append(a) or self.status(("a", ["onda-diferido/x"]))):
            t0 = time.monotonic()
            directo.wait_released(cfg, ["onda-diferido/x"], timeout=0.3, poll=0.05)
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertGreater(len(calls), 2)
        with mock.patch.object(directo, "admin_call", side_effect=dispatcharr.UpstreamError("caído")):
            directo.wait_released(cfg, ["onda-diferido/x"], timeout=5)  # Dispatcharr caído: no se espera


class ParaleloTest(unittest.TestCase):
    def test_a_la_vez_y_en_orden(self):
        # Las dos esperan a la otra: en serie no acabarían antes del plazo de la barrera.
        gate = threading.Barrier(2, timeout=2)
        self.assertEqual(dispatcharr.parallel(lambda: (gate.wait(), "a")[1], lambda: (gate.wait(), "b")[1]), ["a", "b"])

    def test_un_fallo_se_propaga(self):
        def boom():
            raise dispatcharr.UpstreamError("caído")
        with self.assertRaises(dispatcharr.UpstreamError):
            dispatcharr.parallel(lambda: 1, boom)


class OndaTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeDispatcharr)
        self.fake.mode, self.fake.requests, self.fake.stopped = "ok", [], []
        self.fake.fail_stop, self.fake.paginated, self.fake.changed, self.fake.fail_change = set(), False, [], set()
        self.fake.settings, self.fake.patched = [{"id": 19, "key": "onda_reglas", "value": {"keep": []}}], []
        serve(self.fake)
        self.cfg = s.Config(
            dispatcharr_url=f"http://127.0.0.1:{self.fake.server_address[1]}",
            port=0,
            fail_delay=0.0,
            api_key=ADMIN_KEY,
        )
        self.start_app(self.cfg)

    def start_app(self, cfg: s.Config, extension: s.Extension | None = None) -> None:
        if hasattr(self, "app"):
            self.app.shutdown()
            self.app.server_close()
        self.app = s.make_server(cfg, host="127.0.0.1", extension=extension)
        serve(self.app)
        self.base = f"http://127.0.0.1:{self.app.server_address[1]}"

    def tearDown(self) -> None:
        for srv in (self.app, self.fake):
            srv.shutdown()
            srv.server_close()

    def call(self, method: str, path: str, body: object = None, headers: dict | None = None):
        raw = body if isinstance(body, bytes) else (None if body is None else json.dumps(body).encode())
        req = urllib.request.Request(self.base + path, data=raw, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                status, hdrs, text = r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            status, hdrs, text = e.code, e.headers, e.read()
            e.close()
        return status, json.loads(text), hdrs

    def now(self, username: str, password: str, device: str = "Pixel 8", headers: dict | None = None):
        return self.call("POST", s.PATH_NOW, {"username": username, "password": password, "device": device}, headers)

    def release(self, username: str, password: str, headers: dict | None = None):
        return self.call("POST", s.PATH_RELEASE, {"username": username, "password": password, "device": "Pixel 8"}, headers)

    # --- release: cortar la emisión a la tele al cambiar de canal ---

    def test_release_corta_solo_las_sesiones_hls_del_usuario(self) -> None:
        status, body, _ = self.release("alice", XC_USERS["alice"])
        self.assertEqual((status, body), (200, {"released": 2}))
        # ni su reproducción en el móvil (mpegts) ni la emisión de bob
        self.assertEqual(sorted(self.fake.stopped), [("canal-a", "c1"), ("canal-b", "c4")])

    def test_release_sin_sesiones_es_200_con_cero(self) -> None:
        status, body, _ = self.release("carol", XC_USERS["carol"])
        self.assertEqual((status, body), (200, {"released": 0}))
        self.assertEqual(self.fake.stopped, [])

    def test_release_con_contrasena_mala_es_401_y_no_corta_nada(self) -> None:
        status, body, _ = self.release("alice", "mala")
        self.assertEqual((status, body), (401, {"error": "credenciales_invalidas"}))
        status, _, _ = self.release("alice", XC_USERS["bob"])
        self.assertEqual(status, 401)
        self.assertEqual(self.fake.stopped, [])

    def test_release_sin_clave_de_api_es_503_sin_preguntar_a_dispatcharr(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, api_key=""))
        status, body, _ = self.release("alice", XC_USERS["alice"])
        self.assertEqual((status, body), (503, {"error": "no_configurado"}))
        self.assertEqual((self.fake.requests, self.fake.stopped), ([], []))

    def test_release_con_la_api_de_dispatcharr_caida_es_502(self) -> None:
        self.fake.mode = "admin_error"
        status, body, _ = self.release("alice", XC_USERS["alice"])
        self.assertEqual((status, body), (502, {"error": "dispatcharr_no_disponible"}))

    def test_release_con_clave_de_api_mala_es_502(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, api_key="otra"))
        status, _, _ = self.release("alice", XC_USERS["alice"])
        self.assertEqual(status, 502)
        self.assertEqual(self.fake.stopped, [])

    def test_release_aguanta_mas_que_el_limite_de_contrasenas_pero_tiene_el_suyo(self) -> None:
        for _ in range(10):  # zapear: más de los 5 intentos de contraseña
            self.assertEqual(self.release("alice", XC_USERS["alice"])[0], 200)
        self.assertEqual(self.now("alice", XC_USERS["alice"])[0], 200)  # no gasta los intentos de contraseña
        self.start_app(dataclasses.replace(self.cfg, release_max=3))
        codes = [self.release("alice", XC_USERS["alice"])[0] for _ in range(4)]
        self.assertEqual(codes, [200, 200, 200, 429])

    def test_los_fallos_de_release_cuentan_en_el_limite_de_contrasenas(self) -> None:
        for _ in range(5):
            self.assertEqual(self.release("alice", "mala")[0], 401)
        # quien adivina por release se queda sin intentos en los dos
        self.assertEqual(self.now("alice", XC_USERS["alice"])[0], 429)
        self.assertEqual(self.release("alice", XC_USERS["alice"])[0], 429)

    def test_en_paralelo_release_tampoco_deja_probar_mas_de_cinco_contrasenas(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        self.start_app(dataclasses.replace(self.cfg, fail_delay=0.3))  # que los fallos se solapen de verdad
        with ThreadPoolExecutor(20) as pool:
            codes = list(pool.map(lambda i: self.release("alice", f"mala-{i}")[0], range(20)))
        self.assertLessEqual(codes.count(401), 5)
        self.assertEqual(codes.count(401) + codes.count(429), 20)
        self.assertLessEqual(len(self.fake.requests), 5)  # las demás no llegan a preguntar a Dispatcharr

    def test_una_sesion_que_ya_se_cerro_no_impide_cortar_las_demas(self) -> None:
        self.fake.fail_stop = {"c1"}
        status, body, _ = self.release("alice", XC_USERS["alice"])
        self.assertEqual((status, body), (200, {"released": 1}))
        self.assertEqual(self.fake.stopped, [("canal-b", "c4")])

    def test_usuario_validado_que_no_aparece_en_la_api_es_502(self) -> None:
        XC_USERS["dave"] = "xc-dave"
        try:
            status, body, _ = self.release("dave", "xc-dave")
        finally:
            del XC_USERS["dave"]
        self.assertEqual((status, body), (502, {"error": "dispatcharr_no_disponible"}))

    def test_los_usuarios_paginados_se_recorren_enteros(self) -> None:
        self.fake.paginated = True
        status, body, _ = self.release("alice", XC_USERS["alice"])
        self.assertEqual((status, body), (200, {"released": 2}))

    def test_release_deja_su_linea_de_log_sin_contrasena(self) -> None:
        with self.assertLogs("onda-home", level="INFO") as logs:
            self.release("alice", XC_USERS["alice"])
        line = "\n".join(logs.output)
        self.assertIn("release ip=", line)
        self.assertIn("user=alice", line)
        self.assertIn("result=ok(2)", line)
        self.assertNotIn(XC_USERS["alice"], line)
        self.assertNotIn("clave", line)

    # --- now: info técnica de lo que ve el usuario ---

    def test_now_da_lo_que_ve_el_usuario_sin_la_url_del_origen(self) -> None:
        status, body, _ = self.now("alice", XC_USERS["alice"])
        self.assertEqual(status, 200)
        la1 = {c["name"]: c for c in body["channels"]}["La 1"]
        self.assertEqual(la1, {
            "channel": 1, "name": "La 1", "provider": "proveedor-a", "source": "AV: LA1 RAW", "fallback": False,
            "source_index": 2, "source_count": 3, "resolution": "1920x1080", "video_codec": "h264", "fps": 25.0,
            "audio_codec": "aac", "audio_channels": "stereo", "bitrate_kbps": 6512.4, "ffmpeg_speed": 1.02,
            "uptime_s": 61.5, "state": "active", "outputs": ["hls", "mpegts"],
        })
        self.assertNotIn("clave", json.dumps(body))  # ni la URL ni nada que la lleve
        self.assertEqual(self.fake.stopped, [])  # consultar no corta nada

    def test_now_tolera_huecos_y_la_carta(self) -> None:
        _, body, _ = self.now("alice", XC_USERS["alice"])
        la2 = {c["name"]: c for c in body["channels"]}["La 2"]
        self.assertEqual((la2["source"], la2["source_index"], la2["fps"], la2["provider"]), ("Could Not Dispatch", None, 30.0, "custom"))
        self.assertIs(la2["fallback"], True)
        self.assertIs({c["name"]: c for c in body["channels"]}["La 1"]["fallback"], False)

    def test_now_solo_los_canales_del_usuario(self) -> None:
        _, body, _ = self.now("bob", XC_USERS["bob"])
        self.assertEqual([c["name"] for c in body["channels"]], ["La 1"])
        self.assertEqual(body["channels"][0]["outputs"], ["hls"])
        _, body, _ = self.now("carol", XC_USERS["carol"])
        self.assertEqual(body, {"channels": []})

    def test_now_incluye_lo_que_ve_una_tele_del_mando_de_otro_usuario(self) -> None:
        self.assertEqual(self.now("carol", XC_USERS["carol"])[1], {"channels": []})
        tele = {"username": "alice", "password": XC_USERS["alice"], "device": "tele", "kind": "androidtv", "state": {"channel": 1, "stats": {"via": "ts"}}}
        self.assertEqual(self.call("POST", s.PATH_REMOTE_TV, tele)[0], 200)
        _, body, _ = self.now("carol", XC_USERS["carol"])
        self.assertIn("La 1", [c["name"] for c in body["channels"]])
        self.assertNotIn("clave", json.dumps(body))

    def test_now_con_contrasena_mala_es_401_y_cuenta_en_el_limite_de_contrasenas(self) -> None:
        self.assertEqual(self.now("alice", "mala")[0], 401)
        for _ in range(4):
            self.now("alice", "mala")
        self.assertEqual(self.now("alice", XC_USERS["alice"])[0], 429)

    def test_now_no_gasta_el_cupo_de_release(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, now_max=2, release_max=2))
        codes = [self.now("alice", XC_USERS["alice"])[0] for _ in range(3)]
        self.assertEqual(codes, [200, 200, 429])
        self.assertEqual(self.release("alice", XC_USERS["alice"])[0], 200)

    def test_numeros_raros_y_ids_de_distinto_tipo(self) -> None:
        self.assertIsNone(dispatcharr.num("nan"))
        self.assertIsNone(dispatcharr.num("inf"))
        self.assertEqual(dispatcharr.num("0"), 0.0)
        with mock.patch.dict(ADMIN_DETAIL["canal-a"], {"stream_id": "20", "actual_fps": "0.0"}):
            _, body, _ = self.now("alice", XC_USERS["alice"])
        la1 = {c["name"]: c for c in body["channels"]}["La 1"]
        self.assertEqual((la1["source_index"], la1["fps"]), (2, 0.0))  # id en texto contra lista de enteros; 0 fps se respeta

    def test_now_para_antes_del_plazo_y_devuelve_lo_que_tiene(self) -> None:
        with mock.patch.object(directo.time, "monotonic", return_value=1000.0):
            chans = directo.now_info(self.cfg, "alice", deadline=1000.0 + self.cfg.upstream_timeout - 1)
        self.assertEqual(chans, [])

    def test_now_sin_clave_de_api_es_503(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, api_key=""))
        self.assertEqual(self.now("alice", XC_USERS["alice"]), (503, {"error": "no_configurado"}, mock.ANY))

    # --- sources / source: ver y cambiar el origen del canal que se ve ---

    def sources(self, username: str, password: str, channel: object = 1):
        return self.call("POST", s.PATH_SOURCES, {"username": username, "password": password, "device": "Pixel 8", "channel": channel})

    def source(self, username: str, password: str, source: object, channel: object = 1):
        body = {"username": username, "password": password, "device": "Pixel 8", "channel": channel, "source": source}
        return self.call("POST", s.PATH_SOURCE, body)

    def test_sources_en_su_orden_sin_carta_ni_caducados(self) -> None:
        status, body, hdrs = self.sources("alice", XC_USERS["alice"])
        self.assertEqual(status, 200)
        self.assertEqual(body, {"channel": 1, "sources": [
            {"id": 10, "name": "HD: LA 1 RAW", "provider": "proveedor-b", "resolution": "1920x1080", "fps": 50.0, "current": False, "busy": False, "favorite": False},
            {"id": 20, "name": "AV: LA1 RAW", "provider": "proveedor-a", "resolution": "1920x1080", "fps": 25.0, "current": True, "busy": False, "favorite": False},
            # proveedor-a está lleno, pero es el que ya usa el canal: cambiar dentro de él reutiliza la conexión
            {"id": 15, "name": "FHD: LA 1 HD", "provider": "proveedor-a", "resolution": "1920x1080", "fps": 30.0, "current": False, "busy": False, "favorite": False},
            {"id": 30, "name": "ES: LA 1 hd", "provider": "lleno", "resolution": None, "fps": None, "current": False, "busy": True, "favorite": False},
            {"id": 31, "name": "LA 1 SIN LIMITE", "provider": "sin-limite", "resolution": None, "fps": None, "current": False, "busy": False, "favorite": False},
            {"id": 32, "name": "LA 1 APAGADO", "provider": "apagado", "resolution": None, "fps": None, "current": False, "busy": True, "favorite": False},
        ]})
        self.assertNotIn("clave", json.dumps(body))
        self.assertEqual(hdrs["Access-Control-Allow-Origin"], "*")
        self.assertEqual(self.fake.changed, [])

    def favorite(self, username: str, password: str, source: object, mark: object = True, channel: object = 1):
        body = {"username": username, "password": password, "device": "Pixel 8", "channel": channel, "source": source, "favorite": mark}
        return self.call("POST", s.PATH_SOURCE_FAVORITE, body)

    def favorites(self) -> object:
        return next((x["value"] for x in self.fake.settings if x["key"] == "onda_favoritos"), None)

    def test_favorito_se_guarda_sube_el_primero_y_sale_en_sources(self) -> None:
        with self.assertLogs("onda-home", level="INFO") as logs:
            self.assertEqual(self.favorite("bob", XC_USERS["bob"], 30)[:2], (200, {"ok": True, "source": 30, "favorite": True}))
        self.assertIn("result=ok canal=1 origen=30 favorito=True", "\n".join(logs.output))
        self.assertEqual(self.favorites(), {"canales": {"1": 30}})
        self.assertEqual(self.fake.patched, [("/api/channels/channels/1/", {"streams": [30, 10, 20]})])
        self.assertEqual(self.fake.changed, [])  # no cambia lo que se ve
        self.assertEqual(self.fake.settings[0]["value"], {"keep": []})  # el de las grabaciones, intacto
        _, body, _ = self.sources("alice", XC_USERS["alice"])
        self.assertEqual([x["id"] for x in body["sources"] if x["favorite"]], [30])
        # Otro favorito del mismo canal sustituye al anterior.
        self.assertEqual(self.favorite("alice", XC_USERS["alice"], 10)[0], 200)
        self.assertEqual(self.favorites(), {"canales": {"1": 10}})
        self.assertEqual(len(self.fake.patched), 1)  # el 10 ya era el primero en el canal

    def test_quitar_favorito_solo_quita_el_que_es(self) -> None:
        self.fake.settings.append({"id": 20, "key": "onda_favoritos", "value": {"canales": {"1": 10, "2": 40}}})
        self.assertEqual(self.favorite("alice", XC_USERS["alice"], 20, False)[:2], (200, {"ok": True, "source": 20, "favorite": False}))
        self.assertEqual(self.favorites(), {"canales": {"1": 10, "2": 40}})
        self.assertEqual(self.favorite("alice", XC_USERS["alice"], 10, False)[0], 200)
        self.assertEqual(self.favorites(), {"canales": {"2": 40}})
        self.assertEqual(self.fake.patched, [])

    def test_favorito_no_valido_o_de_un_canal_que_no_ve(self) -> None:
        for sid in (99, 25, 40):  # la carta, uno caducado y uno de La 2
            with self.subTest(source=sid):
                self.assertEqual(self.favorite("alice", XC_USERS["alice"], sid)[:2], (409, {"error": "origen_no_valido"}))
        self.assertEqual(self.favorite("carol", XC_USERS["carol"], 10)[:2], (404, {"error": "no_lo_estas_viendo"}))
        for mark in (None, "true", 1):
            with self.subTest(mark=mark):
                self.assertEqual(self.favorite("alice", XC_USERS["alice"], 10, mark)[:2], (400, {"error": "peticion_invalida"}))
        self.assertIsNone(self.favorites())
        self.assertEqual(self.fake.patched, [])

    def test_sources_con_los_favoritos_ilegibles_sigue_dando_la_lista(self) -> None:
        self.fake.settings = {"results": []}  # no es la lista que se espera
        status, body, _ = self.sources("alice", XC_USERS["alice"])
        self.assertEqual(status, 200)
        self.assertFalse(any(x["favorite"] for x in body["sources"]))
        self.assertEqual(self.favorite("alice", XC_USERS["alice"], 30)[:2], (502, {"error": "dispatcharr_no_disponible"}))

    def test_favorito_que_no_se_puede_guardar_devuelve_el_canal_a_su_orden(self) -> None:
        with mock.patch.object(fuentes, "_put_favorites", side_effect=dispatcharr.UpstreamError("caído")):
            self.assertEqual(self.favorite("alice", XC_USERS["alice"], 30)[:2], (502, {"error": "dispatcharr_no_disponible"}))
        self.assertEqual(self.fake.patched, [("/api/channels/channels/1/", {"streams": [30, 10, 20]}),
                                             ("/api/channels/channels/1/", {"streams": [10, 20, 30]})])
        self.fake.patched.clear()
        self.fake.settings = {"results": []}  # ilegible: ni se toca el canal
        self.assertEqual(self.favorite("alice", XC_USERS["alice"], 30)[0], 502)
        self.assertEqual(self.fake.patched, [])

    def test_favorito_con_un_orden_raro_del_canal_no_lo_toca(self) -> None:
        real = fuentes.admin_call
        raro = lambda c, m, p, b=None: {"streams": [10, "20"]} if (m, p) == ("GET", "/api/channels/channels/1/") else real(c, m, p, b)
        with mock.patch.object(fuentes, "admin_call", side_effect=raro):
            self.assertEqual(self.favorite("alice", XC_USERS["alice"], 30)[:2], (502, {"error": "dispatcharr_no_disponible"}))
        self.assertEqual(self.fake.patched, [])

    def test_sources_de_un_canal_que_no_ve_es_404(self) -> None:
        for user, channel in (("carol", 1), ("bob", 2), ("alice", 999)):
            with self.subTest(user=user, channel=channel):
                self.assertEqual(self.sources(user, XC_USERS[user], channel)[:2], (404, {"error": "no_lo_estas_viendo"}))

    def test_source_cambia_el_origen_del_canal(self) -> None:
        with self.assertLogs("onda-home", level="INFO") as logs:
            status, body, _ = self.source("bob", XC_USERS["bob"], 10)  # cualquier usuario que lo vea
        self.assertEqual((status, body), (200, {"ok": True, "source": 10}))
        self.assertEqual(self.fake.changed, [("canal-a", {"stream_id": 10})])
        line = "\n".join(logs.output)
        self.assertIn("source ip=", line)
        self.assertIn("user=bob", line)
        self.assertIn("result=ok canal=1 origen=10", line)
        self.assertNotIn(XC_USERS["bob"], line)
        self.assertNotIn("clave", line)

    def test_source_avisa_al_organizador_de_que_lo_pidio_alguien(self) -> None:
        picked = []
        self.app.organizer = mock.Mock(chosen=lambda uuid, sid: picked.append((uuid, sid)))
        self.assertEqual(self.source("bob", XC_USERS["bob"], 10)[0], 200)
        self.assertEqual(picked, [("canal-a", 10)])

    def test_source_deja_primero_el_origen_elegido(self) -> None:
        picked = []
        self.app.organizer = mock.Mock(chosen=lambda uuid, sid: None, promote=lambda uuid, sid: picked.append((uuid, sid)))
        self.assertEqual(self.source("bob", XC_USERS["bob"], 10)[0], 200)
        self.assertEqual(picked, [("canal-a", 10)])

    def test_organizador_apagado_sin_clave_o_sin_disco(self) -> None:
        for cfg, level in ((s.Config(port=0), "INFO"), (s.Config(port=0, api_key="k", organizer_dir="/no/existe"), "ERROR")):
            srv = s.make_server(cfg, host="127.0.0.1")
            with self.subTest(level=level), self.assertLogs("onda-home", level):
                s.start_organizer(srv)
            self.assertIsNone(srv.organizer)
            srv.server_close()

    # --- administración: Ajustes → «Tu servidor», solo para admins de Dispatcharr (bob) ---

    def with_admin(self) -> None:
        from onda.comun import admin
        folder = tempfile.mkdtemp()
        self.start_app(dataclasses.replace(self.cfg, organizer_dir=folder, organizer_config=os.path.join(folder, "no.toml")))
        self.app.admin = admin.Tokens()

    def login(self, device: str = "Pixel 8", user: str = "bob", headers: dict | None = None, **extra):
        body = {"username": user, "password": XC_USERS[user], "device": device, **extra}
        return self.call("POST", s.PATH_ADMIN_LOGIN, body, headers)

    def token(self, device: str = "Pixel 8") -> str:
        status, body, _ = self.login(device=device)
        self.assertEqual(status, 200)
        return body["token"]

    def org(self, token: str, device: str = "Pixel 8", **extra):
        body = {"username": "bob", "password": XC_USERS["bob"], "device": device, "token": token, **extra}
        return self.call("POST", s.PATH_ADMIN_ORGANIZER, body)[:2]

    def test_admin_entra_el_admin_de_dispatcharr_y_el_permiso_es_de_ese_aparato(self) -> None:
        self.with_admin()
        self.assertEqual(self.login(user="alice")[:2], (403, {"error": "solo_administradores"}))
        self.assertEqual(self.call("POST", s.PATH_ADMIN_LOGIN, {"username": "bob", "password": "mala", "device": "x"})[:2],
                         (401, {"error": "credenciales_invalidas"}))
        status, body, _ = self.login(pin="000000", new_pin="1")  # lo que mandan las apps de antes no cuenta
        self.assertEqual((status, body["expires_in"], len(body["token"]) > 30), (200, 12 * 3600, True))
        self.assertEqual(self.org(body["token"])[0], 200)
        self.assertEqual(self.org(body["token"], device="Otro"), (401, {"error": "sin_permiso"}))
        self.assertEqual(self.org("inventado"), (401, {"error": "sin_permiso"}))
        alice = {"username": "alice", "password": XC_USERS["alice"], "device": "Pixel 8", "token": body["token"]}
        self.assertEqual(self.call("POST", s.PATH_ADMIN_ORGANIZER, alice)[:2], (401, {"error": "sin_permiso"}))

    def test_admin_quitarle_el_admin_corta_su_permiso(self) -> None:
        self.with_admin()
        tok = self.token()
        users = [{**u, "user_level": 1} if u["username"] == "bob" else u for u in ADMIN_GET["/api/accounts/users/"]]
        with mock.patch.dict(ADMIN_GET, {"/api/accounts/users/": users}):
            self.assertEqual(self.org(tok), (403, {"error": "solo_administradores"}))
        self.assertEqual(self.org(tok)[0], 200)

    def test_admin_solo_por_https_o_desde_casa(self) -> None:
        self.with_admin()
        fuera = {"X-Forwarded-For": "203.0.113.9"}
        self.assertEqual(self.login(headers=fuera)[:2], (403, {"error": "solo_en_casa"}))
        self.assertEqual(self.login(headers={**fuera, "X-Forwarded-Proto": "https"})[0], 200)
        for ip in ("192.168.1.20", "100.100.1.2", "fd7a:115c::1", "::ffff:10.0.0.4"):
            self.assertEqual(self.login(headers={"X-Forwarded-For": ip})[0], 200, ip)

    def test_admin_sin_carpeta_o_sin_clave(self) -> None:
        self.assertEqual(self.login()[:2], (503, {"error": "sin_carpeta"}))
        self.start_app(dataclasses.replace(self.cfg, api_key=""))
        self.assertEqual(self.login()[:2], (503, {"error": "no_configurado"}))
        srv = s.make_server(dataclasses.replace(self.cfg, port=0, organizer_dir="/no/existe/ni/se/puede"), host="127.0.0.1")
        with self.assertLogs("onda-home", "ERROR"):
            s.start_admin(srv)
        self.assertIsNone(srv.admin)
        srv.server_close()

    def test_organizador_apagado_en_el_servidor(self) -> None:
        self.with_admin()
        self.assertEqual(self.org(self.token()), (200, {"enabled": False, "reason": "apagado_en_servidor", "running": False,
                                                       "task": None, "preview": None, "numbering": None, "undo": None,
                                                       "last": None, "next": None, "changes": []}))
        self.assertEqual(self.org(self.token(), action="preview"), (409, {"error": "organizador_apagado"}))

    def test_organizador_acciones(self) -> None:
        from onda.canales import organizador
        self.with_admin()
        tok = self.token()
        self.app.organizer = org = mock.Mock(summary=lambda: {"enabled": True})
        self.assertEqual(self.org(tok), (200, {"enabled": True}))
        for action, args in (("run", ("run", None)), ("preview", ("preview", None)),
                             ("number_preview", ("number_preview", None)), ("number_undo", ("number_undo", None))):
            self.assertEqual(self.org(tok, action=action), (200, {"enabled": True}))
            org.start.assert_called_with(*args)
        self.assertEqual(self.org(tok, action="regroup", id="abc")[0], 200)
        org.start.assert_called_with("regroup", "abc")
        self.assertEqual(self.org(tok, action="number", id="def")[0], 200)
        org.start.assert_called_with("number", "def")
        self.assertEqual(self.org(tok, action="enabled", value=False)[0], 200)
        org.set_enabled.assert_called_once_with(False)
        for bad in ({"action": "borrar"}, {"action": "enabled"}, {"action": "enabled", "value": "no"}, {"action": "regroup"},
                    {"action": "number"}):
            self.assertEqual(self.org(tok, **bad), (400, {"error": "peticion_invalida"}))
        for exc, error in ((organizador.Busy, "ocupado"), (organizador.TooSoon, "recien_ordenado"),
                           (organizador.Stale, "vista_previa_caducada"), (organizador.NothingToUndo, "nada_que_deshacer")):
            org.start.side_effect = exc
            self.assertEqual(self.org(tok, action="run"), (409, {"error": error}))
        org.set_enabled.side_effect = OSError("lleno")
        with self.assertLogs("onda-home", "ERROR"):
            self.assertEqual(self.org(tok, action="enabled", value=True), (500, {"error": "no_se_pudo_guardar"}))

    def test_configuracion_se_lee_y_se_guarda_validada(self) -> None:
        self.with_admin()
        base = {"username": "bob", "password": XC_USERS["bob"], "device": "Pixel 8", "token": self.token()}
        status, body, _ = self.call("POST", s.PATH_ADMIN_CONFIG, base)
        self.assertEqual((status, body["origin"], body["groups"], body["config"]["canal"], body["error"]),
                         (200, "ninguna", ["XX| NACIONALES"], [], None))
        big = {"grupos_lista": ["XX| NACIONALES"], "canal": [{"nombre": f"Canal {i}", "numero": i, "grupo": "Generalistas"}
                                                            for i in range(1, 60)]}
        status, body, _ = self.call("POST", s.PATH_ADMIN_CONFIG, {**base, "config": big})
        self.assertEqual((status, body["origin"], len(body["config"]["canal"])), (200, "app", 59))
        status, body, _ = self.call("POST", s.PATH_ADMIN_CONFIG, {**base, "config": {"crear": "si"}})
        self.assertEqual((status, body["error"], "crear" in body["detail"]), (400, "config_no_valida", True))
        self.assertEqual(self.call("POST", s.PATH_ADMIN_CONFIG, base)[1]["config"]["grupos_lista"], ["XX| NACIONALES"])

    def test_source_dentro_del_proveedor_lleno_que_ya_usa_el_canal(self) -> None:
        self.assertEqual(self.source("alice", XC_USERS["alice"], 15)[:2], (200, {"ok": True, "source": 15}))
        self.assertEqual(self.fake.changed, [("canal-a", {"stream_id": 15})])

    def test_source_el_actual_no_reconecta(self) -> None:
        self.assertEqual(self.source("alice", XC_USERS["alice"], 20)[:2], (200, {"ok": True, "source": 20}))
        self.assertEqual(self.fake.changed, [])

    def test_source_con_el_proveedor_sin_hueco_es_409_ocupado(self) -> None:
        self.assertEqual(self.source("alice", XC_USERS["alice"], 30)[:2], (409, {"error": "ocupado"}))
        self.assertEqual(self.fake.changed, [])

    def test_source_si_dispatcharr_ya_no_tiene_hueco_es_409_ocupado(self) -> None:
        self.fake.fail_change = {10}
        self.assertEqual(self.source("alice", XC_USERS["alice"], 10)[:2], (409, {"error": "ocupado"}))

    def test_source_sin_tiempo_no_cambia_nada(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, request_deadline=self.cfg.upstream_timeout))
        self.assertEqual(self.source("alice", XC_USERS["alice"], 10)[:2], (502, {"error": "dispatcharr_no_disponible"}))
        self.assertEqual(self.fake.changed, [])

    def test_source_con_ids_en_texto(self) -> None:
        texto = [{**x, "id": str(x["id"]), "m3u_account": str(x["m3u_account"])} for x in ADMIN_STREAMS["1"]]
        with mock.patch.dict(ADMIN_STREAMS, {"1": texto}), mock.patch.dict(ADMIN_DETAIL["canal-a"], {"stream_id": "20"}):
            _, body, _ = self.sources("alice", XC_USERS["alice"])
            self.assertEqual([(x["current"], x["busy"]) for x in body["sources"][:4]], [(False, False), (True, False), (False, False), (False, True)])
            self.assertEqual(self.source("alice", XC_USERS["alice"], 10)[0], 200)
        self.assertEqual(self.fake.changed, [("canal-a", {"stream_id": 10})])

    def test_source_que_no_es_del_canal_es_409(self) -> None:
        for sid in (99, 25, 40, 12345):  # la carta, uno caducado, uno de La 2 y uno que no existe
            with self.subTest(source=sid):
                self.assertEqual(self.source("alice", XC_USERS["alice"], sid)[:2], (409, {"error": "origen_no_valido"}))
        self.assertEqual(self.fake.changed, [])

    def test_source_de_un_canal_que_no_ve_es_404(self) -> None:
        self.assertEqual(self.source("carol", XC_USERS["carol"], 10)[:2], (404, {"error": "no_lo_estas_viendo"}))
        self.assertEqual(self.source("bob", XC_USERS["bob"], 40, channel=2)[:2], (404, {"error": "no_lo_estas_viendo"}))
        self.assertEqual(self.fake.changed, [])

    def test_origen_de_lo_que_ve_una_tele_del_mando_de_otro_usuario(self) -> None:
        self.assertEqual(self.sources("carol", XC_USERS["carol"], 1)[0], 404)
        tele = {"username": "alice", "password": XC_USERS["alice"], "device": "tele", "kind": "androidtv", "state": {"channel": 1, "stats": {"via": "ts"}}}
        self.assertEqual(self.call("POST", s.PATH_REMOTE_TV, tele)[0], 200)
        self.assertEqual(self.sources("carol", XC_USERS["carol"], 1)[0], 200)
        self.assertEqual(self.source("carol", XC_USERS["carol"], 10)[:2], (200, {"ok": True, "source": 10}))
        self.assertEqual(self.fake.changed, [("canal-a", {"stream_id": 10})])
        self.assertEqual(self.sources("carol", XC_USERS["carol"], 999)[0], 404)  # lo que no ve nadie, sigue sin poder

    def test_origen_con_una_tele_de_un_usuario_borrado(self) -> None:
        self.app.remote.report("borrado", "tele-vieja", None, "lg", {"channel": None}, 0)
        self.assertEqual(self.sources("alice", XC_USERS["alice"], 1)[0], 200)

    def test_source_con_contrasena_mala_es_401_y_cuenta_en_el_limite_de_contrasenas(self) -> None:
        for _ in range(5):
            self.assertEqual(self.source("alice", "mala", 10)[:2], (401, {"error": "credenciales_invalidas"}))
        self.assertEqual(self.fake.changed, [])
        self.assertEqual(self.now("alice", XC_USERS["alice"])[0], 429)

    def test_source_y_sources_con_cuerpo_invalido_son_400(self) -> None:
        for channel, sid in ((None, 10), ("1", 10), (True, 10), (1, None), (1, 10.0), (0, 10), (1, -3)):
            with self.subTest(channel=channel, source=sid):
                self.assertEqual(self.source("alice", XC_USERS["alice"], sid, channel)[:2], (400, {"error": "peticion_invalida"}))
        self.assertEqual(self.sources("alice", XC_USERS["alice"], "1")[0], 400)
        self.assertEqual(self.fake.changed, [])

    def test_source_tiene_su_propio_limite(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, source_max=2))
        codes = [self.source("alice", XC_USERS["alice"], 20)[0] for _ in range(3)]
        self.assertEqual(codes, [200, 200, 429])
        self.assertEqual(self.sources("alice", XC_USERS["alice"])[0], 200)
        self.assertEqual(self.now("alice", XC_USERS["alice"])[0], 200)

    def test_source_sin_clave_de_api_es_503_y_con_dispatcharr_caido_502(self) -> None:
        self.fake.mode = "admin_error"
        self.assertEqual(self.source("alice", XC_USERS["alice"], 10)[:2], (502, {"error": "dispatcharr_no_disponible"}))
        self.start_app(dataclasses.replace(self.cfg, api_key=""))
        self.assertEqual(self.sources("alice", XC_USERS["alice"])[:2], (503, {"error": "no_configurado"}))

    # --- report: informes de la app (cierres y log) al log del servicio ---

    def report(self, username: str, password: str, **parts: object):
        body = {"username": username, "password": password, "device": "Pixel 8", "version": "1.0.52", **parts}
        return self.call("POST", s.PATH_REPORT, body)

    def test_report_deja_cada_linea_en_el_log_con_su_ref(self) -> None:
        with self.assertLogs("onda-home", level="INFO") as logs:
            status, body, _ = self.report("alice", XC_USERS["alice"], summary="Canal: 7 · Cuatro",
                                          crash="java.lang.IllegalStateException: x\n\tat app.onda.Foo.bar(Foo.kt:3)", log="10-26 W Cast: release")
        self.assertEqual(status, 200)
        ref = body["ref"]
        self.assertRegex(ref, r"^[0-9a-f]{8}$")
        out = "\n".join(logs.output)
        self.assertIn(f"report ref={ref} user=alice version=\"1.0.52\"", out)
        self.assertIn(f"report ref={ref} summary| Canal: 7 · Cuatro", out)
        self.assertIn(f"report ref={ref} crash|   at app.onda.Foo.bar(Foo.kt:3)", out)
        self.assertIn(f"report ref={ref} log| 10-26 W Cast: release", out)
        self.assertIn(f"result=ok(ref={ref})", out)
        self.assertNotIn(XC_USERS["alice"], out)

    def test_report_tapa_contrasenas_aunque_la_app_no_lo_haga(self) -> None:
        log = (f"GET http://iptv/live/alice/{XC_USERS['alice']}/7.ts\n"
               "GET http://iptv/series/bob/otra-clave/9.mkv\n"
               "GET http://iptv/player_api.php?username=bob&password=otra-clave&action=x")
        with self.assertLogs("onda-home", level="INFO") as logs:
            self.report("alice", XC_USERS["alice"], log=log)
        out = "\n".join(logs.output)
        self.assertNotIn(XC_USERS["alice"], out)
        self.assertNotIn("otra-clave", out)
        self.assertIn("/live/alice/***/7.ts", out)
        self.assertIn("password=***&action=x", out)

    # --- mando: el móvil manda órdenes a la tele ---

    def test_mando_de_punta_a_punta(self) -> None:
        cred = {"username": "alice", "password": XC_USERS["alice"]}
        tele = {**cred, "device": "lg-salon", "name": "Salón", "kind": "lg",
                "state": {"channel": 7, "name": "Telecinco", "title": "Informativos", "paused": False, "behind_s": 0,
                          "stats": {"via": "diferido", "resolution": "1920x1080", "fps": 50, "buffer_s": 4}}}
        self.assertEqual(self.call("POST", s.PATH_REMOTE_TV, tele)[:2], (200, {"orders": []}))
        status, body, _ = self.call("POST", s.PATH_REMOTE_TVS, {**cred, "device": "pixel"})
        self.assertEqual((status, [(t["device"], t["state"]["channel"]) for t in body["teles"]]), (200, [("lg-salon", 7)]))
        self.assertEqual(body["teles"][0]["state"]["stats"], {"via": "diferido", "resolution": "1920x1080", "fps": 50.0, "dropped": None,
                                                             "buffer_s": 4.0, "kbps": None, "video": None, "audio": None})
        got = []
        waiting = threading.Thread(target=lambda: got.append(self.call("POST", s.PATH_REMOTE_TV, {**tele, "wait": True})[:2]))
        waiting.start()
        time.sleep(0.2)
        order = {**cred, "device": "pixel", "tele": "lg-salon", "action": "tune", "channel": 9}
        self.assertEqual(self.call("POST", s.PATH_REMOTE_ORDER, order)[:2], (200, {"ok": True}))
        waiting.join(3)
        self.assertEqual(got, [(200, {"orders": [{"action": "tune", "channel": 9}]})])
        self.assertEqual(self.call("POST", s.PATH_REMOTE_ORDER, {**order, "tele": "otra"})[:2], (404, {"error": "tele_no_conectada"}))
        self.assertEqual(self.call("POST", s.PATH_REMOTE_ORDER, {**order, "action": "borrar"})[0], 400)
        self.assertEqual(self.call("POST", s.PATH_REMOTE_TVS, {**cred, "password": "mala"})[0], 401)

    def test_mando_otro_usuario_ve_y_manda(self) -> None:
        tele = {"username": "alice", "password": XC_USERS["alice"], "device": "lg-salon", "kind": "lg", "state": {"channel": 7, "stats": {"via": "ts"}}}
        self.call("POST", s.PATH_REMOTE_TV, tele)
        bob = {"username": "bob", "password": XC_USERS["bob"], "device": "pixel"}
        self.assertEqual([t["device"] for t in self.call("POST", s.PATH_REMOTE_TVS, bob)[1]["teles"]], ["lg-salon"])
        self.assertEqual(self.call("POST", s.PATH_REMOTE_ORDER, {**bob, "tele": "lg-salon", "action": "stop"})[:2], (200, {"ok": True}))

    def test_report_no_necesita_la_clave_de_api(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, api_key=""))
        self.assertEqual(self.report("alice", XC_USERS["alice"], log="x")[0], 200)

    def test_report_con_contrasena_mala_es_401_y_no_guarda_nada(self) -> None:
        with self.assertLogs("onda-home", level="INFO") as logs:
            status, _, _ = self.report("alice", "mala", log="secreto-del-log")
        self.assertEqual(status, 401)
        self.assertNotIn("secreto-del-log", "\n".join(logs.output))

    def test_report_quita_caracteres_de_control_y_limita_las_lineas(self) -> None:
        log = "\n".join(f"\x1b[31mlinea {i}\r" for i in range(informe.MAX_REPORT_LINES + 500))
        with self.assertLogs("onda-home", level="INFO") as logs:
            status, _, _ = self.report("alice", XC_USERS["alice"], log=log, crash=["no es texto"])
        self.assertEqual(status, 200)
        lines = [l for l in logs.output if " log| " in l]
        self.assertEqual(len(lines), informe.MAX_REPORT_LINES)
        self.assertTrue(lines[-1].endswith(f"[31mlinea {informe.MAX_REPORT_LINES + 499}"))  # se queda con el final: lo último antes del fallo
        self.assertFalse(any("\x1b" in l or "\r" in l for l in logs.output))
        self.assertFalse(any(" crash| " in l for l in logs.output))

    def test_report_admite_cuerpos_grandes_pero_no_sin_limite(self) -> None:
        self.assertEqual(self.report("alice", XC_USERS["alice"], log="a" * 60_000)[0], 200)
        self.assertEqual(self.report("alice", XC_USERS["alice"], log="a\n" * 60_000)[0], 200)  # 15 min de log: más de 64 KB
        self.assertEqual(self.report("alice", XC_USERS["alice"], log="a" * (s.MAX_REPORT_BODY + 1))[0], 400)
        # el límite grande es solo de report
        self.assertEqual(self.now("alice", XC_USERS["alice"], device="x" * s.MAX_BODY)[0], 400)

    # --- camino feliz y fallos de credenciales ---

    def test_credenciales_buenas_son_200_sin_cache(self) -> None:
        status, _, hdrs = self.now("alice", XC_USERS["alice"])
        self.assertEqual(status, 200)
        self.assertEqual(hdrs["Cache-Control"], "no-store")

    def test_contrasena_mala_es_401(self) -> None:
        status, body, _ = self.now("alice", "otra")
        self.assertEqual((status, body), (401, {"error": "credenciales_invalidas"}))

    def test_la_contrasena_de_otro_usuario_es_401(self) -> None:
        self.assertEqual(self.now("alice", XC_USERS["bob"])[0], 401)

    def test_usuario_inexistente_es_401_igual_que_contrasena_mala(self) -> None:
        # Dispatcharr contesta 404 a un usuario que no existe: no puede notarse desde fuera.
        malo = self.now("alice", "otra")
        fantasma = self.now("nadie", "otra")
        self.assertEqual(malo[:2], fantasma[:2])

    def test_fallo_de_credenciales_tarda_el_retardo_fijo(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, fail_delay=0.3))
        for user, password in (("alice", "otra"), ("nadie", "otra")):
            t0 = time.monotonic()
            self.assertEqual(self.now(user, password)[0], 401)
            self.assertGreaterEqual(time.monotonic() - t0, 0.29)
        t0 = time.monotonic()
        self.assertEqual(self.now("alice", XC_USERS["alice"])[0], 200)
        self.assertLess(time.monotonic() - t0, 0.29)

    # --- límite de intentos ---

    def test_sexto_intento_en_un_minuto_es_429_aunque_las_credenciales_sean_buenas(self) -> None:
        for _ in range(5):
            self.assertEqual(self.now("alice", "otra")[0], 401)
        status, body, hdrs = self.now("alice", XC_USERS["alice"])
        self.assertEqual((status, body), (429, {"error": "demasiados_intentos"}))
        self.assertEqual(hdrs["Retry-After"], "60")
        self.assertEqual(len(self.fake.requests), 5)  # el 429 no llega a Dispatcharr

    def test_el_limite_es_por_ip_y_usa_el_ultimo_salto_de_x_forwarded_for(self) -> None:
        def desde(xff: str) -> int:
            return self.now("alice", "otra", headers={"X-Forwarded-For": xff})[0]

        for i in range(5):
            self.assertEqual(desde(f"9.9.9.{i}, 2.2.2.2"), 401)  # el primer salto lo inventa el cliente
        self.assertEqual(desde("8.8.8.8, 2.2.2.2"), 429)
        self.assertEqual(desde("8.8.8.8, 3.3.3.3"), 401)

    def test_una_ipv6_cuenta_por_su_64(self) -> None:
        def desde(xff: str) -> int:
            return self.now("alice", "otra", headers={"X-Forwarded-For": xff})[0]

        for i in range(5):
            self.assertEqual(desde(f"2001:db8:1:2::{i + 1}"), 401)
        self.assertEqual(desde("2001:db8:1:2:ffff::9"), 429)  # misma /64, otra dirección
        self.assertEqual(desde("2001:db8:1:3::1"), 401)
        self.assertEqual(acceso.rate_key("1.2.3.4"), "1.2.3.4")
        self.assertEqual(acceso.rate_key("::ffff:1.2.3.4"), "::ffff:1.2.3.4")
        self.assertEqual(acceso.rate_key("2001:db8::5|alice"), "2001:db8::/64|alice")
        self.assertEqual(acceso.rate_key("raro"), "raro")

    def test_muchas_ips_no_dan_mas_intentos_contra_una_cuenta(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, rate_user_max=3))
        casa, fuera = {"X-Forwarded-For": "1.1.1.1"}, {"X-Forwarded-For": "7.7.7.7"}
        self.assertEqual(self.now("alice", XC_USERS["alice"], headers=casa)[0], 200)
        intentos = [self.now("alice", "otra", headers={"X-Forwarded-For": f"9.9.9.{i}"})[0] for i in range(4)]
        self.assertEqual(intentos, [401, 401, 401, 429])
        self.assertEqual(self.now("alice", XC_USERS["alice"], headers=fuera)[0], 429)  # acertar tampoco se distingue
        self.assertEqual(self.now("alice", XC_USERS["alice"], headers=casa)[0], 200)  # quien ya entró desde ahí sigue
        self.assertEqual(self.now("bob", XC_USERS["bob"], headers=fuera)[0], 200)  # las demás cuentas, también

    def test_entrar_a_la_vez_desde_una_ip_nueva_devuelve_todos_los_intentos(self) -> None:
        limiter = acceso.PasswordLimiter(5, 2, 60)
        a_la_vez = [limiter.take("1.1.1.1", "alice") for _ in range(2)]
        for taken in a_la_vez:
            limiter.accepted("1.1.1.1", "alice", taken)
        self.assertIsNotNone(limiter.take("2.2.2.2", "alice"))
        self.assertIsNotNone(limiter.take("3.3.3.3", "alice"))
        self.assertIsNone(limiter.take("4.4.4.4", "alice"))

    def test_una_cuenta_agotada_no_gasta_los_intentos_de_la_ip(self) -> None:
        limiter = acceso.PasswordLimiter(1, 1, 60)
        limiter.take("9.9.9.9", "alice")
        self.assertIsNone(limiter.take("1.1.1.1", "alice"))
        self.assertIsNotNone(limiter.take("1.1.1.1", "bob"))

    def test_una_contrasena_recordada_no_salta_el_limite_desde_otra_ip(self) -> None:
        def teles(password: str, ip: str) -> int:
            return self.call("POST", s.PATH_REMOTE_TVS, {"username": "alice", "password": password}, {"X-Forwarded-For": ip})[0]

        self.assertEqual(teles(XC_USERS["alice"], "1.1.1.1"), 200)
        self.assertEqual([teles("otra", "9.9.9.9") for _ in range(5)], [401] * 5)
        self.assertEqual(teles(XC_USERS["alice"], "9.9.9.9"), 429)
        self.assertEqual(teles(XC_USERS["alice"], "1.1.1.1"), 200)

    def test_entrar_bien_no_gasta_intentos_de_la_cuenta(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, rate_user_max=1))
        for i in range(4):
            self.assertEqual(self.now("alice", XC_USERS["alice"], headers={"X-Forwarded-For": f"9.9.9.{i}"})[0], 200)
        self.fake.mode = "error"
        self.assertEqual([self.now("alice", "x", headers={"X-Forwarded-For": f"8.8.8.{i}"})[0] for i in range(2)], [502, 502])

    def test_conexiones_a_la_vez_por_ip(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, max_connections_per_ip=1, remote_wait=1.0))
        tele = {"username": "alice", "password": XC_USERS["alice"], "device": "lg-salon", "kind": "lg", "state": {"channel": 7, "stats": {"via": "ts"}}, "wait": True}
        held = threading.Thread(target=lambda: self.call("POST", s.PATH_REMOTE_TV, tele, {"X-Forwarded-For": "5.5.5.5"}))
        held.start()
        deadline = time.monotonic() + 3
        while "5.5.5.5" not in self.app._per_ip and time.monotonic() < deadline:  # la tele espera órdenes: ocupa la plaza
            time.sleep(0.01)
        status, body, hdrs = self.call("GET", s.PATH_HEALTH, headers={"X-Forwarded-For": "5.5.5.5"})
        self.assertEqual((status, body, hdrs["Retry-After"]), (429, {"error": "demasiadas_conexiones"}, "5"))
        self.assertEqual(self.call("GET", s.PATH_HEALTH, headers={"X-Forwarded-For": "6.6.6.6"})[0], 200)
        held.join(5)
        self.assertEqual(self.call("GET", s.PATH_HEALTH, headers={"X-Forwarded-For": "5.5.5.5"})[0], 200)  # se libera

    def test_el_cupo_de_la_ruta_se_mira_antes_de_leer_el_cuerpo(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, report_max=1))
        cred = {"username": "alice", "password": XC_USERS["alice"], "device": "Pixel 8"}
        self.assertEqual(self.call("POST", s.PATH_REPORT, {**cred, "summary": "x"})[0], 200)
        conn = http.client.HTTPConnection("127.0.0.1", self.app.server_address[1], timeout=2)
        conn.putrequest("POST", s.PATH_REPORT)
        conn.putheader("Content-Length", "300000")  # más que lo que admite la ruta: no se espera por él
        conn.endheaders()
        resp = conn.getresponse()
        self.assertEqual((resp.status, json.loads(resp.read())), (429, {"error": "demasiados_intentos"}))
        conn.close()
        self.assertEqual(self.call("POST", s.PATH_REPORT, {**cred, "summary": "x"})[0], 429)  # uno pequeño sí recibe su 429

    def test_el_limitador_poda_las_ips_caducadas(self) -> None:
        now = [0.0]
        limiter = s.RateLimiter(1, 60, clock=lambda: now[0])
        for i in range(1100):
            limiter.allow(f"ip{i}")
        now[0] = 61.0
        limiter.allow("nueva")
        self.assertEqual(list(limiter._hits), ["nueva"])

    def test_el_limitador_no_rehace_sus_claves_en_cada_llamada(self) -> None:
        now = [0.0]
        limiter = s.RateLimiter(1, 60, clock=lambda: now[0])
        now[0] = 61.0
        for i in range(1100):  # todas vivas: podar no quitaría ninguna
            limiter.allow(f"ip{i}")
        hits = limiter._hits
        now[0] = 62.0
        limiter.allow("otra")
        self.assertIs(limiter._hits, hits)

    def test_ventana_deslizante(self) -> None:
        now = [0.0]
        limiter = s.RateLimiter(2, 60, clock=lambda: now[0])
        self.assertEqual([limiter.allow("ip") for _ in range(3)], [True, True, False])
        self.assertTrue(limiter.allow("otra"))
        now[0] = 61.0
        self.assertTrue(limiter.allow("ip"))

    # --- entrada inválida ---

    def test_peticiones_invalidas_son_400(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, rate_max=1000))
        validas = {"username": "alice", "password": "x", "device": "d"}
        casos = [
            b"no es json",
            b"[]",
            b"",
            {**validas, "password": ""},
            {**validas, "password": 1234},
            {**validas, "password": "\ud800"},  # sustituto UTF-16 suelto: no se puede enviar a Dispatcharr
            {**validas, "username": "../secreto"},
            {**validas, "username": ".."},
            {**validas, "username": "a/b"},
            {**validas, "username": "alice\n"},
            {**validas, "username": "x" * 200},
            {**validas, "device": ["lista"]},
            {k: v for k, v in validas.items() if k != "username"},
            b'{"username":"alice","password":"' + b"p" * 5000 + b'"}',
        ]
        for caso in casos:
            with self.subTest(caso=caso):
                self.assertEqual(self.call("POST", s.PATH_NOW, caso)[0], 400)
        self.assertEqual(self.fake.requests, [])

    def test_device_es_opcional(self) -> None:
        body = {"username": "alice", "password": XC_USERS["alice"]}
        self.assertEqual(self.call("POST", s.PATH_NOW, body)[0], 200)

    # --- Dispatcharr caído ---

    def test_dispatcharr_con_error_es_502(self) -> None:
        for mode in ("error", "garbage"):
            self.fake.mode = mode
            with self.subTest(mode=mode):
                status, body, _ = self.now("alice", XC_USERS["alice"])
                self.assertEqual((status, body), (502, {"error": "dispatcharr_no_disponible"}))

    def test_dispatcharr_inalcanzable_es_502(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, dispatcharr_url="http://127.0.0.1:1"))
        self.assertEqual(self.now("alice", XC_USERS["alice"])[0], 502)

    # --- logs ---

    def test_un_log_por_intento_sin_contrasena(self) -> None:
        with self.assertLogs("onda-home", level="INFO") as cm:
            self.now("alice", XC_USERS["alice"], device="Pixel 8")
            self.now("alice", "contrasena-mala-777", device="Pixel 8")
            self.now("carol", XC_USERS["carol"], device="Tablet")
            self.now("alice", XC_USERS["alice"], device="Linea\nfalsa result=ok")
        lines = [r.getMessage() for r in cm.records]
        self.assertEqual(len(lines), 4)
        for line, want in zip(lines, ("result=ok(2)", "result=bad_credentials", "result=ok(0)", "result=ok(2)")):
            self.assertTrue(line.endswith(want), line)
        self.assertIn("user=alice device=\"Pixel 8\"", lines[0])
        self.assertNotIn("\n", "".join(lines))
        todo = "\n".join(lines)
        for secreto in (*XC_USERS.values(), "contrasena-mala-777", "clave"):
            self.assertNotIn(secreto, todo)

    def test_errores_de_dispatcharr_no_dejan_la_contrasena_en_el_log(self) -> None:
        with self.assertLogs("onda-home", level="INFO") as cm:
            self.fake.mode = "error"
            self.now("alice", "contrasena-secreta-1")
            self.fake.mode = "garbage"
            self.now("alice", "contrasena-secreta-2")
            self.start_app(dataclasses.replace(self.cfg, dispatcharr_url="http://127.0.0.1:1"))
            self.now("alice", "contrasena-secreta-3")
        lines = [r.getMessage() for r in cm.records]
        self.assertEqual(len(lines), 3)
        self.assertTrue(all("result=upstream_error(" in line for line in lines))
        self.assertNotIn("contrasena-secreta", "\n".join(lines))

    def test_un_fallo_inesperado_es_500_con_su_linea_de_log(self) -> None:
        with self.assertLogs("onda-home", level="INFO") as cm:
            with mock.patch.object(directo, "now_info", side_effect=RuntimeError("boom")):
                self.assertEqual(self.now("alice", XC_USERS["alice"])[:2], (500, {"error": "error_interno"}))
        lines = [r.getMessage() for r in cm.records]
        self.assertTrue(lines[0].endswith("result=internal_error(RuntimeError)"), lines[0])

    def test_scope_id_de_ipv6_no_llega_al_log(self) -> None:
        with self.assertLogs("onda-home", level="INFO") as cm:
            self.now("alice", XC_USERS["alice"], headers={"X-Forwarded-For": "fe80::1%eth0"})
        self.assertIn("ip=fe80::1 ", cm.records[0].getMessage())

    # --- conexiones lentas ---

    def raw_connect(self) -> socket.socket:
        sock = socket.create_connection(self.app.server_address, timeout=5)
        self.addCleanup(sock.close)
        return sock

    def read_until_closed(self, sock: socket.socket) -> bytes:
        data = b""
        try:
            while chunk := sock.recv(4096):
                data += chunk
        except (ConnectionResetError, socket.timeout):
            pass
        return data

    def test_un_goteo_se_corta_al_vencer_el_plazo_total(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, request_deadline=0.3))
        sock = self.raw_connect()
        sock.sendall(b"POST /onda/v1/now HTTP/1.0\r\nContent-Length: 50\r\n\r\n{")
        t0 = time.monotonic()
        self.read_until_closed(sock)
        self.assertGreaterEqual(time.monotonic() - t0, 0.25)
        self.assertLess(time.monotonic() - t0, 3)
        self.assertEqual(self.now("alice", XC_USERS["alice"])[0], 200)

    def test_las_conexiones_que_sobran_se_cierran_sin_atender(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, max_connections=2, request_deadline=5))
        ocupadas = [self.raw_connect(), self.raw_connect()]
        time.sleep(0.2)
        self.assertEqual(self.read_until_closed(self.raw_connect()), b"")
        for sock in ocupadas:
            sock.close()
        time.sleep(0.2)
        self.assertEqual(self.now("alice", XC_USERS["alice"])[0], 200)

    # --- rutas ---

    def test_health_dice_que_es_hogar_y_su_version(self) -> None:
        self.assertEqual(self.call("GET", s.PATH_HEALTH)[:2], (200, {"status": "ok", "hogar": 1, "version": "dev"}))
        self.start_app(dataclasses.replace(self.cfg, version="1.2.3"))
        self.assertEqual(self.call("GET", s.PATH_HEALTH)[1]["version"], "1.2.3")

    def test_la_version_sale_de_onda_version(self) -> None:
        with mock.patch.dict(os.environ, {"ONDA_VERSION": "1.0.0"}):
            self.assertEqual(s.Config.from_env().version, "1.0.0")
        with mock.patch.dict(os.environ, {"ONDA_VERSION": ""}):
            self.assertEqual(s.Config.from_env().version, "dev")

    def test_topes_de_disco_en_gib_y_dias_de_grabaciones(self) -> None:
        cfg = s.Config.from_env()
        self.assertEqual((cfg.timeshift_max_bytes, cfg.recordings_keep_days), (4 * 2**30, 0.0))
        env = {"TIMESHIFT_MAX_GB": "1.5", "GRABACIONES_MAX_GB": "20", "RECORDINGS_KEEP_DAYS": "30"}
        with mock.patch.dict(os.environ, env):
            cfg = s.Config.from_env()
        self.assertEqual((cfg.timeshift_max_bytes, cfg.grabaciones_max_bytes, cfg.recordings_keep_days),
                         (int(1.5 * 2**30), 20 * 2**30, 30.0))
        for bad in ({"TIMESHIFT_MAX_GB": "0"}, {"GRABACIONES_MAX_GB": "x"}, {"RECORDINGS_KEEP_DAYS": "-1"}, {"RECORDINGS_KEEP_DAYS": "nan"}):
            with self.subTest(env=bad), mock.patch.dict(os.environ, bad), self.assertRaises(SystemExit):
                s.Config.from_env()

    def test_un_numero_mal_puesto_sale_con_un_mensaje_claro(self) -> None:
        for bad in ({"PORT": "80a"}, {"RATE_WINDOW": "un minuto"}, {"MAX_CONNECTIONS": "1.5"}):
            with self.subTest(env=bad), mock.patch.dict(os.environ, bad), self.assertRaises(SystemExit) as e:
                s.Config.from_env()
            self.assertIn(next(iter(bad)), str(e.exception.code))

    def test_dispatcharr_url_solo_http(self) -> None:
        for url in ("file:///etc/passwd", "ftp://x", "dispatcharr:9191"):
            with self.subTest(url=url), mock.patch.dict(os.environ, {"DISPATCHARR_URL": url}):
                with self.assertRaises(SystemExit):
                    s.Config.from_env()

    def test_sin_canales_de_eventos(self) -> None:
        self.assertEqual(self.call("POST", "/onda/v1/eventos", {"username": "alice", "password": XC_USERS["alice"]})[:2],
                         (404, {"error": "no_encontrado"}))

    def test_una_extension_anade_rutas_post(self) -> None:
        seen = []

        def extra(srv, ip, raw):
            seen.append((srv is self.app, json.loads(raw)))
            return 200, {"extra": True}, "ok", "alice", "Pixel 8"
        self.start_app(self.cfg, s.Extension(
            routes={"/onda/v1/extra": extra},
            setup=lambda srv: setattr(srv, "propio", srv.cfg.port),
        ))
        self.assertEqual(self.app.propio, 0)
        with self.assertLogs("onda-home", level="INFO") as logs:
            self.assertEqual(self.call("POST", "/onda/v1/extra", {"a": 1})[:2], (200, {"extra": True}))
        self.assertEqual(seen, [(True, {"a": 1})])
        self.assertIn("extra ip=127.0.0.1 user=alice", logs.output[0])
        self.assertEqual(self.call("GET", "/onda/v1/extra")[:2], (405, {"error": "metodo_no_permitido"}))
        self.assertEqual(self.call("POST", "/onda/v1/otra", {})[:2], (404, {"error": "no_encontrado"}))
        self.assertEqual(self.now("alice", XC_USERS["alice"])[0], 200)
        self.assertEqual(self.call("GET", s.PATH_HEALTH)[:2], (200, {"status": "ok", "hogar": 1, "version": "dev"}))

    def test_una_extension_no_acepta_rutas_que_no_se_alcanzarian(self) -> None:
        for path in ("/otra", s.PATH_TIMESHIFT + "x", s.PATH_RECORDING + "x", s.PATH_NOW, s.PATH_REMOTE_TV):
            with self.subTest(path=path), self.assertRaises(ValueError):
                s.Extension(routes={path: lambda *a: None})

    def test_una_extension_ajusta_las_medidas_de_los_origenes(self) -> None:
        self.start_app(self.cfg, s.Extension(measured=lambda stats: {} if stats.get("source_fps") == 30 else stats))
        found = {x["id"]: (x["resolution"], x["fps"]) for x in self.sources("alice", XC_USERS["alice"])[1]["sources"]}
        self.assertEqual((found[15], found[10]), ((None, None), ("1920x1080", 50.0)))

    def test_cors_para_la_app_web_de_la_tele(self) -> None:
        # Corre en file://: necesita leer las respuestas (también los errores) y mandar JSON.
        self.assertEqual(self.now("alice", "otra")[2]["Access-Control-Allow-Origin"], "*")
        req = urllib.request.Request(self.base + s.PATH_NOW, method="OPTIONS")
        with urllib.request.urlopen(req, timeout=5) as r:
            self.assertEqual(r.status, 204)
            self.assertEqual(r.headers["Access-Control-Allow-Origin"], "*")
            self.assertEqual(r.headers["Access-Control-Allow-Methods"], "GET, POST, DELETE")
            self.assertEqual(r.headers["Access-Control-Allow-Headers"], "Content-Type")
        self.assertEqual(len(self.fake.requests), 1)  # el preflight no valida nada

    def test_rutas_y_metodos_desconocidos(self) -> None:
        self.assertEqual(self.call("GET", "/otra")[0], 404)
        self.assertEqual(self.call("GET", s.PATH_NOW)[0], 405)
        self.assertEqual(self.call("POST", s.PATH_HEALTH, {})[0], 405)
        self.assertEqual(self.call("GET", s.PATH_SOURCE)[0], 405)


if __name__ == "__main__":
    unittest.main(verbosity=2)
