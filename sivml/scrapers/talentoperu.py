"""
Talento Peru (SERVIR) -- portal oficial de ofertas laborales del Estado.

URL validada en vivo (dic 2026):
  https://app.servir.gob.pe/DifusionOfertasExterno/faces/consultas/ofertas_laborales.xhtml
(talentoperu.servir.gob.pe no responde desde la red del usuario.)

Por que NO se busca keyword por keyword como en los demas portales:
  - Es una app JSF/PrimeFaces: no hay URLs por busqueda ni por aviso, todo
    es POST con ViewState (se maneja con clics de Playwright).
  - Su buscador es muy literal: casi cualquier frase de 2+ palabras
    ("abogado registral", "ingeniero civil", "residente de obra") devuelve
    0 aunque existan avisos pertinentes, y el portal es chico (~1000 avisos
    activos en todo el pais; ~280 en las 5 ciudades del estudio).
  - El servidor guarda los filtros en la sesion: un campo que no se limpia
    se mezcla con la busqueda siguiente (visto en vivo: todo daba 0).
En su lugar, por cada departamento se recorre la lista COMPLETA (ordenada
por fecha de publicacion desc, se corta al pasar date_from), se abre el
detalle de cada aviso y se guarda en un cache de modulo. Despues cada
keyword se compara localmente contra el texto completo (titulo + perfil +
especializacion + conocimientos...). Mas cobertura y mucho mas rapido: el
recorrido se hace una vez por departamento y lo reusan todas las keywords
y todas las plantillas de la misma corrida semanal.
"""
from __future__ import annotations

import dataclasses
import hashlib
import re
import threading
import time
import unicodedata
from datetime import date, datetime

from bs4 import BeautifulSoup

from scrapers.base import BaseScraper, ScrapedJob

LIST_URL = "https://app.servir.gob.pe/DifusionOfertasExterno/faces/consultas/ofertas_laborales.xhtml"
FORM = "frmLstOfertsLabo"

# Ciudad del estudio -> etiqueta del combo "Ubicacion" (departamento).
DEPARTMENTS = {
    "amazonas", "ancash", "apurimac", "arequipa", "ayacucho", "cajamarca",
    "callao", "cusco", "huancavelica", "huanuco", "ica", "junin",
    "la libertad", "lambayeque", "lima", "loreto", "madre de dios",
    "moquegua", "pasco", "piura", "puno", "san martin", "tacna", "tumbes",
    "ucayali",
}
_CITY_TO_DEPARTMENT = {"trujillo": "la libertad", "chiclayo": "lambayeque", "huancayo": "junin",
                       "iquitos": "loreto", "pucallpa": "ucayali", "juliaca": "puno",
                       "chimbote": "ancash", "huaraz": "ancash", "ilo": "moquegua"}

# Recorrer un departamento grande (Lima ~185 avisos x ~4 s por detalle) toma
# mas que max_search_seconds (7 min). Tiene su propio limite: el corte de
# 30 min por plantilla de weekly_run.py sigue aplicando por encima.
CRAWL_BUDGET_SECONDS = 25 * 60
CACHE_TTL_SECONDS = 6 * 60 * 60

_STOPWORDS = {
    "de", "del", "la", "el", "los", "las", "en", "y", "o", "para", "con",
    "un", "una", "al", "a", "por", "su", "sus",
}

# (departamento, date_from) -> (timestamp, [(ScrapedJob, texto_normalizado)])
_CACHE: dict[tuple[str, date], tuple[float, list[tuple[ScrapedJob, str]]]] = {}
_CACHE_LOCK = threading.Lock()


def normalize_text(text: str | None) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", text.lower()).strip()


def city_to_department(city: str) -> str | None:
    c = normalize_text(city)
    if c in DEPARTMENTS:
        return c
    return _CITY_TO_DEPARTMENT.get(c)


def keyword_matches(keyword: str, normalized_text: str) -> bool:
    """
    True si TODAS las palabras significativas de la keyword aparecen en el
    texto (inicio de palabra, sin tildes, sin importar el orden). "abogado
    registral" exige ambas; "obra" tambien acepta "obras".
    """
    words = [w for w in normalize_text(keyword).split() if w not in _STOPWORDS]
    if not words:
        return False
    return all(re.search(r"\b" + re.escape(w), normalized_text) for w in words)


def _parse_date(value: str | None) -> date | None:
    try:
        return datetime.strptime((value or "").strip(), "%d/%m/%Y").date()
    except ValueError:
        return None


