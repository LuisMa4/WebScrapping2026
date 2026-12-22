"""
Tiempo equitativo por keyword: cada keyword recibe el mismo tiempo por
portal, repartido entre ciudades; al vencer se pasa a la siguiente keyword
(las ciudades restantes quedan registradas como "skipped"). Reloj falso:
sin esperas reales ni red.
"""
import os
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

import scraping
from config.settings import ScraperConfig, StudyConfig
from database import repository as repo
from database.models import ScrapingRun
from database.session import Base


class Clock:
    def __init__(self):
        self.now = 1000.0

    def time(self):
        return self.now


@pytest.fixture()
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(scraping, "time", SimpleNamespace(time=c.time))
    monkeypatch.setattr(scraping, "_stop_requested", lambda sid: False)
    return c


@pytest.fixture()
def session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def _cfg(budget):
    return StudyConfig(
        study_id="kb-1", study_name="kb", academic_program="T",
        keywords=["kw1", "kw2"], cities=["Lima", "Cusco", "Tacna"], portals=["fake"],
        date_from=date(2026, 1, 1), date_to=date(2026, 12, 31),
        scraper=ScraperConfig(delay_range=(0.0, 0.0), keyword_budget_seconds=budget),
    )


def _fake_scraper(clock, cost_by_city, exempt=False):
    class Fake:
        engine = "playwright"
        portal_name = "fake"
        exempt_from_keyword_budget = exempt
        calls = []

        def __init__(self, cfg, page=None):
            self.config = cfg
            self.deadline = None

        def search(self, keyword, city):
            Fake.calls.append((keyword, city, self.deadline))
            clock.now += cost_by_city.get(city, 0)
            return []

        def get_detail(self, url):
            return {}

        def _merge_detail(self, job, detail):
            return job

    return Fake


def _run(session, cfg, Fake, monkeypatch):
    study = repo.create_study(session, cfg)
    monkeypatch.setattr("scrapers.get_scraper", lambda name: Fake)
    scraping._scrape_portal(session, cfg, study.id, dry_run=True, page=None,
                            portal_name="fake", log=lambda m: None)
    return session.scalars(select(ScrapingRun).order_by(ScrapingRun.id)).all()


def test_slow_city_uses_up_keyword_and_rest_is_skipped(session, clock, monkeypatch):
    # 300 s por keyword: Lima recibe 100 s pero tarda 400 -> Cusco/Tacna sin tiempo.
    Fake = _fake_scraper(clock, {"Lima": 400})
    runs = _run(session, _cfg(300), Fake, monkeypatch)

    assert [(k, c) for k, c, _ in Fake.calls] == [("kw1", "Lima"), ("kw2", "Lima")]
    statuses = [(r.keyword, r.city, r.status) for r in runs]
    assert ("kw1", "Lima", "timeout") in statuses
    assert ("kw1", "Cusco", "skipped") in statuses and ("kw1", "Tacna", "skipped") in statuses
    # la keyword siguiente arranca con su propio tiempo completo
    assert ("kw2", "Lima", "timeout") in statuses


def test_leftover_time_rolls_to_next_cities(session, clock, monkeypatch):
    Fake = _fake_scraper(clock, {"Lima": 10, "Cusco": 10, "Tacna": 10})
    _run(session, _cfg(300), Fake, monkeypatch)
    deadlines = [d for k, c, d in Fake.calls if k == "kw1"]
    # Reserva de 25 s por ciudad pendiente:
    # Lima: 300 - 2x25 = 250 s. Cusco (t=10): 290 - 25 = 265 -> vence en 275.
    # Tacna (t=20): todo lo que queda -> vence en 300.
    assert [round(d - 1000) for d in deadlines] == [250, 275, 300]


def test_city_share_never_below_equal_split(clock):
    # Con poco tiempo, la reserva no deja a la ciudad actual con menos de su parte igual.
    kw_deadline = clock.now + 60
    assert round(scraping._city_deadline(kw_deadline, 5) - clock.now) == 12


def test_no_budget_keeps_previous_behavior(session, clock, monkeypatch):
    Fake = _fake_scraper(clock, {"Lima": 10_000})
    runs = _run(session, _cfg(None), Fake, monkeypatch)
    assert len(Fake.calls) == 6
    assert all(d is None for _, _, d in Fake.calls)
    assert {r.status for r in runs} == {"completed"}


