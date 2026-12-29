#!/usr/bin/env python3
"""Onda Hogar: la API /onda/v1/ de las apps de Onda junto a un Dispatcharr. Rutas y respuestas: docs/api.md.

Aquí solo está lo HTTP: qué ruta va a qué, plazos y cabeceras. Cada tema de la API es un módulo de onda/api, sobre
onda/comun (credenciales, límites y la única puerta a Dispatcharr), onda/video y onda/canales.

Solo stdlib. Valida contra player_api.php de Dispatcharr (xc_get_user): usuario inexistente -> 404,
contraseña mala o sin xc_password -> 401, bien -> 200 con user_info.auth == 1.

ponytail: la IP del límite es el último salto de X-Forwarded-For, el que pone el proxy de delante; publicar el puerto
de este servicio sin el proxy deja que el cliente la invente.
"""
import ipaddress
import json
import logging
import os
import secrets
import socket
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import MappingProxyType

from onda.api import mando
from onda.api.cortes import Box, cuts
from onda.api.directo import PATH_TIMESHIFT, now, release, timeshift_open, wait_released
from onda.api.fuentes import favorites_of, source, source_favorite, sources
from onda.api.grabar import PATH_RECORDING, REC_SEGMENT_RE, hls_list, record, record_delete, record_keep, record_stop, recording_open, recordings
from onda.api.informe import report
from onda.api.panel import admin_config, admin_login, admin_organizer
from onda.api.remoto import remote
from onda.canales import organizador
from onda.comun import admin
from onda.comun.acceso import (
    GOOD_CREDENTIALS_TTL, STREAM_RE, GoodCredentials, PasswordLimiter, RateLimiter, as_user, asks_audios, audio_asked, parse_reduced, rate_key, url_credentials,
)
from onda.comun.ajustes import Config
from onda.comun.dispatcharr import UpstreamError, admin_bytes, admin_call, num
from onda.video import creadores, grabaciones, pistas, reducido, reglas, timeshift

# Los nombres con los que una capa propia hecha para versiones de antes los importa (docs/api.md, «Ampliarlo»).
_admin, _as_user, _num = admin_call, as_user, num

PATH_HEALTH = "/onda/v1/health"
PATH_RELEASE = "/onda/v1/release"
PATH_NOW = "/onda/v1/now"
PATH_REPORT = "/onda/v1/report"
PATH_CUTS = "/onda/v1/cortes"
PATH_SOURCES = "/onda/v1/sources"
PATH_SOURCE = "/onda/v1/source"
PATH_SOURCE_FAVORITE = "/onda/v1/source/favorite"
PATH_REDUCED = "/onda/v1/reducido/"
PATH_RECORDINGS = "/onda/v1/recordings"
PATH_RECORD = "/onda/v1/record"
PATH_RECORD_DELETE = "/onda/v1/record/delete"
PATH_RECORD_STOP = "/onda/v1/record/stop"
PATH_RECORD_KEEP = "/onda/v1/record/keep"
PATH_REMOTE_TV = "/onda/v1/mando/tele"
PATH_REMOTE_TVS = "/onda/v1/mando/teles"
PATH_REMOTE_ORDER = "/onda/v1/mando/orden"
PATH_ADMIN_LOGIN = "/onda/v1/admin/login"
PATH_ADMIN_ORGANIZER = "/onda/v1/admin/organizador"
PATH_ADMIN_CONFIG = "/onda/v1/admin/config"
REMOTE_PATHS = {PATH_REMOTE_TV: "tv", PATH_REMOTE_TVS: "tvs", PATH_REMOTE_ORDER: "order"}
OWN_PATHS = frozenset((PATH_HEALTH, PATH_RELEASE, PATH_NOW, PATH_REPORT, PATH_CUTS, PATH_SOURCES, PATH_SOURCE, PATH_SOURCE_FAVORITE,
                       PATH_RECORDINGS, PATH_RECORD, PATH_RECORD_DELETE, PATH_RECORD_STOP, PATH_RECORD_KEEP, PATH_ADMIN_LOGIN,
                       PATH_ADMIN_ORGANIZER, PATH_ADMIN_CONFIG, *REMOTE_PATHS))