def _label_value_pairs(container) -> dict[str, str]:
    """{etiqueta normalizada sin ':' -> texto} para pares sub-titulo/detalle-sp."""
    pairs: dict[str, str] = {}
    for label in container.select(".sub-titulo, .sub-titulo-2"):
        value = label.find_next_sibling("span", class_="detalle-sp")
        if value is None:
            continue
        key = normalize_text(label.get_text(" ", strip=True)).rstrip(":").strip()
        pairs[key] = value.get_text(" ", strip=True)
    return pairs


def parse_listing(html: str) -> list[dict]:
    """Tarjetas de la pagina de resultados, en orden (indice = boton 'Ver mas')."""
    soup = BeautifulSoup(html, "html.parser")
    cards = []
    for card in soup.select(".cuadro-vacantes"):
        title_el = card.select_one(".titulo-vacante label")
        if title_el is None:
            continue
        entity_el = card.select_one(".nombre-entidad")
        f = _label_value_pairs(card)
        cards.append({
            "title": title_el.get_text(" ", strip=True),
            "entity": entity_el.get_text(" ", strip=True) if entity_el else None,
            "location": f.get("ubicacion"),
            "call_number": f.get("numero de convocatoria"),
            "vacancies": f.get("cantidad de vacantes"),
            "salary": f.get("remuneracion"),
            "posted_date": _parse_date(f.get("fecha inicio de publicacion")),
            "end_date": _parse_date(f.get("fecha fin de publicacion")),
        })
    return cards


