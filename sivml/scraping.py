"""
Orquestador de scraping — sin dependencia de Click.
Importado por cli/commands.py y dashboard/app.py por igual.

Caracteristicas:
- Contexto de navegador fresco por keyword para portales con anti-bot (Indeed, LinkedIn)
- Ejecucion paralela de portales independientes usando threads
- Salto automatico de portales inactivos (Laborum, Jooble sin API key)
"""
from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace as dc_replace
from typing import Callable

from config.settings import StudyConfig
from database import repository as repo

logger = logging.getLogger("sivml.scraping")

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# Lock para escrituras en DB cuando hay ejecucion paralela
_db_lock = threading.Lock()

# Si a una ciudad le tocan menos de estos segundos del tiempo de su keyword,
# no vale la pena ni abrir la busqueda: se registra como omitida.
_MIN_CITY_SECONDS = 5.0


def _keyword_deadline(cfg: StudyConfig, scraper_cls) -> float | None:
    """
    Tiempo equitativo por keyword (cfg.scraper.keyword_budget_seconds): cada
    keyword recibe el MISMO tiempo en cada portal; al vencer, se pasa a la
    siguiente keyword en vez de seguir con la misma. None = sin limite
    (comportamiento anterior). Talento Peru queda exento: su costo es un
    recorrido unico que luego sirve a todas las keywords.
    """
    budget = getattr(cfg.scraper, "keyword_budget_seconds", None)
    if not budget or getattr(scraper_cls, "exempt_from_keyword_budget", False):
        return None
    return time.time() + budget


# Tiempo que se le reserva a cada ciudad que todavia falta dentro de una
# keyword. Medido en vivo (dic 2026): una busqueda sin resultados en LinkedIn
# (contexto fresco) toma ~15 s; Computrabajo/Bumeran/Indeed, 2-20 s.
_CITY_RESERVE_SECONDS = 25.0
# Con poco tiempo por keyword (plantillas de ~20 keywords en 30 min -> ~75 s)
# una reserva fija de 25 s x 4 ciudades se comeria todo y Lima quedaria con
# una parte igual (~15 s). La reserva se limita al 10% del tiempo de la keyword.
_CITY_RESERVE_FRACTION = 0.10


def _city_reserve(cfg: StudyConfig) -> float:
    budget = getattr(cfg.scraper, "keyword_budget_seconds", None) or 0.0
    return min(_CITY_RESERVE_SECONDS, budget * _CITY_RESERVE_FRACTION)


def _city_deadline(kw_deadline: float | None, cities_left: int,
                   reserve: float = _CITY_RESERVE_SECONDS) -> float | None:
    """
    Plazo para la ciudad actual: todo lo que queda de la keyword MENOS una
    reserva minima para cada ciudad que falta (nunca menos que una parte
    igual). Las ciudades grandes (Lima concentra el volumen: LinkedIn tardo
    70 s ahi vs ~15 s en una ciudad sin resultados) aprovechan el tiempo, y
    el sobrante de una ciudad rapida pasa a las siguientes.
    """
    if kw_deadline is None:
        return None
    remaining = max(kw_deadline - time.time(), 0.0)
    others = max(cities_left, 1) - 1
    share = max(remaining - others * reserve, remaining / max(cities_left, 1))
    return time.time() + share


def _record_skipped(session, study_id, portal_name, keyword, cities, log) -> None:
    with _db_lock:
        for city in cities:
            run = repo.start_scraping_run(session, study_id, portal_name, keyword, city)
            repo.finish_scraping_run(session, run.id, records_found=0, records_new=0,
                                      status="skipped",
                                      error_message="Omitida: se acabo el tiempo de la keyword")
    log(f"    [TIEMPO] {portal_name} / {keyword}: tiempo agotado, se omiten {', '.join(cities)}")


def _stop_requested(study_id: str) -> bool:
    """
    Revisa si el usuario pidio detener el estudio (boton "Detener" en Mis
    Estudios). Usa una session propia, de corta duracion, en vez de la
    session del thread de scraping: esta corre en un thread separado del
    que atiende al boton, y una session de larga duracion podria devolver
    un valor cacheado en vez de leer el cambio hecho por la otra session.
    """
    from database.session import SessionLocal
    s = SessionLocal()
    try:
        return repo.is_stop_requested(s, study_id)
    finally:
        s.close()