def test_exempt_portal_ignores_budget(session, clock, monkeypatch):
    Fake = _fake_scraper(clock, {"Lima": 10_000}, exempt=True)
    _run(session, _cfg(300), Fake, monkeypatch)
    assert len(Fake.calls) == 6


def test_template_timeout_is_30_min_and_budget_splits_it():
    import weekly_run
    esp = SimpleNamespace(search_type="especializada", keywords=["k"] * 22, portals=["computrabajo", "talentoperu"])
    gen = SimpleNamespace(search_type="general", keywords=["k"] * 3, portals=["computrabajo", "talentoperu"])
    legacy = SimpleNamespace(search_type=None, keywords=["k"] * 22, portals=["computrabajo"])
    for t in (esp, gen, legacy):
        assert weekly_run.template_timeout_seconds(t) == 30 * 60
    # (30 - 3 min de cierre - 6 de completado) / 22 keywords; las generales topan en 180 s
    assert weekly_run.keyword_budget_seconds(esp) == pytest.approx(21 * 60 / 22)
    assert weekly_run.keyword_budget_seconds(gen) == 180
    assert weekly_run.keyword_budget_seconds(legacy) is None
    # todas las keywords caben dentro de los 30 min
    assert 22 * weekly_run.keyword_budget_seconds(esp) + weekly_run.DETAIL_BACKFILL_SECONDS <= 30 * 60


def test_short_budget_keeps_most_time_for_first_city(session, clock, monkeypatch):
    # ~74 s por keyword: Lima no puede quedar con solo la parte igual (~15 s).
    Fake = _fake_scraper(clock, {})
    _run(session, _cfg(74), Fake, monkeypatch)
    lima_deadline = [d for k, c, d in Fake.calls if (k, c) == ("kw1", "Lima")][0]
    assert round(lima_deadline - 1000) == round(74 - 2 * 7.4)


def test_weekly_cfg_gets_keyword_budget_only_for_new_templates():
    import weekly_run
    from datetime import date
    base = dict(name="t", academic_program="p", keywords=["a"], cities=["Lima"], portals=["computrabajo"],
                delay_min=1.0, delay_max=2.0, max_pages=10, headless=True, run_count=0)
    new = weekly_run._build_cfg_from_template(SimpleNamespace(search_type="general", **base), date(2026, 1, 1), date(2026, 1, 7))
    old = weekly_run._build_cfg_from_template(SimpleNamespace(search_type=None, **base), date(2026, 1, 1), date(2026, 1, 7))
    assert new.scraper.keyword_budget_seconds == 180
    assert old.scraper.keyword_budget_seconds is None


def test_backfill_fetches_details_only_for_relevant_titles(session, clock, monkeypatch):
    from datetime import datetime
    from dataclasses import replace
    from scrapers.base import ScrapedJob

    opened = []

    class Fake:
        engine = "playwright"
        portal_name = "fake"
        exempt_from_keyword_budget = False
        blocked = None

        def __init__(self, cfg, page=None):
            self.config = cfg
            self.deadline = None

        def search(self, keyword, city):
            clock.now += 1000          # agota el tiempo: no se abren detalles en el bucle
            if city != "Lima":
                return []
            return [ScrapedJob(source_id=sid, portal="fake", url=f"http://x/{sid}", scraped_at=datetime(2026, 12, 21),
                               title=title) for sid, title in [("1", "Abogado Registral"), ("2", "Operario de limpieza")]]

        def get_detail(self, url):
            opened.append(url)
            return {"description_raw": "Maestría en Derecho Registral (obligatorio)."}

        def _merge_detail(self, job, detail):
            return job

    cfg = replace(_cfg(300), keywords=["abogado registral"], cities=["Lima"],
                  scraper=replace(_cfg(300).scraper, detail_backfill_seconds=60))
    study = repo.create_study(session, cfg)
    monkeypatch.setattr("scrapers.get_scraper", lambda name: Fake)
    scraping._scrape_portal(session, cfg, study.id, dry_run=False, page=None, portal_name="fake", log=lambda m: None)

    assert opened == ["http://x/1"]     # solo el titulo que pasa el comparador
    raws = {r.source_id: r for r in repo.get_raw_jobs_for_study(session, study.id)}
    assert "Maestría" in raws["1"].description_raw
    assert raws["2"].description_raw is None
