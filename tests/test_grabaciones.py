"""Selftest de las grabaciones contra el Dispatcharr falso de test_server con su DVR (0.33) y un ffmpeg falso.

python tests/test_grabaciones.py
"""
import copy
import dataclasses
import json
import os
import pathlib
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
from onda.comun import acceso  # noqa: E402
from onda.comun import dispatcharr  # noqa: E402
from onda.video import grabaciones as g  # noqa: E402
import server as s  # noqa: E402
import test_pistas as tp  # noqa: E402
import test_server as ts  # noqa: E402

PASSWORD = ts.XC_USERS["alice"]
BOB = ts.XC_USERS["bob"]  # admin de Dispatcharr
NOW = datetime.now(timezone.utc).replace(microsecond=0)


def at(minutes: float) -> str:
    return g.iso(NOW + timedelta(minutes=minutes))


# Como las devuelve /api/channels/recordings/ de 0.33: start/end con los márgenes, las del programa en program.
RECS = {
    10: {"id": 10, "channel": 1, "start_time": at(-35), "end_time": at(60), "custom_properties": {
        "status": "recording", "_hls_dir": "/data/recordings/TV_Shows/Concierto/.dvr_10_hls",
        "program": {"title": "Concierto", "start_time": at(-30), "end_time": at(30)}}},
    11: {"id": 11, "channel": 2, "start_time": at(55), "end_time": at(150), "custom_properties": {
        "program": {"title": "Noche", "start_time": at(60), "end_time": at(120)}}},
    12: {"id": 12, "channel": 2, "start_time": at(25), "end_time": at(90), "custom_properties": {
        "status": "scheduled", "program": {"title": "Tarde", "start_time": at(30), "end_time": at(60)}}},
    13: {"id": 13, "channel": 1, "start_time": at(-300), "end_time": at(-200), "custom_properties": {
        "status": "completed", "remux_success": True, "bytes_written": 1000,
        "program": {"title": "Peli", "start_time": at(-295), "end_time": at(-230)}}},
    14: {"id": 14, "channel": 1, "start_time": at(-100), "end_time": at(-50), "custom_properties": {
        "status": "stopped", "remux_success": True, "program": {"title": "Parada", "start_time": at(-95), "end_time": at(-80)}}},
    15: {"id": 15, "channel": 1, "start_time": at(-600), "end_time": at(-500), "custom_properties": {"status": "interrupted"}},
    # Sin estado y ya pasada: nunca llegó a grabar.
    16: {"id": 16, "channel": 2, "start_time": at(-700), "end_time": at(-650), "custom_properties": {}},
    # Grabando pero aún sin trozos.
    17: {"id": 17, "channel": 2, "start_time": at(-1), "end_time": at(60), "custom_properties": {
        "status": "recording", "_hls_dir": "/data/recordings/x/.dvr_17_hls", "program": {"title": "Recién", "start_time": at(4), "end_time": at(30)}}},
}
SUMMARY = [{"id": 1, "name": "La 1"}, {"id": 2, "name": "La 2"}]
LIVE = {"alice": [{"stream_id": 1, "name": "La 1"}, {"stream_id": 2, "name": "La 2"}], "bob": [{"stream_id": 1, "name": "La 1"}]}
SEGMENT = b"G" * 188 * 3

# Remux falso: comprueba la cabecera con la clave, escribe 5 trozos y la lista con ENDLIST. La grabación 99 falla.
FAKE_FFMPEG = r'''#!{python}
import sys
args = sys.argv[1:]
with open({calls!r}, "a") as f:
    f.write("\t".join(args) + "\n")
src = args[args.index("-i") + 1]
if "/99/" in src:
    sys.exit(1)
seg, out = args[args.index("-hls_segment_filename") + 1], args[-1]
lines = ["#EXTM3U", "#EXT-X-PLAYLIST-TYPE:EVENT"]
for i in range(5):
    open(seg % i, "wb").write(b"T" * 1000)
    lines += ["#EXTINF:4.000000,", f"{{i}}.ts"]
open(out, "w").write("\n".join(lines + ["#EXT-X-ENDLIST", ""]))
'''


