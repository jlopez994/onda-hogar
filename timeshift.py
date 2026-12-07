"""Diferido: una lista HLS en vivo con 1 h de ventana por sesión, que llena ffmpeg leyendo el canal de Dispatcharr.

La tele (webOS) no deja saltar dentro de un .ts en directo, pero sí dentro de una lista HLS en vivo: de ahí este
rodeo. Una sesión por (usuario, device); sin peticiones durante `timeshift_idle` se para y se borra su carpeta.
"""
import itertools
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.parse
from dataclasses import dataclass, field

TOKEN_RE = re.compile(r"[0-9a-f]{32}")
DEVICE_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
SEGMENT_RE = re.compile(r"\d{1,10}\.ts")
PLAYLIST = "index.m3u8"
# 1800 trozos de 2 s: una hora de ventana.
SEGMENT_SECONDS = 2
LIST_SIZE = 1800
MIN_SEGMENTS = 3
RESTARTS_MAX = 3
RESTARTS_WINDOW = 60.0
TICK = 0.25
DISK_EVERY = 40  # ticks: medir el disco cada 10 s
# omit_endlist: si ffmpeg acaba bien (Dispatcharr cierra), un ENDLIST haría que el reproductor diera el directo por terminado.
FLAGS = "delete_segments+independent_segments+temp_file+omit_endlist"
# Al relanzar: sigue la lista y la numeración que había, con una discontinuidad, para no perder lo guardado.
RESTART_FLAGS = "+append_list+discont_start"
# new_client_behind_seconds de Dispatcharr: al reconectar vuelve a mandar lo que ya está en la lista.
REJOIN_BEHIND = 5.0
# Tras un cambio de origen, lo que el búfer de Dispatcharr aún tiene del anterior: hasta pasar, no se relanza.
SWITCH_DELAY = REJOIN_BEHIND + 1.0

log = logging.getLogger("onda-home")


class Full(Exception):
    """Ya hay timeshift_max_sessions sesiones."""


class Superseded(Exception):
    """La misma tele pidió otro canal mientras este esperaba: no se abre."""


@dataclass(eq=False)
class Session:
    token: str
    user: str
    device: str
    stream_id: int
    dir: str
    password: str
    source: str
    created: float
    last_seen: float
    proc: subprocess.Popen | None = None
    exited_at: float | None = None
    restarts: list[float] = field(default_factory=list)
    relaunch_at: float | None = None

    @property
    def agent(self) -> str:
        """User-Agent de su ffmpeg: así se le reconoce en el estado de Dispatcharr."""
        return f"onda-diferido/{self.token[:12]}"


def _du(path: str) -> int:
    total = 0
    try:
        for entry in os.scandir(path):
            try:
                total += entry.stat().st_size
            except OSError:  # ffmpeg acaba de borrarlo
                pass
    except OSError:
        pass
    return total


def _dispose(proc: subprocess.Popen | None, path: str, token: str) -> None:
    if proc is not None:
        try:
            proc.wait(30)
        except subprocess.TimeoutExpired:
            log.warning("timeshift sesion=%s ffmpeg no termina", token[:8])
    shutil.rmtree(path, ignore_errors=True)


def rejoin_skip(path: str, now: float) -> float:
    """Segundos del principio que el ffmpeg relanzado ya escribió antes de caerse (now y mtime, de reloj de pared)."""
    last = max((e.stat().st_mtime for e in os.scandir(path) if SEGMENT_RE.fullmatch(e.name)), default=None)
    return 0.0 if last is None else max(0.0, REJOIN_BEHIND - (now - last))


def clean_dir(root: str) -> None:
    """La carpeta sobrevive a un reinicio del contenedor: lo que haya es de sesiones que ya no existen."""
    os.makedirs(root, exist_ok=True)
    for entry in os.scandir(root):
        shutil.rmtree(entry.path, ignore_errors=True)


