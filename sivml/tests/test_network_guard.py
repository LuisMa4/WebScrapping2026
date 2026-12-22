"""Corte de internet y paginas anti-bot durante la navegacion (BaseScraper._goto_with_retry)."""
from datetime import date

import pytest

from config.settings import ScraperConfig, StudyConfig
from scrapers import network_guard as ng
from scrapers.base import BaseScraper, PortalBlocked


class _Dummy(BaseScraper):
    portal_name = "dummy"

    def search(self, keyword, city):
        return []

    def get_detail(self, url):
        return {}


class FakePage:
    def __init__(self, failures, title="Empleos"):
        self.failures = list(failures)
        self._title = title
        self.calls = 0

    def goto(self, url, timeout=None):
        self.calls += 1
        if self.failures:
            raise RuntimeError(self.failures.pop(0))

    def title(self):
        return self._title


@pytest.fixture()
def scraper():
    cfg = StudyConfig(study_name="t", academic_program="p", keywords=["k"], cities=["Lima"],
                      portals=["dummy"], date_from=date(2026, 1, 1), date_to=date(2026, 1, 7),
                      scraper=ScraperConfig(delay_range=(0, 0)))
    return _Dummy(cfg)


@pytest.fixture(autouse=True)
def fresh_guard(monkeypatch):
    ng.reset()
    monkeypatch.setattr(ng.time, "sleep", lambda s: None)
    yield
    ng.reset()


DNS = "Page.goto: net::ERR_NAME_NOT_RESOLVED at https://x"


def test_outage_pauses_and_retries_same_page(scraper, monkeypatch):
    online = iter([False, False, False, True])   # 1a prueba (en goto), luego 2 sondeos caidos, vuelve
    monkeypatch.setattr(ng, "is_online", lambda timeout=4.0: next(online))
    scraper.deadline = 1000.0
    page = FakePage([DNS])
    scraper._goto_with_retry(page, "https://x", 1000, retries=0)  # retries=0: el corte NO gasta reintento
    assert page.calls == 2
    assert not ng.aborted()
    assert scraper.deadline >= 1000.0   # el plazo se extiende por la pausa


def test_outage_longer_than_max_wait_aborts(scraper, monkeypatch):
    monkeypatch.setattr(ng, "is_online", lambda timeout=4.0: False)
    monkeypatch.setattr(ng, "MAX_WAIT_SECONDS", 0.05)
    with pytest.raises(ng.NetworkUnavailable):
        scraper._goto_with_retry(FakePage([DNS]), "https://x", 1000)
    assert ng.aborted()
    # Ya declarada la caida, los demas hilos no vuelven a esperar 10 min
    assert ng.wait_until_online() is False


def test_site_error_with_internet_ok_keeps_old_retry(scraper, monkeypatch):
    monkeypatch.setattr(ng, "is_online", lambda timeout=4.0: True)
    monkeypatch.setattr("scrapers.base.time.sleep", lambda s: None)
    page = FakePage([DNS, DNS])
    with pytest.raises(RuntimeError):
        scraper._goto_with_retry(page, "https://x", 1000, retries=1)
    assert page.calls == 2 and not ng.aborted()


def test_block_page_is_reported_not_counted_as_zero(scraper):
    with pytest.raises(PortalBlocked):
        scraper._goto_with_retry(FakePage([], title="Security Check - Indeed.com"), "https://x", 1000)
    assert "Security Check" in scraper.blocked


def test_looks_like_network_error():
    assert ng.looks_like_network_error(RuntimeError(DNS))
    assert ng.looks_like_network_error(RuntimeError("net::ERR_INTERNET_DISCONNECTED"))
    assert not ng.looks_like_network_error(RuntimeError("Timeout 30000ms exceeded waiting for selector"))
