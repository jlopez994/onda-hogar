"""Grabaciones (DVR de Dispatcharr) para las apps: el objeto R del contrato y la reproducción siempre en HLS.

Mientras graba, Dispatcharr tiene una lista HLS EVENT y este servicio la reenvía. Al acabar la convierte en un .mkv y
borra el HLS; la tele no salta dentro de un .mkv, así que se vuelve a trocear en HLS (-c copy, segundos) en una caché
local que se vacía por antigüedad de uso cuando no cabe la siguiente.
"""
import logging
import os
import secrets
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone

from onda.video import pistas
from onda.video.timeshift import PLAYLIST, _du

MIN_SEGMENTS = 3
SEGMENT_SECONDS = 4
# Un reproductor en pausa no refresca nada: el token aguanta una tarde.
TOKEN_IDLE = 6 * 3600.0
MAX_TOKENS = 1024
# Tras un troceo fallido no se relanza en cada refresco de la lista: el reproductor reintenta sin parar.
RETRY_AFTER = 30.0
ENDLIST = b"#EXT-X-ENDLIST"

log = logging.getLogger("onda-home")


class Full(Exception):
    """La grabación no cabe en la caché ni vaciando las que no se están usando."""


def parse_time(value: object) -> datetime | None:
    """ISO-8601 con zona a UTC; None si no lo es (sin zona no se sabe qué hora es)."""
    try:
        dt = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt is not None and dt.tzinfo is not None else None


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _program(rec: dict) -> dict:
    cp = rec.get("custom_properties") if isinstance(rec.get("custom_properties"), dict) else {}
    return cp.get("program") if isinstance(cp.get("program"), dict) else {}


def program_title(rec: dict) -> str | None:
    """El título con el que se programó."""
    return _program(rec).get("title")


def program_times(rec: dict) -> tuple[datetime | None, datetime | None]:
    """Horas del programa sin márgenes (las de custom_properties.program); si no las hay, las de la grabación."""
    prog = _program(rec)
    start = parse_time(prog.get("start_time")) or parse_time(rec.get("start_time"))
    end = parse_time(prog.get("end_time")) or parse_time(rec.get("end_time"))
    return start, end


def status_of(rec: dict, now: datetime) -> tuple[str, bool]:
    """(status del contrato, playable). Con "recording", playable solo dice que hay carpeta HLS: falta ver si tiene trozos."""
    cp = rec.get("custom_properties") if isinstance(rec.get("custom_properties"), dict) else {}
    st, hls = cp.get("status"), bool(cp.get("_hls_dir"))
    if st == "recording":
        return "recording", hls
    if st in ("completed", "stopped", "interrupted", "failed"):
        # Dispatcharr conserva el HLS si falla el remux, y lo tiene hasta acabarlo: también se puede ver.
        playable = bool(cp.get("remux_success")) or hls
        return ("completed" if st in ("completed", "stopped") and playable else "failed"), playable
    # Sin estado (o "scheduled"): aún no ha empezado. Si su hora ya pasó, nunca llegó a grabar.
    end = parse_time(rec.get("end_time"))
    return ("scheduled", False) if end is not None and end > now else ("failed", False)


def to_r(rec: dict, channel_name: str | None, now: datetime) -> dict | None:
    """El objeto R del contrato, o None si la grabación viene rara."""
    start, end = program_times(rec)
    if not (type(rec.get("id")) is int and type(rec.get("channel")) is int and start and end):
        return None
    prog = _program(rec)
    status, playable = status_of(rec, now)
    return {
        "id": rec["id"], "channel": rec["channel"], "channel_name": channel_name,
        "title": str(prog.get("title") or channel_name or ""), "start": iso(start), "end": iso(end),
        "status": status, "playable": playable,
    }


def ordered(items: list[dict]) -> list[dict]:
    """Grabando primero, luego las programadas de la más próxima a la más lejana, luego el resto de la más nueva a la más vieja."""
    def key(r: dict) -> tuple[int, float]:
        t = parse_time(r["start"]).timestamp()
        return (0, t) if r["status"] == "recording" else (1, t) if r["status"] == "scheduled" else (2, -t)
    return sorted(items, key=key)