class FakeDvr(ts.FakeDispatcharr):
    """El DVR de 0.33 encima del Dispatcharr falso: las grabaciones viven en server.recs."""

    def _rec_path(self) -> list[str] | None:
        parts = urllib.parse.urlsplit(self.path).path.strip("/").split("/")
        return parts[3:] if parts[:3] == ["api", "channels", "recordings"] else None

    def do_GET(self) -> None:
        url = urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(url.query))
        if url.path == "/player_api.php" and q.get("action") == "get_live_streams":
            ok = ts.XC_USERS.get(q.get("username")) == q.get("password")
            return self._send(200 if ok else 401, json.dumps(LIVE.get(q["username"], []) if ok else {}).encode(), "application/json")
        if url.path == "/api/channels/channels/summary/":
            return self._admin_ok() and self._send(200, json.dumps(SUMMARY).encode(), "application/json")
        rest = self._rec_path()
        if rest is None:
            return super().do_GET()
        if not self._admin_ok():
            return
        recs = self.server.recs
        if rest == []:
            return self._send(200, json.dumps(list(recs.values())).encode(), "application/json")
        rec = recs.get(int(rest[0])) if rest[0].isdigit() else None
        if rec is None:
            return self._send(404, b'{"detail": "No Recording matches the given query."}', "application/json")
        if rest[1:] == []:
            return self._send(200, json.dumps(rec).encode(), "application/json")
        if rest[1:2] == ["hls"]:
            cp = rec["custom_properties"]
            if not cp.get("_hls_dir"):  # como 0.33: sin HLS, la lista redirige al .mkv y un trozo es 404
                if rest[2].endswith(".m3u8") and cp.get("remux_success"):
                    self.send_response(302)
                    self.send_header("Location", f"/api/channels/recordings/{rec['id']}/file/")
                    self.send_header("Content-Length", "0")
                    return self.end_headers()
                return self._send(404, b"{}", "application/json")
            if rest[2] == "index.m3u8":
                port = self.server.server_address[1]
                n = self.server.segments.get(rec["id"], 2)
                body = "#EXTM3U\n#EXT-X-PLAYLIST-TYPE:EVENT\n" + "".join(
                    f"#EXTINF:4.000000,\nhttp://127.0.0.1:{port}/api/channels/recordings/{rec['id']}/hls/seg_{i:05d}.ts\n" for i in range(n))
                return self._send(200, body.encode(), "application/x-mpegURL")
            if rest[2] == "seg_00001.ts":
                return self._send(200, self.server.segment, "video/mp2t")
        self._send(404, b"{}", "application/json")

    def do_POST(self) -> None:
        rest = self._rec_path()
        if rest and rest[1:] == ["stop"] and self._admin_ok():
            rec = self.server.recs.get(int(rest[0]))
            if rec is None:
                return self._send(404, b'{"detail": "No Recording matches the given query."}', "application/json")
            cp = rec["custom_properties"]
            if cp.get("status") in ("completed", "stopped", "interrupted", "failed"):
                return self._send(409, b'{"success": false}', "application/json")
            cp["status"] = "stopped"
            self.server.rec_stopped.append(rec["id"])
            return self._send(200, b'{"success": true}', "application/json")
        if rest != []:
            return super().do_POST()
        if self._admin_ok():
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            self.server.created.append(body)
            if body["channel"] == 2 and self.server.reject_create:
                return self._send(400, b'{"non_field_errors": ["End time must be in the future."]}', "application/json")
            if self.server.add_lost:
                self.server.recs[self.server.add_lost["id"]], self.server.add_lost = self.server.add_lost, None
            rid = max(self.server.recs, default=0) + 1
            rec = {"id": rid, **body}
            self.server.recs[rid] = rec
            if self.server.lose_answer:  # creada, pero la respuesta no llega
                if self.server.rename_lost:
                    rec["custom_properties"]["program"]["title"] = self.server.rename_lost
                return self._send(502, b"", "text/plain")
            self._send(201, json.dumps(rec).encode(), "application/json")

    def do_DELETE(self) -> None:
        rest = self._rec_path()
        if not (rest and rest[0].isdigit() and self._admin_ok()):
            return
        if self.server.recs.pop(int(rest[0]), None) is None:
            return self._send(404, b'{"detail": "No Recording matches the given query."}', "application/json")
        self.server.deleted.append(int(rest[0]))
        self.send_response(204)
        self.end_headers()


class GrabacionesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeDvr)
        self.fake.mode, self.fake.requests, self.fake.stopped = "ok", [], []
        self.fake.fail_stop, self.fake.paginated, self.fake.changed, self.fake.fail_change = set(), False, [], set()
        self.fake.recs, self.fake.created, self.fake.deleted = copy.deepcopy(RECS), [], []
        self.fake.segments, self.fake.reject_create, self.fake.rec_stopped = {17: 0}, False, []
        self.fake.segment = SEGMENT
        self.fake.lose_answer, self.fake.rename_lost, self.fake.add_lost = False, None, None
        ts.serve(self.fake)
        self.tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self.tmp.name)
        self.calls = root / "calls"
        ffmpeg = root / "ffmpeg"
        ffmpeg.write_text(FAKE_FFMPEG.format(python=sys.executable, calls=str(self.calls)))
        ffmpeg.chmod(0o755)
        self.cache = root / "grabaciones"
        self.cfg = s.Config(
            dispatcharr_url=f"http://127.0.0.1:{self.fake.server_address[1]}", port=0, fail_delay=0.0,
            api_key=ts.ADMIN_KEY, timeshift_dir=str(root / "ts"), ffmpeg=str(ffmpeg), timeshift_wait=2.0, grabaciones_dir=str(self.cache),
            organizer_dir=str(root / "estado"),
        )
        (root / "estado").mkdir()
        self.start_app(self.cfg)

    def start_app(self, cfg: s.Config) -> None:
        if hasattr(self, "app"):
            self.app.shutdown()
            self.app.server_close()
        self.app = s.make_server(cfg, host="127.0.0.1")
        # Lo conservado va en un ajuste de Dispatcharr que este doble no tiene.
        self.kept = set()
        self.app.rules.kept = lambda: self.kept
        self.app.rules.conserve = lambda rid: rid in self.fake.recs and (self.kept.add(rid) or True)
        ts.serve(self.app)
        self.base = f"http://127.0.0.1:{self.app.server_address[1]}"

    def tearDown(self) -> None:
        for srv in (self.app, self.fake):
            srv.shutdown()
            srv.server_close()
        self.tmp.cleanup()

    def call(self, method: str, path: str, body: object = None):
        raw = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=raw, method=method)
        opener = urllib.request.build_opener(dispatcharr.NoRedirect)
        try:
            with opener.open(req, timeout=5) as r:
                status, hdrs, data = r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            status, hdrs, data = e.code, e.headers, e.read()
            e.close()
        try:
            data = json.loads(data)
        except ValueError:
            pass
        return status, data, hdrs

    def post(self, path: str, user: str = "alice", password: str = PASSWORD, **extra: object):
        return self.call("POST", path, {"username": user, "password": password, "device": "Pixel 8", **extra})

    def play(self, rid: int, user: str = "alice", password: str = PASSWORD):
        return self.call("GET", f"{s.PATH_RECORDING}{user}/{urllib.parse.quote(password, safe='')}/{rid}.m3u8")

    # --- listado ---

    def test_listado_con_el_estado_del_contrato_y_su_orden(self) -> None:
        status, body, hdrs = self.post(s.PATH_RECORDINGS)
        self.assertEqual(status, 200)
        self.assertEqual(hdrs["Access-Control-Allow-Origin"], "*")
        got = [(r["id"], r["status"], r["playable"]) for r in body["recordings"]]
        self.assertEqual(got, [
            (10, "recording", True), (17, "recording", False),  # grabando primero; la 17 aún sin trozos
            (12, "scheduled", False), (11, "scheduled", False),  # programadas, la más próxima primero
            (14, "completed", True), (13, "completed", True),  # el resto, de la más nueva a la más vieja
            (15, "failed", False), (16, "failed", False),
        ])
        concierto = body["recordings"][0]
        self.assertEqual(concierto, {"id": 10, "channel": 1, "channel_name": "La 1", "title": "Concierto",
                                   "start": at(-30), "end": at(30), "status": "recording", "playable": True, "temp": False,
                                   "canDelete": False})

    def test_estados_de_dispatcharr(self) -> None:
        def st(cp: dict, end: float = -10) -> tuple[str, bool]:
            return g.status_of({"end_time": at(end), "custom_properties": cp}, NOW)
        self.assertEqual(st({"status": "stopped", "remux_success": True}), ("completed", True))
        # Parada y aún sin remux, o con el remux fallido: Dispatcharr conserva el HLS y se ve.
        self.assertEqual(st({"status": "stopped", "_hls_dir": "/d"}), ("completed", True))
        self.assertEqual(st({"status": "completed", "remux_success": False, "_hls_dir": "/d"}), ("completed", True))
        self.assertEqual(st({"status": "stopped"}), ("failed", False))  # parada antes de empezar
        self.assertEqual(st({"status": "interrupted", "remux_success": True}), ("failed", True))
        self.assertEqual(st({"status": "scheduled"}, end=10), ("scheduled", False))
        self.assertEqual(st({}, end=-1), ("failed", False))

    def test_listado_sin_clave_mala_contrasena_y_dispatcharr_caido(self) -> None:
        self.assertEqual(self.post(s.PATH_RECORDINGS, password="mala")[:2], (401, {"error": "credenciales_invalidas"}))
        self.fake.mode = "admin_error"
        self.assertEqual(self.post(s.PATH_RECORDINGS)[:2], (502, {"error": "dispatcharr_no_disponible"}))
        self.start_app(dataclasses.replace(self.cfg, api_key=""))
        self.assertEqual(self.post(s.PATH_RECORDINGS)[:2], (503, {"error": "no_configurado"}))
        self.assertEqual(self.call("POST", s.PATH_RECORDINGS, {"username": "alice"})[0], 400)

    def test_listado_tiene_su_limite(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, recordings_max=2))
        self.assertEqual([self.post(s.PATH_RECORDINGS)[0] for _ in range(3)], [200, 200, 429])

    # --- programar ---

    def rec(self, **kw: object):
        body = {"channel": 2, "start": at(90), "end": at(150), "title": "Final"}
        return self.post(s.PATH_RECORD, **{**body, **kw})

    def test_programar_crea_con_las_horas_del_programa(self) -> None:
        status, body, _ = self.rec(title="  Final\n de Copa ")
        self.assertEqual(status, 201)
        self.assertEqual(body["recording"], {"id": 18, "channel": 2, "channel_name": "La 2", "title": "Final de Copa",
                                             "start": at(90), "end": at(150), "status": "scheduled", "playable": False, "temp": False,
                                             "canDelete": True})
        # Sin márgenes: los pone Dispatcharr al ver `program`.
        self.assertEqual(self.fake.created, [{"channel": 2, "start_time": at(90), "end_time": at(150), "custom_properties": {
            "program": {"title": "Final de Copa", "start_time": at(90), "end_time": at(150)}}}])

    def test_la_de_un_aviso_va_marcada_como_temporal(self) -> None:
        status, body, _ = self.rec(temp=True)
        self.assertEqual((status, body["recording"]["temp"]), (201, True))
        self.assertIs(self.fake.created[0]["custom_properties"]["onda_temp"], True)
        self.assertEqual(self.rec(channel=1, start=at(200), end=at(260), temp="si")[0], 201)  # solo un true de verdad
        self.assertNotIn("onda_temp", self.fake.created[1]["custom_properties"])

    def test_grabar_a_mano_la_de_un_aviso_la_conserva(self) -> None:
        self.assertEqual(self.rec(temp=True)[0], 201)
        status, body, _ = self.rec(temp=True)  # otro aviso: sigue temporal
        self.assertEqual((status, body["recording"]["temp"], self.kept), (200, True, set()))
        status, body, _ = self.rec()  # un «Grabar»: se queda
        self.assertEqual((status, body["recording"]["temp"], self.kept), (200, False, {18}))

    def test_conservar_quita_la_marca_de_temporal_en_cualquier_estado(self) -> None:
        self.fake.recs[13]["custom_properties"]["onda_temp"] = True  # la 13, ya terminada
        temp = lambda: next(r for r in self.post(s.PATH_RECORDINGS)[1]["recordings"] if r["id"] == 13)["temp"]
        self.assertTrue(temp())
        self.assertEqual(self.post(s.PATH_RECORD_KEEP, id=13)[:2], (200, {"kept": True}))
        self.assertEqual((self.kept, temp()), ({13}, False))
        self.assertEqual(self.post(s.PATH_RECORD_KEEP, id=99)[:2], (404, {"error": "no_existe"}))
        self.assertEqual(self.post(s.PATH_RECORD_KEEP, id="13")[0], 400)

    def test_no_se_borra_la_que_se_esta_viendo(self) -> None:
        self.assertFalse(self.app.recordings.watching(13))
        self.assertEqual(self.call("GET", self.play(13)[2]["Location"])[0], 200)
        self.assertTrue(self.app.recordings.watching(13))
        self.assertFalse(self.app.recordings.watching(10))
        self.assertFalse(self.app.recordings.watching(13, within=0))

    def test_programar_dos_veces_lo_mismo_no_duplica(self) -> None:
        self.assertEqual(self.rec()[0], 201)
        status, body, _ = self.rec(start=g.iso(NOW + timedelta(minutes=90)).replace("Z", "+00:00"), title="Otro título")
        self.assertEqual((status, body["recording"]["id"]), (200, 18))
        status, body, _ = self.post(s.PATH_RECORD, channel=1, start=at(-30), end=at(30), title="Concierto")  # la que ya graba
        self.assertEqual((status, body["recording"]["id"], body["recording"]["status"]), (200, 10, "recording"))
        self.assertEqual(len(self.fake.created), 1)

    def test_programa_en_curso_vale(self) -> None:
        self.assertEqual(self.rec(start=at(-20), end=at(5))[0], 201)

    def test_programar_invalido_es_400(self) -> None:
        casos = [
            {"end": at(90)}, {"end": at(80)},  # fin no posterior al inicio
            {"start": at(-60), "end": at(-1)},  # ya acabó
            {"end": g.iso(NOW + timedelta(minutes=90, hours=6, seconds=1))},  # más de 6 h
            {"channel": 999}, {"channel": "2"}, {"channel": None},
            {"title": ""}, {"title": "   "}, {"title": "x" * 201}, {"title": 5},
            {"start": "2026-11-08T20:00:00"}, {"start": "mañana"},  # sin zona no se sabe qué hora es
        ]
        for caso in casos:
            with self.subTest(caso=caso):
                self.assertEqual(self.rec(**caso)[:2], (400, {"error": "peticion_invalida"}))
        self.assertEqual(self.rec(channel=2, title="x" * 200)[0], 201)
        self.assertEqual(len(self.fake.created), 1)

    def test_un_canal_que_el_usuario_no_tiene_es_400(self) -> None:
        self.assertEqual(self.post(s.PATH_RECORD, user="bob", password=ts.XC_USERS["bob"], channel=2, start=at(90), end=at(150), title="x")[0], 400)
        self.assertEqual(self.fake.created, [])

    def test_si_dispatcharr_la_rechaza_es_400(self) -> None:
        self.fake.reject_create = True
        self.assertEqual(self.rec()[:2], (400, {"error": "peticion_invalida"}))

    def test_programar_con_contrasena_mala_es_401_y_cuenta_en_el_limite_de_contrasenas(self) -> None:
        for _ in range(5):
            self.assertEqual(self.post(s.PATH_RECORD, password="mala", channel=2, start=at(90), end=at(150), title="x")[0], 401)
        self.assertEqual(self.post(s.PATH_RECORDINGS)[0], 429)
        self.assertEqual(self.fake.created, [])

    # --- borrar ---

    def test_borrar(self) -> None:
        with self.assertLogs("onda-home", level="INFO") as logs:
            self.assertEqual(self.post(s.PATH_RECORD_DELETE, user="bob", password=BOB, id=10)[:2], (200, {"deleted": True}))
        self.assertIn("record_delete ip=", "\n".join(logs.output))
        self.assertNotIn(BOB, "\n".join(logs.output))
        self.assertEqual(self.fake.deleted, [10])
        self.assertEqual(self.post(s.PATH_RECORD_DELETE, user="bob", password=BOB, id=10)[:2], (404, {"error": "no_existe"}))
        for rid in (None, "10", 0, True):
            self.assertEqual(self.post(s.PATH_RECORD_DELETE, id=rid)[0], 400)

    def test_borra_quien_la_programo_o_un_admin(self) -> None:
        self.assertEqual(self.rec()[0], 201)  # la 18, de alice
        bob = self.post(s.PATH_RECORD, user="bob", password=BOB, channel=1, start=at(200), end=at(260), title="De bob")[1]["recording"]
        self.assertEqual(bob["canDelete"], True)
        can = lambda user, password: {r["id"]: r["canDelete"] for r in self.post(s.PATH_RECORDINGS, user=user, password=password)[1]["recordings"]}
        self.assertEqual({k for k, v in can("alice", PASSWORD).items() if v}, {18})  # las de antes, sin creador: solo admins
        self.assertTrue(all(can("bob", BOB).values()))
        # Una de otro que ya existía: «Grabar» la devuelve, pero no es suya.
        self.assertIs(self.post(s.PATH_RECORD, channel=1, start=at(200), end=at(260), title="x")[1]["recording"]["canDelete"], False)
        for rid in (13, bob["id"]):
            self.assertEqual(self.post(s.PATH_RECORD_DELETE, id=rid)[:2], (403, {"error": "sin_permiso"}))
        self.assertEqual(self.fake.deleted, [])
        self.assertEqual(self.post(s.PATH_RECORD_STOP, id=10)[0], 200)  # parar, cualquiera
        self.start_app(self.cfg)  # sobrevive a un reinicio
        self.assertEqual(self.post(s.PATH_RECORD_DELETE, id=18)[:2], (200, {"deleted": True}))
        self.assertEqual(self.post(s.PATH_RECORD_DELETE, user="bob", password=BOB, id=13)[0], 200)
        self.assertEqual(self.fake.deleted, [18, 13])

    def test_se_olvida_el_creador_de_las_que_ya_no_existen(self) -> None:
        self.assertEqual(self.rec()[0], 201)
        self.assertEqual(self.rec(channel=1, start=at(200), end=at(260))[0], 201)
        del self.fake.recs[18]  # borrada desde Dispatcharr
        self.assertEqual(self.rec(channel=1, start=at(300), end=at(360))[0], 201)
        saved = json.loads((pathlib.Path(self.cfg.organizer_dir) / "grabaciones.json").read_text())
        self.assertEqual(saved, {"19": "alice", "20": "alice"})

    def test_sin_saber_quien_es_admin_la_lista_sigue(self) -> None:
        self.assertEqual(self.rec()[0], 201)
        real = acceso.users
        acceso.users = lambda cfg, names: (_ for _ in ()).throw(dispatcharr.UpstreamError("caído"))
        try:
            with self.assertLogs("onda-home", "WARNING"):
                status, body, _ = self.post(s.PATH_RECORDINGS)
        finally:
            acceso.users = real
        self.assertEqual((status, {r["id"] for r in body["recordings"] if r["canDelete"]}), (200, {18}))

    def test_una_lista_vacia_no_borra_los_creadores(self) -> None:
        self.assertEqual(self.rec()[0], 201)
        saved = self.fake.recs
        self.fake.recs = {}
        self.assertEqual(self.rec(channel=1, start=at(200), end=at(260))[0], 201)
        self.fake.recs = {**saved, **self.fake.recs}
        self.assertEqual(self.app.creators.of(18), "alice")

    def test_creada_con_la_respuesta_perdida_es_de_quien_la_programo(self) -> None:
        self.fake.lose_answer = True
        status, body, _ = self.rec()
        self.assertEqual((status, body["recording"]["canDelete"]), (201, True))
        self.assertEqual(self.app.creators.of(body["recording"]["id"]), "alice")
        self.assertEqual(len(self.fake.created), 1)
        self.fake.rename_lost = "Otra cosa"  # la que aparece a esa hora no es la suya
        self.assertEqual(self.rec(channel=1, start=at(200), end=at(260))[0], 502)
        self.assertIsNone(self.app.creators.of(max(self.fake.recs)))
        self.fake.rename_lost = None  # las dos a la vez, la ajena primero
        ajena = {**copy.deepcopy(self.fake.recs[max(self.fake.recs)]), "id": 30, "start_time": at(300), "end_time": at(360)}
        ajena["custom_properties"]["program"] |= {"start_time": at(300), "end_time": at(360)}
        self.fake.add_lost = ajena
        status, body, _ = self.rec(channel=1, start=at(300), end=at(360))
        self.assertEqual((status, self.app.creators.of(body["recording"]["id"]), self.app.creators.of(30)), (201, "alice", None))

    def test_borrar_una_que_ya_no_esta_olvida_su_creador_y_su_troceo(self) -> None:
        rid = self.rec()[1]["recording"]["id"]
        del self.fake.recs[rid]  # la borró la limpieza, o se perdió la respuesta de un borrado anterior
        (self.cache / str(rid)).mkdir(parents=True)
        self.assertEqual(self.post(s.PATH_RECORD_DELETE, id=rid)[0], 404)
        self.assertIsNone(self.app.creators.of(rid))
        self.assertFalse((self.cache / str(rid)).exists())

    def test_un_listado_vacio_no_tira_lo_troceado(self) -> None:
        (self.cache / "13").mkdir(parents=True)
        self.fake.recs = {}
        self.assertEqual(self.post(s.PATH_RECORDINGS)[1], {"recordings": []})
        self.assertTrue((self.cache / "13").exists())

    def test_tope_de_programadas_por_usuario(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, record_pending_max=2))
        self.assertEqual(self.rec()[0], 201)
        self.assertEqual(self.rec(channel=1, start=at(200), end=at(260))[0], 201)
        self.assertEqual(self.rec()[0], 200)  # repetir una no cuenta
        self.assertEqual(self.rec(start=at(300), end=at(360))[:2], (409, {"error": "demasiadas_programadas", "max": 2}))
        # Las de otro usuario y las que ya empezaron no cuentan.
        self.assertEqual(self.post(s.PATH_RECORD, user="bob", password=BOB, channel=1, start=at(400), end=at(460), title="x")[0], 201)
        self.assertEqual(self.rec(start=at(-5), end=at(30))[0], 409)  # «empieza ya» también es una más
        self.fake.recs[18]["custom_properties"]["status"] = "recording"
        self.assertEqual(self.rec(start=at(300), end=at(360))[0], 201)

    def test_no_mas_de_7_dias_por_delante(self) -> None:
        lejos = NOW + timedelta(days=7, minutes=1)
        self.assertEqual(self.rec(start=g.iso(lejos), end=g.iso(lejos + timedelta(hours=1)))[:2],
                         (400, {"error": "demasiado_lejos", "max_days": 7}))
        cerca = NOW + timedelta(days=6, hours=23)
        self.assertEqual(self.rec(start=g.iso(cerca), end=g.iso(cerca + timedelta(hours=1)))[0], 201)
        self.assertEqual(self.fake.created[0]["start_time"], g.iso(cerca))

    # --- parar ---

    def test_parar_una_en_curso_conserva_lo_grabado(self) -> None:
        with self.assertLogs("onda-home", level="INFO") as logs:
            self.assertEqual(self.post(s.PATH_RECORD_STOP, id=10)[:2], (200, {"stopped": True}))
        self.assertIn("record_stop ip=", "\n".join(logs.output))
        self.assertEqual(self.fake.rec_stopped, [10])
        self.assertEqual(self.fake.deleted, [])
        self.assertEqual(self.post(s.PATH_RECORD_STOP, id=10)[:2], (409, {"error": "no_esta_grabando"}))

    def test_parar_una_programada_o_inexistente(self) -> None:
        self.assertEqual(self.post(s.PATH_RECORD_STOP, id=12)[:2], (409, {"error": "no_esta_grabando"}))
        self.assertEqual(self.post(s.PATH_RECORD_STOP, id=99)[:2], (404, {"error": "no_existe"}))
        self.assertEqual(self.post(s.PATH_RECORD_STOP, id="10")[0], 400)
        self.assertEqual(self.fake.rec_stopped, [])

    # --- reproducir ---

    def test_reproducir_una_en_curso_reenvia_el_hls_de_dispatcharr(self) -> None:
        status, body, hdrs = self.play(10)
        self.assertEqual(status, 302)
        loc = hdrs["Location"]
        self.assertRegex(loc, r"^/onda/v1/recording/s/[0-9a-f]{32}/index\.m3u8$")
        self.assertEqual(body, {"location": loc})
        status, lista, hdrs = self.call("GET", loc)
        self.assertEqual((status, hdrs["Content-Type"]), (200, "application/vnd.apple.mpegurl"))
        self.assertEqual(lista.decode(), "#EXTM3U\n#EXT-X-PLAYLIST-TYPE:EVENT\n#EXTINF:4.000000,\nseg_00000.ts\n#EXTINF:4.000000,\nseg_00001.ts\n")
        seg = loc.rsplit("/", 1)[0]
        self.assertEqual(self.call("GET", f"{seg}/seg_00001.ts")[:2], (200, SEGMENT))
        self.assertEqual(self.call("GET", f"{seg}/seg_00004.ts")[0], 404)
        self.assertEqual(self.call("GET", f"{seg}/../index.m3u8")[0], 404)
        # Dígitos que no son ASCII: ni casan con el trozo ni rompen la petición a Dispatcharr.
        self.assertEqual(self.call("GET", f"{seg}/{urllib.parse.quote('seg_٠٠٠٠١.ts')}")[0], 404)
        self.assertFalse(self.calls.exists())  # en curso no se trocea nada

    def test_con_audios_una_en_curso_da_cada_audio_aparte(self) -> None:
        path = f"{s.PATH_RECORDING}alice/{urllib.parse.quote(PASSWORD, safe='')}/10.m3u8?audios=1"
        plain = self.call("GET", self.call("GET", path)[2]["Location"])[1]
        self.assertEqual(plain, self.call("GET", self.play(10)[2]["Location"])[1])  # con un audio, la de siempre
        self.fake.segment = two = tp.segment(tp.audio(0, "spa"), tp.audio(1, "eng"))
        loc = self.call("GET", path)[2]["Location"]
        self.assertRegex(loc, r"/index\.m3u8\?audios=1$")
        self.assertIn(b'URI="index.m3u8?audio=1"', self.call("GET", loc)[1])
        base = loc.rsplit("/", 1)[0]
        self.assertIn(b"\nseg_00001.ts?audio=1\n", self.call("GET", f"{base}/index.m3u8?audio=1")[1])
        self.assertEqual(self.call("GET", f"{base}/seg_00001.ts?audio=1")[:2], (200, tp.pistas.only(two, 1)))
        self.assertEqual(self.call("GET", f"{base}/seg_00004.ts?audio=1")[0], 404)

    def test_con_audios_una_terminada_los_saca_de_su_troceo(self) -> None:
        loc = self.play(13)[2]["Location"]
        self.assertEqual(self.call("GET", loc)[0], 200)
        two = tp.segment(tp.audio(0, "spa"), tp.audio(1, "eng"))
        (self.cache / "13" / "4.ts").write_bytes(two)
        self.assertIn(b'URI="index.m3u8?audio=1"', self.call("GET", f"{loc}?audios=1")[1])
        self.assertEqual(self.call("GET", f"{loc.rsplit('/', 1)[0]}/4.ts?audio=1")[:2], (200, tp.pistas.only(two, 1)))

    def test_reproducir_una_terminada_la_trocea_en_hls_vod(self) -> None:
        status, _, hdrs = self.play(13)
        self.assertEqual(status, 302)
        status, lista, _ = self.call("GET", hdrs["Location"])
        self.assertEqual(status, 200)
        self.assertIn(b"#EXT-X-PLAYLIST-TYPE:VOD", lista)
        self.assertTrue(lista.endswith(b"#EXT-X-ENDLIST\n"))
        seg = hdrs["Location"].rsplit("/", 1)[0]
        self.assertEqual(self.call("GET", f"{seg}/4.ts")[:2], (200, b"T" * 1000))
        self.assertEqual(self.call("GET", f"{seg}/5.ts")[0], 404)
        args = self.calls.read_bytes().decode().strip().split("\t")
        self.assertEqual(args[args.index("-i") + 1], f"{self.cfg.dispatcharr_url}/api/channels/recordings/13/file/")
        self.assertEqual(args[args.index("-headers") + 1], f"X-API-Key: {ts.ADMIN_KEY}\r\n")
        # Otra vez: ya está troceada, no se repite.
        self.assertEqual(self.call("GET", self.play(13)[2]["Location"])[0], 200)
        self.assertEqual(self.calls.read_bytes().count(b"-hls_segment_filename"), 1)

    def test_lo_que_no_se_puede_ver_es_404(self) -> None:
        for rid in (11, 15, 16, 17, 404):  # programada, fallida, nunca grabó, grabando sin trozos, no existe
            with self.subTest(rid=rid):
                self.assertEqual(self.play(rid)[:2], (404, {"error": "no_existe"}))
        self.assertEqual(self.call("GET", "/onda/v1/recording/s/" + "a" * 32 + "/index.m3u8")[:2], (404, {"error": "no_encontrado"}))

    def test_reproducir_con_credenciales_malas_o_url_rara(self) -> None:
        self.assertEqual(self.play(10, password="mala")[:2], (401, {"error": "credenciales_invalidas"}))
        for path in ("alice/x/10.ts", "alice/10.m3u8", "../x/x/10.m3u8", "alice/x/diez.m3u8"):
            with self.subTest(path=path):
                self.assertIn(self.call("GET", s.PATH_RECORDING + path)[0], (400, 404))
        self.assertEqual(self.call("GET", s.PATH_RECORDING + "a%2Fb/x/10.m3u8")[0], 400)
        self.start_app(dataclasses.replace(self.cfg, api_key=""))
        self.assertEqual(self.play(10)[:2], (503, {"error": "no_configurado"}))

    def test_borrar_quita_su_troceo_y_sus_tokens(self) -> None:
        loc = self.play(13)[2]["Location"]
        self.assertEqual(self.call("GET", loc)[0], 200)
        self.assertTrue((self.cache / "13").is_dir())
        self.assertEqual(self.post(s.PATH_RECORD_DELETE, user="bob", password=BOB, id=13)[0], 200)
        self.assertFalse((self.cache / "13").exists())
        self.assertEqual(self.call("GET", loc)[0], 404)

    def test_el_listado_quita_el_troceo_de_las_que_ya_no_existen(self) -> None:
        self.assertEqual(self.call("GET", self.play(13)[2]["Location"])[0], 200)
        del self.fake.recs[13]  # borrada desde Dispatcharr o por la limpieza
        self.post(s.PATH_RECORDINGS)
        self.assertFalse((self.cache / "13").exists())

    def test_sin_sitio_en_la_cache(self) -> None:
        self.start_app(dataclasses.replace(self.cfg, grabaciones_max_bytes=500))
        self.assertEqual(self.play(13)[:2], (503, {"error": "sin_sitio"}))  # 1000 bytes estimados

    def test_la_cache_vacia_lo_menos_usado(self) -> None:
        cache = g.Cache(dataclasses.replace(self.cfg, grabaciones_max_bytes=8000), clock=iter(range(1000)).__next__)
        self.addCleanup(cache.close_all)
        for rid in (13, 14):
            cache.prepare(rid)
            self.assertIsNotNone(cache.playlist(rid, 2))
        cache.segment(13, "0.ts")  # la 13 se ha usado después que la 14
        cache.prepare(99, estimate=2000)  # dos de ~5 KB y 2 KB más no caben: fuera la 14
        self.assertEqual(sorted(os.listdir(self.cache)), ["13", "99"])
        self.assertIsNone(cache.playlist(99, 2))  # ffmpeg falla: no llega lista
        with self.assertRaises(g.Full):
            cache.prepare(100, estimate=10_000)

    def test_un_troceo_fallido_no_se_relanza_en_cada_refresco(self) -> None:
        now = [0.0]
        cache = g.Cache(self.cfg, clock=lambda: now[0])
        self.addCleanup(cache.close_all)
        with self.assertLogs("onda-home", level="WARNING") as logs:
            for _ in range(3):
                self.assertIsNone(cache.playlist(99, 2))
        self.assertIn("grabacion troceo id=99 codigo=1", "\n".join(logs.output))
        self.assertEqual(self.calls.read_bytes().count(b"-hls_segment_filename"), 1)
        now[0] = g.RETRY_AFTER + 1
        self.assertIsNone(cache.playlist(99, 2))
        self.assertEqual(self.calls.read_bytes().count(b"-hls_segment_filename"), 2)

    def test_vod_solo_con_endlist(self) -> None:
        self.assertEqual(g.vod(b"#EXT-X-PLAYLIST-TYPE:EVENT\n#EXTINF:4,\n0.ts\n"), b"#EXT-X-PLAYLIST-TYPE:EVENT\n#EXTINF:4,\n0.ts\n")
        self.assertEqual(g.vod(b"#EXT-X-PLAYLIST-TYPE:EVENT\n#EXT-X-ENDLIST\n"), b"#EXT-X-PLAYLIST-TYPE:VOD\n#EXT-X-ENDLIST\n")

    def test_rutas_y_metodos(self) -> None:
        self.assertEqual(self.call("GET", s.PATH_RECORDINGS)[0], 405)
        self.assertEqual(self.call("GET", s.PATH_RECORD_DELETE)[0], 405)
        self.assertEqual(self.call("POST", f"{s.PATH_RECORDING}alice/x/10.m3u8", {})[0], 405)


if __name__ == "__main__":
    unittest.main(verbosity=2)
