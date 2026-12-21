"""Tests del parser de Talento Peru con HTML real capturado (dic 2026)."""
from datetime import date
from pathlib import Path

from scrapers import REGISTRY
from scrapers.talentoperu import (
    city_to_department, keyword_matches, normalize_text, parse_detail, parse_listing,
)

FIX = Path(__file__).parent / "fixtures"


def test_registered():
    assert "talentoperu" in REGISTRY


def test_parse_listing_cards():
    cards = parse_listing((FIX / "talentoperu_listing.html").read_text(encoding="utf-8"))
    assert len(cards) == 3
    c = cards[0]
    assert c["title"].startswith("ELABORACION DE INFORMES")
    assert c["entity"] == "PODER JUDICIAL"
    assert c["vacancies"] == "1"
    assert c["posted_date"] == date(2026, 12, 18)
    assert c["end_date"] == date(2027, 1, 4)
    assert "LIMA" in c["location"]
    assert "S/." in c["salary"]


def test_parse_detail_fields():
    d = parse_detail((FIX / "talentoperu_detail.html").read_text(encoding="utf-8"))
    assert d["posting_id"] == "833761"
    assert "EXPERIENCIA GENERAL" in d["experience"]
    assert "ABOGADO" in d["education"]
    assert "MAESTR" in d["postgrad"]
    assert "COMPETENCIAS" not in d["skills"] and "REDACCI" in d["skills"]
    assert d["entity_link"].startswith("https://aplicativo.pj.gob.pe")


def test_keyword_matching_is_accent_insensitive_and_all_words():
    text = normalize_text("Título de Abogado. Conocimientos en Derecho Registral y saneamiento de obras")
    assert keyword_matches("abogado", text)
    assert keyword_matches("abogado registral", text)
    assert keyword_matches("derecho registral", text)
    assert keyword_matches("obra", text)            # prefijo: "obras"
    assert not keyword_matches("abogado notarial", text)
    assert not keyword_matches("de la", text)       # solo stopwords -> no coincide


def test_city_to_department():
    assert city_to_department("Lima") == "lima"
    assert city_to_department("Cusco") == "cusco"
    assert city_to_department("Trujillo") == "la libertad"
    assert city_to_department("Remoto") is None
