"""
Consolidacion de avisos ENTRE corridas (metodologia de estimacion de
demanda, dic 2026).

Cada corrida semanal es un Estudio independiente; la deduplicacion de
processing/deduplicator.py solo opera dentro de un estudio. Este modulo
mantiene la tabla job_postings: un registro por aviso unico por maestria,
a lo largo de las 12 semanas, para poder contar avisos NUEVOS por semana.

Reglas:
  1. Mismo (maestria, portal, source_id) -> es el mismo aviso: se actualiza
     last_seen_at / times_seen, se suman keywords y tipo de busqueda.
  2. Aviso nuevo con mismo titulo+empresa+ciudad normalizados que otro ya
     registrado (otro portal o republicado con otro ID) y fechas a <= 30
     dias -> se guarda con duplicate_of_id = original y NO cuenta como
     nuevo. Sin empresa no se compara (evita fusionar avisos distintos).
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

import json
import logging
from pathlib import Path

import yaml

from database.models import JobPosting, RawJob, StudyTemplate
from processing import relevance, requirements
from processing.normalizer import normalize_title


def normalize_text(text: str | None) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", text.lower()).strip()

logger = logging.getLogger("sivml.consolidation")

DUPLICATE_WINDOW_DAYS = 30

_PROGRAM_PREFIXES = {
    "maestria en derecho registral y notarial": "DRN",
    "maestria en proyectos de la construccion": "MPC",
}

_POSTGRAD_RE = re.compile(r"(maestr[ií]a|magister|mag[ií]ster|posgrado|postgrado|doctorado|\bmba\b)", re.IGNORECASE)
_VACANCIES_RE = re.compile(r"(?:(\d{1,3})\s+vacantes?\b|vacantes?\s*:?\s*(\d{1,3})\b)", re.IGNORECASE)


def program_prefix(academic_program: str) -> str:
    key = normalize_text(academic_program)
    if key in _PROGRAM_PREFIXES:
        return _PROGRAM_PREFIXES[key]
    words = [w for w in key.replace("maestria en", "").split() if w not in {"de", "la", "y", "en", "del"}]
    return ("".join(w[0] for w in words)[:4] or "AV").upper()


def fingerprint(title: str | None, company: str | None, city: str | None) -> str | None:
    if not title or not company:
        return None
    return "|".join(normalize_text(x) for x in (normalize_title(title) or title, company, city or ""))


def parse_vacancies(vacancies_raw: str | None, description: str | None) -> int | None:
    if vacancies_raw:
        m = re.search(r"\d+", vacancies_raw)
        if m:
            return int(m.group())
    if description:
        m = _VACANCIES_RE.search(description)
        if m:
            return int(m.group(1) or m.group(2))
    return None


def extract_postgrad(postgrad_raw: str | None, description: str | None) -> str | None:
    """Texto LITERAL del aviso que menciona posgrado -- nunca se infiere."""
    if postgrad_raw:
        return postgrad_raw
    if not description:
        return None
    sentences = re.split(r"(?<=[.;\n])\s*", description)
    hits = [s.strip() for s in sentences if _POSTGRAD_RE.search(s)]
    return " ".join(hits)[:1000] or None


def _merge_keywords(posting: JobPosting, keyword_field: str | None) -> None:
    kws = posting.keywords
    for kw in (keyword_field or "").split("|"):
        kw = kw.strip()
        if kw and kw not in kws:
            kws.append(kw)
    posting.keywords = kws


def _mark_search_type(posting: JobPosting, search_type: str | None) -> None:
    if search_type == "general":
        posting.found_general = True
    elif search_type == "especializada":
        posting.found_specialized = True


def _find_duplicate_target(session: Session, academic_program: str, fp: str,
                           posted, seen_at: datetime, exclude_id: int | None) -> JobPosting | None:
    candidates = session.scalars(
        select(JobPosting).where(
            JobPosting.academic_program == academic_program,
            JobPosting.fingerprint == fp,
            JobPosting.duplicate_of_id.is_(None),
        )
    ).all()
    window = timedelta(days=DUPLICATE_WINDOW_DAYS)
    for c in candidates:
        if c.id == exclude_id:
            continue
        if posted and c.posted_date:
            if abs(posted - c.posted_date) <= window:
                return c
        elif abs(seen_at - c.last_seen_at) <= window:
            return c
    return None


def consolidate_study(session: Session, study_id: str, academic_program: str,
                      search_type: str | None) -> dict:
    """
    Vuelca los raw_jobs de un estudio al registro unico de su maestria.
    Devuelve {"new": n, "updated": n, "duplicates": n}.
    """
    stats = {"new": 0, "updated": 0, "duplicates": 0}
    raw_jobs = session.scalars(
        select(RawJob).where(RawJob.study_id == study_id).order_by(RawJob.id)
    ).all()
    prefix = program_prefix(academic_program)

    for raw in raw_jobs:
        seen_at = raw.scraped_at or datetime.utcnow()
        existing = session.scalars(
            select(JobPosting).where(
                JobPosting.academic_program == academic_program,
                JobPosting.portal == raw.portal,
                JobPosting.source_id == raw.source_id,
            )
        ).first()

        if existing is not None:
            if existing.last_study_id != study_id:
                existing.times_seen = (existing.times_seen or 0) + 1
                existing.last_study_id = study_id
            existing.last_seen_at = max(existing.last_seen_at, seen_at)
            _merge_keywords(existing, raw.keyword_matched)
            _mark_search_type(existing, search_type)
            if not existing.description and raw.description_raw:
                existing.description = raw.description_raw
            if existing.posted_date is None and raw.posted_date:
                existing.posted_date = raw.posted_date
            target = session.get(JobPosting, existing.duplicate_of_id) if existing.duplicate_of_id else None
            if target is not None:
                _merge_keywords(target, raw.keyword_matched)
                _mark_search_type(target, search_type)
            stats["updated"] += 1
            continue

        posting = JobPosting(
            academic_program=academic_program,
            portal=raw.portal,
            source_id=raw.source_id,
            url=raw.url,
            fingerprint=fingerprint(raw.title, raw.company, raw.city),
            title=raw.title,
            company=raw.company,
            city=raw.city,
            sector=raw.sector_raw,
            posted_date=raw.posted_date,
            vacancies=parse_vacancies(raw.vacancies_raw, raw.description_raw),
            description=raw.description_raw,
            education=raw.education_raw,
            postgrad=extract_postgrad(raw.postgrad_raw, raw.description_raw),
            experience=raw.experience_raw,
            skills=raw.skills_raw,
            first_seen_at=seen_at,
            last_seen_at=seen_at,
            times_seen=1,
            first_study_id=study_id,
            last_study_id=study_id,
        )
        posting.keywords = []
        _merge_keywords(posting, raw.keyword_matched)
        _mark_search_type(posting, search_type)

        if posting.fingerprint:
            target = _find_duplicate_target(session, academic_program, posting.fingerprint,
                                            posting.posted_date, seen_at, exclude_id=None)
            if target is not None:
                posting.duplicate_of_id = target.id
                _merge_keywords(target, raw.keyword_matched)
                _mark_search_type(target, search_type)
                target.last_seen_at = max(target.last_seen_at, seen_at)
                stats["duplicates"] += 1
            else:
                stats["new"] += 1
        else:
            stats["new"] += 1

        session.add(posting)
        session.flush()
        posting.code = f"{prefix}-{posting.id:06d}"

    session.flush()
    ok, ko = evaluate_program(session, academic_program)
    session.commit()
    logger.info(f"Comparador {academic_program}: {ok} ingresan, {ko} no ingresan (historico completo)")
    return stats


def program_keywords(session: Session, academic_program: str) -> dict[str, str]:
    """
    {keyword: "especializada"|"general"} de TODAS las plantillas de la
    maestria. Si no hay plantillas (estudios sueltos / tests), se usan las
    keywords que efectivamente trajeron avisos, tipadas por la busqueda.
    """
    kws: dict[str, str] = {}
    for tpl in session.scalars(select(StudyTemplate).where(
            StudyTemplate.academic_program == academic_program,
            StudyTemplate.search_type.is_not(None))).all():
        for kw in tpl.keywords:
            if kws.get(kw) != "especializada":
                kws[kw] = tpl.search_type
    if kws:
        return kws
    for p in session.scalars(select(JobPosting).where(JobPosting.academic_program == academic_program)).all():
        for kw in p.keywords:
            if kws.get(kw) != "especializada":
                kws[kw] = "especializada" if p.found_specialized else "general"
    return kws


_TERMS_PATH = Path(__file__).resolve().parent.parent / "config" / "comparator_terms.yaml"


def area_terms(academic_program: str, path: Path | None = None) -> tuple[list[str], list[str]]:
    """(terms, exclude) del vocabulario del area de la maestria (config/comparator_terms.yaml)."""
    path = path or _TERMS_PATH
    if not path.exists():
        return [], []
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    key = normalize_text(academic_program)
    for prog, cfg in data.items():
        if normalize_text(prog) == key:
            cfg = cfg or {}
            return list(cfg.get("terms") or []), list(cfg.get("exclude") or [])
    return [], []


def evaluate_posting(p: JobPosting, keywords_by_type: dict[str, str],
                     terms: tuple[list[str], list[str]] = ([], [])) -> None:
    """Comparador + requisitos sobre un aviso (idempotente: se puede re-evaluar)."""
    texts = [p.description, p.education, p.postgrad, p.skills]
    d = relevance.evaluate(p.title, texts, keywords_by_type, terms[0], terms[1])
    p.relevance_status = d.status
    p.relevance_level = d.level
    p.relevance_reason = d.reason
    p.matched_keywords_json = json.dumps(d.matched, ensure_ascii=False)
    r = requirements.extract(p.title, texts)
    p.degree_required = r.degree
    p.master_required = r.master
    p.master_field = r.master_field
    p.requirements_summary = r.summary


def evaluate_program(session: Session, academic_program: str) -> tuple[int, int]:
    """
    Pasa TODOS los avisos de la maestria por el comparador, en orden de
    llegada (first_seen_at). Re-evaluar todo (y no solo lo nuevo) hace que un
    cambio de keywords o una descripcion que llego despues se reflejen en el
    historico. Costo: milisegundos por aviso. Devuelve (ingresan, no ingresan).
    """
    kws = program_keywords(session, academic_program)
    terms = area_terms(academic_program)
    ok = ko = 0
    for p in session.scalars(select(JobPosting).where(
            JobPosting.academic_program == academic_program
    ).order_by(JobPosting.first_seen_at, JobPosting.id)).all():
        evaluate_posting(p, kws, terms)
        if p.relevance_status == relevance.INGRESA:
            ok += 1
        else:
            ko += 1
    return ok, ko


def unique_postings(session: Session, academic_program: str,
                    status: str | None = relevance.INGRESA) -> list[JobPosting]:
    """
    Avisos unicos (sin duplicados entre portales) de una maestria. Por
    defecto solo los que el comparador deja ingresar; status=None = todos.
    Los avisos aun sin evaluar (relevance_status NULL) cuentan como ingresan.
    """
    q = select(JobPosting).where(
        JobPosting.academic_program == academic_program,
        JobPosting.duplicate_of_id.is_(None),
    )
    if status == relevance.INGRESA:
        q = q.where((JobPosting.relevance_status == status) | JobPosting.relevance_status.is_(None))
    elif status is not None:
        q = q.where(JobPosting.relevance_status == status)
    return list(session.scalars(q.order_by(JobPosting.first_seen_at, JobPosting.id)).all())


def duplicate_postings(session: Session, academic_program: str) -> list[JobPosting]:
    return list(session.scalars(
        select(JobPosting).where(
            JobPosting.academic_program == academic_program,
            JobPosting.duplicate_of_id.is_not(None),
        ).order_by(JobPosting.id)
    ).all())
