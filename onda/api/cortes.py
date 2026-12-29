"""La caja negra: los cortes que cuentan las apps acaban en el log, uno por línea y con su culpable más probable.

La app los manda cuando ya ha pasado el corte. Aquí se espera un poco antes de decidir, para que lleguen los de otros
aparatos y lo que Dispatcharr apunta al acabar de reintentar. Todo en memoria: lo que dura es el log.
"""
import json
import logging
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone

from onda.canales import culpable
from onda.comun.acceso import GoodCredentials, PasswordLimiter, parse_request, printable, url_credentials
from onda.comun.ajustes import Config
from onda.comun.dispatcharr import UpstreamError, admin_call, num, parallel

log = logging.getLogger("onda-home")

MAX_CUTS = 10  # por petición
# Por aparato: más de uno cada 30 s ya no dice nada nuevo.
MAX_PER_DEVICE, DEVICE_WINDOW = 20, 600.0
MAX_WAITING = 50
# Para casar los de varios aparatos; uno que llega tarde (sin red) trae la hora a la que empezó.
KEPT, MAX_KEPT = 3600.0, 500
# Los eventos de canal no son los únicos: con menos, una tanda de altas y bajas de clientes taparía el corte.
EVENTS = "/api/core/system-events/?limit=1000"


class Box:
    """Los cortes recientes y los que esperan veredicto."""

    def __init__(self, cfg: Config, clock: Callable[[], float] = time.time) -> None:
        self._cfg, self._clock = cfg, clock
        self._lock = threading.Lock()
        # Las tandas, de una en una: tras una caída llegan todas a la vez y Dispatcharr es quien peor está.
        self._turn = threading.Lock()
        self._recent: list[tuple[float, culpable.Cut]] = []  # (llegada, corte)
        self._waiting = 0
        self._timers: list[threading.Timer] = []

    def add(self, cuts: list[culpable.Cut]) -> int:
        """Los apunta y programa su veredicto; devuelve cuántos ha aceptado (sin repetidos ni lo que pasa del tope)."""
        now = self._clock()
        taken: list[culpable.Cut] = []
        with self._lock:
            self._recent = [(t, c) for t, c in self._recent if now - t < KEPT][-MAX_KEPT:]
            for cut in cuts:
                mine = [c for t, c in self._recent if (c.user, c.device) == (cut.user, cut.device) and now - t < DEVICE_WINDOW]
                if len(mine) >= MAX_PER_DEVICE or self._waiting >= MAX_WAITING or any(culpable.same(cut, c) for c in mine):
                    continue
                self._recent = [*self._recent, (now, cut)]
                self._waiting += 1
                taken = [*taken, cut]
            if taken:
                timer = threading.Timer(self._cfg.cuts_wait, self._settle, (taken,))
                timer.daemon = True
                self._timers = [*(t for t in self._timers if t.is_alive()), timer]
                timer.start()
        return len(taken)

    def _settle(self, cuts: list[culpable.Cut]) -> None:
        now = self._clock()  # antes de esperar turno: con Dispatcharr colgado la cola se alarga y el corte parecería viejo
        try:
            with self._turn:
                with self._lock:
                    recent = [c for _, c in self._recent]
                for text in lines(self._cfg, cuts, recent, now):
                    log.info("%s", text)
        except Exception as e:  # noqa: BLE001 - corre en su hilo: sin esto los cortes se perderían sin decir nada
            log.warning("%d cortes sin veredicto: %s", len(cuts), type(e).__name__)
        finally:
            with self._lock:
                self._waiting -= len(cuts)

    def close(self) -> None:
        with self._lock:
            for t in self._timers:
                t.cancel()


def _read(cfg: Config, *paths: str) -> list:
    """Lo que conteste Dispatcharr a cada ruta de su API; None donde no contesta."""
    def quiet(path: str) -> Callable[[], object]:
        def call() -> object:
            try:
                return admin_call(cfg, "GET", path)
            except UpstreamError:  # se cuenta abajo, en una sola línea
                return None
        return call
    found = parallel(*(quiet(p) for p in paths))
    if missing := sum(x is None for x in found):
        log.info("cortes: Dispatcharr no contestó a %d de %d consultas", missing, len(paths))
    return found


def _provider(stream: int | None, streams: object, accounts: object) -> str | None:
    account = next((x.get("m3u_account") for x in streams if isinstance(x, dict) and x.get("id") == stream), None) \
        if stream is not None and isinstance(streams, list) else None
    name = next((a.get("name") for a in accounts if isinstance(a, dict) and a.get("id") == account), None) \
        if account is not None and isinstance(accounts, list) else None
    return name if isinstance(name, str) else None