class Sessions:
    def __init__(self, cfg, clock=time.monotonic, released=None) -> None:
        # released(agents): bloquea hasta que Dispatcharr deje de contar esos ffmpeg (acotado); None, no espera.
        self._cfg, self._clock, self._released = cfg, clock, released
        self._lock = threading.Lock()
        self._by_token: dict[str, Session] = {}
        self._by_owner: dict[tuple[str, str], Session] = {}
        self._leaving: dict[tuple[str, str], list[str]] = {}  # agentes ya parados que Dispatcharr quizá aún cuenta
        self._turn: dict[tuple[str, str], int] = {}  # el último pedido de cada tele; de un contador que solo crece
        self._turns = itertools.count(1)
        self._stopped = threading.Event()
        threading.Thread(target=self._reap, daemon=True).start()

    def open(self, user: str, password: str, device: str, stream_id: int) -> tuple[str, bool]:
        """(token, nueva). Mismo canal: reutiliza la sesión; otro: corta la anterior antes de abrir el proveedor otra vez."""
        cfg = self._cfg
        owner = (user, device)
        with self._lock:
            old = self._by_owner.get(owner)
            if old is not None and old.stream_id == stream_id:
                old.last_seen = self._clock()
                return old.token, False
            if old is not None:
                self._stop(old, "cambio_de_canal")
                self._leaving.setdefault(owner, []).append(old.agent)
            turn = self._turn[owner] = next(self._turns)
            leaving = list(self._leaving.get(owner, ()))
        # Dispatcharr tarda hasta ~1,5 s en ver muerto el ffmpeg viejo; con un perfil de 1 conexión el nuevo caería en
        # la carta. Sin el lock: la espera no frena a las demás teles.
        if leaving and self._released is not None:
            self._released(leaving)
        with self._lock:
            if self._turn.get(owner) != turn:
                raise Superseded
            self._leaving.pop(owner, None)
            if self._by_owner.get(owner) is not None:  # otra petición abrió entre medias
                raise Superseded
            now = self._clock()
            if len(self._by_token) >= cfg.timeshift_max_sessions:
                stale = min(self._by_token.values(), key=lambda x: x.last_seen)
                if now - stale.last_seen < cfg.timeshift_evict_after:
                    raise Full
                self._stop(stale, "sin_sitio")
            token = secrets.token_hex(16)
            path = os.path.join(cfg.timeshift_dir, token)
            os.makedirs(path)
            u, p = urllib.parse.quote(user, safe=""), urllib.parse.quote(password, safe="")
            sess = Session(
                token, user, device, stream_id, path, password,
                source=f"{cfg.dispatcharr_url}/live/{u}/{p}/{stream_id}.ts", created=now, last_seen=now,
            )
            try:
                self._spawn(sess, append=False)
            except OSError:
                shutil.rmtree(path, ignore_errors=True)
                raise
            self._by_token[token] = self._by_owner[(user, device)] = sess
            log.info("timeshift inicio user=%s canal=%d device=%s sesion=%s", user, stream_id, device, token[:8])
            return token, True

    def source_changed(self, stream_id: int) -> int:
        """El canal cambió de origen. Su ffmpeg copia el vídeo tal cual y seguiría escribiendo el nuevo con el códec y el
        audio del anterior (imagen rota, audios mezclados): se corta ya y se relanza en la misma lista, con
        discontinuidad, pasado SWITCH_DELAY. No cuenta como caída. Devuelve cuántas sesiones."""
        with self._lock:
            found = [x for x in self._by_token.values() if x.stream_id == stream_id]
            for sess in found:
                if sess.proc is not None and sess.proc.poll() is None:
                    sess.proc.kill()
                sess.relaunch_at = self._clock() + SWITCH_DELAY
                log.info("timeshift cambio de origen user=%s canal=%d sesion=%s", sess.user, stream_id, sess.token[:8])
        return len(found)

    def get(self, token: str) -> Session | None:
        """La sesión del token, renovada; None si no existe."""
        with self._lock:
            sess = self._by_token.get(token)
            if sess is not None:
                sess.last_seen = self._clock()
            return sess

    def close(self, token: str, reason: str) -> bool:
        with self._lock:
            sess = self._by_token.get(token)
            if sess is not None:
                self._stop(sess, reason)
            return sess is not None

    def close_all(self, reason: str) -> None:
        self._stopped.set()
        with self._lock:
            pending = [self._stop(sess, reason) for sess in list(self._by_token.values())]
        for thread in pending:
            thread.join()

    def playlist(self, sess: Session, wait: float) -> bytes | None:
        """La lista en cuanto tenga MIN_SEGMENTS trozos, esperando como mucho `wait` s; None si no llegan."""
        deadline = time.monotonic() + wait
        while True:
            try:
                with open(os.path.join(sess.dir, PLAYLIST), "rb") as f:
                    data = f.read()
            except OSError:  # aún no hay lista
                data = b""
            done = data.count(b"#EXTINF") >= MIN_SEGMENTS
            if not done and sess.token not in self._by_token:  # se cerró mientras se esperaba
                return None
            if done or time.monotonic() >= deadline:
                self.get(sess.token)  # la espera también cuenta como uso
                return data if done else None
            time.sleep(0.2)

    def _spawn(self, sess: Session, append: bool) -> None:
        out = sess.dir
        skip = rejoin_skip(out, time.time()) if append else 0.0
        args = [
            self._cfg.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-user_agent", sess.agent,
            # Un canal que deja de mandar datos sin cerrar la conexión: ffmpeg se cae y se relanza.
            "-rw_timeout", "15000000",
            "-protocol_whitelist", "http,https,tcp,tls", "-f", "mpegts",
            "-i", sess.source,
            "-map", "0:v:0", "-map", "0:a?", "-c", "copy",
            *(["-ss", f"{skip:.2f}"] if skip else []),
            "-f", "hls", "-hls_time", str(SEGMENT_SECONDS), "-hls_list_size", str(LIST_SIZE),
            "-hls_flags", FLAGS + (RESTART_FLAGS if append else ""),
            "-hls_segment_filename", os.path.join(out, "%d.ts"), os.path.join(out, PLAYLIST),
        ]
        with open(os.path.join(out, "ffmpeg.log"), "ab") as err:
            # Sin el entorno del servidor: lleva la clave de admin de Dispatcharr.
            sess.proc = subprocess.Popen(
                args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err, env={"PATH": os.environ.get("PATH", "")},
            )

    def _last_error(self, sess: Session) -> str:
        try:
            with open(os.path.join(sess.dir, "ffmpeg.log"), "rb") as f:
                f.seek(max(0, os.path.getsize(f.name) - 2048))
                lines = f.read().decode(errors="replace").strip().splitlines()
        except OSError:
            return "-"
        last = lines[-1] if lines else "-"
        # ffmpeg pone la URL del canal en sus errores, y lleva la contraseña.
        for secret in (sess.password, urllib.parse.quote(sess.password, safe="")):
            last = last.replace(secret, "***")
        return last[:300]

    def _stop(self, sess: Session, reason: str) -> threading.Thread:
        """Con el lock cogido, solo lo rápido: SIGKILL suelta la conexión al momento; esperar y borrar, en otro hilo."""
        if sess.proc is not None and sess.proc.poll() is None:
            sess.proc.kill()
        trash = f"{sess.dir}.borrar"
        try:
            os.rename(sess.dir, trash)
        except OSError:
            trash = sess.dir
        thread = threading.Thread(target=_dispose, args=(sess.proc, trash, sess.token), daemon=True)
        thread.start()
        self._by_token.pop(sess.token, None)
        if self._by_owner.get((sess.user, sess.device)) is sess:
            del self._by_owner[(sess.user, sess.device)]
        log.info(
            "timeshift fin user=%s canal=%d device=%s sesion=%s motivo=%s duracion=%ds reinicios=%d",
            sess.user, sess.stream_id, sess.device, sess.token[:8], reason,
            self._clock() - sess.created, len(sess.restarts),
        )
        return thread

    def _reap(self) -> None:
        ticks = 0
        while not self._stopped.wait(TICK):
            ticks += 1
            try:
                self.tick()
                if ticks % DISK_EVERY == 0:
                    self.check_disk()
            except Exception:  # noqa: BLE001 - si el hilo muriera, las sesiones no caducarían nunca
                log.exception("timeshift fallo al revisar las sesiones")

    def tick(self) -> None:
        with self._lock:
            now = self._clock()
            for sess in list(self._by_token.values()):
                try:
                    reason = self._check(sess, now)
                except Exception:  # noqa: BLE001 - una sesión rota no puede dejar a las demás sin caducar
                    log.exception("timeshift sesion=%s fallo al revisarla", sess.token[:8])
                    reason = "error"
                if reason:
                    self._stop(sess, reason)

    def check_disk(self) -> None:
        """Cierra la sesión más grande si entre todas pasan de timeshift_max_bytes: llenar el disco tumbaría el servicio."""
        with self._lock:
            sessions = list(self._by_token.values())
        sizes = {sess: _du(sess.dir) for sess in sessions}  # fuera del lock: son miles de stat
        if not sizes or sum(sizes.values()) <= self._cfg.timeshift_max_bytes:
            return
        biggest = max(sizes, key=sizes.__getitem__)
        with self._lock:
            if self._by_token.get(biggest.token) is biggest:
                self._stop(biggest, "disco")

    def _check(self, sess: Session, now: float) -> str | None:
        """Motivo para cerrar la sesión, o None. Relanza ffmpeg si se cayó y aún quedan intentos."""
        cfg = self._cfg
        if now - sess.last_seen > cfg.timeshift_idle:
            return "inactiva"
        # ffmpeg escribe la lista con el primer trozo.
        started = os.path.exists(os.path.join(sess.dir, PLAYLIST))
        if not started and now - sess.created > cfg.timeshift_start_timeout:
            return "sin_trozos"
        if sess.relaunch_at is not None:
            if now < sess.relaunch_at:
                return None
            if sess.proc is not None and sess.proc.poll() is None:  # el kill de source_changed lo deja muriendo
                sess.proc.kill()
            sess.relaunch_at = sess.exited_at = None
            try:
                self._spawn(sess, append=started)
            except OSError as e:
                log.warning("timeshift sesion=%s no se pudo relanzar ffmpeg: %s", sess.token[:8], type(e).__name__)
                return "ffmpeg_caido"
            return None
        if sess.proc.poll() is None:
            return None
        if sess.exited_at is None:
            sess.exited_at = now
        if now - sess.exited_at < cfg.timeshift_restart_delay:
            return None
        if sum(t > now - RESTARTS_WINDOW for t in sess.restarts) >= RESTARTS_MAX:
            return "ffmpeg_caido"
        log.warning(
            "timeshift reinicio user=%s canal=%d sesion=%s codigo=%s error=%s",
            sess.user, sess.stream_id, sess.token[:8], sess.proc.returncode, self._last_error(sess),
        )
        sess.restarts.append(now)
        sess.exited_at = None
        try:
            self._spawn(sess, append=started)
        except OSError as e:
            log.warning("timeshift sesion=%s no se pudo relanzar ffmpeg: %s", sess.token[:8], type(e).__name__)
            return "ffmpeg_caido"
        return None
