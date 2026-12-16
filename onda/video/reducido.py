"""Ventana pequeña del mosaico: el canal de Dispatcharr recodificado a 540p25 y sin audio.

Para teles que la segunda ventana solo la pueden decodificar por software (Amlogic): un 1080p50 no les llega y se ve a
cámara lenta. Sale tal cual de ffmpeg, sin disco ni sesiones; cuando el cliente se va, ffmpeg se para.
"""
import logging
import os
import select
import subprocess
import threading
from typing import Callable

from onda.video import timeshift

CHUNK = 64 * 1024
# Con margen para el decodificador por software de esas teles, y una ventana de un cuarto de pantalla no pide más.
HEIGHT = 540
FPS = 25
BITRATE_K = 1200

log = logging.getLogger("onda-home")


def args(ffmpeg: str, source: str, agent: str) -> list[str]:
    """La orden de ffmpeg para [source]; [agent] es su User-Agent, para reconocerlo en el estado de Dispatcharr."""
    peak = f"{BITRATE_K * 5 // 4}k"
    return [
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-user_agent", agent,
        "-rw_timeout", str(timeshift.READ_TIMEOUT_US),
        "-protocol_whitelist", "http,https,tcp,tls", "-f", "mpegts", "-i", source,
        "-map", "0:v:0", "-an", "-sn", "-dn",
        # La TDT va entrelazada: escalarla sin desentrelazar se ve a peines. Solo toca los fotogramas marcados así.
        "-vf", f"yadif=deint=interlaced,scale=-2:{HEIGHT},fps={FPS}",
        "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency", "-profile:v", "main", "-pix_fmt", "yuv420p",
        "-g", str(FPS * 2),
        "-b:v", f"{BITRATE_K}k", "-maxrate", peak, "-bufsize", peak,
        "-f", "mpegts", "pipe:1",
    ]


class Slots:
    """Cuántas a la vez: cada una es un ffmpeg recodificando (en torno a un núcleo)."""

    def __init__(self, n: int) -> None:
        # Con 0 (REDUCED_MAX=0) no se llega a pedir plaza: la ruta da 404 (server.py).
        self._sem = threading.BoundedSemaphore(n) if n > 0 else None

    def take(self) -> bool:
        return self._sem is not None and self._sem.acquire(blocking=False)

    def give(self) -> None:
        if self._sem is not None:
            self._sem.release()


def start(cmd: list[str]) -> subprocess.Popen:
    # Sin el entorno del servidor (lleva la clave de admin de Dispatcharr) ni su stderr (la URL lleva la contraseña).
    return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            env={"PATH": os.environ.get("PATH", "")})


def first(proc: subprocess.Popen, timeout: float) -> bytes:
    """Lo primero que saca ffmpeg; vacío si en [timeout] s no saca nada o acaba (el canal no se pudo abrir)."""
    # poll y no select: select no admite descriptores por encima de 1024.
    waiting = select.poll()
    waiting.register(proc.stdout, select.POLLIN)
    return proc.stdout.read1(CHUNK) if waiting.poll(timeout * 1000) else b""


def pump(proc: subprocess.Popen, head: bytes, write: Callable[[bytes], object]) -> str:
    """Pasa [head] y lo que siga saliendo de ffmpeg a [write] hasta que acabe o el cliente se vaya; dice cuál de las dos."""
    try:
        chunk = head
        while chunk:
            write(chunk)
            chunk = proc.stdout.read1(CHUNK)
    except OSError:  # el cliente se fue o dejó de leer más que el timeout del socket
        return "cliente"
    return f"fin(ffmpeg={proc.poll()})"


def stop(proc: subprocess.Popen) -> None:
    proc.kill()
    proc.wait()
    proc.stdout.close()
