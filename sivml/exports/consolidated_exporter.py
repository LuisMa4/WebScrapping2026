"""
Excel CONSOLIDADO por maestria (metodologia de estimacion de demanda, dic
2026): acumula todas las corridas desde la semana 1, a partir de la tabla
job_postings (ver processing/consolidation.py). Se sube a Drive junto con
los Excel por corrida.

Hojas:
  - Resumen:            periodo, totales, promedio semanal, flujo anualizado referencial.
  - Base acumulada:     un renglon por aviso UNICO, con los 17 campos pedidos
                        por el cliente + columnas de seguimiento.
  - Flujo semanal:      avisos nuevos por semana (por tipo de busqueda y portal).
  - Duplicados:         avisos descartados por estar ya registrados en otro
                        portal / republicados, con el codigo del original.

Campo sin dato -> "No determinado" (pedido explicito del cliente: no se
infiere informacion).
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment
from sqlalchemy.orm import Session

from database.models import JobPosting
from exports.excel_exporter import _BOLD, _auto_width, _header_row
from processing.consolidation import duplicate_postings, normalize_text, unique_postings

ND = "No determinado"

BASE_COLS = [
    "N.º", "Código único del anuncio", "Maestría vinculada", "Portal de empleo",
    "Palabra clave utilizada", "Título del puesto", "Empleador", "Ubicación",
    "Sector económico", "Fecha de publicación", "Fecha de extracción",
    "Número de vacantes", "Descripción completa", "Formación académica requerida",
    "Estudios de posgrado requeridos", "Experiencia profesional",
    "Funciones y competencias", "Enlace original",
    # Seguimiento (no forman parte de los 17, sirven para el flujo semanal)
    "Semana de primera aparición", "Encontrado por", "Última vez visto", "Veces visto",
]


def week_start(d: date | datetime) -> date:
    if isinstance(d, datetime):
        d = d.date()
    return d - timedelta(days=d.weekday())


def search_label(p: JobPosting) -> str:
    if p.found_general and p.found_specialized:
        return "Ambas"
    if p.found_specialized:
        return "Especializada"
    if p.found_general:
        return "General"
    return ND


def _nd(value):
    if value is None:
        return ND
    if isinstance(value, str) and not value.strip():
        return ND
    return value


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", normalize_text(text)).strip("_")


def export_consolidated(session: Session, academic_program: str, output_dir: str | Path) -> Path:
    postings = unique_postings(session, academic_program)
    duplicates = duplicate_postings(session, academic_program)

    wb = Workbook()
    wb.remove(wb.active)
    weekly = weekly_rows(postings)
    _sheet_resumen(wb, academic_program, postings, duplicates, weekly)
    _sheet_base(wb, postings)
    _sheet_flujo(wb, postings, weekly)
    _sheet_duplicados(wb, duplicates, session)

    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"Consolidado_{_slug(academic_program)}.xlsx"
    wb.save(path)
    return path


def _sheet_base(wb: Workbook, postings: list[JobPosting]) -> None:
    ws = wb.create_sheet("Base acumulada")
    _header_row(ws, BASE_COLS)
    for i, p in enumerate(postings, start=1):
        ws.append([
            i,
            p.code,
            p.academic_program,
            p.portal,
            " | ".join(p.keywords) or ND,
            _nd(p.title),
            _nd(p.company),
            _nd(p.city),
            _nd(p.sector),
            p.posted_date or ND,
            p.first_seen_at.date() if p.first_seen_at else ND,
            p.vacancies if p.vacancies is not None else ND,
            _nd(p.description),
            _nd(p.education),
            _nd(p.postgrad),
            _nd(p.experience),
            _nd(p.skills),
            _nd(p.url),
            week_start(p.first_seen_at) if p.first_seen_at else ND,
            search_label(p),
            p.last_seen_at.date() if p.last_seen_at else ND,
            p.times_seen,
        ])
    _auto_width(ws, max_width=50)
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=False)
    ws.freeze_panes = "C2"
    ws.auto_filter.ref = ws.dimensions


def weekly_rows(postings: list[JobPosting]) -> list[dict]:
    """Una fila por semana (lunes) desde la primera hasta la ultima, incluso semanas en 0."""
    by_week: dict[date, list[JobPosting]] = defaultdict(list)
    for p in postings:
        by_week[week_start(p.first_seen_at)].append(p)
    rows = []
    if not by_week:
        return rows
    wk, last = min(by_week), max(by_week)
    acumulado = 0
    while wk <= last:
        items = by_week.get(wk, [])
        acumulado += len(items)
        rows.append({
            "week": wk,
            "new": len(items),
            "general_only": sum(1 for p in items if p.found_general and not p.found_specialized),
            "specialized": sum(1 for p in items if p.found_specialized),
            "vacancies": sum(p.vacancies or 0 for p in items),
            "per_portal": Counter(p.portal for p in items),
            "cumulative": acumulado,
        })
        wk += timedelta(days=7)
    return rows


def _sheet_flujo(wb: Workbook, postings: list[JobPosting], weekly: list[dict]) -> None:
    ws = wb.create_sheet("Flujo semanal")
    portals = sorted({p.portal for p in postings})
    _header_row(ws, ["Semana (lunes)", "Avisos nuevos únicos", "Solo búsqueda general",
                     "Especializada (incl. ambas)", "Vacantes explícitas"]
                + [f"Nuevos {pt}" for pt in portals] + ["Acumulado"])
    for r in weekly:
        ws.append([r["week"], r["new"], r["general_only"], r["specialized"], r["vacancies"]]
                  + [r["per_portal"].get(pt, 0) for pt in portals] + [r["cumulative"]])
    _auto_width(ws)


def _sheet_resumen(wb: Workbook, academic_program: str, postings: list[JobPosting],
                   duplicates: list[JobPosting], weekly: list[dict]) -> None:
    ws = wb.create_sheet("Resumen")
    ws.append(["Consolidado de avisos laborales"])
    ws["A1"].font = _BOLD

    n_weeks = len(weekly)
    total = len(postings)
    specialized = sum(1 for p in postings if p.found_specialized)
    avg = total / n_weeks if n_weeks else 0

    def kv(k, v):
        ws.append([k, v])
        ws.cell(row=ws.max_row, column=1).font = _BOLD

    kv("Maestría", academic_program)
    kv("Generado", datetime.now().strftime("%Y-%m-%d %H:%M"))
    kv("Primera semana", weekly[0]["week"] if weekly else ND)
    kv("Última semana", weekly[-1]["week"] if weekly else ND)
    kv("Semanas cubiertas", n_weeks)
    kv("Avisos únicos acumulados", total)
    kv("  encontrados por búsqueda especializada", specialized)
    kv("  solo por búsqueda general", sum(1 for p in postings if p.found_general and not p.found_specialized))
    kv("Proporción especializada / total", f"{specialized / total:.1%}" if total else ND)
    kv("Duplicados entre portales descartados", len(duplicates))
    kv("Vacantes explícitas (suma)", sum(p.vacancies or 0 for p in postings))
    kv("Avisos con mención de posgrado", sum(1 for p in postings if p.postgrad))
    kv("Promedio semanal de avisos nuevos", round(avg, 1))
    kv("Flujo anualizado referencial (promedio x 52)", round(avg * 52))
    ws.append([])
    ws.append(["Nota: el flujo anualizado es una referencia (promedio semanal observado x 52), "
               "no una proyeccion; la primera semana incluye avisos que ya estaban publicados "
               "al iniciar la recopilacion."])

    ws.append([])
    _header_row(ws, ["Ubicación", "Avisos únicos"])
    for city, n in Counter(p.city or ND for p in postings).most_common():
        ws.append([city, n])
    ws.append([])
    _header_row(ws, ["Portal", "Avisos únicos"])
    for portal, n in Counter(p.portal for p in postings).most_common():
        ws.append([portal, n])
    ws.column_dimensions["A"].width = 48
    ws.column_dimensions["B"].width = 40


def _sheet_duplicados(wb: Workbook, duplicates: list[JobPosting], session: Session) -> None:
    ws = wb.create_sheet("Duplicados")
    _header_row(ws, ["Código", "Portal", "Título", "Empleador", "Ubicación",
                     "Fecha de publicación", "Duplicado de (código)", "Portal del original", "Enlace"])
    for p in duplicates:
        original = session.get(JobPosting, p.duplicate_of_id)
        ws.append([p.code, p.portal, _nd(p.title), _nd(p.company), _nd(p.city),
                   p.posted_date or ND, original.code if original else ND,
                   original.portal if original else ND, _nd(p.url)])
    _auto_width(ws, max_width=50)
