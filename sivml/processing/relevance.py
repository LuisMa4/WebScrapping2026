"""
Comparador final (dic 2026): decide si un aviso INGRESA o NO al Excel
consolidado de una maestria, segun la coincidencia de sus keywords.

Por que hace falta: los portales devuelven resultados muy sueltos (en la
corrida del 2026-12-22, Computrabajo trajo "Operario de limpieza" o
"Asesor de seguros" para "derecho registral"; ~50% de los avisos no
contenian la keyword). Contarlos inflaria la demanda estimada.

Regla (determinista, sin inferencias):
  - Se compara contra TODAS las keywords de la maestria (plantillas
    especializada + general), no solo la que trajo el aviso: un aviso
    traido por "derecho registral" que en realidad es "Abogado" cuenta
    como General, y uno traido por "abogado" que es "Abogado registral"
    cuenta como Especializado. Asi la proporcion especializada/total se
    mide por el CONTENIDO del aviso, no por la busqueda que lo encontro.
  - Coincide en TITULO si todas las palabras significativas de la keyword
    estan en el titulo (cualquier orden).
  - Coincide en TEXTO (descripcion, formacion, posgrado, funciones) si las
    palabras aparecen en orden y juntas (se toleran 2 palabras intermedias:
    "gestion integral de obras" coincide con "gestion de obras"). SOLO para
    keywords tematicas: las que son un CARGO ("residente de obra",
    "abogado", "arquitecto") solo cuentan en el titulo -- en la descripcion
    suelen ser contexto ("coordinar con el residente de obra"; "arquitecto
    de software" en un aviso de TI). Detectado en vivo 2026-12-22.
  - Vocabulario del area (config/comparator_terms.yaml, solo titulo): un
    "Asistente Legal" o un "Especialista en Infraestructura" no repite una
    keyword literal pero es del area -> ingresa como General. Con terminos
    de exclusion ("software", "procesal"...) para nivel General.
  - Comparacion sin tildes ni mayusculas, con singular/plural y
    masculino/femenino unificados (abogada = abogados = abogado) y
    abreviaturas comunes (Ing., Arq., Abog.).
  - Ingresa si coincide al menos una keyword. Nivel = Especializada si
    coincide alguna keyword especializada; si no, General.

Corre dentro de la consolidacion (despues del scraping, en orden de
llegada de los avisos), asi nunca interrumpe ni ralentiza la busqueda y se
puede re-evaluar el historico completo si cambian las keywords.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

INGRESA = "Ingresa"
NO_INGRESA = "No ingresa"
ESPECIALIZADA = "Especializada"
GENERAL = "General"

_STOPWORDS = {"de", "del", "la", "las", "el", "los", "y", "e", "o", "u", "en", "para", "con",
              "a", "al", "por", "un", "una"}
_ABBREVIATIONS = {"ing": "ingeniero", "arq": "arquitecto", "abog": "abogado", "dr": "doctor",
                  "proy": "proyecto", "const": "construccion", "adm": "administracion"}
_PHRASE_GAP = 2  # palabras intermedias toleradas en una coincidencia en el texto
# Primera palabra que hace de una keyword un CARGO (solo cuenta en el titulo).
_ROLE_WORDS = {"abogado", "asesor", "especialista", "gerente", "director", "jefe", "residente",
               "supervisor", "ingeniero", "arquitecto", "docente", "coordinador", "analista",
               "asistente", "notario", "registrador", "planner", "administrador"}


def _strip_accents(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if not unicodedata.combining(c))


def stem(word: str) -> str:
    """Raiz liviana para espanol: unifica plural y genero."""
    if len(word) > 5 and word.endswith("es") and word[-3] in "nlrdz":
        word = word[:-2]          # construcciones -> construccion, notariales -> notarial
    elif len(word) > 3 and word.endswith("s"):
        word = word[:-1]          # obras -> obra, gerentes -> gerente
    if len(word) > 4 and word[-1] in "ao":
        word = word[:-1]          # abogada / abogado -> abogad
    return word


def tokens(text: str | None) -> list[str]:
    words = re.findall(r"[a-z0-9]+", _strip_accents((text or "").lower()))
    return [stem(_ABBREVIATIONS.get(w, w)) for w in words]


def keyword_tokens(keyword: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", _strip_accents(keyword.lower()))
    return [stem(_ABBREVIATIONS.get(w, w)) for w in words if w not in _STOPWORDS]


def is_role_keyword(keyword: str) -> bool:
    words = re.findall(r"[a-z0-9]+", _strip_accents(keyword.lower()))
    return bool(words) and stem(_ABBREVIATIONS.get(words[0], words[0])) in {stem(w) for w in _ROLE_WORDS}


def _contains_seq(seq: list[str], title_tokens: list[str]) -> bool:
    n = len(seq)
    return n > 0 and any(title_tokens[i:i + n] == seq for i in range(len(title_tokens) - n + 1))


def _in_title(kw: list[str], title_set: set[str]) -> bool:
    return bool(kw) and all(t in title_set for t in kw)


def _in_text(kw: list[str], text: list[str], positions: dict[str, list[int]]) -> bool:
    if not kw:
        return False
    for start in positions.get(kw[0], []):
        pos, ok = start, True
        for t in kw[1:]:
            nxt = next((p for p in positions.get(t, []) if pos < p <= pos + 1 + _PHRASE_GAP), None)
            if nxt is None:
                ok = False
                break
            pos = nxt
        if ok:
            return True
    return False


@dataclass
class Decision:
    status: str                       # INGRESA / NO_INGRESA
    level: str | None                 # ESPECIALIZADA / GENERAL / None
    matched: list[str] = field(default_factory=list)   # keywords coincidentes
    reason: str = ""


def evaluate(title: str | None, texts: list[str | None],
             keywords_by_type: dict[str, str],
             area_terms: list[str] | None = None,
             exclude_terms: list[str] | None = None) -> Decision:
    """
    keywords_by_type: {keyword: "especializada" | "general"}.
    texts: descripcion, formacion, posgrado, funciones... (cualquiera puede ser None).
    area_terms / exclude_terms: vocabulario del area (solo titulo).
    """
    title_toks = tokens(title)
    title_set = set(title_toks)
    body = tokens(" \n ".join(t for t in texts if t))
    positions: dict[str, list[int]] = {}
    for i, t in enumerate(body):
        positions.setdefault(t, []).append(i)
    excluded = next((x for x in (exclude_terms or []) if _contains_seq(tokens(x), title_toks)), None)

    in_title, in_text = [], []
    for kw, kind in keywords_by_type.items():
        kt = keyword_tokens(kw)
        if _in_title(kt, title_set):
            if kind != "especializada" and excluded:
                continue
            in_title.append(kw)
        elif not excluded and not is_role_keyword(kw) and _in_text(kt, body, positions):
            # Un titulo con termino excluido (p.ej. "Asesor de Ventas") no ingresa
            # solo porque la descripcion mencione una keyword tematica.
            in_text.append(kw)

    matched = in_title + in_text
    area = []
    if not matched and not excluded:
        area = [t for t in (area_terms or []) if _contains_seq(tokens(t), title_toks)]

    if not matched and not area:
        if excluded:
            why = f"titulo con termino excluido ('{excluded}')"
        elif not body:
            why = "ninguna keyword ni termino del area en el titulo (el aviso no trae descripcion)"
        else:
            why = "ninguna keyword en titulo ni descripcion, ni termino del area en el titulo"
        return Decision(NO_INGRESA, None, [], why[0].upper() + why[1:])

    if not matched:
        return Decision(INGRESA, GENERAL, [f"{t} (vocabulario del area)" for t in area[:3]],
                        "Termino del area en titulo: " + ", ".join(area[:3]))

    specialized = [k for k in matched if keywords_by_type.get(k) == "especializada"]
    level = ESPECIALIZADA if specialized else GENERAL
    where = []
    if in_title:
        where.append("titulo: " + ", ".join(in_title[:3]))
    if in_text:
        where.append("descripcion: " + ", ".join(in_text[:3]))
    return Decision(INGRESA, level, matched, "Coincide en " + "; ".join(where))
