"""
Requisitos academicos de un aviso (dic 2026): que grado pide y, si pide
maestria (magister / master / MBA), si es obligatoria o deseable y en que
especialidad. El cliente prioriza los avisos que exigen maestria: son los
que miden la demanda real del programa.

Solo se lee lo que el aviso dice textualmente (titulo, formacion, posgrado,
descripcion, funciones) -- nunca se infiere. Sin texto -> "No determinado".

Clasificacion de la maestria:
  - "Obligatoria"            -> pide el grado (magister, maestria concluida, MBA...)
  - "Obligatoria (estudios)" -> acepta estudios de maestria en curso / concluidos sin grado
  - "Alternativa"            -> la acepta como una opcion mas ("maestria o diplomado
                                en...", "especializacion o maestria"): no la exige
  - "Deseable"               -> la menciona con "deseable", "de preferencia", "valorable"...
  - "No"                     -> hay texto del aviso y no menciona maestria
  - "No determinado"         -> el aviso no trae texto de requisitos
Menciones que no son requisito (beneficios: "te financiamos la maestria",
"becas de maestria") se ignoran.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

ND = "No determinado"
OBLIGATORIA = "Obligatoria"
OBLIGATORIA_ESTUDIOS = "Obligatoria (estudios)"
ALTERNATIVA = "Alternativa (o diplomado/especialización)"
DESEABLE = "Deseable"
NO = "No"
REQUIRES_MASTER = (OBLIGATORIA, OBLIGATORIA_ESTUDIOS, ALTERNATIVA, DESEABLE)
_RANK = {OBLIGATORIA: 4, OBLIGATORIA_ESTUDIOS: 3, ALTERNATIVA: 2, DESEABLE: 1}


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if not unicodedata.combining(c)).lower()


_MASTER_RE = re.compile(
    r"\b(maestrias?|magister|master(?:s|'s)?\s+(?:en|in|of|degree)|m\.b\.a|mba)\b"
)
_DESIRABLE_RE = re.compile(
    r"deseable|de preferencia|preferentemente|preferible|valorable|se valorara|valorado|"
    r"\bplus\b|opcional|no indispensable|no excluyente|sera un plus|nice to have|preferred"
)
_IN_PROGRESS_RE = re.compile(
    r"estudios? de (?:maestria|posgrado|postgrado)|maestria (?:en curso|trunca|concluida)|"
    r"cursando (?:una )?maestria|egresad[oa] de (?:la )?maestria|estudiante de maestria"
)
_OTHER_STUDIES = r"(?:diplomados?|especializacion(?:es)?|cursos?|programas?|posgrados?|postgrados?|segunda especialidad)"
# "especializacion o maestria", "maestria o diplomado en", "egresado de maestria o con especializacion"
_ALTERNATIVE_RE = re.compile(
    rf"\b{_OTHER_STUDIES}\b(?:\s+(?:de|en)\s+\w+)?\s*(?:y/o|o|u)\s+(?:una?\s+)?(?:maestria|magister)\b|"
    rf"\b(?:maestrias?|magister)\s*(?:y/o|o|u)\s+(?:con\s+)?(?:una?\s+)?{_OTHER_STUDIES}\b"
)
_NOT_REQUIREMENT_RE = re.compile(
    r"beneficio|financiamiento|financiamos|subvencion|beca|convenio|descuento|te apoyamos|"
    r"apoyo para|linea de carrera|ofrecemos|capacitacion continua"
)
_FIELD_RE = re.compile(
    r"(?:maestr[ií]as?|mag[ií]ster|master|mba)\s*(?:\([^)]*\)\s*)?"
    r"(?:(?:y/o|o|u)\s+(?:con\s+)?(?:una?\s+)?(?:mba|diplomados?|especializaci[oó]n|posgrado|postgrado)\s+)?"
    r"(?:en|de)\s+(.{3,160}?)"
    r"(?=[.;:\n•\r\t|]|\s+(?:y/o|o)\s+(?:afines|similares|carreras|doctorado)|,\s*(?:con|de preferencia|deseable)|"
    r"\s+(?:deseable|de preferencia|concluida|en curso|con\b)|$)",
    re.IGNORECASE,
)

# Grados de mayor a menor (para "grado requerido").
_DEGREES = [
    ("Doctorado", re.compile(r"\bdoctorado\b|\bph\.?\s?d\b|grado de doctor\b")),
    ("Maestría", _MASTER_RE),
    ("Posgrado / especialización", re.compile(r"\bposgrado\b|\bpostgrado\b|\bsegunda especialidad\b|\bdiplomado\b")),
    ("Título profesional", re.compile(r"titulo profesional|\btitulad[oa]\b|\bcolegiad[oa]\b|\bhabilitad[oa]\b|colegiatura")),
    ("Bachiller", re.compile(r"\bbachiller\b")),
    ("Universitario (egresado / estudiante)", re.compile(r"\begresad[oa]\b|\buniversitari[oa]\b|estudiante universitari|grado universitario")),
    ("Técnico", re.compile(r"tecnico superior|tecnico profesional|estudios tecnicos|\binstituto\b|tecnica completa|tecnico completo")),
    ("Secundaria", re.compile(r"secundaria completa|\bsecundaria\b")),
]


@dataclass
class Requirements:
    degree: str          # grado mas alto que menciona el aviso
    master: str          # OBLIGATORIA / OBLIGATORIA_ESTUDIOS / DESEABLE / NO / ND
    master_field: str    # especialidad de la maestria pedida, o ND
    summary: str         # texto de la columna "Requisitos"


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.;\n•])\s*|\s{2,}", text) if s and s.strip()]


def _clean_field(raw: str) -> str:
    f = re.sub(r"\s*\((?:[^)]*(?:deseable|preferencia|indispensable|obligatori)[^)]*)\)", "", raw, flags=re.IGNORECASE)
    f = re.sub(r"\s+", " ", f).strip(" ,-–:/")
    f = re.sub(r"\s+(?:o|y/o)\s+afines.*$", "", f, flags=re.IGNORECASE)
    f = re.sub(r",?\s+(?:o|y/o)\s+(?:materias|carreras|campos|areas|áreas|temas)\s+(?:afines|similares|relacionad\w*).*$",
               "", f, flags=re.IGNORECASE)
    if f.count(")") > f.count("("):
        f = f.replace(")", "")
    if f.count("(") > f.count(")"):
        f = f[:f.rfind("(")]
    f = f.strip(" ,-–:/")
    # "maestria en curso / en proceso" describes the state, not the field.
    if re.match(r"(?:curso|proceso|progreso|marcha|preferencia|preferible)\b", f, flags=re.IGNORECASE):
        return ""
    if len(f) > 100:
        f = f[:100].rsplit(" ", 1)[0] + "…"
    return f.rstrip(" ,") if len(f) >= 3 else ""


def extract(title: str | None, texts: list[str | None]) -> Requirements:
    parts = [t for t in [title, *texts] if t and t.strip()]
    has_body = any(t and t.strip() for t in texts)
    if not parts:
        return Requirements(ND, ND, ND, ND)
    full = "\n".join(parts)

    master_state = None
    fields: list[str] = []
    for sent in _sentences(full):
        ns = _norm(sent)
        if not _MASTER_RE.search(ns):
            continue
        if _NOT_REQUIREMENT_RE.search(ns):
            continue
        if _DESIRABLE_RE.search(ns):
            state = DESEABLE
        elif _ALTERNATIVE_RE.search(ns):
            state = ALTERNATIVA
        elif _IN_PROGRESS_RE.search(ns):
            state = OBLIGATORIA_ESTUDIOS
        else:
            state = OBLIGATORIA
        if master_state is None or _RANK[state] > _RANK[master_state]:
            master_state = state
        for m in _FIELD_RE.finditer(sent):
            f = _clean_field(m.group(1))
            if f and f.lower() not in (x.lower() for x in fields):
                fields.append(f)
        if re.search(r"\bm\.b\.a\b|\bmba\b", ns) and "Administración de Empresas (MBA)" not in fields:
            fields.append("Administración de Empresas (MBA)")

    nfull = _norm(full)
    degree = next((name for name, rx in _DEGREES
                   if (name != "Maestría" or master_state) and rx.search(nfull)), None)

    if master_state is None:
        master = NO if has_body else ND
    else:
        master = master_state
    master_field = "; ".join(fields[:3]) if fields else (ND if master_state else ND)

    if master in REQUIRES_MASTER:
        summary = "Maestría" + (f" en {master_field}" if fields else " (especialidad no indicada)")
        summary += f" — {master.lower()}"
        lower = next((n for n, rx in _DEGREES[2:] if rx.search(nfull)), None)
        if lower:
            summary += f"; además: {lower}"
    elif degree:
        summary = degree
    else:
        summary = "No especifica grado" if has_body else ND
    return Requirements(degree or (ND if not has_body else "No especifica"), master, master_field, summary)