def _filter_by_date_range(jobs, cfg):
    """
    Descarta ofertas cuya fecha de publicacion (si se pudo extraer) cae fuera
    de [cfg.date_from, cfg.date_to]. Las ofertas sin fecha reconocida (el
    portal no la expone en el listado, o el formato no se pudo parsear) se
    mantienen sin filtrar -- mejor mostrar una oferta de fecha incierta que
    perderla por un filtro que no se puede aplicar con certeza.
    """
    kept = []
    excluded = 0
    for job in jobs:
        if job.posted_date is not None and not (cfg.date_from <= job.posted_date <= cfg.date_to):
            excluded += 1
            continue
        kept.append(job)
    return kept, excluded


def _search_with_expanded_terms(scraper, keyword: str, city: str) -> list:
    """
    Busca una keyword en el portal. Si tiene varias palabras, el portal la
    trata como si TODAS tuvieran que aparecer juntas en la oferta -- eso
    descarta ofertas legitimas y puede terminar en 0 resultados para keywords
    como "analista de datos junior". En vez de mandar la frase completa, se
    busca cada palabra significativa por separado (expand_keyword_terms) y se
    juntan los resultados sin duplicados -- basta con que UNA de ellas
    coincida, en vez de exigir la frase completa.
    """
    from processing.keyword_expansion import expand_keyword_terms

    # Plantillas con search_type (general/especializada, metodologia dic
    # 2026): la frase va COMPLETA -- separarla haria que "abogado registral"
    # buscara "abogado" a secas y mezclaria lo especializado con lo general.
    if getattr(getattr(scraper, "config", None), "search_type", None):
        terms = [keyword.strip()]
    else:
        terms = expand_keyword_terms(keyword)
    seen_source_ids = set()
    merged = []
    for term in terms:
        for job in scraper.search(term, city):
            if job.source_id in seen_source_ids:
                continue
            seen_source_ids.add(job.source_id)
            merged.append(job)
    return merged


def run_scraping(
    session,
    cfg: StudyConfig,
    study_id: str,
    dry_run: bool = False,
    on_progress: Callable[[str], None] | None = None,
    parallel: bool = True,
) -> None:
    """
    Ejecuta el scraping completo para un estudio.

    Args:
        session:     SQLAlchemy session ya abierta.
        cfg:         Configuracion del estudio.
        study_id:    ID del estudio en la DB.
        dry_run:     Si True, solo listing (sin get_detail).
        on_progress: Callback de progreso — recibe strings de texto.
        parallel:    Si True, corre portales independientes en paralelo.
    """
    def log(msg: str) -> None:
        if on_progress:
            on_progress(msg)
        else:
            logger.info(msg)

    from scrapers import REGISTRY, network_guard
    from scrapers.portal_info import PORTAL_STATUS, INACTIVE_PORTALS

    network_guard.reset()

    # ── Filtrar portales inactivos ───────────────────────────────────────────
    portals_to_use = []
    for p in cfg.portals:
        if p in INACTIVE_PORTALS:
            if p == "jooble" and os.environ.get("JOOBLE_API_KEY"):
                portals_to_use.append(p)
            else:
                nota = PORTAL_STATUS.get(p, {}).get("nota", "")[:70]
                log(f"[SKIP] {p}: {nota}")
        elif p not in REGISTRY:
            log(f"[SKIP] {p}: portal desconocido")
        else:
            portals_to_use.append(p)

    if not portals_to_use:
        log("[WARN] Ningun portal activo.")
        return

    cfg = dc_replace(cfg, portals=portals_to_use)

    # ── Agrupar portales por tipo de ejecucion ───────────────────────────────
    # Portales que necesitan Playwright
    pw_portals = [p for p in portals_to_use if REGISTRY[p].engine == "playwright"]
    # Portales que usan requests (pueden ir en threads sin Playwright)
    req_portals = [p for p in portals_to_use if REGISTRY[p].engine != "playwright"]
    # Portales con anti-bot agresivo: contexto fresco por keyword (Indeed, LinkedIn)
    fresh_ctx_portals = {p for p in pw_portals if getattr(REGISTRY[p], "fresh_context_per_keyword", False)}
    # Portales Playwright normales: comparten un contexto (mas rapido)
    shared_ctx_portals = [p for p in pw_portals if p not in fresh_ctx_portals]

    log(f"Portales activos: {', '.join(portals_to_use)}")
    if fresh_ctx_portals:
        log(f"  Contexto fresco por keyword: {', '.join(fresh_ctx_portals)}")
    if parallel and len(portals_to_use) > 1:
        log(f"  Modo: ejecucion paralela de portales")
    else:
        log(f"  Modo: ejecucion secuencial")

    # ── Lanzar scraping ──────────────────────────────────────────────────────
    if parallel and len(portals_to_use) > 1:
        _run_parallel(session, cfg, study_id, dry_run, log,
                      shared_ctx_portals, fresh_ctx_portals, req_portals)
    else:
        _run_sequential(session, cfg, study_id, dry_run, log,
                        shared_ctx_portals, fresh_ctx_portals, req_portals)


