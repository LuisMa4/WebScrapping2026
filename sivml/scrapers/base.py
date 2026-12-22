from __future__ import annotations

import logging
import random
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING

from scrapers import network_guard

if TYPE_CHECKING:
    from playwright.sync_api import Page
    from config.settings import StudyConfig


class PortalBlocked(RuntimeError):
    """El portal respondio con una pagina de verificacion anti-bot (ej. Cloudflare)."""


# Titulos de paginas de verificacion anti-bot. Si el portal responde con una
# de estas, no hay resultados que leer: se registra como "bloqueado" en vez
# de "0 encontradas" (confirmado en vivo dic 2026: Indeed -> "Security Check").
_BLOCK_PAGE_TITLES = ("security check", "just a moment", "attention required",
                      "access denied", "verificacion de seguridad", "verify you are human")


@dataclass
class ScrapedJob:
    """
    Oferta laboral tal como fue extraída del portal.
    Todos los campos de contenido son strings o None — sin parseo.
    El parseo ocurre en la capa de processing.
    """
    # Identidad
    source_id: str        # ID del portal o hash de URL
    portal: str
    url: str
    scraped_at: datetime

    # Contenido crudo
    title: str
    company: str | None = None
    city: str | None = None
    country: str | None = None
    posted_date: date | None = None
    description_raw: str | None = None
    salary_raw: str | None = None
    modality_raw: str | None = None
    contract_raw: str | None = None
    experience_raw: str | None = None
    education_raw: str | None = None
    vacancies_raw: str | None = None
    postgrad_raw: str | None = None
    skills_raw: str | None = None
    sector_raw: str | None = None

    # Contexto del estudio (inyectado por el orquestador)
    study_id: str = ""
    keyword_matched: str = ""