ADMIN_PATHS = frozenset((PATH_ADMIN_LOGIN, PATH_ADMIN_ORGANIZER, PATH_ADMIN_CONFIG))
# La configuración del organizador con sus excepciones no cabe en MAX_BODY (la de casa son ~3 KB en TOML).
MAX_CONFIG_BODY = 32768
# La app de la tele corre en file://: sin esto su fetch no puede leer las respuestas ni mandar JSON o DELETE.
CORS = (("Access-Control-Allow-Origin", "*"),)
PREFLIGHT = (("Access-Control-Allow-Methods", "GET, POST, DELETE"), ("Access-Control-Allow-Headers", "Content-Type"))
MAX_BODY = 4096
# Un informe lleva los últimos 15 min del log de la app: en un móvil reproduciendo, ~100 KB y ~700 líneas.
MAX_REPORT_BODY = 262144

log = logging.getLogger("onda-home")


class Handler(BaseHTTPRequestHandler):
    server_version = "onda-home"
    sys_version = ""
    timeout = 10

    def handle(self) -> None:
        self._timer = None
        self._arm(self.server.cfg.request_deadline)
        try:
            super().handle()
        finally:
            self._timer.cancel()

    def _arm(self, seconds: float) -> None:
        """(Re)inicia el plazo total de la petición."""
        if self._timer is not None:
            self._timer.cancel()
        self._timer = threading.Timer(seconds, self._abort)
        self._timer.daemon = True
        self._timer.start()

    def _abort(self) -> None:
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def log_message(self, *args: object) -> None:
        """Sin log de acceso: los healthchecks lo llenarían y cada endpoint ya escribe el suyo."""

    def _send(self, status: int, payload: dict, headers: Sequence[tuple[str, str]] = ()) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for name, value in (*CORS, *headers):
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # el cliente se fue (o venció request_deadline) antes de leer la respuesta

    def _reply(self, status: int, body: bytes, ctype: str, headers: Sequence[tuple[str, str]] = ()) -> None:
        """Respuesta que no es JSON (lista, trozo, 204)."""
        try:
            self.send_response(status)
            for name, value in (*CORS, *headers):
                self.send_header(name, value)
            if ctype:
                self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _timeshift(self, method: str, parts: list[str], query: str) -> None:
        srv, cfg = self.server, self.server.cfg
        name = parts[2] if len(parts) == 3 else None
        # Un usuario que se llame «s» sigue pudiendo pedir s/{contraseña}/{stream_id}.m3u8.
        is_session = len(parts) in (2, 3) and parts[0] == "s" and not STREAM_RE.fullmatch(parts[-1])
        if not is_session and name is not None and name.endswith(".m3u8"):
            if method != "GET":
                return self._send(405, {"error": "metodo_no_permitido"})
            return self._play_open("timeshift", parts, query)
        sess = srv.sessions.get(parts[1]) if is_session and timeshift.TOKEN_RE.fullmatch(parts[1]) else None
        track = audio_asked(query)
        if sess is None:
            pass
        elif name is None and method == "DELETE":
            srv.sessions.close(sess.token, "cliente")
            return self._reply(204, b"", "")
        elif name == timeshift.PLAYLIST and method == "GET":
            self._arm(cfg.timeshift_wait + 5)
            data = srv.sessions.playlist(sess, cfg.timeshift_wait)
            if data is None:
                return self._send(504, {"error": "canal_no_disponible"})
            if track is not None:
                data = pistas.playlist(data, track)
            elif asks_audios(query):
                data = srv.sessions.master(sess, data) or data
            return self._reply(200, data, "application/vnd.apple.mpegurl", [("Cache-Control", "no-cache")])
        elif name is not None and timeshift.SEGMENT_RE.fullmatch(name) and method == "GET":
            data = timeshift.segment(sess, name)
            if data is not None and track is not None:
                data = pistas.only(data, track)
            if data is not None:
                return self._reply(200, data, "video/mp2t")
        self._send(404, {"error": "no_encontrado"})

    def _recording(self, method: str, parts: list[str], query: str) -> None:
        srv, cfg = self.server, self.server.cfg
        name = parts[-1]
        is_session = len(parts) == 3 and parts[0] == "s" and not STREAM_RE.fullmatch(name)
        if not is_session and len(parts) == 3 and name.endswith(".m3u8"):
            if method != "GET":
                return self._send(405, {"error": "metodo_no_permitido"})
            return self._play_open("recording", parts, query)
        rid = srv.recordings.rec_of(parts[1]) if is_session and method == "GET" and timeshift.TOKEN_RE.fullmatch(parts[1]) else None
        track = audio_asked(query)
        data = None

        def segment(name: str) -> bytes | None:
            if REC_SEGMENT_RE.fullmatch(name):
                return admin_bytes(cfg, f"/api/channels/recordings/{rid}/hls/{name}")
            return srv.recordings.segment(rid, name) if timeshift.SEGMENT_RE.fullmatch(name) else None
        try:
            if rid is not None and name == timeshift.PLAYLIST:
                self._arm(cfg.timeshift_wait + 5)
                # Mientras Dispatcharr tenga el HLS (grabando, o acabando con alguien viéndolo) se sirve el suyo.
                data = hls_list(cfg, rid) or srv.recordings.playlist(rid, cfg.timeshift_wait)
                if data is None:
                    return self._send(504, {"error": "grabacion_no_disponible"})
                if track is not None:
                    data = pistas.playlist(data, track)
                elif asks_audios(query):
                    data = srv.recordings.master(parts[1], data, segment) or data
                return self._reply(200, data, "application/vnd.apple.mpegurl", [("Cache-Control", "no-cache")])
            if rid is not None:
                data = segment(name)
            if data is not None and track is not None:
                data = pistas.only(data, track)
        except UpstreamError as e:
            log.warning("recording id=%s %s: %s", rid, name, e)
            return self._send(502, {"error": "dispatcharr_no_disponible"})
        except UnicodeEncodeError as e:  # algo no ASCII camino de la URL de Dispatcharr: no existe
            log.warning("recording id=%s: %s", rid, type(e).__name__)
            return self._send(404, {"error": "no_encontrado"})
        except grabaciones.Full:
            return self._send(503, {"error": "sin_sitio"})
        if data is not None:
            return self._reply(200, data, "video/mp2t")
        self._send(404, {"error": "no_encontrado"})

    def _play_open(self, kind: str, parts: list[str], query: str) -> None:
        started = time.monotonic()
        srv = self.server
        ip = self._client_ip()
        try:
            if kind == "timeshift":
                status, payload, result, username, device = timeshift_open(srv.cfg, srv.limiter, srv.good, srv.sessions, ip, parts, query)
            else:
                status, payload, result, username, device = recording_open(srv.cfg, srv.limiter, srv.good, srv.recordings, ip, parts, query)
        except Exception as e:  # noqa: BLE001 - como en _answer
            status, payload, result = 500, {"error": "error_interno"}, f"internal_error({type(e).__name__})"
            username, device = "-", "-"
        # Una sesión reutilizada es el reproductor refrescando la lista: una línea cada 2 s no dice nada.
        if result != "ok(reutilizada)":
            log.info("%s ip=%s user=%s device=%s result=%s", kind, ip, username, json.dumps(device), result)
        if status == 401:
            time.sleep(max(0.0, srv.cfg.fail_delay - (time.monotonic() - started)))
        headers = [("Location", payload["location"])] if status == 302 else []
        if status == 429:
            headers.append(("Retry-After", str(int(srv.cfg.rate_window))))
        self._send(status, payload, headers)

    def _reduced(self, method: str, parts: list[str]) -> None:
        """El directo de un canal en pequeño (reducido.py), mientras el cliente lo lea."""
        if self.server.cfg.reduced_max <= 0:  # apagada: 404, como un Hogar sin ella, y la app abre el canal normal
            return self._send(404, {"error": "no_encontrado"})
        if method != "GET":
            return self._send(405, {"error": "metodo_no_permitido"})
        started = time.monotonic()
        srv, cfg, ip = self.server, self.server.cfg, self._client_ip()
        parsed = parse_reduced(parts)
        if parsed is None:
            log.info("reducido ip=%s user=- result=bad_request", ip)
            return self._send(400, {"error": "peticion_invalida"})
        username, password, stream_id = parsed
        if (denied := url_credentials(cfg, srv.limiter, srv.good, ip, username, password)) is not None:
            status, payload, result = denied
            log.info("reducido ip=%s user=%s canal=%d result=%s", ip, username, stream_id, result)
            if status == 401:
                time.sleep(max(0.0, cfg.fail_delay - (time.monotonic() - started)))
            return self._send(status, payload, [("Retry-After", str(int(cfg.rate_window)))] if status == 429 else [])
        if not srv.reduced.take():
            log.info("reducido ip=%s user=%s canal=%d result=sin_sitio", ip, username, stream_id)
            return self._send(503, {"error": "sin_sitio"})
        agent, proc = f"onda-reducido/{secrets.token_hex(6)}", None
        try:
            u, p = urllib.parse.quote(username, safe=""), urllib.parse.quote(password, safe="")
            proc = reducido.start(reducido.args(cfg.ffmpeg, f"{cfg.dispatcharr_url}/live/{u}/{p}/{stream_id}.ts", agent))
            # El 200 solo con imagen: un canal que no abre es un error, no un directo vacío que el reproductor reintenta.
            self._arm(cfg.timeshift_start_timeout + 5)
            head = reducido.first(proc, cfg.timeshift_start_timeout)
            if not head:
                log.info("reducido ip=%s user=%s canal=%d result=sin_imagen", ip, username, stream_id)
                return self._send(502, {"error": "dispatcharr_no_disponible"})
            # Un directo no tiene plazo total; sí lo tiene un cliente que deja de leer.
            self._timer.cancel()
            self.connection.settimeout(cfg.reduced_write_timeout)
            self.close_connection = True
            self.send_response(200)
            for name, value in (*CORS, ("Content-Type", "video/mp2t"), ("Cache-Control", "no-store"), ("Connection", "close")):
                self.send_header(name, value)
            self.end_headers()
            log.info("reducido ip=%s user=%s canal=%d result=ok", ip, username, stream_id)
            why = reducido.pump(proc, head, self.wfile.write)
            log.info("reducido ip=%s user=%s canal=%d fin=%s dur=%.0fs", ip, username, stream_id, why, time.monotonic() - started)
        except OSError as e:  # no se pudo lanzar ffmpeg, o el cliente se fue antes de las cabeceras
            log.warning("reducido ip=%s user=%s canal=%d error=%s", ip, username, stream_id, type(e).__name__)
        finally:
            if proc is not None:
                reducido.stop(proc)
                # Como el diferido: la plaza no está libre hasta que Dispatcharr deja de contar su conexión al proveedor.
                wait_released(cfg, [agent])
            srv.reduced.give()

    def _route(self, method: str) -> None:
        key = rate_key(self._client_ip())
        if not self.server.enter(key):
            log.info("demasiadas conexiones a la vez desde %s", key)
            self.close_connection = True
            return self._send(429, {"error": "demasiadas_conexiones"}, [("Retry-After", "5")])
        try:
            self._dispatch(method)
        finally:
            self.server.leave(key)

    def _dispatch(self, method: str) -> None:
        url = urllib.parse.urlsplit(self.path)
        path = url.path
        if method == "OPTIONS" and path.startswith("/onda/v1/"):
            self._reply(204, b"", "", PREFLIGHT)
        elif path.startswith(PATH_TIMESHIFT):
            self._timeshift(method, path[len(PATH_TIMESHIFT):].split("/"), url.query)
        elif path.startswith(PATH_REDUCED):
            self._reduced(method, path[len(PATH_REDUCED):].split("/"))
        elif path.startswith(PATH_RECORDING):
            self._recording(method, path[len(PATH_RECORDING):].split("/"), url.query)
        elif path == PATH_HEALTH and method == "GET":
            # `hogar`: versión del contrato con las apps; solo sube con un cambio que las rompa.
            self._send(200, {"status": "ok", "hogar": 1, "version": self.server.cfg.version})
        elif path == PATH_RELEASE and method == "POST":
            self._release()
        elif path == PATH_NOW and method == "POST":
            srv = self.server
            self._answer("now", lambda ip, raw: now(srv.cfg, srv.limiter, None, ip, raw, srv.remote.users), gate=srv.now_limiter)
        elif path == PATH_REPORT and method == "POST":
            srv = self.server
            self._answer("report", lambda ip, raw: report(srv.cfg, srv.limiter, None, ip, raw), MAX_REPORT_BODY, gate=srv.report_limiter)
        elif path == PATH_CUTS and method == "POST":
            srv = self.server
            self._answer("cortes", lambda ip, raw: cuts(srv.cfg, srv.limiter, srv.good, ip, raw, srv.cuts), gate=srv.cuts_limiter)
        elif path == PATH_SOURCES and method == "POST":
            srv = self.server
            self._answer("sources", lambda ip, raw: sources(srv.cfg, srv.limiter, srv.sources_limiter, ip, raw, srv.remote.users, srv.extension.measured))
        elif path == PATH_SOURCE and method == "POST":
            srv = self.server
            chosen = srv.organizer.chosen if srv.organizer else (lambda uuid, sid: None)
            self._answer("source", lambda ip, raw: source(srv.cfg, srv.limiter, srv.source_limiter, ip, raw, srv.remote.users, chosen,
                                                                    srv.organizer.promote if srv.organizer else (lambda uuid, sid: None)))
        elif path == PATH_SOURCE_FAVORITE and method == "POST":
            srv = self.server
            self._answer("source_favorite", lambda ip, raw: source_favorite(srv.cfg, srv.limiter, srv.source_limiter, ip, raw, srv.remote.users))
        elif path == PATH_RECORDINGS and method == "POST":
            srv = self.server
            self._answer("recordings", lambda ip, raw: recordings(srv.cfg, srv.limiter, srv.recordings_limiter, ip, raw, srv.recordings, srv.rules, srv.creators))
        elif path == PATH_RECORD and method == "POST":
            srv = self.server
            self._answer("record", lambda ip, raw: record(srv.cfg, srv.limiter, srv.record_limiter, ip, raw, srv.rules, srv.creators))
        elif path == PATH_RECORD_DELETE and method == "POST":
            srv = self.server
            self._answer("record_delete", lambda ip, raw: record_delete(srv.cfg, srv.limiter, srv.record_limiter, ip, raw, srv.recordings, srv.creators))
        elif path == PATH_RECORD_STOP and method == "POST":
            srv = self.server
            self._answer("record_stop", lambda ip, raw: record_stop(srv.cfg, srv.limiter, srv.record_limiter, ip, raw))
        elif path == PATH_RECORD_KEEP and method == "POST":
            srv = self.server
            self._answer("record_keep", lambda ip, raw: record_keep(srv.cfg, srv.limiter, srv.record_limiter, ip, raw, srv.rules))
        elif path in ADMIN_PATHS and method == "POST":
            srv = self.server
            # Lo pone el proxy de delante (Caddyfile): por https o desde casa, nunca por internet sin cifrar.
            secure = self.headers.get("X-Forwarded-Proto", "").split(",")[-1].strip().lower() == "https" \
                or admin.home(self._client_ip())
            # Por http desde fuera el 403 sale sin gastar cupo ni mirar contraseñas.
            args, gate = (srv.cfg, srv.limiter, None), (srv.organizer_limiter if secure else None)
            if path == PATH_ADMIN_LOGIN:
                self._answer("admin_login", lambda ip, raw: admin_login(*args, ip, raw, secure, srv.admin), gate=gate)
            elif path == PATH_ADMIN_ORGANIZER:
                self._answer("admin_organizador", lambda ip, raw: admin_organizer(
                    *args, ip, raw, secure, srv.admin, srv.organizer, srv.organizer_off), gate=gate)
            else:
                self._answer("admin_config", lambda ip, raw: admin_config(*args, ip, raw, secure, srv.admin), MAX_CONFIG_BODY, gate=gate)
        elif path in REMOTE_PATHS and method == "POST":
            srv = self.server
            what = REMOTE_PATHS[path]
            if what == "tv":  # su espera cuenta en el plazo de la petición: se amplía para que quepa
                self._arm(srv.cfg.request_deadline + srv.cfg.remote_wait)
            self._answer(f"mando_{what}", lambda ip, raw: remote(srv.cfg, srv.limiter, srv.remote_limiter, srv.good, ip, raw, srv.remote, what),
                         log_ok=what != "tv")
        elif (decide := self.server.extension.routes.get(path)) is not None and method == "POST":
            srv = self.server
            self._answer(path.removeprefix("/onda/v1/"), lambda ip, raw: decide(srv, ip, raw))
        elif path in OWN_PATHS or path in self.server.extension.routes:
            self._send(405, {"error": "metodo_no_permitido"})
        else:
            self._send(404, {"error": "no_encontrado"})

    def do_GET(self) -> None:
        self._route("GET")

    def do_POST(self) -> None:
        self._route("POST")

    def do_DELETE(self) -> None:
        self._route("DELETE")

    def do_OPTIONS(self) -> None:
        self._route("OPTIONS")

    def _client_ip(self) -> str:
        """La IP que vio el proxy: el último salto de X-Forwarded-For (los anteriores los pone el cliente)."""
        last = self.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
        try:
            # Sin scope id (fe80::1%eth0): es texto libre del cliente y acabaría tal cual en el log.
            return str(ipaddress.ip_address(last.partition("%")[0]))
        except ValueError:
            return self.client_address[0]

    def _read_body(self, limit: int = MAX_BODY) -> bytes:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return b""
        if length <= 0:
            return b""
        # Se lee aunque sobre (hasta el límite, y al menos 64 KB): cerrar con el cuerpo sin leer manda un RST y el
        # cliente pierde el 400.
        body = self.rfile.read(min(length, max(limit, 65536)))
        return body if length <= limit else b""

    def _release(self) -> None:
        self._answer("release", lambda ip, raw: release(self.server.cfg, self.server.limiter, self.server.release_limiter, ip, raw))

    def _answer(self, name: str, decide: Callable[[str, bytes], tuple[int, dict, str, str, str]], limit: int = MAX_BODY,
                log_ok: bool = True, gate: RateLimiter | None = None) -> None:
        """`gate`: el cupo de la ruta, mirado antes de leer el cuerpo (entonces `decide` no lo vuelve a mirar)."""
        started = time.monotonic()
        cfg = self.server.cfg
        ip = self._client_ip()
        if gate is not None and not gate.allow(ip):
            log.info("%s ip=%s user=- device=\"-\" result=rate_limited", name, ip)
            # Se lee si cabe en la ruta, para que el 429 llegue (cerrar con datos sin leer manda un RST); si no, no.
            length = self.headers.get("Content-Length", "")
            if length.isascii() and length.isdigit() and int(length) <= limit:
                self.rfile.read(int(length))
            self.close_connection = True
            return self._send(429, {"error": "demasiados_intentos"}, [("Retry-After", str(int(cfg.rate_window)))])
        try:
            status, payload, result, username, device = decide(ip, self._read_body(limit))
        except Exception as e:  # noqa: BLE001 - toda petición acaba con respuesta y con su línea de log
            status, payload, result = 500, {"error": "error_interno"}, f"internal_error({type(e).__name__})"
            username, device = "-", "-"
        # La tele del mando llama cada 10 s: sus vueltas sin novedad llenarían el log.
        if log_ok or status != 200 or result != "ok(0)":
            log.info("%s ip=%s user=%s device=%s result=%s", name, ip, username, json.dumps(device, ensure_ascii=False), result)
        if status == 401:
            time.sleep(max(0.0, cfg.fail_delay - (time.monotonic() - started)))
        headers = [("Retry-After", str(payload.get("retry_after") or int(cfg.rate_window)))] if status == 429 else []
        self._send(status, payload, headers)


