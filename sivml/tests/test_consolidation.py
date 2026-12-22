"""Tests del registro unico entre corridas y del Excel consolidado."""
import os
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import json
from datetime import date, datetime
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.models import JobPosting, RawJob, Study
from database.session import Base
from exports.consolidated_exporter import BASE_COLS, ND, export_consolidated
from processing.consolidation import (
    consolidate_study, extract_postgrad, parse_vacancies, unique_postings,
)

PROG = "Maestría en Derecho Registral y Notarial"


@pytest.fixture()
def session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def _study(session, sid):
    session.add(Study(id=sid, name=sid, academic_program=PROG, status="completed"))
    session.commit()


def _raw(session, sid, portal, source_id, when, title="Abogado Registral", company="Sunarp",
         city="Lima", kw="abogado registral", **extra):
    session.add(RawJob(study_id=sid, portal=portal, source_id=source_id, url=f"http://x/{source_id}",
                       scraped_at=when, title=title, company=company, city=city,
                       keyword_matched=kw, **extra))
    session.commit()


def test_same_posting_across_runs_counts_once(session):
    _study(session, "s1"); _study(session, "s2")
    _raw(session, "s1", "computrabajo", "A1", datetime(2026, 12, 21, 8))
    _raw(session, "s2", "computrabajo", "A1", datetime(2026, 12, 28, 8), kw="derecho registral")

    assert consolidate_study(session, "s1", PROG, "especializada")["new"] == 1
    assert consolidate_study(session, "s2", PROG, "especializada") == {"new": 0, "updated": 1, "duplicates": 0}

    [p] = unique_postings(session, PROG)
    assert p.code == "DRN-000001"
    assert p.times_seen == 2
    assert p.first_seen_at.date() == date(2026, 12, 21)
    assert p.last_seen_at.date() == date(2026, 12, 28)
    assert p.keywords == ["abogado registral", "derecho registral"]


def test_cross_portal_duplicate_is_linked_not_counted(session):
    _study(session, "s1")
    _raw(session, "s1", "computrabajo", "A1", datetime(2026, 12, 21), posted_date=date(2026, 12, 20))
    _raw(session, "s1", "bumeran", "B9", datetime(2026, 12, 21), title="ABOGADO REGISTRAL",
         company="SUNARP", city="lima", posted_date=date(2026, 12, 19))

    stats = consolidate_study(session, "s1", PROG, "especializada")
    assert stats == {"new": 1, "updated": 0, "duplicates": 1}
    dup = session.query(JobPosting).filter_by(portal="bumeran").one()
    assert dup.duplicate_of_id is not None


def test_missing_company_is_never_fuzzy_merged(session):
    _study(session, "s1")
    _raw(session, "s1", "computrabajo", "A1", datetime(2026, 12, 21), company=None)
    _raw(session, "s1", "bumeran", "B9", datetime(2026, 12, 21), company=None)
    assert consolidate_study(session, "s1", PROG, "general")["new"] == 2


def test_general_and_specialized_flags_merge(session):
    _study(session, "g"); _study(session, "e")
    _raw(session, "g", "computrabajo", "A1", datetime(2026, 12, 21), kw="abogado")
    _raw(session, "e", "computrabajo", "A1", datetime(2026, 12, 21), kw="abogado registral")
    consolidate_study(session, "g", PROG, "general")
    consolidate_study(session, "e", PROG, "especializada")
    [p] = unique_postings(session, PROG)
    assert p.found_general and p.found_specialized


def test_parse_helpers():
    assert parse_vacancies("3", None) == 3
    assert parse_vacancies(None, "Se requieren 2 vacantes para Lima") == 2
    assert parse_vacancies(None, "Sin datos") is None
    assert "Maestría" in extract_postgrad(None, "Título de abogado. Deseable Maestría en Derecho Registral. Otro.")
    assert extract_postgrad(None, "Solo título profesional.") is None


