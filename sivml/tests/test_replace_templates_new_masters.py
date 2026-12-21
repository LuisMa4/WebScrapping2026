"""Tests de scripts/replace_templates_new_masters.py contra una BD en memoria."""
import json
import os
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from datetime import datetime

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from database.session import Base
from database import repository as repo
from database.models import StudyTemplate
from scripts import replace_templates_new_masters as rt


@pytest.fixture()
def session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def _tpl(session, tid, name):
    session.add(StudyTemplate(
        id=tid, name=name, academic_program="x",
        keywords_json=json.dumps(["x"]), cities_json=json.dumps(["Lima"]),
        portals_json=json.dumps(["computrabajo"]), created_at=datetime.utcnow(),
    ))
    session.commit()


def test_replaces_old_templates_and_points_automation_to_new(session):
    for tid, name in zip([8, 9, 10, 11], rt.OLD_TEMPLATE_NAMES):
        _tpl(session, tid, name)
    _tpl(session, 20, "Otra plantilla del usuario")

    old = rt.find_old_templates(session)
    assert sorted(t.id for t in old) == [8, 9, 10, 11]

    created = rt.run_replacement(session, old)

    names = {t.name for t in session.scalars(select(StudyTemplate)).all()}
    assert names == {"Otra plantilla del usuario"} | {s["name"] for s in rt.NEW_TEMPLATES}
    for t in created:
        assert t.cities == rt.CITIES
        assert t.portals == rt.PORTALS
    settings = repo.get_automation_settings(session)
    assert json.loads(settings.template_ids_json) == [t.id for t in created]


def test_every_master_has_general_and_specialized(session):
    by_program: dict[str, set[str]] = {}
    for spec in rt.NEW_TEMPLATES:
        kind = spec["search_type"]
        assert kind == ("general" if spec["name"].endswith("General") else "especializada")
        by_program.setdefault(spec["academic_program"], set()).add(kind)
    assert by_program == {
        rt.REGISTRAL: {"general", "especializada"},
        rt.CONSTRUCCION: {"general", "especializada"},
    }
