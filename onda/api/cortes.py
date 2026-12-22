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
from onda.comun.acceso import GoodCredentials, RateLimiter, parse_request, printable, url_credentials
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
        self._recent: list[tuple[float, culpable.Cut]] = []  # (llegada, corte)
        self._timers: set[threading.Timer] = set()

    def add(self, cuts: list[culpable.Cut]) -> int:
        """Los apunta y programa su veredicto; devuelve cuántos ha aceptado (sin repetidos ni lo que pasa del tope)."""
        now, taken = self._clock(), 0
        with self._lock:
            self._recent = [(t, c) for t, c in self._recent if now - t < KEPT][-MAX_KEPT:]
            for cut in cuts:
                mine = [c for t, c in self._recent if (c.user, c.device) == (cut.user, cut.device) and now - t < DEVICE_WINDOW]
                if len(mine) >= MAX_PER_DEVICE or len(self._timers) >= MAX_WAITING or any(culpable.same(cut, c) for c in mine):
                    continue
                self._recent = [*self._recent, (now, cut)]
                timer = threading.Timer(self._cfg.cuts_wait, self._settle, (cut,))
                timer.daemon = True
                self._timers = {t for t in self._timers if t.is_alive()} | {timer}
                timer.start()
                taken += 1
        return taken

    def _settle(self, cut: culpable.Cut) -> None:
        try:
            with self._lock:
                recent = [c for _, c in self._recent]
            log.info("%s", line(self._cfg, cut, recent, self._clock()))
        except Exception as e:  # noqa: BLE001 - corre en su hilo: sin esto el corte se perdería sin decir nada
            log.warning("corte sin veredicto canal=%d: %s", cut.channel, type(e).__name__)

    def close(self) -> None:
        with self._lock:
            for t in self._timers:
                t.cancel()


def _quiet(cfg: Config, path: str) -> Callable[[], object]:
    def call() -> object:
        try:
            return admin_call(cfg, "GET", path)
        except UpstreamError:  # lo cuenta line(), una vez por corte
            return None
    return call


def _provider(stream: int | None, streams: object, accounts: object) -> str | None:
    account = next((x.get("m3u_account") for x in streams if isinstance(x, dict) and x.get("id") == stream), None) \
        if stream is not None and isinstance(streams, list) else None
    name = next((a.get("name") for a in accounts if isinstance(a, dict) and a.get("id") == account), None) \
        if account is not None and isinstance(accounts, list) else None
    return name if isinstance(name, str) else None


def line(cfg: Config, cut: culpable.Cut, recent: list[culpable.Cut], now: float) -> str:
    """La línea del log (docs/api.md, «La caja negra»). Solo lee la API de Dispatcharr: no abre nada en el proveedor."""
    base = f"/api/channels/channels/{cut.channel}/"
    channel, streams, accounts, status, raw = parallel(*(_quiet(cfg, p) for p in (
        base, f"{base}streams/", "/api/m3u/accounts/", "/proxy/ts/status", EVENTS)))
    if missing := sum(x is None for x in (channel, streams, accounts, status, raw)):
        log.info("corte canal=%d: Dispatcharr no contestó a %d de 5 consultas", cut.channel, missing)
    channel = channel if isinstance(channel, dict) else {}
    uuid = channel["uuid"] if isinstance(channel.get("uuid"), str) else None
    live = status.get("channels") if isinstance(status, dict) else None
    # Un canal que ya no está abierto es un estado vacío; None es que Dispatcharr no contestó.
    here = None if live is None else next((c for c in live if isinstance(c, dict) and c.get("channel_id") == uuid), {})
    others = culpable.together(cut, recent)
    v = culpable.classify(cut, uuid, culpable.read_events(raw), here, others, now)
    return "corte " + fields({
        "culpable": v.culprit, "motivo": v.reason,
        "inicio": datetime.fromtimestamp(cut.start, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "dur": round(cut.duration, 1),
        # Sin el nombre del canal: en los de eventos es el título del programa.
        "canal": cut.channel, "numero": num(channel.get("channel_number")),
        "origen": v.stream, "proveedor": _provider(v.stream, streams, accounts),
        "tipo": cut.type, "fin": cut.end, "via": cut.via, "fallo": cut.failure, "bufer": cut.buffer_s,
        "otros": len(others), "usuario": cut.user, "aparato": cut.device, "nombre": cut.name, "app": cut.kind, "version": cut.version,
    })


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


def cuts(cfg: Config, limiter: RateLimiter, good: GoodCredentials, ip: str, raw: bytes, box: Box) -> tuple[int, dict, str, str, str]:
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