def test_consolidated_excel(session, tmp_path):
    _study(session, "s1"); _study(session, "s2")
    _raw(session, "s1", "talentoperu", "833761", datetime(2026, 12, 21), vacancies_raw="2",
         sector_raw="Sector público", postgrad_raw="Maestría en Derecho Registral (obligatorio)")
    _raw(session, "s2", "computrabajo", "Z1", datetime(2027, 1, 5), title="Abogado Notario Adjunto",
         company="Notaria X", kw="abogado")
    # Traido por la busqueda pero sin la keyword en ningun lado -> no ingresa
    _raw(session, "s2", "computrabajo", "Z2", datetime(2027, 1, 5), title="Operario de limpieza",
         company="Limpia SAC", kw="abogado", description_raw="Limpieza de oficinas.")
    consolidate_study(session, "s1", PROG, "especializada")
    consolidate_study(session, "s2", PROG, "general")

    path = export_consolidated(session, PROG, tmp_path)
    wb = load_workbook(path)
    assert wb.sheetnames == ["Resumen", "Base acumulada", "Exigen maestría", "Flujo semanal",
                             "Descartados", "Duplicados"]

    base = wb["Base acumulada"]
    header = [c.value for c in base[1]]
    assert header == BASE_COLS
    rows = [dict(zip(header, [c.value for c in r])) for r in base.iter_rows(min_row=2)]
    assert len(rows) == 2
    assert rows[0]["Número de vacantes"] == 2
    assert rows[0]["Exige maestría"] == "Obligatoria"
    assert rows[0]["Maestría requerida en"] == "Derecho Registral"
    assert rows[0]["Nivel (comparador)"] == "Especializada"
    assert rows[1]["Número de vacantes"] == ND
    assert rows[1]["Sector económico"] == ND
    assert rows[1]["Encontrado por"] == "General"
    assert rows[1]["Nivel (comparador)"] == "General"
    assert rows[1]["Exige maestría"] == ND   # sin texto de requisitos

    master = [[c.value for c in r] for r in wb["Exigen maestría"].iter_rows(min_row=2)]
    assert len(master) == 1 and master[0][0] == rows[0]["Código único del anuncio"]

    desc = [[c.value for c in r] for r in wb["Descartados"].iter_rows(min_row=2)]
    assert len(desc) == 1 and desc[0][2] == "Operario de limpieza"

    flujo = [[c.value for c in r] for r in wb["Flujo semanal"].iter_rows(min_row=2)]
    # 3 semanas (21-dic, 28-dic vacia, 4-ene) -- la semana sin avisos aparece en 0
    assert [r[1] for r in flujo] == [1, 0, 1]
    assert flujo[-1][-1] == 2  # acumulado (solo los que ingresan)


def test_program_keywords_come_from_all_templates(session):
    from database.models import StudyTemplate
    from processing.consolidation import program_keywords
    for name, st, kws in [("e", "especializada", ["abogado registral"]), ("g", "general", ["abogado"])]:
        t = StudyTemplate(name=name, academic_program=PROG, search_type=st, max_pages=1,
                          delay_min=0, delay_max=0, headless=True)
        t.keywords = kws; t.cities = ["Lima"]; t.portals = ["computrabajo"]
        session.add(t)
    session.commit()
    assert program_keywords(session, PROG) == {"abogado registral": "especializada", "abogado": "general"}

    # Traido por la busqueda GENERAL pero su contenido es especializado
    _study(session, "g1")
    _raw(session, "g1", "computrabajo", "A1", datetime(2026, 12, 21), title="Abogada Registral", kw="abogado")
    consolidate_study(session, "g1", PROG, "general")
    [p] = unique_postings(session, PROG)
    assert p.relevance_level == "Especializada" and p.found_general


def test_rotated_keywords():
    import weekly_run
    tpl = SimpleNamespace(keywords=["a", "b", "c"], search_type="general", run_count=4)
    assert weekly_run._rotated_keywords(tpl) == ["b", "c", "a"]
    legacy = SimpleNamespace(keywords=["a", "b", "c"], search_type=None, run_count=4)
    assert weekly_run._rotated_keywords(legacy) == ["a", "b", "c"]