class BaseScraper(ABC):
    """
    Clase base para todos los scrapers de portales de empleo.

    Para agregar un nuevo portal:
    1. Crear scrapers/<portal>.py
    2. Subclasear BaseScraper
    3. Implementar search() y get_detail()
    4. Registrar en scrapers/__init__.py REGISTRY
    """

    portal_name: str = ""
    base_url: str = ""
    engine: str = "playwright"  # "playwright" o "requests"

    def __init__(self, config: StudyConfig, page: Page | None = None):
        self.config = config
        self.page = page
        self.logger = logging.getLogger(f"sivml.scraper.{self.portal_name}")
        # Momento (time.time()) en que vence el tiempo asignado a la busqueda
        # actual por el reparto equitativo por keyword (scraping.py). None = sin limite.
        self.deadline: float | None = None
        # Motivo del bloqueo si el portal mostro una pagina anti-bot. Lo lee el
        # orquestador (los search() de cada portal capturan toda excepcion).
        self.blocked: str | None = None

    @abstractmethod
    def search(self, keyword: str, city: str) -> list[ScrapedJob]:
        """
        Ejecuta una búsqueda para una combinación keyword + ciudad.
        Debe manejar la paginación internamente.
        No debe lanzar excepción por una oferta individual — log y continuar.
        """

    @abstractmethod
    def get_detail(self, url: str) -> dict[str, str]:
        """
        Extrae campos adicionales de la página de detalle de una oferta.
        Devuelve dict con claves como 'description_raw', 'salary_raw', etc.
        """

    def scrape_all(self) -> list[ScrapedJob]:
        """
        Producto cartesiano keywords × ciudades configuradas.
        Llama search() y luego get_detail() por cada resultado.
        """
        results: list[ScrapedJob] = []

        for keyword in self.config.keywords:
            for city in self.config.cities:
                self.logger.info(f"Buscando: '{keyword}' en {city}")
                try:
                    jobs = self.search(keyword, city)
                    self.logger.info(f"  → {len(jobs)} ofertas encontradas")

                    for job in jobs:
                        try:
                            detail = self.get_detail(job.url)
                            job = self._merge_detail(job, detail)
                        except Exception as exc:
                            self.logger.warning(f"  Error en detalle {job.url}: {exc}")

                        job.study_id = self.config.study_id
                        job.keyword_matched = keyword
                        results.append(job)
                        self._rate_limit()

                except Exception as exc:
                    self.logger.error(f"Error en búsqueda '{keyword}' / {city}: {exc}")

        return results

    def _merge_detail(self, job: ScrapedJob, detail: dict[str, str]) -> ScrapedJob:
        """Fusiona campos del detalle en el dataclass, sin sobreescribir valores ya presentes."""
        for key, value in detail.items():
            if hasattr(job, key) and getattr(job, key) is None and value:
                object.__setattr__(job, key, value)
        return job

    def _goto_with_retry(
        self, page: Page, url: str, timeout: int, retries: int = 1, retry_delay: float = 1.5
    ) -> None:
        """
        Navega con un reintento ante fallos de red transitorios. Bajo scraping
        paralelo con varios navegadores Chromium simultaneos, page.goto()
        puede fallar ocasionalmente con errores transitorios como
        net::ERR_NETWORK_IO_SUSPENDED -- un solo reintento resuelve la
        mayoria de estos casos sin enmascarar fallos reales y persistentes.
        """
        last_exc: Exception | None = None
        attempt = 0
        network_waits = 0
        while attempt <= retries:
            try:
                page.goto(url, timeout=timeout)
                self._raise_if_block_page(page)
                return
            except PortalBlocked:
                raise
            except Exception as exc:
                last_exc = exc
                # Corte de internet: no gastar el reintento, esperar a que vuelva
                # (max 10 min, ver network_guard) y repetir la MISMA pagina.
                if (network_guard.looks_like_network_error(exc) and network_waits < 3
                        and not network_guard.is_online()):
                    network_waits += 1
                    paused_before = network_guard.paused_total()
                    if not network_guard.wait_until_online(log=self.logger):
                        raise network_guard.NetworkUnavailable(
                            f"Sin conexion a internet por mas de "
                            f"{network_guard.MAX_WAIT_SECONDS // 60} min") from exc
                    if self.deadline is not None:
                        self.deadline += network_guard.paused_total() - paused_before
                    continue
                attempt += 1
                if attempt <= retries:
                    self.logger.debug(f"Reintentando {url} tras error transitorio: {exc}")
                    time.sleep(retry_delay)
        raise last_exc

    def _raise_if_block_page(self, page: Page) -> None:
        try:
            title = (page.title() or "").strip()
        except Exception:
            return
        norm = title.lower().replace("ó", "o").replace("é", "e")
        if any(t in norm for t in _BLOCK_PAGE_TITLES):
            self.blocked = f"Pagina anti-bot del portal ('{title}')"
            self.logger.error(f"[BLOQUEADO] {self.portal_name}: {self.blocked}")
            raise PortalBlocked(self.blocked)

    def _rate_limit(self) -> None:
        lo, hi = self.config.scraper.delay_range
        time.sleep(random.uniform(lo, hi))

    def _time_budget_exceeded(self, search_started_at: float) -> bool:
        """
        True si ya paso el limite de tiempo configurado (`max_search_seconds`)
        para la busqueda actual (una combinacion keyword+ciudad). Los
        `search()` de cada portal deben llamar esto entre paginas y cortar la
        paginacion si devuelve True -- mejor devolver resultados parciales que
        colgar la busqueda indefinidamente (algunos portales, como LinkedIn,
        pueden tardar minutos por pagina).
        """
        if self.deadline is not None and time.time() >= self.deadline:
            self.logger.warning("Tiempo de la keyword agotado -- cortando busqueda, se pasa a la siguiente")
            return True
        elapsed = time.time() - search_started_at
        exceeded = elapsed > self.config.scraper.max_search_seconds
        if exceeded:
            self.logger.warning(
                f"Limite de tiempo alcanzado ({elapsed:.0f}s > "
                f"{self.config.scraper.max_search_seconds:.0f}s) -- cortando busqueda"
            )
        return exceeded

    def _build_source_id(self, url: str) -> str:
        import hashlib
        return hashlib.md5(url.encode()).hexdigest()
