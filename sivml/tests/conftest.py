"""Fixtures globales."""
import pytest


@pytest.fixture(autouse=True)
def _assume_online(monkeypatch):
    """Los tests nunca sondean la red real: se asume conexion (los tests de
    network_guard sobreescriben is_online para simular cortes)."""
    from scrapers import network_guard
    monkeypatch.setattr(network_guard, "is_online", lambda timeout=4.0: True)
    network_guard.reset()
    yield
    network_guard.reset()
