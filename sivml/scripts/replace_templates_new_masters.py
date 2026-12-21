"""
Reemplazo unico de plantillas (diciembre 2026): las 4 plantillas semanales
anteriores (Ingenieria Civil, Derecho Civil, Derecho Constitucional, Derecho
Administrativo) se sustituyen por las plantillas de las dos maestrias nuevas
pedidas por el cliente (MejorasWebScrapping.docx):

  - Maestria en Derecho Registral y Notarial
  - Maestria en Proyectos de la Construccion

Cada maestria tiene DOS plantillas -- busqueda ESPECIALIZADA y busqueda
GENERAL -- porque el cliente pide medir la proporcion de oportunidades
especializadas dentro del total de avisos profesionales, con la misma
cobertura temporal y geografica. Separarlas en plantillas distintas
tambien reparte el limite de 30 min por plantilla de weekly_run.py.

Mismas ciudades que las plantillas anteriores. Los Estudios historicos NO se
borran (sus Excel ya estan en Drive y sirven de referencia); solo las
plantillas. Tambien actualiza automation_settings.template_ids_json para que
la corrida semanal use las plantillas nuevas.

Se corre a mano UNA SOLA VEZ en la PC que tiene la BD real:
    python scripts/replace_templates_new_masters.py
Hace backup de sivml.db y pide confirmacion por teclado antes de tocar nada.
"""
from __future__ import annotations

import json
import shutil
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import StudyTemplate

OLD_TEMPLATE_NAMES = [
    "Ingeniería Civil",
    "Derecho Civil",
    "Derecho Constitucional",
    "Derecho Administrativo",
]

CITIES = ["Lima", "Tacna", "Arequipa", "Moquegua", "Cusco"]
PORTALS = ["computrabajo", "bumeran", "indeed", "linkedin", "talentoperu"]

REGISTRAL = "Maestría en Derecho Registral y Notarial"
CONSTRUCCION = "Maestría en Proyectos de la Construcción"

# Palabras clave del documento del cliente. Los terminos genericos de
# construccion ("BIM", "jefe de proyectos", "control de costos"...) se
# combinan con "construccion"/"obra" como pide el documento, para no traer
# avisos de TI, marketing, etc.
NEW_TEMPLATES: list[dict] = [
    {
        "name": "Derecho Registral y Notarial - Especializada",
        "academic_program": REGISTRAL,
        "keywords": [
            # Especialidad
            "derecho registral", "derecho notarial", "derecho inmobiliario",
            # Puestos
            "abogado registral", "abogado notarial", "abogado inmobiliario",
            "especialista registral", "asesor legal inmobiliario",
            # Funciones
            "saneamiento fisico legal", "saneamiento predial",
            "calificacion registral", "formalizacion de propiedades",
            "gestion notarial",
            # Competencias
            "derechos reales", "inscripcion registral",
            "transferencia de propiedad", "estudio de titulos",
            # Docencia
            "docente derecho registral", "docente derecho notarial",
        ],
        "search_type": "especializada",
        "notes": "Fuente: MejorasWebScrapping.docx (dic 2026).",
    },
    {
        "name": "Derecho Registral y Notarial - General",
        "academic_program": REGISTRAL,
        "keywords": ["abogado", "asesor legal", "especialista legal"],
        "search_type": "general",
        "notes": "Denominador para la proporcion de avisos especializados.",
    },
    {
        "name": "Proyectos de la Construcción - Especializada",
        "academic_program": CONSTRUCCION,
        "keywords": [
            # Especialidad
            "gestion de proyectos de construccion",
            "direccion de proyectos de construccion", "gestion de obras",
            # Puestos
            "gerente de proyectos construccion", "director de proyectos construccion",
            "jefe de proyectos construccion", "gerente de construccion",
            "residente de obra", "supervisor de obra",
            # Funciones
            "planeamiento de obras", "control de proyectos construccion",
            "contratos de construccion", "costos y presupuestos obra",
            "oficina tecnica obra",
            # Competencias
            "BIM construccion", "lean construction", "last planner",
            "PMI construccion", "control de costos obra", "programacion de obras",
            # Docencia
            "docente gestion de proyectos", "docente gestion de la construccion",
        ],
        "search_type": "especializada",
        "notes": "Fuente: MejorasWebScrapping.docx (dic 2026).",
    },
    {
        "name": "Proyectos de la Construcción - General",
        "academic_program": CONSTRUCCION,
        "keywords": ["ingeniero civil", "arquitecto", "ingeniero de construccion"],
        "search_type": "general",
        "notes": "Denominador para la proporcion de avisos especializados.",
    },
]


def backup_db(root: Path) -> Path:
    db_path = root / "sivml.db"
    backup_path = root / f"sivml.db.bak_pre_new_masters_{date.today().isoformat()}"
    shutil.copy2(db_path, backup_path)
    return backup_path


def find_old_templates(session: Session) -> list[StudyTemplate]:
    return list(session.scalars(
        select(StudyTemplate).where(StudyTemplate.name.in_(OLD_TEMPLATE_NAMES))
    ).all())


def run_replacement(session: Session, old: list[StudyTemplate]) -> list[StudyTemplate]:
    from database import repository as repo

    for t in old:
        repo.delete_template(session, t.id)

    created = []
    for spec in NEW_TEMPLATES:
        created.append(repo.create_template(session, {
            **spec,
            "cities": CITIES,
            "portals": PORTALS,
        }))

    settings = repo.get_automation_settings(session)
    settings.template_ids_json = json.dumps([t.id for t in created])
    session.commit()
    return created


def main() -> int:
    from database.session import SessionLocal, init_db

    init_db()
    session = SessionLocal()
    try:
        old = find_old_templates(session)
        print(f"Plantillas a BORRAR ({len(old)}):")
        for t in old:
            print(f"  - [{t.id}] {t.name}")
        print(f"\nPlantillas a CREAR ({len(NEW_TEMPLATES)}):")
        for spec in NEW_TEMPLATES:
            print(f"  - {spec['name']} ({len(spec['keywords'])} keywords)")
        print(f"\nCiudades: {', '.join(CITIES)} | Portales: {', '.join(PORTALS)}")
        print("Los Estudios historicos NO se borran.")

        answer = input("\nEscribe REEMPLAZAR para confirmar (cualquier otra cosa cancela): ")
        if answer.strip() != "REEMPLAZAR":
            print("Cancelado, no se toco nada.")
            return 0

        print(f"\nBackup creado en: {backup_db(ROOT)}")
        created = run_replacement(session, old)
        print("Listo. Automatizacion semanal apunta ahora a:")
        for t in created:
            print(f"  - [{t.id}] {t.name}")
        return 0
    finally:
        session.close()


if __name__ == "__main__":
    sys.exit(main())
