"""Comparador final (processing/relevance.py) y requisitos academicos (processing/requirements.py)."""
import pytest

from processing import relevance as rel
from processing import requirements as req

KW = {
    "derecho registral": "especializada",
    "abogado registral": "especializada",
    "gestion de obras": "especializada",
    "oficina tecnica obra": "especializada",
    "abogado": "general",
    "ingeniero civil": "general",
}


@pytest.mark.parametrize("title,desc,status,level", [
    ("Abogada Registral Sr.", None, rel.INGRESA, rel.ESPECIALIZADA),        # genero + titulo
    ("Abogados corporativos", None, rel.INGRESA, rel.GENERAL),              # plural
    ("Ing. Civil - Oficina Técnica de Obras", None, rel.INGRESA, rel.ESPECIALIZADA),  # abreviatura
    ("Asistente legal", "Deseable experiencia en Derecho Registral.", rel.INGRESA, rel.ESPECIALIZADA),
    ("Coordinador", "Gestión integral de obras civiles", rel.INGRESA, rel.ESPECIALIZADA),  # 1 palabra intermedia
    ("Operario de Limpieza", "Limpieza de oficinas", rel.NO_INGRESA, None),
    ("Asesor comercial inmobiliario", None, rel.NO_INGRESA, None),
])
def test_comparator(title, desc, status, level):
    d = rel.evaluate(title, [desc], KW)
    assert (d.status, d.level) == (status, level)


def test_scattered_words_in_description_do_not_match():
    # "derecho" y "registral" sueltos y lejos no son la frase "derecho registral"
    d = rel.evaluate("Analista", ["Conocimientos de derecho laboral y tributario. Manejo del sistema "
                                  "de gestion documental registral interno."], {"derecho registral": "especializada"})
    assert d.status == rel.NO_INGRESA


def test_rejection_reason_mentions_missing_description():
    d = rel.evaluate("Jefe de Oficina Técnica", [None], KW)
    assert d.status == rel.NO_INGRESA and "descripcion" in d.reason


@pytest.mark.parametrize("text,master,field", [
    ("Título profesional de abogado, colegiado. Maestría en Derecho Registral y/o Notarial (deseable).",
     req.DESEABLE, "Derecho Registral y/o Notarial"),
    ("Grado de Magíster en Gestión de Proyectos o afines. 5 años de experiencia.", req.OBLIGATORIA,
     "Gestión de Proyectos"),
    ("Estudios de maestría en Gerencia de la Construcción.", req.OBLIGATORIA_ESTUDIOS,
     "Gerencia de la Construcción"),
    ("MBA de preferencia.", req.DESEABLE, "Administración de Empresas (MBA)"),
    ("Educación mínima: Maestría", req.OBLIGATORIA, req.ND),
    ("Ofrecemos financiamiento de maestría. Requisito: bachiller en administración.", req.NO, req.ND),
    ("Scrum Master con experiencia. Egresado universitario.", req.NO, req.ND),
    # La maestria es una opcion mas, no una exigencia
    ("Especialización o maestría en derecho corporativo, empresarial o laboral.", req.ALTERNATIVA,
     "derecho corporativo, empresarial o laboral"),
    ("Maestría o Diplomado en Gestión de Proyectos o Gestión de la Calidad.", req.ALTERNATIVA,
     "Gestión de Proyectos o Gestión de la Calidad"),
    ("(Deseable egresado de maestría o con especialización en Derecho Inmobiliario o Registral).",
     req.DESEABLE, "Derecho Inmobiliario o Registral"),
    # Especialidades largas y "o materias relacionadas"
    ("Deseable maestría en Derecho de la Empresa, Derecho Minero, Derecho Corporativo, Derecho Ambiental "
     "o materias relacionadas.", req.DESEABLE,
     "Derecho de la Empresa, Derecho Minero, Derecho Corporativo, Derecho Ambiental"),
    ("Deseable contar con maestría en curso.", req.DESEABLE, req.ND),
])
def test_master_requirement(text, master, field):
    r = req.extract("Puesto", [text])
    assert r.master == master
    assert r.master_field == field


def test_requirements_summary_and_no_text():
    r = req.extract("Abogado", ["Maestría en Derecho Civil. Título profesional y colegiatura vigente."])
    assert r.summary.startswith("Maestría en Derecho Civil — obligatoria")
    assert "Título profesional" in r.summary
    assert req.extract("Abogado", [None]).summary == req.ND
    assert req.extract("Analista", ["Bachiller en derecho."]).summary == "Bachiller"