# ---------------------------------------------------------------------------
# Ejecucion paralela: cada portal en su propio thread con su propio browser
# ---------------------------------------------------------------------------

def _make_session_factory(session):
    """
    Extrae el engine del session actual y devuelve una factory para crear
    sessions nuevas en threads secundarios (sin compartir el session original).
    """
    from sqlalchemy.orm import sessionmaker
    engine = session.get_bind()
    return sessionmaker(bind=engine)


def _run_parallel(session, cfg, study_id, dry_run, log,
                  shared_ctx_portals, fresh_ctx_portals, req_portals):
    """Corre cada portal en un thread independiente con su propio browser y session."""
    from playwright.sync_api import sync_playwright

    SessionFactory = _make_session_factory(session)

    def run_portal_group(portals, use_fresh_ctx):
        """Un thread por portal — crea su propia session de DB."""
        thread_session = SessionFactory()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=cfg.scraper.headless)
                try:
                    for portal_name in portals:
                        if use_fresh_ctx:
                            _scrape_portal_fresh_ctx(thread_session, cfg, study_id, dry_run,
                                                      browser, portal_name, log)
                        else:
                            ctx = browser.new_context(user_agent=_UA)
                            page = ctx.new_page()
                            page.set_default_timeout(cfg.scraper.timeout_ms)
                            try:
                                _scrape_portal(thread_session, cfg, study_id, dry_run,
                                               page, portal_name, log)
                            finally:
                                ctx.close()
                finally:
                    browser.close()
        finally:
            thread_session.close()

    def run_requests_portal(portal_name):
        thread_session = SessionFactory()
        try:
            _scrape_portal(thread_session, cfg, study_id, dry_run, None, portal_name, log)
        finally:
            thread_session.close()

    futures = []
    n_workers = len(shared_ctx_portals) + len(fresh_ctx_portals) + len(req_portals)
    with ThreadPoolExecutor(max_workers=max(n_workers, 1)) as executor:
        for portal in shared_ctx_portals:
            futures.append(executor.submit(run_portal_group, [portal], False))
        for portal in fresh_ctx_portals:
            futures.append(executor.submit(run_portal_group, [portal], True))
        for portal in req_portals:
            futures.append(executor.submit(run_requests_portal, portal))

        for f in as_completed(futures):
            exc = f.exception()
            if exc:
                logger.error(f"Error en thread de portal: {exc}")


# ---------------------------------------------------------------------------
# Ejecucion secuencial
# ---------------------------------------------------------------------------

def _run_sequential(session, cfg, study_id, dry_run, log,
                    shared_ctx_portals, fresh_ctx_portals, req_portals):
    """Ejecuta portales uno tras otro, compartiendo el browser donde es posible."""
    from playwright.sync_api import sync_playwright

    all_pw_portals = shared_ctx_portals + list(fresh_ctx_portals)

    if all_pw_portals:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=cfg.scraper.headless)
            try:
                for portal_name in all_pw_portals:
                    if portal_name in fresh_ctx_portals:
                        _scrape_portal_fresh_ctx(session, cfg, study_id, dry_run,
                                                  browser, portal_name, log)
                    else:
                        ctx = browser.new_context(user_agent=_UA)
                        page = ctx.new_page()
                        page.set_default_timeout(cfg.scraper.timeout_ms)
                        try:
                            _scrape_portal(session, cfg, study_id, dry_run,
                                           page, portal_name, log)
                        finally:
                            ctx.close()
            finally:
                browser.close()

    for portal_name in req_portals:
        _scrape_portal(session, cfg, study_id, dry_run, None, portal_name, log)


# ---------------------------------------------------------------------------
# Contexto fresco por keyword (Indeed, LinkedIn)
# ---------------------------------------------------------------------------