@dataclass(frozen=True)
class Extension:
    """Lo que añade una capa propia que arranca con main(Extension(...)); por defecto, nada (docs/api.md, «Ampliarlo»)."""
    # Rutas POST de /onda/v1/ que no son de aquí: ruta -> decide(server, ip, cuerpo), como un decide de Handler._answer.
    # No pueden coincidir con las propias. Credenciales y límite los pone cada decide, p. ej. con as_user.
    routes: Mapping[str, Callable[["Server", str, bytes], tuple[int, dict, str, str, str]]] = field(default_factory=dict)
    # Al final de make_server: su estado, o cambiar server.rules antes de que main arranque su hilo.
    setup: Callable[["Server"], None] = lambda server: None
    # Las medidas de Dispatcharr de un origen (stream_stats) antes de enseñarlas en sources.
    measured: Callable[[dict], dict] = lambda stats: stats

    def __post_init__(self) -> None:
        object.__setattr__(self, "routes", MappingProxyType(dict(self.routes)))  # lo validado no cambia después
        # Fuera de /onda/v1/ no tendrían CORS, y bajo el diferido, las grabaciones o una propia nunca se alcanzarían.
        if bad := [p for p in self.routes
                   if not p.startswith("/onda/v1/") or p.startswith((PATH_TIMESHIFT, PATH_RECORDING, PATH_REDUCED)) or p in OWN_PATHS]:
            raise ValueError(f"rutas de la extensión no válidas: {bad}")


