"""
Excel CONSOLIDADO por maestria (metodologia de estimacion de demanda, dic
2026): acumula todas las corridas desde la semana 1, a partir de la tabla
job_postings (ver processing/consolidation.py). Se sube a Drive junto con
los Excel por corrida.

Solo entran los avisos que el COMPARADOR (processing/relevance.py) acepta
por coincidencia de keywords; los rechazados quedan en "Descartados" para
auditoria, con el motivo.

Hojas:
  - Resumen:          periodo, capturados vs ingresan, nivel especializado /
                      general, exigencia de maestria, flujo semanal y anualizado.
  - Base acumulada:   un renglon por aviso UNICO que ingresa: los 17 campos
                      del cliente + Requisitos (grado y maestria pedida) +
                      seguimiento.
  - Exigen maestría:  solo los avisos que piden maestria (obligatoria, en
                      estudios, alternativa o deseable) -- la demanda directa del programa.
  - Flujo semanal:    avisos nuevos por semana (por nivel, maestria y portal).
  - Descartados:      avisos que no ingresan, con el motivo del comparador.
  - Duplicados:       avisos ya registrados en otro portal / republicados.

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
from processing import relevance
from processing.consolidation import duplicate_postings, normalize_text, unique_postings
from processing.requirements import ALTERNATIVA, DESEABLE, OBLIGATORIA, OBLIGATORIA_ESTUDIOS, REQUIRES_MASTER

_OPTIONAL_MASTER = (ALTERNATIVA, DESEABLE)

ND = "No determinado"

BASE_COLS = [
    "N.º", "Código único del anuncio", "Maestría vinculada", "Portal de empleo",
    "Palabra clave utilizada", "Título del puesto", "Empleador", "Ubicación",
    "Sector económico", "Fecha de publicación", "Fecha de extracción",
    "Número de vacantes", "Descripción completa", "Formación académica requerida",
    "Estudios de posgrado requeridos", "Experiencia profesional",
    "Funciones y competencias", "Enlace original",
    # Requisitos academicos (pedido del cliente, dic 2026)
    "Requisitos", "Exige maestría", "Maestría requerida en",
    # Comparador final
    "Keywords coincidentes", "Nivel (comparador)",
    # Seguimiento (no forman parte de los 17, sirven para el flujo semanal)
    "Semana de primera aparición", "Encontrado por", "Última vez visto", "Veces visto",
]

MASTER_COLS = [
    "Código único del anuncio", "Portal de empleo", "Título del puesto", "Empleador",
    "Ubicación", "Fecha de publicación", "Exige maestría", "Maestría requerida en",
    "Requisitos", "Nivel (comparador)", "Keywords coincidentes", "Estudios de posgrado requeridos",
    "Enlace original",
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


def _is_specialized(p: JobPosting) -> bool:
    # Nivel por CONTENIDO (comparador); avisos sin evaluar -> por busqueda.
    if p.relevance_level:
        return p.relevance_level == relevance.ESPECIALIZADA
    return bool(p.found_specialized)


def _requires_master(p: JobPosting) -> bool:
    return p.master_required in REQUIRES_MASTER


def export_consolidated(session: Session, academic_program: str, output_dir: str | Path) -> Path:
    postings = unique_postings(session, academic_program)
    rejected = unique_postings(session, academic_program, status=relevance.NO_INGRESA)
    duplicates = duplicate_postings(session, academic_program)

    wb = Workbook()
    wb.remove(wb.active)
    weekly = weekly_rows(postings)
    _sheet_resumen(wb, academic_program, postings, rejected, duplicates, weekly)
    _sheet_base(wb, postings)
    _sheet_maestria(wb, postings)
    _sheet_flujo(wb, postings, weekly)
    _sheet_descartados(wb, rejected)
    _sheet_duplicados(wb, duplicates, session)

    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"Consolidado_{_slug(academic_program)}.xlsx"
    wb.save(path)
    return path


def _row_values(p: JobPosting) -> dict:
    return {
        "Código único del anuncio": p.code,
        "Maestría vinculada": p.academic_program,
        "Portal de empleo": p.portal,
        "Palabra clave utilizada": " | ".join(p.keywords) or ND,
        "Título del puesto": _nd(p.title),
        "Empleador": _nd(p.company),
        "Ubicación": _nd(p.city),
        "Sector económico": _nd(p.sector),
        "Fecha de publicación": p.posted_date or ND,
        "Fecha de extracción": p.first_seen_at.date() if p.first_seen_at else ND,
        "Número de vacantes": p.vacancies if p.vacancies is not None else ND,
        "Descripción completa": _nd(p.description),
        "Formación académica requerida": _nd(p.education),
        "Estudios de posgrado requeridos": _nd(p.postgrad),
        "Experiencia profesional": _nd(p.experience),
        "Funciones y competencias": _nd(p.skills),
        "Enlace original": _nd(p.url),
        "Requisitos": _nd(p.requirements_summary),
        "Exige maestría": _nd(p.master_required),
        "Maestría requerida en": _nd(p.master_field),
        "Keywords coincidentes": " | ".join(p.matched_keywords) or ND,
        "Nivel (comparador)": _nd(p.relevance_level),
        "Semana de primera aparición": week_start(p.first_seen_at) if p.first_seen_at else ND,
        "Encontrado por": search_label(p),
        "Última vez visto": p.last_seen_at.date() if p.last_seen_at else ND,
        "Veces visto": p.times_seen,
    }


def _finish_sheet(ws, freeze="C2") -> None:
    _auto_width(ws, max_width=50)
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=False)
    ws.freeze_panes = freeze
    ws.auto_filter.ref = ws.dimensions


def _sheet_base(wb: Workbook, postings: list[JobPosting]) -> None:
    ws = wb.create_sheet("Base acumulada")
    _header_row(ws, BASE_COLS)
    for i, p in enumerate(postings, start=1):
        vals = _row_values(p)
        vals["N.º"] = i
        ws.append([vals[c] for c in BASE_COLS])
    _finish_sheet(ws)


def _sheet_maestria(wb: Workbook, postings: list[JobPosting]) -> None:
    ws = wb.create_sheet("Exigen maestría")
    _header_row(ws, MASTER_COLS)
    order = {OBLIGATORIA: 0, OBLIGATORIA_ESTUDIOS: 1, ALTERNATIVA: 2, DESEABLE: 3}
    for p in sorted((p for p in postings if _requires_master(p)),
                    key=lambda p: (order.get(p.master_required, 9), p.first_seen_at)):
        vals = _row_values(p)
        ws.append([vals[c] for c in MASTER_COLS])
    _finish_sheet(ws, freeze="B2")


def _sheet_descartados(wb: Workbook, rejected: list[JobPosting]) -> None:
    cols = ["Código único del anuncio", "Portal de empleo", "Título del puesto", "Empleador",
            "Ubicación", "Palabra clave utilizada", "Motivo (comparador)", "Enlace original"]
    ws = wb.create_sheet("Descartados")
    _header_row(ws, cols)
    for p in rejected:
        vals = _row_values(p)
        vals["Motivo (comparador)"] = _nd(p.relevance_reason)
        ws.append([vals[c] for c in cols])
    _finish_sheet(ws, freeze="B2")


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
            "general_only": sum(1 for p in items if not _is_specialized(p)),
            "specialized": sum(1 for p in items if _is_specialized(p)),
            "master": sum(1 for p in items if p.master_required in (OBLIGATORIA, OBLIGATORIA_ESTUDIOS)),
            "master_desirable": sum(1 for p in items if p.master_required in _OPTIONAL_MASTER),
            "vacancies": sum(p.vacancies or 0 for p in items),
            "per_portal": Counter(p.portal for p in items),
            "cumulative": acumulado,
        })
        wk += timedelta(days=7)
    return rows


def _sheet_flujo(wb: Workbook, postings: list[JobPosting], weekly: list[dict]) -> None:
    ws = wb.create_sheet("Flujo semanal")
    portals = sorted({p.portal for p in postings})
    _header_row(ws, ["Semana (lunes)", "Avisos nuevos únicos", "Nivel general",
                     "Nivel especializado", "Exigen maestría", "Maestría deseable o alternativa",
                     "Vacantes explícitas"]
                + [f"Nuevos {pt}" for pt in portals] + ["Acumulado"])
    for r in weekly:
        ws.append([r["week"], r["new"], r["general_only"], r["specialized"], r["master"],
                   r["master_desirable"], r["vacancies"]]
                  + [r["per_portal"].get(pt, 0) for pt in portals] + [r["cumulative"]])
    _auto_width(ws)


def _pct(n: int, total: int) -> str:
    return f"{n / total:.1%}" if total else ND


def _sheet_resumen(wb: Workbook, academic_program: str, postings: list[JobPosting],
                   rejected: list[JobPosting], duplicates: list[JobPosting], weekly: list[dict]) -> None:
    ws = wb.create_sheet("Resumen")
    ws.append(["Consolidado de avisos laborales"])
    ws["A1"].font = _BOLD

    n_weeks = len(weekly)
    total = len(postings)
    captured = total + len(rejected)
    specialized = sum(1 for p in postings if _is_specialized(p))
    master_req = sum(1 for p in postings if p.master_required in (OBLIGATORIA, OBLIGATORIA_ESTUDIOS))
    master_alt = sum(1 for p in postings if p.master_required == ALTERNATIVA)
    master_des = sum(1 for p in postings if p.master_required == DESEABLE) + master_alt
    master_nd = sum(1 for p in postings if p.master_required in (None, ND))
    avg = total / n_weeks if n_weeks else 0
    avg_master = (master_req + master_des) / n_weeks if n_weeks else 0

    def kv(k, v):
        ws.append([k, v])
        ws.cell(row=ws.max_row, column=1).font = _BOLD

    kv("Maestría", academic_program)
    kv("Generado", datetime.now().strftime("%Y-%m-%d %H:%M"))
    kv("Primera semana", weekly[0]["week"] if weekly else ND)
    kv("Última semana", weekly[-1]["week"] if weekly else ND)
    kv("Semanas cubiertas", n_weeks)
    kv("Avisos únicos capturados (antes del comparador)", captured)
    kv("  no ingresan: sin coincidencia de keywords (hoja Descartados)", len(rejected))
    kv("Avisos únicos que INGRESAN", total)
    kv("  nivel especializado (coincide keyword especializada)", specialized)
    kv("  nivel general", total - specialized)
    kv("Proporción especializada / total", _pct(specialized, total))
    kv("Exigen maestría (obligatoria o en estudios)", master_req)
    kv("Maestría como opción (deseable o alternativa a diplomado)", master_des)
    kv("  de ellos: alternativa (maestría o diplomado/especialización)", master_alt)
    kv("Proporción que pide maestría / total", _pct(master_req + master_des, total))
    kv("  sin texto de requisitos (no determinado)", master_nd)
    kv("Duplicados entre portales descartados", len(duplicates))
    kv("Vacantes explícitas (suma)", sum(p.vacancies or 0 for p in postings))
    kv("Promedio semanal de avisos nuevos", round(avg, 1))
    kv("Flujo anualizado referencial (promedio x 52)", round(avg * 52))
    kv("Promedio semanal que pide maestría", round(avg_master, 1))
    kv("Flujo anualizado que pide maestría (x 52)", round(avg_master * 52))
    ws.append([])
    ws.append(["Nota: el flujo anualizado es una referencia (promedio semanal observado x 52), "
               "no una proyeccion; la primera semana incluye avisos que ya estaban publicados "
               "al iniciar la recopilacion."])

    fields = Counter(f.strip() for p in postings if _requires_master(p) and p.master_field not in (None, ND)
                     for f in p.master_field.split(";"))
    if fields:
        ws.append([])
        _header_row(ws, ["Maestría requerida en", "Avisos"])
        for f, n in fields.most_common(25):
            ws.append([f, n])
    ws.append([])
    _header_row(ws, ["Ubicación", "Avisos únicos"])
    for city, n in Counter(p.city or ND for p in postings).most_common():
        ws.append([city, n])
    ws.append([])
    _header_row(ws, ["Portal", "Avisos únicos"])
    for portal, n in Counter(p.portal for p in postings).most_common():
        ws.append([portal, n])
    ws.column_dimensions["A"].width = 60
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