def _scrape_portal_fresh_ctx(session, cfg, study_id, dry_run, browser, portal_name, log):
    """
    Para portales con anti-bot agresivo: cada keyword recibe un contexto
    de navegador totalmente nuevo (cookies limpias, nueva sesion).
    """
    from scrapers import get_scraper

    ScraperClass = get_scraper(portal_name)
    log(f"\n>> Portal: {portal_name.upper()} (contexto fresco por keyword)")

    def make_scraper():
        # Nuevo contexto = cookies nuevas = nueva sesion
        ctx = browser.new_context(user_agent=_UA)
        page = ctx.new_page()
        page.set_default_timeout(cfg.scraper.timeout_ms)
        return ScraperClass(cfg, page=page), ctx.close

    _scrape_keywords(session, cfg, study_id, dry_run, portal_name, log, ScraperClass, make_scraper)


# ---------------------------------------------------------------------------
# Scraping de un portal con page ya configurada (compartida o requests)
# ---------------------------------------------------------------------------

def _scrape_portal(session, cfg, study_id, dry_run, page, portal_name, log):
    """Scraping de un portal usando la page/None que recibe."""
    from scrapers import get_scraper

    ScraperClass = get_scraper(portal_name)
    scraper = ScraperClass(cfg, page=page)
    log(f"\n>> Portal: {portal_name.upper()}")
    _scrape_keywords(session, cfg, study_id, dry_run, portal_name, log, ScraperClass,
                     lambda: (scraper, None))


def _scrape_keywords(session, cfg, study_id, dry_run, portal_name, log, ScraperClass, make_scraper):
    """
    Bucle keyword x ciudad comun a ambos modos. make_scraper() devuelve
    (scraper, cleanup | None) para cada busqueda.

    Corta el portal entero (return) si:
      - el usuario pidio detener el estudio;
      - el portal mostro una pagina anti-bot (status "blocked": seguir solo
        sumaria ceros falsos);
      - se cayo internet por mas de 10 min (status "network_error"; ademas
        se pide detener el estudio completo, ver network_guard).
    """
    from scrapers import network_guard

    for keyword in cfg.keywords:
        kw_deadline = _keyword_deadline(cfg, ScraperClass)
        kw_paused0 = network_guard.paused_total()
        for ci, city in enumerate(cfg.cities):
            # Una pausa por corte de internet no consume el tiempo de la keyword.
            eff_kw_deadline = (None if kw_deadline is None
                               else kw_deadline + network_guard.paused_total() - kw_paused0)
            deadline = _city_deadline(eff_kw_deadline, len(cfg.cities) - ci, _city_reserve(cfg))
            if deadline is not None and deadline - time.time() < _MIN_CITY_SECONDS:
                _record_skipped(session, study_id, portal_name, keyword, cfg.cities[ci:], log)
                break
            if _stop_requested(study_id):
                log(f"    [DETENIDO] {portal_name}: el usuario solicito detener el estudio.")
                return
            if network_guard.aborted():
                log(f"    [SIN CONEXION] {portal_name}: estudio detenido por caida de internet.")
                return

            scraper, cleanup = make_scraper()
            with _db_lock:
                run = repo.start_scraping_run(session, study_id, portal_name, keyword, city)
            found = 0
            new_count = 0

            scraper.deadline = deadline
            try:
                jobs = _search_with_expanded_terms(scraper, keyword, city)
                jobs, excluded_by_date = _filter_by_date_range(jobs, cfg)
                if not dry_run:
                    enriched = []
                    for job in jobs:
                        # Vencido el tiempo de esta busqueda (scraper.deadline,
                        # extendido si hubo pausa por red) no se abren mas
                        # detalles; el aviso se guarda igual con lo del listado.
                        if (scraper.deadline is None or time.time() < scraper.deadline) \
                                and not network_guard.aborted():
                            detail = scraper.get_detail(job.url)
                            job = scraper._merge_detail(job, detail)
                        job.study_id = study_id
                        job.keyword_matched = keyword
                        enriched.append(job)
                    jobs = enriched
                else:
                    for job in jobs:
                        job.study_id = study_id
                        job.keyword_matched = keyword

                found = len(jobs)
                for job in jobs:
                    with _db_lock:
                        _, is_new = repo.upsert_raw_job(session, job)
                    if is_new:
                        new_count += 1

                if getattr(scraper, "blocked", None):
                    _finish_aborted_run(session, run.id, found, new_count, "blocked", scraper.blocked)
                    log(f"    [BLOQUEADO] {portal_name}: {scraper.blocked} -- se abandona el portal "
                        f"en este estudio (registrado como bloqueado, no como 0 resultados)")
                    return
                if network_guard.aborted():
                    _finish_aborted_run(session, run.id, found, new_count, "network_error",
                                        "Sin conexion a internet por mas de 10 min")
                    _request_study_stop(study_id)
                    log(f"    [SIN CONEXION] {portal_name} / {keyword} / {city}: se detiene el estudio")
                    return

                timed_out = scraper.deadline is not None and time.time() >= scraper.deadline
                with _db_lock:
                    repo.finish_scraping_run(session, run.id,
                                              records_found=found, records_new=new_count,
                                              status="timeout" if timed_out else None)
                date_note = f" ({excluded_by_date} fuera de rango de fechas)" if excluded_by_date else ""
                log(f"    {keyword} / {city}: {found} encontradas, {new_count} nuevas{date_note}")

            except Exception as exc:
                with _db_lock:
                    repo.finish_scraping_run(session, run.id, records_found=found,
                                              records_new=new_count, success=False,
                                              error_message=str(exc))
                logger.error(f"Error {portal_name}/{keyword}/{city}: {exc}")
            finally:
                if cleanup is not None:
                    cleanup()

    if not dry_run and getattr(cfg.scraper, "detail_backfill_seconds", None) \
            and not getattr(ScraperClass, "exempt_from_keyword_budget", False):
        _backfill_details(session, cfg, study_id, portal_name, log, make_scraper,
                          cfg.scraper.detail_backfill_seconds)