class Server(ThreadingHTTPServer):
    """ThreadingHTTPServer con tope de conexiones simultáneas: las que sobran se cierran sin atender."""

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler], max_connections: int,
                 max_per_ip: int = 16) -> None:
        super().__init__(address, handler)
        self._slots = threading.BoundedSemaphore(max_connections)
        # Por IP de cliente (la de X-Forwarded-For: aquí todas las conexiones vienen del proxy), para que una sola no
        # ocupe todas las plazas.
        self._max_per_ip, self._per_ip, self._per_ip_lock = max_per_ip, {}, threading.Lock()

    def enter(self, key: str) -> bool:
        with self._per_ip_lock:
            n = self._per_ip.get(key, 0)
            if n >= self._max_per_ip:
                return False
            self._per_ip = {**self._per_ip, key: n + 1}
            return True

    def leave(self, key: str) -> None:
        with self._per_ip_lock:
            n = self._per_ip.get(key, 0) - 1
            self._per_ip = {k: v for k, v in self._per_ip.items() if k != key} if n <= 0 else {**self._per_ip, key: n}

    def process_request(self, request: socket.socket, client_address: tuple) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request: socket.socket, client_address: tuple) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def server_close(self) -> None:
        # Si falla el bind, TCPServer llama aquí antes de que make_server ponga las sesiones.
        if sessions := getattr(self, "sessions", None):
            sessions.close_all("apagado")
        if cache := getattr(self, "recordings", None):
            cache.close_all()
        if auto := getattr(self, "rules", None):
            auto.close()
        if org := getattr(self, "organizer", None):
            org.close()
        if box := getattr(self, "cuts", None):
            box.close()
        super().server_close()


