import os

from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

load_dotenv()

_DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///sivml.db")

engine = create_engine(
    _DATABASE_URL,
    # timeout=30: con varios estudios corriendo a la vez (cada uno con sus
    # propios hilos por portal), SQLite serializa escrituras a nivel de
    # archivo -- sin esto, un escritor concurrente puede toparse con
    # "database is locked" en vez de esperar su turno unos segundos.
    connect_args={"check_same_thread": False, "timeout": 30} if _DATABASE_URL.startswith("sqlite") else {},
    echo=False,
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    pass


def get_session():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def init_db() -> None:
    from database import models  # noqa: F401 — registra los modelos en Base.metadata
    Base.metadata.create_all(bind=engine)
    _run_lightweight_migrations(engine)


def _run_lightweight_migrations(bind=None) -> None:
    """
    Base.metadata.create_all() solo crea tablas NUEVAS -- nunca agrega
    columnas a una tabla que ya existe. Si el modelo gana una columna nueva
    (ej. Study.stop_requested) y el usuario ya tiene un sivml.db real con
    estudios guardados, create_all() la ignoraria silenciosamente. Esto
    agrega columnas faltantes con ALTER TABLE, sin tocar filas existentes.
    """
    from sqlalchemy import inspect, text

    target = bind or engine
    inspector = inspect(target)
    if "studies" not in inspector.get_table_names():
        return

    existing_cols = {c["name"] for c in inspector.get_columns("studies")}
    if "stop_requested" not in existing_cols:
        with target.begin() as conn:
            conn.execute(text("ALTER TABLE studies ADD COLUMN stop_requested BOOLEAN DEFAULT 0"))

    # Columnas de la metodologia de estimacion de demanda (dic 2026). Todas
    # nullable: las filas existentes quedan con NULL y nada cambia para ellas.
    _add_missing_columns(target, inspector, "raw_jobs", {
        "vacancies_raw": "VARCHAR(50)",
        "postgrad_raw": "TEXT",
        "skills_raw": "TEXT",
        "sector_raw": "VARCHAR(255)",
    })
    _add_missing_columns(target, inspector, "study_templates", {
        "search_type": "VARCHAR(20)",
    })
    # Comparador final + requisitos academicos (dic 2026).
    _add_missing_columns(target, inspector, "job_postings", {
        "relevance_status": "VARCHAR(20)",
        "relevance_level": "VARCHAR(20)",
        "relevance_reason": "TEXT",
        "matched_keywords_json": "TEXT",
        "degree_required": "VARCHAR(100)",
        "master_required": "VARCHAR(30)",
        "master_field": "TEXT",
        "requirements_summary": "TEXT",
    })


def _add_missing_columns(target, inspector, table: str, columns: dict[str, str]) -> None:
    from sqlalchemy import text

    if table not in inspector.get_table_names():
        return
    existing = {c["name"] for c in inspector.get_columns(table)}
    for name, sql_type in columns.items():
        if name not in existing:
            with target.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}"))