# Contextos frescos (LinkedIn): se renueva el navegador cada N detalles.
_BACKFILL_CTX_EVERY = 15


def _backfill_details(session, cfg, study_id, portal_name, log, make_scraper, seconds) -> None:
    """
    Fase de completado: con el tiempo reservado al final, abre el detalle de
    los avisos que quedaron sin descripcion (vencio el tiempo de su keyword)
    PERO cuyo titulo ya pasa el comparador -- solo se gasta tiempo en avisos
    que van a entrar al Excel. Sin descripcion no se pueden leer los
    requisitos (si piden maestria), que es la prioridad del cliente. Se
    saltan avisos cuyo texto ya se obtuvo en una semana anterior.
    """
    from database.models import JobPosting
    from processing import relevance
    from processing.consolidation import area_terms, program_keywords
    from scrapers import network_guard
    from sqlalchemy import select

    with _db_lock:
        rows = repo.raw_jobs_missing_description(session, study_id, portal_name)
        if not rows:
            return
        kws = (program_keywords(session, cfg.academic_program)
               or {k: (cfg.search_type or "general") for k in cfg.keywords})
        terms, exclude = area_terms(cfg.academic_program)
        known = set(session.scalars(select(JobPosting.source_id).where(
            JobPosting.academic_program == cfg.academic_program,
            JobPosting.portal == portal_name,
            JobPosting.description.is_not(None))).all())
    cands = [r for r in rows if r.source_id not in known
             and relevance.evaluate(r.title, [], kws, terms, exclude).status == relevance.INGRESA]
    if not cands:
        return

    deadline = time.time() + seconds
    filled = tried = 0
    scraper = cleanup = None
    try:
        for r in cands:
            if (time.time() >= deadline or _stop_requested(study_id) or network_guard.aborted()
                    or (scraper is not None and scraper.blocked)):
                break
            if scraper is None or (cleanup is not None and tried % _BACKFILL_CTX_EVERY == 0):
                if cleanup is not None:
                    cleanup()
                scraper, cleanup = make_scraper()
            scraper.deadline = deadline
            tried += 1
            try:
                detail = scraper.get_detail(r.url)
            except Exception as exc:
                logger.warning(f"Completado {portal_name} {r.url}: {exc}")
                continue
            with _db_lock:
                if repo.fill_raw_job_detail(session, r, detail):
                    filled += 1
    finally:
        if cleanup is not None:
            cleanup()
    log(f"    [COMPLETADO] {portal_name}: {filled}/{len(cands)} avisos relevantes sin descripcion "
        f"completados ({tried} abiertos, {len(rows) - len(cands)} omitidos por no pasar el comparador "
        f"o ya conocidos)")


def _finish_aborted_run(session, run_id, found, new_count, status, message) -> None:
    with _db_lock:
        repo.finish_scraping_run(session, run_id, records_found=found, records_new=new_count,
                                  status=status, error_message=message)


def _request_study_stop(study_id: str) -> None:
    from database.session import SessionLocal
    s = SessionLocal()
    try:
        repo.request_stop(s, study_id)
    finally:
        s.close()