def make_server(cfg: Config, host: str = "0.0.0.0", limiter: PasswordLimiter | None = None,
                extension: Extension | None = None) -> Server:
    server = Server((host, cfg.port), Handler, cfg.max_connections, cfg.max_connections_per_ip)
    server.cfg = cfg
    server.limiter = limiter or PasswordLimiter(cfg.rate_max, cfg.rate_user_max, cfg.rate_window)
    server.release_limiter = RateLimiter(cfg.release_max, cfg.rate_window)
    server.now_limiter = RateLimiter(cfg.now_max, cfg.rate_window)
    server.report_limiter = RateLimiter(cfg.report_max, cfg.rate_window)
    server.cuts_limiter = RateLimiter(cfg.cuts_max, cfg.rate_window)
    server.cuts = Box(cfg)
    server.sources_limiter = RateLimiter(cfg.sources_max, cfg.rate_window)
    server.source_limiter = RateLimiter(cfg.source_max, cfg.rate_window)
    server.good = GoodCredentials(GOOD_CREDENTIALS_TTL)
    server.sessions = timeshift.Sessions(cfg, released=lambda agents: wait_released(cfg, agents))
    server.reduced = reducido.Slots(cfg.reduced_max)
    server.recordings_limiter = RateLimiter(cfg.recordings_max, cfg.rate_window)
    server.record_limiter = RateLimiter(cfg.record_max, cfg.rate_window)
    server.recordings = grabaciones.Cache(cfg)
    server.creators = creadores.Creators(os.path.join(cfg.organizer_dir, creadores.FILE))
    server.remote_limiter = RateLimiter(cfg.remote_max, cfg.rate_window)
    server.remote = mando.Remote()
    server.rules = reglas.Auto(
        lambda m, p, b=None: admin_call(cfg, m, p, b), cfg.rules_every,
        keep=timedelta(hours=cfg.rules_keep_hours), watching=server.recordings.watching,
        older=timedelta(days=cfg.recordings_keep_days) if cfg.recordings_keep_days > 0 else None,
    )
    server.organizer = None  # lo pone main: escribe en disco y habla con Dispatcharr en segundo plano
    server.organizer_off = "apagado_en_servidor"
    server.organizer_limiter = RateLimiter(cfg.organizer_max, cfg.rate_window)
    server.admin = None  # lo pone main, si hay carpeta de estado
    server.extension = extension or Extension()
    server.extension.setup(server)
    return server


