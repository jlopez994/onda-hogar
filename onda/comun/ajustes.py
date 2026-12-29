"""La configuración del servidor: todo sale del entorno (README.md) y se valida al arrancar."""
import os
import urllib.parse
from dataclasses import dataclass


@dataclass(frozen=True)
class Config:
    dispatcharr_url: str = "http://dispatcharr:9191"
    # La pone la imagen al construirse; las apps la enseñan en Ajustes.
    version: str = "dev"
    port: int = 8080
    rate_max: int = 5
    # Por cuenta, sumando todas las IP desde las que aún no ha entrado.
    rate_user_max: int = 10
    rate_window: float = 60.0
    # Los fallos de credenciales tardan al menos esto: iguala usuario inexistente y contraseña mala.
    fail_delay: float = 1.0
    upstream_timeout: float = 5.0
    # Clave de API de un admin de Dispatcharr: la sesión HLS es de quien la abrió y solo un admin puede cortar la de otro.
    api_key: str = ""
    # release se llama en cada cambio de canal emitiendo: límite propio y holgado (los fallos cuentan en el de contraseñas).
    release_max: int = 60
    # now (pantalla de depuración) con su propio contador: si gastara el de release, los cortes al zapear fallarían.
    now_max: int = 60
    report_max: int = 6
    # cortes: cada app manda como mucho uno por minuto, con varios dentro.
    cuts_max: int = 20
    # Antes de decidir el culpable de un corte: Dispatcharr apunta un origen caído al acabar sus reintentos.
    cuts_wait: float = 45.0
    # sources con su cupo, no el de now: la pantalla de depuración consulta now cada pocos segundos.
    sources_max: int = 60
    # Cambiar de origen reconecta el canal para todos los que lo ven: pocos por minuto.
    source_max: int = 10
    # Plazo total de una petición y conexiones simultáneas: el timeout de socket es por lectura y un goteo lo alarga sin fin.
    request_deadline: float = 15.0
    max_connections: int = 64
    # Las de una sola IP (o /64): una casa con varias teles y móviles no llega; un abuso no se lo queda todo.
    max_connections_per_ip: int = 16
    # Diferido: una subcarpeta por sesión, y cada sesión es una conexión al proveedor.
    timeshift_dir: str = "/var/onda/timeshift"
    timeshift_max_sessions: int = 4
    ffmpeg: str = "ffmpeg"
    # Como la app: salir y volver antes de 5 min sigue donde estaba; mientras, la sesión ocupa una conexión del proveedor.
    timeshift_idle: float = 300.0
    # Sin sitio, una sesión que lleva esto sin peticiones (app cerrada a la fuerza, sin red) cede su plaza.
    timeshift_evict_after: float = 45.0
    timeshift_wait: float = 15.0
    timeshift_start_timeout: float = 20.0
    timeshift_restart_delay: float = 2.0
    # Tope de disco del diferido: al pasarlo se cierra la sesión que más ocupa.
    timeshift_max_bytes: int = 4 * 2**30
    # Ventanas pequeñas recodificadas a la vez (reducido.py): cada una es un núcleo de CPU más o menos.
    reduced_max: int = 2
    # Sin leer: el reproductor de la ventana pausada deja de pedir con unos segundos guardados; más que eso, se fue.
    reduced_write_timeout: float = 60.0
    recordings_max: int = 60
    record_max: int = 20
    # Programadas pendientes de empezar por usuario.
    record_pending_max: int = 20
    # Caché del HLS rehecho de las grabaciones terminadas: una de 2 h en 1080p son ~5 GB.
    grabaciones_dir: str = "/var/onda/grabaciones"
    grabaciones_max_bytes: int = 14 * 2**30
    # Cada cuánto se borra lo temporal caducado (reglas.py).
    rules_every: float = 600.0
    # Lo grabado con un aviso se borra solo estas horas después de acabar su evento.
    rules_keep_hours: float = 3.0
    # Lo grabado a mano se borra estos días después de acabar; 0 = nunca.
    recordings_keep_days: float = 0.0
    # La tele llama en bucle (espera de remote_wait s) y además en cada cambio; el móvil lista cada pocos segundos.
    remote_max: int = 240
    remote_wait: float = 10.0
    # Organizador (organizador.py): sin su carpeta escribible no arranca. La hora es UTC.
    organizer: bool = True
    organizer_dir: str = "/var/onda/organizador"
    organizer_config: str = "/etc/onda/organizador.toml"
    organizer_hour: int = 4
    # La app lo consulta al abrir «Servidor» y cada pocos segundos mientras ordena.
    organizer_max: int = 30

    @classmethod
    def from_env(cls) -> "Config":
        env = os.environ
        url = env.get("DISPATCHARR_URL", cls.dispatcharr_url)
        # urllib también abre file:// y otros esquemas: solo http(s) hacia Dispatcharr.
        if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            raise SystemExit(f"DISPATCHARR_URL tiene que empezar por http:// o https:// (es {url!r})")
        return cls(
            dispatcharr_url=url.rstrip("/"),
            version=env.get("ONDA_VERSION") or cls.version,
            port=_int(env, "PORT", cls.port),
            rate_max=_int(env, "RATE_MAX", cls.rate_max),
            rate_user_max=_int(env, "RATE_USER_MAX", cls.rate_user_max),
            rate_window=_float(env, "RATE_WINDOW", cls.rate_window),
            fail_delay=_float(env, "FAIL_DELAY", cls.fail_delay),
            upstream_timeout=_float(env, "UPSTREAM_TIMEOUT", cls.upstream_timeout),
            api_key=env.get("DISPATCHARR_API_KEY", cls.api_key),
            release_max=_int(env, "RELEASE_MAX", cls.release_max),
            now_max=_int(env, "NOW_MAX", cls.now_max),
            report_max=_int(env, "REPORT_MAX", cls.report_max),
            cuts_max=_int(env, "CORTES_MAX", cls.cuts_max),
            sources_max=_int(env, "SOURCES_MAX", cls.sources_max),
            source_max=_int(env, "SOURCE_MAX", cls.source_max),
            request_deadline=_float(env, "REQUEST_DEADLINE", cls.request_deadline),
            max_connections=_int(env, "MAX_CONNECTIONS", cls.max_connections),
            max_connections_per_ip=_int(env, "MAX_CONNECTIONS_PER_IP", cls.max_connections_per_ip),
            timeshift_dir=env.get("TIMESHIFT_DIR", cls.timeshift_dir),
            timeshift_max_sessions=_int(env, "TIMESHIFT_MAX_SESSIONS", cls.timeshift_max_sessions),
            timeshift_idle=_float(env, "TIMESHIFT_IDLE", cls.timeshift_idle),
            recordings_max=_int(env, "RECORDINGS_MAX", cls.recordings_max),
            record_max=_int(env, "RECORD_MAX", cls.record_max),
            record_pending_max=_int(env, "RECORD_PENDING_MAX", cls.record_pending_max),
            grabaciones_dir=env.get("GRABACIONES_DIR", cls.grabaciones_dir),
            timeshift_max_bytes=_gib(env, "TIMESHIFT_MAX_GB", cls.timeshift_max_bytes),
            reduced_max=_int(env, "REDUCED_MAX", cls.reduced_max),
            grabaciones_max_bytes=_gib(env, "GRABACIONES_MAX_GB", cls.grabaciones_max_bytes),
            rules_every=_float(env, "RULES_EVERY", cls.rules_every),
            rules_keep_hours=_float(env, "RULES_KEEP_HOURS", cls.rules_keep_hours),
            recordings_keep_days=_nonneg(env, "RECORDINGS_KEEP_DAYS", cls.recordings_keep_days),
            remote_max=_int(env, "REMOTE_MAX", cls.remote_max),
            remote_wait=_float(env, "REMOTE_WAIT", cls.remote_wait),
            organizer=env.get("ORGANIZADOR", "1").strip().lower() not in ("0", "no", "false", "off"),
            organizer_dir=env.get("ORGANIZADOR_DIR", cls.organizer_dir),
            organizer_config=env.get("ORGANIZADOR_CONFIG", cls.organizer_config),
            organizer_hour=_hour(env, "ORGANIZADOR_HORA", cls.organizer_hour),
        )


def _int(env, name: str, default: int) -> int:
    try:
        return int(env.get(name, default))
    except ValueError:
        raise SystemExit(f"{name} tiene que ser un número entero (es {env.get(name)!r})") from None


def _float(env, name: str, default: float) -> float:
    try:
        return float(env.get(name, default))
    except ValueError:
        raise SystemExit(f"{name} tiene que ser un número (es {env.get(name)!r})") from None


def _nonneg(env, name: str, default: float) -> float:
    value = _float(env, name, default)
    if not value >= 0:  # también NaN
        raise SystemExit(f"{name} no puede ser negativo (es {env.get(name)!r})")
    return value


def _hour(env, name: str, default: int) -> int:
    value = env.get(name, str(default)).strip()
    if not (value.isdigit() and int(value) < 24):
        raise SystemExit(f"{name} tiene que ser una hora de 0 a 23 (es {value!r})")
    return int(value)


def _gib(env, name: str, default: int) -> int:
    """Un tope de disco en GiB (admite decimales); sin la variable, `default` en bytes."""
    if name not in env:
        return default
    value = _nonneg(env, name, 0)
    if value <= 0:
        raise SystemExit(f"{name} tiene que ser mayor que 0")
    return int(value * 2**30)
