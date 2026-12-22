"""
Corrida semanal automatica de las 4 plantillas fijas + subida a Google
Drive. Disparado por la Tarea Programada de Windows los lunes (ver
scripts/install_weekly_task.py) -- tambien invocable a mano desde el boton
"Probar ahora" del dashboard (dashboard/app.py::page_mis_plantillas), o
desde linea de comandos: `python weekly_run.py`.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).parent

# La Tarea Programada de Windows arranca python.exe con cwd=%SystemRoot%\System32
# salvo que se configure lo contrario -- sqlite:///sivml.db (database/session.py)
# es una ruta RELATIVA que necesita cwd=sivml/. Debe ejecutarse ANTES de
# importar nada que toque database.session (crea el engine al importarse).
# Es un no-op cuando ya se corre desde sivml/ (dashboard, pytest, CLI).
if Path.cwd() != ROOT:
    os.chdir(ROOT)

from config.settings import ScraperConfig, StudyConfig
from database import repository as repo
from database.session import SessionLocal, init_db
from exports.consolidated_exporter import export_consolidated
from exports.excel_exporter import export_study_to_excel
from processing.consolidation import consolidate_study
from integrations import google_drive
from scrapers import network_guard
from processing.deduplicator import run_exact_dedup
import study_runner

logger = logging.getLogger("sivml.weekly_run")

# Limite duro por plantilla: si una busqueda (sobre todo LinkedIn, con
# contexto fresco por keyword) se alarga, no debe arrastrar toda la corrida
# por horas -- a los 15 min se pide detener (mismo mecanismo que el boton
# "Detener" del dashboard: stop_requested, revisado entre cada
# keyword/ciudad -- el corte real puede caer uno o dos minutos despues de
# los 15, nunca horas). Si execute_study() no alcanzo a exportar el Excel
# por haberse detenido a mitad de camino, se exporta a mano con lo que ya
# se encontro hasta ese punto -- confirmado en vivo (backfill 2026-10-03,
# 8/8 plantillas cortadas limpio con Excel parcial).
#
# Subido de 15 a 30 min (dic 2026) para las plantillas de las maestrias
# nuevas, que tienen muchas mas keywords (hasta ~20) por plantilla.
PER_TEMPLATE_TIMEOUT_SECONDS = 30 * 60

# Plantillas con search_type (maestrias nuevas): el tope sigue siendo de 30
# min por plantilla (pedido explicito del usuario, dic 2026), pero dentro de
# ese tope cada keyword recibe el MISMO tiempo por portal (repartido entre
# ciudades, ver scraping._keyword_deadline) y al vencer se pasa a la
# siguiente -- asi todas las keywords se buscan, en vez de que el corte de
# los 30 min deje sin tocar las ultimas. Los portales corren en paralelo,
# por lo que cada portal dispone de los 30 min para su lista de keywords:
#   tiempo por keyword = (30 min - cierre 3 - completado 6) / n_keywords, max 180 s.
# Con 22 keywords -> ~57 s; con 19 -> ~66 s; con 3 (generales) -> 180 s.
# 180 s medido en vivo (dic 2026, Lima, 5 portales): LinkedIn, el mas lento,
# tarda 130-170 s por keyword en las 5 ciudades; mas tiempo no aporta.
KEYWORD_BUDGET_MAX_SECONDS = 180
# Reserva para que la ultima busqueda en curso termine, cerrar navegadores y
# exportar antes de que el timer de 30 min pida detener el estudio.
TEMPLATE_CLOSE_MARGIN_SECONDS = 3 * 60
# Fase de completado por portal (scraping._backfill_details): abre el detalle
# de los avisos relevantes que quedaron sin descripcion, para poder leer sus
# requisitos (maestria). LinkedIn: ~3-5 s por detalle -> ~70-120 avisos.
DETAIL_BACKFILL_SECONDS = 6 * 60


def template_timeout_seconds(tpl) -> int:
    """Tope de tiempo de la plantilla: 30 min para todas."""
    return PER_TEMPLATE_TIMEOUT_SECONDS


def keyword_budget_seconds(tpl) -> float | None:
    """Tiempo por keyword y por portal. Sin search_type: None (sin reparto)."""
    if not getattr(tpl, "search_type", None) or not tpl.keywords:
        return None
    available = PER_TEMPLATE_TIMEOUT_SECONDS - TEMPLATE_CLOSE_MARGIN_SECONDS - DETAIL_BACKFILL_SECONDS
    return float(min(KEYWORD_BUDGET_MAX_SECONDS, available / len(tpl.keywords)))


class _PauseAwareTimer:
    """
    Como threading.Timer, pero el tiempo que el scraping paso en pausa por un
    corte de internet (network_guard.paused_total) no cuenta para el tope:
    30 min de BUSQUEDA real, no de reloj.
    """

    def __init__(self, seconds: float, fn, args=(), poll: float = 5.0):
        self._seconds, self._fn, self._args, self._poll = seconds, fn, args, poll
        self._cancel = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def cancel(self) -> None:
        self._cancel.set()

    def _run(self) -> None:
        started, paused0 = time.monotonic(), network_guard.paused_total()
        while not self._cancel.wait(self._poll):
            busy = time.monotonic() - started - (network_guard.paused_total() - paused0)
            if busy >= self._seconds:
                self._fn(*self._args)
                return


def _request_stop_after_timeout(study_id: str) -> None:
    s = SessionLocal()
    try:
        repo.request_stop(s, study_id)
        logger.info(f"Limite de tiempo de la plantilla alcanzado -- solicitando detener estudio {study_id}")
    finally:
        s.close()
# OAuth client (Desktop app), NO cuenta de servicio -- las cuentas de
# servicio no pueden subir archivos a una carpeta de Drive personal
# (confirmado en vivo: sin cuota de almacenamiento propia). El token
# generado tras la primera autorizacion se guarda junto a este archivo
# como google_oauth_token.json (ver integrations/google_drive.py).
CREDENTIALS_PATH = ROOT / "credentials" / "google_oauth_client.json"

# Evita corridas duplicadas superpuestas: el disparador de respaldo dispara
# cada 6 horas (scripts/install_weekly_task.py), pero una corrida real puede
# tardar horas (visto en vivo: 1-3+ horas) -- _needs_catchup_run() solo se
# vuelve False cuando la corrida TERMINA, asi que sin este lock, un disparo
# del respaldo mientras la primera corrida sigue en curso lanzaria OTRA
# corrida completa en paralelo (mismo riesgo si "Probar ahora" se usa
# mientras la Tarea Programada ya esta corriendo).
#
# El lock guarda el PID del proceso que lo tomo. Para decidir si un lock
# esta "vivo" o "abandonado" se revisa si ese PID sigue corriendo de
# verdad (psutil.pid_exists) -- NO un limite de tiempo fijo: una corrida
# real y lenta (6+ horas, ej. muchas ciudades/keywords en LinkedIn) no
# deberia confundirse con un proceso muerto solo por tardar. Si el PID ya
# no existe (el proceso murio sin limpiar -- crash, lo mataron, apagon),
# el lock se trata como abandonado y se toma de todos modos -- mismo
# principio que el "estudio colgado" de gotcha #13 del proyecto.
_LOCK_PATH = ROOT / ".weekly_run.lock"


def _acquire_lock() -> bool:
    if _LOCK_PATH.exists():
        try:
            held_by_pid = int(_LOCK_PATH.read_text(encoding="utf-8").strip())
        except (ValueError, OSError):
            held_by_pid = None
        if held_by_pid is not None:
            import psutil
            if psutil.pid_exists(held_by_pid):
                return False
    _LOCK_PATH.write_text(str(os.getpid()), encoding="utf-8")
    return True


def _release_lock() -> None:
    try:
        _LOCK_PATH.unlink()
    except FileNotFoundError:
        pass


def _needs_catchup_run(settings) -> bool:
    """
    True si la automatizacion no ha corrido todavia esta semana (semana =
    desde el lunes mas reciente, inclusive). Usado por main() para que el
    disparador de respaldo (scripts/install_weekly_task.py, tarea
    SIVML_CorridaSemanal_Catchup) se ponga al dia sin duplicar trabajo si
    dispara varias veces en la misma semana, y sin interferir con la Tarea
    Programada principal de los lunes 7am (si esa ya corrio, el disparador
    de respaldo no hace nada esa semana).

    No se usa dentro de run_weekly_automation() a proposito: el boton
    "Probar ahora" del dashboard llama run_weekly_automation() directamente
    y SIEMPRE debe poder forzar una corrida, sin importar si ya corrio esta
    semana.

    La tarea de respaldo dispara cada 6 horas (no "al iniciar sesion" ni
    "al arrancar la PC": esos tipos de disparador tambien exigen permisos
    de admin para crearlos, confirmado en vivo con ambos; tampoco se apaga
    tras correr -- necesitaria algo igual de confiable para prenderla de
    nuevo el lunes, y no existe sin admin, ver install_weekly_task.py) --
    este chequeo es lo que evita que se repita el trabajo cada 6h una vez
    que ya corrio esa semana; en el caso comun (ya corrio) la tarea abre
    la BD, revisa una fecha y sale, practicamente gratis.
    """
    if settings.last_run_at is None:
        return True
    today = date.today()
    most_recent_monday = today - timedelta(days=today.weekday())
    return settings.last_run_at.date() < most_recent_monday


def _rotated_keywords(tpl) -> list[str]:
    """
    Plantillas con search_type: cada corrida empieza por una keyword distinta
    (rota segun run_count). Si el limite de 30 min corta la corrida, las
    keywords que quedaron sin buscar van primero la proxima vez -- a lo
    largo de las semanas se cubren todas, en vez de siempre las primeras.
    Plantillas sin search_type quedan exactamente igual que antes.
    """
    kws = list(tpl.keywords)
    if not getattr(tpl, "search_type", None) or not kws:
        return kws
    k = (tpl.run_count or 0) % len(kws)
    return kws[k:] + kws[:k]


def _build_cfg_from_template(tpl, date_from: date, date_to: date) -> StudyConfig:
    return StudyConfig(
        study_name=f"{tpl.name} ({date_from} / {date_to})",
        academic_program=tpl.academic_program,
        keywords=_rotated_keywords(tpl),
        search_type=getattr(tpl, "search_type", None),
        cities=tpl.cities,
        portals=tpl.portals,
        date_from=date_from,
        date_to=date_to,
        scraper=ScraperConfig(
            delay_range=(tpl.delay_min, tpl.delay_max),
            max_pages=tpl.max_pages,
            headless=tpl.headless,
            keyword_budget_seconds=keyword_budget_seconds(tpl),
            detail_backfill_seconds=DETAIL_BACKFILL_SECONDS if getattr(tpl, "search_type", None) else None,
        ),
    )


def run_weekly_automation() -> dict:
    """
    Ejecuta las plantillas configuradas en AutomationSettings (secuencial,
    una por una) y sube los Excel resultantes a Drive. Devuelve un resumen
    usado tanto por main() (log) como por el boton "Probar ahora" del
    dashboard (muestra el resultado al usuario):

        {
            "ran": bool,   # False si la automatizacion esta desactivada o ya hay otra corrida en progreso
            "results": [(template_name, study_id|None, excel_path|None, error|None), ...],
            "upload": UploadResult | None,
            "message": str,
        }

    Protegido con un lock de archivo (ver _acquire_lock) para que no se
    superpongan dos corridas si el disparador de respaldo (cada 6h)
    dispara mientras una corrida anterior todavia esta en progreso, o si
    "Probar ahora" se usa mientras la Tarea Programada ya esta corriendo.
    """
    if not _acquire_lock():
        logger.info("Ya hay una corrida en progreso (lock activo), no se hace nada.")
        return {
            "ran": False, "results": [], "upload": None,
            "message": "Ya hay una corrida en progreso (lock activo).",
        }
    try:
        return _run_weekly_automation_locked()
    finally:
        _release_lock()


def _run_weekly_automation_locked() -> dict:
    init_db()
    session = SessionLocal()
    try:
        settings = repo.get_automation_settings(session)
        if not settings.enabled:
            logger.info("Automatizacion desactivada, no se hace nada.")
            return {"ran": False, "results": [], "upload": None, "message": "Automatizacion desactivada."}

        try:
            today = date.today()
            date_from, date_to = today - timedelta(days=7), today
            template_ids = json.loads(settings.template_ids_json)

            results: list[tuple[str, str | None, Path | None, str | None]] = []
            consolidated_programs: set[str] = set()
            for tid in template_ids:
                tpl = None
                try:
                    tpl = repo.get_template(session, tid)
                    if tpl is None:
                        results.append((f"[plantilla id {tid} no encontrada]", None, None, "plantilla eliminada"))
                        continue
                    # Sin internet no tiene sentido arrancar: se espera hasta 10
                    # min; si no vuelve, la plantilla queda como fallida por red
                    # (en vez de correr y registrar todo en 0).
                    network_guard.reset()
                    if not network_guard.wait_until_online(log=logger):
                        results.append((tpl.name, None, None, "sin conexion a internet (10 min)"))
                        continue
                    cfg = _build_cfg_from_template(tpl, date_from, date_to)
                    study = repo.create_study(session, cfg, status="running", dry_run=False)
                    repo.mark_template_used(session, tpl.id)

                    timer = _PauseAwareTimer(template_timeout_seconds(tpl), _request_stop_after_timeout, args=(study.id,))
                    timer.start()
                    try:
                        excel_path = study_runner.execute_study(cfg, study.id, dry_run=False)
                    finally:
                        timer.cancel()

                    # execute_study() se salta el export si el estudio se
                    # detuvo a mitad de camino (status "stopped", no
                    # "completed") -- aqui SI queremos el Excel con lo que
                    # se alcanzo a encontrar antes del limite de tiempo.
                    if excel_path is None:
                        raw_total = len(repo.get_raw_jobs_for_study(session, study.id))
                        if raw_total > 0:
                            stats = run_exact_dedup(session, study.id)
                            if stats["jobs_created"] > 0:
                                excel_path = export_study_to_excel(session, study.id, output_dir=study_runner.OUTPUT_DIR)
                                logger.info(f"{tpl.name}: export manual tras corte por tiempo -> {excel_path}")

                    # Registro unico entre corridas (flujo semanal de avisos
                    # nuevos). Un fallo aqui NUNCA tumba la corrida normal:
                    # el Excel de la plantilla ya se genero arriba.
                    if tpl.search_type:
                        try:
                            c = consolidate_study(session, study.id, tpl.academic_program, tpl.search_type)
                            consolidated_programs.add(tpl.academic_program)
                            logger.info(f"{tpl.name}: consolidado -> {c}")
                        except Exception:
                            session.rollback()
                            logger.exception(f"{tpl.name}: error consolidando (se sigue con la corrida)")

                    results.append((tpl.name, study.id, excel_path, None))
                except Exception as exc:
                    session.rollback()
                    tpl_name = tpl.name if tpl is not None else f"[plantilla id {tid}]"
                    logger.exception(f"Error corriendo plantilla {tpl_name}")
                    results.append((tpl_name, None, None, str(exc)))

            excel_paths = [r[2] for r in results if r[2] is not None]
            # Excel consolidado por maestria (acumulado desde la semana 1),
            # se sube a la misma carpeta de Drive que los Excel por corrida.
            for program in sorted(consolidated_programs):
                try:
                    excel_paths.append(export_consolidated(session, program, study_runner.OUTPUT_DIR))
                except Exception:
                    logger.exception(f"Error exportando consolidado de {program}")
            upload_result = None
            if not excel_paths:
                upload_note = "Sin Excel generados, no se subio nada a Drive."
            elif not settings.drive_folder_id:
                upload_note = "Sin carpeta de Drive configurada, no se subio nada."
            elif not CREDENTIALS_PATH.exists():
                upload_note = (
                    f"Archivo de credenciales OAuth no encontrado en {CREDENTIALS_PATH} "
                    "-- crea un 'OAuth client ID' (Desktop app) en Google Cloud Console "
                    "y guardalo ahi."
                )
            else:
                try:
                    upload_result = google_drive.upload_files_to_dated_folder(
                        credentials_path=str(CREDENTIALS_PATH),
                        parent_folder_id=settings.drive_folder_id,
                        date_str=today.isoformat(),
                        file_paths=excel_paths,
                    )
                    upload_note = f"Subidos {len(upload_result.uploaded)}/{len(excel_paths)} archivos a Drive."
                    if upload_result.failed:
                        upload_note += f" {len(upload_result.failed)} fallaron."
                except Exception as exc:
                    logger.exception("Error subiendo a Drive")
                    upload_note = f"Error subiendo a Drive: {exc}"

            n_ok = sum(1 for r in results if r[3] is None)
            upload_ok = (not excel_paths) or (upload_result is not None and not upload_result.failed)
            if n_ok == 0:
                status = "failed"
            elif n_ok == len(results) and upload_ok:
                status = "success"
            else:
                status = "partial"

            message = f"{n_ok}/{len(results)} plantillas OK. {upload_note}"
            repo.record_automation_run(session, status=status, message=message)

            return {"ran": True, "results": results, "upload": upload_result, "message": message}
        except Exception as outer_exc:
            logger.exception("Fallo inesperado en run_weekly_automation")
            repo.record_automation_run(session, status="failed", message=f"Error inesperado: {outer_exc}")
            raise
    finally:
        session.close()


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(ROOT / "sivml_weekly_run.log", encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )

    init_db()
    session = SessionLocal()
    try:
        settings = repo.get_automation_settings(session)
        if not _needs_catchup_run(settings):
            logger.info("Ya corrio esta semana, no se hace nada (disparador de las 7am o de respaldo repetido).")
            return 0
    finally:
        session.close()

    summary = run_weekly_automation()
    logger.info(summary["message"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