def parse_detail(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    out: dict = {}

    for span in soup.select(".sub-titulo-2"):
        m = re.search(r"N\W*\s*(\d{4,})", span.get_text(" ", strip=True))
        if m:
            out["posting_id"] = m.group(1)
            break

    section = None
    req = soup.find(string=lambda s: s and "REQUERIMIENTO" in s)
    if req is not None:
        section = req.find_parent(class_="cuadro-seccion")
    if section is None:
        return out

    reqs = {}
    for li in section.select("li"):
        label = li.select_one(".sub-titulo-2")
        value = li.select_one(".detalle-sp")
        if label and value:
            key = normalize_text(label.get_text(" ", strip=True)).rstrip(":").strip()
            text = value.get_text(" ", strip=True).lstrip("¿? \t")
            # El portal pone "-" cuando la entidad no lleno el campo.
            reqs[key] = text if text.strip("-. ") else None

    out["experience"] = reqs.get("experiencia")
    out["education"] = next((v for k, v in reqs.items() if k.startswith("formacion academica")), None)
    out["postgrad"] = reqs.get("especializacion")
    skills = [reqs.get("conocimiento"), reqs.get("competencias")]
    out["skills"] = " | ".join(s for s in skills if s) or None

    link = section.select_one("a[href^='http']")
    out["entity_link"] = link["href"] if link else None
    out["description"] = section.get_text("\n", strip=True)
    return out


class TalentoPeruScraper(BaseScraper):
    portal_name = "talentoperu"
    base_url = "https://app.servir.gob.pe"
    engine = "playwright"
    # El recorrido del departamento es un costo unico que sirve a TODAS las
    # keywords (el match es local); no se le aplica el tiempo por keyword.
    exempt_from_keyword_budget = True

    def search(self, keyword: str, city: str) -> list[ScrapedJob]:
        department = city_to_department(city)
        if department is None:
            self.logger.warning(f"'{city}' no corresponde a un departamento de Talento Peru -- se omite")
            return []

        postings = self._get_department_postings(department, city)
        return [
            dataclasses.replace(job)
            for job, text in postings
            if keyword_matches(keyword, text)
        ]

    def get_detail(self, url: str) -> dict[str, str]:
        # El detalle ya se obtuvo durante el recorrido del departamento.
        return {}

    # ------------------------------------------------------------------

    def _get_department_postings(self, department: str, city: str) -> list[tuple[ScrapedJob, str]]:
        key = (department, self.config.date_from)
        with _CACHE_LOCK:
            cached = _CACHE.get(key)
            if cached and time.time() - cached[0] < CACHE_TTL_SECONDS:
                return cached[1]
        postings = self._crawl_department(department, city)
        with _CACHE_LOCK:
            _CACHE[key] = (time.time(), postings)
        return postings

    def _crawl_department(self, department: str, city: str) -> list[tuple[ScrapedJob, str]]:
        page = self.page
        started = time.time()
        results: list[tuple[ScrapedJob, str]] = []
        seen: set[str] = set()

        self._open_listing(department)
        page_num = 1
        while page_num <= max(self.config.scraper.max_pages, 1) * 5:
            cards = parse_listing(page.content())
            if not cards:
                break
            reached_older = False
            for idx, card in enumerate(cards):
                if card["posted_date"] and card["posted_date"] < self.config.date_from:
                    reached_older = True
                    continue
                if time.time() - started > CRAWL_BUDGET_SECONDS:
                    self.logger.warning(f"Limite de recorrido alcanzado en {department} -- resultados parciales")
                    return results
                detail = self._fetch_detail(idx, department, page_num)
                job, text = self._build_job(card, detail, city)
                if job.source_id in seen:
                    continue
                seen.add(job.source_id)
                results.append((job, text))
            # Lista ordenada por fecha de publicacion desc: si ya aparecio un
            # aviso anterior a date_from, las paginas siguientes son mas viejas.
            if reached_older or not self._next_page():
                break
            page_num += 1

        self.logger.info(f"Talento Peru {department}: {len(results)} avisos en rango ({time.time() - started:.0f}s)")
        return results

    def _open_listing(self, department: str) -> None:
        page = self.page
        self._goto_with_retry(page, LIST_URL, timeout=self.config.scraper.timeout_ms)
        # Los filtros viven en la sesion del servidor: limpiar TODO antes.
        for field in ("txtPerfil", "txtPuesto", "txtNroConv"):
            page.fill(f"[id='{FORM}:{field}']", "")
        page.click(f"[id='{FORM}:cboDep_label']")
        page.click(f"[id='{FORM}:cboDep_panel'] li[data-label='{department.upper()}']")
        page.locator(f"[id='{FORM}'] button:has-text('Buscar')").first.click()
        page.wait_for_load_state("networkidle")

    def _current_page_number(self) -> int | None:
        m = re.search(r"gina (\d+) de (\d+)", self.page.inner_text("body"))
        return int(m.group(1)) if m else None

    def _next_page(self) -> bool:
        page = self.page
        m = re.search(r"gina (\d+) de (\d+)", page.inner_text("body"))
        if not m or int(m.group(1)) >= int(m.group(2)):
            return False
        current = m.group(1)
        page.locator(f"[id='{FORM}'] button:has-text('Sig.')").first.click()
        page.wait_for_function(
            f"!document.body.innerText.includes('gina {current} de')",
            timeout=self.config.scraper.timeout_ms,
        )
        self._rate_limit()
        return True

    def _goto_page(self, department: str, page_num: int) -> None:
        self._open_listing(department)
        for _ in range(page_num - 1):
            if not self._next_page():
                break

    def _fetch_detail(self, idx: int, department: str, page_num: int) -> dict:
        page = self.page
        try:
            page.locator(f"button[id^='{FORM}:idPnlRepeatPuestos:{idx}:'][title*='Ver m']").first.click()
            back = page.locator("button:has-text('Volver a la lista')").first
            back.wait_for(timeout=self.config.scraper.timeout_ms)
            detail = parse_detail(page.content())
            back.click()
            page.wait_for_selector(f"[id='{FORM}:cboDep_label']", timeout=self.config.scraper.timeout_ms)
            if self._current_page_number() != page_num:
                self._goto_page(department, page_num)
            self._rate_limit()
            return detail
        except Exception as exc:
            self.logger.warning(f"Error abriendo detalle #{idx} pag {page_num} ({department}): {exc}")
            try:
                self._goto_page(department, page_num)
            except Exception as exc2:
                self.logger.warning(f"No se pudo volver a la pagina {page_num}: {exc2}")
            return {}

    def _build_job(self, card: dict, detail: dict, city: str) -> tuple[ScrapedJob, str]:
        posting_id = detail.get("posting_id")
        if posting_id:
            source_id = posting_id
        else:
            basis = "|".join(str(card.get(k) or "") for k in ("title", "entity", "call_number", "posted_date"))
            source_id = "h" + hashlib.md5(basis.encode()).hexdigest()[:16]

        description = detail.get("description") or ""
        if detail.get("entity_link"):
            description += f"\nEnlace de la entidad: {detail['entity_link']}"
        if card.get("location"):
            description = f"Ubicacion: {card['location']}\n{description}"

        job = ScrapedJob(
            source_id=source_id,
            portal=self.portal_name,
            url=f"{LIST_URL}#aviso-{source_id}",
            scraped_at=datetime.utcnow(),
            title=card["title"],
            company=card.get("entity"),
            city=city,
            country="Perú",
            posted_date=card.get("posted_date"),
            description_raw=description.strip() or None,
            salary_raw=card.get("salary"),
            contract_raw=card.get("call_number"),
            experience_raw=detail.get("experience"),
            education_raw=detail.get("education"),
            vacancies_raw=card.get("vacancies"),
            postgrad_raw=detail.get("postgrad"),
            skills_raw=detail.get("skills"),
            sector_raw="Sector público",
        )
        text = normalize_text(" ".join(filter(None, [
            card["title"], card.get("entity"), description,
        ])))
        return job, text