def lines(cfg: Config, cuts: list[culpable.Cut], recent: list[culpable.Cut], now: float) -> list[str]:
    """Las líneas del log (docs/api.md, «La caja negra»). Solo lee la API de Dispatcharr: no abre nada en el proveedor."""
    raw, status, accounts = _read(cfg, EVENTS, "/proxy/ts/status", "/api/m3u/accounts/")
    events = culpable.read_events(raw)
    live = status.get("channels") if isinstance(status, dict) else None
    channels = dict.fromkeys((c.channel for c in cuts), ({}, None))
    # Si no ha contestado a nada, preguntarle por cada canal solo gasta otro plazo entero en cada uno.
    for n in channels if (raw, status, accounts) != (None, None, None) else ():
        channel, streams = _read(cfg, f"/api/channels/channels/{n}/", f"/api/channels/channels/{n}/streams/")
        channels[n] = channel if isinstance(channel, dict) else {}, streams
    out = []
    for cut in cuts:
        channel, streams = channels[cut.channel]
        uuid = channel["uuid"] if isinstance(channel.get("uuid"), str) else None
        # Un canal que ya no está abierto es un estado vacío; None es que Dispatcharr no contestó.
        here = next((c for c in live if isinstance(c, dict) and c.get("channel_id") == uuid), {}) if isinstance(live, list) else None
        others = culpable.together(cut, recent)
        v = culpable.classify(cut, uuid, events, here, others, now)
        out.append("corte " + fields({
            "culpable": v.culprit, "motivo": v.reason,
            "inicio": datetime.fromtimestamp(cut.start, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "dur": round(cut.duration, 1),
            # Sin el nombre del canal: en los de eventos es el título del programa.
            "canal": cut.channel, "numero": num(channel.get("channel_number")),
            "origen": v.stream, "proveedor": _provider(v.stream, streams, accounts),
            "tipo": cut.type, "fin": cut.end, "via": cut.via, "fallo": cut.failure, "bufer": cut.buffer_s,
            "otros": len(others), "usuario": cut.user, "aparato": cut.device, "nombre": cut.name, "app": cut.kind, "version": cut.version,
        }))
    return out


def fields(values: dict[str, object]) -> str:
    """logfmt, que Loki separa solo. Lo que no se sabe va como `-`, para que las líneas sean iguales."""
    return " ".join(f"{k}={_value(v)}" for k, v in values.items())


def _value(v: object) -> str:
    if v is None or v == "":
        return "-"
    if isinstance(v, (int, float)):
        return f"{v:g}" if isinstance(v, float) else str(v)
    text = str(v)
    return text if text.isascii() and all(c.isalnum() or c in "._:-" for c in text) else json.dumps(text, ensure_ascii=False)


def _text(v: object, limit: int) -> str | None:
    return printable(v).strip()[:limit] or None if isinstance(v, str) else None


def cuts(cfg: Config, limiter: PasswordLimiter, good: GoodCredentials, ip: str, raw: bytes, box: Box) -> tuple[int, dict, str, str, str]:
    """El cupo de la ruta ya se miró antes de leer el cuerpo (Handler._answer, `gate`)."""
    parsed = parse_request(raw)
    if parsed is None:
        return 400, {"error": "peticion_invalida"}, "bad_request", "-", "-"
    username, password, device = parsed
    if not cfg.api_key:
        return 503, {"error": "no_configurado"}, "no_api_key", username, device
    if (denied := url_credentials(cfg, limiter, good, ip, username, password)) is not None:
        return (*denied, username, device)
    data = json.loads(raw)  # ya validado por parse_request
    items = data.get("cuts")
    if not isinstance(items, list) or not 0 < len(items) <= MAX_CUTS:
        return 400, {"error": "peticion_invalida"}, "bad_request", username, device
    who = {"user": username, "device": device, "name": _text(data.get("name"), 40), "version": _text(data.get("version"), 32),
           "kind": culpable.one_of(data.get("kind"), culpable.KINDS)}
    now = time.time()
    found = [c for x in items if (c := culpable.clean(x, now, **who)) is not None]
    if not found:
        return 400, {"error": "peticion_invalida"}, "bad_request", username, device
    n = box.add(found)
    return 200, {"accepted": n}, f"ok({n})", username, device