def vod(playlist: bytes) -> bytes:
    """Con ENDLIST la lista ya no crece: se declara VOD para que el reproductor la trate como tal."""
    return playlist.replace(b"#EXT-X-PLAYLIST-TYPE:EVENT", b"#EXT-X-PLAYLIST-TYPE:VOD") if ENDLIST in playlist else playlist


class Cache:
    """Tokens de reproducción y HLS rehecho de las grabaciones terminadas, una carpeta por id."""

    def __init__(self, cfg, clock=time.monotonic) -> None:
        self._cfg, self._clock = cfg, clock
        self._lock = threading.Lock()
        self._tokens: dict[str, list] = {}  # token -> [id, último uso]
        self._masters: dict[str, bytes] = {}  # token -> su lista maestra, o b"" con un solo audio
        self._procs: dict[int, subprocess.Popen] = {}
        self._used: dict[int, float] = {}
        self._sizes: dict[int, int] = {}  # lo que ocupará cada troceo (bytes_written de Dispatcharr)
        self._failed: dict[int, float] = {}

    def open(self, rid: int) -> str:
        with self._lock:
            now = self._clock()
            self._tokens = {t: v for t, v in self._tokens.items() if now - v[1] < TOKEN_IDLE}
            if len(self._tokens) >= MAX_TOKENS:
                del self._tokens[min(self._tokens, key=lambda t: self._tokens[t][1])]
            token = secrets.token_hex(16)
            self._tokens[token] = [rid, now]
            return token

    def watching(self, rid: int, within: float = 3600.0) -> bool:
        """¿Alguien ha pedido algo de esa grabación en la última hora (lo que aguanta una pausa en las apps)? Para no borrarla mientras se ve."""
        with self._lock:
            now = self._clock()
            return any(v[0] == rid and now - v[1] < within for v in self._tokens.values())

    def rec_of(self, token: str) -> int | None:
        """El id del token, renovado; None si no existe o caducó."""
        with self._lock:
            entry = self._tokens.get(token)
            if entry is None or self._clock() - entry[1] >= TOKEN_IDLE:
                return None
            entry[1] = self._clock()
            return entry[0]

    def master(self, token: str, playlist: bytes, load: Callable[[str], bytes | None]) -> bytes:
        """La lista maestra con cada audio, o b"" si la grabación solo trae uno. Se decide una vez por token: un reproductor
        que refresca index.m3u8 no admite que cambie de una clase de lista a la otra."""
        if (known := self._masters.get(token)) is not None:
            return known
        made = pistas.master(playlist, load)  # fuera del lock: el trozo puede venir de Dispatcharr
        with self._lock:
            self._masters = {t: m for t, m in self._masters.items() if t in self._tokens} | {token: made}
        return made

    def _dir(self, rid: int) -> str:
        return os.path.join(self._cfg.grabaciones_dir, str(rid))

    def _complete(self, rid: int) -> bool:
        try:
            with open(os.path.join(self._dir(rid), PLAYLIST), "rb") as f:
                return ENDLIST in f.read()
        except OSError:
            return False

    def prepare(self, rid: int, estimate: int | None = None) -> None:
        """Arranca el troceo si no está hecho ni en marcha; antes vacía lo menos usado hasta que quepa lo que ocupará."""
        with self._lock:
            now = self._clock()
            self._used[rid] = now
            if estimate is not None:
                self._sizes[rid] = estimate
            proc = self._procs.get(rid)
            if (proc is not None and proc.poll() is None) or self._complete(rid):
                return
            if proc is not None and proc.returncode != 0 and rid not in self._failed:
                self._failed[rid] = now
                log.warning("grabacion troceo id=%d codigo=%s error=%s", rid, proc.returncode, self._last_error(rid))
            if now - self._failed.get(rid, -RETRY_AFTER) < RETRY_AFTER:
                return
            self._failed.pop(rid, None)
            shutil.rmtree(self._dir(rid), ignore_errors=True)  # un troceo que se cortó a medias
            self._make_room(rid, self._sizes.get(rid, 0))
            os.makedirs(self._dir(rid))
            self._spawn(rid)
            log.info("grabacion troceo id=%d", rid)

    def _make_room(self, rid: int, estimate: int) -> None:
        root = self._cfg.grabaciones_dir
        os.makedirs(root, exist_ok=True)
        # Un troceo en marcha cuenta por lo que ocupará, no por lo que lleva: dos a la vez no pueden pasarse del tope.
        sizes = {
            (i := int(e.name)): max(_du(e.path), self._sizes.get(i, 0) if self._running(i) else 0)
            for e in os.scandir(root) if e.name.isdigit() and int(e.name) != rid
        }
        total = sum(sizes.values())
        for old in sorted(sizes, key=lambda i: self._used.get(i, 0.0)):
            if total + estimate <= self._cfg.grabaciones_max_bytes:
                break
            if self._running(old):
                continue  # se está troceando para alguien
            shutil.rmtree(self._dir(old), ignore_errors=True)
            self._procs.pop(old, None)
            total -= sizes[old]
            log.info("grabacion caché fuera id=%d", old)
        if total + estimate > self._cfg.grabaciones_max_bytes:
            raise Full

    def _running(self, rid: int) -> bool:
        return (p := self._procs.get(rid)) is not None and p.poll() is None

    def _last_error(self, rid: int) -> str:
        try:
            with open(os.path.join(self._dir(rid), "ffmpeg.log"), "rb") as f:
                lines = f.read()[-2048:].decode(errors="replace").strip().splitlines()
        except OSError:
            return "-"
        return (lines[-1] if lines else "-")[:300]

    def _spawn(self, rid: int) -> None:
        out = self._dir(rid)
        cfg = self._cfg
        args = [
            cfg.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-rw_timeout", "15000000",
            "-protocol_whitelist", "http,https,tcp,tls", "-headers", f"X-API-Key: {cfg.api_key}\r\n",
            "-i", f"{cfg.dispatcharr_url}/api/channels/recordings/{rid}/file/",
            "-map", "0:v:0?", "-map", "0:a?", "-c", "copy",
            "-f", "hls", "-hls_time", str(SEGMENT_SECONDS), "-hls_list_size", "0", "-hls_playlist_type", "event",
            "-hls_flags", "independent_segments+temp_file",
            "-hls_segment_filename", os.path.join(out, "%d.ts"), os.path.join(out, PLAYLIST),
        ]
        with open(os.path.join(out, "ffmpeg.log"), "ab") as err:
            self._procs[rid] = subprocess.Popen(
                args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err, env={"PATH": os.environ.get("PATH", "")},
            )

    def playlist(self, rid: int, wait: float) -> bytes | None:
        """La lista en cuanto tenga MIN_SEGMENTS trozos o esté entera, esperando como mucho `wait` s; None si no llega."""
        self.prepare(rid)
        deadline = time.monotonic() + wait
        while True:
            try:
                with open(os.path.join(self._dir(rid), PLAYLIST), "rb") as f:
                    data = f.read()
            except OSError:
                data = b""
            if ENDLIST in data or data.count(b"#EXTINF") >= MIN_SEGMENTS:
                return vod(data)
            proc = self._procs.get(rid)
            if (proc is None or proc.poll() is not None) or time.monotonic() >= deadline:
                return None
            time.sleep(0.2)

    def segment(self, rid: int, name: str) -> bytes | None:
        """Un trozo `{n}.ts` ya validado; None si no existe."""
        with self._lock:
            self._used[rid] = self._clock()
        try:
            with open(os.path.join(self._dir(rid), f"{int(name[:-3])}.ts"), "rb") as f:
                return f.read()
        except OSError:
            return None

    def drop(self, rid: int) -> None:
        """Al borrar la grabación: fuera su troceo y sus tokens."""
        with self._lock:
            if (p := self._procs.pop(rid, None)) is not None and p.poll() is None:
                p.kill()
                p.wait(10)
            shutil.rmtree(self._dir(rid), ignore_errors=True)
            for d in (self._used, self._sizes, self._failed):
                d.pop(rid, None)
            self._tokens = {t: v for t, v in self._tokens.items() if v[0] != rid}

    def keep(self, ids: set[int]) -> None:
        """Fuera lo de las grabaciones que ya no existen (borradas desde Dispatcharr o por la limpieza)."""
        try:
            gone = [int(e.name) for e in os.scandir(self._cfg.grabaciones_dir) if e.name.isdigit() and int(e.name) not in ids]
        except OSError:
            return
        for rid in gone:
            self.drop(rid)

    def close_all(self) -> None:
        with self._lock:
            for p in self._procs.values():
                if p.poll() is None:
                    p.kill()
                    p.wait(10)
