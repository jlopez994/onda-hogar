"""Los informes de fallo de las apps: al log, sin contraseñas."""
import json
import logging
import re
import secrets

from onda.comun.acceso import PasswordLimiter, RateLimiter, as_user, printable
from onda.comun.ajustes import Config

log = logging.getLogger("onda-home")

MAX_REPORT_LINES = 3000
MAX_REPORT_LINE = 2000


def report(cfg: Config, limiter: PasswordLimiter, report_limiter: RateLimiter | None, ip: str, raw: bytes) -> tuple[int, dict, str, str, str]:
    """Informe de la app (resumen, último cierre y su log) al log del servicio, una línea por línea: se busca por la ref."""
    def act(c: Config, user: str) -> tuple[dict, str]:
        data = json.loads(raw)  # ya validado por parse_request
        password = data["password"]
        ref = secrets.token_hex(4)
        log.info("report ref=%s user=%s version=%s", ref, user, json.dumps(printable(str(data.get("version", "-")))[:32]))
        for part in ("summary", "crash", "log"):
            text = data.get(part)
            if isinstance(text, str):
                for line in text.splitlines()[-MAX_REPORT_LINES:]:
                    log.info("report ref=%s %s| %s", ref, part, _redact(printable(line), password)[:MAX_REPORT_LINE])
        return {"ref": ref}, f"ok(ref={ref})"
    return as_user(cfg, limiter, report_limiter, ip, raw, act, admin=False)


# Las URL de Xtream llevan la contraseña: /live/<usuario>/<contraseña>/… o ?password=…
_XC_SECRET = re.compile(r"(/(?:live|movie|series|timeshift)/[^/\s]+/)[^/\s]+(?=/)|(password=)[^&\s]+")


def _redact(text: str, password: str) -> str:
    """El log lo lee más gente que el usuario: fuera su contraseña y la de cualquier URL de Xtream."""
    # Una contraseña muy corta taparía medio log; la de las URL la quita el patrón igualmente.
    plain = text.replace(password, "***") if len(password) >= 4 else text
    return _XC_SECRET.sub(lambda m: (m.group(1) or m.group(2)) + "***", plain)