def start_organizer(server: Server) -> None:
    cfg = server.cfg
    if not (cfg.api_key and cfg.organizer):
        log.info("organizador apagado%s", "" if cfg.api_key else " (sin DISPATCHARR_API_KEY)")
        return
    try:
        server.organizer = organizador.Organizer(
            lambda m, p, b=None: admin_call(cfg, m, p, b), cfg.organizer_dir, cfg.organizer_config, cfg.organizer_hour,
            favorites=lambda: favorites_of(cfg)[1], measured=server.extension.measured)
    except OSError as e:  # sin disco no hay histéresis: mejor no ordenar que ordenar a ciegas
        log.error("organizador apagado: su carpeta %s no se puede escribir (%s)", cfg.organizer_dir, e)
        server.organizer_off = "sin_carpeta"
        return
    threading.Thread(target=server.organizer.loop, daemon=True).start()
    log.info("organizador encendido: noche a las %02d:00 UTC", cfg.organizer_hour)


def start_admin(server: Server) -> None:
    cfg = server.cfg
    try:
        os.makedirs(cfg.organizer_dir, exist_ok=True)
        server.admin = admin.Tokens()
    except OSError as e:  # lo que se administra se guarda ahí
        log.error("admin apagado: su carpeta %s no se puede escribir (%s)", cfg.organizer_dir, e)


def main(extension: Extension | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", stream=sys.stdout)
    cfg = Config.from_env()
    log.info("onda-home %s escuchando en :%d, dispatcharr=%s", cfg.version, cfg.port, cfg.dispatcharr_url)
    try:
        timeshift.clean_dir(cfg.timeshift_dir)
    except OSError as e:  # sin su carpeta el diferido da 500, pero lo demás sigue
        log.error("timeshift sin carpeta %s: %s", cfg.timeshift_dir, e)
    try:
        timeshift.clean_dir(cfg.grabaciones_dir)  # troceos de antes del reinicio, quizá a medias
    except OSError as e:
        log.error("grabaciones sin carpeta %s: %s", cfg.grabaciones_dir, e)
    server = make_server(cfg, extension=extension)
    if cfg.api_key:  # sin la clave de admin no hay grabaciones que borrar
        threading.Thread(target=server.rules.loop, daemon=True).start()
    start_admin(server)
    start_organizer(server)
    server.serve_forever()


if __name__ == "__main__":
    main()
