"""
Control de conexion a internet durante el scraping (dic 2026).

Problema: un corte de internet hacia que cada busqueda en curso fallara con
net::ERR_NAME_NOT_RESOLVED y quedara registrada como "0 resultados" -- en
el Excel no se distinguia "no hubo avisos" de "no hubo conexion".

Comportamiento:
  1. Ante un error de navegacion con pinta de red, se PRUEBA la conexion
     (DNS + TCP a hosts publicos). Si hay conexion, el error era del sitio y
     se sigue como siempre (un reintento, ver BaseScraper._goto_with_retry).
  2. Si NO hay conexion, el hilo se pausa y reprueba cada POLL_SECONDS hasta
     que vuelva; al volver se reintenta la misma pagina, sin perder la
     busqueda. Los demas portales (otros hilos) que caen en el corte esperan
     la misma prueba (un solo hilo prueba a la vez, el resto hace fila).
  3. Si pasados MAX_WAIT_SECONDS (10 min) no vuelve, se declara la caida
     (aborted) y el estudio se detiene en vez de quedar colgado.

El tiempo en pausa se acumula en paused_total(): los plazos por keyword y
el tope de 30 min de la plantilla lo descuentan, para que un corte no se
coma el tiempo de busqueda.
"""
from __future__ import annotations

import logging
import socket
import threading
import time

logger = logging.getLogger("sivml.network")

MAX_WAIT_SECONDS = 10 * 60
POLL_SECONDS = 15
_PROBE_HOSTS = (("www.google.com", 443), ("www.cloudflare.com", 443), ("one.one.one.one", 443))

# Errores de Chromium/Playwright que pueden deberse a un corte de red.
_NETWORK_MARKERS = (
    "ERR_NAME_NOT_RESOLVED", "ERR_INTERNET_DISCONNECTED", "ERR_NETWORK_CHANGED",
    "ERR_CONNECTION_RESET", "ERR_CONNECTION_REFUSED", "ERR_CONNECTION_TIMED_OUT",
    "ERR_CONNECTION_CLOSED", "ERR_CONNECTION_ABORTED", "ERR_CONNECTION_FAILED",
    "ERR_ADDRESS_UNREACHABLE", "ERR_NETWORK_IO_SUSPENDED", "ERR_TIMED_OUT",
    "ERR_PROXY_CONNECTION_FAILED", "ERR_NAME_RESOLUTION_FAILED",
)


class NetworkUnavailable(RuntimeError):
    """Sin conexion a internet por mas de MAX_WAIT_SECONDS."""


_lock = threading.Lock()
_state_lock = threading.Lock()
_paused_total = 0.0
_aborted = threading.Event()


def looks_like_network_error(exc: BaseException) -> bool:
    msg = str(exc)
    return any(m in msg for m in _NETWORK_MARKERS)


def is_online(timeout: float = 4.0) -> bool:
    """True si al menos un host publico resuelve por DNS y acepta conexion TCP."""
    for host, port in _PROBE_HOSTS:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


def paused_total() -> float:
    with _state_lock:
        return _paused_total


def _add_paused(seconds: float) -> None:
    global _paused_total
    with _state_lock:
        _paused_total += seconds


def aborted() -> bool:
    return _aborted.is_set()


def reset() -> None:
    """Al iniciar un estudio: olvida una caida declarada en un estudio anterior."""
    _aborted.clear()


def wait_until_online(max_wait: float | None = None, poll: float | None = None,
                      log: logging.Logger | None = None) -> bool:
    """
    Bloquea hasta que haya conexion (True) o hasta max_wait (False, y queda
    declarada la caida). Si ya se declaro la caida, devuelve False al tiro.
    """
    log = log or logger
    max_wait = MAX_WAIT_SECONDS if max_wait is None else max_wait
    poll = POLL_SECONDS if poll is None else poll
    with _lock:  # un solo hilo prueba; los demas esperan su resultado
        if _aborted.is_set():
            return False
        if is_online():
            return True
        started = time.monotonic()
        log.warning(f"[SIN CONEXION] Internet caido -- scraping en pausa, se reprueba cada "
                    f"{poll:.0f}s (maximo {max_wait / 60:.0f} min)")
        try:
            while time.monotonic() - started < max_wait:
                time.sleep(poll)
                if is_online():
                    log.warning(f"[CONEXION OK] Internet de vuelta tras "
                                f"{time.monotonic() - started:.0f}s -- se retoma el scraping")
                    return True
            _aborted.set()
            log.error(f"[SIN CONEXION] {max_wait / 60:.0f} min sin internet -- se detiene el estudio")
            return False
        finally:
            _add_paused(time.monotonic() - started)
